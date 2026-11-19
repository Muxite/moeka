"""Gauge for routes whose limit is only visible as a percentage.

Claude Code and Codex show a weekly usage percentage on a page and nothing else: no token
count, no reason a week ran out. So the percentage you read is the authority, and tokens
per percent is estimated from the ledger once there is something to divide.

- ``observe`` records a reading (``pct`` 0 to 100, ``resets_at`` when the page shows it).
  A reading with ``resets_at`` also fixes that route's period start.
- Capacity (tokens for 100%) is the median of ``tokens_in_period_so_far / (pct / 100)``
  over readings of at least ``min_pct``; small percentages are too noisy to divide by.
- Between readings, spend is the last reading plus ledger tokens since it, converted with
  the capacity estimate. With no reading in the period and no capacity yet, spend is
  unknown (``None``) and the route is not paced.

Percentages include any use outside moeka on the same account (native CLI sessions), so
they stay the authority and the capacity estimate is a noisy bridge between readings.
This module does no I/O; the caller supplies ledger tokens.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass, field

TokensFn = Callable[[str, float, float], float]  # (route, start, end) -> ledger tokens


@dataclass(frozen=True)
class Reading:
    ts: float
    pct: float
    resets_at: float | None = None


@dataclass
class Gauge:
    tokens: TokensFn
    period_s: dict[str, float]
    min_pct: float = 5.0
    max_samples: int = 12
    _readings: dict[str, list[Reading]] = field(default_factory=dict)
    _reset: dict[str, float] = field(default_factory=dict)  # a known period end per route

    def observe(self, route: str, ts: float, pct: float, resets_at: float | None = None) -> None:
        pct = min(max(pct, 0.0), 100.0)
        self._readings.setdefault(route, []).append(Reading(ts, pct, resets_at))
        if resets_at is not None:
            self._reset[route] = resets_at

    def anchor(self, route: str) -> float | None:
        """A period start for *route*, from the latest known reset time."""
        end, period = self._reset.get(route), self.period_s.get(route)
        return None if end is None or period is None else end - period

    def _period_start(self, route: str, ts: float) -> float | None:
        a, period = self.anchor(route), self.period_s.get(route)
        if a is None or period is None:
            return None
        return a + ((ts - a) // period) * period

    def capacity(self, route: str) -> float | None:
        """Estimated ledger tokens that make 100%, or None until a usable reading exists."""
        samples: list[float] = []
        for r in self._readings.get(route, [])[-self.max_samples:]:
            start = self._period_start(route, r.ts)
            if start is None or r.pct < self.min_pct:
                continue
            used = self.tokens(route, start, r.ts)
            if used > 0:
                samples.append(used / (r.pct / 100.0))
        return statistics.median(samples) if samples else None

    def spent_pct(self, route: str, start: float, end: float) -> float | None:
        """Percent used in [start, end): the last reading in it plus tokens since."""
        inside = [r for r in self._readings.get(route, []) if start <= r.ts <= end]
        cap = self.capacity(route)
        if not inside:
            if cap is None:
                return None
            return min(100.0, self.tokens(route, start, end) / cap * 100.0)
        last = max(inside, key=lambda r: r.ts)
        extra = self.tokens(route, last.ts, end) / cap * 100.0 if cap else 0.0
        return min(100.0, last.pct + extra)
