# AmazonReporting

Pulls Sellerboard reports and publishes them into a Google Sheet, replacing the
manual export-and-paste that currently maintains an agency account-management
workbook.

- [docs/V0-PLAN.md](docs/V0-PLAN.md) — plan of record, P0–P2
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — data model, compliance analysis (phasing superseded)
- [docs/P3-CLIENT-APP.md](docs/P3-CLIENT-APP.md) — the report-builder app, post-SP-API

## Status

Skeleton. The pipeline runs end to end against fixtures; **the column mappings in
`config/reports.yaml` are placeholder guesses** at Sellerboard's headers and must be
replaced from a real export. No Python module names a CSV column, so that is the
only file which needs to change.

## Quick start

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest                       # 10 tests, no credentials needed
```

## When the real CSV arrives

```bash
# 1. See the real headers next to what the config expects
amzreport inspect ~/Downloads/sample.csv --report dashboard_by_day

# 2. Fix the `source:` values it reports as MISS in config/reports.yaml

# 3. Confirm
amzreport inspect ~/Downloads/sample.csv --report dashboard_by_day
```

`inspect` prints every CSV header, marks each declared column `ok` or `MISS`, and
lists headers present in the file but not yet mapped.

## Running

```bash
amzreport check      # validate config + environment, no network
amzreport run        # fetch → snapshot → merge → publish
amzreport rebuild    # merge → publish from stored snapshots, no fetch
```

`rebuild` is the fast loop while iterating on column config: it re-publishes from
snapshots already on disk without consuming a fetch.

Both the store and the writer fall back to local files when their environment
variables are unset, so the whole pipeline runs with **no AWS and no Google
credentials** — snapshots land in `data/raw/`, output in `out/*.csv`.

## How it works

```
fetch URL → immutable snapshot → replay all snapshots, newest wins → publish
```

Three decisions worth knowing before changing anything, each explained in the
module that implements it:

- **Snapshots are append-only and never pruned** (`storage.py`). Fetching is the
  only irreplaceable step: the source is a rolling 7-day window, so a day missed
  for 7 consecutive runs is gone permanently.
- **Rows are upserted on a natural key, never appended** (`merge.py`). Daily
  fetches of a 7-day window overlap by 6 days; appending silently produces
  sevenfold duplicates.
- **The rebuild is stateless** — every run replays every snapshot. No incremental
  state to drift, re-running is always safe, and newer snapshots overwrite older
  ones for the same key, which is what captures Amazon's 48–72h restatements.

## Configuration

See `.env.example`. Report URLs are **bearer credentials** — anyone holding one can
read the account's financials. They live in the environment, never in git, and
rotate by regenerating the link in Sellerboard and updating only that value.
