"""Health assessment: is anything wrong, and how long is there to fix it.

Separated from how we notify (``alerts.py``) so the "is this broken" logic can be
tested and queried on its own.

The deadline this module exists to track: the Sellerboard report is a rolling
7-day window. A date missing from the output is recoverable only while it still
falls inside that window — once it rolls out, no schedule can retrieve it and the
only remedy is a manual one-off export. So a gap is not merely a warning, it is a
warning with a countdown, and this module reports the days remaining.

Three distinct failure modes, deliberately kept apart because they are detected
differently and mean different things:

1. FAILURE   — a run happened and errored. Loud, easy.
2. STALENESS — no recent snapshot. The run is not erroring; it is not happening.
3. GAPS      — runs are happening but a date is absent from the merged output.

Staleness is the one that matters most, because mode 2 produces no error to
notice. See ``alerts.heartbeat`` for the case where even the staleness check
stops running.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import IntEnum
from typing import Any

from .config import Report
from .storage import SnapshotStore, stamp_of

# Width of the source report's rolling window, in days. A gap older than this
# cannot be recovered by the schedule. Must match the Sellerboard automation
# ("daily for the previous 7 days") — if that setting changes, change this.
WINDOW_DAYS = 7

# A snapshot older than this means the daily run has stopped happening.
STALE_WARNING_HOURS = 30   # one missed run, allowing for schedule drift
STALE_CRITICAL_HOURS = 72  # three missed runs: under half the window remains


class Severity(IntEnum):
    OK = 0
    WARNING = 1
    CRITICAL = 2

    def __str__(self) -> str:
        return self.name


@dataclass
class Finding:
    severity: Severity
    message: str


@dataclass
class ReportHealth:
    report_id: str
    findings: list[Finding] = field(default_factory=list)
    latest_snapshot: datetime | None = None
    gaps: list[date] = field(default_factory=list)
    rows: int = 0

    @property
    def severity(self) -> Severity:
        return max((f.severity for f in self.findings), default=Severity.OK)

    @property
    def ok(self) -> bool:
        return self.severity == Severity.OK

    def summary(self) -> str:
        stamp = (
            self.latest_snapshot.strftime("%Y-%m-%d %H:%MZ")
            if self.latest_snapshot
            else "never"
        )
        lines = [f"[{self.severity}] {self.report_id}: {self.rows} rows, last fetch {stamp}"]
        lines += [f"    {f.severity}: {f.message}" for f in self.findings]
        return "\n".join(lines)


def _stamp_to_datetime(ident: str) -> datetime:
    return datetime.strptime(stamp_of(ident), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def days_until_unrecoverable(missing: date, *, today: date | None = None) -> int:
    """How many days remain to backfill a missing date before it rolls out.

    Zero or negative means it is already gone from the source window and needs a
    manual export.
    """
    today = today or datetime.now(timezone.utc).date()
    return (missing + timedelta(days=WINDOW_DAYS) - today).days


def assess(
    report: Report,
    store: SnapshotStore,
    rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    error: str | None = None,
) -> ReportHealth:
    """Assess one report's health from its snapshots and merged output."""
    now = now or datetime.now(timezone.utc)
    health = ReportHealth(report_id=report.id, rows=len(rows))

    if error:
        health.findings.append(Finding(Severity.CRITICAL, f"run failed: {error}"))

    # --- staleness -----------------------------------------------------------
    idents = store.list(report.id)
    if not idents:
        health.findings.append(
            Finding(Severity.CRITICAL, "no snapshots at all — the report has never been fetched")
        )
    else:
        health.latest_snapshot = _stamp_to_datetime(idents[-1])
        age_hours = (now - health.latest_snapshot).total_seconds() / 3600
        if age_hours >= STALE_CRITICAL_HOURS:
            hours_left = WINDOW_DAYS * 24 - age_hours
            if hours_left > 0:
                deadline = (
                    f"Under {hours_left:.0f}h before data starts being permanently lost."
                )
            else:
                # Past the window entirely: the loss has already begun, and
                # saying "-2560h remaining" would be absurd.
                lost_days = int(-hours_left // 24) + 1
                deadline = (
                    f"This is beyond the {WINDOW_DAYS}-day window: roughly {lost_days} day(s) "
                    f"of data are already unrecoverable by schedule and need a manual export."
                )
            health.findings.append(
                Finding(
                    Severity.CRITICAL,
                    f"last snapshot is {age_hours:.0f}h old — the daily run has stopped. "
                    + deadline,
                )
            )
        elif age_hours >= STALE_WARNING_HOURS:
            health.findings.append(
                Finding(Severity.WARNING, f"last snapshot is {age_hours:.0f}h old — a run was missed")
            )

    # --- gaps ----------------------------------------------------------------
    if "date" in report.column_map and rows:
        from .merge import find_gaps

        health.gaps = find_gaps(rows)
        today = now.date()
        for missing in health.gaps:
            remaining = days_until_unrecoverable(missing, today=today)
            if remaining <= 0:
                health.findings.append(
                    Finding(
                        Severity.CRITICAL,
                        f"{missing} is missing and has rolled out of the source window. "
                        f"Recoverable only by generating a one-off report in Sellerboard "
                        f"covering that date.",
                    )
                )
            elif remaining <= 2:
                health.findings.append(
                    Finding(
                        Severity.CRITICAL,
                        f"{missing} is missing — {remaining} day(s) left to backfill "
                        f"before it is permanently lost",
                    )
                )
            else:
                health.findings.append(
                    Finding(
                        Severity.WARNING,
                        f"{missing} is missing — {remaining} days left to backfill",
                    )
                )

    return health


@dataclass
class Health:
    reports: list[ReportHealth] = field(default_factory=list)

    @property
    def severity(self) -> Severity:
        return max((r.severity for r in self.reports), default=Severity.OK)

    @property
    def ok(self) -> bool:
        return self.severity == Severity.OK

    def summary(self) -> str:
        """One block per report. Used for alert bodies and the CLI."""
        return "\n".join(r.summary() for r in self.reports) or "no reports assessed"
