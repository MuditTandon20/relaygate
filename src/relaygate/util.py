"""Small shared helpers: token estimation and an injectable clock."""

import time
from datetime import datetime, timezone


def estimate_tokens(text: str) -> int:
    """~4 characters per token for English text (the common rule of thumb).

    Used BEFORE the call, for rate limits and budget reservations. Billing uses the
    exact `usage` numbers the provider returns after the call.
    """
    return max(1, (len(text) + 3) // 4)


class Clock:
    """Wall/monotonic time behind one seam so tests can control time.

    Rate limiters, TTLs and circuit breakers are all time-based; without an injectable
    clock their tests would need sleep() and would be slow and flaky.
    """

    def monotonic(self) -> float:
        return time.monotonic()

    def month(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")


class FakeClock(Clock):
    def __init__(self, t: float = 1000.0, month: str = "2026-12"):
        self.t = t
        self._month = month

    def monotonic(self) -> float:
        return self.t

    def month(self) -> str:
        return self._month

    def advance(self, seconds: float) -> None:
        self.t += seconds

    def set_month(self, month: str) -> None:
        self._month = month
