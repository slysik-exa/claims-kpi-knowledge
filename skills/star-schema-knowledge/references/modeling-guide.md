# Modelling guide

The dimensional modelling choices the builder makes, with the insurance patterns that matter for claims and the way
ACORD alignment is stated. The build rules (DR-001 to DR-017) are the binding version; this guide explains them.

## Contents

- [Choosing the fact type](#choosing-the-fact-type)
- [Grain](#grain)
- [Dimensions](#dimensions)
- [Measures and additivity](#measures-and-additivity)
- [Time: periods, as-of and snapshots](#time-periods-as-of-and-snapshots)
- [Insurance patterns](#insurance-patterns)
- [ACORD alignment](#acord-alignment)
- [Data quality and readiness](#data-quality-and-readiness)
- [Platform notes: Synapse serverless](#platform-notes-synapse-serverless)

## Choosing the fact type

| Fact type | One row per | Updated | Use for | Claims examples |
|---|---|---|---|---|
| Transaction | event or posting | never (new rows only) | things that happen | financial transaction line, note, document |
| Accumulating snapshot | instance of a process with milestones | when a milestone happens (a full rebuild recomputes it) | lifecycles with a known set of dates | claim (loss, report, close, reopen), exposure, legal matter, diary activity |
| Periodic snapshot | instance per period | once per period | state at regular points | open claims at month end, outstanding reserve at month end |
| Factless | relationship or coverage | as relationships change | who was involved, what was eligible | party role on a claim, claims in a catastrophe |

Ask: is the question about **events** (how many paid this month), **progress** (how long from report to close) or
**state** (how many open at month end)? Events -> transaction; progress -> accumulating snapshot; state -> periodic
snapshot, or as-of logic over an accumulating snapshot's timestamps when the data is small enough.

## Grain

- Write it as "one row per ..." and name the canonical entity and key that produce exactly that (`grain_source`).
- The grain key must be unique in the built fact. Test it.
- Never mix grains: claim-level counts and exposure-level amounts do not belong in one fact. Make two facts that share
  the claim dimension.
- Choose the lowest grain the source supports. Rolling up is easy later; splitting down is impossible.

## Dimensions

| Pattern | When | How |
|---|---|---|
| Conformed | The same entity is used by several facts (claim, policy, user, date) | One dimension, one surrogate key, reused everywhere |
| Role-playing | One dimension used twice on a fact (insured and claimant party; loss and report date) | Role-named foreign keys (`insured_party_sk`), one dimension |
| Junk | Several low-cardinality codes and flags on the fact source | One dimension of the distinct combinations, one key on the fact |
| Degenerate | An identifier with no attributes at the fact grain | A column on the fact, no dimension |
| Mini-dimension | Attributes that change often (risk band, status) on a big dimension | Separate small dimension keyed on the fact |
| Bridge | Many-to-many (claim to several parties, user to several groups) | Bridge table with a weighting factor or a role |
| Outrigger | A dimension that references another (user to party) | Prefer flattening the needed attributes into the dimension |

Every dimension: integer surrogate key, the business key kept, a -1 Unknown member with a stated meaning, an SCD type,
`business_name` for each attribute, a display attribute, and code labels only from the code list.

SCD types: 0 never changes (date); 1 overwrite (default); 2 history with `valid_from`, `valid_to`, `is_current`, used
when an approved KPI needs the value at the time (adjuster at month end). On a full-rebuild platform type 2 needs the
history to exist in silver; if it does not, build type 1 and record the gap.

## Measures and additivity

| Kind | Example | Aggregate |
|---|---|---|
| Additive | claim_count, paid amount in one currency | Sum over any dimension |
| Semi-additive | open claims, outstanding reserve, caseload | Sum across claims or adjusters; over time take the period-end value |
| Non-additive | days to close, closing ratio, average caseload, amounts in mixed currencies | Median or average, or compute from additive parts |

Rules of thumb:

- Store the parts (numerator, denominator), compute the ratio in the metric view.
- Store durations as integers in days and aggregate with the median when the business rule says so (BR-007).
- Store `1` as a count column on every fact so counting is a sum.
- Amounts: one stated currency per measure; keep the source currency amount as non-additive.
- A measure the source cannot support yet stays in the design with `state: blocked`, so the gap is visible.

## Time: periods, as-of and snapshots

- Period KPIs filter an event timestamp on a half-open range `[period_start, period_end)` (BR-001).
- As-of KPIs test state at a date: reported on or before as-of, and not closed by then
  (`close_date IS NULL OR close_date > as_of`) (BR-002). Use timestamps, not current-state flags.
- Monthly inventory is the as-of value at month end (BR-003); a periodic snapshot materializes it.
- Keep both the date key (for calendar slicing) and the timestamp (for as-of precision) for every milestone.

## Insurance patterns

**Claim lifecycle.** Accumulating snapshot at claim grain with loss, reported, closed and reopened milestones.
Report lag (loss to report) and days to close (report to close) are non-additive durations. Reopened claims keep
the latest reopen date only, unless silver has a history entity.

**Exposures (features).** A claim has one or more exposures, each tied to a coverage and a claimant, with its own
assignment and close dates. Exposure grain is the right grain for coverage mix and per-coverage reserving.

**Financials.** Postings are reserve changes, payments and recoveries (and expense versus indemnity by cost type).
Model a transaction fact at the line grain with signed amounts. Every formula below is a common industry default,
not this client's definition: keep `confirmed: false` on the measures until the claims finance SME confirms it, and
define which transaction statuses count (voided, pending) and how offsets and reversals apply.

- Paid = sum of payments.
- Outstanding reserve at a date = sum of reserve changes booked on or before the date (semi-additive).
- Incurred = paid + outstanding reserve, net of recoveries when the business defines it so; computed in the metric
  view, never stored.
- The sign and the bucket come from the transaction kind; if the kind's labels are missing, the fact is blocked.
- Loss development (triangles) needs a periodic snapshot by accident period and development month.

**Litigation, diaries, notes, documents.** Legal matters are accumulating snapshots (filed, trial, closed); KPIs on
them count distinct claims, not matters. Diaries are activities with a due date and completion date; overdue is an
as-of test. Notes and documents are transaction facts dated by their authoring or creation timestamp.

**Catastrophes.** A catastrophe dimension with the PCS number; claims outside any event map to -1 ("not part of a
catastrophe"), which is a meaning, not an error.

**Policy and coverage.** Conformed dimensions shared with policy and premium stars. Limits and deductibles are
attributes, not additive measures.

## ACORD alignment

The canonical model follows ACORD concepts (Claim, Policy, Party and Party Role, Location, Coverage, Claim exposure,
Financial transaction, Catastrophe). The ACORD licence is not confirmed, so:

- State fit per entity, dimension and column as `exact`, `approximate` or `missing`, from the canonical contract.
- Use ACORD-style business names for attributes when the contract gives the term.
- Never write "ACORD certified" or "ACORD compliant", and never invent an ACORD term or code value.
- A fact has no ACORD concept of its own; it inherits the concept of its grain entity.

## Data quality and readiness

- Profile before you design: rows, distinct business keys, NULLs, the join rate of every relationship.
- A required (anchor) join under 95 percent of all rows blocks the fact (DR-013). Report the relationship, the rate
  and the fix owner. A missing input for one column blocks only that column: build it as NULL with `state: blocked`.
- Optional joins below 100 percent are built with -1 and reported as orphans per foreign key.
- Keep rows that break a business rule (dates out of order) and flag them; fail the build on duplicate grain keys.
- Synthetic or sample data can make every claim closed or every code unique: read the profile `note` and say when a
  result reflects the data rather than the design.

## Platform notes: Synapse serverless

- Gold is Parquet written by CETAS plus external tables; every build is a full rebuild.
- No UPDATE, DELETE, MERGE, temp tables or table variables: use CTEs.
- Surrogate keys come from `ROW_NUMBER()` over a deterministic order ending in the business key; they change between
  builds, so nothing outside gold may store them.
- `PERCENTILE_CONT` exists only as a window function; wrap it in an aggregate.
- Brackets around keyword table names: `silver.dbo.[user]`, `silver.dbo.[group]`.
- Cast every column explicitly; Parquet inference gives wide strings and floats.
