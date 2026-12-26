"""Tests for health assessment and alert routing.

The behaviour worth pinning down is the *countdown*: a gap is only a warning
while it can still be backfilled, and becomes critical as the 7-day window
closes. Getting that boundary wrong means either alert fatigue or silent loss.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from amzreport import config as config_module
from amzreport.alerts import Notifier, notify
from amzreport.health import (
    Health,
    Severity,
    assess,
    days_until_unrecoverable,
)
from amzreport.storage import LocalStore

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = Path(__file__).parents[1] / "config" / "reports.yaml"
NOW = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)


class Recorder(Notifier):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, Severity]] = []

    def send(self, subject: str, body: str, severity: Severity) -> None:
        self.sent.append((subject, body, severity))


@pytest.fixture
def report():
    return config_module.load(CONFIG).get("dashboard_by_day")


def _store(tmp_path, stamp: str = "20260905T060000Z") -> LocalStore:
    store = LocalStore(tmp_path / "raw")
    store.put("dashboard_by_day", stamp, (FIXTURES / "day1.csv").read_bytes())
    return store


def _rows(days: list[int]) -> list[dict]:
    return [{"date": date(2026, 9, d)} for d in days]


# --- the countdown -----------------------------------------------------------

def test_days_until_unrecoverable_counts_down():
    today = date(2026, 9, 10)
    assert days_until_unrecoverable(date(2026, 9, 9), today=today) == 6
    assert days_until_unrecoverable(date(2026, 9, 3), today=today) == 0   # rolling out
    assert days_until_unrecoverable(date(2026, 9, 1), today=today) == -2  # already gone


def test_recoverable_gap_is_a_warning(report, tmp_path):
    # 09-02 missing, today 09-05: five days of slack left.
    health = assess(report, _store(tmp_path), _rows([1, 3, 4]), now=NOW)
    assert health.severity == Severity.WARNING
    assert date(2026, 9, 2) in health.gaps
    assert "days left to backfill" in health.summary()


def test_gap_about_to_roll_out_is_critical(report, tmp_path):
    # 08-30 missing, today 09-05: 1 day left.
    rows = [{"date": date(2026, 8, 29)}, {"date": date(2026, 8, 31)}]
    health = assess(report, _store(tmp_path), rows, now=NOW)
    assert health.severity == Severity.CRITICAL
    assert any("left to backfill before it is permanently lost" in f.message for f in health.findings)


def test_gap_past_the_window_says_manual_export(report, tmp_path):
    rows = [{"date": date(2026, 8, 20)}, {"date": date(2026, 8, 22)}]
    health = assess(report, _store(tmp_path), rows, now=NOW)
    assert health.severity == Severity.CRITICAL
    assert any("one-off report in Sellerboard" in f.message for f in health.findings)


# --- staleness ---------------------------------------------------------------

def test_fresh_snapshot_with_no_gaps_is_healthy(report, tmp_path):
    health = assess(report, _store(tmp_path), _rows([1, 2, 3, 4]), now=NOW)
    assert health.ok, health.summary()


def test_one_missed_run_warns(report, tmp_path):
    stale = (NOW - timedelta(hours=40)).strftime("%Y%m%dT%H%M%SZ")
    health = assess(report, _store(tmp_path, stale), _rows([1, 2, 3, 4]), now=NOW)
    assert health.severity == Severity.WARNING
    assert "a run was missed" in health.summary()


def test_several_missed_runs_are_critical_with_a_deadline(report, tmp_path):
    stale = (NOW - timedelta(hours=96)).strftime("%Y%m%dT%H%M%SZ")
    health = assess(report, _store(tmp_path, stale), _rows([1, 2, 3, 4]), now=NOW)
    assert health.severity == Severity.CRITICAL
    assert "before data starts being permanently lost" in health.summary()


def test_long_outage_does_not_report_negative_time_remaining(report, tmp_path):
    """Past the window the deadline has passed; saying '-2560h left' is absurd."""
    stale = (NOW - timedelta(days=120)).strftime("%Y%m%dT%H%M%SZ")
    health = assess(report, _store(tmp_path, stale), _rows([1, 2, 3, 4]), now=NOW)
    assert "already unrecoverable" in health.summary()
    # No negative durations in the finding text. Checked on the messages rather
    # than the whole summary, which legitimately contains a dated timestamp.
    for finding in health.findings:
        assert not re.search(r"-\d+\s*(h|day)", finding.message), finding.message


def test_never_fetched_is_critical(report, tmp_path):
    health = assess(report, LocalStore(tmp_path / "empty"), [], now=NOW)
    assert health.severity == Severity.CRITICAL
    assert "never been fetched" in health.summary()


def test_run_error_is_recorded(report, tmp_path):
    health = assess(report, _store(tmp_path), _rows([1, 2, 3, 4]), now=NOW,
                    error="HTTPError: 500")
    assert health.severity == Severity.CRITICAL
    assert "run failed: HTTPError: 500" in health.summary()


# --- alert routing -----------------------------------------------------------

def test_no_alert_when_healthy(report, tmp_path):
    health = Health([assess(report, _store(tmp_path), _rows([1, 2, 3, 4]), now=NOW)])
    recorder = Recorder()
    assert notify(health, recorder) is False
    assert recorder.sent == []


def test_alert_when_healthy_if_forced(report, tmp_path):
    health = Health([assess(report, _store(tmp_path), _rows([1, 2, 3, 4]), now=NOW)])
    recorder = Recorder()
    assert notify(health, recorder, always=True) is True


def test_alert_severity_matches_worst_finding(report, tmp_path):
    health = Health([assess(report, LocalStore(tmp_path / "empty"), [], now=NOW)])
    recorder = Recorder()
    assert notify(health, recorder) is True
    subject, body, severity = recorder.sent[0]
    assert severity == Severity.CRITICAL
    assert "action needed" in subject
    assert "never been fetched" in body
