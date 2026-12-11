# Output contract

What the Star Schema Builder hands back: the star design YAML that the build script runs, the SQL patterns for each
table, the metric layer, the build report and the knowledge drafts.

## Contents

- [Star design YAML](#star-design-yaml)
- [SQL patterns](#sql-patterns)
- [Metric layer](#metric-layer)
- [Build report](#build-report)
- [Knowledge drafts](#knowledge-drafts)

## Star design YAML

The build script (`warehouse/synapse/build_star.py` in the claims-agent repo) reads one YAML file per star and turns
each table into a CETAS plus an external table, in file order. The reference is
`warehouse/synapse/claims_star.yaml`.

```yaml
id: STAR-<AREA>-SYN                 # one star per subject area and platform
title: Gold <area> star (Synapse serverless)
version: 0.1.0                      # bump with DR-017
status: draft                       # always draft from the builder
owner: <team>
source: {engine: synapse_serverless, database: silver, schema: dbo}
target:
  engine: synapse_serverless
  endpoint: <workspace>-ondemand.sql.azuresynapse.net
  database: <area>_gold
  schema: gold
  storage: abfss://gold@<account>.dfs.core.windows.net/<area>_star
  format: parquet
  refresh: full rebuild
metrics_sql: metrics.sql            # metric layer created after the tables
conventions:
  surrogate_keys: int, ROW_NUMBER over a deterministic order ending in the business key; -1 = (Unknown)
  orphan_keys: a fact key with no matching dimension row maps to -1 and is counted in the build report
  dates: '*_date_key int yyyymmdd joins <area>_dim_date; timestamps kept on the fact for as-of KPIs'
tables:                             # dimensions first, the date dimension first of all, then facts
  - name: <area>_dim_<entity>
    role: dimension                 # or "junk dimension (...)", or fact
    grain: one row per ...
    key: <entity>_sk
    business_key: <entity>_key      # dimensions only
    source_tables: [<silver table>] # canonical silver tables read
    depends_on: [...]               # facts: the dimensions they join
    dq_flags: {flag: rule}          # facts
    note: ...                       # open questions that affect this table
    sql: |
      SELECT ...
orphan_checks:                      # fact surrogate key: silver business key column
  <role>_sk: <silver fk column>
```

Every table in the YAML must trace to a `fact` or `dimension` knowledge document with the same `gold_name`. Cite it
in a YAML comment on the table.

## SQL patterns

Write T-SQL for the platform's subset. Every column gets an explicit type (DR-015): strings take their length from
the platform's `varchar_lengths` policy (keys 64, codes 32, names 200), never a guess. The reference design does not
cast every dimension column yet; new SQL must.

**Date dimension.** Generated from the minimum and maximum over every date column of every fact being built (not
only the claim dates): from 1 January of the first year to 31 December of the year after the last. A fact date
outside the range fails the build (DR-005). A tally of digits produces the days; then one `-1` row.

```sql
WITH b AS (SELECT DATEFROMPARTS(YEAR(MIN(d)), 1, 1) AS d0, DATEFROMPARTS(YEAR(MAX(d)) + 1, 12, 31) AS d1
           FROM silver.dbo.[claim] c
           CROSS APPLY (VALUES (CAST(c.loss_date AS DATE)), (CAST(c.reported_timestamp AS DATE))) v(d)
           WHERE d IS NOT NULL),
     digit AS (SELECT n FROM (VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)) t(n)),
     tally AS (SELECT a.n + 10*b2.n + 100*c.n + 1000*d.n + 10000*e.n AS i
               FROM digit a CROSS JOIN digit b2 CROSS JOIN digit c CROSS JOIN digit d CROSS JOIN digit e),
     days AS (SELECT DATEADD(DAY, t.i, b.d0) AS dt FROM tally t CROSS JOIN b WHERE t.i <= DATEDIFF(DAY, b.d0, b.d1))
SELECT CAST(YEAR(dt) * 10000 + MONTH(dt) * 100 + DAY(dt) AS INT) AS date_key, CAST(dt AS DATE) AS full_date, ...
FROM days
UNION ALL SELECT -1, NULL, ..., '(Unknown)'
```

**Entity dimension.** Surrogate key from `ROW_NUMBER`, business key kept, labels with a fallback, then the -1 row with
the same column list and types.

```sql
SELECT CAST(ROW_NUMBER() OVER (ORDER BY policy_number, policy_key) AS INT) AS policy_sk,
       CAST(policy_key AS VARCHAR(64)) AS policy_key,
       CAST(COALESCE(policy_number, '(Unknown)') AS VARCHAR(64)) AS policy_number,
       CAST(policy_type_code AS VARCHAR(32)) AS policy_type_code,
       CAST(effective_timestamp AS DATE) AS policy_effective_date
FROM silver.dbo.[policy]
UNION ALL SELECT -1, NULL, '(Unknown)', NULL, NULL
```

**Junk dimension.** Distinct combinations of the codes with NULL replaced by `'(none)'`, a label built only from
code-list labels (or the codes when labels are missing), then the -1 row. Use one only when the combinations are
under 10 percent of the fact rows.

```sql
SELECT CAST(ROW_NUMBER() OVER (ORDER BY loss_cause_code, loss_type_code) AS INT) AS loss_profile_sk,
       CAST(loss_cause_code AS VARCHAR(32)) AS loss_cause_code, CAST(loss_type_code AS VARCHAR(32)) AS loss_type_code,
       CAST(CONCAT('cause ', loss_cause_code, ' / type ', loss_type_code) AS VARCHAR(200)) AS profile_label
FROM (SELECT DISTINCT COALESCE(loss_cause_code, '(none)') AS loss_cause_code,
                      COALESCE(loss_type_code, '(none)') AS loss_type_code FROM silver.dbo.[claim]) x
UNION ALL SELECT -1, NULL, NULL, '(Unknown)'
```

**Fact.** Read the grain source, inner join the anchor dimension, left join every other dimension and map misses to
-1, date keys as `yyyymmdd` or -1, timestamps as `DATETIME2(3)`, measures and flags cast.

```sql
SELECT dc.claim_sk,
       COALESCE(dp.policy_sk, -1) AS policy_sk,
       COALESCE(CAST(CONVERT(CHAR(8), s.reported_timestamp, 112) AS INT), -1) AS reported_date_key,
       CAST(s.reported_timestamp AS DATETIME2(3)) AS reported_date,
       CAST(1 AS INT) AS claim_count,
       CAST(DATEDIFF(DAY, s.reported_timestamp, s.closed_timestamp) AS INT) AS days_to_close,
       CAST(CASE WHEN s.closed_timestamp < s.reported_timestamp THEN 0 ELSE 1 END AS BIT) AS is_date_sequence_valid
FROM silver.dbo.[claim] s
JOIN gold.claims_dim_claim dc ON dc.claim_key = s.claim_key
LEFT JOIN gold.claims_dim_policy dp ON dp.policy_key = s.policy_key
```

For a junk dimension, join on every code column with `COALESCE(s.code, '(none)') = lp.code` and exclude the -1 row
(`lp.loss_profile_sk <> -1`), so one NULL code does not send the whole row to -1. (The built reference design still
uses plain equality; see its known limits.)

**Periodic snapshot.** Cross join the grain entity with the month ends from the date dimension, cap them at the last
data date, and keep the rows where the instance is open at that month end:

```sql
WITH last_data AS (SELECT MAX(v.d) AS d FROM silver.dbo.[claim] c
                   CROSS APPLY (VALUES (c.reported_timestamp), (c.closed_timestamp), (c.reopened_timestamp)) v(d)),
     month_ends AS (SELECT DISTINCT dd.month_end FROM gold.claims_dim_date dd CROSS JOIN last_data l
                    WHERE dd.date_key <> -1 AND dd.month_end <= CAST(l.d AS DATE))
SELECT dc.claim_sk, CAST(CONVERT(CHAR(8), m.month_end, 112) AS INT) AS month_end_date_key,
       CAST(1 AS INT) AS open_claim_count,
       CAST(DATEDIFF(DAY, s.reported_timestamp, m.month_end) AS INT) AS days_open
FROM silver.dbo.[claim] s
JOIN gold.claims_dim_claim dc ON dc.claim_key = s.claim_key
JOIN month_ends m ON s.reported_timestamp < DATEADD(DAY, 1, CAST(m.month_end AS DATETIME2(3)))
                 AND (s.closed_timestamp IS NULL OR s.closed_timestamp >= DATEADD(DAY, 1, CAST(m.month_end AS DATETIME2(3))))
```

**Transaction fact through parent tables.** When the grain table does not hold the claim key itself (a transaction
line holds only its transaction key), join up the chain in the fact SQL (line -> transaction -> claim) and profile
the worst hop: that hop decides readiness. Below 95 percent the fact is blocked and no SQL is run.

## Metric layer

Separate file (`metrics.sql`), created after the tables, objects dropped and recreated in dependency order:

1. `gold.<area>_fn_kpi_period(@period_start, @period_end)`: inline table-valued function, one column per period KPI,
   half-open range.
2. `gold.<area>_fn_kpi_as_of(@as_of)`: one column per as-of KPI, open test on timestamps.
3. `gold.<area>_mv_kpi_period`: view of month, quarter and year periods from the date dimension, cross applying both
   functions (as-of evaluated at the period end).

Each column is commented with its KPI id. A KPI whose input is missing returns NULL, never 0; an empty fact returns
NULL. The KPI files' `certified.object` and `certified.column` must point at these columns.

## Table metadata for the KPI agent

After an approved build, draft the `metrics/` file entry for each new gold table (name, role, grain, columns with
meanings), so the KPI question agent can query it. `/build-star` does this in its hand-off phase.

## Build report

Return after a build, or as the expected checks when you only design:

```yaml
star: STAR-CLAIMS-SYN 0.1.0
knowledge_commit: <git_commit>
built_at: <timestamp>
tables:
  - {name: claims_fact_claim, rows: 100, grain_unique: true, anchor_unknown_rows: 0}
orphans:                      # fact rows mapped to -1 while the silver key was set
  - {fact: claims_fact_claim, fk: insured_party_sk, rows: 100, relationship: CE-CLAIM.insured_party_key}
kpi_parity:
  - {kpi: SLD-003, periods_compared: 50, mismatches: 0}
facts_not_built:
  - {fact: FACT-EXPOSURE, reason: 'CE-CLAIM-EXPOSURE.claim_key joins 0 of 100 claims (DR-013)'}
open_questions:
  - {question: 'coverage_in_question is not in canonical silver', owner: Canonical SME, affects: [SLD-004]}
```

## Knowledge drafts

When the design adds or changes something, return the knowledge file too, so the next build retrieves it:

- New fact or dimension: a full `facts/FACT-*.yaml` or `dimensions/DIM-*.yaml` from the templates, `status: draft`,
  version `0.1.0`.
- Changed fact or dimension: the changed fields and the bumped version (MAJOR for grain, key or meaning).
- New subject area process: the `business_processes` entry and the bus matrix row in the subject area file.
- KPI coverage: the `requires` block for each KPI the new fact serves.
- A gap in silver: no file; an open question for the canonical owner.

The author runs `python scripts/kpi_index.py validate --worktree` and opens a pull request; a person approves.
