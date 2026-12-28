# Runbook — testing the first real export

Copy-pasteable. Every command below was run against a synthetic export before being
written down.

## 0. Setup (once)

```bash
git clone https://github.com/CalebLingle/AmazonReporting.git
cd AmazonReporting
git checkout claude/amazon-report-builder-planning-hf4k41

uv venv && uv pip install -e ".[dev]"
source .venv/bin/activate     # Windows: .venv\Scripts\activate

pytest                        # 23 tests, no credentials needed — confirms the install
```

No AWS and no Google credentials are needed for any step here. Snapshots go to
`data/raw/`, output to `out/*.csv`; both are gitignored.

## 1. Test the curl

Get the report link from Sellerboard (Automation → the "Dashboard by day" report).

```bash
mkdir -p ~/sb-test && cd ~/sb-test

curl -sS -L \
  -o sample.csv \
  -w 'status=%{http_code}  type=%{content_type}  bytes=%{size_download}\n' \
  'PASTE_THE_URL_HERE'
```

Quote the URL — these links contain `&` and an unquoted one will be cut short by the
shell.

**`status=200` is not success on its own.** The failure mode to rule out is an expired
or session-bound link, which returns a *sign-in page* with HTTP 200. So check what
actually arrived:

```bash
head -c 300 sample.csv
```

- Starts with `Date,Units...` or similar → **works unauthenticated.** Go to step 2.
- Starts with `<!DOCTYPE html` or `<html` → **the link needs a login.** Stop; the pull
  model is wrong and the fallback is email → SES → S3. Tell me and I'll plan that.
- `status=403`/`401` → same conclusion.

Worth confirming the link is genuinely unauthenticated rather than riding your
browser session: `curl` sends no cookies, so a terminal that has never logged in is
already the right test. If in doubt, try it from a phone on mobile data.

> Treat the URL as a password. Anyone holding it can read the account's financials.
> Don't paste it into a commit, a ticket, or this chat — it goes in `.env` only.

## 2. Check the headers against the config

```bash
cd /path/to/AmazonReporting
amzreport inspect ~/sb-test/sample.csv --report dashboard_by_day
```

The column mappings currently in `config/reports.yaml` are **placeholder guesses**, so
expect `MISS` lines. The output pairs them with the headers actually present:

```
  ok    date             <- 'Date' (date)
  MISS  units            <- 'Units' (int)
  ...
In the CSV but not mapped (add to config if wanted):
        'Units sold'
        'Promotions'
```

## 3. Fix the mapping

Edit `config/reports.yaml` — the only file that needs changing. For each `MISS`, set
`source:` to the real header, copied exactly (including capitals, spaces, `%`, `$`):

```yaml
    units:
      source: "Units sold"      # was "Units"
      type: int
```

Re-run step 2 until it prints `Every declared column was found.`

Three things to watch:

- **A header the CSV has but the config doesn't** is ignored, not an error. If you want
  it, add it with a `type:`; if you don't, leave it.
- **`type:` matters.** `money` for currency, `percent` for `40.1%` (stored as the
  fraction `0.401`), `int` for counts, `str` for anything identifier-like. Never `int`
  or `money` for a SKU, ASIN or UPC — the source workbook stored those as floats and
  lost digits (`743108000000.0`).
- **Check the `key:`.** It must uniquely identify a row. `[date]` is right for a daily
  report; a per-ASIN report needs `[date, asin]`.

## 4. Run the transform over the real file

```bash
amzreport import  ~/sb-test/sample.csv --report dashboard_by_day
amzreport rebuild --report dashboard_by_day
cat "out/SB Dashboard by Day.csv"
```

`import` parses before storing, so an unmapped CSV or a sign-in page is rejected rather
than kept as a snapshot. Add `--dry-run` to parse and report without storing.

Check the output: dates sorted, money as plain numbers, percentages as fractions,
negatives negative, no total row, no duplicate dates.

## 5. Send me the result

Paste the **headers only** — the first line of `sample.csv` — plus whichever of these
applies:

- the `inspect` output if anything still says `MISS`
- the first few output rows if a value looks wrong
- the error if `import` or `rebuild` failed

Headers alone are not sensitive. Redact the figures.

---

## Then: wiring up the schedule

Only worth doing once step 4 is clean.

1. **Google service account** → share the target sheet with its email as Editor, then
   set `AMZREPORT_SPREADSHEET_ID` and `GOOGLE_APPLICATION_CREDENTIALS`.
2. **Confirm when Sellerboard generates the file.** The cron in
   `.github/workflows/daily.yml` is a placeholder and must land *after* that time, or
   every run silently pulls yesterday's data.
3. **Repository secrets:** `SELLERBOARD_URL_DASHBOARD_BY_DAY`,
   `GOOGLE_CREDENTIALS_JSON`, and optionally `AMZREPORT_SLACK_WEBHOOK` /
   `AMZREPORT_HEARTBEAT_URL`. Variables: `AMZREPORT_SPREADSHEET_ID`.
4. **S3**, if you want the health check to work — a runner's disk doesn't survive the
   job, so `health.yml` needs a persistent store. Leave it disabled until then.

See `README.md` for the full environment reference.
