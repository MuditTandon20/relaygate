"""Monthly spend budgets with reserve -> settle accounting.

The naive approach ("check spent < budget, call the model, add the cost") overspends
under concurrency: 50 requests can all pass the check before any of them is billed.
So we RESERVE the worst-case cost up front (input estimate + max_tokens), call the
model, then SETTLE with the actual cost (or RELEASE on failure). Same pattern as a card
authorization hold at a hotel.
"""

import itertools
from collections import defaultdict
from dataclasses import dataclass

from relaygate.tenants import TenantPolicy
from relaygate.util import Clock


class BudgetExceeded(Exception):
    pass


@dataclass
class Reservation:
    id: int
    tenant: str
    month: str
    micros: int
    open: bool = True


class BudgetLedger:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.spent: dict[tuple[str, str], int] = defaultdict(int)
        self.reserved: dict[tuple[str, str], int] = defaultdict(int)
        self._ids = itertools.count(1)

    def reserve(self, tenant: TenantPolicy, micros: int) -> Reservation:
        key = (tenant.id, self.clock.month())
        if self.spent[key] + self.reserved[key] + micros > tenant.monthly_budget_micros:
            raise BudgetExceeded(tenant.id)
        self.reserved[key] += micros
        return Reservation(next(self._ids), tenant.id, key[1], micros)

    def settle(self, r: Reservation, actual_micros: int) -> None:
        if not r.open:  # idempotent: double-settle must never double-bill
            return
        key = (r.tenant, r.month)  # bill to the month the request STARTED in
        self.reserved[key] -= r.micros
        self.spent[key] += actual_micros
        r.open = False

    def release(self, r: Reservation) -> None:
        self.settle(r, 0)

    def usage(self, tenant: TenantPolicy) -> dict:
        key = (tenant.id, self.clock.month())
        return {"month": key[1], "spent_micros": self.spent[key], "reserved_micros": self.reserved[key],
                "budget_micros": tenant.monthly_budget_micros,
                "remaining_micros": tenant.monthly_budget_micros - self.spent[key] - self.reserved[key]}
