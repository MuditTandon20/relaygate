# 04 — Architecture Decision Records

Format: **Decision → Why → Rejected → Cost we accept → 🎓 one-liner for interviews**

### ADR-001 Build a gateway (infra) rather than another LLM app
**Why:** projects #1 (evals) and #2 (agents) were app-layer; the market rewards engineers
who make AI *operable*: cost, reliability, governance. Every component is a classic
system-design topic. 🎓 "I wanted to understand what LiteLLM/Portkey do inside."

### ADR-002 OpenAI-compatible API surface
**Why:** de-facto standard; any SDK can switch by changing `base_url`. **Rejected:** custom
API (adoption friction). **Cost:** we inherit its quirks (e.g. `max_tokens` semantics).

### ADR-003 Virtual keys, stored as SHA-256 hashes
**Why:** provider keys stay on the server; per-tenant revocation; a leaked config does not
leak usable keys. **Rejected:** passing provider keys through. **Cost:** lost key = re-issue.
Plain SHA-256 is fine for high-entropy random keys (not for human passwords → bcrypt/argon2).

### ADR-004 Policy before cost
**Why:** a cheaper model that breaks data residency is not "cheaper", it is a breach.
`plan_route` filters by location/PII first, then optimises cost. Explicit model requests
cannot bypass policy (403). 🎓 "Governance constraints are hard filters, cost is the objective."

### ADR-005 Small-first cascade with a quality gate
**Why:** most traffic is easy; large models cost ~20× more. **Rejected:** always-large
(cost), small-only (quality), learned router (needs data; LLMRouterBench shows many don't
beat simple baselines). **Cost:** escalated requests pay twice + extra latency; the gate is
heuristic. Measured: routing alone saves 93% on the benchmark.

### ADR-006 Semantic cache with an entity guard
**Why:** threshold-only caches serve wrong answers (vCache). Ablation: without the guard
19/400 responses were someone else's answer; with it 0, at the cost of 7 extra misses.
**Rejected:** exact-only cache (misses paraphrases), threshold-only (unsafe).
**Cost:** the guard is lexical; meaning-changing words without digits/negation (e.g.
"express" vs "standard") still rely on the threshold → a verifier model is the v4 step.

### ADR-007 Never cache: PII, multi-turn, high temperature, failed answers
**Why:** privacy (never replay one user's data to another), correctness (context-dependent
answers), intent (temperature > 0.3 asks for variety), quality.

### ADR-008 TTL + tag invalidation for staleness
**Why:** similarity never decays. Ablation: no invalidation → 3 stale hits after a rate
change. **Cost:** someone must call the hook when data changes (an ops/runbook dependency).

### ADR-009 Token bucket, RPM *and* TPM
**Why:** providers limit both; one huge prompt can exhaust capacity while RPM looks fine.
Check both before taking either. **Rejected:** fixed window (burst at boundaries), sliding
log (memory per request).

### ADR-010 Budgets: reserve worst case → settle actual
**Why:** check-then-charge overspends under concurrency (test with 50 parallel requests).
**Cost:** reservations temporarily block budget headroom (over-reservation when
`max_tokens` is set high) — callers are incentivised to set realistic `max_tokens`.

### ADR-011 Retries + circuit breaker + fallback chain
**Why:** retries fix blips; breakers stop hammering a dead provider and fail fast; chains
keep serving. Only retry retryable errors (429/5xx/timeouts), never 4xx.

### ADR-012 Integer micro-dollars
**Why:** per-call costs are fractions of a cent; floats drift over millions of additions;
`ceil` so rounding never under-bills.

### ADR-013 Streaming: decide everything before the first byte
**Why:** once headers are sent, the status code is fixed. Fallback only before the first
token; no escalation while streaming; bill partial output on disconnect.

### ADR-014 Prices and tenants in config files
**Why:** price changes and new tenants are config changes, not deploys. Enabled models
without prices are refused at startup (fail fast instead of serving at $0).

### ADR-015 Offline mocks with fault injection + a replay benchmark with ablations
**Why:** deterministic tests of outage, timeout, mid-stream break; the benchmark proves
each component's value instead of claiming it. **Cost:** mock prices/verbosity drive the
savings number — it is a *relative* comparison, not a promise for your traffic.
