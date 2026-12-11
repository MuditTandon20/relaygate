# 06 — Debugging Playbook: "if THIS happens, debug it like THIS"

**Symptom → Hypotheses → Investigate → Fix → Prevent.** §1–§3 and §14–§16 happened while building this.

---

## 1. Cache never hits (hit rate 0%) ✅ real bug
**Symptom:** benchmark: 400 requests, heavy repetition, `hits = 0`, but savings still 92% (routing hid the problem!).
**Hypotheses:** threshold too high · scope key mismatch (model/system) · TTL already expired · entries not stored.
**Investigate:** smallest repro: same prompt twice, print `tenant_stats` after each:
```
miss ce_1 {'entries': 0, 'miss': 1, 'stored': 1}   ← stored=1 but entries=0 !
```
`stored` counter increments, but the list stays empty → entries are written somewhere else.
`_live()` returned a *filtered copy* and only wrote it back when something expired;
`store()` appended to the copy.
**Fix:** always assign the filtered list back. **Prevent:** `test_identical_request_hits_after_store`.
**Lessons:** (1) a great headline number (92% savings) can hide a broken component; (2) counters
that disagree (`stored` vs `entries`) point straight at the bug; (3) returning a copy that
callers mutate is a classic aliasing bug.

## 2. Benchmark too good to be true (90% hit rate) ✅ real
**Symptom:** after the fix, 90% hit rate, 98% savings.
**Diagnosis:** not a code bug, a **workload bug**: only ~25 distinct questions. Real traffic has
a long tail. Added 45% long-tail unique questions + trap pairs above the threshold →
hit rate 66%, and the entity guard finally had something to reject (7).
**Lesson:** benchmark realism matters as much as code. Always ask "what would make this number lie?"

## 3. Concurrency test failed: 0 successes out of 50 ✅ real
**Symptom:** expected some requests to fit the budget; all 50 got 402.
**Investigate:** compute the worst-case reservation: small `max_tokens` cost **+ large
escalation `max_tokens` cost** ≈ 16k micros > the 3k test budget.
**Fix:** the code was right; the test budget was wrong. **Lesson:** read the failing
assertion as "code and spec disagree" — then check both. Also an insight: high
`max_tokens` makes reservations expensive → tell clients to set realistic limits.

## 4. A user got someone else's answer (false hit)
**Investigate:** response header `x-relaygate-cache-entry` → which entry; compare stored prompt vs asked prompt; print `similarity` and both `fingerprint()`s.
**Causes:** threshold too low for the embedding model; difference not captured by the guard (no digits/negation, e.g. "express" vs "standard"); system prompt not in scope key.
**Fix:** raise tenant threshold; add the case to the benchmark as a trap pair; v4: a verifier model for loose matches.
**Prevent:** `false_hits == 0` is a CI gate.

## 5. Users see outdated answers after data changed
**Cause:** similarity doesn't decay; TTL too long; invalidation hook not called.
**Investigate:** entry `created` vs data change time; `/v1/usage` → cache `invalidated` counter.
**Fix:** `POST /v1/cache/invalidate {"tag": "rates"}` from the system that changes the data; shorter TTL for volatile tenants.

## 6. Budget overspent with multiple gateway replicas
**Cause:** in-process ledger is atomic only inside one event loop; two replicas each think the budget is free.
**Fix:** move reserve/settle to Redis (`EVAL` Lua script: check + INCRBY atomically) or a DB row lock.
**Interview gold:** "atomic within a process ≠ atomic across processes".

## 7. 429s even though traffic looks low
**Investigate:** which bucket? TPM counts `input + max_tokens`: a client sending `max_tokens: 8000` on every call burns TPM 10× faster.
**Fix:** client sets realistic `max_tokens`; or account actual output and refund the difference (v2).

## 8. Every request is slow during a provider outage
**Cause:** breaker threshold too high / reset too short; timeouts too long (30 s each × retries).
**Investigate:** traces: time spent in `chat <model>` spans; `relaygate_circuit_open` gauge; attempts list in response.
**Fix:** tune `call_timeout_s`, `breaker_threshold`; make sure fallback models exist for the tenant's policy (MediClinic has no external fallback by design).

## 9. Retry storm makes the outage worse
**Cause:** retries without jitter, or retrying non-retryable errors, or retries at several layers (client SDK + gateway + provider SDK) multiplying.
**Fix:** full jitter, retry budget, retry at ONE layer, honour `Retry-After`.

## 10. Escalation rate suddenly jumps (cost spike)
**Hypotheses:** cheap model degraded/changed; prompt mix changed; quality gate too strict (e.g. JSON check on non-JSON).
**Investigate:** `relaygate_escalations_total` by tenant; sample `attempts` showing `escalate(hedged)` vs `escalate(invalid_json)`.
**Fix:** route that traffic straight to large (raise complexity weight) or fix the prompt/format.

## 11. Streaming: client sees 200 then the stream just stops
**Cause:** provider failed mid-stream; status code was already sent.
**Behaviour:** we emit an SSE `error` event, bill partial tokens, don't cache. **Client must** handle `error` events and missing `[DONE]`.

## 12. Spend in our ledger ≠ provider invoice
**Causes:** token estimation vs real usage; retries that the provider billed but we counted as failed; price table outdated.
**Fix:** bill from provider `usage` (we do), reconcile daily against invoices, version the price file.

## 13. Memory grows forever
**Cause:** cache per tenant unbounded, or high-cardinality metric labels.
**Fix:** LRU cap per tenant (implemented); never label metrics with ids; watch `process_resident_memory_bytes`.

## 14. Lint autofix changed code shape ✅ real
`ruff --fix` rewrote a `"...".split()` stopword list into a 371-char line (then failed E501). Review autofix diffs like any other change.

## 15. Green locally (3.10), red in CI (3.12): "concurrency" test wasn't concurrent ✅ real
**Symptom:** `test_concurrent_requests_cannot_overspend` passed on Windows/Python 3.10 and failed
on Linux/Python 3.12: all 50 requests succeeded, none were rejected for budget.
**Hypotheses:** OS difference · float/rounding · budget logic broken on 3.12 · scheduling difference.
**Investigate:** the failure showed only successes and spend still ≤ budget → the gateway was
right, the requests simply never *overlapped*. Python 3.12 rewrote `asyncio.wait_for()` to
run the coroutine directly instead of wrapping it in a new Task. Our mock provider never
awaited anything, so on 3.12 each request ran start-to-finish without yielding; on 3.10 the
extra Task created a yield point and requests interleaved.
**Fix:** give the mock real I/O latency (`await asyncio.sleep`) in that test, so overlap is
guaranteed by the test, not by interpreter internals; add the sequential counterpart test.
**Lessons:** (1) a concurrency test must *force* overlap; (2) "works on my machine" → diff the
environment (OS, Python version) first; (3) the CI matrix (3.10 + 3.12) exists exactly for this.

## 16. Docs full of "Ã—" and "â€”" after a scripted edit ✅ real
**Cause:** Windows PowerShell 5.1 `Get-Content` read BOM-less UTF-8 as ANSI, then wrote it back.
**Fix:** restore from git, edit with a UTF-8-aware tool. **Prevent:** grep diffs for `Ã`/`â€` before committing.

## Method (say this in interviews)
Reproduce small → observe (headers, metrics, traces, counters) → hypothesise 2–3 causes →
bisect with pure functions → fix root cause → regression test + benchmark case + alert.
