#!/usr/bin/env python3
"""Send a sentinel event to the owner's Telegram chat, using Moeka's own bot.

Reads one sentinel event as JSON on stdin and sends a fixed-format message. Outbound only:
it never reads updates, so nobody can talk to the sentinel through Telegram. The text is
built from closed values (event name, check names that passed the config pattern, enum
details), never from free text. Secrets are read from files and never printed.

    notify_telegram.py --keys ~/.nanobot/keys.env --config ~/.nanobot/config.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request

EVENTS = {
    "medic_started": "Mesh down. Called the medic (Claude Code).",
    "recovered": "Mesh recovered after the medic.",
    "still_down": "Medic finished but the mesh is still down.",
    "gave_up": "Mesh still down and the daily medic cap is used up. Needs you.",
    "medic_auth_missing": "The medic has no usable login token file, so it may fail to start. Needs you.",
    "test": "Test message: sentinel notifications reach you.",
}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
DETAIL_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def build_text(event: dict) -> str:
    if not isinstance(event, dict) or event.get("v") != 1 or event.get("event") not in EVENTS:
        raise ValueError("bad event")
    lines = [f"moeka sentinel: {EVENTS[event['event']]}"]
    for item in event.get("down", [])[:20]:
        name, detail = item.get("name", ""), item.get("detail", "")
        if isinstance(name, str) and NAME_RE.match(name) and isinstance(detail, str) and DETAIL_RE.match(detail):
            lines.append(f"- {name}: {detail}")
    left = event.get("medics_left_today")
    if isinstance(left, int) and not isinstance(left, bool) and 0 <= left <= 24:
        lines.append(f"Medic runs left today: {left}")
    return "\n".join(lines)


def read_token(keys_path: str) -> str:
    for line in open(os.path.expanduser(keys_path), encoding="utf-8"):
        key, sep, val = line.strip().partition("=")
        if sep and key.removeprefix("export ").strip() == "TELEGRAM_TOKEN":
            return val.strip().strip("'\"")
    raise KeyError("TELEGRAM_TOKEN not set")


def read_chat_id(config_path: str) -> str:
    allow = json.load(open(os.path.expanduser(config_path)))["channels"]["telegram"]["allowFrom"]
    chat = str(allow[0])
    if not re.fullmatch(r"-?\d{1,20}", chat):
        raise ValueError("owner chat id is not numeric")
    return chat


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keys", default="~/.nanobot/keys.env")
    ap.add_argument("--config", default="~/.nanobot/config.json")
    ap.add_argument("--dry-run", action="store_true", help="print the message, send nothing")
    args = ap.parse_args(argv)
    try:
        text = build_text(json.loads(sys.stdin.read(65536)))
    except (ValueError, AttributeError):
        print("notify: bad event", file=sys.stderr)
        return 2
    if args.dry_run:
        print(text)
        return 0
    try:
        token, chat = read_token(args.keys), read_chat_id(args.config)
    except (OSError, KeyError, ValueError, IndexError, TypeError):
        print("notify: cannot read the bot token or owner chat", file=sys.stderr)
        return 2
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
        print("notify: bot token has an unexpected shape", file=sys.stderr)
        return 2
    body = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"})
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body.encode())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            ok = resp.status == 200
    except urllib.error.HTTPError as exc:  # never print the URL: it holds the token
        print(f"notify: telegram http {exc.code}", file=sys.stderr)
        return 1
    except OSError:
        print("notify: telegram unreachable", file=sys.stderr)
        return 1
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
