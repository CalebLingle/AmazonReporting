"""Turn raw CSV bytes into typed rows, driven entirely by the report config.

No CSV header appears anywhere in this module — the mapping comes from
``config/reports.yaml``. That is the whole point: when the real export arrives,
only the config changes.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Any

from .coerce import CoercionError, coerce
from .config import Report


class ParseError(Exception):
    """The CSV did not match what the report config declares."""


@dataclass
class ParseResult:
    rows: list[dict[str, Any]]
    headers: list[str]
    skipped: list[str]

    def __len__(self) -> int:
        return len(self.rows)


def read_headers(data: bytes, *, encoding: str = "utf-8-sig", delimiter: str = ",") -> list[str]:
    """Return just the header row. Used by ``amzreport inspect``."""
    text = data.decode(encoding, errors="replace")
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        return next(reader)
    except StopIteration:
        raise ParseError("CSV is empty — no header row") from None


def parse(data: bytes, report: Report, *, strict: bool = True) -> ParseResult:
    """Parse raw bytes into canonical typed rows.

    With ``strict`` (the default), a declared column missing from the CSV is an
    error. That is what catches a renamed upstream header on the run it happens,
    rather than after a column has been quietly blank for a month.
    """
    text = data.decode(report.encoding, errors="replace")
    reader = csv.DictReader(io.StringIO(text), delimiter=report.delimiter)
    headers = list(reader.fieldnames or [])
    if not headers:
        raise ParseError(f"{report.id}: CSV is empty — no header row")

    present = set(headers)
    missing = [c for c in report.columns if c.source not in present]
    if missing and strict:
        raise ParseError(
            f"{report.id}: these declared columns are not in the CSV: "
            + ", ".join(f"{c.name} (expected header {c.source!r})" for c in missing)
            + f".\nHeaders actually present: {headers}"
            + "\nFix the `source` values in config/reports.yaml."
        )

    usable = [c for c in report.columns if c.source in present]
    key_columns = [c for c in usable if c.name in report.key]
    if len(key_columns) != len(report.key):
        absent = set(report.key) - {c.name for c in key_columns}
        raise ParseError(
            f"{report.id}: key column(s) {sorted(absent)} are not present in the CSV. "
            f"Rows cannot be identified without them."
        )

    rows: list[dict[str, Any]] = []
    skipped: list[str] = []

    for number, raw_row in enumerate(reader, start=2):  # row 1 is the header
        # Trailing blank lines are normal in spreadsheet exports.
        if all(_is_empty(v) for v in raw_row.values()):
            continue

        row: dict[str, Any] = {}
        failure: str | None = None

        # Key columns first. A row with no key is a footer or total line, not
        # data — and those rows often carry text like "Total" in numeric
        # columns, which would otherwise be reported as a type error and
        # obscure what the row actually is.
        for column in key_columns:
            try:
                row[column.name] = coerce(
                    raw_row.get(column.source), column.type, date_format=column.date_format
                )
            except CoercionError as exc:
                failure = f"row {number}, key column {column.name!r}: {exc}"
                break
        if failure:
            skipped.append(failure)
            continue
        if any(row.get(k) is None for k in report.key):
            skipped.append(f"row {number}: empty key ({', '.join(report.key)})")
            continue

        for column in usable:
            if column.name in row:
                continue
            try:
                row[column.name] = coerce(
                    raw_row.get(column.source), column.type, date_format=column.date_format
                )
            except CoercionError as exc:
                failure = f"row {number}, column {column.name!r}: {exc}"
                break
        if failure:
            skipped.append(failure)
            continue

        rows.append(row)

    return ParseResult(rows=rows, headers=headers, skipped=skipped)


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())
