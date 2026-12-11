# 07 — Interview Prep

## 1. 60-second pitch
> "RelayGate is a multi-tenant LLM gateway with an OpenAI-compatible API. It serves
> healthcare, fintech and e-commerce tenants with different data policies: patient data
> stays on self-hosted models, bank requests containing PII are pinned locally, shop
> traffic is cost-optimised. It routes each request to the cheapest capable model and
> escalates when a quality gate fails, caches semantically with an entity guard so
> 'order 1001' never gets 'order 1002's answer, enforces per-tenant RPM/TPM limits and
> monthly budgets with reserve-and-settle accounting, and survives outages with jittered
> retries, circuit breakers and fallback chains. A replay benchmark with ablations proves
> each piece: 98% cost reduction vs always-large on mock prices, and zero false or stale
> cache hits, where removing the entity guard causes 19 wrong answers."

## 2. Whiteboard (3 minutes)
`client → auth → policy/route → rate limit → cache → budget reserve → [retry ⟲ breaker → fallback] → quality gate → escalate? → settle → cache store → metrics`

## 3. Questions & answers
**System design**
1. *Design a rate limiter for an LLM API.* — token bucket per tenant for requests AND tokens; check both before taking; Redis + Lua for multi-node; return 429 + Retry-After.
2. *How do you stop a tenant overspending under concurrency?* — reserve worst case atomically, settle actual; atomic across replicas needs Redis/DB.
3. *Provider goes down. What happens?* — retries (jittered) → breaker opens after 3 failures → requests skip it instantly → fallback model → half-open probe after 15 s.
4. *Why not retry everything?* — 4xx won't succeed; retry storms amplify outages.
5. *How would you scale to 10k RPS?* — stateless replicas, Redis for limits/ledger/cache, async billing events, ANN index for the cache.

**LLM-specific**
6. *How does semantic caching go wrong?* — false hits (similar ≠ same) and staleness; measured both; entity guard + TTL + tag invalidation; per-tenant scope; never cache PII.
7. *How do you pick the model?* — policy filters first; heuristic complexity; cascade with quality gate; evaluate router vs best-single-model baseline.
8. *Streaming complications?* — status fixed after first byte; fallback only before first token; no escalation; bill partial output; SSE error events.
9. *How do you count tokens before calling?* — estimate (~4 chars/token) for limits/reservations; bill from provider `usage`.

**Reliability / QA**
10. *How do you test time-based code?* — inject a clock; FakeClock advances time; no sleeps.
11. *How do you test an outage?* — fault-injecting mock provider: down, fail_next, hang (timeout), break mid-stream.
12. *How do you know the cache is safe?* — replay benchmark with trap pairs; `false_hits == 0` as CI gate; ablation proves the guard matters.
13. *Tell me about a bug.* — Playbook §1: 92% savings hid a cache that stored entries into a copy; counters disagreed; one-line fix + regression test.

**Security / compliance**
14. *Where do provider keys live?* — only on the gateway; tenants get virtual keys stored as SHA-256 hashes.
15. *HIPAA-style requirement?* — location policy: healthcare tenant can only reach local models; explicit model requests can't bypass it (403).

**Observability**
16. *Which metrics would you alert on?* — 5xx/503 rate, p95 latency, circuit_open, escalation rate, spend vs budget burn rate, cache hit-rate drop.

## 4. Numbers to remember (benchmark, 400 requests, mock prices)
| | baseline | routing only | full RelayGate | no entity guard | no invalidation |
|---|---|---|---|---|---|
| savings | 0% | 93.1% | **98.3%** | 98.3% | 98.3% |
| cache hit rate | – | – | 65.8% | 67.5% | 65.8% |
| false hits | 0 | 0 | **0** | **19** | 0 |
| stale hits | 0 | 0 | **0** | 0 | **3** |
Say clearly: savings depend on the price ratio and traffic; the *relative* lessons transfer.

## 5. Résumé bullets
- Built **RelayGate**, a multi-tenant, OpenAI-compatible LLM gateway (FastAPI, asyncio, Prometheus, OpenTelemetry) with per-tenant data-residency/PII policies for healthcare, fintech and e-commerce.
- Implemented cost-aware routing with quality-gated escalation and a semantic cache with an entity guard; replay benchmark showed 98% cost reduction vs an always-large baseline with zero false/stale hits (ablation without guard: 19 wrong answers).
- Engineered reliability: token-bucket RPM/TPM limits, reserve-and-settle budgets safe under concurrency, jittered retries, circuit breakers and fallback chains; SSE streaming with partial billing.
- 60+ deterministic tests (fake clock, fault-injecting providers) at 95% coverage; benchmark safety gates in CI.

## 6. Extensions (each = new talking point)
1. Redis-backed limiter/ledger/cache + docker-compose with 3 replicas (prove §6 of the playbook).
2. Real embeddings (sentence-transformers) + re-calibrate thresholds on the benchmark.
3. Verifier model for loose cache matches; adaptive per-entry thresholds (vCache).
4. Learned router trained on logged escalations; compare to the heuristic.
5. Grafana dashboard JSON + alert rules.
6. Load test with Locust/k6: p95 overhead under 500 RPS.
