#!/usr/bin/env python3
"""Replay the real usage ledger through the route policy (read-only, sends nothing).

Usage: python scripts/route_replay.py [--days N] [--db PATH] [--workers PATH]
Tranches below are the owner's numbers (2026-11-19): API $100 per month, Groq 1000 requests
per day, Claude Code and Codex weekly in tokens (placeholders until /quota readings give a
tokens-per-percent estimate). Edit them here, or pass them from a config once one exists.
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path

from nanobot.kernel.route_ledger import calls_from_db, worker_calls
from nanobot.kernel.route_pacing import DAY_S, MONTH_S, Tranche
from nanobot.kernel.route_policy import Route, RoutePolicy
from nanobot.kernel.route_shadow import replay

ROUTES = [
    Route("local", "local", frozenset({"text"})),
    Route("groq", "api", frozenset({"text", "json"}), trains_on_inputs=True),
    Route("anthropic", "api", frozenset({"text", "json", "vision"}), paid=True),
    Route("claude", "cli", frozenset({"text", "repo"})),
    Route("codex", "cli", frozenset({"text", "repo"})),
]
DEFAULTS = {"general": ("local", "groq", "anthropic"), "repo": ("claude", "codex")}
TRANCHES = [
    Tranche("anthropic", 100.0, period_s=MONTH_S, unit="usd"),
    Tranche("groq", 1000, period_s=DAY_S, unit="requests"),
    Tranche("claude", 50_000_000, unit="tokens"),  # placeholder capacity
    Tranche("codex", 50_000_000, unit="tokens"),  # placeholder capacity
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--db", default=str(Path.home() / ".nanobot" / "llm_usage.sqlite3"))
    ap.add_argument("--workers", help="worker manager sqlite file (worker_usage table)")
    a = ap.parse_args()
    since = time.time() - a.days * DAY_S
    calls = []
    with sqlite3.connect(f"file:{a.db}?mode=ro", uri=True) as c:
        calls += calls_from_db(c, since_ms=int(since * 1000))
    if a.workers:
        with sqlite3.connect(f"file:{a.workers}?mode=ro", uri=True) as c:
            calls += worker_calls(c, since_ts=since)
    s = replay(calls, RoutePolicy.of(ROUTES, DEFAULTS), tranches=TRANCHES, anchor=since)
    print(f"calls replayed: {s.total}  agreed with live path: {s.agreed}"
          f"  deferred: {s.deferred}  stopped: {s.stopped}")
    print("reasons:", s.by_reason())
    moved: dict[tuple[str, str], int] = {}
    for r in s.disagreements():
        key = (r.call.route, str(r.decision.route or r.decision.mode))
        moved[key] = moved.get(key, 0) + 1
    for (live, shadow), n in sorted(moved.items(), key=lambda kv: -kv[1])[:10]:
        print(f"  live {live:10s} -> policy {shadow:10s} x{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
