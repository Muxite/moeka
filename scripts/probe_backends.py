#!/usr/bin/env python3
"""Probe agent backends with tiny real requests (no config, no live service touched).

Routes
  claude, codex   unmodified CLIs under moeka-owned logins in ~/.nanobot/auth/workers/<route>
                  (inherited auth env vars are stripped, so success proves which credential worked)
  anthropic       Messages API, key from ANTHROPIC_API_KEY       (Console credits)
  groq            OpenAI-compatible API, key from GROQ_API_KEY   (free tier; records rate headers)
Each route: 3 pings, 1 strict-JSON check. Every failure gets a class so a router can react:
  auth_missing | rate_limited | timeout | bad_output | error
Rows append to ~/.nanobot/probes/backends.jsonl.
Usage: python scripts/probe_backends.py [claude] [codex] [anthropic] [groq]  (default: all configured)
"""
from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

OUT = Path.home() / ".nanobot" / "probes" / "backends.jsonl"
AUTH_ROOT = Path.home() / ".nanobot" / "auth" / "workers"
PING = "Reply with exactly the single word: OK"
STRUCT = 'Return only this JSON object with n set to 7, no prose, no code fence: {"n": 0}'
TIMEOUT = 120
_ENV_VAR = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
_STRIP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY",
          "CODEX_API_KEY", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
_AUTH = re.compile(r"not logged in|please run /login|log ?in|unauthori[sz]ed|401|invalid.*(key|token)"
                   r"|authentication|credentials", re.I)
_RATE = re.compile(r"429|rate.?limit|usage limit|quota|too many requests|overloaded", re.I)


def load_keys() -> None:
    """Read only the probe's two API keys from ~/.nanobot/keys.env (values are never printed)."""
    f = Path.home() / ".nanobot" / "keys.env"
    if not f.is_file():
        return
    for line in f.read_text().splitlines():
        m = re.match(r"\s*(?:export\s+)?(ANTHROPIC_API_KEY|GROQ_API_KEY)=(.*)", line)
        if m and m.group(2).strip():
            os.environ.setdefault(m.group(1), m.group(2).strip().strip("'\""))


def classify(rc: int, text: str, err: str, is_error: bool = False) -> str | None:
    blob = f"{text}\n{err}"
    if rc == -9:
        return "timeout"
    if rc != 0 or is_error:
        if _AUTH.search(blob):
            return "auth_missing"
        if _RATE.search(blob):
            return "rate_limited"
        return "error"
    if _AUTH.search(text) and len(text) < 120:   # CLIs print "Not logged in" with rc 0
        return "auth_missing"
    return None


def route_env(route: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP}
    env[_ENV_VAR[route]] = str(AUTH_ROOT / route)
    return env


def run(argv: list[str], route: str) -> dict:
    t0 = time.monotonic()
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT,
                           cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL, env=route_env(route))
        return {"rc": p.returncode, "out": p.stdout, "err": p.stderr[-600:],
                "s": round(time.monotonic() - t0, 2)}
    except subprocess.TimeoutExpired:
        return {"rc": -9, "out": "", "err": "timeout", "s": TIMEOUT}


def claude(prompt: str) -> dict:
    r = run(["claude", "-p", prompt, "--output-format", "json", "--no-session-persistence"], "claude")
    is_error = False
    try:
        j = json.loads(r["out"])
        r["text"] = (j.get("result") or "").strip()
        r["usage"] = j.get("usage")
        r["cost_usd_reported"] = j.get("total_cost_usd")
        r["model"] = list((j.get("modelUsage") or {}).keys())
        is_error = bool(j.get("is_error"))
    except Exception:
        r["text"] = r["out"].strip()[:200]
    r.pop("out")
    r["fail"] = classify(r["rc"], r["text"], r["err"], is_error)
    return r


def codex(prompt: str) -> dict:
    r = run(["codex", "exec", "--json", "--skip-git-repo-check", "-c", 'sandbox_mode="read-only"',
             prompt], "codex")
    text, usage, stream_err = "", None, ""
    for line in r["out"].splitlines():
        try:
            e = json.loads(line)
        except Exception:
            continue
        item = e.get("item") or {}
        if item.get("type") == "agent_message":
            text = item.get("text", "")
        if e.get("type") == "turn.completed":
            usage = e.get("usage")
        if e.get("type") in ("error", "turn.failed"):
            stream_err += json.dumps(e)[:300]
    r.update(text=text.strip(), usage=usage)
    r.pop("out")
    r["fail"] = classify(r["rc"], r["text"], r["err"] + stream_err, bool(stream_err))
    return r


def _http(url: str, headers: dict, body: dict) -> dict:
    t0 = time.monotonic()
    headers = {"user-agent": "moeka-probe/1.0", **headers}   # Cloudflare 1010 blocks Python-urllib
    req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return {"status": resp.status, "body": json.loads(resp.read()), "hdr": dict(resp.headers),
                    "s": round(time.monotonic() - t0, 2)}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": e.read().decode()[:300], "hdr": dict(e.headers),
                "s": round(time.monotonic() - t0, 2)}
    except Exception as e:  # noqa: BLE001
        return {"status": -9 if "timed out" in str(e) else 0, "body": str(e), "hdr": {},
                "s": round(time.monotonic() - t0, 2)}


def _api(r: dict, text_of) -> dict:
    ok = r["status"] == 200
    text = text_of(r["body"]).strip() if ok else str(r["body"])[:200]
    rl = {k.lower(): v for k, v in r["hdr"].items()
          if "ratelimit" in k.lower() or k.lower() == "retry-after"}
    out = {"rc": 0 if ok else r["status"] or 1, "s": r["s"], "text": text, "err": "" if ok else text,
           "rate_headers": rl, "usage": (r["body"].get("usage") if ok else None)}
    out["fail"] = classify(out["rc"], text if not ok else "", out["err"]) if not ok else None
    if r["status"] in (401, 403):
        out["fail"] = "blocked" if "1010" in text else "auth_missing"
    if r["status"] == 429:
        out["fail"] = "rate_limited"
    return out


def anthropic(prompt: str) -> dict:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"rc": 1, "s": 0, "text": "", "err": "ANTHROPIC_API_KEY unset", "fail": "auth_missing"}
    model = os.environ.get("PROBE_ANTHROPIC_MODEL", "claude-haiku-5-5")
    r = _http("https://api.anthropic.com/v1/messages",
              {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
              {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": prompt}]})
    out = _api(r, lambda b: b["content"][0]["text"])
    out["model"] = model
    return out


def groq(prompt: str) -> dict:
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return {"rc": 1, "s": 0, "text": "", "err": "GROQ_API_KEY unset", "fail": "auth_missing"}
    model = os.environ.get("PROBE_GROQ_MODEL", "openai/gpt-oss-120b")
    r = _http("https://api.groq.com/openai/v1/chat/completions",
              {"authorization": f"Bearer {key}", "content-type": "application/json"},
              {"model": model, "max_tokens": 512, "messages": [{"role": "user", "content": prompt}]})
    out = _api(r, lambda b: b["choices"][0]["message"]["content"])
    out["model"] = model
    return out


ROUTES = {"claude": claude, "codex": codex, "anthropic": anthropic, "groq": groq}


def main() -> int:
    load_keys()
    names = [a for a in sys.argv[1:] if a in ROUTES] or list(ROUTES)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    for name in names:
        fn = ROUTES[name]
        pings = [fn(PING) for _ in range(3)]
        st = fn(STRUCT)
        try:
            struct_ok = json.loads(st["text"]).get("n") == 7
        except Exception:
            struct_ok = False
        ok = [p for p in pings if not p["fail"]]
        fails = [p["fail"] for p in pings + [st] if p["fail"]]
        if not st["fail"] and not struct_ok:
            fails.append("bad_output")
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "route": name, "ping_ok": f"{len(ok)}/3",
            "ping_s": [p["s"] for p in pings], "ping_p50_s": statistics.median(p["s"] for p in pings),
            "struct_ok": struct_ok, "struct_s": st["s"], "fail_classes": sorted(set(fails)),
            "usage_sample": ok[0].get("usage") if ok else None,
            "model": ok[0].get("model") if ok else None,
            "cost_usd_reported": ok[0].get("cost_usd_reported") if ok else None,
            "rate_headers": (ok[0].get("rate_headers") if ok else None),
            "first_error": next((p["err"][:160] for p in pings if p["fail"]), None),
        }
        with OUT.open("a") as f:
            f.write(json.dumps(row) + "\n")
        print(json.dumps({k: v for k, v in row.items() if v not in (None, [], {})}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
