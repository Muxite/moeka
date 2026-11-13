#!/usr/bin/env python3
"""Turn one real owner request from an exported session into a draft replay fixture.

Usage:
    python scripts/capture_replay.py session.jsonl [--turn N] > tests/replay/fixtures/<name>.json

``session.jsonl`` is ``SqliteSessionStore.dump_jsonl(key)`` output (or ``nanobot sessions``
export). ``--turn`` picks the Nth owner message (default: the last). The draft keeps the owner's
text and what the model did after it (replies and tool calls); tool results are not replayed
(the real tools run), so check the draft by running it. Read-only. Obvious secrets and ids are
redacted; the owner must still read the draft before it is committed.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_REDACTIONS = [
    (re.compile(r"\b(sk|rk|pk|xox[baprs])-[A-Za-z0-9_-]{8,}"), "<secret>"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), "<bot-token>"),
    (re.compile(r"(?i)\b(bearer|token|api[_-]?key|password)(\s*[=:]\s*)\S+"), r"\1\2<secret>"),
    (re.compile(r"\b\d{8,}\b"), "<id>"),
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def build_draft(messages: list[dict], turn: int | None) -> dict:
    users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if not users:
        raise SystemExit("no owner message in this session")
    start = users[(turn if turn is not None else len(users)) - 1]
    end = next((i for i in users if i > start), len(messages))
    model: list[dict] = []
    for m in messages[start + 1 : end]:
        if m.get("role") != "assistant":
            continue
        calls = m.get("tool_calls") or []
        if calls:
            tools = []
            for c in calls:
                fn = c.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                tools.append({"name": fn.get("name", "?"), "arguments": json.loads(redact(json.dumps(args)))})
            model.append({"tools": tools, "say": redact(_text(m.get("content")))})
        else:
            model.append({"say": redact(_text(m.get("content")))})
    return {
        "name": "DRAFT_rename_me",
        "scenario": "SC-0xx",
        "about": "DRAFT captured from a real session: describe what went wrong or right.",
        "channel": "telegram",
        "chat_id": "42",
        "owner": redact(_text(messages[start].get("content"))),
        "model": model,
        "expect": {"job_state": "TODO", "final_contains": []},
    }


def main(argv: list[str]) -> int:
    paths = [a for a in argv if not a.startswith("--") and not a.isdigit()]
    if not paths:
        print(__doc__)
        return 2
    turn = int(argv[argv.index("--turn") + 1]) if "--turn" in argv else None
    rows = [json.loads(x) for x in Path(paths[0]).read_text(encoding="utf-8").splitlines() if x.strip()]
    messages = [r for r in rows if r.get("_type") != "metadata"]
    print(json.dumps(build_draft(messages, turn), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
