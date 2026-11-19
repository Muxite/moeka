"""Turn the usage ledger into shadow-replay input. Read-only: it never writes the database.

``calls_from_db`` reads ``llm_calls`` (every model call, with provider, model, error kind,
retry hint, tokens and cost) and ``worker_calls`` reads the worker manager's
``worker_usage`` (Claude Code and Codex runs). A :class:`RouteMap` says which route a
provider and model belong to; rows that match no rule are left out of the replay.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from nanobot.kernel.route_shadow import ShadowCall


@dataclass(frozen=True)
class Rule:
    """First match wins. Empty strings match anything; matching is case-insensitive substring."""

    route: str
    provider: str = ""
    model: str = ""


class RouteMap:
    def __init__(self, rules: Sequence[Rule]) -> None:
        self._rules = list(rules)

    def route_of(self, provider: str | None, model: str | None) -> str | None:
        p, m = (provider or "").lower(), (model or "").lower()
        for r in self._rules:
            if r.provider.lower() in p and r.model.lower() in m:
                return r.route
        return None


DEFAULT_MAP = RouteMap([
    Rule("groq", provider="groq"),
    Rule("local", provider="moeka_gpu"),
    Rule("anthropic", provider="anthropic"),
    Rule("gemini", provider="gemini"),
])


_STATUS_KIND = {401: "auth", 403: "auth", 408: "timeout", 429: "rate_limit", 504: "timeout"}


def _failure_kind(kind: str | None, status: int | None) -> str:
    """The recorded error kind, or one read from the HTTP status when the kind is empty."""
    return kind or _STATUS_KIND.get(int(status or 0), "error")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608


def calls_from_db(
    conn: sqlite3.Connection,
    route_map: RouteMap = DEFAULT_MAP,
    *,
    since_ms: int | None = None,
    family_of_purpose: bool = True,
) -> list[ShadowCall]:
    """Recorded model calls as :class:`ShadowCall`, oldest first. Old databases without the
    spec 017 columns still read (those fields come back empty)."""
    cols = _columns(conn, "llm_calls")
    want = ["started_at_ms", "provider", "model", "finish_reason", "input_tokens",
            "output_tokens", "cost_usd", "error_kind", "purpose", "job_id", "retry_after_s",
            "error_status_code"]
    select = ", ".join(c if c in cols else f"NULL AS {c}" for c in want)
    sql = f"SELECT {select} FROM llm_calls"  # noqa: S608
    params: list[object] = []
    if since_ms is not None:
        sql += " WHERE started_at_ms >= ?"
        params.append(since_ms)
    sql += " ORDER BY started_at_ms"
    out: list[ShadowCall] = []
    for row in conn.execute(sql, params):
        ts_ms, provider, model, finish, tin, tout, cost, kind, purpose, job, retry, status = row
        route = route_map.route_of(provider, model)
        if route is None or ts_ms is None:
            continue
        failed = finish in ("error", "cancelled")
        out.append(ShadowCall(
            ts=ts_ms / 1000.0,
            route=route,
            task_family=(purpose or "general") if family_of_purpose else "general",
            error_kind=_failure_kind(kind, status) if failed else None,
            retry_after_s=retry,
            tokens=float((tin or 0) + (tout or 0)),
            usd=float(cost or 0.0),
            job_id=job,
        ))
    return out


def worker_calls(
    conn: sqlite3.Connection, backends: Iterable[str] = ("claude", "codex"), *,
    since_ts: float | None = None,
) -> list[ShadowCall]:
    """Worker runs from ``worker_usage``. Workers are repo jobs, so ``needs`` is ``repo``."""
    out: list[ShadowCall] = []
    allowed = set(backends)
    sql = "SELECT ts, backend, job_id, cost_usd, input_tokens, output_tokens FROM worker_usage"
    params: list[object] = []
    if since_ts is not None:
        sql += " WHERE ts >= ?"
        params.append(since_ts)
    for ts, backend, job, cost, tin, tout in conn.execute(sql + " ORDER BY ts", params):
        if backend not in allowed:
            continue
        out.append(ShadowCall(
            ts=float(ts), route=backend, task_family="repo", needs=frozenset({"repo"}),
            tokens=float((tin or 0) + (tout or 0)), usd=float(cost or 0.0), job_id=job,
        ))
    return out
