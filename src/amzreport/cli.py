"""Command line entry point.

    amzreport inspect <sample.csv>   print CSV headers (start here)
    amzreport check                  validate config + env, no network
    amzreport run                    fetch, merge, publish
    amzreport rebuild                merge + publish from stored snapshots only
    amzreport health                 is anything stale or missing?
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import alerts
from . import config as config_module
from . import health as health_module
from . import merge, pipeline, sheets, storage
from .parse import read_headers


def _log(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
        stream=sys.stderr,
    )


def cmd_inspect(args: argparse.Namespace) -> int:
    """Print a CSV's headers next to what the config expects.

    The first thing to run when a real export arrives: it shows exactly which
    `source` values in config/reports.yaml need changing.
    """
    data = Path(args.csv).read_bytes()
    headers = read_headers(data, encoding=args.encoding, delimiter=args.delimiter)

    print(f"{len(headers)} column(s) in {args.csv}:\n")
    for index, header in enumerate(headers, start=1):
        print(f"  {index:3}  {header!r}")

    if not args.report:
        print("\nPass --report <id> to compare against the configured mapping.")
        return 0

    try:
        report = config_module.load(args.config).get(args.report)
    except config_module.ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2

    present = set(headers)
    mapped = {c.source for c in report.columns}
    print(f"\nMapping for report {report.id!r}:\n")
    for column in report.columns:
        mark = "ok  " if column.source in present else "MISS"
        print(f"  {mark}  {column.name:<16} <- {column.source!r} ({column.type})")

    unmapped = [h for h in headers if h not in mapped]
    if unmapped:
        print("\nIn the CSV but not mapped (add to config if wanted):")
        for header in unmapped:
            print(f"        {header!r}")

    missing = [c for c in report.columns if c.source not in present]
    if missing:
        print("\nDeclared but NOT in the CSV — fix these `source` values:")
        for column in missing:
            print(f"        {column.name} expects {column.source!r}")
        return 1
    print("\nEvery declared column was found.")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Validate the registry and report on the environment. No network calls."""
    try:
        registry = config_module.load(args.config)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    print(f"registry: {args.config} — {len(registry.reports)} report(s)\n")
    problems = 0
    for report in registry.reports:
        state = "enabled" if report.enabled else "disabled"
        print(f"  {report.id} ({state})")
        print(f"    name     {report.name}")
        print(f"    key      {list(report.key)}")
        print(f"    columns  {len(report.columns)}")
        print(f"    tab      {report.sheet.tab}")
        if report.enabled:
            if os.environ.get(report.url_env, "").strip():
                print(f"    url      {report.url_env} is set")
            else:
                print(f"    url      {report.url_env} is NOT SET")
                problems += 1
        print()

    store = storage.from_env()
    writer = sheets.from_env()
    print(f"store:  {type(store).__name__}")
    print(f"writer: {type(writer).__name__}")
    if isinstance(writer, sheets.LocalCsvWriter):
        print("        (AMZREPORT_SPREADSHEET_ID unset — writing CSV locally)")

    if problems:
        print(f"\n{problems} missing URL secret(s). See .env.example.", file=sys.stderr)
        return 1
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    try:
        registry = config_module.load(args.config)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    outcome = pipeline.run(
        registry,
        storage.from_env(),
        sheets.from_env(),
        only=args.report,
        skip_fetch=args.skip_fetch,
        publish=not args.no_publish,
        strict=not args.lax,
        alert=not args.no_alert,
    )
    print("\n" + pipeline.summarise(outcome))
    print("\n" + outcome.health.summary())
    return 0 if outcome.ok else 1


def cmd_health(args: argparse.Namespace) -> int:
    """Assess health without fetching or publishing.

    Intended for a *separate*, more frequent schedule than ``run``. It detects
    the case ``run`` cannot report on: that ``run`` has stopped happening at all.
    Exits 1 on warnings and 2 on anything critical, so a cron can act on it.
    """
    try:
        registry = config_module.load(args.config)
    except config_module.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    store = storage.from_env()
    report_healths = []
    for report in registry.enabled():
        try:
            rows = merge.rebuild(report, store, strict=False).rows
        except Exception as exc:
            logging.getLogger("amzreport").warning("%s: rebuild failed: %s", report.id, exc)
            rows = []
        report_healths.append(health_module.assess(report, store, rows))

    overall = health_module.Health(report_healths)
    print(overall.summary())

    if args.alert and alerts.notify(overall, always=args.always_alert):
        print("\nalert sent", file=sys.stderr)

    if overall.severity == health_module.Severity.CRITICAL:
        return 2
    if overall.severity == health_module.Severity.WARNING:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="amzreport", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config/reports.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    inspect = sub.add_parser("inspect", help="print a sample CSV's headers")
    inspect.add_argument("csv")
    inspect.add_argument("--report", help="compare against this report's mapping")
    inspect.add_argument("--encoding", default="utf-8-sig")
    inspect.add_argument("--delimiter", default=",")
    inspect.set_defaults(func=cmd_inspect)

    check = sub.add_parser("check", help="validate config and environment")
    check.set_defaults(func=cmd_check)

    run_cmd = sub.add_parser("run", help="fetch, merge and publish")
    run_cmd.add_argument("--report", help="run only this report")
    run_cmd.add_argument("--skip-fetch", action="store_true",
                         help="rebuild from stored snapshots without fetching")
    run_cmd.add_argument("--no-publish", action="store_true", help="do everything except write output")
    run_cmd.add_argument("--lax", action="store_true",
                         help="tolerate declared columns missing from the CSV")
    run_cmd.add_argument("--no-alert", action="store_true", help="do not send alerts or heartbeat")
    run_cmd.set_defaults(func=cmd_run)

    rebuild = sub.add_parser("rebuild", help="merge and publish from stored snapshots only")
    rebuild.add_argument("--report")
    rebuild.add_argument("--no-publish", action="store_true")
    rebuild.add_argument("--lax", action="store_true")
    rebuild.add_argument("--no-alert", action="store_true")
    rebuild.set_defaults(func=cmd_run, skip_fetch=True)

    health = sub.add_parser(
        "health",
        help="assess staleness and date gaps without fetching (exit 1 warn / 2 critical)",
    )
    health.add_argument("--no-alert", dest="alert", action="store_false",
                        help="print only, send nothing")
    health.add_argument("--always-alert", action="store_true",
                        help="send even when healthy, for a scheduled digest")
    health.set_defaults(func=cmd_health, alert=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _log(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
