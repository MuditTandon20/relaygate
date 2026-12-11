# 03 — Low-Level Design

## 1. Modules
```
src/relaygate/
├── schemas.py     # OpenAI-compatible ChatRequest/Message (pydantic validation → 422)
├── tenants.py     # TenantPolicy, hashed virtual keys, registry (data/tenants.json)
├── catalog.py     # ModelSpec (tier, location, priority, price in micros), data/models.json
├── guard.py       # PII scan/redact (cards w/ Luhn, SSN, email, phone)
├── router.py      # complexity score, plan_route (policy → tier → chains), quality gate
├── ratelimit.py   # TokenBucket, RateLimiter (RPM + TPM, check-both-then-take)
├── budget.py      # BudgetLedger: reserve / settle / release, per tenant per month
├── cache.py       # HashingEmbedder, normalize, fingerprint, SemanticCache (TTL, tags, LRU)
├── resilience.py  # CircuitBreaker, with_retries (full jitter)
├── providers.py   # Provider protocol, MockProvider (fault injection), AnthropicProvider
├── telemetry.py   # Prometheus Metrics (own registry), OTel tracer + span()
├── gateway.py     # Gateway pipeline: chat(), open_stream(), _relay()
├── api.py         # FastAPI routes + SSE formatting
└── bench.py       # replay benchmark + ablations + CI gates
```
Every time-dependent component takes a `Clock`; tests use `FakeClock` (no sleeping).

## 2. Data model
```mermaid
classDiagram
    class TenantPolicy { id; allowed_locations; pii_mode; cache_enabled; cache_ttl_s; cache_threshold; rpm; tpm; monthly_budget_micros; routing; escalation }
    class ModelSpec { name; provider; tier; location; priority; in/out_micros_per_mtok; cost_micros() }
    class RoutePlan { tier; candidates; escalation; reason; complexity }
    class CacheEntry { id; scope; norm; vec; fp; text; model; expires; tags; hits; last_used }
    class Reservation { id; tenant; month; micros; open }
    TenantPolicy --> RoutePlan : plan_route()
    ModelSpec --> RoutePlan
```

## 3. Algorithms
### 3.1 Token bucket (per tenant, two buckets)
```
refill: tokens = min(capacity, tokens + (now - updated) * rate)
wait(n): 0 if tokens ≥ n; (n - tokens)/rate otherwise; ∞ if n > capacity → 413
admit: wait = max(req.wait(1), tok.wait(input_est + max_tokens)); take both only if wait == 0
```
### 3.2 Budget
```
reserve(worst) : spent + reserved + worst ≤ budget else 402
worst          = max_cost(candidates, est_in, max_tokens) + max_cost(escalation, …)
settle(actual) : reserved -= worst; spent += actual   (idempotent)
```
### 3.3 Semantic cache lookup
```
scope   = requested_model | sha256(system_prompt)
1. drop expired entries (TTL)
2. exact: normalize(prompt) == entry.norm             → hit-exact
3. sims = E · embed(prompt)   (unit vectors → dot = cosine)
4. for entries by sim desc while sim ≥ threshold:
       if fingerprint(entry) == fingerprint(prompt)   → hit-semantic
       else                                           → entity_guard_rejected, keep looking
5. miss
fingerprint = (tokens containing digits ∪ "quoted strings", has_negation)
cacheable   = cache on ∧ no PII ∧ single-turn ∧ temperature ≤ 0.3
store only if the answer passed the quality gate
```
### 3.4 Routing
```
complexity = min(tokens/500, .3) + .3·min(#reasoning keywords, 2) + .2·[code] + .1·[>1 question]
locations  = tenant.allowed − {external} if PII ∧ pii_mode = local_only
tier       = large if routing=quality ∨ complexity ≥ 0.55 else small
chain      = models(tier, locations) by priority; escalation = models(large) if tier = small
```
### 3.5 Resilience
```
per model in chain:
  if breaker.open → skip
  with_retries(attempt, attempts=2, retry only 429/5xx/timeout, sleep=U(0, min(2, .2·2^i)))
  each attempt: success → breaker.close ; retryable failure → breaker.failures++ (≥3 → OPEN)
  non-retryable (4xx) → stop, 502
OPEN --15s--> HALF_OPEN (1 probe) --ok--> CLOSED / --fail--> OPEN
```

## 4. API
| Method | Path | Notes |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI shape; `model:"auto"`; `stream:true` → SSE; `metadata.cache_tags` |
| GET | `/v1/models` | models the tenant may use |
| GET | `/v1/usage` | spend, reserved, remaining, cache stats |
| POST | `/v1/cache/invalidate` | `{"tag":"rates"}` |
| GET | `/metrics` | Prometheus text format |
| GET | `/healthz` | status + circuit states |
| POST | `/admin/chaos` | **dev only** (`RELAYGATE_ENABLE_CHAOS=1`): take a mock provider down |

Errors: `{"error":{"type","message"}}` with 400/401/402/403/404/413/422/429/502/503.
Response headers: `x-request-id`, `x-relaygate-model`, `x-relaygate-cache`,
`x-relaygate-cost-micros`, `x-relaygate-escalated`, `x-relaygate-cache-entry`.

## 5. Concurrency model
One asyncio event loop. The budget check-and-reserve and the token-bucket check-and-take
contain **no `await`**, so they are atomic with respect to other coroutines. With
multiple processes/replicas this guarantee disappears → Redis Lua script / DB
transaction in v2 (see Playbook §6).

## 6. Observability
Metrics: `relaygate_requests_total{tenant,status,cache}`, `relaygate_request_seconds`,
`relaygate_cost_usd_micros_total{tenant,model}`, `relaygate_tokens_total`,
`relaygate_escalations_total`, `relaygate_fallbacks_total`, `relaygate_circuit_open`.
Traces: `gateway.chat` → `chat <model>` with `gen_ai.operation.name`,
`gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens/output_tokens`.
