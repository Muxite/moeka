"""Owner-entered usage readings for percent-only routes (``/quota``).

Claude Code and Codex show usage as percentages with reset times and nothing else, so the
owner reads them off the usage page and tells moeka. A reading is ``<route> <meter> <pct>``
with an optional ``resets <when>``; for example ``claude week 4 resets Nov 26 2am``. The
gauge key is ``route:meter``. Readings append to a JSONL file; nothing here sends a request.

``when`` accepts an ISO time (``2026-11-26T02:00Z``), a clock time (next occurrence, UTC:
``12:50am``, ``00:50``) or ``Mon D time`` (``Nov 26 2am``, next occurrence, UTC).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nanobot.kernel.route_gauge import Gauge, Reading
from nanobot.kernel.route_pacing import DAY_S, WEEK_S

SESSION_S = 5 * 3600.0
USAGE = "Usage: /quota <route> <meter> <pct> [resets <when>]  e.g. /quota claude week 4 resets Nov 26 2am"
_TIME = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


class QuotaError(ValueError):
    pass


@dataclass(frozen=True)
class QuotaReading:
    key: str  # route:meter
    ts: float
    pct: float
    resets_at: float | None


def period_for(meter: str) -> float:
    """A meter named ``session`` is the 5 hour window; every other meter is weekly."""
    return SESSION_S if meter.split(":")[0] == "session" else WEEK_S


def _clock(text: str) -> tuple[int, int] | None:
    m = _TIME.match(text.strip())
    if not m:
        return None
    hour, minute, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "pm" and hour < 12:
        hour += 12
    if ap == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def parse_when(text: str, now: datetime) -> datetime:
    """Parse a reset time to an aware UTC datetime strictly after *now*."""
    text = text.strip().rstrip(".")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        pass
    parts = text.split()
    if len(parts) >= 3 and parts[0][:3].lower() in _MONTHS and parts[1].isdigit():
        hm = _clock(" ".join(parts[2:]).replace("(UTC)", "").strip())
        if hm:
            dt = now.replace(month=_MONTHS[parts[0][:3].lower()], day=int(parts[1]),
                             hour=hm[0], minute=hm[1], second=0, microsecond=0)
            return dt if dt > now else dt.replace(year=dt.year + 1)
    hm = _clock(text.replace("(UTC)", "").strip())
    if hm:
        dt = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        return dt if dt > now else dt + timedelta(days=1)
    raise QuotaError(f"cannot read the reset time {text!r}. {USAGE}")


def parse_quota(args: str, now: datetime) -> QuotaReading:
    words = args.split()
    if len(words) < 3:
        raise QuotaError(USAGE)
    route, meter, pct_text = words[0].lower(), words[1].lower(), words[2].rstrip("%")
    try:
        pct = float(pct_text)
    except ValueError:
        raise QuotaError(f"{words[2]!r} is not a percentage. {USAGE}") from None
    if not 0 <= pct <= 100:
        raise QuotaError(f"{pct:g}% is outside 0 to 100. {USAGE}")
    resets: float | None = None
    rest = words[3:]
    if rest:
        if rest[0].lower() != "resets" or len(rest) < 2:
            raise QuotaError(USAGE)
        resets = parse_when(" ".join(rest[1:]), now).timestamp()
    return QuotaReading(f"{route}:{meter}", now.timestamp(), pct, resets)


class QuotaStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, reading: QuotaReading) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row = {"key": reading.key, "ts": reading.ts, "pct": reading.pct,
               "resets_at": reading.resets_at}
        with self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")

    def load(self) -> list[QuotaReading]:
        if not self.path.is_file():
            return []
        out: list[QuotaReading] = []
        for line in self.path.read_text().splitlines():
            try:
                r = json.loads(line)
                out.append(QuotaReading(str(r["key"]), float(r["ts"]), float(r["pct"]),
                                        None if r.get("resets_at") is None else float(r["resets_at"])))
            except (ValueError, KeyError, TypeError):
                continue  # a torn or foreign line must not hide the rest
        return out

    def latest(self) -> dict[str, QuotaReading]:
        out: dict[str, QuotaReading] = {}
        for r in self.load():
            if r.key not in out or r.ts >= out[r.key].ts:
                out[r.key] = r
        return out

    def fill(self, gauge: Gauge) -> None:
        """Replay every stored reading into *gauge*."""
        for r in self.load():
            gauge.observe(r.key, r.ts, r.pct, r.resets_at)


def format_quota(store: QuotaStore, now: datetime) -> str:
    latest = store.latest()
    if not latest:
        return "No usage readings yet.\n" + USAGE
    lines = ["Usage readings (what you last told me):"]
    for key in sorted(latest):
        r = latest[key]
        meter = key.split(":", 1)[1] if ":" in key else key
        age = (now.timestamp() - r.ts) / 3600
        line = f"- {key}: {r.pct:g}% used, read {age:.1f} h ago"
        if r.resets_at is not None:
            left = r.resets_at - now.timestamp()
            period = period_for(meter)
            if left > 0:
                even = (1 - left / period) * 100
                line += f", resets in {left / DAY_S:.1f} d (even pace is about {even:.0f}%)"
            else:
                line += ", that window has reset, so this reading is stale"
        lines.append(line)
    return "\n".join(lines)


__all__ = ["QuotaError", "QuotaReading", "QuotaStore", "Reading", "format_quota",
           "parse_quota", "parse_when", "period_for"]
