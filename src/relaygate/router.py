"""Cost-aware routing: pick the cheapest model tier likely to answer well, within policy.

Cascade strategy (cf. "Cluster, Route, Escalate", arXiv 2606.27457):
  complexity < LARGE_AT  -> small model first; if the answer fails a quality check,
                            ESCALATE to the large tier (you pay for both calls).
  complexity >= LARGE_AT -> large model directly (skip a wasted small call).
Policy always wins over cost: allowed locations, PII rules, explicit model requests.
"""

import json
import re
from dataclasses import dataclass

from relaygate.catalog import Catalog, ModelSpec
from relaygate.tenants import TenantPolicy
from relaygate.util import estimate_tokens

LARGE_AT = 0.55
_REASONING = ("why", "explain", "compare", "analy", "prove", "design", "trade-off", "tradeoff", "step by step",
              "debug", "optimi", "architect", "derive", "evaluate")
_CODE = re.compile(r"```|\bdef \w+\(|\bclass \w+|\bselect .+ from\b", re.IGNORECASE | re.DOTALL)
_HEDGES = ("i'm not sure", "i am not sure", "i don't know", "i do not know", "cannot help with", "unable to answer")


def complexity(text: str) -> float:
    """Cheap, explainable 0..1 difficulty score. Interview note: production routers
    often use a small trained classifier instead (see LLMRouterBench, arXiv 2601.07206),
    but must beat this kind of baseline to be worth their latency."""
    t = text.lower()
    score = min(estimate_tokens(text) / 500, 0.3)
    score += 0.3 * min(sum(k in t for k in _REASONING), 2)
    if _CODE.search(text):
        score += 0.2
    if text.count("?") > 1:
        score += 0.1
    return round(min(score, 1.0), 3)


def assess_answer(answer: str, json_mode: bool) -> list[str]:
    """Quality gate used for escalation and for "don't cache bad answers"."""
    problems = []
    a = answer.strip()
    if not a:
        problems.append("empty")
    if any(h in a.lower() for h in _HEDGES):
        problems.append("hedged")
    if json_mode:
        try:
            json.loads(a)
        except ValueError:
            problems.append("invalid_json")
    return problems


class PolicyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


@dataclass
class RoutePlan:
    tier: str
    candidates: list[ModelSpec]  # primary + same-tier fallbacks, in order
    escalation: list[ModelSpec]  # large-tier chain used if the answer fails the quality gate
    reason: str
    complexity: float
    locations: frozenset[str]


def plan_route(tenant: TenantPolicy, catalog: Catalog, prompt: str, requested: str, has_pii: bool) -> RoutePlan:
    locs = set(tenant.allowed_locations)
    if has_pii and tenant.pii_mode == "local_only":
        locs &= {"local"}
    c = complexity(prompt)
    if requested != "auto":
        spec = catalog.get(requested)
        if spec is None:
            raise PolicyError(404, "model_not_found", f"unknown model '{requested}'")
        if spec.location not in locs:
            why = " (request contains PII)" if has_pii and tenant.pii_mode == "local_only" else ""
            raise PolicyError(403, "model_not_allowed", f"model '{requested}' is not allowed for this tenant{why}")
        return RoutePlan(spec.tier, [spec], [], "explicit model", c, frozenset(locs))

    if tenant.routing == "quality":
        tier, reason = "large", "tenant policy: quality"
    elif c >= LARGE_AT:
        tier, reason = "large", f"complexity {c} >= {LARGE_AT}"
    else:
        tier, reason = "small", f"complexity {c} < {LARGE_AT}"
    cands = catalog.for_tier(tier, locs)
    esc = catalog.for_tier("large", locs) if tier == "small" and tenant.escalation else []
    if not cands:
        cands, esc = catalog.for_tier("large", locs), []
    if not cands:
        raise PolicyError(403, "no_allowed_model", "no model satisfies this tenant's data policy")
    if has_pii and tenant.pii_mode == "local_only":
        reason += "; PII -> local models only"
    return RoutePlan(tier, cands, esc, reason, c, frozenset(locs))
