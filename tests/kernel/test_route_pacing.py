"""Weekly tranches: ahead-of-pace routes sort last, the reserve is kept, carry-over is capped."""

from __future__ import annotations

import pytest

from nanobot.kernel.route_pacing import DAY_S, MONTH_S, WEEK_S, Pacer, Tranche
from nanobot.kernel.route_policy import Route, RouteBoard, RoutePolicy, RouteRequest

CLAUDE = Route("claude", "cli", frozenset({"text", "repo"}))
CODEX = Route("codex", "cli", frozenset({"text", "repo"}))
POLICY = RoutePolicy.of([CLAUDE, CODEX], {"repo": ("claude", "codex")})
ANCHOR = 1_000_000.0


class Ledger:
    """Spend per (route, start, end) taken from timestamped events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, float, float]] = []

    def add(self, route: str, at: float, n: float = 1) -> None:
        self.events.append((route, at, n))

    def __call__(self, route: str, start: float, end: float) -> float:
        return sum(n for r, t, n in self.events if r == route and start <= t < end)


def _setup(now: float, per_week: float = 100):
    ledger = Ledger()
    pacer = Pacer(
        [Tranche("claude", per_week), Tranche("codex", per_week)], ledger, anchor=ANCHOR
    )
    return ledger, pacer, RouteBoard(lambda: now)


REQ = RouteRequest("repo", frozenset({"repo"}))


def test_on_pace_keeps_family_default():
    now = ANCHOR + WEEK_S / 2
    ledger, pacer, board = _setup(now)
    ledger.add("claude", ANCHOR + 10, 50)
    assert POLICY.decide(REQ, board, pacer).route == "claude"


@pytest.mark.fr("SC-021")
def test_ahead_of_pace_route_is_ordered_after_on_pace_ones():
    now = ANCHOR + WEEK_S * 0.2
    ledger, pacer, board = _setup(now)
    ledger.add("claude", ANCHOR + 10, 60)  # 60% spent at 20% of the week
    d = POLICY.decide(REQ, board, pacer)
    assert d.route == "codex"
    assert "ahead_of_pace:claude" in d.reasons


def test_ahead_route_still_serves_when_it_is_the_only_one():
    now = ANCHOR + WEEK_S * 0.2
    ledger, pacer, board = _setup(now)
    ledger.add("claude", ANCHOR + 10, 60)
    only = RoutePolicy.of([CLAUDE], {"repo": ("claude",)})
    assert only.decide(REQ, board, pacer).route == "claude"


@pytest.mark.fr("SC-021")
def test_reserve_is_kept_for_high_priority_work():
    now = ANCHOR + WEEK_S * 0.9
    ledger, pacer, board = _setup(now)
    ledger.add("claude", ANCHOR + 10, 85)
    ledger.add("codex", ANCHOR + 10, 85)
    d = POLICY.decide(REQ, board, pacer)
    assert d.mode == "defer" and d.retry_at == ANCHOR + WEEK_S
    assert "paced_out:claude" in d.reasons
    hard = POLICY.decide(
        RouteRequest("repo", frozenset({"repo"}), priority="high"), board, pacer
    )
    assert hard.route == "claude"


def test_unused_allowance_carries_over_up_to_the_cap():
    now = ANCHOR + WEEK_S + 10
    ledger, pacer, _ = _setup(now)
    ledger.add("claude", ANCHOR + 5, 10)  # 90 unused last week, cap is 50
    st = pacer.state("claude", now)
    assert st is not None and st.allowance == 150
    assert st.next_tranche_at == ANCHOR + 2 * WEEK_S


def test_route_without_a_tranche_is_not_paced():
    now = ANCHOR + 10
    pacer = Pacer([Tranche("claude", 100)], Ledger(), anchor=ANCHOR)
    assert pacer.state("codex", now) is None
    assert POLICY.decide(REQ, RouteBoard(lambda: now), pacer).route == "claude"


def test_each_route_can_have_its_own_period():
    now = ANCHOR + 1.5 * DAY_S
    ledger = Ledger()
    pacer = Pacer(
        [Tranche("claude", 100), Tranche("api", 30, period_s=MONTH_S),
         Tranche("groq", 10, period_s=DAY_S)],
        ledger, anchor=ANCHOR,
    )
    assert pacer.window("claude", now) == (ANCHOR, ANCHOR + WEEK_S)
    assert pacer.window("api", now) == (ANCHOR, ANCHOR + MONTH_S)
    assert pacer.window("groq", now) == (ANCHOR + DAY_S, ANCHOR + 2 * DAY_S)
    assert pacer.window("none", now) is None
