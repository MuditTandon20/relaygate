"""Retries with exponential backoff + full jitter, and a per-provider circuit breaker.

Retries fix *transient* failures (a blip, a 529). A circuit breaker handles *sustained*
failure: after N consecutive failures it OPENS and we stop sending traffic to that
provider for `reset_timeout_s` (fail fast -> go straight to the fallback, instead of
every request waiting for timeouts). Then it goes HALF_OPEN and lets ONE probe through;
success closes it, failure re-opens it.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from relaygate.util import Clock

T = TypeVar("T")

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitBreaker:
    def __init__(self, clock: Clock, failure_threshold: int = 3, reset_timeout_s: float = 15.0):
        self.clock = clock
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self.state = CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self._probe_in_flight = False

    def allow(self) -> bool:
        if self.state == OPEN and self.clock.monotonic() - self.opened_at >= self.reset_timeout_s:
            self.state, self._probe_in_flight = HALF_OPEN, False
        if self.state == HALF_OPEN:
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True
        return self.state == CLOSED

    def record_success(self) -> None:
        self.state, self.failures, self._probe_in_flight = CLOSED, 0, False

    def record_failure(self) -> None:
        self.failures += 1
        if self.state == HALF_OPEN or self.failures >= self.failure_threshold:
            self.state, self.opened_at, self._probe_in_flight = OPEN, self.clock.monotonic(), False


async def with_retries(fn: Callable[[], Awaitable[T]], *, attempts: int, is_retryable: Callable[[Exception], bool],
                       base_s: float = 0.2, max_s: float = 2.0,
                       sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                       rng: random.Random | None = None) -> T:
    """Full jitter: sleep uniform(0, min(max, base*2^i)). Jitter spreads retries out so
    thousands of clients don't hammer a recovering provider in synchronized waves."""
    rng = rng or random.Random()
    for i in range(attempts):
        try:
            return await fn()
        except Exception as e:
            if i == attempts - 1 or not is_retryable(e):
                raise
            await sleep(rng.uniform(0, min(max_s, base_s * 2 ** i)))
    raise AssertionError("unreachable")
