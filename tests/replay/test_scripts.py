"""The transcript and capture scripts work end to end (spec 015 dev loop)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_transcript_prints_the_conversation_and_the_job(tmp_path) -> None:
    out = subprocess.run(
        [sys.executable, "scripts/transcript.py", "slow_request_is_acknowledged"],
        cwd=REPO, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "Heard. Working on it" in out.stdout
    assert "expectations: all met" in out.stdout


def test_capture_drafts_a_fixture_and_redacts_secrets(tmp_path) -> None:
    session = tmp_path / "s.jsonl"
    rows = [
        {"_type": "metadata", "key": "telegram:1"},
        {"role": "user", "content": "deploy it, token=hunter2 for chat 8389948559"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "exec", "arguments": json.dumps({"command": "ls"})}}]},
        {"role": "assistant", "content": "done"},
    ]
    session.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "scripts/capture_replay.py", str(session)],
        cwd=REPO, capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    draft = json.loads(out.stdout)
    assert "hunter2" not in out.stdout and "8389948559" not in out.stdout
    assert draft["model"][0]["tools"][0]["name"] == "exec"
    assert draft["model"][-1]["say"] == "done"
