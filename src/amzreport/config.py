"""Load and validate ``config/reports.yaml``.

Validation is deliberately strict and happens before any network call, so a
mistyped column type or a missing key fails immediately rather than halfway
through a run that has already written to the sheet.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

VALID_TYPES = {"date", "int", "money", "percent", "str"}


class ConfigError(Exception):
    """The report registry is malformed."""


@dataclass(frozen=True)
class Column:
    """One canonical column and the CSV header it comes from."""

    name: str
    source: str
    type: str
    date_format: str | None = None


@dataclass(frozen=True)
class SheetTarget:
    tab: str
    order_by: tuple[str, ...] = ()
    descending: bool = False


@dataclass(frozen=True)
class Report:
    id: str
    name: str
    url_env: str
    key: tuple[str, ...]
    columns: tuple[Column, ...]
    sheet: SheetTarget
    encoding: str = "utf-8-sig"
    delimiter: str = ","
    enabled: bool = True

    @property
    def column_map(self) -> dict[str, Column]:
        return {c.name: c for c in self.columns}

    def url(self) -> str:
        """Resolve the report URL from the environment.

        The URL is a bearer credential — anyone holding it can read the
        account's financials — so it lives in the environment (or a secret
        store that populates it), never in the committed config.
        """
        url = os.environ.get(self.url_env, "").strip()
        if not url:
            raise ConfigError(
                f"report {self.id!r}: environment variable {self.url_env} is not set. "
                f"See .env.example."
            )
        return url


@dataclass(frozen=True)
class Registry:
    reports: tuple[Report, ...] = field(default_factory=tuple)

    def enabled(self) -> tuple[Report, ...]:
        return tuple(r for r in self.reports if r.enabled)

    def get(self, report_id: str) -> Report:
        for report in self.reports:
            if report.id == report_id:
                return report
        known = ", ".join(r.id for r in self.reports) or "none"
        raise ConfigError(f"unknown report {report_id!r}. Known reports: {known}")


def _parse_column(report_id: str, name: str, spec: object) -> Column:
    if not isinstance(spec, dict):
        raise ConfigError(f"{report_id}.columns.{name}: expected a mapping, got {type(spec).__name__}")
    if "source" not in spec:
        raise ConfigError(f"{report_id}.columns.{name}: missing required 'source' (the CSV header)")
    type_name = spec.get("type", "str")
    if type_name not in VALID_TYPES:
        raise ConfigError(
            f"{report_id}.columns.{name}: type {type_name!r} is not one of {sorted(VALID_TYPES)}"
        )
    if "date_format" in spec and type_name != "date":
        raise ConfigError(f"{report_id}.columns.{name}: date_format is only valid with type: date")
    return Column(
        name=name,
        source=str(spec["source"]),
        type=type_name,
        date_format=spec.get("date_format"),
    )


def _parse_report(report_id: str, spec: object) -> Report:
    if not isinstance(spec, dict):
        raise ConfigError(f"reports.{report_id}: expected a mapping")

    for required in ("url_env", "key", "columns", "sheet"):
        if required not in spec:
            raise ConfigError(f"reports.{report_id}: missing required field {required!r}")

    raw_columns = spec["columns"]
    if not isinstance(raw_columns, dict) or not raw_columns:
        raise ConfigError(f"reports.{report_id}.columns: expected a non-empty mapping")
    columns = tuple(_parse_column(report_id, n, s) for n, s in raw_columns.items())

    key = tuple(spec["key"])
    if not key:
        raise ConfigError(f"reports.{report_id}.key: must name at least one column")
    names = {c.name for c in columns}
    missing = [k for k in key if k not in names]
    if missing:
        raise ConfigError(
            f"reports.{report_id}.key: {missing} not defined in columns. "
            f"The key must be made of declared columns."
        )

    # Two canonical columns reading the same CSV header is almost always a
    # copy-paste slip, and produces silently duplicated data.
    sources: dict[str, str] = {}
    for column in columns:
        if column.source in sources:
            raise ConfigError(
                f"reports.{report_id}: columns {sources[column.source]!r} and {column.name!r} "
                f"both read CSV header {column.source!r}"
            )
        sources[column.source] = column.name

    sheet_spec = spec["sheet"]
    if not isinstance(sheet_spec, dict) or "tab" not in sheet_spec:
        raise ConfigError(f"reports.{report_id}.sheet: requires a 'tab' name")
    order_by = tuple(sheet_spec.get("order_by", ()))
    bad_order = [c for c in order_by if c not in names]
    if bad_order:
        raise ConfigError(f"reports.{report_id}.sheet.order_by: {bad_order} not defined in columns")

    return Report(
        id=report_id,
        name=str(spec.get("name", report_id)),
        url_env=str(spec["url_env"]),
        key=key,
        columns=columns,
        sheet=SheetTarget(
            tab=str(sheet_spec["tab"]),
            order_by=order_by,
            descending=bool(sheet_spec.get("descending", False)),
        ),
        encoding=str(spec.get("encoding", "utf-8-sig")),
        delimiter=str(spec.get("delimiter", ",")),
        enabled=bool(spec.get("enabled", True)),
    )


def load(path: str | Path = "config/reports.yaml") -> Registry:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"report registry not found at {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_reports = data.get("reports")
    if not isinstance(raw_reports, dict) or not raw_reports:
        raise ConfigError(f"{path}: expected a non-empty top-level 'reports' mapping")
    return Registry(tuple(_parse_report(rid, spec) for rid, spec in raw_reports.items()))
