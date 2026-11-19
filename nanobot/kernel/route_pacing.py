"""Weekly tranches: pace a route's allowance so it lasts the period.

A subscription route has one real limit and no warning before it. Spending it flat out
early leaves nothing for the one hard item that arrives later. A :class:`Tranche` splits a
route's allowance into weekly slices; the :class:`Pacer` compares what the ledger says was
spent against where an even pace would be.

Pacing steers and never hides a route:

- A route ahead of pace is ordered after routes that are on pace.
- The last ``reserve_frac`` of a tranche is kept for ``high`` priority requests; routine
  requests treat the route as paced out until the next tranche and queue or use another
  route.
- Unspent allowance carries into the next week up to ``carry_cap`` of one tranche.
- ``high`` priority requests ignore pacing; the route's real limit still applies through
  the board's cooldowns.

Spend comes from the caller (the usage ledger); this module does no I/O.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

WEEK_S = 7 * 24 * 3600.0
SpendFn = Callable[[str, float, float], float]  # (route, start, end) -> spent in the tranche unit


@dataclass(frozen=True)
class Tranche:
    """One route's allowance. ``unit`` names what ``spend`` counts (requests, tokens, usd)."""

    route: str
    per_week: float
    unit: str = "requests"
    reserve_frac: float = 0.2
    carry_cap: float = 0.5  # fraction of one tranche that may carry over
    slack: float = 0.1  # how far above the even pace still counts as on pace


@dataclass(frozen=True)
class PaceState:
    route: str
    spent: float
    allowance: float
    expected: float  # even pace at this moment
    ahead: bool  # spent is above expected + slack
    routine_open: bool  # routine requests may still use it (outside the reserve)
    next_tranche_at: float

    @property
    def utilization(self) -> float:
        return self.spent / self.allowance if self.allowance > 0 else 1.0


class Pacer:
    def __init__(
        self, tranches: list[Tranche], spend: SpendFn, *, anchor: float
    ) -> None:
        """``anchor`` is the epoch second a tranche week starts on (for example Monday 00:00)."""
        self._tranches = {t.route: t for t in tranches}
        self._spend = spend
        self._anchor = anchor

    def window(self, now: float) -> tuple[float, float]:
        n = max(0, int((now - self._anchor) // WEEK_S))
        start = self._anchor + n * WEEK_S
        return start, start + WEEK_S

    def state(self, route: str, now: float) -> PaceState | None:
        t = self._tranches.get(route)
        if t is None or t.per_week <= 0:
            return None
        start, end = self.window(now)
        carry = 0.0
        if start - WEEK_S >= self._anchor:
            unused = t.per_week - self._spend(route, start - WEEK_S, start)
            carry = min(max(unused, 0.0), t.carry_cap * t.per_week)
        allowance = t.per_week + carry
        spent = self._spend(route, start, now)
        expected = allowance * min(1.0, (now - start) / WEEK_S)
        ahead = spent > expected + t.slack * allowance
        routine_open = spent < allowance * (1.0 - t.reserve_frac)
        return PaceState(route, spent, allowance, expected, ahead, routine_open, end)
