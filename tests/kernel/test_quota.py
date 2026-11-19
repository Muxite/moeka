"""Owner-entered usage readings."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nanobot.kernel.quota import (
    QuotaError,
    QuotaStore,
    format_quota,
    parse_quota,
    parse_when,
    period_for,
)
from nanobot.kernel.route_gauge import Gauge
from nanobot.kernel.route_pacing import WEEK_S

NOW = datetime(2026, 11, 19, 6, 30, tzinfo=UTC)


def test_parse_reading_with_month_day_reset():
    r = parse_quota("claude week 4% resets Nov 26 2am", NOW)
    assert (r.key, r.pct) == ("claude:week", 4.0)
    assert r.resets_at == datetime(2026, 11, 26, 2, 0, tzinfo=UTC).timestamp()


def test_clock_time_is_the_next_occurrence_in_utc():
    assert parse_when("12:50am", NOW) == datetime(2026, 11, 20, 0, 50, tzinfo=UTC)
    assert parse_when("11pm", NOW) == datetime(2026, 11, 19, 23, 0, tzinfo=UTC)
    assert parse_when("2026-11-26T02:00Z", NOW) == datetime(2026, 11, 26, 2, 0, tzinfo=UTC)


@pytest.mark.parametrize("bad", ["", "claude week", "claude week abc", "claude week 140",
                                 "claude week 4 soon", "claude week 4 resets whenever"])
def test_bad_input_explains_usage(bad):
    with pytest.raises(QuotaError, match="Usage"):
        parse_quota(bad, NOW)


def test_store_roundtrip_skips_torn_lines_and_feeds_the_gauge(tmp_path):
    store = QuotaStore(tmp_path / "q.jsonl")
    store.append(parse_quota("claude week 4 resets Nov 26 2am", NOW))
    with store.path.open("a") as f:
        f.write("{torn\n")
    store.append(parse_quota("claude session 6", NOW))
    assert set(store.latest()) == {"claude:week", "claude:session"}
    gauge = Gauge(lambda *_: 0.0, {"claude:week": WEEK_S})
    store.fill(gauge)
    assert gauge.anchor("claude:week") == datetime(2026, 11, 19, 2, 0, tzinfo=UTC).timestamp()


def test_format_shows_even_pace_and_flags_a_stale_window(tmp_path):
    store = QuotaStore(tmp_path / "q.jsonl")
    store.append(parse_quota("claude week 4 resets Nov 26 2am", NOW))
    text = format_quota(store, NOW)
    assert "claude:week: 4% used" in text and "even pace is about" in text
    later = datetime(2026, 11, 27, tzinfo=UTC)
    assert "stale" in format_quota(store, later)
    assert "No usage readings" in format_quota(QuotaStore(tmp_path / "none.jsonl"), NOW)


def test_session_meter_is_five_hours_and_others_weekly():
    assert period_for("session") == 5 * 3600
    assert period_for("week") == WEEK_S == period_for("week:fable")
