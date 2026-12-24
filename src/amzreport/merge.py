"""Rebuild a report's canonical table from all of its raw snapshots.

This is the heart of the pipeline and the easiest place to introduce a silent
bug, so the rule is stated plainly:

    The Sellerboard report is a ROLLING 7-DAY WINDOW fetched daily. Each fetch
    returns 7 rows and overlaps the previous fetch by 6 days. Rows must be
    UPSERTED on the report's natural key. Appending produces sevenfold
    duplicates within a week and nothing visibly breaks — the sheet simply
    inflates and every total is wrong.

The overlap is useful rather than merely redundant: Amazon restates figures for
48-72 hours, so each day is re-reported seven times and the last word wins. That
is why newer snapshots take precedence over older ones for the same key.

The rebuild is STATELESS — it replays every snapshot in timestamp order on each
run. There is no incremental state to drift or corrupt, re-running is always
safe, and at seven rows a day the cost stays negligible for years. Introduce a
warehouse only when this genuinely stops scaling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import Report
from .parse import parse
from .storage import SnapshotStore, stamp_of


@dataclass
class MergeResult:
    rows: list[dict[str, Any]]
    snapshots_read: int = 0
    rows_seen: int = 0
    rows_superseded: int = 0
    skipped: list[str] = field(default_factory=list)

    @property
    def rows_final(self) -> int:
        return len(self.rows)


def key_of(row: dict[str, Any], report: Report) -> tuple:
    """The natural key of a row, as a comparable tuple."""
    return tuple(row[k] for k in report.key)


def sort_rows(rows: list[dict[str, Any]], report: Report) -> list[dict[str, Any]]:
    """Order rows for output, falling back to the natural key."""
    order = report.sheet.order_by or report.key

    def sort_key(row: dict[str, Any]) -> tuple:
        # None sorts first within a column rather than raising on mixed types.
        return tuple((row.get(c) is not None, row.get(c)) for c in order)

    return sorted(rows, key=sort_key, reverse=report.sheet.descending)


def rebuild(report: Report, store: SnapshotStore, *, strict: bool = True) -> MergeResult:
    """Replay every snapshot for a report, newest value winning per key."""
    idents = sorted(store.list(report.id), key=stamp_of)  # oldest first
    merged: dict[tuple, dict[str, Any]] = {}
    result = MergeResult(rows=[], snapshots_read=len(idents))

    for ident in idents:
        parsed = parse(store.get(ident), report, strict=strict)
        result.skipped.extend(f"{ident}: {s}" for s in parsed.skipped)
        for row in parsed.rows:
            result.rows_seen += 1
            key = key_of(row, report)
            if key in merged:
                result.rows_superseded += 1
            # Later snapshot overwrites earlier: the restatement rule.
            merged[key] = row

    result.rows = sort_rows(list(merged.values()), report)
    return result


def find_gaps(rows: list[dict[str, Any]], date_column: str = "date") -> list:
    """Missing calendar dates between the first and last row.

    A gap means a stretch where no snapshot covered that day. Because the source
    window is only 7 days wide and cannot be widened retroactively by a schedule,
    a gap older than 7 days is permanent — recoverable only via a manual one-off
    export. Surfacing these is what keeps a quiet failure from becoming quiet
    data loss.
    """
    from datetime import timedelta

    dates = sorted({r[date_column] for r in rows if r.get(date_column) is not None})
    if len(dates) < 2:
        return []
    present = set(dates)
    span = (dates[-1] - dates[0]).days
    return [dates[0] + timedelta(days=i) for i in range(span + 1) if dates[0] + timedelta(days=i) not in present]
