"""Shadow mode for the route policy: log what it would choose next to what really ran.

Nothing here changes a request. ``observe`` is called once per turn at the loop's model
selection seam; it asks the policy for a decision, appends one JSON line with the live
provider beside it, and swallows every error so a logging problem can never fail a turn.
The line is the evidence a later promotion to live routing is judged on.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

from nanobot.kernel.route_ledger import DEFAULT_MAP, RouteMap
from nanobot.kernel.route_pacing import DAY_S, MONTH_S, Pacer, Tranche
from nanobot.kernel.route_policy import (
    Route,
    RouteBoard,
    RoutePolicy,
    RouteRequest,
)

DEFAULT_ROUTES = (
    Route("groq", "api", frozenset({"text", "json"}), trains_on_inputs=True),
    Route("anthropic", "api", frozenset({"text", "json", "vision"}), paid=True),
    Route("claude", "cli", frozenset({"repo"})),
    Route("codex", "cli", frozenset({"repo"})),
)
DEFAULT_FAMILIES = {"general": ("groq", "anthropic"), "repo": ("claude", "codex")}
DEFAULT_TRANCHES = (
    Tranche("anthropic", 100.0, period_s=MONTH_S, unit="usd"),
    Tranche("groq", 1000, period_s=DAY_S, unit="requests"),
)


class ShadowLogger:
    def __init__(
        self,
        path: Path,
        policy: RoutePolicy | None = None,
        *,
        route_map: RouteMap = DEFAULT_MAP,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._policy = policy or RoutePolicy.of(DEFAULT_ROUTES, DEFAULT_FAMILIES)
        self._map = route_map
        self._clock = clock
        self.board = RouteBoard(clock)

    def observe(
        self,
        *,
        provider: str | None,
        model: str | None,
        task_family: str = "general",
        needs: frozenset[str] = frozenset({"text"}),
        privacy: str = "public",
        allow_paid: bool = False,
    ) -> dict[str, object] | None:
        """Record one decision beside the live route. Returns the row, or None on any error."""
        try:
            live = self._map.route_of(provider, model)
            decision = self._policy.decide(
                RouteRequest(task_family, needs, privacy=privacy, allow_paid=allow_paid),  # type: ignore[arg-type]
                self.board,
            )
            row: dict[str, object] = {
                "ts": round(self._clock(), 3),
                "live_provider": provider,
                "live_model": model,
                "live_route": live,
                "task_family": task_family,
                "agrees": decision.route is not None and decision.route == live,
                "decision": decision.as_event(),
            }
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            return row
        except Exception:  # noqa: BLE001 - shadow logging must never fail a turn
            return None


__all__ = ["DEFAULT_FAMILIES", "DEFAULT_ROUTES", "DEFAULT_TRANCHES", "Pacer", "ShadowLogger"]
