"""Semantic response cache with an entity guard, TTLs, tags and per-tenant isolation.

A semantic cache answers a NEW prompt with a STORED response when the two prompts are
"similar enough". The danger is a false hit: research shows correct and incorrect hits
have heavily overlapping similarity scores (vCache, arXiv 2502.03771), so a threshold
alone is not safe. "Where is order ORD-1001?" and "...ORD-1002?" are ~0.95 similar and
must NOT share an answer. Our defences:

1. Exact-match fast path (normalised text) before any vector math.
2. Similarity threshold, configurable per tenant.
3. ENTITY GUARD: any token containing a digit (ids, amounts, dates), any "quoted"
   string, and the presence of negation must match exactly, else the hit is rejected.
4. Scope: tenant + requested model + hash(system prompt). Tenants never share entries.
5. TTL per tenant + tag invalidation (e.g. invalidate "rates" when rates change),
   because vector similarity never decays: a stale answer stays "similar" forever.
"""

import hashlib
import itertools
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np

from relaygate.util import Clock

_WORD = re.compile(r"[a-z0-9]+(?:['\-][a-z0-9]+)*")
# Filler words that change wording but not intent. NOTE: negations are NOT stopwords.
_STOP = frozenset([
    "a", "an", "the", "is", "are", "was", "were", "be", "do", "does", "did", "i", "me", "my", "you", "your",
    "we", "our", "us", "it", "its", "this", "that", "to", "of", "for", "on", "in", "at", "please", "can",
    "could", "would", "will", "what", "how", "hi", "hello", "hey", "thanks", "thank", "tell", "about",
    "there", "just", "quick", "question", "some",
])
_CONTRACTIONS = [(re.compile(p), r) for p, r in [
    (r"\bwon't\b", "will not"), (r"\bcan't\b", "can not"), (r"n't\b", " not"), (r"'s\b", " is"),
    (r"'re\b", " are"), (r"'ll\b", " will"), (r"'ve\b", " have"), (r"'m\b", " am"), (r"'d\b", " would")]]


def _expand(text: str) -> str:
    t = text.lower().replace("’", "'")
    for pattern, repl in _CONTRACTIONS:
        t = pattern.sub(repl, t)
    return t
_DIGIT_TOKEN = re.compile(r"[a-z0-9]*\d[a-z0-9\-./]*")
_QUOTED = re.compile(r"\"([^\"]+)\"")
_NEGATIONS = frozenset(["not", "no", "never", "without", "except", "cannot", "nor"])


def normalize(text: str) -> str:
    return " ".join(_WORD.findall(_expand(text)))


def fingerprint(text: str) -> tuple[frozenset[str], bool]:
    t = _expand(text)
    entities = frozenset(_DIGIT_TOKEN.findall(t)) | frozenset(q.strip() for q in _QUOTED.findall(t))
    negated = any(w in _NEGATIONS for w in _WORD.findall(t))
    return entities, negated


class HashingEmbedder:
    """Offline, deterministic text embedding via the hashing trick (words, bigrams and
    character trigrams). A stand-in for a real embedding model so tests and CI need no
    network or GPU. Swap behind the same `embed()` method in production."""

    def __init__(self, dim: int = 1024):
        self.dim = dim

    def _features(self, text: str) -> list[tuple[str, float]]:
        words = [w for w in _WORD.findall(_expand(text)) if w not in _STOP]
        feats = [(w, 1.0) for w in words]
        feats += [(f"{a}_{b}", 0.7) for a, b in zip(words, words[1:], strict=False)]
        for w in words:
            padded = f"#{w}#"
            feats += [(f"c:{padded[i:i + 3]}", 0.25) for i in range(len(padded) - 2)]
        return feats

    def embed(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        for feat, weight in self._features(text):
            h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "little")
            v[h % self.dim] += weight if (h >> 63) & 1 else -weight
        n = np.linalg.norm(v)
        return v / n if n else v


@dataclass
class CacheEntry:
    id: str
    tenant: str
    scope: str
    norm: str
    vec: np.ndarray
    fp: tuple
    text: str
    model: str
    output_tokens: int
    created: float
    expires: float
    tags: frozenset[str]
    hits: int = 0
    last_used: float = 0.0


@dataclass
class CacheLookup:
    entry: CacheEntry | None
    kind: str  # "exact" | "semantic" | "miss"
    similarity: float = 0.0
    entity_guard_rejected: bool = False


class SemanticCache:
    def __init__(self, clock: Clock, embedder: HashingEmbedder | None = None, max_entries_per_tenant: int = 5000,
                 entity_guard: bool = True):
        self.clock = clock
        self.entity_guard = entity_guard  # switchable only so the benchmark can measure its value (ablation)
        self.embedder = embedder or HashingEmbedder()
        self.max_entries = max_entries_per_tenant
        self._entries: dict[str, list[CacheEntry]] = defaultdict(list)
        self._ids = itertools.count(1)
        self.stats: dict[str, Counter] = defaultdict(Counter)

    @staticmethod
    def scope(model_key: str, system: str) -> str:
        return f"{model_key}|{hashlib.sha256(system.encode()).hexdigest()[:16]}"

    def _live(self, tenant: str) -> list[CacheEntry]:
        now = self.clock.monotonic()
        live = [e for e in self._entries[tenant] if e.expires > now]
        self.stats[tenant]["expired"] += len(self._entries[tenant]) - len(live)
        # Always write back: callers (store) mutate the returned list. Writing back only
        # when something expired was a real bug: new entries were appended to a copy and lost.
        self._entries[tenant] = live
        return live

    def _hit(self, e: CacheEntry, kind: str, sim: float) -> CacheLookup:
        e.hits += 1
        e.last_used = self.clock.monotonic()
        self.stats[e.tenant][f"hit_{kind}"] += 1
        return CacheLookup(e, kind, sim)

    def lookup(self, tenant: str, model_key: str, system: str, prompt: str, threshold: float) -> CacheLookup:
        scope = self.scope(model_key, system)
        cands = [e for e in self._live(tenant) if e.scope == scope]
        norm = normalize(prompt)
        for e in cands:
            if e.norm == norm:
                return self._hit(e, "exact", 1.0)
        if not cands:
            self.stats[tenant]["miss"] += 1
            return CacheLookup(None, "miss")
        q = self.embedder.embed(prompt)
        sims = np.stack([e.vec for e in cands]) @ q
        fp = fingerprint(prompt)
        rejected = False
        for i in np.argsort(-sims):
            if sims[i] < threshold:
                break
            if not self.entity_guard or cands[i].fp == fp:
                return self._hit(cands[i], "semantic", float(sims[i]))
            rejected = True
        self.stats[tenant]["miss"] += 1
        if rejected:
            self.stats[tenant]["entity_guard_rejections"] += 1
        return CacheLookup(None, "miss", float(sims.max()), rejected)

    def store(self, tenant: str, model_key: str, system: str, prompt: str, text: str, model: str,
              output_tokens: int, ttl_s: float, tags: frozenset[str] = frozenset()) -> CacheEntry:
        live = self._live(tenant)
        if len(live) >= self.max_entries:  # evict least-recently-used
            live.remove(min(live, key=lambda e: e.last_used))
            self.stats[tenant]["evicted"] += 1
        now = self.clock.monotonic()
        e = CacheEntry(f"ce_{next(self._ids)}", tenant, self.scope(model_key, system), normalize(prompt),
                       self.embedder.embed(prompt), fingerprint(prompt), text, model, output_tokens,
                       now, now + ttl_s, frozenset(tags), last_used=now)
        live.append(e)
        self.stats[tenant]["stored"] += 1
        return e

    def invalidate(self, tenant: str, tag: str) -> int:
        before = self._entries[tenant]
        self._entries[tenant] = [e for e in before if tag not in e.tags]
        removed = len(before) - len(self._entries[tenant])
        self.stats[tenant]["invalidated"] += removed
        return removed

    def tenant_stats(self, tenant: str) -> dict:
        return {"entries": len(self._live(tenant)), **self.stats[tenant]}
