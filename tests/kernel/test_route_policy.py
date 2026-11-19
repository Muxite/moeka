"""Route policy: hard filters, family defaults, failure-class actions, deferral."""

from __future__ import annotations

import pytest

from nanobot.kernel.route_policy import (
    Route,
    RouteBoard,
    RoutePolicy,
    RouteRequest,
    failure_class,
)

LOCAL = Route("local", "local")
GROQ = Route("groq", "api", frozenset({"text", "json"}), trains_on_inputs=True)
GEMINI_FREE = Route("gemini_free", "api", frozenset({"text", "vision"}), trains_on_inputs=True)
GEMINI = Route("gemini", "api", frozenset({"text", "vision"}), paid=True)
ANTHROPIC = Route("anthropic", "api", frozenset({"text", "json", "vision"}), paid=True)
CLAUDE = Route("claude", "cli", frozenset({"text", "repo"}))
CODEX = Route("codex", "cli", frozenset({"text", "repo"}))

POLICY = RoutePolicy.of(
    [LOCAL, GROQ, GEMINI_FREE, GEMINI, ANTHROPIC, CLAUDE, CODEX],
    {
        "short_json": ("groq", "local", "anthropic"),
        "vision": ("gemini_free", "gemini"),
        "repo": ("claude", "codex"),
    },
)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _board() -> tuple[RouteBoard, Clock]:
    clock = Clock()
    return RouteBoard(clock), clock


def test_family_default_wins_and_free_beats_paid():
    board, _ = _board()
    d = POLICY.decide(RouteRequest("short_json", frozenset({"json"})), board)
    assert (d.mode, d.route) == ("direct", "groq")
    assert "family:short_json" in d.reasons


@pytest.mark.fr("SC-026")
def test_paid_route_needs_explicit_allowance():
    board, _ = _board()
    board.report("groq", "rate_limited", retry_after_s=120)
    d = POLICY.decide(RouteRequest("short_json", frozenset({"json"})), board)
    assert d.mode == "defer" and d.route is None
    assert "paid_not_allowed:anthropic" in d.reasons
    paid = POLICY.decide(RouteRequest("short_json", frozenset({"json"}), allow_paid=True), board)
    assert paid.route == "anthropic"


@pytest.mark.fr("SC-025")
def test_private_footage_never_reaches_a_free_tier_that_trains():
    board, _ = _board()
    d = POLICY.decide(
        RouteRequest("vision", frozenset({"vision"}), privacy="private", allow_paid=True), board
    )
    assert d.route == "gemini"
    assert "privacy:gemini_free" in d.reasons
    no_paid = POLICY.decide(
        RouteRequest("vision", frozenset({"vision"}), privacy="private"), board
    )
    assert no_paid.mode == "stop" and no_paid.route is None


def test_missing_capability_stops_with_reason():
    board, _ = _board()
    d = POLICY.decide(RouteRequest("vision", frozenset({"audio"})), board)
    assert (d.mode, d.reasons[0]) == ("stop", "no_capable_route")


@pytest.mark.fr("SC-022")
def test_auth_missing_disables_until_enabled():
    board, _ = _board()
    board.report("claude", "auth_missing")
    req = RouteRequest("repo", frozenset({"repo"}))
    d = POLICY.decide(req, board)
    assert d.route == "codex" and d.mode == "delegate"
    assert "disabled:claude" in d.reasons
    board.enable("claude")
    assert POLICY.decide(req, board).route == "claude"


@pytest.mark.fr("SC-021")
def test_rate_limit_cools_down_then_recovers():
    board, clock = _board()
    board.report("groq", "rate_limited", retry_after_s=30)
    req = RouteRequest("short_json", frozenset({"json"}))
    d = POLICY.decide(req, board)
    assert d.mode == "defer" and d.retry_at == 1030.0
    clock.t = 1031.0
    assert POLICY.decide(req, board).route == "groq"


def test_rate_limit_without_hint_uses_default_cooldown_and_caps_large_hints():
    board, clock = _board()
    board.report("groq", "rate_limited")
    assert board.cooldown_until("groq") == 1060.0
    board.report("local", "rate_limited", retry_after_s=10**9)
    assert board.cooldown_until("local") == clock.t + 24 * 3600


@pytest.mark.fr("SC-021")
def test_other_route_serves_while_one_cools_down():
    board, _ = _board()
    board.report("groq", "rate_limited", retry_after_s=300)
    d = POLICY.decide(RouteRequest("short_json", frozenset({"text"})), board)
    assert d.route == "local"


def test_timeout_escalates_once_then_stops():
    board, _ = _board()
    req = RouteRequest("repo", frozenset({"repo"}), prior_failures=(("claude", "timeout"),))
    d = POLICY.decide(req, board)
    assert d.route == "codex" and "escalated" in d.reasons
    again = RouteRequest(
        "repo", frozenset({"repo"}),
        prior_failures=(("claude", "timeout"), ("codex", "bad_output")),
    )
    assert POLICY.decide(again, board).reasons == ("escalation_used",)


def test_blocked_and_error_only_skip_the_route_for_this_request():
    board, _ = _board()
    req = RouteRequest("repo", frozenset({"repo"}), prior_failures=(("claude", "blocked"),))
    assert POLICY.decide(req, board).route == "codex"
    # the board is unchanged: a fresh request still prefers claude
    assert POLICY.decide(RouteRequest("repo", frozenset({"repo"})), board).route == "claude"


def test_attempt_ceiling():
    board, _ = _board()
    fails = (("a", "error"), ("b", "error"), ("c", "error"))
    d = POLICY.decide(RouteRequest("repo", frozenset({"repo"}), prior_failures=fails), board)
    assert (d.mode, d.reasons) == ("stop", ("attempt_ceiling",))


@pytest.mark.fr("SC-026")
def test_retry_never_enables_paid_spend():
    board, _ = _board()
    board.report("groq", "rate_limited", retry_after_s=60)
    req = RouteRequest("short_json", frozenset({"json"}), prior_failures=(("groq", "error"),))
    d = POLICY.decide(req, board)
    assert d.route != "anthropic"


def test_failure_class_mapping():
    assert failure_class("auth") == "auth_missing"
    assert failure_class("rate_limit") == "rate_limited"
    assert failure_class("quota") == "rate_limited"
    assert failure_class("parse") == "bad_output"
    assert failure_class("timeout") == "timeout"
    assert failure_class("content_filter") == "blocked"
    assert failure_class("blocked") == "blocked"
    assert failure_class(None) == "error"
    assert failure_class("weird") == "error"


def test_board_status_and_event_shape():
    board, _ = _board()
    board.report("claude", "auth_missing")
    board.report("groq", "rate_limited", retry_after_s=20)
    s = board.status()
    assert s["claude"]["disabled"] == "auth_missing"
    assert s["groq"]["cooldown_s"] == 20.0
    d = POLICY.decide(RouteRequest("repo", frozenset({"repo"})), board)
    assert d.as_event()["route"] == "codex"
