"""A job's cost = its own model calls + its workers' usage, shown in /jobs <id> (spec 017)."""

from __future__ import annotations

import itertools
import sqlite3
import time
from pathlib import Path

import pytest

from nanobot.command.builtin import format_jobs
from nanobot.kernel.job_cost import descendants, summarize
from nanobot.kernel.jobs import JobStore
from nanobot.llm_usage.models import LLMCallRecord
from nanobot.llm_usage.store import LLMUsageStore
from nanobot.providers.base import LLMUsage

_clock = itertools.count(int(time.time() * 1000))


def _call(job_id: str, tokens_in: int, cost: float | None) -> LLMCallRecord:
    return LLMCallRecord(
        started_at_ms=next(_clock), duration_ms=5, provider="anthropic", model="haiku",
        source="user", stream=False, finish_reason="stop", cost_usd=cost, job_id=job_id,
        usage=LLMUsage.reported(input_tokens=tokens_in, output_tokens=10),
    )


@pytest.fixture
def world(tmp_path: Path):
    jobs = JobStore(tmp_path / "jobs.sqlite3")
    usage = LLMUsageStore(tmp_path / "u.sqlite3")
    workers = sqlite3.connect(":memory:")
    workers.execute(
        "CREATE TABLE worker_usage (ts REAL, backend TEXT, job_id TEXT, cost_usd REAL,"
        " input_tokens INTEGER, output_tokens INTEGER)"
    )
    parent = jobs.open_job(session_key="s", request_text="cut the reel")
    worker = jobs.open_job(session_key="s", request_text="render", role="worker")
    jobs.link_child(parent.id, worker.id, "worker")
    other = jobs.open_job(session_key="s", request_text="unrelated")
    yield jobs, usage, workers, parent, worker, other
    jobs.close()


@pytest.mark.fr("SC-020")
def test_parent_cost_includes_its_calls_and_its_workers(world) -> None:
    jobs, usage, workers, parent, worker, other = world
    usage.record(_call(parent.id, 100, 0.01))
    usage.record(_call(parent.id, 200, 0.02))
    usage.record(_call(other.id, 5_000, 9.0))
    workers.execute("INSERT INTO worker_usage VALUES (1,'codex',?,0,4000,300)", (worker.id,))
    workers.execute("INSERT INTO worker_usage VALUES (1,'claude',?,0.25,900,80)", (worker.id,))

    cost = summarize(jobs, usage, parent.id, workers)
    assert cost.requests == 2 and cost.worker_runs == 2
    assert cost.total_cost_usd == pytest.approx(0.28)
    assert cost.total_tokens == (100 + 200 + 20) + (4000 + 300 + 900 + 80)
    assert cost.children == (worker.id,)
    assert summarize(jobs, usage, other.id, workers).requests == 1


def test_a_job_with_no_spend_reads_as_zero(world) -> None:
    jobs, usage, workers, parent, *_ = world
    assert summarize(jobs, usage, parent.id, workers).total_tokens == 0
    assert summarize(jobs, usage, parent.id, None).line().startswith("$0.0000")


@pytest.mark.fr("SC-020")
def test_unpriced_calls_are_counted_not_hidden(world) -> None:
    jobs, usage, workers, parent, *_ = world
    usage.record(_call(parent.id, 100, None))
    assert "1 calls unpriced" in summarize(jobs, usage, parent.id, workers).line()


def test_descendants_are_bounded(world) -> None:
    jobs, _, _, parent, worker, _ = world
    jobs.link_child(worker.id, parent.id, "loop")  # a cycle must not hang
    assert descendants(jobs, parent.id) == [worker.id]


@pytest.mark.fr("SC-020")
def test_jobs_command_shows_cost_for_one_job(world) -> None:
    jobs, usage, workers, parent, *_ = world
    usage.record(_call(parent.id, 100, 0.01))
    text = format_jobs(jobs, parent.id, lambda jid: summarize(jobs, usage, jid, workers).line())
    assert "Cost: $0.0100" in text
    assert "Cost:" not in format_jobs(jobs, parent.id)  # without a source, no cost line
