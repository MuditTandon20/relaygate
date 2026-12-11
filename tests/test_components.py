"""Unit tests for the building blocks, each driven by a fake clock (no sleeping)."""

import math
import random

import pytest

from relaygate.budget import BudgetExceeded, BudgetLedger
from relaygate.cache import SemanticCache, fingerprint, normalize
from relaygate.catalog import Catalog
from relaygate.guard import luhn_valid, redact
from relaygate.ratelimit import RateLimiter, TokenBucket
from relaygate.resilience import CLOSED, HALF_OPEN, OPEN, CircuitBreaker, with_retries
from relaygate.router import PolicyError, assess_answer, complexity, plan_route
from relaygate.tenants import TenantRegistry, hash_key
from relaygate.util import FakeClock

REG = TenantRegistry.load()
CAT = Catalog.load()
SHOP, BANK, MED = REG.tenants["shopfast"], REG.tenants["northbank"], REG.tenants["mediclinic"]


# ------------------------------------------------------------------ catalog & tenants
def test_cost_is_integer_micros_and_rounds_up():
    spec = CAT.get("small-fast")  # $0.25 / $1.25 per 1M tokens
    assert spec.cost_micros(1_000_000, 0) == 250_000
    assert spec.cost_micros(1, 0) == 1  # 0.25 micro -> billed 1, never 0


def test_unpriced_enabled_model_is_refused(tmp_path):
    f = tmp_path / "m.json"
    f.write_text('{"models":[{"name":"x","provider":"p","tier":"small","location":"external","priority":1,'
                 '"usd_per_mtok_in":null,"usd_per_mtok_out":null}]}')
    with pytest.raises(ValueError, match="no price"):
        Catalog.load(f)


def test_keys_are_stored_hashed():
    assert REG.authenticate("rg-dev-shopfast-4d8e").id == "shopfast"
    assert REG.authenticate("wrong") is None and REG.authenticate(None) is None
    assert hash_key("rg-dev-shopfast-4d8e") in REG._by_hash  # only the hash is in config


# ------------------------------------------------------------------ rate limiting
def test_token_bucket_refills_over_time():
    clock = FakeClock()
    b = TokenBucket(capacity=10, refill_per_s=1, clock=clock)
    b.take(10)
    assert b.wait_time(3) == pytest.approx(3.0)
    clock.advance(3)
    assert b.wait_time(3) == 0
    assert b.wait_time(11) == math.inf  # can never fit


def test_rate_limiter_checks_both_buckets_before_consuming():
    clock = FakeClock()
    lim = RateLimiter(clock)
    t = BANK  # rpm 60, tpm 40000
    assert lim.admit(t, 39_000) == 0
    wait = lim.admit(t, 5_000)  # token bucket short; request slot must NOT be burned
    assert wait > 0
    req_bucket, _ = lim._for(t)
    assert req_bucket.tokens == pytest.approx(59)


# ------------------------------------------------------------------ budget
def test_reserve_settle_release_and_overspend_protection():
    clock = FakeClock()
    led = BudgetLedger(clock)
    budget = SHOP.monthly_budget_micros
    r1 = led.reserve(SHOP, budget - 10)
    with pytest.raises(BudgetExceeded):  # the reservation, not just spend, counts against the budget
        led.reserve(SHOP, 20)
    led.settle(r1, 100)  # actual was far below worst case: the rest is freed
    led.settle(r1, 100)  # idempotent
    assert led.usage(SHOP)["spent_micros"] == 100
    r2 = led.reserve(SHOP, 500)
    led.release(r2)
    assert led.usage(SHOP)["reserved_micros"] == 0


def test_budget_resets_each_month():
    clock = FakeClock(month="2026-12")
    led = BudgetLedger(clock)
    led.settle(led.reserve(SHOP, 1000), 1000)
    clock.set_month("2027-01")
    assert led.usage(SHOP)["spent_micros"] == 0


# ------------------------------------------------------------------ cache
@pytest.fixture
def cache():
    return SemanticCache(FakeClock())


def _store(cache, prompt, tenant="shopfast", ttl=100, tags=frozenset(), system=""):
    return cache.store(tenant, "auto", system, prompt, f"answer to {prompt}", "small-fast", 10, ttl, tags)


def test_identical_request_hits_after_store(cache):  # regression: entries used to be appended to a copy
    _store(cache, "What is your return policy?")
    assert cache.lookup("shopfast", "auto", "", "What is your return policy?", 0.9).kind == "exact"
    assert cache.tenant_stats("shopfast")["entries"] == 1


def test_paraphrase_hits_semantically(cache):
    _store(cache, "What is your return policy?")
    look = cache.lookup("shopfast", "auto", "", "Hi! Quick question: what's your return policy? Thanks", 0.88)
    assert look.kind in ("exact", "semantic") and look.entry is not None


@pytest.mark.parametrize("stored,asked", [
    ("Is the 55 inch Samsung QLED TV in stock at the downtown store?",
     "Is the 65 inch Samsung QLED TV in stock at the downtown store?"),
    ("Do I need a receipt to return an item?", "Do I not need a receipt to return an item?"),
])
def test_entity_guard_blocks_high_similarity_false_hits(cache, stored, asked):
    _store(cache, stored)
    look = cache.lookup("shopfast", "auto", "", asked, 0.85)
    assert look.entry is None and look.entity_guard_rejected and look.similarity >= 0.85


def test_fingerprint_and_normalize():
    assert fingerprint("order ORD-1001") != fingerprint("order ORD-1002")
    assert fingerprint("can't return") == fingerprint("cannot return")
    assert normalize("What's  THE policy?") == "what is the policy"


def test_tenants_never_share_entries(cache):
    _store(cache, "What is your return policy?", tenant="shopfast")
    assert cache.lookup("northbank", "auto", "", "What is your return policy?", 0.5).entry is None


def test_system_prompt_and_model_scope(cache):
    _store(cache, "Summarize our policy", system="You are a pirate.")
    assert cache.lookup("shopfast", "auto", "You are formal.", "Summarize our policy", 0.5).entry is None
    assert cache.lookup("shopfast", "large-smart", "You are a pirate.", "Summarize our policy", 0.5).entry is None


def test_ttl_and_tag_invalidation():
    clock = FakeClock()
    c = SemanticCache(clock)
    c.store("t", "auto", "", "rates?", "4%", "m", 1, 10, frozenset({"rates"}))
    c.store("t", "auto", "", "hours?", "9-5", "m", 1, 100)
    assert c.invalidate("t", "rates") == 1
    assert c.lookup("t", "auto", "", "rates?", 0.9).entry is None
    clock.advance(101)
    assert c.lookup("t", "auto", "", "hours?", 0.9).entry is None and c.stats["t"]["expired"] == 1


def test_lru_eviction():
    c = SemanticCache(FakeClock(), max_entries_per_tenant=2)
    c.store("t", "auto", "", "one", "1", "m", 1, 100)
    c.clock.advance(1)
    c.store("t", "auto", "", "two", "2", "m", 1, 100)
    c.clock.advance(1)
    c.lookup("t", "auto", "", "one", 0.9)  # touch "one"
    c.store("t", "auto", "", "three", "3", "m", 1, 100)
    assert c.lookup("t", "auto", "", "two", 0.99).entry is None
    assert c.lookup("t", "auto", "", "one", 0.99).entry is not None


# ------------------------------------------------------------------ router
def test_complexity_bands():
    assert complexity("What is your return policy?") < 0.1
    assert complexity("Explain the warranty") == pytest.approx(0.3, abs=0.02)
    assert complexity("Compare and explain the trade-offs of A vs B") >= 0.55
    assert complexity("```python\ndef f(x):\n  return x\n```") >= 0.2


def test_routing_by_complexity_and_policy():
    assert plan_route(SHOP, CAT, "What is your return policy?", "auto", False).candidates[0].name == "small-fast"
    plan = plan_route(SHOP, CAT, "Compare and explain the trade-offs between A and B", "auto", False)
    assert plan.tier == "large" and plan.escalation == []
    assert all(m.location == "local" for m in plan_route(MED, CAT, "hours?", "auto", False).candidates)
    pii_plan = plan_route(BANK, CAT, "my card ...", "auto", has_pii=True)
    assert [m.name for m in pii_plan.candidates] == ["local-small"] and "PII" in pii_plan.reason


def test_explicit_model_policy():
    assert plan_route(SHOP, CAT, "hi", "large-alt", False).candidates[0].name == "large-alt"
    with pytest.raises(PolicyError) as e:
        plan_route(MED, CAT, "hi", "large-smart", False)
    assert e.value.status == 403
    with pytest.raises(PolicyError) as e:
        plan_route(SHOP, CAT, "hi", "gpt-9", False)
    assert e.value.status == 404


def test_quality_gate():
    assert assess_answer("I'm not sure about that.", False) == ["hedged"]
    assert assess_answer("", False)[0] == "empty"
    assert assess_answer("{bad", True) == ["invalid_json"]
    assert assess_answer('{"ok": 1}', True) == []


# ------------------------------------------------------------------ resilience
def test_circuit_breaker_state_machine():
    clock = FakeClock()
    b = CircuitBreaker(clock, failure_threshold=2, reset_timeout_s=10)
    b.record_failure()
    assert b.state == CLOSED
    b.record_failure()
    assert b.state == OPEN and not b.allow()
    clock.advance(10)
    assert b.allow() and b.state == HALF_OPEN
    assert not b.allow()  # only ONE probe while half-open
    b.record_failure()
    assert b.state == OPEN  # failed probe re-opens immediately
    clock.advance(10)
    assert b.allow()
    b.record_success()
    assert b.state == CLOSED and b.allow()


async def test_retries_use_bounded_full_jitter():
    delays, calls = [], []

    async def sleep(s):
        delays.append(s)

    async def flaky():
        calls.append(1)
        if len(calls) < 4:
            raise TimeoutError()
        return "ok"

    out = await with_retries(flaky, attempts=4, is_retryable=lambda e: True, base_s=0.1, max_s=0.25,
                             sleep=sleep, rng=random.Random(1))
    assert out == "ok" and len(delays) == 3
    assert all(0 <= d <= cap for d, cap in zip(delays, [0.1, 0.2, 0.25], strict=True))


async def test_non_retryable_errors_are_not_retried():
    calls = []

    async def bad():
        calls.append(1)
        raise ValueError("400 bad request")

    with pytest.raises(ValueError):
        await with_retries(bad, attempts=5, is_retryable=lambda e: False)
    assert len(calls) == 1


# ------------------------------------------------------------------ PII
def test_redaction_and_luhn():
    text, found = redact("mail jo@x.com, ssn 123-45-6789, card 4111 1111 1111 1111, call 555-123-4567, "
                         "order 1234567890123")
    assert found == {"CARD": 1, "SSN": 1, "EMAIL": 1, "PHONE": 1}
    assert "1234567890123" in text  # fails Luhn -> not a card
    assert luhn_valid("4111111111111111") and not luhn_valid("4111111111111112")
