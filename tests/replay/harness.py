"""Replay a recorded conversation through a real ``AgentLoop`` with a scripted model.

A fixture is JSON: who writes, what the owner says, and what the model does on each call. The loop,
job record, hooks, tools and bus are real; only the model is scripted. Used by
``tests/replay/test_replays.py`` and by ``scripts/transcript.py``.

Fixture shape::

    {"name": "...", "about": "...", "channel": "telegram", "chat_id": "42",
     "owner": "what the owner types",
     "ack_after_s": 0.05, "restrict_to_workspace": false,
     "model": [ {"delay_s": 0.2, "say": "..."},                 # a reply
                {"tool": {"name": "read_file", "arguments": {}}}, # a tool call ("tools": [..] for several)
                {"say": ""} ],                                    # an empty reply
     "expect": {"final_contains": [], "final_excludes": [], "outbound_contains": [],
                "job_state": "outcome_unknown", "failure_side": "moeka", "failure_cause": "..."}}
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from nanobot.agent.loop import AgentLoop
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMResponse, ToolCallRequest

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        p = FIXTURES / (p.name if p.suffix else p.name + ".json")
    return json.loads(p.read_text(encoding="utf-8"))


def fixture_paths() -> list[Path]:
    return sorted(FIXTURES.glob("*.json"))


@dataclass
class Line:
    at: float  # seconds since the owner sent the message
    who: str  # owner | moeka | model | tool
    text: str


@dataclass
class ReplayResult:
    fixture: dict[str, Any]
    final: str
    outbound: list[str]
    job: Any
    history: list[Any]
    lines: list[Line] = field(default_factory=list)


def _script(items: list[dict[str, Any]], lines: list[Line], t0: float):
    queue = list(items)

    async def call(*_a: Any, **_kw: Any) -> LLMResponse:
        if not queue:
            raise AssertionError("the fixture's model script ran out of replies")
        item = queue.pop(0)
        if item.get("delay_s"):
            await asyncio.sleep(float(item["delay_s"]))
        calls = []
        wanted = [item["tool"]] if "tool" in item else list(item.get("tools", []))
        for n, t in enumerate(wanted):
            calls.append(
                ToolCallRequest(id=t.get("id", f"call{n + 1}"), name=t["name"], arguments=t["arguments"])
            )
            lines.append(Line(time.monotonic() - t0, "model", f"calls {t['name']}({t['arguments']})"))
        if not wanted:
            lines.append(Line(time.monotonic() - t0, "model", repr(item.get("say", ""))))
        return LLMResponse(content=item.get("say", ""), tool_calls=calls)

    return call


@contextmanager
def short_ack(seconds: float):
    """Make the job hook's "heard" ack fire after ``seconds`` instead of the production 8 s."""
    from nanobot.kernel import job_hook

    with patch.object(
        job_hook, "job_hook_factory", partial(job_hook.job_hook_factory, ack_after_s=seconds)
    ):
        yield


async def run_fixture(fixture: dict[str, Any], workdir: Path) -> ReplayResult:
    """Run one fixture in ``workdir`` (a throwaway directory) and return what happened."""
    workspace = workdir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    lines: list[Line] = []
    t0 = time.monotonic()
    provider = MagicMock()
    provider.get_default_model.return_value = "replay-model"
    extra: dict[str, Any] = {}
    if fixture.get("restrict_to_workspace"):
        from nanobot.config.schema import ToolsConfig

        extra["restrict_to_workspace"] = True
        extra["tools_config"] = ToolsConfig(restrict_to_workspace=True)
    with short_ack(float(fixture.get("ack_after_s", 8.0))):
        loop = AgentLoop(
            bus=MessageBus(), provider=provider, workspace=workspace, model="replay-model",
            **extra,
        )
    loop.provider.chat_stream_with_retry = AsyncMock(
        side_effect=_script(fixture["model"], lines, t0)
    )
    for name, text in (fixture.get("tool_results") or {}).items():
        real = loop.tools.execute

        async def canned(tool_name, params, _name=name, _text=text, _real=real, **kw):
            return _text if tool_name == _name else await _real(tool_name, params, **kw)

        loop.tools.execute = canned  # type: ignore[method-assign]

    channel, chat_id = fixture.get("channel", "telegram"), str(fixture.get("chat_id", "42"))
    lines.append(Line(0.0, "owner", fixture["owner"]))
    outbound: list[str] = []

    async def pump() -> None:
        """Timestamp every outbound message as the bus delivers it, like a channel would."""
        while True:
            msg = await loop.bus.consume_outbound()
            outbound.append(msg.content or "")
            lines.append(Line(time.monotonic() - t0, "moeka", msg.content or ""))

    pump_task = asyncio.create_task(pump())
    try:
        reply = await loop._process_message(
            InboundMessage(
                channel=channel, sender_id="owner", chat_id=chat_id, content=fixture["owner"]
            )
        )
        final = (reply.content if reply else "") or ""
        await asyncio.sleep(0.01)  # let the pump see anything published just before the end
        lines.append(Line(time.monotonic() - t0, "moeka", final))
        key = f"{channel}:{chat_id}"
        job = loop.job_store.latest_for_session(key)
        history = loop.job_store.history(job.id) if job else []
    finally:
        pump_task.cancel()
        await asyncio.gather(pump_task, return_exceptions=True)
    lines.sort(key=lambda ln: ln.at)
    return ReplayResult(fixture, final, outbound, job, history, lines)


def check(result: ReplayResult) -> list[str]:
    """Compare a result with the fixture's ``expect`` block; return the mismatches."""
    exp, problems = result.fixture.get("expect", {}), []
    for s in exp.get("final_contains", []):
        if s not in result.final:
            problems.append(f"final answer lacks {s!r}: {result.final!r}")
    for s in exp.get("final_excludes", []):
        if s in result.final:
            problems.append(f"final answer must not contain {s!r}: {result.final!r}")
    for s in exp.get("outbound_contains", []):
        if not any(s in o for o in result.outbound):
            problems.append(f"no outbound message contains {s!r}: {result.outbound!r}")
    if "job_state" in exp and getattr(result.job, "state", None) is None:
        problems.append("no job record was written")
    elif "job_state" in exp and result.job.state.value != exp["job_state"]:
        problems.append(f"job state {result.job.state.value!r}, expected {exp['job_state']!r}")
    last = result.history[-1] if result.history else None
    for field_name, key in (("side", "failure_side"), ("cause", "failure_cause")):
        if key in exp:
            got = getattr(last, field_name, None)
            got = getattr(got, "value", got)
            if got != exp[key]:
                problems.append(f"{key} {got!r}, expected {exp[key]!r}")
    return problems
