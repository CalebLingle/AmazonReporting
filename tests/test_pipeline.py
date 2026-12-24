"""End-to-end tests over the fixture snapshots.

The fixtures deliberately mirror what a real export looks like: currency
symbols, thousands separators, parenthesised negatives, percent signs, a
trailing total row with no key, and a blank line. They also overlap — 2026-09-03
appears in both with different figures — so the restatement rule is exercised
rather than assumed.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from amzreport import config as config_module
from amzreport import pipeline
from amzreport.merge import find_gaps, rebuild
from amzreport.parse import parse
from amzreport.sheets import LocalCsvWriter
from amzreport.storage import LocalStore

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = Path(__file__).parents[1] / "config" / "reports.yaml"


@pytest.fixture
def report():
    return config_module.load(CONFIG).get("dashboard_by_day")


@pytest.fixture
def store(tmp_path):
    """A store holding day1 then day2, in that timestamp order."""
    store = LocalStore(tmp_path / "raw")
    store.put("dashboard_by_day", "20260903T060000Z", (FIXTURES / "day1.csv").read_bytes())
    store.put("dashboard_by_day", "20260904T060000Z", (FIXTURES / "day2.csv").read_bytes())
    return store


def test_config_loads_and_validates():
    registry = config_module.load(CONFIG)
    report = registry.get("dashboard_by_day")
    assert report.key == ("date",)
    assert report.column_map["sales"].type == "money"
    # product_dashboard ships disabled, so only one report is enabled.
    assert [r.id for r in registry.enabled()] == ["dashboard_by_day"]


def test_parse_handles_export_formatting(report):
    result = parse((FIXTURES / "day1.csv").read_bytes(), report)
    assert len(result) == 3
    first = result.rows[0]
    assert first["date"] == date(2026, 9, 1)
    assert first["units"] == 127
    assert first["sales"] == Decimal("1948.66")       # "$1,948.66"
    assert first["refunds"] == Decimal("-45.10")      # "($45.10)" -> negative
    assert first["promo"] == Decimal("-12.00")        # "-$12.00"
    assert first["margin"] == Decimal("0.401")        # "40.1%" -> fraction


def test_parse_skips_total_row_and_blank_line(report):
    """A footer total has no date, so it is not data."""
    result = parse((FIXTURES / "day2.csv").read_bytes(), report)
    assert len(result) == 3
    assert any("empty key" in s for s in result.skipped)


def test_parse_rejects_renamed_column(report, tmp_path):
    """A renamed upstream header must fail loudly on the run it happens."""
    bad = (FIXTURES / "day1.csv").read_text().replace("Net profit", "Profit", 1).encode()
    with pytest.raises(Exception) as exc:
        parse(bad, report)
    assert "net_profit" in str(exc.value)
    assert "config/reports.yaml" in str(exc.value)


def test_merge_upserts_rather_than_appending(report, store):
    """Two snapshots share two dates; the result must not duplicate them."""
    result = rebuild(report, store)
    assert result.snapshots_read == 2
    assert result.rows_seen == 6        # 3 + 3 parsed across both snapshots
    assert result.rows_final == 4       # 09-01..09-04, deduplicated
    assert result.rows_superseded == 2  # 09-02 and 09-03 seen twice
    assert [r["date"] for r in result.rows] == [
        date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3), date(2026, 9, 4)
    ]


def test_newer_snapshot_wins_for_restated_day(report, store):
    """2026-09-03 was restated in day2; the later figure must survive."""
    rows = {r["date"]: r for r in rebuild(report, store).rows}
    restated = rows[date(2026, 9, 3)]
    assert restated["sales"] == Decimal("1250.50")  # not 1100.00 from day1
    assert restated["units"] == 126                 # not 110


def test_rebuild_is_idempotent(report, store):
    first = rebuild(report, store)
    second = rebuild(report, store)
    assert first.rows == second.rows


def test_find_gaps_detects_missing_dates(report, store):
    rows = rebuild(report, store).rows
    assert find_gaps(rows) == []
    without_middle = [r for r in rows if r["date"] != date(2026, 9, 2)]
    assert find_gaps(without_middle) == [date(2026, 9, 2)]


def test_pipeline_publishes_without_network_or_credentials(report, store, tmp_path):
    """skip_fetch + LocalCsvWriter exercises everything but the HTTP call."""
    writer = LocalCsvWriter(tmp_path / "out")
    outcome = pipeline.run_report(report, store, writer, skip_fetch=True)
    assert outcome.ok, outcome.error
    assert outcome.rows == 4

    written = (tmp_path / "out" / f"{report.sheet.tab}.csv").read_text().splitlines()
    assert written[0].split(",")[:3] == ["date", "units", "sales"]
    assert len(written) == 5  # header + 4 rows
    assert "1250.5" in written[3]  # the restated value reached the output


def test_failure_is_contained_and_reported(report, tmp_path):
    """A report with no snapshots and no URL fails without raising."""
    outcome = pipeline.run_report(report, LocalStore(tmp_path / "empty"), LocalCsvWriter(tmp_path))
    assert not outcome.ok
    assert outcome.error is not None
    assert report.url_env in outcome.error  # names the missing secret
