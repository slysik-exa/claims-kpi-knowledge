# Claims KPI and star-building knowledge: the source of truth

**This repository is the only place where claims KPI definitions, business rules and metric metadata are
maintained, together with the knowledge an LLM needs to build the gold star from canonical silver** (canonical
entity contracts, code lists, facts, dimensions, measures, metric views, build rules, platform and reference designs). They are YAML files, changed through pull requests. Azure AI Search holds a read copy: GitHub Actions
publishes `main` to the index on every merge, and every index document records the commit, the file path and a link
back to the file here. Nobody edits the index by hand.

```
GitHub: this repo (YAML)  --pull request + review-->  main
        |  .github/workflows/validate.yml       on every pull request: schema, ids, versions, rule refs, gold-only SQL
        |  .github/workflows/publish-index.yml  on merge to main: validate -> chunk -> embed -> upsert -> remove stale
        v
Azure AI Search (keyword + vector + semantic ranker; text-embedding-3-large, 1536 dims), two indexes:
  claims-kpi-knowledge   kpi, business_rule, table, glossary            <- KPI question agent (claims-kpi-rag-agent)
  claims-star-knowledge  star-building types, business_rule, glossary  <- Star Schema Builder (plans and builds gold)
```

The star-building documents go to their own index so the KPI question agent never retrieves a planned fact or a
canonical column as if it were something it can query. A Foundry IQ knowledge base can use both indexes as
knowledge sources for agentic retrieval.

| Folder | What it holds | Index documents (`doc_type`) |
|---|---|---|
| `kpis/` | One file per KPI: definition, formula, synonyms, business rules, reference SQL on gold, certified binding | one per KPI (`kpi`) |
| `business_rules/` | Rules every query must follow: periods, as-of, unknown members, ratios, names not keys, SQL allowlist | one per rule (`business_rule`) |
| `metrics/` | Gold claims star metric metadata: tables, grain, columns, joins | one per table (`table`) |
| `glossary/` | Business terms. `GLOSSARY-STAR.yaml` (`audience: build`) holds star-building terms and goes to the star index only | one per term (`glossary`, or `build_glossary`) |
| `subject_areas/` | Per subject area: business processes, facts and readiness, bus matrix, conformed dimensions, approvers | one per area (`subject_area`) |
| `canonical/` | One contract per canonical silver table: grain, business key, every column with meaning, role, classification (pii), ACORD fit, gold use, relationships with profiled join rates | one per entity (`canonical_entity`) |
| `code_lists/` | Code lists (typelists) and their labels; labels are never invented | one per list (`code_list`) |
| `dimensions/` | Dimension designs: grain, keys, SCD type, -1 member, roles, attributes with silver lineage, hierarchies | one per dimension (`dimension`) |
| `facts/` | Fact designs: business process, fact type, grain, readiness and blockers, dimension joins, measures with additivity, acceptance checks | one per fact (`fact`) and one per measure (`measure`) |
| `metric_views/` | Certified KPI layer over the facts | one per view (`metric_view`) |
| `build_rules/` | Rules the Star Schema Builder must follow (DR-001 to DR-017) | one per rule (`build_rule`) |
| `platforms/` | Target engine capabilities and constraints (Synapse serverless) | one per platform (`platform`) |
| `reference_designs/` | Built examples to copy patterns from | one per design (`reference_design`) |
| `kpis/` `requires` | What each KPI needs from the star (fact, measures, dimensions, date role) | one per KPI in the star index (`kpi_requirement`) |
| `skills/star-schema-knowledge/` | Shareable skill: how an LLM uses this knowledge to build a star (not indexed) | |
| `scripts/kpi_index.py` | Validator and publisher used by both workflows and by local runs | |
| `library/` | `insurance_kpi_library.yaml` (business KPI library v0.4.0, verbatim, owned by the business) and `metric_specs.yaml` (each KPI's formula as measures in glossary terms) | not indexed yet |
| `bindings/claims_star.yaml` | Glossary terms to `semantic.*` columns for this star, parameter values, source statuses, SME review per KPI | not indexed yet |
| `semantic/model.yaml` | The 11 semantic views on Synapse, their columns and the only join paths | not indexed yet |
| `scripts/metric_compiler.py` | Metric request to one SQL statement over `semantic.*`; also the 4 metric layer rules the validator runs | |
| `tests/` | Metric compiler tests and compiled-SQL snapshots (`UPDATE_SNAPSHOTS=1` rewrites them after an intended change) | |

## Change a KPI, rule or table description
1. Create a branch, edit or add YAML (copy an existing file). Bump `version` when the meaning changes.
2. Open a pull request; the validation workflow must pass and the owner in `CODEOWNERS` reviews.
3. `status` moves from `draft` to `approved` only in a reviewed pull request.
4. Merge. The publish workflow rebuilds the index from the new `main`; answers then cite the new commit.
5. Rollback: revert the commit; the publish workflow republishes the previous definitions.

## Change star-building knowledge
1. Same flow as KPIs: branch, edit YAML, `python scripts/kpi_index.py validate --worktree`, pull request, review.
2. An LLM may draft any file, always with `status: draft`. The owner approves in a reviewed pull request (DR-017).
3. Re-profile join rates and nulls when canonical silver changes, and update `readiness` on the facts and the
   subject area together; the validator fails when they disagree or when a required join is under 95 percent
   on a fact that is not blocked (DR-013).
4. `requires` is optional on draft KPIs and required to approve one; it must name a fact, measures, dimensions
   and a date role that exist, and an approved KPI cannot depend on a blocked fact.

## Rules for KPI files
- `sql_reference` reads only `gold.claims_*` objects and must match the `certified` gold object on every period
  before approval (the claims set matched on 450 of 450 period comparisons on 2026-12-09).
- Every id in `business_rules` must exist under `business_rules/`.

## Local commands
```
python scripts/kpi_index.py validate              # committed HEAD, as the pull request check runs it
python scripts/kpi_index.py validate --worktree   # files on disk, before you commit
python scripts/kpi_index.py publish --dry-run
python -m pytest tests -q                                       # metric compiler and snapshots
python scripts/metric_compiler.py CLM-003 --period 2025-07-01 2025-10-01 --grain month --allow-draft
```
