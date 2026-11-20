"""Shadow logging: the policy's decision is written beside the live route and never acts."""

from __future__ import annotations

import json

import pytest

from nanobot.config.schema import Config
from nanobot.kernel.route_shadow_log import ShadowLogger


@pytest.mark.fr("SC-021")
def test_logs_decision_beside_live_route(tmp_path):
    log = ShadowLogger(tmp_path / "sub" / "shadow.jsonl", clock=lambda: 100.0)
    row = log.observe(provider="anthropic", model="claude-haiku-5-5")
    line = json.loads((tmp_path / "sub" / "shadow.jsonl").read_text())
    assert line["live_route"] == "anthropic"
    assert line["decision"]["route"] == "groq"  # paid is not allowed, free route preferred
    assert line["agrees"] is False and row == line


def test_rate_limited_route_is_visible_in_the_next_row(tmp_path):
    log = ShadowLogger(tmp_path / "s.jsonl", clock=lambda: 100.0)
    log.board.report("groq", "rate_limited", retry_after_s=300)
    row = log.observe(provider="groq", model="gpt-oss-120b")
    assert row["decision"]["mode"] == "defer"


def test_a_write_failure_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    log = ShadowLogger(blocker / "shadow.jsonl")  # parent is a file, mkdir fails
    assert log.observe(provider="groq", model="m") is None


def test_shadow_is_off_by_default_and_reads_camel_case():
    assert Config().route_policy.shadow is False
    assert Config.model_validate({"routePolicy": {"shadow": True}}).route_policy.shadow is True
