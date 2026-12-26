# V0 Plan — Sellerboard → Google Sheet

> Current plan of record. Supersedes the Phasing section of [ARCHITECTURE.md](ARCHITECTURE.md),
> which assumed SP-API first. That document's compliance analysis, layered data model, and dataset
> abstraction all still apply. Nothing is implemented yet.

## Context

The goal is to reproduce an existing 25-sheet Google Sheet ("Account Management") that an agency
uses to run Amazon seller accounts, replacing the manual export-and-paste work that currently
keeps it up to date.

The original plan pulled from SP-API directly. Two things changed that:

1. **Sellerboard access already exists**, with a *"Dashboard by day"* report automated at
   *"daily for the previous 7 days"* and a static, regenerable download link. That covers the
   daily sales data without touching Amazon's APIs.
2. **SP-API developer registration has weeks of human-review latency** and gates everything behind
   it. Routing v0 through Sellerboard removes that from the critical path entirely.

Sellerboard also supplies two things the original workbook never had — **advertising performance**
and **profitability/fees** — while covering none of the account-health, BSR, or rating monitoring.

## The core design decision: output to a Google Sheet

The source workbook divides into four groups, and the split decides what is buildable:

| Group | Sheets | Automatable |
|---|---|---|
| **A. Raw Amazon exports** | Business Report, Inventory Health, Inventory Monitoring, Inventory Ledger, Shipment | Yes — these are verbatim report dumps |
| **B. Derived dashboards** | Account Data, Account Summary | Yes — computed from A, with a date-range parameter |
| **C. Time-series monitoring** | Account Monitoring (44 health metrics), Rating Monitoring, BSR Monitoring | Partly — see P2 |
| **D. Human workflow state** | ASIN Masterlist, Shipment-Error, Reimbursement Log, Inventory Expiration Tracker, OrganicReview Buyers, concerns log | **Never** — case IDs, appeal outcomes, task status |

Group D is roughly half the workbook's value and no API can produce it. Writing output **into a
Google Sheet** resolves this rather than working around it: automated tabs get overwritten on a
schedule, Group D tabs stay hand-edited in the same document. No migration, no retraining, and v0
doesn't have to reimplement a data-entry UI before it's useful.

**Scope v0 as "the data tabs refresh themselves," not "the sheet is rebuilt."** Group C stays
manual for now; Group D stays manual permanently, by design.

## The rolling 7-day window

"Daily for the previous 7 days" returns 7 rows per fetch, overlapping the previous fetch by 6 days.
Three consequences, in order of how easily they bite:

1. **Upsert keyed on date, never append.** Appending produces 7× duplicates within a week, and it
   fails silently — the Sheet just slowly inflates.
2. **The overlap is a feature.** Amazon restates data for 48–72 hours. Seven re-reports per day
   means restatements are captured instead of frozen at whatever the first pull saw. Keep **every**
   snapshot rather than overwriting, so "why did last Tuesday's revenue change?" stays answerable.
   Files are a few KB; retention is effectively free.
3. **Gaps are unrecoverable after 7 days.** A scheduled report cannot retroactively widen its
   window. Failure alerting is therefore load-bearing and must fire well inside 7 days. Confirm that
   a wider one-off report can be generated manually as a backfill path.

## Architecture

```
EventBridge / cron (daily, after Sellerboard generates)
  → fetch each configured report URL
  → write raw CSV to s3://…/raw/{report}/{fetched_at}.csv     ← immutable, retained
  → rebuild canonical table from ALL snapshots, latest-wins per date
  → write to Google Sheet via batchUpdate (one call, not per-cell)
```

**The rebuild is stateless** — re-derive from S3 snapshots every run. No incremental state to
corrupt, the restatement rule is trivially "latest snapshot wins," and at 7 rows/day it stays fast
for years. Add a warehouse only when the data outgrows this.

**Keep S3, defer Lambda.** S3 is the immutable raw tier from ARCHITECTURE.md and earns its place.
Lambda for one daily job on one account is more scaffolding than the problem needs — a scheduled
container or even a CI cron does the same work, and moves to Lambda unchanged when multi-client
makes event-triggering worthwhile. The binding constraint is the **Google Sheets write quota**
(~60 writes/min/user), not compute.

### Report URLs are credentials

Anyone holding a report URL can read the client's financials — it is a bearer token in a query
string. So: stored in a secret store (env var acceptable for v0), never committed, never logged,
and **rotatable as a config change with no redeploy**.

Assume several from the start. "Dashboard by day" is daily-aggregate grain and carries no per-ASIN
breakdown, so Product Dashboard and Advertising Performance follow. A small registry, not a single
`SELLERBOARD_URL`:

```yaml
reports:
  - id: dashboard_by_day
    url_secret: sellerboard/dashboard_by_day
    grain: date
    key: [date]
  - id: product_dashboard
    url_secret: sellerboard/product_dashboard
    grain: date_asin
    key: [date, asin]
```

The same shape is the multi-account path later: an agency client is more entries.

---

## P0 — before any code

Four of these five are short checks in the Sellerboard UI, not engineering.

1. **Does the report link work with no login?** `curl` it from an unauthenticated context. If it
   needs a session cookie the pull model is wrong and the fallback is email → SES → S3 (which adds
   attachment parsing, deliverability, and a ~16MB emailed-file ceiling). **Everything below depends
   on this answer.**
2. **Does Sellerboard's native "sync to spreadsheets" cover Google Sheets?** Their agency material
   mentions it. If it does, v0 for Groups A/B may need almost no code — point it at a sheet and
   build the derived tabs on top. Check before building a pipeline that isn't needed.
3. **Obtain a sample CSV** — 3–4 rows with headers, financials redacted. The transform and Sheet
   mapping cannot be written against guessed column names.
4. **Choose the target sheet** — a fresh workbook, or a copy of the existing Account Management
   workbook? Decides whether v0 writes into a known tab layout or defines its own.
5. **Google service account, with the target sheet shared to it.** Independent setup friction; can
   proceed in parallel with the above.

**Long-lead, start now regardless:** private SP-API developer registration (Seller Central → Apps
and Services → Develop Apps). It no longer blocks v0, but review takes days to weeks and it gates
all of P2. Roughly an hour to file.

## P1 — the v0 build

Built and running against fixtures; see the repo root and `README.md`. Only the column
mappings in `config/reports.yaml` are still placeholder, pending P0 item 3.

- [x] Report registry (N links) with URLs in a secret store, rotatable without redeploy
      — `config/reports.yaml` + `config.py`, resolved from env by `url_env`
- [x] Fetch → immutable raw CSV snapshot to S3, one per run, retained — `storage.py`
      (`S3Store` uses `IfNoneMatch` so a retry cannot clobber a stored snapshot)
- [x] Parse and **upsert keyed on date, latest-wins** — `merge.py`, stateless full replay
- [x] Google Sheets writer — `sheets.py` (clear-then-one-`update`; a shorter run would
      otherwise leave a stale tail)
- [x] Scheduler, plus **failure alerting inside the 7-day budget** — `.github/workflows/`,
      `health.py`, `alerts.py`. Three separate detection paths, because the three failure
      modes fail differently; see the table in `README.md`. The one that needed design
      thought: a run that *never happens* raises no error, so in-process alerting cannot
      see it — hence snapshot-staleness checks and an external dead man's switch.
- [ ] Second and third reports: Product Dashboard (per-ASIN grain), Advertising Performance
      — `product_dashboard` is defined but `enabled: false`, as a worked example of a
      two-column key at a different grain

## P2 — after v0 runs

- **Monitoring tabs (Group C):** BSR via the Catalog Items API; ratings require a third-party
  provider (not exposed by SP-API at all); account health is only partly exposed
- **SP-API direct path** behind the same dataset abstraction, so report definitions don't change
  when the backing source swaps. This also removes the third-party dependency described below.
- The dashboard / web view, as a possible product direction — designed in [P3-CLIENT-APP.md](P3-CLIENT-APP.md)
- Multi-account (private-app ceiling is 10 seller accounts)

---

## Known risks

- **Third-party dependency.** Sellerboard has no documented public API; v0 reaches it through a
  report URL that can change without notice. Acceptable for an internal tool, a real strategic
  exposure for a product — it amounts to reselling someone else's pipeline. The hedge is the
  dataset abstraction: `sales_daily` backed by Sellerboard now, SP-API later.
- **Coverage is about half the workbook.** Groups C and D are untouched by v0. Set expectations
  accordingly with whoever uses it.
- **Fetch timing.** The daily fetch must land after Sellerboard generates the file, or it pulls
  yesterday's every run. Generation time still unconfirmed.
- **Identifier precision.** The source workbook stores SKUs and UPCs as floats and has already lost
  digits (e.g. `743108000000.0`). Treat every identifier as a string throughout.

## Verification

- **P0 gate:** fetching the report URL unauthenticated returns a CSV whose header matches the sample.
- **Idempotency:** run the pipeline twice in succession; the Sheet must be byte-identical and no
  date may appear twice.
- **Restatement:** take two snapshots spanning a restated day; confirm the Sheet shows the later
  value and both snapshots survive in S3.
- **Reconciliation:** for one closed period, the Sheet's revenue and units must match what
  Sellerboard's UI reports for the same range. This is the correctness gate.
- **Failure path:** block the fetch (bad URL) and confirm an alert fires rather than the run failing
  silently — the 7-day budget makes silent failure the most expensive bug in the system.
