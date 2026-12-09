# Claims KPI knowledge: the source of truth for KPI definitions

**This repository is the only place where claims KPI definitions, business rules and metric metadata are
maintained.** They are YAML files, changed through pull requests. Azure AI Search holds a read copy: GitHub Actions
publishes `main` to the index on every merge, and every index document records the commit, the file path and a link
back to the file here. Nobody edits the index by hand.

```
GitHub: this repo (YAML)  --pull request + review-->  main
        |  .github/workflows/validate.yml       on every pull request: schema, ids, versions, rule refs, gold-only SQL
        |  .github/workflows/publish-index.yml  on merge to main: validate -> chunk -> embed -> upsert -> remove stale
        v
Azure AI Search index claims-kpi-knowledge  (keyword + vector + semantic ranker; text-embedding-3-large, 1536 dims)
        ^ retrieve at question time
Microsoft Foundry agent claims-kpi-rag-agent  -->  generates T-SQL  -->  Gold claims star (Azure SQL)
```

| Folder | What it holds | Index documents (`doc_type`) |
|---|---|---|
| `kpis/` | One file per KPI: definition, formula, synonyms, business rules, reference SQL on gold, certified binding | one per KPI (`kpi`) |
| `business_rules/` | Rules every query must follow: periods, as-of, unknown members, ratios, names not keys, SQL allowlist | one per rule (`business_rule`) |
| `metrics/` | Gold claims star metric metadata: tables, grain, columns, joins | one per table (`table`) |
| `glossary/` | Business terms | one per term (`glossary`) |
| `scripts/kpi_index.py` | Validator and publisher used by both workflows and by local runs | |

## Change a KPI, rule or table description
1. Create a branch, edit or add YAML (copy an existing file). Bump `version` when the meaning changes.
2. Open a pull request; the validation workflow must pass and the owner in `CODEOWNERS` reviews.
3. `status` moves from `draft` to `approved` only in a reviewed pull request.
4. Merge. The publish workflow rebuilds the index from the new `main`; answers then cite the new commit.
5. Rollback: revert the commit; the publish workflow republishes the previous definitions.

## Rules for KPI files
- `sql_reference` reads only `gold.claims_*` objects and must match the `certified` gold object on every period
  before approval (the claims set matched on 450 of 450 period comparisons on 2026-12-09).
- Every id in `business_rules` must exist under `business_rules/`.

## Local commands
```
python scripts/kpi_index.py validate
python scripts/kpi_index.py publish --dry-run
```
