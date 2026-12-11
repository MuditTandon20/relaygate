# 01 — Research: why an LLM gateway, why now (Dec 2026)

Vendor blogs dominate this topic, so claims below are labelled with their source type.

## Market signals
| Signal | Finding | Source (type) |
|---|---|---|
| Infra skills rising | The skills gaining the most demand and value are the ones that make AI "core infrastructure"; cost reduction and drift management will be rewarded disproportionately | [Dice](https://www.dice.com/career-advice/ai-related-jobs-top-linkedins-fastest-growing-roles-list-for-2026) (career site) |
| What postings ask for | Analysis of ~3,449 AI-engineer postings (May 2026): LLM application stack 86%, tools & infrastructure 67% | [DEV analysis](https://dev.to/gnana_6392e836fd500a957dc/ai-engineer-skills-companies-want-in-2026-3449-posting-analysis-5f9l) (independent blog) |
| LinkedIn | AI engineering tops the list of in-demand skills | [Yahoo Finance / LinkedIn](https://finance.yahoo.com/news/ai-engineering-tops-list-demand-160600138.html) |
| Why gateways exist | At high enterprise adoption, direct provider integrations break down: inconsistent rate limits, cascading outages, unattributable token spend | [DEV comparison](https://dev.to/deeptishuklatfy/top-5-ai-gateway-companies-in-2026-ranked-for-enterprise-teams-3hi6) (vendor-authored) |
| Commoditisation | Basic routing/logging is commoditised; differentiation moved to governance and deployment model | [TrueFoundry](https://www.truefoundry.com/de/blog/best-ai-gateway-for-enterprise-teams) (vendor) |
| Real products | LiteLLM (OSS), Portkey (acquired by Palo Alto Networks, May 2026), Kong AI Gateway, Cloudflare AI Gateway | [Arize comparison](https://arize.com/resources/best-llm-gateways-comparison/), [Atlan](https://atlan.com/know/litellm-vs-portkey-vs-bedrock-gateway/) |
| Supply-chain lesson | LiteLLM versions 1.82.7/1.82.8 were compromised on PyPI in March 2026 → pin & verify dependencies | [DEV comparison](https://dev.to/sahajmeet_kaur_/the-best-llm-gateways-in-2026-litellm-portkey-cloudflare-kong-and-truefoundry-compared-3fbp) |

**Takeaway:** companies already *use* gateways; engineers who understand what is inside one
(rate limiting, budgets, caching safety, routing, failover, observability) are rarer. This
project is the "build it yourself to understand it" version — and every component is a
classic system-design interview topic.

## Research papers applied
| Paper | Finding | What RelayGate does |
|---|---|---|
| [Smart Model Routing for Order-of-Magnitude Cost Reduction (2611.15911)](https://arxiv.org/pdf/2611.15911) | A cache in front of a router removes easy queries; in replay, high-similarity hits (0.98) were *wrong* when source values had changed | Staleness measured explicitly (`stale_hits`), TTL + tag invalidation; ablation `no_invalidation` → 3 stale hits |
| [vCache: Verified Semantic Prompt Caching (2502.03771)](https://arxiv.org/html/2502.03771v5) | Correct and incorrect hits have overlapping similarity distributions → fixed thresholds are unreliable | Entity guard on top of the threshold; ablation `no_entity_guard` → 19 false hits |
| [Cluster, Route, Escalate (2606.27457)](https://arxiv.org/abs/2606.27457) | Route under a cost budget, escalate when a quality check flags the output | small-first cascade with a quality gate and escalation |
| [LLMRouterBench (2601.07206)](https://arxiv.org/html/2601.07206) | Many routers don't beat simple baselines under unified evaluation | Start with an explainable heuristic router + a benchmark harness to compare any future learned router |
| [R2-Router (2602.02823)](https://arxiv.org/html/2602.02823) | Quality depends on output length; model each LLM as a quality-cost curve | Budget reservation uses `max_tokens`, the cost driver the caller controls |
| [vLLM Semantic Router (2603.04444)](https://arxiv.org/html/2603.04444v1) | Signal-driven routing with safety plugins | Policy (data location, PII) is applied before cost optimisation |

## Practitioner sources on semantic caching
* Threshold trade-off (tight → few hits, loose → false positives): [Vercel guide](https://vercel.com/i/semantic-caching-llm-apps)
* Staleness: similarity never decays; use TTL + invalidation: [DZone](https://dzone.com/articles/llm-semantic-caching), [Arize glossary](https://arize.com/glossary/semantic-caching/)
* Cheap verification step for loose matches: [OpenRouter](https://openrouter.ai/blog/tutorials/semantic-caching/)

## Why 3 industries
| Tenant | Industry | Policy that the gateway enforces |
|---|---|---|
| MediClinic | Healthcare | PHI never leaves → **local models only** |
| NorthBank | FinTech | Requests with PII pinned to local models; short TTL; tag invalidation when rates change |
| ShopFast | E-commerce | Cost first: aggressive caching, PII redacted before external models |

One system, three very different compliance and cost profiles — the same situation a
platform team at a real company faces.
