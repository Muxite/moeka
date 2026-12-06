"""Deterministic route policy: which backend serves a request, and what a failure changes.

Pure rules, no I/O and no provider imports. A host feeds in what it knows (the routes it
has, the request, the clock) and gets a :class:`RouteDecision` back. The policy is
consulted in shadow mode first (the decision is logged beside what the live path did);
nothing here sends a request.

Rules, in order:

1. Hard facts filter the routes: required capability, data scope (private material never
   goes to a route that may train on inputs), and health (login present, not cooling down).
2. Among what is left, the family default order wins, then free routes before paid ones.
   A paid route is eligible only when the request allows paid spend; a retry never
   changes that.
3. Failure classes drive the next step, using the classes ``scripts/probe_backends.py``
   emits: ``auth_missing`` disables a route until it is re-enabled, ``rate_limited``
   cools it down until the provider's reset hint, ``timeout`` and ``bad_output`` allow
   one escalation to another route, ``blocked`` and ``error`` only skip the route for
   this request.
4. Weekly tranches (``route_pacing``) pace each subscription route: routes ahead of pace
   are ordered last, the end of a tranche is reserved for ``high`` priority requests, and a
   paced-out route defers routine work to the next tranche.
5. An attempt ceiling bounds retries. When every eligible route is cooling down the
   decision is ``defer`` (queue until ``retry_at``), never a silent paid fallback.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from nanobot.kernel.route_pacing import Pacer

FailureClass = Literal[
    "auth_missing", "rate_limited", "timeout", "bad_output", "blocked", "error"
]
Mode = Literal["direct", "delegate", "defer", "stop"]
Privacy = Literal["private", "public"]
Priority = Literal["routine", "high"]

FAILURE_CLASSES: frozenset[str] = frozenset(
    {"auth_missing", "rate_limited", "timeout", "bad_output", "blocked", "error"}
)
DEFAULT_COOLDOWN_S = 60.0
MAX_COOLDOWN_S = 24 * 3600.0
# Failures that justify exactly one escalation to a different route.
_ESCALATING = frozenset({"timeout", "bad_output"})

# Mapping from the kernel's typed LLM error kinds (``nanobot.kernel.llm_errors``).
_KIND_TO_CLASS: dict[str, FailureClass] = {
    "auth": "auth_missing",
    "quota": "rate_limited",
    "rate_limit": "rate_limited",
    "transient": "error",
    "timeout": "timeout",
    "parse": "bad_output",
    "truncated": "bad_output",
    "content_filter": "blocked",
}


def failure_class(kind: str | None) -> FailureClass:
    """Map an ``LLMError.kind`` (or a probe class) onto a route failure class."""
    k = (kind or "").strip().lower()
    if k in FAILURE_CLASSES:
        return k  # type: ignore[return-value]
    return _KIND_TO_CLASS.get(k, "error")


@dataclass(frozen=True)
class Route:
    """One backend the policy may choose.

    ``kind`` is ``api`` (an HTTP provider), ``cli`` (a worker CLI under a moeka-owned
    login, repo-level jobs) or ``local`` (a local model, opportunistic). ``paid`` is True
    when a call costs extra money beyond a subscription or free tier. ``trains_on_inputs``
    marks free tiers that may train on prompts; private requests never reach them.
    """

    name: str
    kind: Literal["api", "cli", "local"] = "api"
    capabilities: frozenset[str] = frozenset({"text"})
    paid: bool = False
    trains_on_inputs: bool = False


@dataclass(frozen=True)
class RouteRequest:
    """What the caller needs, in terms the policy can check."""

    task_family: str
    needs: frozenset[str] = frozenset({"text"})
    privacy: Privacy = "public"
    allow_paid: bool = False
    priority: Priority = "routine"
    # Earlier attempts for this request, oldest first: (route name, failure class).
    prior_failures: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    mode: Mode
    route: str | None
    reasons: tuple[str, ...]
    retry_at: float | None = None
    considered: tuple[str, ...] = ()

    def as_event(self) -> dict[str, object]:
        """Flat form for shadow logging."""
        return {
            "mode": self.mode,
            "route": self.route,
            "reasons": list(self.reasons),
            "retry_at": self.retry_at,
            "considered": list(self.considered),
        }


@dataclass
class _Health:
    disabled: str | None = None  # failure class that disabled the route
    cooldown_until: float = 0.0


class RouteBoard:
    """Per-route health shared across requests: disabled logins and quota cooldowns."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._health: dict[str, _Health] = {}

    def now(self) -> float:
        return self._clock()

    def _get(self, route: str) -> _Health:
        return self._health.setdefault(route, _Health())

    def report(
        self, route: str, fail: str, *, retry_after_s: float | None = None
    ) -> None:
        """Record a failure so later requests see it. ``fail`` is a failure class."""
        cls = failure_class(fail)
        h = self._get(route)
        if cls == "auth_missing":
            h.disabled = cls
        elif cls == "rate_limited":
            wait = DEFAULT_COOLDOWN_S if not retry_after_s or retry_after_s <= 0 else retry_after_s
            h.cooldown_until = max(h.cooldown_until, self._clock() + min(wait, MAX_COOLDOWN_S))

    def enable(self, route: str) -> None:
        """Clear a disabled route (after the owner fixed the login) and its cooldown."""
        self._health[route] = _Health()

    def disabled(self, route: str) -> str | None:
        return self._get(route).disabled

    def cooldown_until(self, route: str) -> float:
        h = self._get(route)
        return h.cooldown_until if h.cooldown_until > self._clock() else 0.0

    def status(self) -> dict[str, dict[str, object]]:
        now = self._clock()
        return {
            name: {
                "disabled": h.disabled,
                "cooldown_s": max(0.0, round(h.cooldown_until - now, 1)),
            }
            for name, h in sorted(self._health.items())
        }


@dataclass(frozen=True)
class RoutePolicy:
    """Routes plus per-family default order. ``defaults`` lists route names, best first."""

    routes: Mapping[str, Route]
    defaults: Mapping[str, Sequence[str]] = field(default_factory=dict[str, Sequence[str]])
    max_attempts: int = 3

    @classmethod
    def of(
        cls,
        routes: Iterable[Route],
        defaults: Mapping[str, Sequence[str]] | None = None,
        *,
        max_attempts: int = 3,
    ) -> RoutePolicy:
        return cls({r.name: r for r in routes}, dict(defaults or {}), max_attempts)

    def decide(
        self, req: RouteRequest, board: RouteBoard, pacer: Pacer | None = None
    ) -> RouteDecision:
        reasons: list[str] = []
        if len(req.prior_failures) >= self.max_attempts:
            return RouteDecision("stop", None, ("attempt_ceiling",))

        escalations = sum(1 for _, c in req.prior_failures if c in _ESCALATING)
        if escalations > 1:
            return RouteDecision("stop", None, ("escalation_used",))
        failed_here = {r for r, _ in req.prior_failures}

        # 1. hard facts
        capable: list[Route] = []
        for route in self.routes.values():
            if not req.needs <= route.capabilities:
                continue
            if req.privacy == "private" and route.trains_on_inputs:
                reasons.append(f"privacy:{route.name}")
                continue
            if route.paid and not req.allow_paid:
                reasons.append(f"paid_not_allowed:{route.name}")
                continue
            capable.append(route)
        if not capable:
            return RouteDecision("stop", None, ("no_capable_route", *reasons))

        usable: list[Route] = []
        waits: list[float] = []
        ahead: set[str] = set()
        now = board.now()
        for route in capable:
            if board.disabled(route.name):
                reasons.append(f"disabled:{route.name}")
            elif route.name in failed_here:
                reasons.append(f"tried:{route.name}")
            elif (until := board.cooldown_until(route.name)) > 0:
                reasons.append(f"cooldown:{route.name}")
                waits.append(until)
            else:
                pace = pacer.state(route.name, now) if pacer is not None else None
                if pace is not None and req.priority == "routine":
                    if not pace.routine_open:
                        reasons.append(f"paced_out:{route.name}")
                        waits.append(pace.next_tranche_at)
                        continue
                    if pace.ahead:
                        ahead.add(route.name)
                        reasons.append(f"ahead_of_pace:{route.name}")
                usable.append(route)

        considered = tuple(r.name for r in capable)
        if not usable:
            if waits:
                return RouteDecision("defer", None, ("all_cooling_down", *reasons),
                                     retry_at=min(waits), considered=considered)
            return RouteDecision("stop", None, ("no_usable_route", *reasons), considered=considered)

        # 2. default order for the family, then free before paid, then declared order
        order = {n: i for i, n in enumerate(self.defaults.get(req.task_family, ()))}
        usable.sort(key=lambda r: (r.name in ahead, order.get(r.name, len(order)), r.paid))
        pick = usable[0]
        if req.prior_failures:
            reasons.append("escalated")
        reasons.append(f"family:{req.task_family}")
        return RouteDecision(
            "delegate" if pick.kind == "cli" else "direct",
            pick.name,
            tuple(reasons),
            considered=considered,
        )
