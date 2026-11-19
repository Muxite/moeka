"""Shadow replay of recorded calls through the route policy."""

from __future__ import annotations

import pytest

from nanobot.kernel.route_pacing import DAY_S, WEEK_S, Tranche
from nanobot.kernel.route_policy import Route, RoutePolicy
from nanobot.kernel.route_shadow import ShadowCall, replay

GROQ = Route("groq", "api", frozenset({"text", "json"}), trains_on_inputs=True)
LOCAL = Route("local", "local")
CLAUDE = Route("claude", "cli", frozenset({"text", "repo"}))
CODEX = Route("codex", "cli", frozenset({"text", "repo"}))
POLICY = RoutePolicy.of(
    [GROQ, LOCAL, CLAUDE, CODEX],
    {"short": ("groq", "local"), "repo": ("claude", "codex")},
)


def _call(ts, route, family="short", **kw):
    if family == "repo":
        kw.setdefault("needs", frozenset({"repo"}))
    return ShadowCall(ts, route, family, **kw)


def test_agreeing_calls_are_counted():
    s = replay([_call(1, "groq"), _call(2, "groq")], POLICY)
    assert (s.total, s.agreed, s.deferred) == (2, 2, 0)


def test_policy_would_have_moved_off_a_route_that_just_rate_limited():
    calls = [
        _call(10, "groq", error_kind="rate_limit", retry_after_s=300),
        _call(20, "groq"),  # live path hammered it again
    ]
    s = replay(calls, POLICY)
    assert s.rows[1].decision.route == "local"
    assert [r.call.ts for r in s.disagreements()] == [20]
    assert s.by_reason()["cooldown"] == 1


@pytest.mark.fr("SC-022")
def test_missing_login_disables_the_route_for_the_rest_of_the_replay():
    calls = [_call(1, "claude", "repo", error_kind="auth")] + [
        _call(t, "claude", "repo") for t in (5, 6)
    ]
    s = replay(calls, POLICY)
    assert all(r.decision.route == "codex" for r in s.rows[1:])
    assert s.by_reason()["disabled"] == 2


def test_pacing_would_have_moved_work_off_a_route_running_ahead():
    calls = [_call(i, "claude", "repo") for i in range(1, 70)]
    s = replay(calls, POLICY, tranches=[Tranche("claude", 100), Tranche("codex", 100)])
    assert s.rows[0].agrees
    assert any(r.decision.route == "codex" for r in s.rows)
    assert s.by_reason().get("ahead_of_pace", 0) > 0


def test_reserve_defers_routine_work_and_next_week_resets():
    week = [_call(i * 100.0, "claude", "repo") for i in range(1, 91)]
    tr = [Tranche("claude", 100), Tranche("codex", 100)]
    both = [_call(i * 100.0 + 1, "codex", "repo") for i in range(1, 91)]
    s = replay(week + both + [_call(WEEK_S + DAY_S, "claude", "repo")], POLICY, tranches=tr)
    assert s.deferred > 0
    assert s.rows[-1].decision.route is not None


def test_tranche_unit_picks_what_a_call_spends():
    calls = [_call(i * 10.0, "claude", "repo", tokens=30.0) for i in range(1, 6)]
    by_tokens = replay(calls, POLICY, tranches=[Tranche("claude", 100, unit="tokens")])
    by_requests = replay(calls, POLICY, tranches=[Tranche("claude", 100)])
    assert by_tokens.by_reason().get("ahead_of_pace", 0) > by_requests.by_reason().get(
        "ahead_of_pace", 0
    )
