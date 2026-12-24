"""Output writers: Google Sheets, and a local CSV stand-in.

The local writer exists so the whole pipeline can be exercised end to end with
no Google credentials at all — useful while the service account is still being
set up, and it is what the tests use.
"""

from __future__ import annotations

import csv
from abc import ABC, abstractmethod
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .config import Report

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


class WriteError(Exception):
    """The destination could not be written."""


def _cell(value: Any) -> Any:
    """Render one value for a spreadsheet cell.

    Decimals become floats only at this boundary — they are kept exact through
    parsing and merging, and converted once, here, because the Sheets API has no
    decimal type. Percentages stay fractions so a percent cell format renders
    them correctly.
    """
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _table(rows: list[dict[str, Any]], report: Report) -> list[list[Any]]:
    """Header row plus data, in the column order the config declares."""
    names = [c.name for c in report.columns]
    return [names] + [[_cell(row.get(n)) for n in names] for row in rows]


class Writer(ABC):
    @abstractmethod
    def write(self, report: Report, rows: list[dict[str, Any]]) -> str:
        """Replace the destination's contents. Returns a human-readable target."""


class LocalCsvWriter(Writer):
    """Write to ``out/<tab>.csv``. No credentials needed."""

    def __init__(self, root: str | Path = "out") -> None:
        self.root = Path(root)

    def write(self, report: Report, rows: list[dict[str, Any]]) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{report.sheet.tab}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerows(_table(rows, report))
        return str(path)


class GoogleSheetsWriter(Writer):
    """Replace a tab's contents in one batch call.

    One ``values.update`` per run, not one call per cell: the Sheets API allows
    roughly 60 write requests per minute per user, which a per-cell writer would
    exhaust on the first run.

    The tab is cleared and rewritten wholesale. It must therefore contain
    nothing a human edits — the hand-maintained tabs live in the same workbook
    but are never named as a destination here.
    """

    def __init__(self, spreadsheet_id: str, credentials_path: str | None = None, service: object | None = None) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.credentials_path = credentials_path
        self._service = service

    @property
    def service(self):  # pragma: no cover - requires Google credentials
        if self._service is None:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build

            if not self.credentials_path:
                raise WriteError(
                    "no service-account credentials. Set GOOGLE_APPLICATION_CREDENTIALS "
                    "to the JSON key path, and share the target sheet with that "
                    "service account's email address (P0 item 5)."
                )
            creds = service_account.Credentials.from_service_account_file(
                self.credentials_path, scopes=SCOPES
            )
            self._service = build("sheets", "v4", credentials=creds, cache_discovery=False)
        return self._service

    def _ensure_tab(self, tab: str) -> None:  # pragma: no cover
        meta = self.service.spreadsheets().get(spreadsheetId=self.spreadsheet_id).execute()
        existing = {s["properties"]["title"] for s in meta.get("sheets", [])}
        if tab not in existing:
            self.service.spreadsheets().batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
            ).execute()

    def write(self, report: Report, rows: list[dict[str, Any]]) -> str:  # pragma: no cover
        tab = report.sheet.tab
        values = _table(rows, report)
        self._ensure_tab(tab)
        # Clear first: without it, a shorter run leaves a tail of stale rows
        # from the previous, longer one.
        self.service.spreadsheets().values().clear(
            spreadsheetId=self.spreadsheet_id, range=f"'{tab}'"
        ).execute()
        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{tab}'!A1",
            valueInputOption="RAW",
            body={"values": values},
        ).execute()
        return f"{tab} ({len(rows)} rows)"


def from_env() -> Writer:
    """Google Sheets when a spreadsheet id is set, else local CSV."""
    import os

    spreadsheet_id = os.environ.get("AMZREPORT_SPREADSHEET_ID", "").strip()
    if spreadsheet_id:
        return GoogleSheetsWriter(
            spreadsheet_id, os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or None
        )
    return LocalCsvWriter(os.environ.get("AMZREPORT_OUT_ROOT", "out"))
