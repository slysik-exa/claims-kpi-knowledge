# Knowledge contract

The fields of every star-building document, their allowed values and what the validator
(`scripts/kpi_index.py validate`) checks. Templates for new files are in `assets/templates/`.

## Contents

- [Common fields](#common-fields)
- [subject_area](#subject_area)
- [canonical_entity](#canonical_entity)
- [code_list](#code_list)
- [dimension](#dimension)
- [fact](#fact) and [measure](#measure)
- [metric_view](#metric_view)
- [build_rule](#build_rule)
- [platform](#platform)
- [reference_design](#reference_design)
- [kpi requires (kpi_requirement)](#kpi-requires-kpi_requirement)
- [Index document fields](#index-document-fields)
- [Reference syntax](#reference-syntax)

## Common fields

Every file has `id`, `title`, `version` and `status`. Star-building files also need `owner`, and those tied to a
subject area (subject areas, canonical entities, code lists, dimensions, facts, metric views) need `subject_area`.
The validator rejects a file without them, reports malformed shapes (a string where a mapping is expected) as
errors, and lists columns kept in gold on an open PII decision as warnings.

| Field | Value |
|---|---|
| `id` | Unique across the repo. Prefix by type: `SA-`, `CE-`, `CL-`, `DIM-`, `FACT-`, `MV-`, `DR-`, `PLATFORM-`, `RD-`, `SLD-`, `BR-` |
| `title` | Human title |
| `version` | `MAJOR.MINOR.PATCH`. MAJOR when a grain, key or meaning changes; MINOR when something is added; PATCH for wording [DR-017] |
| `status` | `draft`, `approved` or `retired`. Only a reviewed pull request sets `approved` |
| `owner` | The role that approves changes (named person or team when known) |
| `subject_area` | For example `claims`; ties the file to `SA-<AREA>` |

## subject_area

Folder `subject_areas/`. The map the builder reads first.

| Field | Required | Meaning |
|---|---|---|
| `subject_area` | yes | Short name, also the gold prefix stem (`claims` -> `claims_`) |
| `business_processes` | yes | List of `{process, fact, fact_type, readiness}`. `readiness` must equal the fact file's `readiness.state` |
| `bus_matrix` | yes | `FACT-ID: {DIM-ID: x or role names}`. Each row must list exactly the dimensions in the fact file |
| `canonical_entities`, `code_lists` | no | Ids that must exist |
| `conformed_dimensions`, `local_dimensions` | no | Shared across facts, or private to one fact (junk dimensions) |
| `metric_views`, `kpis`, `build_rules` | no | Ids that must exist |
| `platform`, `reference_design` | no | Ids that must exist |
| `approvals` | no | `{role, approves}`: who approves which kind of document |
| `profile_note` | no | Where the join rates come from (synthetic or production data) |
| `uncontracted_entities` | no | `{entity, scope}`: silver tables with no contract yet; no fact may be designed on them |
| `open_questions` | no | Text |

Validator: every id exists; every fact of the subject area is listed in `business_processes` and has a bus matrix
row; readiness and bus matrix agree with the fact files.

## canonical_entity

Folder `canonical/`, one file per canonical silver table, id `CE-<TABLE>` (underscores become hyphens).

| Field | Required | Meaning |
|---|---|---|
| `entity` | yes | Silver table name, for example `claim` |
| `silver_table` | yes | Fully qualified, for example `silver.dbo.claim` |
| `grain` | yes | One row per what |
| `business_key` | yes | Column that identifies a row; must be a column |
| `description` | no | What the entity is, in business words |
| `acord` | yes | `{concept, fit, basis, reviewed, reviewed_by, note}`; `fit` is `exact`, `approximate` or `missing`; `exact` needs `reviewed_by` |
| `profile` | no | `{profiled_at, rows, business_key_distinct, note}` from profiling |
| `columns` | yes | List, see below |
| `relationships` | no | List, see below |

Column fields:

| Field | Required | Values |
|---|---|---|
| `name` | yes | Silver column name, unique in the entity |
| `type` | yes | Silver type (`varchar`, `datetime2`, `decimal`, `bit`...) |
| `meaning` | yes | Business meaning; this is what the builder relies on |
| `role` | yes | `business_key`, `foreign_key`, `source_id`, `attribute`, `code`, `flag`, `date`, `measure_source`, `free_text`, `audit` |
| `classification` | yes | `public`, `internal`, `sensitive`, `pii` |
| `null_means` | no | What a NULL means, for example `claim still open (BR-002)` |
| `code_list` | for codes | `CL-<FILE>.<list>`; must exist |
| `acord` | no | `{term, fit, basis, reviewed}` |
| `gold` | no | `{use, target, reason}`; `use` is `dimension_attribute`, `foreign_key`, `fact_date`, `measure`, `degenerate`, `candidate`, `exclude`; a business key is never a `foreign_key` |
| `pii_decision` | if a `pii` or `sensitive` column reaches gold | `{status: open, approved or rejected, keep_in_gold, decision, approved_by}`; `approved` needs `approved_by`; `rejected` may not reach gold [DR-009] |

Relationship fields: `column` (must be a column), `references` (`CE-X.column`, or `silver.dbo.t.c` for an entity with
no contract yet), `cardinality` (`many_to_one`), `optional` (true when NULL is allowed), `profile` `{matched, set}`
(rows whose key is set and rows that find a match), `issue` (text when the match is incomplete).

Validator: business key is a column; column names unique; enums; code lists exist; `CE-X.col` references exist;
a `pii` or `sensitive` column with a gold use other than `exclude` or `candidate` has a valid `pii_decision`.

## code_list

Folder `code_lists/`, one file per subject area (`CL-CLAIMS`), one index document per list.

| Field | Meaning |
|---|---|
| `labels_source` | Where labels must come from (source typelists) |
| `rule` | Never invent a label [DR-010, BR-009] |
| `lists[].name` | List name; referenced as `CL-CLAIMS.<name>` |
| `lists[].used_by` | `CE-X.column` that use it |
| `lists[].labels_status` | `missing`, `partial` or `complete` (validated) |
| `lists[].acord_code_list` | ACORD code list name when mapped, else null |
| `lists[].values` | `{code, label, acord_code, active}` once known |

## dimension

Folder `dimensions/`, id `DIM-<NAME>`.

| Field | Required | Meaning |
|---|---|---|
| `gold_name` | yes | `<area>_dim_<name>` |
| `grain` | yes | One row per what |
| `business_key` | yes | Column, or list of columns for a junk dimension |
| `surrogate_key` | yes | `<name>_sk` (INT), `date_key` for dates |
| `scd_type` | yes | `0`, `1` or `2`; with `scd_reason` when relevant [DR-011] |
| `unknown_member` | yes | `{key: -1, label_column, label, meaning}`; key must be -1 [DR-004] |
| `acord` | yes | As for canonical entities |
| `attributes` | yes | `{name, source, type, business_name, display, code_list, classification, pii_decision, note}`; `source` is `CE-X.column`, an expression naming them, or `derived`; `type` required |
| `build_state` | no | `built` or `planned` |
| `dimension_type` | no | `junk` for code combinations |
| `conformed` | no | true when shared across facts |
| `source_entities` | no | `CE-` ids |
| `roles` | no | `{role, fact_column, source, note}` for role-playing use |
| `hierarchies` | no | `{name, levels}` |
| `excluded` | no | `{columns, reason}` |
| `candidate_attributes` | no | Columns worth adding later |
| `data_quality` | no | Text from the profile |
| `rules` | no | `DR-` ids |

## fact

Folder `facts/`, id `FACT-<PROCESS>`.

| Field | Required | Meaning |
|---|---|---|
| `gold_name` | yes | `<area>_fact_<process>` |
| `business_process` | no | The process measured |
| `fact_type` | yes | `transaction`, `periodic_snapshot`, `accumulating_snapshot`, `factless` |
| `grain` | yes | One sentence |
| `grain_source` | yes | `{entity: CE-X, key: column}` (plus `calendar` for snapshots) |
| `readiness` | yes | `{state: built, ready or blocked, checked_at, blockers, caveats, reference_design}`; `blocked` needs `blockers` |
| `milestones` | no | `{name, source, timestamp_column, date_key, null_means}`; every `date_key` needs a DIM-DATE role on the fact; `source: missing` marks a planned milestone that is not a column |
| `dimensions` | yes | `{dimension, role, fk, source, join, required, profile, profile_note, state}`; `join` is `inner` or `left_unknown`; `required` joins are `inner`; `profile` is `matched/set` of the worst hop; a dimension used twice needs a role on each use; `state: blocked` when the source is missing |
| `degenerate_dimensions` | no | `{name, source}` |
| `measures` | yes | See [measure](#measure) |
| `metric_view_measures` | no | Measures defined only in the metric view (incurred) |
| `derived_columns` | no | `{name, type, expression, meaning, source, state}`; `state: blocked` for a column built as NULL because its input is missing |
| `dq_flags` | no | `{name, rule, action}` [DR-014] |
| `as_of_logic` | no | How point-in-time KPIs use the timestamps |
| `excluded` | no | `{columns, reason}` |
| `acceptance` | no | `{check, expect}`: row_count, unique_key, anchor, orphans, reconcile, kpi_parity |
| `unlocks_kpis` | no | KPI ids whose `requires.fact` is this fact |
| `alternative_for_kpis` | no | KPIs this fact can also answer (a snapshot of an as-of KPI) |
| `unlocks_kpis_planned` | no | KPI ids or names not yet in the repo |
| `known_gaps` | no | Missing semantics the SME must supply (status filters, offsets) |
| `open_questions` | no | Text |

Validator: enums; grain source exists; a blocked fact lists blockers; dimensions exist; no foreign key used twice;
`CE-X.col` references exist; a `required: true` join whose profile is under 95 percent forces `blocked` [DR-013].

## measure

Inside a fact's `measures`; published as its own `measure` document (`ref_id` `FACT-X.name`).

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | Column name on the fact, unique in the fact |
| `expression` | yes | How it is computed from silver |
| `additivity` | yes | `additive`, `semi_additive`, `non_additive` |
| `type` | yes | Gold type from the platform type map [DR-015] |
| `non_additive_over` | for semi-additive | Dimensions it must not be summed over (usually `DIM-DATE`) |
| `aggregate_with` | for non-additive | Median, average, last value... |
| `source_columns` | no | `CE-X.column` list (lineage) |
| `unit` | no | count, days, reporting currency... |
| `null_means`, `sign`, `state`, `description` | no | Extra meaning; `state: blocked` when an input is missing |
| `confirmed` | no | `false` when the formula still needs the business SME (all financial measures today) |

## metric_view

Folder `metric_views/`, id `MV-<NAME>`.

| Field | Required | Meaning |
|---|---|---|
| `gold_name` | yes | Schema-qualified view name |
| `facts` | yes | `FACT-` ids it reads |
| `measures` | yes | `{name, kpi, kind (period or as_of), expression, unit, additivity, null_rule}` |
| `object_type`, `sql_source` | no | View or function, and the SQL file |
| `time` | no | Period columns, period rule, as-of column and rule |
| `depends_on` | no | Functions and their parameters |
| `empty_rule` | no | NULL, never 0, when the fact is empty |
| `acceptance`, `open_questions` | no | |

## build_rule

Folder `build_rules/`, id `DR-NNN`. Fields: `severity` (`must` or `should`), `applies_to`, `rule`, `check`,
`rationale`, `keywords`. The current rules:

| Id | Rule |
|---|---|
| DR-001 | Grain first; one business process per fact |
| DR-002 | Canonical silver only, through its contract; never write to it |
| DR-003 | Integer surrogate keys; business key kept; never store surrogate keys outside gold |
| DR-004 | -1 Unknown member in every dimension; no NULL foreign keys |
| DR-005 | Date keys for slicing, timestamps for as-of logic |
| DR-006 | Naming conventions and stated ACORD fit |
| DR-007 | Reuse conformed dimensions from the bus matrix |
| DR-008 | Declare additivity and aggregation for every measure; no stored ratios |
| DR-009 | Personal and sensitive data stays out of gold unless approved |
| DR-010 | Codes to dimensions with labels from the code list; never invent labels |
| DR-011 | Declare the SCD type per dimension |
| DR-012 | Transaction identifiers stay on the fact as degenerate dimensions |
| DR-013 | Block a fact when a required join is under 95 percent; report every orphan |
| DR-014 | Keep suspect rows and flag them |
| DR-015 | Explicit types and casts for every column |
| DR-016 | The star covers every approved KPI and matches its reference SQL |
| DR-017 | Drafts until a person approves; versions follow meaning |

## platform

Folder `platforms/`, id `PLATFORM-<ENGINE>`. Fields: `engine`, `endpoint`, `source` and `target` (database, schema,
format, location), `build_pattern`, `capabilities`, `constraints` (required, not empty), `sql_dialect`, `type_map`,
`auth`, `builder`, `rules`, and `varchar_lengths`: the length policy for strings, since silver strings carry no
length.

## reference_design

Folder `reference_designs/`, id `RD-<NAME>`. Fields: `platform`, `repository`, `design_file`, `metrics_file`,
`builder`, `facts`, `dimensions`, `metric_views`, `patterns_to_copy`, `known_limits`.

## kpi requires (kpi_requirement)

An optional block in each KPI file (`kpis/SLD-NNN_*.yaml`), required before a KPI can be approved [DR-016]. Published
to the star index as a `kpi_requirement` document.

```yaml
requires:
  fact: FACT-CLAIM                       # must exist
  measures: []                           # measures of that fact the SQL uses
  dimensions: [DIM-USER]                 # dimensions it depends on, joined by that fact
  date_roles: [reported, close]          # DIM-DATE roles on that fact that date the KPI
  columns: [reported_date, close_date, assigned_user_sk]  # every fact column sql_reference reads
  metric_view: MV-CLAIMS-KPI-PERIOD      # must read the fact and hold certified.column
  note: 'known limits, for example the adjuster is today''s, not the one at the as-of date'
```

The validator checks that every fact column `sql_reference` reads is listed, and that an approved KPI depends on no
blocked fact and no blocked column.

## Index document fields

What a retrieval returns for every document (both indexes share one schema).

| Field | Use |
|---|---|
| `id` | Index key, for example `fact-FACT-CLAIM`, `measure-FACT-CLAIM-days_to_close` |
| `doc_type` | Filter on it (see the SKILL.md table) |
| `ref_id` | The knowledge id (`FACT-CLAIM`, `FACT-CLAIM.days_to_close`, `CL-CLAIMS.loss_cause`); exact lookups use it |
| `title` | Title |
| `content` | Summary sentence, then `Specification (YAML):` and the full YAML of the document |
| `synonyms` | Column, attribute and measure names, gold names, rule keywords (keyword search hits) |
| `sql_reference`, `kind`, `unit` | Set on KPI and KPI requirement documents, and `unit` on measures |
| `version`, `status` | Prefer `approved`, then the higher version |
| `subject_area` | Filter on it (`claims`); empty for documents that apply to every subject area |
| `source_path`, `source_url`, `git_commit`, `git_committed_at`, `source_repo` | Citation and freshness |

## Reference syntax

- `CE-CLAIM.closed_timestamp`: a column of a canonical entity. The validator checks every one it finds in `source`,
  `source_columns`, `references`, milestone sources and attribute sources.
- `CL-CLAIMS.loss_cause`: a code list.
- `DIM-PARTY` with a role (`insured`): a role-playing use.
- `FACT-CLAIM.days_to_close`: a measure.
- `[DR-013 0.1.0]`: how to cite a document in an answer.
