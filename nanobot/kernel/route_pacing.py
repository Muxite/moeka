"""Tranches: pace a route's allowance so it lasts the period (weekly by default).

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

DAY_S = 24 * 3600.0
WEEK_S = 7 * DAY_S
MONTH_S = 30 * DAY_S
# (route, start, end) -> spent in the tranche unit, or None when it cannot be known yet
SpendFn = Callable[[str, float, float], float | None]


@dataclass(frozen=True)
class Tranche:
    """One route's allowance per period. ``unit`` names what ``spend`` counts.

    ``period_s`` defaults to a week (the plan limit of Claude Code and Codex). Use
    ``MONTH_S`` for a monthly API credit or ``DAY_S`` for a daily budget; every route
    may differ.
    """

    route: str
    per_period: float
    period_s: float = WEEK_S
    unit: str = "requests"
    reserve_frac: float = 0.2
    carry_cap: float = 0.5  # fraction of one tranche that may carry over
    slack: float = 0.1  # how far above the even pace still counts as on pace
    anchor: float | None = None  # this route's own period start (for example its reset time)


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

    @staticmethod
    def _window(anchor: float, period: float, now: float) -> tuple[float, float]:
        n = max(0, int((now - anchor) // period))
        start = anchor + n * period
        return start, start + period

    def _anchor_for(self, t: Tranche) -> float:
        return self._anchor if t.anchor is None else t.anchor

    def window(self, route: str, now: float) -> tuple[float, float] | None:
        t = self._tranches.get(route)
        return None if t is None else self._window(self._anchor_for(t), t.period_s, now)

    def state(self, route: str, now: float) -> PaceState | None:
        t = self._tranches.get(route)
        if t is None or t.per_period <= 0:
            return None
        anchor = self._anchor_for(t)
        start, end = self._window(anchor, t.period_s, now)
        carry = 0.0
        if start - t.period_s >= anchor:
            prev = self._spend(route, start - t.period_s, start)
            if prev is not None:
                carry = min(max(t.per_period - prev, 0.0), t.carry_cap * t.per_period)
        allowance = t.per_period + carry
        spent = self._spend(route, start, now)
        if spent is None:  # uncalibrated: pacing blind would be a guess
            return None
        expected = allowance * min(1.0, (now - start) / t.period_s)
        ahead = spent > expected + t.slack * allowance
        routine_open = spent < allowance * (1.0 - t.reserve_frac)
        return PaceState(route, spent, allowance, expected, ahead, routine_open, end)
