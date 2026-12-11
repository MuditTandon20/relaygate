"""Pipeline tests: routing, cascade, cache, policies, failure handling, accounting."""

import asyncio

import pytest
from conftest import req, tenant

from relaygate.gateway import GatewayError
from relaygate.resilience import OPEN

HARD_BAND = ("Explain my refund status. I have been a customer for years, ordered several times this month, contacted "
             "support twice, and read the help center article twice, but it did not cover my situation at all.")


async def test_cheap_model_for_simple_prompt_and_cache_hit_is_free(gw):
    t = tenant(gw, "shopfast")
    first = await gw.chat(t, req())
    assert first.model == "small-fast" and first.cache == "miss" and first.cost_micros > 0
    second = await gw.chat(t, req("what's your return policy"))
    assert second.cache.startswith("hit") and second.cost_micros == 0 and second.text == first.text
    assert gw.ledger.usage(t)["spent_micros"] == first.cost_micros


async def test_escalation_pays_for_both_calls_and_bad_answer_is_not_cached(gw):
    t = tenant(gw, "shopfast")
    r = await gw.chat(t, req(HARD_BAND))
    assert r.escalated and r.model == "large-smart"
    assert r.attempts[0] == "small-fast:ok" and r.attempts[1].startswith("escalate(hedged")
    small, large = gw.catalog.get("small-fast"), gw.catalog.get("large-smart")
    assert r.cost_micros > large.cost_micros(r.input_tokens, r.output_tokens)  # includes the wasted small call
    assert small.name not in [e.model for e in gw.cache._entries["shopfast"]]  # hedged answer never cached


async def test_no_escalation_when_tenant_disables_it(gw):
    t = tenant(gw, "shopfast", escalation=False)
    r = await gw.chat(t, req(HARD_BAND))
    assert not r.escalated and "not sure" in r.text and r.cache == "miss" and r.cache_entry is None


async def test_pii_is_redacted_for_external_models(gw):
    t = tenant(gw, "shopfast")
    r = await gw.chat(t, req("My email is jo.doe@example.com, update my address please."))
    sent = gw.providers["acme"].last_messages[0].content
    assert "jo.doe@example.com" not in sent and "[EMAIL]" in sent
    assert r.cache == "bypass-pii" and gw.cache.tenant_stats("shopfast")["entries"] == 0


async def test_bank_pii_never_leaves_to_external_providers(gw):
    t = tenant(gw, "northbank")
    r = await gw.chat(t, req("Card 4111 1111 1111 1111 was declined, why?"))
    assert r.model.startswith("local-")
    assert gw.providers["acme"].calls.total() == 0 and gw.providers["beta"].calls.total() == 0
    with pytest.raises(GatewayError) as e:  # cannot override policy by naming an external model
        await gw.chat(t, req("Card 4111 1111 1111 1111 was declined", model="large-smart"))
    assert e.value.status == 403


async def test_fallback_to_next_provider_when_primary_is_down(gw, sleeps):
    gw.providers["acme"].down = True
    r = await gw.chat(tenant(gw, "shopfast"), req())
    assert r.model == "small-alt"
    assert r.attempts == ["small-fast:failed(ProviderError)", "small-alt:ok"]
    assert len(sleeps.delays) == 1  # one jittered retry on acme before falling back


async def test_circuit_opens_and_skips_dead_provider(gw):
    gw.providers["acme"].down = True
    t = tenant(gw, "shopfast")
    for i in range(3):
        await gw.chat(t, req(f"question number {i} about shipping", temperature=1))
    assert gw.breakers["acme"].state == OPEN
    calls_before = gw.providers["acme"].calls["small-fast"]
    r = await gw.chat(t, req("another question about shipping", temperature=1))
    assert gw.providers["acme"].calls["small-fast"] == calls_before  # fail fast: no call made
    assert r.attempts[0] == "small-fast:skipped(circuit_open)"


async def test_circuit_recovers_via_half_open_probe(gw, clock):
    gw.providers["acme"].down = True
    t = tenant(gw, "shopfast")
    for i in range(3):
        await gw.chat(t, req(f"q{i} shipping", temperature=1))
    gw.providers["acme"].down = False
    clock.advance(15)
    r = await gw.chat(t, req("q-after shipping", temperature=1))
    assert r.model == "small-fast" and gw.breakers["acme"].state == "closed"


async def test_all_providers_down_returns_503_and_releases_reservation(gw):
    for p in gw.providers.values():
        p.down = True
    t = tenant(gw, "shopfast")
    with pytest.raises(GatewayError) as e:
        await gw.chat(t, req())
    assert e.value.status == 503 and e.value.headers["retry-after"] == "5"
    assert gw.ledger.usage(t)["reserved_micros"] == 0 and gw.ledger.usage(t)["spent_micros"] == 0


async def test_timeout_counts_as_failure_and_falls_back(gw):
    gw.providers["acme"].hang = True
    r = await gw.chat(tenant(gw, "shopfast"), req())
    assert r.model == "small-alt" and "TimeoutError" in r.attempts[0]


async def test_budget_exceeded_returns_402(gw):
    t = tenant(gw, "shopfast", monthly_budget_micros=1)
    with pytest.raises(GatewayError) as e:
        await gw.chat(t, req())
    assert e.value.status == 402


async def test_rate_limit_returns_429_with_retry_after(gw, clock):
    t = tenant(gw, "shopfast", rpm=2)
    await gw.chat(t, req("a", temperature=1))
    await gw.chat(t, req("b", temperature=1))
    with pytest.raises(GatewayError) as e:
        await gw.chat(t, req("c", temperature=1))
    assert e.value.status == 429 and int(e.value.headers["retry-after"]) >= 1
    clock.advance(30)
    assert (await gw.chat(t, req("c", temperature=1))).model


async def test_oversized_request_is_413(gw):
    with pytest.raises(GatewayError) as e:
        await gw.chat(tenant(gw, "northbank"), req("x" * 170_000, max_tokens=1))  # > 40k TPM capacity
    assert e.value.status == 413


async def test_cache_bypass_rules(gw):
    t = tenant(gw, "shopfast")
    assert (await gw.chat(t, req(temperature=0.9))).cache == "bypass-temperature"
    multi = req()
    multi.messages = [*multi.messages, multi.messages[0].model_copy(update={"role": "assistant"}),
                      multi.messages[0]]
    assert (await gw.chat(t, multi)).cache == "bypass-multi_turn"


async def test_concurrent_requests_cannot_overspend(gw):
    """50 parallel requests vs a budget that fits only a few worst-case reservations.
    Worst case per request ~16k micros (small max_tokens + large escalation max_tokens)."""
    t = tenant(gw, "shopfast", monthly_budget_micros=60_000)
    # Real I/O latency so requests genuinely overlap. Without it the mock never yields and,
    # on Python 3.12+ (wait_for no longer spawns a Task), each request ran to completion
    # before the next started: the "concurrency" test was not concurrent. Playbook §15.
    gw.providers["acme"].latency_s = 0.01
    results = await asyncio.gather(*[gw.chat(t, req(f"unique question {i}", temperature=1)) for i in range(50)],
                                   return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    rejected = [r for r in results if isinstance(r, GatewayError) and r.status == 402]
    assert ok and rejected and len(ok) + len(rejected) == 50
    assert gw.ledger.usage(t)["spent_micros"] <= 60_000 and gw.ledger.usage(t)["reserved_micros"] == 0


async def test_sequential_requests_free_their_reservations(gw):
    """The flip side: the same budget serves all 50 requests when they don't overlap,
    because each settles (actual cost is tiny) before the next reserves."""
    t = tenant(gw, "shopfast", monthly_budget_micros=60_000)
    for i in range(50):
        await gw.chat(t, req(f"unique question {i}", temperature=1))
    assert gw.ledger.usage(t)["reserved_micros"] == 0


async def test_streaming_relays_tokens_bills_and_caches(gw):
    t = tenant(gw, "shopfast")
    h = await gw.open_stream(t, req())
    text = "".join([v async for k, v in h.events if k == "delta"])
    assert text.startswith("[small-fast]") and gw.ledger.usage(t)["spent_micros"] > 0
    h2 = await gw.open_stream(t, req())
    assert h2.headers["x-relaygate-cache"] == "hit-exact"
    assert "".join([v async for k, v in h2.events]) == text


async def test_streaming_falls_back_before_first_token(gw):
    gw.providers["acme"].down = True
    h = await gw.open_stream(tenant(gw, "shopfast"), req())
    assert h.model == "small-alt"


async def test_stream_broken_midway_reports_error_and_bills_partial(gw):
    gw.providers["acme"].break_stream_after = 2
    t = tenant(gw, "shopfast")
    h = await gw.open_stream(t, req())
    events = [e async for e in h.events]
    assert [k for k, _ in events] == ["delta", "delta", "error"]
    assert gw.ledger.usage(t)["reserved_micros"] == 0 and gw.ledger.usage(t)["spent_micros"] > 0
    assert gw.cache.tenant_stats("shopfast")["entries"] == 0  # partial answers are never cached


async def test_client_disconnect_still_settles(gw):
    t = tenant(gw, "shopfast")
    h = await gw.open_stream(t, req())
    async for _ in h.events:
        break  # client goes away after the first chunk
    await h.events.aclose()
    assert gw.ledger.usage(t)["reserved_micros"] == 0


async def test_trace_has_gateway_and_model_spans(gw, spans):
    await gw.chat(tenant(gw, "shopfast"), req("trace me please"))
    names = {s.name for s in spans.get_finished_spans()}
    assert {"gateway.chat", "chat small-fast"} <= names
    model_span = next(s for s in spans.get_finished_spans() if s.name == "chat small-fast")
    assert model_span.attributes["gen_ai.request.model"] == "small-fast"
    assert model_span.attributes["gen_ai.usage.output_tokens"] > 0
