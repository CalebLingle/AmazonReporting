# Amazon Reporting Platform — Architecture

> **Status: the Phasing section below is superseded. Read [V0-PLAN.md](V0-PLAN.md) first.**
>
> This document assumes SP-API as the first data source, with settlement reports as the opening
> vertical slice. That is no longer the plan: v0 pulls from **Sellerboard** instead and writes
> into a **Google Sheet**, which is faster to stand up and sidesteps Amazon's developer-registration
> latency. V0-PLAN.md holds the current approach and the P0–P2 task breakdown.
>
> What is still current here: the compliance analysis (PII tiers, the 10-account private-app
> ceiling), the layered data model, the dataset abstraction, and the SP-API notes — SP-API remains
> the eventual foundation, just not the starting point. Nothing is implemented yet.

## Context

`CalebLingle/AmazonReporting` is an empty repo. The goal is a simple-to-run platform that,
given API credentials for an Amazon account, pulls that account's data and builds a set of
predefined reports.

Confirmed requirements:

- **Sources**: Selling Partner API (Seller/3P) **and** Amazon Ads API.
- **Outputs**: xlsx, in-app web view, PDF, and CSV/queryable local DB — all four.
- **Runtime**: scheduled/headless is the ideal for the recurring reports (including emailing
  them), but the data must also be *viewable* in a UI. Hosting is a possibility.
- **Scope**: one seller account today, possibly agency-style multi-account later.

This document is the top-level architecture and phasing. Detail comes in later stages.

### The compliance question, resolved

Hosting is not what drives Amazon's data obligations. Two independent axes do:

| Axis | Light tier | Heavy tier |
|---|---|---|
| **Data class** | Non-PII only → *General Security Requirements* | Touches buyer PII → *Additional Security Requirements*: encryption at rest, 30-day-post-delivery retention cap, PII approval process |
| **Developer type** | Private app, self-authorized, **≤10 seller accounts** | Public app (serving other companies) → OAuth consent flow + Amazon solution-provider security assessment |

Consequences that shape this plan:

- Agency-style up to ~10 accounts is **still a private app**. Multi-account does not by itself
  trigger the security assessment.
- Every report contemplated here (financial, performance, advertising) is satisfiable with
  **zero PII**. Excluding PII is therefore nearly free and keeps us in the light tier forever.
- Hosted vs local changes attack surface, not tier. A hosted single-account app is still a
  private app under General Security Requirements.

**Decisions taken (override any of these if you disagree):**

1. **No PII, enforced in code.** The SP-API connector will have no Restricted Data Token path
   and will use only non-PII report variants. This is an architectural constraint, not a
   convention.
2. **Local-first, host-ready.** Runs on localhost with no login screen. The data model is
   multi-account from day one — cheap on a fresh schema, expensive to retrofit. Hosting later
   becomes "add auth + swap the DB", not a rewrite.
3. **Private developer app**, self-authorized, designed to stay under the 10-account ceiling.

---

## Tech stack

**Python 3.12**, managed with **uv**. Rationale: the work is fundamentally data acquisition and
transformation; Python has the strongest tooling for parsing Amazon's flat files, shaping data,
and writing formatted xlsx/PDF. One language across ingestion, transforms, scheduling, and web
avoids a second runtime.

| Concern | Choice | Why |
|---|---|---|
| Web framework | **FastAPI** + **Jinja2** + **HTMX** | Server-rendered, no JS build step, no separate frontend deploy. Interactive enough for tables/filters/progress polling. |
| Charts (web) | **Chart.js**, vendored locally | No CDN dependency; works offline and under a strict CSP if hosted. |
| App/operational DB | **SQLite** via **SQLAlchemy** + **Alembic** | Accounts, credentials, schedules, job runs. Postgres swap later is a URL change because we never use SQLite-only SQL. |
| Analytics store | **Parquet** files + **DuckDB** | Report SQL runs columnar and fast, no server process, trivially portable, fully re-derivable from raw. |
| xlsx | **xlsxwriter** | Best formatting/chart control for writing new workbooks. |
| PDF | **WeasyPrint** | HTML→PDF, so the *same* Jinja template drives the web view and the PDF. One template, three outputs. |
| Scheduling | **APScheduler** (SQLAlchemy job store) | In-process, no Redis/Celery. Sufficient for single-machine; swappable later. |
| Secrets | **cryptography** (AES-GCM), key from env or OS keyring | Credentials encrypted at rest. Never plaintext in the DB, never in git. |
| HTTP | **httpx** | Async, connection pooling, clean retry/timeout hooks. |
| Testing | **pytest** + **respx** | Mock Amazon HTTP at the transport layer; recorded fixtures for report parsers. |

Docker Compose provided for a one-command start, but `uv run` works without Docker.

---

## Architecture

The spine is a three-tier data flow. The single most important design decision is that
**fetching is decoupled from reporting** — Amazon's rate limits are severe (createReport is
0.0167 req/sec, i.e. one per minute), so we land raw bytes once and rebuild reports from local
data as many times as we like.

```
Amazon APIs ──► RAW landing ──► WAREHOUSE (parquet) ──► REPORTS ──► RENDER ──► DELIVER
                (bytes as        (canonical typed        (SQL/         (xlsx     (download,
                 received,        datasets, deduped)      Python)       pdf,      email,
                 immutable)                                             html,     folder)
                                                                        csv)
```

### Layers

**1. Credentials & accounts** (`secrets/`, `db/`)
Per-account, per-region records holding LWA client id/secret/refresh token for SP-API and Ads
separately. Encrypted at rest. An `Account` owns credentials, marketplaces, and Ads profile
ids; every warehouse row and report run is tagged with `account_id` from day one.

**2. Connectors** (`connectors/`)
- `lwa.py` — shared Login-with-Amazon token manager. Exchanges refresh token at
  `https://api.amazon.com/auth/o2/token`, caches access tokens (~1h TTL), refreshes ahead of
  expiry. Shared by SP-API and Ads, which use the same LWA mechanism with different apps/scopes.
- `ratelimit.py` — per-operation token bucket that respects the `x-amzn-RateLimit-Limit`
  response header, with exponential backoff on 429/5xx. Persisted so restarts don't burst.
- `spapi/reports.py` — the async Reports workflow: `createReport` → poll `getReport` →
  `getReportDocument` → download presigned URL → decompress GZIP → decode. **Note:** many
  Amazon flat files are ISO-8859-1/cp1252, not UTF-8; decoding is an explicit per-report-type
  setting, not a guess.
- `spapi/datakiosk.py` — GraphQL query submit → poll → document download. Data Kiosk is where
  Amazon is migrating reporting; Reports API types are deprecated as they onboard.
- `ads/` — separate app registration and LWA scopes. Region-specific hosts
  (`advertising-api.amazon.com` for NA); `/v2/profiles` only returns that region's profiles.
  v3 async reporting via `POST /reporting/reports` with the
  `application/vnd.createasyncreportrequest.v3+json` content type, headers
  `Amazon-Advertising-API-ClientId` and `Amazon-Advertising-API-Scope` (profile id).

**3. Raw landing** (`ingest/`)
Every fetched document stored byte-exact under `data/raw/{account}/{source}/{dataset}/{date}/`
plus a manifest row (source, params, fetched_at, checksum, status). Idempotent and re-runnable.
This is the insurance policy against rate limits and the audit trail for "where did this number
come from".

**4. Warehouse** (`warehouse/`)
Parsers turn raw documents into canonical typed datasets written as partitioned parquet, deduped
by natural key, tagged with account/marketplace/currency:

`orders`, `order_items`, `settlement_lines`, `fba_inventory`, `sales_traffic_by_asin`,
`ads_campaign_daily`, `ads_ad_daily`, `ads_search_terms`, `catalog_items` (ASIN/SKU dimension).

A `dataset_freshness` table records the covered date range per account+dataset so a report can
declare what it needs and the runner fetches only the gaps.

**5. Report definitions** (`reports/`)
This is the "predefined reports" layer, and it must be the easy part to extend. A report is a
declarative spec — id, title, parameter schema (date range, marketplace, granularity), required
datasets, a transform (DuckDB SQL and/or a Python function), and the renderers it supports —
registered in a registry. Adding report #7 is one new file, no framework changes.

Starter set:
- **Sales & Profitability by ASIN** — units, revenue, Amazon fees from settlements, ad spend
  attributed, contribution margin.
- **Advertising Performance** — spend, ad sales, ACOS/TACOS by campaign and by ASIN, with
  search-term detail.
- **FBA Inventory Health** — on-hand, inbound, aged/long-term-storage exposure, restock signals.
- **Settlement Reconciliation** — payout broken into sales, refunds, fees, adjustments; ties to
  the deposit figure.

**6. Render** (`render/`)
`html.py` and `pdf.py` share Jinja templates. `xlsx.py` and `csv.py` consume the same DataFrame
the transform produced. A shared style helper keeps workbooks consistent (headers, number/currency
formats, freeze panes, totals).

**7. Jobs** (`jobs/`)
A run = ensure required datasets fresh for the requested range → transform → render → deliver.
Executed by a background worker with status, progress, and logs persisted so the UI can poll and
so failures are diagnosable after the fact. APScheduler drives recurring runs.

**8. Delivery** (`delivery/`)
Pluggable: download from the UI, write to a watched folder, or email (SMTP now, SES/Postmark
later behind the same interface).

**9. Web** (`web/`)
Pages: **Accounts** (add/test credentials), **Reports** (pick + parameterize + run),
**Runs** (history, live status, download artifacts), **Data** (per-dataset freshness),
**Schedules** (recurring runs and their recipients).

---

## Repo layout

```
amazon-reporting/
├── pyproject.toml            # uv-managed
├── docker-compose.yml
├── .env.example              # never commit real values
├── src/amzreport/
│   ├── config.py
│   ├── cli.py                # check-credentials, ingest, run-report, serve
│   ├── db/                   # SQLAlchemy models + Alembic migrations
│   ├── secrets/              # encrypted credential store
│   ├── connectors/
│   │   ├── lwa.py
│   │   ├── ratelimit.py
│   │   ├── spapi/            # client, reports, datakiosk, orders, finances
│   │   └── ads/              # client, profiles, reports
│   ├── ingest/               # dataset registry, raw landing, manifest
│   ├── warehouse/            # parsers, parquet writers, duckdb session, schemas
│   ├── reports/              # registry + one module per report
│   ├── render/               # xlsx.py, pdf.py, csv.py, html.py, styles.py
│   ├── jobs/                 # runner, scheduler, run status
│   ├── delivery/             # email, filesystem
│   └── web/                  # FastAPI routes, Jinja templates, static
├── data/                     # gitignored: raw/, warehouse/, out/
└── tests/                    # + recorded API fixtures
```

---

## Phasing

> **Superseded by [V0-PLAN.md](V0-PLAN.md).** The phase order below assumes SP-API first. Phase 0
> (developer registration) is still worth starting now for its lead time, but it no longer blocks
> the first deliverable — v0 goes through Sellerboard. Phases 1–6 describe the eventual SP-API
> build, not the current next step.

**Phase 0 — Access (start immediately; human-latency, blocks everything)**
Register as a private SP-API developer in Seller Central → Apps and Services → Develop Apps.
Amazon opens a case and reviews; this takes days to weeks. Create the app, self-authorize, capture
the refresh token. Separately register the Ads API app (its own approval). Use the SP-API sandbox
while waiting. *Nothing else here is blocked by code — it's blocked by this.*

**Phase 1 — Skeleton + auth proof**
Repo, config, encrypted secret store, LWA token manager, rate limiter. Ship
`amzreport check-credentials`, which proves each configured account can mint a token and make one
trivial authenticated call against sandbox and prod. Small, but it de-risks the hardest external
dependency first.

**Phase 2 — Vertical slice**
One dataset end-to-end: settlement reports (financially authoritative and non-PII) → raw → parquet
→ one xlsx report, driven by CLI. No UI, no scheduler. This proves the entire spine including the
async report polling and the flat-file encoding handling.

**Phase 3 — Warehouse breadth**
Add orders/order_items, FBA inventory, and Data Kiosk sales & traffic. Formalize the freshness
table and gap-filling fetch logic. Add the second and third reports.

**Phase 4 — Web UI + job runner**
FastAPI app, background runner, run history, all four renderers wired up. This is where it stops
being a script and becomes the platform.

**Phase 5 — Ads connector**
Ads app auth, profile discovery, v3 async reports. Enables the blended reports (TACOS, true
per-ASIN margin) that are the real payoff of having both sources.

**Phase 6 — Scheduling + delivery**
APScheduler-driven recurring runs, email delivery, folder drops. This delivers the "scheduled and
headless" requirement.

**Phase 7 — Hosting (only if wanted)**
Add user accounts and session auth, move the operational DB to Postgres, move secrets to a managed
key store, put it behind TLS. The multi-account model from Phase 1 means no data-layer rework.

---

## Risks and constraints

- **Developer registration is the critical path.** Weeks of human review, entirely outside our
  control. Start Phase 0 before any code.
- **Rate limits are severe.** `createReport` at 0.0167 req/sec (one per minute, burst 15). The
  architecture must assume fetching is slow and precious — hence the immutable raw tier.
- **Amazon restates data.** Ads metrics fluctuate for 48–72 hours; settlements finalize on cycle.
  Every report needs an "as-of" stamp, and re-running a past period may legitimately change
  numbers. Design for it rather than treating it as a bug.
- **Data Kiosk migration.** Reports API types are being deprecated as they onboard to Data Kiosk.
  The `dataset` abstraction exists specifically so the backing source can be swapped without
  touching report definitions.
- **Encoding traps.** Flat-file reports are frequently ISO-8859-1, not UTF-8. Silent mojibake is
  the classic failure here; encoding is declared per report type.
- **Multi-marketplace** brings per-marketplace timezones and currency. Datasets carry both from
  the start even while only one marketplace is live, so FX is an addition rather than a migration.
- **The 10-authorization ceiling** on private apps is the real agency limit. Crossing it means
  public developer registration and a security assessment — worth knowing before promising an
  11th client.

Facts above on auth, rate limits, and policy tiers were checked against Amazon developer
documentation during planning; specific report type names and exact limits should be re-verified
against the live docs at implementation time, since Amazon revises them frequently.

---

## Verification

- **Phase 1**: `amzreport check-credentials` succeeds against sandbox and prod for a configured
  account; deliberately corrupt the refresh token and confirm a clear, actionable error.
- **Phase 2**: run the settlement report for a closed period and reconcile the payout total against
  the figure shown in Seller Central. Numbers must tie exactly — this is the correctness gate for
  the whole warehouse.
- **Parsers**: unit tests against recorded fixture documents, including a deliberately
  ISO-8859-1-encoded sample and a zero-row report.
- **Rate limiter**: test that a burst of createReport calls is throttled to the documented rate and
  that a simulated 429 triggers backoff rather than a crash.
- **Idempotency**: run the same ingest twice; assert no duplicate warehouse rows and no second
  fetch of an already-landed document.
- **Renderers**: golden-file tests that each report produces a valid xlsx, PDF, and CSV; open one
  of each manually and confirm formatting.
- **End-to-end**: from the UI, schedule a report for two minutes out, confirm it runs unattended,
  produces all artifacts, and emails them.
