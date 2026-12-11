"""Token-bucket rate limiting per tenant: requests/minute AND tokens/minute.

Why token bucket: it allows short bursts up to `capacity` while enforcing an average
rate, it is O(1) per check, and it needs only two numbers of state per bucket (easy to
move to Redis with an atomic Lua script when the gateway runs as many replicas).
"""

import math

from relaygate.tenants import TenantPolicy
from relaygate.util import Clock


class TokenBucket:
    def __init__(self, capacity: float, refill_per_s: float, clock: Clock):
        self.capacity = capacity
        self.rate = refill_per_s
        self.clock = clock
        self.tokens = capacity
        self.updated = clock.monotonic()

    def _refill(self) -> None:
        now = self.clock.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def wait_time(self, n: float) -> float:
        """Seconds until `n` tokens are available (inf if n can never fit)."""
        self._refill()
        if n > self.capacity:
            return math.inf
        return 0.0 if self.tokens >= n else (n - self.tokens) / self.rate

    def take(self, n: float) -> None:
        self._refill()
        self.tokens -= n


class RateLimiter:
    def __init__(self, clock: Clock):
        self.clock = clock
        self._buckets: dict[str, tuple[TokenBucket, TokenBucket]] = {}

    def _for(self, t: TenantPolicy) -> tuple[TokenBucket, TokenBucket]:
        if t.id not in self._buckets:
            self._buckets[t.id] = (TokenBucket(t.rpm, t.rpm / 60, self.clock),
                                   TokenBucket(t.tpm, t.tpm / 60, self.clock))
        return self._buckets[t.id]

    def admit(self, tenant: TenantPolicy, tokens: int) -> float:
        """0.0 = admitted (budget consumed). >0 = retry after that many seconds.

        Both buckets are checked BEFORE either is consumed, so a request rejected for
        tokens does not silently burn a request slot.
        """
        req, tok = self._for(tenant)
        wait = max(req.wait_time(1), tok.wait_time(tokens))
        if wait > 0:
            return wait
        req.take(1)
        tok.take(tokens)
        return 0.0
