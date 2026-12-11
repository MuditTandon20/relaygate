# 02 — High-Level Design

## 1. Problem
Many teams call many LLM providers directly. Result: provider keys scattered in apps, no
spend control per team, every outage becomes an incident in every app, the same question
is paid for thousands of times, and nobody can enforce "patient data must not leave".
A gateway puts **one control point** between all apps and all models.

## 2. Requirements
**Functional:** OpenAI-compatible chat API (incl. streaming) · virtual API keys per tenant ·
model `auto` routing · semantic cache · rate limits · monthly budgets · per-tenant data
policies · failover · usage & metrics endpoints · cache invalidation.

**Non-functional**
| NFR | Target / mechanism |
|---|---|
| Overhead | single-digit ms p95 added (measured: ~0.5–2 ms p95 with zero-latency mock models, varies run to run) |
| Availability | survives a provider outage: retries → circuit breaker → fallback chain |
| Correctness of cache | 0 false hits, 0 stale hits on the replay benchmark (CI gate) |
| Cost | ≥60% savings vs always-large baseline on the benchmark (CI gate) |
| Isolation | tenants never share cache entries, budgets, or limits |
| Security | only hashed virtual keys stored; provider keys never reach clients |
| Observability | Prometheus metrics + OpenTelemetry traces with `gen_ai.*` attributes |

## 3. Context
```mermaid
flowchart LR
    subgraph Apps
      a1["Clinic app"]; a2["Bank chatbot"]; a3["Shop assistant"]
    end
    a1 & a2 & a3 -- "OpenAI-compatible HTTP<br/>virtual key" --> G["RelayGate"]
    G -- "provider key (server-side)" --> P1["Provider A (acme)"]
    G --> P2["Provider B (beta)"]
    G --> P3["Self-hosted models (local)"]
    G -. "/metrics" .-> Prom["Prometheus / Grafana"]
    G -. "OTLP spans" .-> Trace["Jaeger / Tempo"]
```

## 4. Request pipeline
```mermaid
flowchart TD
    A[auth: hashed virtual key] --> B[validate + PII scan]
    B --> C[route: policy first, then complexity]
    C --> D{rate limit<br/>RPM + TPM}
    D -- over --> X429[429 + Retry-After]
    D --> E{cache lookup<br/>exact → semantic → entity guard}
    E -- hit --> HIT[return, cost 0]
    E -- miss/bypass --> F{budget RESERVE<br/>worst case}
    F -- over --> X402[402]
    F --> G[call model: retries + circuit breaker + fallback chain]
    G -- all failed --> X503[503 + release reservation]
    G --> H{quality gate}
    H -- hedged/empty/bad JSON --> I[escalate to large tier]
    H -- ok --> J[SETTLE actual cost]
    I --> J
    J --> K[cache store if good + cacheable]
    K --> L[metrics + trace + response headers]
```

## 5. Key flows
**Cache hit:** auth → route → limit → exact/semantic hit → response (`x-relaygate-cache: hit-*`, cost 0).

**Escalation:** small model answers "I'm not sure" → quality gate → large model → you pay
both calls → only the good answer is cached.

**Provider outage:** first calls retry with jitter and fall back; after 3 failures the
breaker OPENS and later calls skip the provider instantly; after 15 s one HALF-OPEN probe
tests recovery.

**Streaming:** all checks + first token happen before HTTP headers are sent, so errors
still get proper status codes; fallback only before the first token; no escalation;
on client disconnect we stop generation and bill only what was produced.

## 6. Scaling path
| Stage | Change | Why |
|---|---|---|
| v1 (this repo) | single process, in-memory limiter/ledger/cache | zero infra, deterministic tests |
| v2 | Redis: token buckets via atomic Lua script, ledger counters, cache vectors (Redis vector search) | many gateway replicas share state |
| v3 | Postgres for spend ledger (source of truth) + async billing events (Kafka) | auditability, invoices, reconciliation with provider bills |
| v4 | real embedding model + ANN index; learned router trained on logged outcomes | better hit rate, better routing — evaluated with the same benchmark |
| v5 | per-region deployment, data-residency routing, adaptive (per-entry) cache thresholds à la vCache | global scale and compliance |

## 7. Failure modes
| Failure | Mitigation |
|---|---|
| Provider outage / overload (5xx, 529, timeouts) | retry w/ full jitter → circuit breaker → next model in chain |
| Bad request to provider (4xx) | not retried, not failed over (another model won't fix it) → 502 |
| Small model gives weak answer | quality gate → escalation; weak answers never cached |
| Cache serves wrong answer | entity guard, scope by system prompt/model, PII never cached |
| Cache serves stale answer | per-tenant TTL + tag invalidation hook |
| Budget overspend under concurrency | reserve worst case → settle actual |
| Noisy tenant | per-tenant RPM/TPM buckets |
| Gateway itself down | stateless design → horizontal replicas behind a load balancer (v2) |
