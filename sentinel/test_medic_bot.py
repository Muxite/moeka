"""Tests for the medic bot. Run: uvx pytest -q --confcutdir=sentinel sentinel/"""

from __future__ import annotations

import ast
import http.server
import json
import os
import threading
import time
from pathlib import Path

import medic_bot as m
import pytest

OWNER = 5550001234
TOKEN = "123456789:" + "A" * 35


def cfg(tmp_path: Path, **over) -> m.Config:
    data = {
        "telegram": {"owner_id": OWNER, "token_file": str(tmp_path / "tok.env"),
                     "run_dir": str(tmp_path / "run")},
        "bot": {"state_dir": str(tmp_path / "state")},
        "command": [
            {"name": "status", "description": "Health", "argv": ["/bin/echo", "all good"], "ack": False},
            {"name": "setup", "description": "Boot playbook", "argv": ["/bin/sleep", "5"], "timeout_s": 1},
        ],
    }
    for k, v in over.items():
        data[k] = v
    return m.parse_config(data)


class FakeApi:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.calls: list[str] = []

    def call(self, method, params=None, timeout=20):
        self.calls.append(method)
        if method == "sendMessage":
            assert params["chat_id"] == OWNER  # replies only ever go to the owner
            self.sent.append(params["text"])
        return {"username": "jifan_medic_bot"} if method == "getMe" else True


def upd(text="/status", sender=OWNER, chat=OWNER, chat_type="private", age=0, **extra):
    msg = {"message_id": 1, "date": int(time.time()) - age, "text": text,
           "from": {"id": sender, "is_bot": False}, "chat": {"id": chat, "type": chat_type}}
    msg.update(extra)
    return {"update_id": 7, "message": msg}


def bot(tmp_path, runner=None) -> tuple[m.MedicBot, FakeApi]:
    api = FakeApi()
    b = m.MedicBot(cfg(tmp_path), api, username="jifan_medic_bot", started=time.time())
    if runner:
        b.runner = runner
    return b, api


def finish(b: m.MedicBot) -> None:
    for t in b.threads:
        t.join(timeout=10)


# --------------------------------------------------------------------------- who may command


@pytest.mark.parametrize("update,why", [
    (upd(sender=111), "not_owner"),
    (upd(chat=111), "not_owner"),
    (upd(sender=111, chat=111), "not_owner"),
    (upd(chat_type="group"), "not_private"),
    (upd(forward_origin={"type": "user"}), "forwarded"),
    (upd(forward_from={"id": OWNER}), "forwarded"),
    (upd(via_bot={"id": 5}), "forwarded"),
    ({"update_id": 1, "edited_message": upd()["message"]}, "not_a_new_message"),
    ({"update_id": 1, "channel_post": upd()["message"]}, "not_a_new_message"),
    ({"update_id": 1, "callback_query": {}}, "not_a_new_message"),
    ("junk", "malformed"),
])
def test_strangers_and_odd_updates_get_nothing(tmp_path, update, why):
    ran = []
    b, api = bot(tmp_path, runner=lambda c: ran.append(c) or (0, "", 0))
    assert b.handle(update) == f"ignored:{why}"
    finish(b)
    assert ran == [] and api.sent == []  # no reply at all: strangers learn nothing


def test_owner_id_as_string_in_message_is_not_owner(tmp_path):
    b, api = bot(tmp_path)
    assert b.handle(upd(sender=str(OWNER))) == "ignored:not_owner"


def test_bot_sender_refused(tmp_path):
    u = upd()
    u["message"]["from"]["is_bot"] = True
    b, api = bot(tmp_path)
    assert b.handle(u) == "ignored:not_private"


# --------------------------------------------------------------------------- what runs


def test_owner_command_runs_fixed_argv_and_replies(tmp_path):
    b, api = bot(tmp_path)
    assert b.handle(upd("/status")) == "started:status"
    finish(b)
    assert api.sent == ["/status done in 0s\n\nall good"]


def test_args_are_refused_never_passed(tmp_path):
    ran = []
    b, api = bot(tmp_path, runner=lambda c: ran.append(c) or (0, "", 0))
    assert b.handle(upd("/status; rm -rf ~")).startswith("refused:")
    assert b.handle(upd("/status rm -rf ~")) == "refused:has_args"
    assert b.handle(upd("/status now please")) == "refused:has_args"
    finish(b)
    assert ran == []


def test_other_bot_mention_and_unknown(tmp_path):
    b, api = bot(tmp_path)
    assert b.handle(upd("/status@someone_else_bot")) == "refused:other_bot"
    assert b.handle(upd("/STATUS@Jifan_Medic_Bot")) == "started:status"
    assert b.handle(upd("/reboot")) == "refused:unknown"
    assert b.handle(upd("hello")) == "refused:not_a_command"
    assert b.handle(upd("/../../bin/sh")) == "refused:unknown"
    finish(b)


def test_stale_commands_from_downtime_are_dropped(tmp_path):
    ran = []
    b, api = bot(tmp_path, runner=lambda c: ran.append(c) or (0, "", 0))
    assert b.handle(upd("/setup", age=3600)) == "ignored:stale"
    assert ran == [] and "too old" in api.sent[0]


def test_one_command_at_a_time(tmp_path):
    gate = threading.Event()
    b, api = bot(tmp_path, runner=lambda c: (gate.wait(5), (0, "ok", 0))[1])
    assert b.handle(upd("/setup")) == "started:setup"
    assert b.handle(upd("/status")) == "refused:busy"
    assert b.handle(upd("/ping")) == "ping"  # built-ins still answer
    gate.set()
    finish(b)
    assert b.handle(upd("/status")) == "started:status"
    finish(b)


def test_help_lists_commands(tmp_path):
    b, api = bot(tmp_path)
    b.handle(upd("/help"))
    assert "/status - Health" in api.sent[0] and "/setup" in api.sent[0]


def test_timeout_kills_and_reports(tmp_path):
    c = cfg(tmp_path).command("setup")
    code, out, secs = m.run_command(c)
    assert code == -1 and "timed out" in out and secs < 15


def test_output_is_redacted_and_clipped(tmp_path):
    b, api = bot(tmp_path, runner=lambda c: (1, f"x\n{TOKEN}\nsk-abcdefghijklmnopqrstu\npassword=hunter2\n" + "y" * 9000, 2))
    b.handle(upd("/status"))
    finish(b)
    text = api.sent[0]
    assert TOKEN not in text and "sk-abc" not in text and "hunter2" not in text
    assert "FAILED (exit 1)" in text and len(text) < 4096


def test_crashing_runner_does_not_kill_bot(tmp_path):
    def boom(c):
        raise RuntimeError("x")
    b, api = bot(tmp_path, runner=boom)
    b.handle(upd("/status"))
    finish(b)
    assert "crashed" in api.sent[0] and not b.busy.locked()


# --------------------------------------------------------------------------- config & secrets


def test_config_rejects_bad_shapes(tmp_path):
    with pytest.raises(m.ConfigError):
        cfg(tmp_path, telegram={"owner_id": True, "token_file": "/x"})
    with pytest.raises(m.ConfigError):
        cfg(tmp_path, command=[{"name": "help", "description": "x", "argv": ["/bin/true"]}])
    with pytest.raises(m.ConfigError):
        cfg(tmp_path, command=[{"name": "x", "description": "x", "argv": ["true"]}])  # relative
    with pytest.raises(m.ConfigError):
        cfg(tmp_path, command=[{"name": "x", "description": "x", "argv": ["/bin/true"], "shell": True}])
    with pytest.raises(m.ConfigError):
        cfg(tmp_path, telegram={"owner_id": 1, "token_file": "/x", "api_base": "http://evil.example"})


def test_config_file_must_be_owner_only(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(f'[telegram]\nowner_id = {OWNER}\ntoken_file = "/x"\n')
    os.chmod(p, 0o664)
    with pytest.raises(m.ConfigError, match="too open"):
        m.load_config(p)
    os.chmod(p, 0o600)
    assert m.load_config(p).owner_id == OWNER


def test_token_file_must_be_secret(tmp_path):
    p = tmp_path / "tok.env"
    p.write_text(f"MEDIC_TELEGRAM_TOKEN={TOKEN}\n")
    os.chmod(p, 0o644)
    with pytest.raises(m.ConfigError):
        m.load_token(str(p))
    os.chmod(p, 0o600)
    assert m.load_token(str(p)) == TOKEN
    p.write_text("MEDIC_TELEGRAM_TOKEN=nope\n")
    with pytest.raises(m.ConfigError, match="shape"):
        m.load_token(str(p))


def test_command_env_is_small(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    env = m.command_env()
    assert "OPENAI_API_KEY" not in env and env["HOME"] and "XDG_RUNTIME_DIR" in env


def test_token_lock_shared_with_moeka(tmp_path):
    with m.token_lock(TOKEN, tmp_path) as a:
        assert a
        with m.token_lock(TOKEN, tmp_path) as b:
            assert not b
    with m.token_lock(TOKEN, tmp_path) as c:
        assert c
    # the lock file name matches nanobot.channels.token_lock (sha256, 16 hex digits)
    import hashlib
    assert (tmp_path / "channel-locks" / f"telegram-{hashlib.sha256(TOKEN.encode()).hexdigest()[:16]}.lock").exists()


# --------------------------------------------------------------------------- boot hello


def test_hello_once_per_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "read_uptime", lambda: 120.0)
    monkeypatch.setattr(m, "read_boot_id", lambda: "boot-a")
    b, api = bot(tmp_path)
    assert b.maybe_hello() is True
    assert b.maybe_hello() is False  # a bot restart in the same boot stays quiet
    monkeypatch.setattr(m, "read_boot_id", lambda: "boot-b")
    assert b.maybe_hello() is True
    assert "booted" in api.sent[0] and "/setup" in api.sent[0]


def test_no_hello_long_after_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "read_uptime", lambda: 86400.0)
    b, api = bot(tmp_path)
    assert b.maybe_hello() is False and api.sent == []


class FlakyBootApi(FakeApi):
    """Early boot: the first calls of each listed method fail as if the network were not up yet."""

    def __init__(self, fail: dict[str, int], stop: threading.Event, polls_before_stop: int = 3) -> None:
        super().__init__()
        self.fail = dict(fail)
        self.stop = stop
        self.polls = polls_before_stop

    def call(self, method, params=None, timeout=20):
        if self.fail.get(method, 0) > 0:
            self.fail[method] -= 1
            self.calls.append(method + "!")
            raise m.TelegramError("network unreachable")
        if method == "getUpdates":
            self.calls.append(method)
            self.polls -= 1
            if self.polls <= 0:
                self.stop.set()
            return []
        return super().call(method, params, timeout)


class InstantStop(threading.Event):
    """stop.wait() returns at once, so the boot retries run without real 30 s sleeps."""

    def wait(self, timeout=None):
        return self.is_set()


def test_hello_not_lost_when_first_send_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "read_uptime", lambda: 90.0)
    monkeypatch.setattr(m, "read_boot_id", lambda: "boot-a")
    api = FlakyBootApi({"sendMessage": 1}, threading.Event())
    b = m.MedicBot(cfg(tmp_path), api, username="jifan_medic_bot", started=time.time())
    assert b.maybe_hello() is False  # the send failed: no marker, try again
    assert not (tmp_path / "state" / "hello-boot-id").exists()
    assert b.maybe_hello() is True and len(api.sent) == 1
    assert b.maybe_hello() is False


def test_serve_boot_path_says_hello_once(tmp_path, monkeypatch):
    """The reboot test without a reboot: token present, network down for the first calls,
    then up. The owner gets exactly one hello; a bot restart in the same boot stays quiet."""
    monkeypatch.setattr(m, "read_uptime", lambda: 45.0)
    monkeypatch.setattr(m, "read_boot_id", lambda: "boot-z")
    tok = tmp_path / "tok.env"
    tok.write_text(f"MEDIC_TELEGRAM_TOKEN={TOKEN}\n")
    os.chmod(tok, 0o600)
    c = cfg(tmp_path)

    stop = InstantStop()
    api = FlakyBootApi({"getMe": 3, "sendMessage": 1, "getUpdates": 1}, stop, polls_before_stop=3)
    assert m.serve(c, stop, api=api) == 0
    assert api.calls.count("getMe!") == 3  # waited out the dead network instead of exiting
    assert len(api.sent) == 1 and "booted" in api.sent[0] and "/status" in api.sent[0]
    assert (tmp_path / "state" / "hello-boot-id").read_text().strip() == "boot-z"

    stop2 = InstantStop()
    api2 = FlakyBootApi({}, stop2, polls_before_stop=2)
    assert m.serve(c, stop2, api=api2) == 0
    assert api2.sent == []  # same boot: no second hello


# --------------------------------------------------------------------------- end to end, fake Telegram


class FakeTelegram(http.server.BaseHTTPRequestHandler):
    updates: list = []
    sent: list = []
    paths: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        method = self.path.rsplit("/", 1)[-1]
        FakeTelegram.paths.append(self.path)
        result: object = True
        if method == "getMe":
            result = {"username": "jifan_medic_bot"}
        elif method == "getUpdates":
            result = [u for u in FakeTelegram.updates if u["update_id"] >= body.get("offset", 0)]
            if not result:
                time.sleep(0.2)
        elif method == "sendMessage":
            FakeTelegram.sent.append(body)
        out = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def test_serve_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "read_uptime", lambda: 60.0)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tok = tmp_path / "tok.env"
    tok.write_text(f"MEDIC_TELEGRAM_TOKEN={TOKEN}\n")
    os.chmod(tok, 0o600)
    c = cfg(tmp_path, telegram={"owner_id": OWNER, "token_file": str(tok), "run_dir": str(tmp_path / "run"),
                                "api_base": f"http://127.0.0.1:{srv.server_port}", "poll_timeout_s": 1})
    FakeTelegram.updates = [{**upd("/status", sender=42, chat=42), "update_id": 1},
                            {**upd("/status"), "update_id": 2}]
    stop = threading.Event()
    t = threading.Thread(target=m.serve, args=(c, stop), daemon=True)
    t.start()
    deadline = time.time() + 10
    while time.time() < deadline and not any("all good" in s["text"] for s in FakeTelegram.sent):
        time.sleep(0.1)
    stop.set()
    t.join(timeout=10)
    srv.shutdown()
    texts = [s["text"] for s in FakeTelegram.sent]
    assert any("booted" in x for x in texts)
    assert any("all good" in x for x in texts)
    assert all(s["chat_id"] == OWNER for s in FakeTelegram.sent)
    assert any(p.endswith("/setMyCommands") for p in FakeTelegram.paths)


def test_stdlib_only():
    tree = ast.parse(Path(m.__file__).read_text())
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    import sys
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods


def test_serve_waits_for_token_instead_of_crashing(tmp_path):
    c = cfg(tmp_path)  # tok.env does not exist
    stop = threading.Event()
    t = threading.Thread(target=m.serve, args=(c, stop), daemon=True)
    t.start()
    time.sleep(0.3)
    assert t.is_alive()
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
