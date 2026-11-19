"""Ledger rows become shadow calls; the database is only read."""

from __future__ import annotations

import sqlite3

from nanobot.kernel.route_ledger import DEFAULT_MAP, RouteMap, Rule, calls_from_db, worker_calls
from nanobot.kernel.route_policy import Route, RoutePolicy
from nanobot.kernel.route_shadow import replay


def _db(with_new_columns: bool) -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    extra = ", job_id TEXT, retry_after_s REAL" if with_new_columns else ""
    c.execute(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, started_at_ms INTEGER, provider TEXT,"
        " model TEXT, finish_reason TEXT, input_tokens INTEGER, output_tokens INTEGER,"
        f" cost_usd REAL, error_kind TEXT, purpose TEXT, error_status_code INTEGER{extra})"
    )
    return c


def test_rows_map_to_routes_and_failures_carry_the_hint():
    c = _db(True)
    c.executemany(
        "INSERT INTO llm_calls(started_at_ms, provider, model, finish_reason, input_tokens,"
        " output_tokens, cost_usd, error_kind, purpose, job_id, retry_after_s)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (2000, "anthropic", "haiku", "stop", 10, 5, 0.01, None, "chat", "j1", None),
            (1000, "groq", "gpt-oss", "error", 0, 0, None, "rate_limit", None, "j1", 30.0),
            (3000, "mystery", "x", "stop", 1, 1, None, None, None, None, None),
        ],
    )
    calls = calls_from_db(c)
    assert [x.route for x in calls] == ["groq", "anthropic"]  # oldest first, unmapped skipped
    assert (calls[0].error_kind, calls[0].retry_after_s) == ("rate_limit", 30.0)
    assert calls[1].tokens == 15 and calls[1].usd == 0.01 and calls[1].task_family == "chat"


def test_old_database_without_new_columns_still_reads():
    c = _db(False)
    c.execute("INSERT INTO llm_calls VALUES (1, 5000, 'groq', 'm', 'stop', 1, 1, NULL, NULL, NULL, NULL)")
    (call,) = calls_from_db(c, RouteMap([Rule("g", provider="groq")]))
    assert (call.route, call.job_id, call.retry_after_s) == ("g", None, None)


def test_worker_rows_and_end_to_end_replay():
    w = sqlite3.connect(":memory:")
    w.execute(
        "CREATE TABLE worker_usage (ts REAL, backend TEXT, job_id TEXT, cost_usd REAL,"
        " input_tokens INTEGER, output_tokens INTEGER)"
    )
    w.executemany("INSERT INTO worker_usage VALUES (?,?,?,?,?,?)",
                  [(10, "claude", "w1", 0.5, 100, 50), (20, "other", "w2", 0, 1, 1)])
    calls = worker_calls(w)
    assert [(c.route, c.tokens) for c in calls] == [("claude", 150.0)]
    pol = RoutePolicy.of([Route("claude", "cli", frozenset({"text", "repo"}))])
    assert replay(calls, pol).agreed == 1
    assert DEFAULT_MAP.route_of("moeka_gpu", "x") == "local"


def test_failure_kind_is_read_from_the_status_when_the_kind_is_empty():
    c = _db(True)
    rows = [(1000, 401, None), (2000, 429, None), (3000, 500, None), (4000, 401, "rate_limit")]
    c.executemany(
        "INSERT INTO llm_calls(started_at_ms, provider, model, finish_reason, error_kind,"
        " error_status_code) VALUES (?, 'groq', 'm', 'error', ?, ?)",
        [(t, k, s) for t, s, k in rows],
    )
    kinds = [x.error_kind for x in calls_from_db(c)]
    assert kinds == ["auth", "rate_limit", "error", "rate_limit"]
