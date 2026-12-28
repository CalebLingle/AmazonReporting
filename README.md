# AmazonReporting

Pulls Sellerboard reports and publishes them into a Google Sheet, replacing the
manual export-and-paste that currently maintains an agency account-management
workbook.

- [docs/RUNBOOK-FIRST-EXPORT.md](docs/RUNBOOK-FIRST-EXPORT.md) — **start here**: testing the report URL and the first real CSV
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

# 3. Confirm, then store it and run the transform over it
amzreport inspect ~/Downloads/sample.csv --report dashboard_by_day
amzreport import  ~/Downloads/sample.csv --report dashboard_by_day
amzreport rebuild --report dashboard_by_day
```

`inspect` prints every CSV header, marks each declared column `ok` or `MISS`, and
lists headers present in the file but not yet mapped.

`import` stores a hand-downloaded CSV as a snapshot. Use it rather than copying the
file in by hand: snapshots are ordered by a timestamp parsed from the filename, so a
mistyped name is either rejected or silently sorted into the wrong position. It also
parses before storing, keeping a sign-in page or an unmapped CSV out of the store
entirely. `--dry-run` parses and reports without storing. `--stamp` overrides the
timestamp, which is what a backfill needs — a one-off export covering dates that have
already rolled out of the window.

## Running

```bash
amzreport check      # validate config + environment, no network
amzreport run        # fetch → snapshot → merge → publish
amzreport rebuild    # merge → publish from stored snapshots, no fetch
amzreport health     # is anything stale or missing? exit 1 warn / 2 critical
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

## Scheduling and alerting

`.github/workflows/daily.yml` runs the sync on a cron; `health.yml` checks for
staleness twice a day. GitHub Actions over Lambda for v0: no IAM, packaging or
deploy step, and the pipeline moves to Lambda unchanged if that ever becomes
worth doing.

**The cron time is a placeholder.** It must land after Sellerboard generates the
daily file — P0 question 2 in V0-PLAN.md, still unconfirmed. Too early and every
run quietly pulls yesterday's data.

Three failure modes, detected differently because they fail differently:

| Mode | Detected by | Why it needs its own path |
|---|---|---|
| A run errored | the pipeline, in-process | Loud and easy |
| Runs are happening but a date is absent | `find_gaps` during merge | Reported with a countdown — a gap is only recoverable while it is still inside the rolling 7-day window |
| **Runs have stopped happening** | snapshot staleness | Produces no error at all, so nothing else would notice |

The third is the dangerous one, and it has a subtlety worth stating plainly:
**alerting cannot detect its own absence.** If the workflow is disabled, the cron
deleted, or Actions suspended, nothing errors and no alert is sent — data just
stops arriving. The only fix is something external that expects to hear from us:
set `AMZREPORT_HEARTBEAT_URL` to a dead man's switch (healthchecks.io, Better
Stack, anything that can time out). The pipeline pings it after a clean run, and
the external service alerts when the pings stop.

Note that `health.yml` **requires S3** — a runner's disk does not survive the
job, so with the local-disk fallback it sees no snapshots and reports "never
fetched" every time. Leave it disabled until `AMZREPORT_S3_BUCKET` is set.

Alerts are quiet when healthy, so an alert arriving always means something.

## Configuration

See `.env.example`. Report URLs are **bearer credentials** — anyone holding one can
read the account's financials. They live in the environment, never in git, and
rotate by regenerating the link in Sellerboard and updating only that value.

GitHub Actions needs these as repository **secrets** (`SELLERBOARD_URL_*`,
`GOOGLE_CREDENTIALS_JSON`, `AMZREPORT_SLACK_WEBHOOK`, `AMZREPORT_HEARTBEAT_URL`)
and **variables** (`AMZREPORT_SPREADSHEET_ID`, `AMZREPORT_S3_BUCKET`,
`AWS_ROLE_ARN`, `AWS_REGION`). Prefer OIDC role assumption over long-lived AWS
keys; the workflow is already set up for it.
