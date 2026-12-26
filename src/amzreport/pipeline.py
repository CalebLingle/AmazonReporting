"""Orchestration: fetch → store → rebuild → publish.

Each report is independent. One report failing does not stop the others, and the
run as a whole reports failure at the end — a partial success that exits 0 is
how a broken report goes unnoticed for a week.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .alerts import Notifier, heartbeat, notify
from .config import Registry, Report
from .fetch import fetch
from .health import Health, ReportHealth, assess
from .merge import find_gaps, rebuild
from .sheets import Writer
from .storage import SnapshotStore, new_stamp

log = logging.getLogger("amzreport")


@dataclass
class ReportOutcome:
    report_id: str
    ok: bool
    snapshot: str | None = None
    target: str | None = None
    rows: int = 0
    superseded: int = 0
    gaps: list = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    error: str | None = None
    health: ReportHealth | None = None


@dataclass
class RunOutcome:
    results: list[ReportOutcome] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results)

    @property
    def failures(self) -> list[ReportOutcome]:
        return [r for r in self.results if not r.ok]

    @property
    def health(self) -> Health:
        return Health([r.health for r in self.results if r.health is not None])


def run_report(
    report: Report,
    store: SnapshotStore,
    writer: Writer,
    *,
    skip_fetch: bool = False,
    publish: bool = True,
    strict: bool = True,
) -> ReportOutcome:
    """Run one report.

    ``skip_fetch`` rebuilds from snapshots already stored, without touching the
    network — the fast loop while iterating on column config, and the way to
    re-publish after fixing a mapping without consuming a fetch.
    """
    outcome = ReportOutcome(report_id=report.id, ok=False)
    rows: list[dict[str, Any]] = []
    try:
        if not skip_fetch:
            data = fetch(report.url())
            stamp = new_stamp()
            outcome.snapshot = store.put(report.id, stamp, data)
            log.info("%s: fetched %d bytes → %s", report.id, len(data), outcome.snapshot)
        else:
            log.info("%s: skipping fetch, rebuilding from stored snapshots", report.id)

        merged = rebuild(report, store, strict=strict)
        rows = merged.rows
        outcome.rows = merged.rows_final
        outcome.superseded = merged.rows_superseded
        outcome.skipped = merged.skipped

        if "date" in report.column_map:
            outcome.gaps = find_gaps(merged.rows)

        log.info(
            "%s: %d snapshots → %d rows (%d superseded by newer snapshots)",
            report.id,
            merged.snapshots_read,
            merged.rows_final,
            merged.rows_superseded,
        )
        if merged.skipped:
            log.warning("%s: skipped %d row(s); first: %s", report.id, len(merged.skipped), merged.skipped[0])
        if outcome.gaps:
            # Worth shouting about: a gap older than 7 days cannot be refilled
            # by the schedule, only by a manual one-off export.
            log.warning(
                "%s: %d missing date(s), earliest %s — gaps beyond 7 days need a manual export",
                report.id,
                len(outcome.gaps),
                outcome.gaps[0],
            )

        if publish:
            outcome.target = writer.write(report, merged.rows)
            log.info("%s: published to %s", report.id, outcome.target)

        outcome.ok = True
    except Exception as exc:  # one bad report must not abort the rest
        outcome.error = f"{type(exc).__name__}: {exc}"
        log.error("%s: FAILED — %s", report.id, outcome.error)

    # Assessed whether the run succeeded or not: a failed run still needs its
    # staleness and gap countdown reported, and those are what say how urgent
    # the failure is. `rows` is empty if the rebuild never got that far.
    try:
        outcome.health = assess(report, store, rows, error=outcome.error)
    except Exception as exc:
        log.warning("%s: could not assess health — %s", report.id, exc)
    return outcome


def run(
    registry: Registry,
    store: SnapshotStore,
    writer: Writer,
    *,
    only: str | None = None,
    skip_fetch: bool = False,
    publish: bool = True,
    strict: bool = True,
    alert: bool = True,
    notifier: "Notifier | None" = None,
) -> RunOutcome:
    reports = (registry.get(only),) if only else registry.enabled()
    if not reports:
        log.warning("no enabled reports in the registry")
    outcome = RunOutcome()
    for report in reports:
        outcome.results.append(
            run_report(report, store, writer, skip_fetch=skip_fetch, publish=publish, strict=strict)
        )

    if alert:
        health = outcome.health
        if notify(health, notifier):
            log.info("alert sent (%s)", health.severity)
        # Heartbeat only on a clean run. Letting it fire on failure would tell
        # the dead-man's-switch everything is fine while it is not.
        heartbeat(ok=outcome.ok and health.ok)

    return outcome


def summarise(outcome: RunOutcome) -> str:
    lines: list[str] = []
    for result in outcome.results:
        if result.ok:
            detail = f"{result.rows} rows"
            if result.target:
                detail += f" → {result.target}"
            if result.gaps:
                detail += f", {len(result.gaps)} DATE GAP(S)"
            if result.skipped:
                detail += f", {len(result.skipped)} skipped"
            lines.append(f"  ok    {result.report_id}: {detail}")
        else:
            lines.append(f"  FAIL  {result.report_id}: {result.error}")
    return "\n".join(lines)
