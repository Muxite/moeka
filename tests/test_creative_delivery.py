"""Verified delivery: every finished output is timestamped and an overdue one is flagged once."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nanobot.bus.queue import MessageBus
from nanobot.config.schema import CreativeBridgeConfig
from nanobot.creative_bridge import CreativeBridge

ROUTE = {"channel": "telegram", "chat_id": "123", "owner_id": "owner", "route_key": "telegram:123:owner"}


def _make(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    monkeypatch.setattr("nanobot.creative_bridge.get_media_dir", lambda _: media)
    peers = SimpleNamespace(peers={"peer-1": object()}, enqueue=AsyncMock(), result_sink=None)
    config = CreativeBridgeConfig(enabled=True, peer_id="peer-1", python="/usr/bin/python3",
                                  cwd=str(tmp_path), home=str(tmp_path / "data"), delivery_due_s=60)
    return CreativeBridge(config, workspace=tmp_path, bus=MessageBus(), peers=peers,
                          get_channel=lambda _: None)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    return _make(tmp_path, monkeypatch)


def _row(did=5, **extra):
    return {"id": did, "project_id": 7, "route": ROUTE, "filename": "reel_v2.mp4", **extra}


def _outbound(bridge):
    with bridge._db() as db:
        return [json.loads(r["payload"]) for r in db.execute("SELECT payload FROM outbound")]


def _log(bridge):
    with bridge._db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM delivery_log")]


@pytest.mark.fr("SC-023")
async def test_overdue_delivery_is_flagged_once_naming_the_file(bridge):
    bridge._log_delivery(_row())
    ready = _log(bridge)[0]["ready_at"]
    assert await bridge.check_overdue(now=ready + 30) == 0  # not due yet
    assert await bridge.check_overdue(now=ready + 61 + 120) == 1
    (msg,) = _outbound(bridge)
    assert "reel_v2.mp4" in msg["content"] and "not delivered" in msg["content"]
    assert msg["project_id"] == 7
    assert await bridge.check_overdue(now=ready + 1000) == 0  # told once
    assert len(_outbound(bridge)) == 1


@pytest.mark.fr("SC-023")
async def test_a_sent_delivery_is_timestamped_and_never_flagged(bridge):
    bridge._log_delivery(_row())
    bridge._log_delivery(_row(), "sent")
    entry = _log(bridge)[0]
    assert entry["state"] == "sent" and entry["sent_at"] is not None
    assert await bridge.check_overdue(now=entry["ready_at"] + 10_000) == 0
    assert _outbound(bridge) == []


@pytest.mark.fr("SC-023")
async def test_a_delivery_named_expected_by_uses_that_time(bridge):
    bridge._log_delivery(_row(expected_by=5000.0))
    assert await bridge.check_overdue(now=4999.0) == 0
    assert await bridge.check_overdue(now=5001.0) == 1


@pytest.mark.fr("SC-023")
async def test_a_restart_mid_send_is_flagged_not_lost(tmp_path, monkeypatch):
    first = _make(tmp_path, monkeypatch)
    first._log_delivery(_row(), "sending")  # the process dies here
    second = _make(tmp_path, monkeypatch)  # same database after the restart
    entry = _log(second)[0]
    assert entry["state"] == "uncertain"
    assert await second.check_overdue(now=entry["expected_by"] + 5) == 1
    assert "uncertain" in _outbound(second)[0]["content"]


def test_an_older_database_gains_the_delivery_log(tmp_path, monkeypatch):
    first = _make(tmp_path, monkeypatch)
    with sqlite3.connect(first.db_path) as db:
        db.execute("DROP TABLE delivery_log")
    again = _make(tmp_path, monkeypatch)
    assert _log(again) == []  # the table exists again and reads empty
