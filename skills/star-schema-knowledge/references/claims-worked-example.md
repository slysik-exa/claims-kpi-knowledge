# Worked example: the claims star from the 35-column claim table

The whole procedure on one request, using the knowledge as profiled on 2026-12-10 (synthetic prototype data, 100 rows
per canonical table). Ids and versions are the ones in the knowledge repo.

> Request: "Build the claims star from canonical silver `silver.dbo.claim` on Synapse serverless."

## Phase 0: Frame

- Subject area: `claims` (the glossary and `CE-CLAIM` both name it).
- Input: `CE-CLAIM`. Mode: design and build. Platform: `PLATFORM-SYNAPSE-SERVERLESS`.
- KPIs in scope: all KPIs of the subject area, SLD-001 to SLD-009.

## Phase 1: Map

Retrieved `SA-CLAIMS 0.1.0`, `PLATFORM-SYNAPSE-SERVERLESS 0.1.0`, `DR-001` to `DR-017`, `RD-STAR-CLAIMS-SYN 0.1.0`.

The subject area lists eight business processes. The claim table alone feeds two of them directly; the others need
their own canonical tables:

| Process | Fact | Type | Readiness | Why |
|---|---|---|---|---|
| Claim lifecycle | FACT-CLAIM | accumulating snapshot | built | claim grain, every required join 100 of 100 |
| Open claim inventory | FACT-CLAIM-MONTH | periodic snapshot | ready | built from the claim timestamps and the calendar |
| Claim financials | FACT-FINANCIAL-TRANSACTION | transaction | blocked | line to transaction joins 0 of 100; reserve, payment and recovery labels missing; no currency |
| Exposure handling | FACT-EXPOSURE | accumulating snapshot | blocked | exposure to claim joins 0 of 100 |
| Litigation | FACT-MATTER | accumulating snapshot | ready | matter to claim 100 of 100; trial, mediation, hearing dates missing in silver |
| Diary management | FACT-ACTIVITY | accumulating snapshot | blocked | activity to claim joins 0 of 100; no close user |
| Claim notes | FACT-NOTE | transaction | ready | note to claim 100 of 100 |
| Correspondence | FACT-DOCUMENT | transaction | ready | document to claim 100 of 100 |

## Phase 2: Read the input

`CE-CLAIM 0.1.0`: grain one row per claim, business key `claim_key`, ACORD concept Claim (approximate). 35 columns,
classified by the contract:

| Column | Role | Class | Gold use | Target |
|---|---|---|---|---|
| `claim_key` | business_key | internal | dimension_attribute | claims_dim_claim.claim_key |
| `claim_id` | source_id | internal | dimension_attribute | claims_dim_claim.claim_id |
| `claim_public_id` | source_id | internal | dimension_attribute | claims_dim_claim.claim_public_id |
| `claim_number` | attribute | internal | dimension_attribute | claims_dim_claim.claim_number |
| `policy_key` | foreign_key | internal | foreign_key | claims_fact_claim.policy_sk via claims_dim_policy |
| `policy_id` | source_id | internal | exclude | |
| `catastrophe_key` | foreign_key | internal | foreign_key | claims_fact_claim.catastrophe_sk via claims_dim_catastrophe |
| `catastrophe_id` | source_id | internal | exclude | |
| `loss_date` | date | internal | fact_date | claims_fact_claim.loss_date and loss_date_key |
| `reported_timestamp` | date | internal | fact_date | claims_fact_claim.reported_date and reported_date_key |
| `closed_timestamp` | date | internal | fact_date | claims_fact_claim.close_date and close_date_key |
| `reopened_timestamp` | date | internal | fact_date | claims_fact_claim.reopen_date and reopen_date_key |
| `loss_cause_code` | code | internal | dimension_attribute | claims_dim_loss_profile.loss_cause_code |
| `loss_type_code` | code | internal | dimension_attribute | claims_dim_loss_profile.loss_type_code |
| `line_of_business_code` | code | internal | dimension_attribute | claims_dim_loss_profile.lob_code |
| `state_province_code` | code | internal | dimension_attribute | claims_dim_loss_profile.state_code |
| `jurisdiction_state_province_code` | code | internal | candidate | |
| `currency_code` | code | internal | candidate | |
| `insured_party_key` | foreign_key | internal | foreign_key | claims_fact_claim.insured_party_sk via claims_dim_party (role insured) |
| `insured_party_id` | source_id | internal | exclude | |
| `claimant_party_key` | foreign_key | internal | foreign_key | claims_fact_claim.claimant_party_sk via claims_dim_party (role claimant) |
| `claimant_party_id` | source_id | internal | exclude | |
| `loss_location_key` | foreign_key | internal | foreign_key | claims_fact_claim.loss_location_sk via claims_dim_loss_location |
| `loss_location_id` | source_id | internal | exclude | |
| `assigned_user_key` | foreign_key | internal | foreign_key | claims_fact_claim.assigned_user_sk via claims_dim_user |
| `assigned_user_id` | source_id | internal | exclude | |
| `assigned_group_key` | foreign_key | internal | foreign_key | claims_fact_claim.assigned_group_sk via claims_dim_group |
| `assigned_group_id` | source_id | internal | exclude | |
| `assignment_timestamp` | date | internal | candidate | |
| `assignment_status_code` | code | internal | candidate | |
| `description` | free_text | sensitive | dimension_attribute | claims_dim_claim.description |
| `create_timestamp` | audit | internal | exclude | |
| `update_timestamp` | audit | internal | exclude | |
| `source_system` | audit | internal | dimension_attribute | claims_dim_claim.source_system |
| `load_timestamp` | audit | internal | exclude | |

What the contract adds that the column names do not:

- `closed_timestamp` NULL means still open (BR-002), so `days_to_close` is NULL for open claims and open counts use
  the as-of test, not `is_closed`.
- Relationships: policy, location, user and group join 100 of 100. Insured party, claimant party and catastrophe join
  0 of 100. None of them is the fact's anchor (the anchor is the claim itself, 100 of 100), so the fact is still
  ready; those rows map to -1 and are reported as orphans. The contract marks `insured_party_key` `optional: false`
  (every claim should have an insured), so the 0 of 100 is a silver defect to report, not a design choice.
- All code lists (`CL-CLAIMS.loss_cause`, `.loss_type`, `.line_of_business`, `.state_province`) have
  `labels_status: missing`. The loss profile label is built from the codes [DR-010].
- `description` is sensitive free text copied into `claims_dim_claim`. Its `pii_decision` is `status: open,
  keep_in_gold: true`, so the design keeps it and lists it as an open question [DR-009].
- The profile note says every claim has close and reopen timestamps in this synthetic data, so open-claim KPIs return
  0 today, and 95 of 100 claims break the date order (46 negative days to close). That is the data, not the design:
  `is_date_sequence_valid` flags the rows and they are kept [DR-014].

## Phase 3: Facts and grain

**FACT-CLAIM**: accumulating snapshot, "one row per claim", grain source `CE-CLAIM.claim_key`, milestones loss,
reported, close, reopen [DR-001, DR-005]. Ready (already built).

**FACT-CLAIM-MONTH**: periodic snapshot, "one row per claim per month end at which the claim is open". Built from the
same table and `DIM-DATE.month_end`. Ready, with the caveat that the adjuster is today's assignment, not the one at
the month end [DR-011].

The blocked facts are designed in their files but not built. The report names the blocking relationship and its
profile, for example `CE-CLAIM-EXPOSURE.claim_key -> CE-CLAIM.claim_key 0/100` [DR-013].

## Phase 4: Dimensions

From the bus matrix row of FACT-CLAIM, all conformed and already designed:

| Foreign key | Dimension | Role | Notes |
|---|---|---|---|
| claim_sk | DIM-CLAIM | | inner join; anchor |
| policy_sk | DIM-POLICY | | |
| insured_party_sk | DIM-PARTY | insured | 0/100 today: all -1 |
| claimant_party_sk | DIM-PARTY | claimant | 0/100 today: all -1 |
| assigned_user_sk | DIM-USER | assigned_adjuster | -1 means no adjuster (BR-004) |
| assigned_group_sk | DIM-GROUP | | |
| catastrophe_sk | DIM-CATASTROPHE | | -1 means not part of a catastrophe |
| loss_location_sk | DIM-LOCATION | loss_location | street lines excluded (PII) |
| loss_profile_sk | DIM-LOSS-PROFILE | | junk of four codes |
| loss/reported/close/reopen_date_key | DIM-DATE | four roles | |

`DIM-PARTY.party_name` and `DIM-USER.user_name` carry personal data with `pii_decision` `status: open,
keep_in_gold: true`: the design keeps them as the reference design does (BR-009 needs adjuster names for caseload),
and the open question goes to the Trust Layer owner.

## Phase 5: Measures

| Measure | Expression | Additivity |
|---|---|---|
| claim_count | 1 | additive |
| days_to_close | `DATEDIFF(DAY, reported_timestamp, closed_timestamp)` | non-additive, median (BR-007) |
| report_lag_days | `DATEDIFF(DAY, loss_date, reported_timestamp)` | non-additive, median or average |

Derived: `is_closed`, `is_reopened` (current state only), `coverage_in_question` (`state: blocked`: not in silver,
built as NULL). DQ flag:
`is_date_sequence_valid` [DR-014].

## Phase 6: KPI coverage

All nine `kpi_requirement` documents name FACT-CLAIM. Checks:

| KPI | Needs | Covered |
|---|---|---|
| SLD-001 Total Claims | claim_count, reported date | yes |
| SLD-002 Open Claims | claim_count, reported, close_date (as-of) | yes |
| SLD-003 Closed Claims | claim_count, close date | yes |
| SLD-004 Pending Claims | reported_date, close_date, coverage_in_question | **no**: blocked column; SQL and metric view both return NULL; cannot be approved until silver has it |
| SLD-005 Closing Ratio | claim_count, reported, close and reopen dates | yes |
| SLD-006 Reopen Rate | claim_count, reopen date | yes |
| SLD-007 Days to Close | days_to_close | yes |
| SLD-008 Aged Open Claims | claim_count, reported, close_date | yes |
| SLD-009 Adjuster Caseload | claim_count, assigned_user_sk, DIM-USER | yes |

## Phase 7: Metric view

`MV-CLAIMS-KPI-PERIOD`: `claims_fn_kpi_period`, `claims_fn_kpi_as_of` and `claims_mv_kpi_period` as in
`warehouse/synapse/metrics.sql`. Open question carried from the metric view file: as-of is evaluated at 00:00 of the
period's last day.

## Phase 8 and 9: Build and validate

The design is `warehouse/synapse/claims_star.yaml` (10 tables), built in order: date, claim, policy, party, user,
group, catastrophe, location, loss profile, fact. Acceptance:

- fact rows = 100 = `CE-CLAIM` rows; `claim_sk` unique; no `claim_sk = -1`.
- Orphans reported: insured_party_sk 100, claimant_party_sk 100, catastrophe_sk 100.
- KPI parity: each KPI's `sql_reference` against `claims_mv_kpi_period` for every month, quarter and year.

## Adding more facts

The same request with "and the monthly inventory and the financials" in scope.

**FACT-CLAIM-MONTH (ready).** A periodic snapshot built from `CE-CLAIM` and the calendar. It depends on
`claims_dim_claim` and `claims_dim_date`, so it is built after the dimensions and may run after FACT-CLAIM. Month
ends are capped at the last data date (output contract, periodic snapshot SQL). Acceptance: `(claim_sk,
month_end_date_key)` unique; no month after the last data date; month-end `open_claim_count` equals SLD-002 at
that month end. It is an alternative source for SLD-002, SLD-008 and SLD-009 (`alternative_for_kpis`); their
`requires` still name FACT-CLAIM.

**FACT-FINANCIAL-TRANSACTION (blocked).** Grain: one row per transaction line. The claim is two hops away:

```text
CE-CLAIM-FINANCIAL-TRANSACTION-LINE.claim_financial_transaction_key -> CE-CLAIM-FINANCIAL-TRANSACTION   0 of 100
CE-CLAIM-FINANCIAL-TRANSACTION.claim_key                           -> CE-CLAIM                       100 of 100
worst hop 0 of 100 < 95 percent -> fact blocked (DR-013)
```

Also blocking: the transaction kind (`CL-CLAIMS.subtype`) has no labels, so amounts cannot be split into reserve,
payment and recovery or signed; and no currency is stated. The design stays in `facts/`, no SQL runs, and the report
lists the three blockers with their owners. Its measures carry `confirmed: false` until the finance SME confirms the
formulas.

**Date dimension.** Adding facts with booking, filed or authoring dates widens the date range: the minimum and
maximum over every date of every fact built [DR-005].

**Build order.**

```text
claims_dim_date -> claims_dim_claim, _policy, _party, _user, _group, _catastrophe, _loss_location, _loss_profile
               -> claims_fact_claim -> claims_fact_claim_month -> metrics.sql
```

**Bus matrix.** No change: both facts are already rows of `SA-CLAIMS`. A new fact adds its row and its
`business_processes` entry in the same pull request [DR-007].

## Output (abridged)

```text
Plan
  FACT-CLAIM        accumulating snapshot, one row per claim                   built   (rebuild)
  FACT-CLAIM-MONTH  periodic snapshot, one row per open claim per month end    ready   (new: built after FACT-CLAIM)
  FACT-MATTER, FACT-NOTE, FACT-DOCUMENT                                        ready   (need their own canonical tables)
  FACT-FINANCIAL-TRANSACTION, FACT-EXPOSURE, FACT-ACTIVITY                     blocked (see blockers)
Coverage: 8 of 9 KPIs; SLD-004 needs coverage_in_question in canonical silver.
Open questions
  1. coverage_in_question missing from CE-CLAIM (Canonical SME)                       [SLD-004]
  2. Party, claimant and catastrophe keys join 0 of 100 (Canonical SME)               [DR-013]
  3. Code list labels missing for all claim codes (Canonical SME)                     [DR-010]
  4. Party and user names in gold: mask, tokenize or exclude (Trust Layer owner)      [DR-009]
  5. Adjuster and status history for month-end snapshots (Data architect)             [DR-011]
Citations: SA-CLAIMS 0.1.0, CE-CLAIM 0.1.0, FACT-CLAIM 0.1.0, FACT-CLAIM-MONTH 0.1.0, DIM-* 0.1.0,
           DR-001..DR-017 0.1.0, MV-CLAIMS-KPI-PERIOD 0.1.0, SLD-001..009 1.0.0 @ <git_commit>
```
