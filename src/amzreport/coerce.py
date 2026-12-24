"""Value coercion for spreadsheet-style CSV exports.

Exports from reporting tools are formatted for humans, not machines: currency
symbols, thousands separators, parenthesised negatives, trailing percent signs,
and empty strings where a zero or a null belongs. Everything here exists to turn
that back into typed values.

Two rules worth stating, because both were violated by the workbook this
project replaces:

1. Identifiers are ALWAYS strings. The source workbook stored SKUs and UPCs as
   floats and permanently lost digits (``743108000000.0``). ``coerce_str`` never
   returns a number, and strips the ``.0`` that upstream float coercion leaves
   behind.
2. Blank is None, not zero. A missing figure and a real zero are different
   facts, and conflating them silently corrupts every average computed later.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

# Stripped from money and percent values before parsing.
_CURRENCY = "$€£¥₹"
_NOISE = str.maketrans({c: None for c in _CURRENCY + ",\u00a0\u202f "})

# Tried in order when a column declares `type: date` with no `date_format`.
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%b %d, %Y",
    "%d %b %Y",
)


class CoercionError(ValueError):
    """A value could not be coerced to its declared type."""


def _blank(raw: Any) -> bool:
    return raw is None or (isinstance(raw, str) and raw.strip() in ("", "-", "--", "N/A", "n/a"))


def coerce_str(raw: Any) -> str | None:
    """Return a stripped string, never a number.

    Floats that are whole numbers lose their ``.0`` so that an identifier which
    passed through a float somewhere upstream still compares equal to the same
    identifier read as text.
    """
    if _blank(raw):
        return None
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    return str(raw).strip()


def coerce_int(raw: Any) -> int | None:
    if _blank(raw):
        return None
    text = str(raw).translate(_NOISE).strip()
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    try:
        value = int(Decimal(text))
    except (InvalidOperation, ValueError) as exc:
        raise CoercionError(f"not an integer: {raw!r}") from exc
    return -value if negative else value


def coerce_money(raw: Any) -> Decimal | None:
    """Parse a currency figure, preserving exact decimal value.

    Decimal rather than float: these are summed and reconciled against
    Sellerboard's own totals, and binary floating point does not survive that.
    """
    if _blank(raw):
        return None
    text = str(raw).translate(_NOISE).strip()
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise CoercionError(f"not a monetary value: {raw!r}") from exc
    return -value if negative else value


def coerce_percent(raw: Any) -> Decimal | None:
    """Parse a percentage, returning a FRACTION.

    ``"12.3%"`` becomes ``0.123``. Storing 12.3 instead renders as 1230% once a
    percent format is applied in the sheet, which is the classic way this breaks.
    A bare number is assumed to already be a fraction.
    """
    if _blank(raw):
        return None
    text = str(raw).strip()
    had_sign = text.endswith("%")
    value = coerce_money(text.rstrip("%"))
    if value is None:
        return None
    return value / 100 if had_sign else value


def coerce_date(raw: Any, date_format: str | None = None) -> date | None:
    if _blank(raw):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    formats = (date_format,) if date_format else _DATE_FORMATS
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise CoercionError(
        f"not a date: {raw!r}"
        + (f" (expected {date_format})" if date_format else " (no known format matched)")
    )


def coerce(raw: Any, type_name: str, *, date_format: str | None = None) -> Any:
    """Dispatch to the coercion matching a column's declared type."""
    if type_name == "str":
        return coerce_str(raw)
    if type_name == "int":
        return coerce_int(raw)
    if type_name == "money":
        return coerce_money(raw)
    if type_name == "percent":
        return coerce_percent(raw)
    if type_name == "date":
        return coerce_date(raw, date_format)
    raise CoercionError(f"unknown column type: {type_name!r}")
