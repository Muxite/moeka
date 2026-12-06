#!/usr/bin/env python3
"""Moeka sentinel: a dumb, always-on watchdog that calls one smart medic.

The sentinel probes a fixed list of health checks. When its own probes confirm that a
critical check stayed down for ``fail_after`` rounds, it starts one medic process (a
Claude Code session, configured by the owner) and then does nothing else.

Security properties (see automax docs/SENTINEL.md for the threat model):

- No model, no tools, no chat channels. Standard library only; imports nothing from nanobot.
- No network listener. A Unix socket in a 0700 directory, and the peer's uid must equal ours.
- Three fixed verbs (status, checkin, probe_now). None of them starts the medic or carries
  text to it. The medic starts only from the sentinel's own failed probes.
- Probes keep only closed values (status codes, unit states, Docker states). No response
  body, header or log line is ever written to the incident file the medic reads.
- The config file is the trust root: it must be ours and not group- or world-writable.
- Deterministic first aid before the medic: a check may name a fixed fix (start its own
  systemd user unit, or run the one configured compose-up argv). No model, no free text.
- Cooldown, a per-incident daily cap and a global ceiling counted from a ledger on disk
  (a reboot or a sustained green period resets the per-incident count), a boot grace, and
  one medic at a time.
- The medic's long-lived login token lives in a separate owner-only env file and is passed
  only into the medic's own process environment.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger("moeka.sentinel")

MAX_REQUEST_BYTES = 512
PROBE_NOW_MIN_INTERVAL_S = 30.0
DAY_S = 86400.0

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9@_.:-]{0,120}\.(service|timer|socket|target)$")
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

UNIT_STATES = {"active", "inactive", "failed", "activating", "deactivating", "reloading", "maintenance"}
DOCKER_STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
DOCKER_HEALTH = {"starting", "healthy", "unhealthy", "none"}
KINDS = {"http", "systemd_user", "docker", "heartbeat"}
FIXES = {"start_unit", "compose_up"}
MEDIC_ENV_KEYS = {"CLAUDE_CODE_OAUTH_TOKEN"}


class ConfigError(ValueError):
    """The config is missing, unsafe or malformed. The sentinel refuses to start."""


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Check:
    name: str
    kind: str
    critical: bool = True
    timeout_s: float = 5.0
    url: str = ""
    unit: str = ""
    container: str = ""
    max_age_s: float = 0.0
    fix: str = ""  # "" | "start_unit" (systemd_user checks) | "compose_up" (any check)


@dataclass(frozen=True)
class MedicConfig:
    enabled: bool = False
    argv: tuple[str, ...] = ()
    cwd: str = ""
    timeout_s: float = 1800.0
    cooldown_s: float = 3600.0
    max_per_day: int = 3
    env_file: str = ""  # owner-only KEY=VALUE file, passed only into the medic's environment


@dataclass(frozen=True)
class FirstAidConfig:
    compose_argv: tuple[str, ...] = ()
    after_failures: int = 2      # rounds of failure before first aid starts
    retry_s: float = 120.0       # spacing between attempts at the same fix
    max_attempts: int = 5        # per check per outage; resets on recovery
    grace_s: float = 300.0       # after the first attempt, wait this long before the medic
    boot_grace_s: float = 600.0  # after boot: first aid only, no medic, nothing counted
    green_reset_s: float = 1800.0  # all-critical-green this long resets the per-incident cap


@dataclass(frozen=True)
class Config:
    checks: tuple[Check, ...]
    medic: MedicConfig
    interval_s: float = 60.0
    fail_after: int = 3
    socket_path: str = ""
    state_dir: str = ""
    notify_argv: tuple[str, ...] = ()
    firstaid: FirstAidConfig = FirstAidConfig()


def _require_safe_file(path: Path) -> None:
    """The config decides what the medic runs, so only its owner may write it."""
    try:
        st = path.stat()
    except FileNotFoundError as exc:
        raise ConfigError(f"config not found: {path}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError("config is not a regular file")
    if st.st_uid != os.getuid():
        raise ConfigError("config is not owned by this user")
    if st.st_mode & 0o022:
        raise ConfigError("config is writable by group or others (chmod 600)")
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ConfigError("config directory is writable by someone else")


def _expect(table: dict, allowed: set[str], where: str) -> None:
    unknown = set(table) - allowed
    if unknown:
        raise ConfigError(f"unknown keys in {where}: {sorted(unknown)}")


def _num(value, where: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where} must be a number")
    if not lo <= value <= hi:
        raise ConfigError(f"{where} must be between {lo} and {hi}")
    return float(value)


def _argv(value, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(a, str) for a in value):
        raise ConfigError(f"{where} must be a non-empty list of strings")
    if any("\x00" in a for a in value):
        raise ConfigError(f"{where} contains a NUL byte")
    return tuple(value)


def parse_config(data: dict) -> Config:
    _expect(data, {"sentinel", "medic", "notify", "check", "firstaid"}, "top level")
    top = data.get("sentinel", {})
    _expect(top, {"interval_s", "fail_after", "socket", "state_dir"}, "[sentinel]")

    checks: list[Check] = []
    seen: set[str] = set()
    for i, raw in enumerate(data.get("check", [])):
        where = f"check[{i}]"
        _expect(raw, {"name", "kind", "critical", "timeout_s", "url", "unit", "container", "max_age_s", "fix"}, where)
        name, kind = raw.get("name", ""), raw.get("kind", "")
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ConfigError(f"{where}.name must match {NAME_RE.pattern}")
        if name in seen:
            raise ConfigError(f"duplicate check name: {name}")
        seen.add(name)
        if kind not in KINDS:
            raise ConfigError(f"{where}.kind must be one of {sorted(KINDS)}")
        critical = raw.get("critical", True)
        if not isinstance(critical, bool):
            raise ConfigError(f"{where}.critical must be true or false")
        fix = raw.get("fix", "")
        if fix not in FIXES | {""}:
            raise ConfigError(f"{where}.fix must be one of {sorted(FIXES)}")
        if fix == "start_unit" and kind != "systemd_user":
            raise ConfigError(f"{where}.fix start_unit needs kind systemd_user")
        kw: dict = {"name": name, "kind": kind, "critical": critical, "fix": fix,
                    "timeout_s": _num(raw.get("timeout_s", 5), f"{where}.timeout_s", 0.5, 60)}
        if kind == "http":
            url = raw.get("url", "")
            if not isinstance(url, str) or not re.match(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?(/[^\s]*)?$", url):
                raise ConfigError(f"{where}.url must be an http(s) URL")
            kw["url"] = url
        elif kind == "systemd_user":
            unit = raw.get("unit", "")
            if not isinstance(unit, str) or not UNIT_RE.match(unit):
                raise ConfigError(f"{where}.unit must match {UNIT_RE.pattern}")
            kw["unit"] = unit
        elif kind == "docker":
            container = raw.get("container", "")
            if not isinstance(container, str) or not CONTAINER_RE.match(container):
                raise ConfigError(f"{where}.container must match {CONTAINER_RE.pattern}")
            kw["container"] = container
        else:
            kw["max_age_s"] = _num(raw.get("max_age_s", 0), f"{where}.max_age_s", 10, 7 * DAY_S)
        checks.append(Check(**kw))
    if not checks:
        raise ConfigError("at least one [[check]] is required")

    fa = data.get("firstaid", {})
    _expect(fa, {"compose_argv", "after_failures", "retry_s", "max_attempts", "grace_s",
                 "boot_grace_s", "green_reset_s"}, "[firstaid]")
    after = fa.get("after_failures", 2)
    attempts = fa.get("max_attempts", 5)
    for key, val in (("after_failures", after), ("max_attempts", attempts)):
        if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= 60:
            raise ConfigError(f"[firstaid].{key} must be an integer from 1 to 60")
    firstaid = FirstAidConfig(
        compose_argv=_argv(fa["compose_argv"], "[firstaid].compose_argv") if "compose_argv" in fa else (),
        after_failures=after, max_attempts=attempts,
        retry_s=_num(fa.get("retry_s", 120), "[firstaid].retry_s", 10, DAY_S),
        grace_s=_num(fa.get("grace_s", 300), "[firstaid].grace_s", 0, DAY_S),
        boot_grace_s=_num(fa.get("boot_grace_s", 600), "[firstaid].boot_grace_s", 0, DAY_S),
        green_reset_s=_num(fa.get("green_reset_s", 1800), "[firstaid].green_reset_s", 60, 7 * DAY_S),
    )
    if any(c.fix == "compose_up" for c in checks) and not firstaid.compose_argv:
        raise ConfigError("fix compose_up needs [firstaid].compose_argv")

    m = data.get("medic", {})
    _expect(m, {"enabled", "argv", "cwd", "timeout_s", "cooldown_s", "max_per_day", "env_file"}, "[medic]")
    enabled = m.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("[medic].enabled must be true or false")
    argv = _argv(m["argv"], "[medic].argv") if "argv" in m else ()
    if enabled and not argv:
        raise ConfigError("[medic].argv is required when the medic is enabled")
    cwd = m.get("cwd", "")
    if not isinstance(cwd, str) or (cwd and not os.path.isabs(os.path.expanduser(cwd))):
        raise ConfigError("[medic].cwd must be an absolute path")
    env_file = m.get("env_file", "")
    if not isinstance(env_file, str) or (env_file and not os.path.isabs(os.path.expanduser(env_file))):
        raise ConfigError("[medic].env_file must be an absolute path")
    max_per_day = m.get("max_per_day", 3)
    if isinstance(max_per_day, bool) or not isinstance(max_per_day, int) or not 0 <= max_per_day <= 24:
        raise ConfigError("[medic].max_per_day must be an integer from 0 to 24")
    medic = MedicConfig(
        enabled=enabled, argv=argv, cwd=os.path.expanduser(cwd),
        timeout_s=_num(m.get("timeout_s", 1800), "[medic].timeout_s", 60, 4 * 3600),
        cooldown_s=_num(m.get("cooldown_s", 3600), "[medic].cooldown_s", 300, 7 * DAY_S),
        max_per_day=max_per_day, env_file=os.path.expanduser(env_file),
    )

    n = data.get("notify", {})
    _expect(n, {"argv"}, "[notify]")
    notify_argv = _argv(n["argv"], "[notify].argv") if "argv" in n else ()

    fail_after = top.get("fail_after", 3)
    if isinstance(fail_after, bool) or not isinstance(fail_after, int) or not 1 <= fail_after <= 60:
        raise ConfigError("[sentinel].fail_after must be an integer from 1 to 60")
    for key in ("socket", "state_dir"):
        val = top.get(key, "")
        if not isinstance(val, str) or (val and not os.path.isabs(os.path.expanduser(val))):
            raise ConfigError(f"[sentinel].{key} must be an absolute path")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Config(
        checks=tuple(checks), medic=medic,
        interval_s=_num(top.get("interval_s", 60), "[sentinel].interval_s", 5, 3600),
        fail_after=fail_after,
        socket_path=os.path.expanduser(top.get("socket") or f"{runtime}/moeka-sentinel/sock"),
        state_dir=os.path.expanduser(top.get("state_dir") or "~/.local/state/moeka-sentinel"),
        notify_argv=notify_argv, firstaid=firstaid,
    )


def load_config(path: Path) -> Config:
    _require_safe_file(path)
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"config is not valid TOML: {exc}") from exc
    return parse_config(data)


def load_medic_env(path: str) -> dict[str, str] | None:
    """Read the medic's own secrets file. None if absent or unsafe; never logs values.

    Only keys in MEDIC_ENV_KEYS are taken. The file must be ours and not group/other
    accessible, like the config.
    """
    if not path:
        return {}
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return None
        text = Path(path).read_text()
    except OSError:
        return None
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, val = line.strip().partition("=")
        key = key.removeprefix("export ").strip()
        val = val.strip().strip("'\"")
        if sep and key in MEDIC_ENV_KEYS and val and "\x00" not in val and "\n" not in val:
            out[key] = val
    return out or None


# --------------------------------------------------------------------------- probes


Runner = Callable[[list[str], float], tuple[int, str]]


def run_cmd(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run without a shell; return (exit code, first 200 chars of stdout)."""
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                            stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except OSError:
        return -2, "exec_error"
    return cp.returncode, cp.stdout[:200]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - never follow redirects
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def probe_http(check: Check) -> tuple[bool, str]:
    req = urllib.request.Request(check.url, method="GET", headers={"User-Agent": "moeka-sentinel"})
    try:
        with _opener.open(req, timeout=check.timeout_s) as resp:  # body is never read
            code = int(resp.status)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
    except TimeoutError:
        return False, "timeout"
    except urllib.error.URLError as exc:
        return False, "timeout" if isinstance(exc.reason, TimeoutError) else "conn_error"
    except (OSError, ValueError):
        return False, "conn_error"
    return 200 <= code < 300, f"http_{code}" if 100 <= code <= 599 else "http_other"


def probe_unit(check: Check, run: Runner = run_cmd) -> tuple[bool, str]:
    rc, out = run(["systemctl", "--user", "is-active", "--", check.unit], check.timeout_s)
    if rc < 0:
        return False, out if out in {"timeout", "exec_error"} else "exec_error"
    state = out.strip()
    state = state if state in UNIT_STATES else "unknown"
    return state == "active", f"unit_{state}"


def probe_docker(check: Check, run: Runner = run_cmd) -> tuple[bool, str]:
    fmt = "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"
    rc, out = run(["docker", "inspect", "--format", fmt, "--", check.container], check.timeout_s)
    if rc < 0:
        return False, out if out in {"timeout", "exec_error"} else "exec_error"
    if rc != 0:
        return False, "missing"
    status, _, health = out.strip().partition("|")
    status = status if status in DOCKER_STATES else "unknown"
    health = health if health in DOCKER_HEALTH else "unknown"
    ok = status == "running" and health in {"healthy", "none"}
    return ok, f"{status}_{health}"


# --------------------------------------------------------------------------- core


@dataclass
class CheckState:
    failures: int = 0
    detail: str = "pending"
    last_ok: float | None = None
    down_since: float | None = None
    heartbeat: float | None = None
    fix_attempts: int = 0
    fix_first: float | None = None
    fix_last: float = 0.0


@dataclass
class Sentinel:
    config: Config
    clock: Callable[[], float] = time.time
    run: Runner = run_cmd
    http: Callable[[Check], tuple[bool, str]] = probe_http
    spawn: Callable[..., subprocess.Popen] | None = None
    uptime: Callable[[], float] = field(default=lambda: _read_uptime())
    fix_async: bool = True
    boot_ts: float = 0.0
    sigs: dict[float, str] = field(default_factory=dict)
    resets: list[float] = field(default_factory=list)
    green_since: float | None = None
    auth_warned: bool = False
    states: dict[str, CheckState] = field(default_factory=dict)
    medic_proc: subprocess.Popen | None = None
    medic_started: float = 0.0
    spawns: list[float] = field(default_factory=list)
    gave_up_notified: bool = False
    awaiting_outcome: bool = False
    notifier: Callable[[str, dict], None] | None = None
    last_probe_now: float = 0.0
    lock: threading.RLock = field(default_factory=threading.RLock)
    wake: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        for c in self.config.checks:
            self.states.setdefault(c.name, CheckState())
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)
        (self.state_dir / "incidents").mkdir(exist_ok=True, mode=0o700)
        self.boot_ts = self.clock() - self.uptime()
        self.spawns = self._load_ledger()
        if self.spawn is None:
            self.spawn = _spawn_medic

    @property
    def state_dir(self) -> Path:
        return Path(self.config.state_dir)

    # ledger: one timestamp per medic start, so the daily cap survives restarts
    def _load_ledger(self) -> list[float]:
        path = self.state_dir / "medic-ledger.jsonl"
        out: list[float] = []
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    row = json.loads(line)
                    if "reset" in row:
                        self.resets.append(float(row["reset"]))
                        continue
                    ts = float(row["started"])
                    sig = row.get("sig", "")
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                out.append(ts)
                self.sigs[ts] = sig if isinstance(sig, str) else ""
        return out

    def _append_row(self, row: dict) -> None:
        path = self.state_dir / "medic-ledger.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _append_ledger(self, ts: float, incident: Path, sig: str) -> None:
        self.sigs[ts] = sig
        self._append_row({"started": ts, "incident": incident.name, "sig": sig})

    def signature(self) -> str:
        """The set of critical checks that are down: one incident shape."""
        return ",".join(sorted(c.name for c in self.down_critical()))

    def _counted(self, now: float, sig: str | None) -> int:
        """Medic runs that count against the cap: last 24 h, since boot, and (per incident)
        since the last sustained-green reset. Stale alarms from before a reboot or a
        recovery cannot block a new outage."""
        floor = max([now - DAY_S, self.boot_ts] + ([max(self.resets)] if sig is not None and self.resets else []))
        return len([t for t in self.spawns if t >= floor and (sig is None or self.sigs.get(t, "") == sig)])

    # probes ------------------------------------------------------------------
    def probe(self, check: Check) -> tuple[bool, str]:
        if check.kind == "http":
            return self.http(check)
        if check.kind == "systemd_user":
            return probe_unit(check, self.run)
        if check.kind == "docker":
            return probe_docker(check, self.run)
        with self.lock:
            hb = self.states[check.name].heartbeat
        if hb is None:
            return False, "no_heartbeat"
        fresh = (self.clock() - hb) <= check.max_age_s
        return fresh, "heartbeat_fresh" if fresh else "heartbeat_stale"

    def probe_round(self) -> None:
        results = [(c, *self.probe(c)) for c in self.config.checks]  # outside the lock
        now = self.clock()
        with self.lock:
            for check, ok, detail in results:
                st = self.states[check.name]
                st.detail = detail
                if ok:
                    if st.down_since is not None:
                        log.info("event=recovered check=%s", check.name)
                    st.failures, st.last_ok, st.down_since = 0, now, None
                    st.fix_attempts, st.fix_first, st.fix_last = 0, None, 0.0
                else:
                    st.failures += 1
                    if st.failures == self.config.fail_after:
                        st.down_since = now
                        log.warning("event=down check=%s detail=%s", check.name, detail)

    def down_critical(self) -> list[Check]:
        return [c for c in self.config.checks
                if c.critical and self.states[c.name].failures >= self.config.fail_after]

    # medic -------------------------------------------------------------------
    def medic_running(self) -> bool:
        return self.medic_proc is not None and self.medic_proc.poll() is None

    def reap_medic(self) -> None:
        proc = self.medic_proc
        if proc is None:
            return
        if proc.poll() is not None:
            log.info("event=medic_exited code=%s", proc.returncode)
            self.medic_proc = None
            self.awaiting_outcome = True  # report on the next round's result
            self.wake.set()  # re-probe right away to see whether it worked
            return
        if self.clock() - self.medic_started > self.config.medic.timeout_s:
            log.warning("event=medic_timeout pid=%s", proc.pid)
            _kill_group(proc)

    def decide(self) -> str:
        """One of: ok, running, cooldown, would_spawn, spawn, gave_up."""
        now = self.clock()
        down = self.down_critical()
        if not down:
            self.gave_up_notified = False
            if self.green_since is None:
                self.green_since = now
            elif now - self.green_since >= self.config.firstaid.green_reset_s and (
                    not self.resets or max(self.resets) < self.green_since) and self.spawns:
                self.resets.append(now)
                self._append_row({"reset": now})
                log.info("event=cap_reset reason=sustained_green")
            return "ok"
        self.green_since = None
        if self.medic_running():
            return "running"
        fa = self.config.firstaid
        if now - self.boot_ts < fa.boot_grace_s:
            return "boot_grace"
        # first aid gets a grace period to work before the medic is spent on it
        waiting = [c for c in down if c.fix and self.states[c.name].fix_first is not None
                   and self.states[c.name].fix_attempts <= fa.max_attempts
                   and now - self.states[c.name].fix_first < fa.grace_s]
        if waiting and len(waiting) == len(down):
            return "firstaid_wait"
        sig = self.signature()
        if (self._counted(now, sig) >= self.config.medic.max_per_day
                or self._counted(now, None) >= 2 * self.config.medic.max_per_day):
            return "gave_up"
        if self.spawns and now - max(self.spawns) < self.config.medic.cooldown_s:
            return "cooldown"
        return "spawn" if self.config.medic.enabled else "would_spawn"

    def write_incident(self) -> Path:
        now = self.clock()
        down, healthy = [], []
        for c in self.config.checks:
            st = self.states[c.name]
            if st.failures >= self.config.fail_after:
                down.append({"name": c.name, "kind": c.kind, "critical": c.critical,
                             "detail": st.detail, "consecutive_failures": st.failures,
                             "down_since": st.down_since, "last_ok": st.last_ok})
            elif st.failures == 0:
                healthy.append(c.name)
        doc = {"v": 1, "opened_at": now, "down": down, "healthy": healthy,
               "medics_last_24h": len([t for t in self.spawns if now - t < DAY_S])}
        path = self.state_dir / "incidents" / f"{int(now)}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh, indent=2)
        return path

    def act(self) -> str:
        with self.lock:
            self.reap_medic()
            self.first_aid()
            decision = self.decide()
            if self.awaiting_outcome and decision != "running":
                self.awaiting_outcome = False
                self._notify("recovered" if decision == "ok" else "still_down", self.summary())
            if decision == "spawn":
                incident = self.write_incident()
                argv = [a.replace("{incident}", str(incident)) for a in self.config.medic.argv]
                log_path = self.state_dir / f"medic-{incident.stem}.log"
                env = self._medic_env()
                try:
                    self.medic_proc = self.spawn(argv, self.config.medic.cwd, log_path, env)
                except OSError:
                    log.error("event=medic_spawn_failed")
                    return "spawn_failed"
                now = self.clock()
                self.medic_started = now
                self.spawns.append(now)
                self._append_ledger(now, incident, self.signature())
                log.warning("event=medic_started pid=%s incident=%s", self.medic_proc.pid, incident.name)
                self._notify("medic_started", self.summary())
            elif decision == "would_spawn":
                log.warning("event=would_spawn down=%s", ",".join(c.name for c in self.down_critical()))
            elif decision == "gave_up" and not self.gave_up_notified:
                self.gave_up_notified = True
                incident = self.write_incident()
                log.error("event=gave_up incident=%s", incident.name)
                self._notify("gave_up", self.summary())
            return decision

    def _medic_env(self) -> dict[str, str] | None:
        """Environment for the medic only: ours plus its own token file. None = inherit."""
        path = self.config.medic.env_file
        if not path:
            return None
        extra = load_medic_env(path)
        if extra is None:
            log.warning("event=medic_auth_missing")
            self.warn_auth()
            return None
        return {**os.environ, **extra}

    def warn_auth(self) -> None:
        if not self.auth_warned:
            self.auth_warned = True
            self._notify("medic_auth_missing", {})

    def check_medic_auth(self) -> None:
        """At startup: warn (log and Telegram, once) when the medic's token file is unusable."""
        m = self.config.medic
        if m.enabled and m.env_file and load_medic_env(m.env_file) is None:
            log.warning("event=medic_auth_missing")
            self.warn_auth()

    # first aid -----------------------------------------------------------------
    def first_aid(self) -> list[list[str]]:
        """Run the fixed, configured fixes for checks that stayed down. Returns argv lists.

        compose_up runs first (Paperclip's database and tailnet sidecars are compose
        services), then the unit starts. Never calls a model and never takes a request."""
        fa = self.config.firstaid
        now = self.clock()
        plan: list[list[str]] = []
        compose_done = False
        due: list[Check] = []
        for c in self.config.checks:
            st = self.states[c.name]
            if not c.fix or st.failures < fa.after_failures or st.fix_attempts >= fa.max_attempts:
                continue
            if st.fix_attempts and now - st.fix_last < fa.retry_s:
                continue
            due.append(c)
        for c in sorted(due, key=lambda c: c.fix != "compose_up"):
            st = self.states[c.name]
            if c.fix == "compose_up":
                if not compose_done:
                    plan.append(list(fa.compose_argv))
                    compose_done = True
            elif c.fix == "start_unit":
                plan.append(["systemctl", "--user", "start", "--", c.unit])
            st.fix_attempts += 1
            st.fix_last = now
            if st.fix_first is None:
                st.fix_first = now
        if plan:
            log.warning("event=first_aid checks=%s", ",".join(c.name for c in due))
            if self.fix_async:
                threading.Thread(target=self._run_plan, args=(plan,), daemon=True).start()
            else:
                self._run_plan(plan)
        return plan

    def _run_plan(self, plan: list[list[str]]) -> None:
        for argv in plan:
            rc, _ = self.run(argv, 600.0)
            log.info("event=first_aid_ran cmd=%s code=%s", Path(argv[0]).name, rc)
        self.wake.set()  # re-probe soon to see whether it worked

    def summary(self) -> dict:
        """Closed facts only: configured check names and enum details."""
        down = [{"name": c.name, "detail": self.states[c.name].detail} for c in self.down_critical()]
        now = self.clock()
        return {"down": down, "medics_left_today": max(
            0, self.config.medic.max_per_day - self._counted(now, self.signature()))}

    def _notify(self, event: str, facts: dict) -> None:
        """Tell the owner, off the loop thread, so a slow notifier never delays probes."""
        payload = {"v": 1, "event": event, **facts}
        if self.notifier is not None:
            self.notifier(event, payload)
            return
        if not self.config.notify_argv:
            return
        argv = list(self.config.notify_argv)

        def _send() -> None:
            try:
                cp = subprocess.run(argv, input=json.dumps(payload).encode(), capture_output=True,
                                    timeout=30, check=False)
                if cp.returncode != 0:
                    log.error("event=notify_failed code=%s", cp.returncode)
            except (OSError, subprocess.TimeoutExpired):
                log.error("event=notify_failed")

        threading.Thread(target=_send, daemon=True).start()

    # requests ----------------------------------------------------------------
    def handle(self, raw: bytes) -> dict:
        """Parse and answer one request. Never echoes request contents."""
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"ok": False, "error": "bad_request"}
        if not isinstance(req, dict) or req.get("v") != 1:
            return {"ok": False, "error": "bad_request"}
        verb = req.get("verb")
        if verb == "status" and set(req) == {"v", "verb"}:
            return self.status()
        if verb == "probe_now" and set(req) == {"v", "verb"}:
            with self.lock:
                now = self.clock()
                if now - self.last_probe_now < PROBE_NOW_MIN_INTERVAL_S:
                    return {"ok": False, "error": "rate_limited"}
                self.last_probe_now = now
            self.wake.set()
            return {"ok": True}
        if verb == "checkin" and set(req) == {"v", "verb", "component"}:
            name = req["component"]
            check = next((c for c in self.config.checks
                          if isinstance(name, str) and c.name == name and c.kind == "heartbeat"), None)
            if check is None:
                return {"ok": False, "error": "unknown_component"}
            with self.lock:
                self.states[check.name].heartbeat = self.clock()
            return {"ok": True}
        return {"ok": False, "error": "bad_request"}

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            return {
                "ok": True,
                "checks": {c.name: {"kind": c.kind, "critical": c.critical,
                                    "detail": self.states[c.name].detail,
                                    "failures": self.states[c.name].failures}
                           for c in self.config.checks},
                "medic": {"enabled": self.config.medic.enabled, "running": self.medic_running(),
                          "left_today": max(0, self.config.medic.max_per_day
                                            - self._counted(now, self.signature()))},
            }

    # loop --------------------------------------------------------------------
    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.probe_round()
            self.act()
            self.wake.wait(self.config.interval_s)
            self.wake.clear()
        with self.lock:
            if self.medic_running():
                log.info("event=leaving_medic_running pid=%s", self.medic_proc.pid)


def _read_uptime() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 1e9  # unknown: assume long up, so the medic is not held back


def _spawn_medic(argv: list[str], cwd: str, log_path: Path,
                 env: dict[str, str] | None = None) -> subprocess.Popen:
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        return subprocess.Popen(argv, cwd=cwd or None, stdin=subprocess.DEVNULL, stdout=fd,
                                stderr=subprocess.STDOUT, start_new_session=True, env=env)
    finally:
        os.close(fd)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# --------------------------------------------------------------------------- socket


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def prepare_socket_dir(path: Path) -> None:
    d = path.parent
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = d.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ConfigError("socket directory is not ours")
    os.chmod(d, 0o700)
    if path.exists() or path.is_symlink():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise ConfigError("socket path exists and is not a socket")
        path.unlink()


def read_request(conn: socket.socket) -> bytes | None:
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(MAX_REQUEST_BYTES + 1 - len(buf))
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_REQUEST_BYTES:
            return None
    line = buf.split(b"\n", 1)[0]
    return line if len(line) <= MAX_REQUEST_BYTES else None


def serve(sentinel: Sentinel, path: Path, stop: threading.Event) -> None:
    prepare_socket_dir(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        srv.bind(str(path))
    finally:
        os.umask(old)
    srv.listen(8)
    srv.settimeout(1.0)
    log.info("event=listening")
    me = os.getuid()
    while not stop.is_set():
        try:
            conn, _ = srv.accept()
        except TimeoutError:
            continue
        with conn:
            try:
                if peer_uid(conn) != me:
                    log.warning("event=refused_peer")
                    continue
                conn.settimeout(2.0)
                raw = read_request(conn)
                reply = {"ok": False, "error": "bad_request"} if raw is None else sentinel.handle(raw)
                if not reply.get("ok"):
                    log.info("event=request_rejected error=%s", reply.get("error"))
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                continue
    srv.close()
    path.unlink(missing_ok=True)


def client(path: str, req: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


# --------------------------------------------------------------------------- cli


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="moeka-sentinel", description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="~/.config/moeka-sentinel/sentinel.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="probe forever and call the medic when needed")
    sub.add_parser("check", help="validate the config and run one probe round, no medic")
    ctl = sub.add_parser("ctl", help="talk to a running sentinel")
    ctl.add_argument("verb", choices=["status", "probe_now", "checkin"])
    ctl.add_argument("component", nargs="?")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)

    try:
        config = load_config(Path(os.path.expanduser(args.config)))
    except ConfigError as exc:
        log.error("event=config_refused reason=%s", exc)
        return 2

    if args.cmd == "ctl":
        req: dict = {"v": 1, "verb": args.verb}
        if args.verb == "checkin":
            req["component"] = args.component or ""
        print(json.dumps(client(config.socket_path, req), indent=2))
        return 0

    sentinel = Sentinel(config)
    if args.cmd == "check":
        for _ in range(config.fail_after):
            sentinel.probe_round()
        print(json.dumps(sentinel.status(), indent=2))
        print(json.dumps({"decision": sentinel.decide()}))
        return 0

    stop = threading.Event()

    def _stop(*_):
        stop.set()
        sentinel.wake.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    server = threading.Thread(target=serve, args=(sentinel, Path(config.socket_path), stop), daemon=True)
    server.start()
    log.info("event=started checks=%d medic_enabled=%s", len(config.checks), config.medic.enabled)
    sentinel.check_medic_auth()
    sentinel.run_forever(stop)
    server.join(timeout=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
