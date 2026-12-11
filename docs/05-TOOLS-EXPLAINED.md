# 05 — Every tool & concept, explained simply

**What** · **Analogy** · **In RelayGate** · **Interview Q → A**

---

## LLM gateway
**What:** a reverse proxy specialised for LLM traffic: auth, routing, caching, limits, billing, failover, telemetry.
**Analogy:** a company's travel desk: everyone books through it, it enforces policy, picks the cheapest valid option, and tracks spend.
**Q:** *Why not call providers directly?* → keys sprawl, no cost control, every outage hits every app, no central policy.

## FastAPI + asyncio
**What:** async Python web framework; one event loop handles thousands of concurrent requests that are mostly *waiting* on network I/O.
**Here:** `async def` all the way down to the provider call. **Q:** *Why async for a gateway?* → it's I/O bound: while one request waits 2 s for a model, the loop serves others. CPU-heavy work (embeddings at scale) would go to a worker pool.

## Server-Sent Events (SSE)
**What:** one-way HTTP stream of `data: …\n\n` lines; OpenAI uses it for token streaming, terminated by `data: [DONE]`.
**Q:** *SSE vs WebSocket?* → SSE is simpler (plain HTTP, auto-reconnect, proxies understand it) and we only need server→client.

## Token bucket
**What:** a bucket holds up to N tokens and refills at rate r; each request takes tokens; empty → wait.
**Analogy:** a turnstile that lets a small crowd through at once but limits the average flow.
**Q:** *Fixed window problem?* → 100/min windows allow 200 requests in 2 s around the boundary; buckets smooth that.

## 429 / Retry-After, 402, 413, 503
Standard signals clients can act on: back off (429 + Retry-After), top up budget (402), shrink request (413), try later (503 + Retry-After).

## Budget reservation (auth-and-capture)
**Analogy:** a hotel puts a hold on your card at check-in and charges the real amount at checkout.
**Q:** *Race condition?* → two requests both see "budget left" and both spend it; reserving atomically before the call prevents it.

## Semantic cache
**What:** reuse a previous answer when a new prompt *means* the same.
**Pieces:** embedding (text → vector), cosine similarity (angle between vectors), threshold, TTL, invalidation, entity guard.
**Q:** *Biggest risk?* → false hits: confidently serving the wrong answer. Second: staleness. Measure both.

## Embeddings & the hashing trick
**What:** our offline embedder hashes words, bigrams and character trigrams into a fixed 1024-d vector (no model download).
**Limit:** it knows spelling, not meaning ("shipping" vs "delivery" = 0). Production: a real embedding model behind the same `embed()` method.

## Model routing & cascades
**What:** choose a model per request. Cascade = try cheap first, escalate on a failed quality check.
**Q:** *How do you evaluate a router?* → replay real traffic, compare cost and quality vs the best-single-model baseline (most routers fail to beat it; LLMRouterBench).

## Circuit breaker
**Analogy:** your home fuse: after repeated faults it trips so the house doesn't burn; later you test it once before restoring power.
**States:** CLOSED → (N failures) OPEN → (timeout) HALF_OPEN → probe ok → CLOSED / probe fails → OPEN.

## Exponential backoff with full jitter
`sleep = random(0, min(cap, base·2^attempt))`. Jitter prevents the "thundering herd" where all clients retry at the same instant.

## Idempotency & retryability
Retry only what is safe and likely transient: timeouts, 429, 5xx. Never retry 400/401/403 — it will fail again and wastes budget.

## Prometheus
**What:** pull-based metrics: it scrapes `/metrics` text. Types: Counter (only goes up), Gauge (up/down), Histogram (buckets → percentiles).
**Q:** *Why not put request_id as a label?* → each value is a new time series → cardinality explosion.
**PromQL to know:** `sum(rate(relaygate_requests_total{cache=~"hit.*"}[5m])) / sum(rate(relaygate_requests_total[5m]))` = hit rate;
`histogram_quantile(0.95, sum by (le) (rate(relaygate_request_seconds_bucket[5m])))` = p95.

## OpenTelemetry traces
One trace per request: `gateway.chat` → `chat small-fast` (→ retries visible as attempts). `gen_ai.*` attributes are the (experimental) GenAI semantic conventions.

## PII redaction & Luhn
Regex for structured PII + the Luhn checksum to avoid redacting random 16-digit ids. Policy decides: redact (ShopFast), pin to local (NorthBank), or local-only tenant (MediClinic).

## Anthropic SDK (optional provider)
`AsyncAnthropic().messages.create(model, max_tokens, system, messages)`; streaming via `messages.stream(...)` → `text_stream` + `get_final_message()` for exact usage. `stop_reason == "refusal"` mapped to empty text → quality gate → escalation. Errors mapped to retryable (429/5xx/529/connection) vs not (4xx). Auth on the gateway host only (`ant auth login` or `ANTHROPIC_API_KEY`).

## pytest + FakeClock + fault injection
Time-based logic tested by moving a fake clock; outages simulated by flags on `MockProvider` (`down`, `fail_next`, `hang`, `break_stream_after`). Tests run in ~3 s with no network.
