"""Cost per job: every physical LLM call is attributed to the job it was paid for (spec 017)."""

from __future__ import annotations

import itertools
import sqlite3
import time
from pathlib import Path

import pytest

from nanobot.agent.hook import AgentRunHookContext
from nanobot.kernel.job_hook import JobHook
from nanobot.kernel.jobs import JobStore
from nanobot.llm_usage.context import current_llm_usage_job_id, llm_usage_job_id
from nanobot.llm_usage.models import LLMCallRecord
from nanobot.llm_usage.query import GROUP_BY_CALLS, UsageFilter, job_cost, totals
from nanobot.llm_usage.store import LLMUsageStore
from nanobot.providers.base import LLMUsage

_clock = itertools.count(int(time.time() * 1000))  # recent and distinct: old rows get pruned


def _call(job_id: str | None, tokens_in: int, cost: float | None = None) -> LLMCallRecord:
    return LLMCallRecord(
        started_at_ms=next(_clock), duration_ms=10, provider="groq", model="gpt-oss-120b", source="user",
        stream=False, finish_reason="stop",
        usage=LLMUsage.reported(input_tokens=tokens_in, output_tokens=5),
        cost_usd=cost, job_id=job_id,
    )


@pytest.mark.fr("SC-020")
def test_cost_sums_per_job_and_leaves_other_jobs_alone(tmp_path: Path) -> None:
    store = LLMUsageStore(tmp_path / "u.sqlite3")
    store.record(_call("job-a", 100, 0.01))
    store.record(_call("job-a", 200, 0.02))
    store.record(_call("job-b", 50, 0.5))
    store.record(_call(None, 999, 9.0))

    a = job_cost(store, "job-a")
    assert (a.requests, a.tokens_in, a.tokens_out) == (2, 300, 10)
    assert a.cost_usd == pytest.approx(0.03)
    assert job_cost(store, "job-b").cost_usd == pytest.approx(0.5)
    assert job_cost(store, "nope").requests == 0


def test_group_by_job_and_filter(tmp_path: Path) -> None:
    store = LLMUsageStore(tmp_path / "u.sqlite3")
    store.record(_call("job-a", 10, 0.1))
    store.record(_call("job-b", 20, 0.2))
    assert "job_id" in GROUP_BY_CALLS
    groups = {t.group["job_id"]: t.cost_usd for t in totals(store, group_by=("job_id",))}
    assert groups == pytest.approx({"job-a": 0.1, "job-b": 0.2})
    assert len(totals(store, UsageFilter(job_id="job-b"))) == 1


def test_old_database_gains_the_job_column(tmp_path: Path) -> None:
    path = tmp_path / "u.sqlite3"
    LLMUsageStore(path).record(_call("x", 1))
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX IF EXISTS llm_calls_job_idx")
        db.execute("ALTER TABLE llm_calls DROP COLUMN job_id")
    store = LLMUsageStore(path)  # migrates in place
    store.record(_call("job-new", 7, 0.7))
    assert job_cost(store, "job-new").cost_usd == pytest.approx(0.7)


def test_job_id_is_validated() -> None:
    with pytest.raises(ValueError):
        _call("x" * 65, 1)


def test_context_binding_nests_and_restores() -> None:
    assert current_llm_usage_job_id() is None
    with llm_usage_job_id("j1"):
        assert current_llm_usage_job_id() == "j1"
    assert current_llm_usage_job_id() is None


@pytest.mark.fr("SC-020")
async def test_job_hook_binds_the_job_for_the_run_and_releases_it(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    job = store.open_job(session_key="s", request_text="trim the clip")
    hook = JobHook(store, job.id)
    ctx = AgentRunHookContext(messages=[], stop_reason="completed", tool_events=[], tools_used=[],
                              exception=None)
    await hook.before_run(ctx)
    assert current_llm_usage_job_id() == job.id
    await hook.after_run(ctx)
    await hook.on_finally(ctx)
    assert current_llm_usage_job_id() is None
    store.close()


def test_retry_after_hint_round_trips_and_is_bounded(tmp_path: Path) -> None:
    store = LLMUsageStore(tmp_path / "u.sqlite3")
    limited = LLMCallRecord(
        started_at_ms=next(_clock), duration_ms=1, provider="groq", model="m", source="user",
        stream=False, finish_reason="error", error_status_code=429, error_kind="rate_limit",
        job_id="job-r", retry_after_s=86.4,
    )
    store.record(limited)
    with sqlite3.connect(tmp_path / "u.sqlite3") as db:
        got = db.execute("SELECT retry_after_s FROM llm_calls WHERE job_id = 'job-r'").fetchone()
    assert got == (86.4,)
    with pytest.raises(ValueError):
        LLMCallRecord(started_at_ms=1, duration_ms=1, provider="g", model="m", source="user",
                      stream=False, finish_reason="stop", retry_after_s=-1.0)
