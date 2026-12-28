"""The one-step change to the bot, against a fake home, repo, systemctl and health page."""
import http.server
import json
import os
import pathlib
import sqlite3
import subprocess
import threading

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "bin/history-limits"


class Health(http.server.BaseHTTPRequestHandler):
    bad_after_limits = False
    config = None

    def do_GET(self):
        limited = json.loads(self.config.read_text())["agents"]["defaults"]["idleCompactAfterMinutes"] == 15
        self.send_response(503 if limited and Health.bad_after_limits else 200)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def bot(tmp_path):
    home, repo, bindir = tmp_path / "home", tmp_path / "repo", tmp_path / "bin"
    (home / "sessions/x").mkdir(parents=True)
    bindir.mkdir()
    con = sqlite3.connect(home / "sessions/x/sessions.db")
    con.execute("CREATE TABLE messages (t TEXT)")
    con.execute("INSERT INTO messages VALUES ('hello')")
    con.commit()
    con.close()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg = {"agents": {"defaults": {"idleCompactAfterMinutes": 0, "contextWindowTokens": 1000000, "modelPreset": "p"}},
           "modelPresets": {"p": {"contextWindowTokens": 1000000}, "small": {"contextWindowTokens": 4096}},
           "gateway": {"port": srv.server_address[1]}, "other": "k\u00e9pt"}
    (home / "config.json").write_text(json.dumps(cfg))
    Health.config, Health.bad_after_limits = home / "config.json", False
    (bindir / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/calls\n")
    (bindir / "git").write_text(f"#!/bin/sh\necho git \"$@\" >> {tmp_path}/calls\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "MOEKA_WORKSPACE": str(home), "MOEKA_REPO": str(repo),
           "MOEKA_BACKUPS": str(tmp_path / "bk"), "MOEKA_TRIES": "3"}
    yield lambda *a: subprocess.run([str(SCRIPT), *a], env=env, capture_output=True, text=True), home, tmp_path
    srv.shutdown()


def test_plan_touches_nothing(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    assert run("plan").returncode == 0 and run().returncode == 2
    assert (home / "config.json").read_bytes() == before and not (tmp / "bk").exists()
    assert "restart moeka" not in (tmp / "calls").read_text()


def test_apply_backs_up_sets_limits_and_undo_restores(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    r = run("apply")
    assert r.returncode == 0, r.stdout + r.stderr
    c = json.loads((home / "config.json").read_text())
    assert c["agents"]["defaults"]["idleCompactAfterMinutes"] == 15 and c["other"] == "k\u00e9pt"
    assert [p["contextWindowTokens"] for p in c["modelPresets"].values()] == [128000, 4096]
    bk = next((tmp / "bk").iterdir())
    assert (bk / "config.json").read_bytes() == before and (home / "config.json").stat().st_mode & 0o77 == 0
    assert sqlite3.connect(bk / "sessions-0.db").execute("SELECT t FROM messages").fetchall() == [("hello",)]
    assert run("undo", str(bk)).returncode == 0
    assert (home / "config.json").read_bytes() == before


def test_a_bot_that_does_not_come_back_gets_its_config_back(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    Health.bad_after_limits = True
    r = run("apply")
    assert r.returncode == 1 and "healthy again" in r.stdout
    assert (home / "config.json").read_bytes() == before
    assert (tmp / "calls").read_text().count("--user restart moeka.service") == 2


def test_a_restart_that_fails_gets_the_config_back(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    (tmp / "bin/systemctl").write_text(f"#!/bin/sh\n[ -e {tmp}/once ] && exit 0\ntouch {tmp}/once\necho no such unit >&2\nexit 1\n")
    r = run("apply")
    assert r.returncode == 1 and "no such unit" in r.stdout and "healthy again" in r.stdout and "Traceback" not in r.stderr
    assert (home / "config.json").read_bytes() == before


def test_a_restart_that_never_works_says_so(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    (tmp / "bin/systemctl").write_text("#!/bin/sh\nexit 1\n")
    r = run("apply")
    assert r.returncode == 1 and "STILL DOWN" in r.stdout and (home / "config.json").read_bytes() == before


def test_code_that_does_not_merge_leaves_the_checkout_and_config_alone(bot):
    run, home, tmp = bot
    before = (home / "config.json").read_bytes()
    (tmp / "bin/git").unlink()      # the real git, on a repo where both sides changed the same line

    def git(*a):
        ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
        return subprocess.run(["git", *ident, *a], cwd=tmp / "repo", check=True, capture_output=True, text=True).stdout

    (tmp / "repo").mkdir()
    git("init", "-q", "-b", "main")
    for branch, text in (("main", "base"), ("fix-idle-compaction", "theirs"), ("main", "ours")):
        if text == "theirs":
            git("checkout", "-qb", branch)
        elif text == "ours":
            git("checkout", "-q", "main")
        (tmp / "repo/f").write_text(text + "\n")
        git("add", "f")
        git("commit", "-qm", text)
    git("remote", "add", "origin", str(tmp / "repo"))
    head = git("rev-parse", "HEAD")
    r = run("apply")
    assert r.returncode != 0 and "nothing was changed" in r.stderr and "Traceback" not in r.stderr
    assert git("rev-parse", "HEAD") == head and git("status", "--porcelain") == "" and (home / "config.json").read_bytes() == before
    assert not (tmp / "calls").exists()
