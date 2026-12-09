# Claims KPI knowledge (source of truth for the RAG index)

KPI definitions, business rules, gold star metric metadata and the glossary live here, as YAML, under Git.
Nothing is edited in the search index directly: `python rag/publish_index.py` reads the committed files at
`HEAD`, validates them, creates embeddings (Foundry `text-embedding-3-large`) and publishes them to Azure AI Search.
Every index document carries its `source_path`, `git_commit` and `version`, so each answer can be traced to a commit.

| Folder | Content | Index `doc_type` |
|---|---|---|
| `kpis/` | One file per KPI: definition, formula, synonyms, business rules, reference SQL on gold, certified binding | `kpi` |
| `business_rules/` | Rules every query must follow (periods, as-of, unknown members, ratios, SQL allowlist) | `business_rule` |
| `metrics/` | Gold claims star metric metadata: tables, grain, columns, joins | `table` (one per table) |
| `glossary/` | Business terms and synonyms | `glossary` |

## Change process
1. Branch, edit the YAML, open a pull request. Bump `version` on any change to meaning.
2. The KPI owner (SME) approves; `status` moves `draft -> approved` only in an approved pull request.
3. On merge, the publish step runs (`publish_index.py`) and the index is replaced with the new commit.
4. Each KPI's `sql_reference` must match its `certified` gold object on every period before it is approved
   (the claims set matched on 450 of 450 comparisons on 2026-12-09).
