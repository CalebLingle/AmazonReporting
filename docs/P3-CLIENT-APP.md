# P3 — Client App: Report Builder & Exporter

> Follow-on to [V0-PLAN.md](V0-PLAN.md). Assumes SP-API integration has landed (P2),
> so the data is richer and more granular than Sellerboard's exports. Nothing here is
> scheduled; this is the shape of the thing, written down while the reasoning is fresh.

## Context

V0 refreshes fixed tabs in a Google Sheet. That solves the maintenance burden but not
the underlying limitation: every report is one somebody hard-coded, and answering a new
question means someone writes new code.

P3 is a **client-facing app where a report is composed rather than built** — pick
dimensions, pick measures, filter, pivot, export. The stated requirement is "custom
ability to correlate between data types," which is the interesting part and the reason
this document exists.

## The central problem is grain, not UI

The UI is a solved pattern — field picker, filter panel, pivot table, export button. A
competent developer builds a recognisable version in a couple of weeks.

**The hard part is that naive correlation across these datasets produces confidently
wrong numbers.** Amazon's data sits at mismatched grains, and a report builder that lets
users join anything to anything will silently double-count. Four concrete cases from the
data this project already handles:

**1. Ad spend by ASIN is an allocation, not a join.** `ads_daily` is grained by
(date, campaign); `sales_by_asin` by (date, asin). A campaign targets many ASINs and an
ASIN appears in many campaigns — the relationship is many-to-many. Joining them fans out
and multiplies spend by the number of matching ASINs. "Ad spend per ASIN" requires an
explicit allocation rule (by ad-attributed sales? by impressions? evenly?), and the rule
must be a visible, named choice rather than an accident of the join.

**2. Sessions are not additive across ASINs.** Amazon reports sessions at parent-ASIN
level. Summing sessions over child ASINs counts the same session once per child. Any
builder that treats `sessions` as a plain summable measure will overstate traffic, and
the error grows with catalogue depth.

**3. Ratios must be computed after aggregation, never averaged.** ACOS is
`spend / ad_sales`. The ACOS of a month is month-spend over month-sales — *not* the mean
of thirty daily ACOS figures, which weights a £5 day equally with a £5,000 day. Same for
margin, conversion rate, and sell-through. This is the most common silent error in
hand-built spreadsheet reporting and the existing workbook is not immune to it.

**4. Inventory is a snapshot, not a flow.** Units sold accumulate over time; units in
stock do not. Summing `available` across a date range is meaningless — the correct
aggregation is last-value, or a time-weighted average for storage-cost questions.
A builder that offers SUM on a stock measure is offering a wrong answer.

None of these are edge cases. They are the first four questions a user will ask.

## The answer: a semantic layer

Don't expose tables. Expose a typed model that knows what is legal, and compile queries
from it. This is well-trodden ground — dbt's metrics layer, Cube, Malloy, LookML all
solve this shape; **adopt one rather than reinventing it** unless there is a strong
reason not to.

### Measures carry grain, additivity, and aggregation

```yaml
measures:
  sales:
    sql: sum(ordered_product_sales)
    grain: [date, asin, marketplace]
    additivity: additive

  sessions:
    sql: sum(sessions)
    grain: [date, parent_asin, marketplace]
    additivity: additive_except: [asin]     # parent-level; see case 2
    note: "Reported per parent ASIN. Cannot be summed across child ASINs."

  units_available:
    sql: sum(available)
    grain: [snapshot_date, sku, fulfillment_center]
    additivity: semi_additive                # a stock, not a flow
    time_aggregation: last                   # never sum across dates

  acos:
    type: ratio
    numerator: ad_spend
    denominator: ad_sales
    additivity: non_additive                 # computed post-aggregation only
```

The `additivity` field is what prevents cases 2–4. The query compiler reads it and
either aggregates correctly or refuses.

### Dimensions must be conformed

A dimension is only joinable if it means the same thing in both facts. `date` is
conformed. `asin` is conformed between sales and catalogue, but **not** between sales
and ads — ads attribute to the *targeted* ASIN, which may differ from the ASIN that
sold. That distinction needs modelling as two separate dimensions, not one, or every
ad-to-sales comparison is subtly wrong.

### Joins are declared, never inferred

A join graph with explicit cardinality:

```yaml
joins:
  - from: sales_by_asin
    to: catalog_items
    on: [asin, marketplace]
    cardinality: many_to_one          # safe

  - from: ads_daily
    to: sales_by_asin
    on: [date, marketplace]
    cardinality: many_to_many
    requires_allocation: true          # blocked without an explicit rule
    allocation_rules: [by_ad_sales, by_impressions, even]
```

`requires_allocation` is the mechanism behind case 1: the UI cannot produce
spend-per-ASIN until the user picks a rule, and the chosen rule is recorded in the saved
report and printed on the export.

### Invalid combinations are refused, with a reason

**This is the single most valuable feature in the product, and the one competitors get
wrong.** When a user drags `sessions` into a report grouped by child ASIN, the app must
say:

> Sessions are reported per parent ASIN. Grouping by ASIN would count each session once
> per child. Group by parent ASIN, or use *Page Views* instead.

Not a silent wrong number. Not a generic error. The specific reason, and the nearest
valid alternative. Every refusal above is derivable from the model — which is the whole
return on building the model.

## Correlation features

What "correlate between data types" should actually offer, now that the above makes it
safe:

- **Time-aligned comparison** — two measures on a shared date axis, dual-scaled.
- **Scatter at entity grain** — measure A vs B per ASIN, to surface outliers ("high
  spend, low conversion").
- **Period-over-period** — same measure, two windows, with absolute and percentage delta.
- **Lagged correlation** — and this one is Amazon-specific and genuinely useful: ad spend
  does not convert same-day. Attribution windows (7 and 14 day) mean ad-attributed sales
  are credited to *click* date, not order date, so spend and organic sales are already
  misaligned in the source. Offering an explicit lag (0–14 days) makes the relationship
  legible instead of smeared. **Label this a correlation, never a cause** — in the UI
  text, not just the docs.

## Architecture

Extends what ARCHITECTURE.md already describes rather than replacing it:

```
SP-API + Sellerboard  →  raw tier (unchanged)
                      →  warehouse: Parquet, conformed dimensions
                      →  SEMANTIC LAYER      ← new: measures, joins, additivity
                      →  query compiler      ← new: model → SQL, validation
                      →  DuckDB execution
                      →  existing render layer (xlsx / csv / pdf / web)
```

- **Query engine:** DuckDB over Parquet, consistent with the existing design. Fast enough
  for interactive use at single-account scale; revisit only if it stops being.
- **Saved reports:** a report definition is data, not code — the same declarative spec
  ARCHITECTURE.md describes, authored through the UI instead of by hand. Predefined
  reports and user-built ones become the same object, which is what makes "save this as a
  template" and scheduling fall out for free.
- **Export and scheduling:** reuse the V0 render and delivery layers. A saved report plus
  a cron is the scheduled-email feature, with no new mechanism.
- **Multi-tenant:** the account model is multi-account from V0, so this is mostly auth,
  row-level scoping, and making certain a user cannot query across clients.

## Risks

- **Scope.** A general query builder is substantially larger than every prior phase
  combined. The semantic layer alone is weeks before the first chart renders.
- **Grain modelling is ongoing, not one-off.** Each new dataset needs its additivity and
  join cardinality worked out by someone who understands the Amazon semantics. This is
  the real maintenance cost and it does not reduce over time.
- **It competes with established tools.** Sellerboard, DataDive, and Helium 10 all ship
  dashboards. The defensible wedge is not "another dashboard" — it is the agency workflow
  the source workbook already encodes (the ops tracking in group D), which none of them
  touch. Lead with that, not with charts.
- **Correlation invites misreading.** Lagged correlation especially will be read as
  causation by someone making a budget decision. Design the copy accordingly.

## Staging

1. **Semantic layer over existing V0 datasets, no UI.** Define measures and joins in YAML,
   compile to SQL, run from the CLI. Proves the model against real questions cheaply.
2. **Read-only explorer.** Field picker, pivot, chart. No saving. Validates that refusals
   are comprehensible to someone who is not you — the key usability unknown.
3. **Saved reports + export**, reusing the V0 render layer.
4. **Scheduling and delivery**, reusing V0 delivery.
5. **Multi-tenant auth**, if it becomes a product rather than an internal tool.

Stage 1 is worth doing early and independently: it is where the thinking lives, it has no
UI dependency, and it is immediately useful for answering ad-hoc questions even with no
app on top of it.
