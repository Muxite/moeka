"""Percent-only routes: readings are the authority, ledger tokens bridge between them."""

from __future__ import annotations

from nanobot.kernel.route_gauge import Gauge
from nanobot.kernel.route_pacing import DAY_S, WEEK_S, Pacer, Tranche
from nanobot.kernel.route_policy import Route, RouteBoard, RoutePolicy, RouteRequest

RESET = 10 * WEEK_S  # the page says the week resets here
START = RESET - WEEK_S


class Tokens:
    def __init__(self) -> None:
        self.ev: list[tuple[float, float]] = []

    def __call__(self, route: str, a: float, b: float) -> float:
        return sum(n for t, n in self.ev if a <= t < b)


def _gauge():
    tok = Tokens()
    return tok, Gauge(tok, {"claude": WEEK_S})


def test_unknown_until_a_reading_exists():
    _, g = _gauge()
    assert g.spent_pct("claude", START, START + DAY_S) is None
    assert g.capacity("claude") is None


def test_reading_sets_period_and_capacity():
    tok, g = _gauge()
    tok.ev.append((START + 10, 200_000))
    g.observe("claude", START + DAY_S, 10.0, resets_at=RESET)
    assert g.anchor("claude") == START
    assert g.capacity("claude") == 2_000_000


def test_spend_is_last_reading_plus_tokens_since():
    tok, g = _gauge()
    tok.ev += [(START + 10, 200_000), (START + 2 * DAY_S, 100_000)]
    g.observe("claude", START + DAY_S, 10.0, resets_at=RESET)
    assert g.spent_pct("claude", START, START + 3 * DAY_S) == 15.0


def test_small_percentages_are_too_noisy_to_divide_by():
    tok, g = _gauge()
    tok.ev.append((START + 10, 5_000))
    g.observe("claude", START + 60, 1.0, resets_at=RESET)
    assert g.capacity("claude") is None
    assert g.spent_pct("claude", START, START + 120) == 1.0


def test_capacity_from_an_earlier_week_paces_the_next_one_before_any_reading():
    tok, g = _gauge()
    tok.ev.append((START + 10, 400_000))
    g.observe("claude", START + 3 * DAY_S, 20.0, resets_at=RESET)  # 2M tokens = 100%
    nxt = RESET + 2 * DAY_S
    tok.ev.append((RESET + 10, 1_000_000))
    assert g.spent_pct("claude", RESET, nxt) == 50.0


def test_uncalibrated_route_is_not_paced_and_pacing_starts_after_a_reading():
    tok, g = _gauge()
    claude = Route("claude", "cli", frozenset({"text"}))
    codex = Route("codex", "cli", frozenset({"text"}))
    pol = RoutePolicy.of([claude, codex], {"x": ("claude", "codex")})
    now = START + DAY_S
    pacer = Pacer([Tranche("claude", 100, unit="percent", anchor=START)], g.spent_pct, anchor=0)
    board = RouteBoard(lambda: now)
    req = RouteRequest("x")
    assert pol.decide(req, board, pacer).route == "claude"  # blind: no pacing applied
    g.observe("claude", now, 60.0, resets_at=RESET)  # 60% after 1 of 7 days
    d = pol.decide(req, board, pacer)
    assert d.route == "codex" and "ahead_of_pace:claude" in d.reasons
