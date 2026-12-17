#!/usr/bin/env python3
"""Moeka medic bot: owner-only Telegram slash commands that run fixed commands on the host.

The sentinel's companion for the other direction. The sentinel tells the owner when the
mesh is down; the medic bot lets the owner ask for things from a phone (``/status``,
``/setup``, ``/main`` ...). It is deliberately as dumb as the sentinel:

- Standard library only; imports nothing from nanobot, so it answers even when Moeka's
  own environment is broken. Run it with ``python3 -I``.
- One owner. An update is acted on only when it is a new private message whose sender id
  and chat id both equal ``owner_id`` and that was not forwarded or sent via a bot.
  Everything else is dropped without a reply, and logged by reason only, never by content.
- A closed set of commands from the config, each a fixed argv list run without a shell.
  A command takes no arguments: text after the command name is refused, never passed on.
  Message text never reaches a process, a prompt or a log line.
- One command at a time, each with a timeout, in its own process group.
- Replies are the command's output, cut to fit one message and with token-shaped strings
  masked. Commands are written to print nothing secret in the first place.
- The bot token lives in an owner-only env file (``MEDIC_TELEGRAM_TOKEN=``) and is never
  logged; request URLs (which hold it) are never printed.
- It takes Moeka's per-token lock (``<run dir>/channel-locks/telegram-<h>.lock``), so a
  Moeka gateway configured with the same token never polls it at the same time.
- Commands sent while the host was down are ignored once older than ``max_age_s``.

    python3 -I sentinel/medic_bot.py --config ~/.config/moeka-sentinel/medic-bot.toml check
    python3 -I sentinel/medic_bot.py --config ... run
    python3 -I sentinel/medic_bot.py --config ... hello     # send a test message
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("moeka.medic_bot")

CMD_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TOKEN_RE = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,64}$")
BUILTINS = {"help", "start", "ping"}
MAX_REPLY = 3800  # Telegram's limit is 4096 characters
# Things that look like secrets get masked in replies, as a second line of defence.
SECRET_RES = [
    re.compile(r"\b\d{5,20}:[A-Za-z0-9_-]{30,64}\b"),                      # Telegram bot tokens
    re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_-]{16,}\b"),                     # sk-... API keys
    re.compile(r"\b(gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}\b"),         # GitHub tokens
    re.compile(r"\bey[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),  # JWTs
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S+"),
]


class ConfigError(ValueError):
    """The config is missing, unsafe or malformed. The bot refuses to start."""


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    argv: tuple[str, ...]
    cwd: str = ""
    timeout_s: float = 120.0
    ack: bool = True  # say "running /x" first, for commands that take a while


@dataclass(frozen=True)
class Config:
    owner_id: int
    token_file: str
    commands: tuple[Command, ...]
    api_base: str = "https://api.telegram.org"
    max_age_s: float = 600.0
    poll_timeout_s: int = 50
    hello_on_boot: bool = True
    boot_window_s: float = 900.0
    state_dir: str = ""
    run_dir: str = ""  # where Moeka keeps channel-locks; "" = Moeka's default

    def command(self, name: str) -> Command | None:
        return next((c for c in self.commands if c.name == name), None)


def _require_safe_file(path: Path, *, secret: bool = False) -> None:
    """The config decides what runs, so only its owner may write it (or read it, if secret)."""
    try:
        st = path.stat()
    except FileNotFoundError as exc:
        raise ConfigError(f"not found: {path}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"not a regular file: {path}")
    if st.st_uid != os.getuid():
        raise ConfigError(f"not owned by this user: {path}")
    if st.st_mode & (0o077 if secret else 0o022):
        raise ConfigError(f"too open (chmod 600): {path}")
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ConfigError(f"directory writable by someone else: {path.parent}")


def _expect(table: Any, allowed: set[str], where: str) -> dict:
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    unknown = set(table) - allowed
    if unknown:
        raise ConfigError(f"unknown keys in {where}: {sorted(unknown)}")
    return table


def _num(value: Any, where: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ConfigError(f"{where} must be a number between {lo} and {hi}")
    return float(value)


def _abs_path(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise ConfigError(f"{where} must be an absolute path")
    return value


def parse_config(data: dict) -> Config:
    _expect(data, {"telegram", "bot", "command"}, "top level")
    tg = _expect(data.get("telegram", {}), {"owner_id", "token_file", "api_base", "max_age_s",
                                             "poll_timeout_s", "run_dir"}, "[telegram]")
    bot = _expect(data.get("bot", {}), {"hello_on_boot", "boot_window_s", "state_dir"}, "[bot]")

    owner = tg.get("owner_id")
    if isinstance(owner, str) and re.fullmatch(r"\d{1,20}", owner):
        owner = int(owner)
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise ConfigError("[telegram].owner_id must be the owner's numeric Telegram user id")
    api_base = tg.get("api_base", "https://api.telegram.org")
    if not isinstance(api_base, str) or not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{1,5})?", api_base):
        raise ConfigError("[telegram].api_base must be a bare http(s) origin")
    if api_base.startswith("http://") and not re.match(r"http://(127\.0\.0\.1|localhost)[:/]?", api_base):
        raise ConfigError("[telegram].api_base may use plain http only on localhost (tests)")
    hello = bot.get("hello_on_boot", True)
    if not isinstance(hello, bool):
        raise ConfigError("[bot].hello_on_boot must be true or false")

    commands: list[Command] = []
    for i, raw in enumerate(data.get("command", [])):
        where = f"command[{i}]"
        _expect(raw, {"name", "description", "argv", "cwd", "timeout_s", "ack"}, where)
        name = raw.get("name", "")
        if not isinstance(name, str) or not CMD_RE.match(name) or name in BUILTINS:
            raise ConfigError(f"{where}.name must match {CMD_RE.pattern} and not be a built-in")
        if any(c.name == name for c in commands):
            raise ConfigError(f"duplicate command: {name}")
        desc = raw.get("description", "")
        if not isinstance(desc, str) or not 1 <= len(desc) <= 200:
            raise ConfigError(f"{where}.description must be 1-200 characters")
        argv = raw.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\x00" not in a for a in argv):
            raise ConfigError(f"{where}.argv must be a non-empty list of strings")
        _abs_path(argv[0], f"{where}.argv[0]")
        ack = raw.get("ack", True)
        if not isinstance(ack, bool):
            raise ConfigError(f"{where}.ack must be true or false")
        commands.append(Command(
            name=name, description=desc, argv=tuple(argv), ack=ack,
            cwd=_abs_path(raw["cwd"], f"{where}.cwd") if "cwd" in raw else "",
            timeout_s=_num(raw.get("timeout_s", 120), f"{where}.timeout_s", 1, 3600),
        ))

    return Config(
        owner_id=owner,
        token_file=_abs_path(tg.get("token_file", ""), "[telegram].token_file"),
        commands=tuple(commands),
        api_base=api_base,
        max_age_s=_num(tg.get("max_age_s", 600), "[telegram].max_age_s", 30, 86400),
        poll_timeout_s=int(_num(tg.get("poll_timeout_s", 50), "[telegram].poll_timeout_s", 1, 55)),
        hello_on_boot=hello,
        boot_window_s=_num(bot.get("boot_window_s", 900), "[bot].boot_window_s", 60, 7200),
        state_dir=_abs_path(bot["state_dir"], "[bot].state_dir") if "state_dir" in bot
        else os.path.expanduser("~/.local/state/moeka-medic-bot"),
        run_dir=_abs_path(tg["run_dir"], "[telegram].run_dir") if "run_dir" in tg else "",
    )


def load_config(path: Path) -> Config:
    _require_safe_file(path)
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"config is not valid TOML: {exc}") from exc
    return parse_config(data)


def load_token(path: str) -> str:
    """MEDIC_TELEGRAM_TOKEN from an owner-only env file. Never logs the value."""
    p = Path(path)
    _require_safe_file(p, secret=True)
    for line in p.read_text().splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key.removeprefix("export ").strip() == "MEDIC_TELEGRAM_TOKEN":
            token = val.strip().strip("'\"")
            if not TOKEN_RE.match(token):
                raise ConfigError("MEDIC_TELEGRAM_TOKEN has an unexpected shape")
            return token
    raise ConfigError(f"MEDIC_TELEGRAM_TOKEN not set in {path}")


# --------------------------------------------------------------------------- helpers


def redact(text: str) -> str:
    for rx in SECRET_RES:
        text = rx.sub("[redacted]", text)
    return text


def clip(text: str, limit: int = MAX_REPLY) -> str:
    """Keep the end of long output: summaries and errors come last."""
    text = text.replace("\x00", "")
    if len(text) <= limit:
        return text
    return "...(cut)\n" + text[-(limit - 10):]


def read_uptime() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 1e9


def read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def default_run_dir() -> Path:
    """Moeka's run dir (nanobot.config.instances.run_dir), without importing nanobot."""
    if os.environ.get("MOEKA_RUN_DIR"):
        return Path(os.environ["MOEKA_RUN_DIR"])
    if os.environ.get("XDG_RUNTIME_DIR"):
        return Path(os.environ["XDG_RUNTIME_DIR"]) / "moeka"
    return Path(f"/tmp/moeka-{os.getuid()}")


@contextlib.contextmanager
def token_lock(token: str, run_dir: Path):
    """Moeka's one-poller-per-token lock. Yields True if we hold it, False if someone else does."""
    lock_dir = run_dir / "channel-locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = lock_dir / f"telegram-{hashlib.sha256(token.encode()).hexdigest()[:16]}"
    fd = os.open(f"{base}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        side = {"pid": os.getpid(), "workspace": "moeka-medic-bot", "config": "",
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        Path(f"{base}.json").write_text(json.dumps(side))
        try:
            yield True
        finally:
            with contextlib.suppress(OSError):
                Path(f"{base}.json").unlink()
    finally:
        os.close(fd)


def command_env() -> dict[str, str]:
    """A small, fixed environment for commands: enough for systemctl --user, docker, tmux."""
    home = os.path.expanduser("~")
    env = {"HOME": home, "USER": os.environ.get("USER", ""), "LANG": "C.UTF-8",
           "PATH": f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin"}
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LOGNAME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if "XDG_RUNTIME_DIR" not in env:
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    return env


def run_command(cmd: Command, env: dict[str, str] | None = None) -> tuple[int, str, float]:
    """Run a configured command, no shell, own process group. Returns (code, output, seconds)."""
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(list(cmd.argv), cwd=cmd.cwd or None, env=env or command_env(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        return -2, f"could not start: {exc.strerror}", 0.0
    try:
        out, _ = proc.communicate(timeout=cmd.timeout_s)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
        out = (out or b"") + f"\n(timed out after {cmd.timeout_s:.0f}s)".encode()
        code = -1
    return code, (out or b"").decode("utf-8", "replace"), time.monotonic() - t0


# --------------------------------------------------------------------------- telegram


class TelegramError(Exception):
    def __init__(self, what: str, code: int = 0) -> None:
        super().__init__(what)
        self.code = code


class Telegram:
    """The few Bot API calls we need. Errors never carry the URL (it holds the token)."""

    def __init__(self, api_base: str, token: str) -> None:
        self._base = f"{api_base}/bot{token}/"

    def call(self, method: str, params: dict | None = None, timeout: float = 20) -> Any:
        body = json.dumps(params or {}).encode()
        req = urllib.request.Request(self._base + method, data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(4 << 20))
        except urllib.error.HTTPError as exc:
            raise TelegramError(f"{method}: http {exc.code}", exc.code) from None
        except (OSError, ValueError) as exc:
            raise TelegramError(f"{method}: {type(exc).__name__}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            raise TelegramError(f"{method}: not ok")
        return data.get("result")


# --------------------------------------------------------------------------- the bot


def owner_message(update: Any, owner_id: int) -> tuple[dict | None, str]:
    """The update's message if the owner sent it in a private chat, else (None, reason)."""
    if not isinstance(update, dict):
        return None, "malformed"
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None, "not_a_new_message"  # edits, channel posts, callbacks, joins...
    sender, chat = msg.get("from"), msg.get("chat")
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return None, "malformed"
    if sender.get("id") != owner_id or chat.get("id") != owner_id:
        return None, "not_owner"
    if chat.get("type") != "private" or sender.get("is_bot"):
        return None, "not_private"
    if any(k in msg for k in ("forward_origin", "forward_from", "forward_date", "via_bot", "sender_chat")):
        return None, "forwarded"
    if not isinstance(msg.get("text"), str):
        return None, "no_text"
    return msg, "ok"


@dataclass
class MedicBot:
    config: Config
    api: Any  # Telegram, or a fake in tests
    username: str = ""
    runner: Callable[[Command], tuple[int, str, float]] = run_command
    clock: Callable[[], float] = time.time
    busy: threading.Lock = field(default_factory=threading.Lock)
    current: str = ""
    started: float = 0.0
    threads: list[threading.Thread] = field(default_factory=list)
    hello_done: bool = False  # the boot hello went out, or needs no retry

    # --- sending

    def say(self, text: str) -> bool:
        try:
            self.api.call("sendMessage", {"chat_id": self.config.owner_id, "text": text,
                                          "disable_web_page_preview": True})
        except TelegramError as exc:
            log.warning("event=send_failed reason=%s", exc)
            return False
        return True

    def help_text(self) -> str:
        lines = ["Medic bot on this host. Commands:"]
        lines += [f"/{c.name} - {c.description}" for c in self.config.commands]
        lines.append("/ping - am I alive, and since when")
        return "\n".join(lines)

    def publish_commands(self) -> None:
        """Show the command menu in the owner's chat only."""
        cmds = [{"command": c.name, "description": c.description[:256]} for c in self.config.commands]
        cmds.append({"command": "ping", "description": "Is the medic bot alive"})
        try:
            self.api.call("setMyCommands", {"commands": cmds,
                                            "scope": {"type": "chat", "chat_id": self.config.owner_id}})
        except TelegramError as exc:
            log.warning("event=set_commands_failed reason=%s", exc)

    # --- receiving

    def parse(self, text: str) -> tuple[str, str]:
        """('name', '') for '/name' or '/name@thisbot'; ('', reason) otherwise."""
        text = text.strip()
        if not text.startswith("/"):
            return "", "not_a_command"
        head, _, rest = text[1:].partition(" ")
        name, _, at = head.partition("@")
        if at and at.lower() != self.username.lower():
            return "", "other_bot"
        name = name.lower()
        if not CMD_RE.match(name):
            return "", "unknown"
        if rest.strip():
            return name, "has_args"
        return name, ""

    def handle(self, update: Any) -> str:
        """Act on one update. Returns a short outcome tag (for logs and tests)."""
        msg, why = owner_message(update, self.config.owner_id)
        if msg is None:
            log.info("event=ignored reason=%s", why)
            return f"ignored:{why}"
        date = msg.get("date")
        if not isinstance(date, int) or self.clock() - date > self.config.max_age_s:
            log.info("event=ignored reason=stale")
            self.say("Ignored a command sent while I was away (too old). Send it again if you still want it.")
            return "ignored:stale"
        name, problem = self.parse(msg["text"])
        if problem == "not_a_command":
            self.say("I only take commands. /help lists them.")
            return "refused:not_a_command"
        if problem == "has_args":
            self.say(f"/{name} takes no arguments; nothing was run.")
            return "refused:has_args"
        if problem:
            self.say("Unknown command. /help lists them.")
            return f"refused:{problem}"
        if name in ("help", "start"):
            self.say(self.help_text())
            return "help"
        if name == "ping":
            up = read_uptime()
            self.say(f"pong. Host up {up / 3600:.1f} h; bot up {(self.clock() - self.started) / 60:.0f} min."
                     + (f" Running /{self.current}." if self.current else ""))
            return "ping"
        cmd = self.config.command(name)
        if cmd is None:
            self.say("Unknown command. /help lists them.")
            return "refused:unknown"
        if not self.busy.acquire(blocking=False):
            self.say(f"Busy with /{self.current}. Try again when it finishes.")
            return "refused:busy"
        self.current = name
        if cmd.ack:
            self.say(f"Running /{name}...")
        t = threading.Thread(target=self._run, args=(cmd,), daemon=True, name=f"cmd-{name}")
        self.threads.append(t)
        t.start()
        return f"started:{name}"

    def _run(self, cmd: Command) -> None:
        try:
            log.info("event=command_started name=%s", cmd.name)
            code, out, secs = self.runner(cmd)
            log.info("event=command_done name=%s code=%d seconds=%.0f", cmd.name, code, secs)
            mark = "done" if code == 0 else f"FAILED (exit {code})"
            body = clip(redact(out.strip())) or "(no output)"
            self.say(f"/{cmd.name} {mark} in {secs:.0f}s\n\n{body}")
        except Exception as exc:  # never let a command kill the bot
            log.exception("event=command_crashed name=%s", cmd.name)
            self.say(f"/{cmd.name} crashed in the bot: {type(exc).__name__}")
        finally:
            self.current = ""
            self.busy.release()

    # --- boot hello

    def maybe_hello(self) -> bool:
        """Once per boot, if we started soon after it: tell the owner the host is back.

        Sets hello_done unless the send failed, so the poll loop retries only a hello that did not go out."""
        if not self.config.hello_on_boot:
            self.hello_done = True
            return False
        up = read_uptime()
        if up > self.config.boot_window_s:
            self.hello_done = True
            return False
        boot_id = read_boot_id()
        state = Path(self.config.state_dir)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = state / "hello-boot-id"
        if boot_id and marker.exists() and marker.read_text().strip() == boot_id:
            self.hello_done = True
            return False
        booted = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() - up))
        # Early boot networks are flaky: only a hello that went out counts, so a failed send is retried
        # from the poll loop (still inside the boot window) instead of being marked as said.
        if not self.say(f"Host booted at {booted} and the medic bot is up. "
                        + " ".join(f"/{c.name}" for c in self.config.commands) + " /help"):
            return False
        self.hello_done = True
        if boot_id:
            marker.write_text(boot_id)
        return True

    # --- loop

    def poll_forever(self, stop: threading.Event) -> None:
        offset = 0
        backoff = 1.0
        while not stop.is_set():
            try:
                updates = self.api.call("getUpdates", {"offset": offset, "timeout": self.config.poll_timeout_s,
                                                       "allowed_updates": ["message"]},
                                        timeout=self.config.poll_timeout_s + 15)
                backoff = 1.0
                if not self.hello_done:
                    self.maybe_hello()
            except TelegramError as exc:
                log.warning("event=poll_failed reason=%s", exc)
                # 401/404: bad token. 409: someone else polls this token. Both need a human.
                wait = 600.0 if exc.code in (401, 404) else 60.0 if exc.code == 409 else backoff
                backoff = min(backoff * 2, 60.0)
                stop.wait(wait)
                continue
            for update in updates or []:
                if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                    offset = max(offset, update["update_id"] + 1)
                try:
                    self.handle(update)
                except Exception:
                    log.exception("event=handle_crashed")


def serve(config: Config, stop: threading.Event, api: Any = None) -> int:
    """Take the token lock, introduce ourselves, then poll until stopped."""
    token, warned = "", ""
    while not token:  # wait for the owner to drop the token in, rather than crash-looping
        try:
            token = load_token(config.token_file)
        except ConfigError as exc:
            if str(exc) != warned:
                log.error("event=token_refused reason=%s (waiting for it to be fixed)", exc)
                warned = str(exc)
            if stop.wait(30):
                return 0
    api = api or Telegram(config.api_base, token)
    run_dir = Path(config.run_dir) if config.run_dir else default_run_dir()
    while not stop.is_set():
        with token_lock(token, run_dir) as held:
            if not held:
                log.warning("event=token_in_use detail=another_poller_holds_the_lock")
                stop.wait(60)
                continue
            bot = MedicBot(config, api, started=time.time())
            while not stop.is_set():
                try:
                    me = api.call("getMe")
                    bot.username = me.get("username", "") if isinstance(me, dict) else ""
                    api.call("deleteWebhook", {"drop_pending_updates": False})
                    break
                except TelegramError as exc:
                    log.warning("event=startup_failed reason=%s", exc)
                    stop.wait(30)  # no network yet (early boot) or a bad token
            if stop.is_set():
                break
            log.info("event=listening commands=%d", len(config.commands))
            bot.publish_commands()
            bot.maybe_hello()
            bot.poll_forever(stop)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="moeka-medic-bot", description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="~/.config/moeka-sentinel/medic-bot.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="poll Telegram and run the owner's commands")
    sub.add_parser("check", help="validate the config and token file, send nothing")
    sub.add_parser("hello", help="send one test message to the owner")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        config = load_config(Path(os.path.expanduser(args.config)))
        if args.cmd != "run":
            token = load_token(config.token_file)
    except ConfigError as exc:
        log.error("event=config_refused reason=%s", exc)
        return 2
    if args.cmd == "check":
        print(json.dumps({"ok": True, "owner_id": config.owner_id,
                          "commands": [c.name for c in config.commands]}, indent=2))
        return 0
    if args.cmd == "hello":
        try:
            Telegram(config.api_base, token).call("sendMessage", {
                "chat_id": config.owner_id, "text": "Test message: the medic bot can reach you."})
        except TelegramError as exc:
            log.error("event=send_failed reason=%s", exc)
            return 1
        return 0

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    return serve(config, stop)


if __name__ == "__main__":
    sys.exit(main())
