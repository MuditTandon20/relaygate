# RelayGate 🚦 — multi-tenant LLM gateway

**Healthcare × FinTech × E-commerce.** An OpenAI-compatible gateway that sits between
your apps and your LLM providers: picks the cheapest capable model, caches answers
*safely*, enforces rate limits, budgets and data policies, and keeps serving when a
provider goes down.

```
POST /v1/chat/completions  {"model":"auto", ...}
x-relaygate-model: small-fast      x-relaygate-cache: hit-semantic
x-relaygate-cost-micros: 0         x-relaygate-escalated: false
```

## Benchmark (replay of 400 mixed requests, mock prices)
| | always-large baseline | routing only | **RelayGate** | without entity guard | without invalidation |
|---|---|---|---|---|---|
| cost saved | 0% | 93.1% | **98.3%** | 98.3% | 98.3% |
| cache hit rate | – | – | 65.8% | 67.5% | 65.8% |
| **wrong answers from cache** | – | – | **0** | **19** | 0 |
| **stale answers** | – | – | **0** | 0 | **3** |

The ablations are the point: each safety mechanism is *measured*, not claimed.
Savings depend on your price ratio and traffic; mock prices are illustrative.
Run it with `relaygate-bench`; CI fails if false/stale hits > 0 or savings < 60%.

## Features
| Area | What |
|---|---|
| API | OpenAI-compatible `/v1/chat/completions` (+ SSE streaming), `/v1/models`, `/v1/usage` |
| Tenancy | hashed virtual keys; per-tenant policy, limits, budgets, cache namespace |
| Policy | MediClinic → local models only · NorthBank → PII pinned to local · ShopFast → PII redacted |
| Routing | complexity-based tier, small-first cascade, quality gate → escalation |
| Cache | exact + semantic, entity guard (ids/numbers/negation), TTL, tag invalidation, LRU |
| Limits | token buckets for requests/min **and** tokens/min → 429 + Retry-After |
| Budgets | integer micro-dollars, reserve worst case → settle actual → 402 |
| Resilience | full-jitter retries, circuit breaker per provider, fallback chains, timeouts |
| Observability | Prometheus `/metrics`, OpenTelemetry spans with `gen_ai.*` attributes |
| Providers | deterministic mocks with fault injection; real Claude via the official SDK (optional) |

## Quick start (offline, no keys)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest
```
```powershell
relaygate-bench
```
```powershell
uvicorn relaygate.api:create_app --factory --reload
```
Dev/test keys (only their SHA-256 hashes are in `tenants.json`):
`rg-dev-shopfast-4d8e`, `rg-dev-northbank-91c2`, `rg-dev-mediclinic-7f3a`.

Use any OpenAI SDK by pointing `base_url` at `http://localhost:8000/v1`.

Chaos demo (dev only): set `$env:RELAYGATE_ENABLE_CHAOS = "1"`, start the server, then
`POST /admin/chaos {"provider":"acme","down":true}` and watch `/healthz` circuits and
`x-relaygate-model` switch to the fallback.

### Real Claude models (optional)
```powershell
pip install -e ".[llm]"
```
Copy `src/relaygate/data/models.json`, set `enabled: true` and prices from your current
price sheet for `claude-haiku-5-5` / `claude-opus-5-5`, set `RELAYGATE_MODELS_FILE` to the
copy, then authenticate on the gateway host with `ant auth login` (or set `ANTHROPIC_API_KEY`).

## Docs — read in order
| # | Doc | |
|---|---|---|
| 01 | [Research](docs/01-RESEARCH.md) | market + arXiv findings, with sources |
| 02 | [HLD](docs/02-HLD.md) | requirements, pipeline diagram, flows, scaling path, failure modes |
| 03 | [LLD](docs/03-LLD.md) | modules, algorithms (token bucket, reservation, cache, routing, breaker), API |
| 04 | [Decisions](docs/04-DECISIONS.md) | 15 ADRs with alternatives and trade-offs |
| 05 | [Tools explained](docs/05-TOOLS-EXPLAINED.md) | each concept simply + interview Q&A |
| 06 | [Debugging playbook](docs/06-DEBUGGING-PLAYBOOK.md) | 14 scenarios, 4 real ones from this build |
| 07 | [Interview prep](docs/07-INTERVIEW-PREP.md) | pitch, whiteboard, 16 Q&As, résumé bullets |

## Status
60 tests · 95% coverage · lint clean · benchmark gates pass. Educational project; mock
providers and prices are simulated.

## License
MIT
