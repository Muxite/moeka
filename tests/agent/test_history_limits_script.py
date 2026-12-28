"""The one-step change to the bot, against a fake home, repo, systemctl and health page."""
import http.server
import json
import os
import pathlib
import sqlite3
import subprocess
import threading
import types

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
    (bindir / "git").write_text(f"#!/bin/sh\necho git \"$@\" >> {tmp_path}/calls\ncase \"$*\" in *rev-list*) echo 0;; esac\n")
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


def commit(repo, name, text):
    (repo / name).write_text(text + "\n")
    git(repo, "add", name)
    git(repo, "commit", "-qm", text)


def git(repo, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def real(bot):
    """The same bot with the real git: a clone, and an origin that also has the new code."""
    run, home, tmp = bot
    (tmp / "bin/git").unlink()
    far = tmp / "far"
    far.mkdir()
    git(far, "init", "-q", "-b", "main")
    commit(far, "f", "base")
    git(far, "checkout", "-qb", "fix-idle-compaction")
    commit(far, "new_code", "new")
    git(far, "checkout", "-q", "main")
    git(tmp, "clone", "-q", str(far), "repo")
    git(tmp / "repo", "config", "user.name", "t")
    git(tmp / "repo", "config", "user.email", "t@t")
    return run, home, tmp, tmp / "repo", (home / "config.json").read_bytes()


def test_new_code_that_stops_the_bot_goes_back_too(real, monkeypatch):
    run, home, tmp, repo, before = real
    old = git(repo, "rev-parse", "HEAD")

    def do_get(self):
        self.send_response(503 if (repo / "new_code").exists() else 200)
        self.end_headers()

    monkeypatch.setattr(Health, "do_GET", do_get)
    r = run("apply")
    assert r.returncode == 1 and "healthy again" in r.stdout, r.stdout + r.stderr
    assert git(repo, "rev-parse", "HEAD") == old and not (repo / "new_code").exists() and git(repo, "status", "--porcelain") == ""
    assert (home / "config.json").read_bytes() == before


def test_undo_by_hand_takes_the_code_back_but_not_later_work(real):
    run, home, tmp, repo, before = real
    old = git(repo, "rev-parse", "HEAD")
    assert run("apply").returncode == 0 and (repo / "new_code").exists()
    bk = str(next((tmp / "bk").iterdir()))
    commit(repo, "later", "later work")
    r = run("undo", bk)
    assert r.returncode == 0 and "moved on" in r.stdout and (repo / "later").exists()
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    assert run("undo", bk).returncode == 0 and git(repo, "rev-parse", "HEAD") == old


@pytest.mark.parametrize("how", ["unsaved changes", "not pushed"])
def test_apply_stops_when_the_checkout_holds_other_work(real, how):
    run, home, tmp, repo, before = real
    (repo / "f").write_text("mine\n")
    if how == "not pushed":
        git(repo, "commit", "-qam", "mine")
    head = git(repo, "rev-parse", "HEAD")
    r = run("apply")
    assert r.returncode != 0 and how in r.stderr and "nothing was changed" in r.stderr
    assert git(repo, "rev-parse", "HEAD") == head and (repo / "f").read_text() == "mine\n"
    assert (home / "config.json").read_bytes() == before and not (tmp / "bk").exists() and not (tmp / "calls").exists()


def test_code_that_does_not_merge_leaves_the_checkout_and_config_alone(real):
    run, home, tmp, repo, before = real
    git(tmp / "far", "checkout", "-q", "fix-idle-compaction")
    commit(tmp / "far", "f", "theirs")
    git(tmp / "far", "checkout", "-q", "main")
    commit(tmp / "far", "f", "ours")
    git(repo, "pull", "-q")
    head = git(repo, "rev-parse", "HEAD")
    r = run("apply")
    assert r.returncode != 0 and "nothing was changed" in r.stderr and "Traceback" not in r.stderr
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""
    assert (home / "config.json").read_bytes() == before and not (tmp / "calls").exists()


def test_the_backup_has_the_memory_and_only_our_old_copies_go(real):
    run, home, tmp, repo, before = real
    (home / "memory").mkdir()
    (home / "memory/MEMORY.md").write_text("remember")
    ours = [f"history-limits-2026010{i}T000000" for i in range(1, 5)]
    for name in [*ours, "history-limits-by-hand", "other"]:
        (tmp / "bk" / name).mkdir(parents=True)
    for i, name in enumerate(ours, 1):
        (tmp / "bk" / name / "count").write_text(str(i))
    assert run("apply").returncode == 0
    left = {d.name for d in (tmp / "bk").iterdir()}
    assert {"history-limits-by-hand", "other", ours[0], *ours[2:]} < left and ours[1] not in left and len(left) == 6
    assert (max(d for d in (tmp / "bk").iterdir() if d.name.startswith("history-limits-2")) / "memory/MEMORY.md").read_text() == "remember"


@pytest.mark.parametrize("counted", [True, False], ids=["counted", "made before backups were counted"])
def test_after_the_clock_went_back_the_first_and_the_last_ones_made_stay(tmp_path, monkeypatch, counted):
    tool = types.ModuleType("history_limits")
    exec(compile(SCRIPT.read_text(), str(SCRIPT), "exec"), tool.__dict__)
    home, bk = tmp_path / "home", tmp_path / "bk"
    (home / "sessions").mkdir(parents=True)
    (home / "config.json").write_text("{}")
    # in the order they were made; the clock went back before the last one
    ours = ["history-limits-20270101T000000", "history-limits-20270102T000000", "history-limits-20261228T010000"]
    for i, name in enumerate(ours, 1):
        (bk / name).mkdir(parents=True)
        if counted:
            (bk / name / "count").write_text(str(i))
    monkeypatch.setattr(tool, "HOME", home)
    monkeypatch.setattr(tool, "BACKUPS", bk)
    made = []
    for day in (27, 26, 25, 24, 23):       # and again each time
        monkeypatch.setattr(tool.time, "strftime", lambda _, day=day: f"history-limits-202612{day}T000000")
        made.append(tool.backup().name)
        left = {d.name for d in bk.iterdir()}
        if counted:
            assert left == {ours[0], *[*ours, *made][-3:]}
        else:
            assert left == {*ours, made[0], *made[-3:]}
