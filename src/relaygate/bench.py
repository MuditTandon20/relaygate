"""Replay benchmark: does the gateway save money WITHOUT serving wrong answers?

Replays a seeded, mixed workload (3 tenants, 3 industries) twice:
  * baseline  - every request goes to the tenant's best large model, no cache
  * relaygate - routing + escalation + semantic cache + policies
and reports cost, cache behaviour and SAFETY metrics:
  * false_hits - a cache hit whose stored answer belongs to a DIFFERENT intent
  * stale_hits - a hit created before its data changed ("rates changed" event)
  * bad_answers - final answers that fail the quality gate
Arxiv 2611.15911 warns that a cache in front of a router removes the easy queries,
and that high-similarity hits can still be wrong when source data changed; both are
measured here instead of assumed.
"""

import argparse
import asyncio
import dataclasses
import json
import random
import sys
import time

from relaygate.gateway import Gateway, build_gateway
from relaygate.router import assess_answer
from relaygate.schemas import ChatRequest
from relaygate.util import FakeClock

LONG = (" I have been a customer for years, ordered several times this month, contacted support twice, "
        "and read the help center article twice, but it did not cover my particular situation at all.")

INTENTS: dict[str, tuple[str, list[str], list[str]]] = {
    # intent: (tenant, phrasings, cache tags)
    "returns": ("shopfast", ["What is your return policy?", "what's your return policy",
                             "Hi! Quick question: what is your return policy? Thanks",
                             "Return policy - what is it?"], []),
    "ship_time": ("shopfast", ["How long does standard shipping take?", "how long does standard shipping take",
                               "Standard shipping - how long does it take?"], []),
    # Trap pairs: similarity 0.89-0.90, ABOVE ShopFast's 0.88 threshold, but different meaning.
    "receipt_needed": ("shopfast", ["Do I need a receipt to return an item?"], []),
    "receipt_not_needed": ("shopfast", ["Do I not need a receipt to return an item?"], []),  # negation trap
    "tv55_stock": ("shopfast", ["Is the 55 inch Samsung QLED TV in stock at the downtown store?"], ["stock"]),
    "tv65_stock": ("shopfast", ["Is the 65 inch Samsung QLED TV in stock at the downtown store?"], ["stock"]),
    **{f"addr{n}": ("shopfast", [f"Can I change the delivery address for order ORD-{n} after it has shipped from "
                                 "the warehouse?"], []) for n in range(1001, 1007)},  # id traps
    "ship_compare": ("shopfast", ["Compare and explain the trade-offs between express and standard shipping."], []),
    "refund_story": ("shopfast", ["Explain my refund status." + LONG], []),  # escalation band
    "pii_address": ("shopfast", ["My email is jo.doe@example.com, please update my delivery address."], []),
    "rates": ("northbank", ["What is the savings account interest rate?", "what's the savings account interest rate",
                            "Savings account interest rate - what is it?"], ["rates"]),
    "pw_reset": ("northbank", ["How do I reset my online banking password?",
                               "how do i reset my online banking password"], []),
    "card_declined": ("northbank", ["My card 4111 1111 1111 1111 was declined at checkout, what happened?"], []),
    "loan_design": ("northbank", ["Compare fixed and variable mortgages and explain the trade-offs step by step."], []),
    "hours": ("mediclinic", ["What are the clinic opening hours?", "what are the clinic opening hours",
                             "Clinic opening hours - what are they?"], []),
    "booking": ("mediclinic", ["How do I book an appointment?", "how do i book an appointment"], []),
    "triage": ("mediclinic", ["Explain the difference between urgent care and the emergency department and "
                              "compare when to use each."], []),
}
WEIGHTS = {"returns": 30, "ship_time": 20, "rates": 20, "hours": 20, "booking": 10, "pw_reset": 10}
LONG_TAIL_SHARE = 0.45  # share of traffic that is (mostly) unique questions: real traffic has a long tail
_PRODUCTS = ["blender", "air fryer", "standing desk", "running shoe", "office chair", "kettle", "backpack", "monitor",
             "vacuum", "rice cooker", "yoga mat", "desk lamp", "hoodie", "coffee grinder", "router", "webcam"]
_ATTRS = ["come in black", "have a warranty", "ship to Canada", "include a charger", "come in size large",
          "work with 220V power", "have a student discount", "come gift wrapped", "fit in a small apartment"]


def workload(n: int, seed: int) -> list[tuple[str, str, str, list[str]]]:
    rng = random.Random(seed)
    names = list(INTENTS)
    weights = [WEIGHTS.get(k, 3) for k in names]
    out = []
    for _ in range(n):
        if rng.random() < LONG_TAIL_SHARE:
            p, a = rng.choice(_PRODUCTS), rng.choice(_ATTRS)
            out.append(("shopfast", f"tail:{p}:{a}", f"Does the {p} {a}?", []))
            continue
        intent = rng.choices(names, weights)[0]
        tenant, phrasings, tags = INTENTS[intent]
        out.append((tenant, intent, rng.choice(phrasings), tags))
    return out


VARIANTS = {
    # name: (tenant overrides, entity guard on?, invalidate on data change?)
    "baseline": ({"routing": "quality", "cache_enabled": False, "escalation": False}, True, True),
    "routing_only": ({"cache_enabled": False}, True, True),
    "no_entity_guard": ({}, False, True),
    "no_invalidation": ({}, True, False),
    "relaygate": ({}, True, True),
}


def _variant(clock: FakeClock, name: str) -> Gateway:
    overrides, guard, _ = VARIANTS[name]
    gw = build_gateway(clock)
    gw.cache.entity_guard = guard
    for k, t in gw.registry.tenants.items():  # lift rate limits: this run measures economics, not throttling
        gw.registry.tenants[k] = dataclasses.replace(t, rpm=10**6, tpm=10**9, **overrides)
    return gw


async def run(gw: Gateway, clock: FakeClock, items, rates_change_at: int, invalidate: bool = True) -> dict:
    origin: dict[str, tuple[str, int]] = {}  # cache entry id -> (intent, created at index)
    m = {"requests": 0, "cost_micros": 0, "hits": 0, "false_hits": 0, "stale_hits": 0, "bad_answers": 0,
         "escalations": 0, "large_calls": 0, "small_calls": 0, "latency_ms": []}
    for i, (tenant_id, intent, text, tags) in enumerate(items):
        if i == rates_change_at and invalidate:  # bank changes its rates; the runbook invalidates the tag
            gw.cache.invalidate("northbank", "rates")
        clock.advance(1.0)
        tenant = gw.registry.tenants[tenant_id]
        req = ChatRequest(messages=[{"role": "user", "content": text}], temperature=0, max_tokens=256,
                          metadata={"cache_tags": tags})
        t0 = time.perf_counter()
        r = await gw.chat(tenant, req)
        m["latency_ms"].append((time.perf_counter() - t0) * 1000)
        m["requests"] += 1
        m["cost_micros"] += r.cost_micros
        m["escalations"] += r.escalated
        m["bad_answers"] += bool(assess_answer(r.text, False))
        if r.cache.startswith("hit"):
            m["hits"] += 1
            src_intent, created = origin[r.cache_entry]
            m["false_hits"] += src_intent != intent
            m["stale_hits"] += intent == "rates" and created < rates_change_at <= i
        else:
            if r.cache_entry:
                origin[r.cache_entry] = (intent, i)
            tier = gw.catalog.get(r.model).tier
            m["large_calls" if tier == "large" else "small_calls"] += 1
    lat = sorted(m.pop("latency_ms"))
    m["p50_ms"] = round(lat[len(lat) // 2], 3)
    m["p95_ms"] = round(lat[min(len(lat) - 1, int(len(lat) * 0.95))], 3)
    m["cache_entity_guard_rejections"] = sum(s["entity_guard_rejections"] for s in gw.cache.stats.values())
    return m


async def compare(n: int = 400, seed: int = 7) -> dict:
    items = workload(n, seed)
    results = {}
    for name in VARIANTS:
        clock = FakeClock()
        results[name] = await run(_variant(clock, name), clock, items, n // 2, invalidate=VARIANTS[name][2])
    b = results["baseline"]["cost_micros"]
    for name in VARIANTS:
        results[name]["savings_pct"] = round(100 * (b - results[name]["cost_micros"]) / b, 1)
        results[name]["hit_rate_pct"] = round(100 * results[name]["hits"] / n, 1)
    return results


GATES = {"false_hits": 0, "stale_hits": 0, "bad_answers": 0}
MIN_SAVINGS_PCT = 60.0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="relaygate-bench")
    ap.add_argument("--requests", type=int, default=400)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = asyncio.run(compare(a.requests, a.seed))
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"{'metric':<31}" + "".join(f"{v:>16}" for v in VARIANTS))
        for k in ["requests", "cost_micros", "savings_pct", "large_calls", "small_calls", "escalations", "hits",
                  "hit_rate_pct", "false_hits", "stale_hits", "bad_answers", "cache_entity_guard_rejections",
                  "p50_ms", "p95_ms"]:
            print(f"{k:<31}" + "".join(f"{res[v][k]:>16}" for v in VARIANTS))
        print("\n(cost in micro-dollars with MOCK prices; latency = gateway overhead with zero-latency mock models)")
    rg = res["relaygate"]
    failed = [k for k, v in GATES.items() if rg[k] > v]
    if rg["savings_pct"] < MIN_SAVINGS_PCT:
        failed.append(f"savings<{MIN_SAVINGS_PCT}")
    print("GATES:", "PASS" if not failed else f"FAIL {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
