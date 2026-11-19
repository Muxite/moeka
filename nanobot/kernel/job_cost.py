"""What a job cost: its own model calls plus the workers it started (spec 017).

Model calls are rows in ``llm_calls`` carrying the job id. A worker (Claude Code or Codex) is
its own child job whose tokens are recorded by the worker manager, so a parent's cost is its
own calls plus every descendant's calls and worker usage. Subscription backends report no
dollar cost (Codex reports zero), so tokens are always kept beside dollars.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from nanobot.llm_usage.query import job_cost


@dataclass(frozen=True, slots=True)
class JobCost:
    job_id: str
    requests: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    unpriced_requests: int = 0
    worker_runs: int = 0
    worker_tokens_in: int = 0
    worker_tokens_out: int = 0
    worker_cost_usd: float = 0.0
    children: tuple[str, ...] = field(default_factory=tuple)

    @property
    def total_cost_usd(self) -> float:
        return self.cost_usd + self.worker_cost_usd

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out + self.worker_tokens_in + self.worker_tokens_out

    def line(self) -> str:
        """One human line: dollars, tokens and what was unpriced or subscription-paid."""
        parts = [f"${self.total_cost_usd:.4f}", f"{self.total_tokens:,} tokens"]
        if self.requests:
            parts.append(f"{self.requests} model calls")
        if self.worker_runs:
            parts.append(f"{self.worker_runs} worker runs")
        if self.unpriced_requests:
            parts.append(f"{self.unpriced_requests} calls unpriced")
        return ", ".join(parts)


def descendants(jobs: Any, job_id: str, *, limit: int = 200) -> list[str]:
    """Every child job id under *job_id* (breadth first, bounded; a cycle cannot loop)."""
    seen: list[str] = []
    queue = [job_id]
    while queue and len(seen) < limit:
        for child in jobs.children(queue.pop(0)):
            if child.id not in seen and child.id != job_id:
                seen.append(child.id)
                queue.append(child.id)
    return seen


def summarize(
    jobs: Any, usage_store: Any, job_id: str, worker_db: sqlite3.Connection | None = None,
) -> JobCost:
    """Cost of *job_id* and its descendants. *worker_db* is the worker manager's connection."""
    ids = [job_id, *descendants(jobs, job_id)]
    requests = tokens_in = tokens_out = unpriced = 0
    cost = 0.0
    for jid in ids:
        t = job_cost(usage_store, jid)
        requests += t.requests
        tokens_in += t.tokens_in
        tokens_out += t.tokens_out
        unpriced += t.unpriced_requests
        cost += t.cost_usd
    runs = w_in = w_out = 0
    w_cost = 0.0
    if worker_db is not None:
        marks = ",".join("?" * len(ids))
        row = worker_db.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0),"  # noqa: S608
            f" COALESCE(SUM(cost_usd),0) FROM worker_usage WHERE job_id IN ({marks})", ids,
        ).fetchone()
        runs, w_in, w_out, w_cost = int(row[0]), int(row[1]), int(row[2]), float(row[3])
    return JobCost(
        job_id, requests, tokens_in, tokens_out, cost, unpriced, runs, w_in, w_out, w_cost,
        tuple(ids[1:]),
    )
