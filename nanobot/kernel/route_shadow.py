"""Shadow replay: what would the route policy have done with the calls that really happened?

Pure and offline. A tranche's ``unit`` (requests, tokens or usd) picks what a call spends. Feed it the calls the ledger recorded (oldest first); for each one it asks
the policy where the request should have gone, given only what was known before that call
(earlier failures, cooldowns, spend so far), then applies the real outcome to the board.
Nothing is sent. The summary is the evidence for promoting the policy to live use: how often
it agrees with the fixed default, which calls it would have deferred, and what it would have
kept off paid or untrusted routes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from nanobot.kernel.route_pacing import Pacer, SpendFn, Tranche
from nanobot.kernel.route_policy import (
    RouteBoard,
    RouteDecision,
    RoutePolicy,
    RouteRequest,
    failure_class,
)


@dataclass(frozen=True)
class ShadowCall:
    """One recorded call, reduced to what routing cares about."""

    ts: float  # seconds
    route: str  # the route that really served it
    task_family: str
    needs: frozenset[str] = frozenset({"text"})
    privacy: str = "public"
    priority: str = "routine"
    allow_paid: bool = False
    error_kind: str | None = None  # None when the call succeeded
    retry_after_s: float | None = None
    tokens: float = 0.0
    usd: float = 0.0
    job_id: str | None = None


@dataclass(frozen=True)
class ShadowRow:
    call: ShadowCall
    decision: RouteDecision

    @property
    def agrees(self) -> bool:
        return self.decision.route == self.call.route


@dataclass
class ShadowSummary:
    rows: list[ShadowRow] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def agreed(self) -> int:
        return sum(r.agrees for r in self.rows)

    @property
    def deferred(self) -> int:
        return sum(r.decision.mode == "defer" for r in self.rows)

    @property
    def stopped(self) -> int:
        return sum(r.decision.mode == "stop" for r in self.rows)

    def disagreements(self) -> list[ShadowRow]:
        return [r for r in self.rows if not r.agrees]

    def by_reason(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.rows:
            for reason in r.decision.reasons:
                key = reason.split(":", 1)[0]
                out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items()))


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def replay(
    calls: Iterable[ShadowCall],
    policy: RoutePolicy,
    *,
    tranches: list[Tranche] | None = None,
    anchor: float = 0.0,
) -> ShadowSummary:
    """Replay *calls* (oldest first) through *policy* and return what it would have chosen."""
    clock = _Clock()
    board = RouteBoard(clock)
    seen: list[ShadowCall] = []

    unit_of = {t.route: t.unit for t in tranches or []}

    def spend(route: str, start: float, end: float) -> float:
        unit = unit_of.get(route, "requests")
        pickers: dict[str, Callable[[ShadowCall], float]] = {
            "tokens": lambda c: c.tokens,
            "usd": lambda c: c.usd,
        }
        pick = pickers.get(unit, lambda _c: 1.0)
        return sum(pick(c) for c in seen if c.route == route and start <= c.ts < end)

    spend_fn: SpendFn = spend
    pacer = Pacer(tranches, spend_fn, anchor=anchor) if tranches else None
    summary = ShadowSummary()
    for call in sorted(calls, key=lambda c: c.ts):
        clock.t = call.ts
        req = RouteRequest(
            call.task_family,
            call.needs,
            call.privacy,  # type: ignore[arg-type]
            call.allow_paid,
            call.priority,  # type: ignore[arg-type]
        )
        summary.rows.append(ShadowRow(call, policy.decide(req, board, pacer)))
        if call.error_kind:
            board.report(call.route, failure_class(call.error_kind),
                         retry_after_s=call.retry_after_s)
        seen.append(call)
    return summary
