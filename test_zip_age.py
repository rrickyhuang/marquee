"""Export ZIP age: reading the export date, picking the ZIP, and the health notice."""
import os
import time
from datetime import date, datetime, timezone

import watchlist_checker as wc

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
LIVE = {"source": "live", "count": 1, "zip_age_days": None, "reason": ""}


def make_zip(folder, name, age_days):
    path = folder / name
    path.write_bytes(b"")
    # A minute past the day boundary, so timestamp rounding can't tip the age down a day.
    t = time.time() - age_days * 86400 - 60
    os.utime(path, (t, t))
    return str(path)


# ── export_zip_age ────────────────────────────────────────────────────────────

def test_age_comes_from_the_file_name_not_the_copy_time(tmp_path):
    # Copied today (mtime = now) but exported 21 days ago: the name wins.
    path = make_zip(tmp_path, "letterboxd-someone-2026-11-07-19-20-utc.zip", age_days=0)
    assert wc.export_zip_age(path, now=NOW) == (21, date(2026, 11, 7))


def test_same_day_export_is_zero_days_old(tmp_path):
    path = make_zip(tmp_path, "letterboxd-someone-2026-11-28-01-00-utc.zip", age_days=0)
    assert wc.export_zip_age(path, now=NOW)[0] == 0


def test_a_future_dated_name_is_clamped_to_zero(tmp_path):
    path = make_zip(tmp_path, "letterboxd-someone-2026-12-31-01-00-utc.zip", age_days=0)
    assert wc.export_zip_age(path, now=NOW)[0] == 0


def test_name_without_a_date_falls_back_to_the_modified_time(tmp_path):
    path = make_zip(tmp_path, "my-export.zip", age_days=20)
    age, exported = wc.export_zip_age(path)
    assert age == 20
    assert isinstance(exported, date)


def test_impossible_date_in_the_name_falls_back_to_the_modified_time(tmp_path):
    path = make_zip(tmp_path, "letterboxd-someone-2026-13-45-01-00-utc.zip", age_days=9)
    assert wc.export_zip_age(path)[0] == 9


# ── find_export_zip / export_zip_status ───────────────────────────────────────

def test_find_export_zip_returns_the_most_recently_modified(tmp_path, monkeypatch):
    make_zip(tmp_path, "letterboxd-someone-2026-05-25-02-55-utc.zip", age_days=190)
    newest = make_zip(tmp_path, "letterboxd-someone-2026-11-07-19-20-utc.zip", age_days=21)
    monkeypatch.setattr(wc.os.path, "dirname", lambda p: str(tmp_path))
    assert wc.find_export_zip() == newest


def test_status_reports_when_there_is_no_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(wc.os.path, "dirname", lambda p: str(tmp_path))
    assert wc.find_export_zip() is None
    assert wc.export_zip_status() == {"found": False}


def test_status_reports_age_and_export_date(tmp_path, monkeypatch):
    make_zip(tmp_path, "letterboxd-someone-2026-11-07-19-20-utc.zip", age_days=1)
    monkeypatch.setattr(wc.os.path, "dirname", lambda p: str(tmp_path))
    status = wc.export_zip_status()
    assert status["found"] and status["exported"] == date(2026, 11, 7)
    assert status["age_days"] >= 21


# ── collect_health ────────────────────────────────────────────────────────────

def fresh(age):
    return {"found": True, "age_days": age, "exported": date(2026, 11, 7)}


def test_a_young_zip_only_adds_the_footer_line():
    h = wc.collect_health({}, LIVE, "", fresh(10))
    assert h["zip_line"] == "Export ZIP: 10 day(s) old (exported 2026-11-07)"
    assert h["notices"] == [] and h["errors"] == []


def test_notice_starts_at_the_threshold_and_is_not_an_error():
    below = wc.collect_health({}, LIVE, "", fresh(wc.STALE_ZIP_NOTICE_DAYS - 1))
    at = wc.collect_health({}, LIVE, "", fresh(wc.STALE_ZIP_NOTICE_DAYS))
    assert below["notices"] == []
    assert len(at["notices"]) == 1 and "Re-export from Letterboxd" in at["notices"][0]
    assert at["errors"] == []


def test_no_zip_is_a_notice_with_its_own_footer_line():
    h = wc.collect_health({}, LIVE, "", {"found": False})
    assert h["zip_line"] == "Export ZIP: none found"
    assert len(h["notices"]) == 1 and "No Letterboxd export ZIP" in h["notices"][0]
    assert h["errors"] == []


def test_zip_sourced_watchlist_does_not_repeat_the_age():
    info = {"source": "zip", "count": 1, "zip_age_days": 40, "reason": "the live watchlist scrape failed (x)"}
    h = wc.collect_health({}, info, "", fresh(40))
    assert len(h["errors"]) == 1 and "40 day(s) old" in h["errors"][0]  # the existing fallback error
    assert h["notices"] == []                                         # no second, redundant notice


def test_zip_status_is_optional():
    h = wc.collect_health({}, LIVE, "")
    assert h["zip_line"] == "" and h["notices"] == [] and h["errors"] == []
