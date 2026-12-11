# Retrieval playbook

How the Star Schema Builder gets its context: where the knowledge is, how to query it with agentic retrieval or with
classic hybrid search, the query plan per build phase, and how to tell when you have enough.

## Contents

- [Where the knowledge is](#where-the-knowledge-is)
- [Two ways to retrieve](#two-ways-to-retrieve)
- [Agentic retrieval setup (Foundry IQ)](#agentic-retrieval-setup-foundry-iq)
- [Classic hybrid retrieval](#classic-hybrid-retrieval)
- [Query plan per phase](#query-plan-per-phase)
- [Completeness check](#completeness-check)
- [Freshness, conflicts and citations](#freshness-conflicts-and-citations)
- [Without an index](#without-an-index)

## Where the knowledge is

| Source | Holds | Who reads it |
|---|---|---|
| Git repo `claims-kpi-knowledge` (`main`) | The YAML: the only place it is edited | People, via pull requests |
| Index `claims-star-knowledge` | subject_area, canonical_entity, code_list, dimension, fact, measure, metric_view, build_rule, platform, reference_design, kpi_requirement (with the KPI's SQL), business_rule, glossary, build_glossary | Star Schema Builder |
| Index `claims-kpi-knowledge` | kpi, business_rule, table, glossary | KPI question agent (and the builder, for KPI wording) |

GitHub Actions publishes `main` to both indexes on every merge (`scripts/kpi_index.py publish`). The indexes are
read copies: never write to them by hand. Both use keyword search, vectors (text-embedding-3-large, 1536 dimensions)
and the semantic ranker. The build documents live in their own index so the KPI question agent never mistakes a
planned fact for something it can query.

Each document's `content` is a summary followed by `Specification (YAML):` and the full YAML. Use the YAML, not the
summary, when you design: it holds every field.

## Two ways to retrieve

| | Agentic retrieval (target) | Classic hybrid search (prototype today) |
|---|---|---|
| Who plans the queries | The knowledge base's model splits the request into subqueries | You, with the plan below |
| Sources | Both indexes as knowledge sources of one knowledge base | One index per call |
| Output | Grounding documents with references (extractive), or a synthesized answer | Ranked documents |
| Best for | Phases 0 to 2: finding the entry points from a loose request | Exact lookups by id in phases 3 to 9 |

Use both: agentic retrieval to find the entry points, then exact lookups by `ref_id` to follow the graph. Exact
lookups are deterministic and cheap; similarity search is neither.

## Agentic retrieval setup (Foundry IQ)

Agentic retrieval in Azure AI Search (Foundry IQ) has three parts. Field names below follow the Microsoft Learn
documentation at the time of writing; the API is in preview, so check them against the API version you use.

1. **Knowledge sources**: one per index, `claims-star-knowledge` and `claims-kpi-knowledge`, each of kind search
   index, with `title`, `content` and `source_url` as the fields returned to the model.
2. **Knowledge base**: both knowledge sources, a chat model deployment for query planning, retrieval reasoning effort
   `low` (use `medium` for a new subject area, `minimal` for exact follow-ups), and output mode **extractive data**:
   the builder needs the YAML verbatim, not a paraphrase. Retrieval instructions:

   ```text
   You retrieve knowledge for building a gold star schema from canonical silver tables.
   Prefer claims-star-knowledge. Use claims-kpi-knowledge only for KPI definitions and business rules.
   For a request about a table, retrieve its canonical_entity first, then its subject_area.
   For a request about a subject area, retrieve its subject_area, the platform and every build_rule.
   For a request about a KPI, retrieve its kpi_requirement and the fact it names.
   Prefer status approved over draft, and the higher version when both exist.
   Never retrieve documents from other subject areas unless the request names them.
   ```

3. **Retrieve** with the conversation or an explicit intent, for example: "Build the claims star from
   silver.dbo.claim on Synapse serverless; which facts, dimensions, measures and rules apply?". The response returns
   the grounding documents, the subqueries the planner ran (activity) and references to cite.

Add a filter per knowledge source when you know the type you want (for example `doc_type eq 'build_rule'`), and
when the subject area is known, filter on it: `subject_area eq 'claims' or subject_area eq ''` (rules and platforms
apply to every subject area and have it empty).

## Classic hybrid retrieval

One call per question against one index: keyword plus vector (reciprocal rank fusion), then the semantic ranker,
with an OData filter.

| Need | Filter | Query text |
|---|---|---|
| Entry point from a table name | `doc_type eq 'canonical_entity'` | the table name and what the user said |
| Subject area map | `doc_type eq 'subject_area'` | subject area name |
| All build rules | `doc_type eq 'build_rule'` (top 50) | `*` |
| One document by id | `ref_id eq 'DIM-USER'` | `*` |
| Several by id | `search.in(ref_id, 'DIM-CLAIM,DIM-POLICY,DIM-USER', ',')` | `*` |
| Measures of a fact | `search.in(ref_id, 'FACT-CLAIM.claim_count,FACT-CLAIM.days_to_close', ',')` with the names from the fact (the fact's YAML already holds them) | `*` |
| Code lists of an entity | `doc_type eq 'code_list'` | the entity id, for example `CE-CLAIM` (it is in `used_by`) |
| KPI needs | `doc_type eq 'kpi_requirement'` (top 50) | subject area or KPI name |

The prototype's retriever (`rag/retriever.py` in the claims-agent repo) reads one index, set by `SEARCH_INDEX`.
Point a builder instance at `claims-star-knowledge`, or add the index as a parameter, rather than mixing build
documents into the KPI question agent's index.

## Query plan per phase

| Phase | Retrieve | Then decide |
|---|---|---|
| 0 Frame | glossary terms in the request; `canonical_entity` for each named table | subject area, input entities, mode |
| 1 Map | `subject_area`; its `platform`; all `build_rule`; its `reference_design` | processes, facts, readiness, bus matrix |
| 2 Input | `canonical_entity` of each input; one hop of `relationships`; `code_list` for each code column | column roles, gold use, nulls, join profiles |
| 3 Facts | `fact` for each process in scope | fact type, grain, readiness |
| 4 Dimensions | `dimension` for each id in the fact's bus matrix row | joins, roles, SCD, -1 meaning, exclusions |
| 5 Measures | `measure` documents of the fact; the business rules the measures cite | expressions, additivity, units |
| 6 KPIs | all `kpi_requirement` of the subject area; their `business_rule` | coverage and gaps |
| 7 Metric view | `metric_view` of the subject area | certified columns, period and as-of rules |
| 8 Build | `platform` (again, for the type map and constraints); `reference_design` | SQL shape and order |
| 9 Validate | `acceptance` of each fact (already retrieved) | checks to run |

Retrieve once per id. Keep a working set keyed by `ref_id`; do not re-query what you already have.

## Completeness check

Do not design until the working set holds all of these. If one is missing, report it as a gap and stop that part.

- [ ] The `subject_area` and its `platform`
- [ ] Every `build_rule` (DR-001 to DR-017 today)
- [ ] The `reference_design`
- [ ] A `canonical_entity` for every input table and every entity its fact joins to
- [ ] The `code_list` entries for every code column you put in a dimension
- [ ] The `fact` for every process in scope, and its `measure` documents
- [ ] The `dimension` for every id in those facts' bus matrix rows
- [ ] Every `kpi_requirement` of the subject area, and the business rules they cite
- [ ] The `metric_view`

## Freshness, conflicts and citations

- Each document has `git_commit` and `git_committed_at`. All documents of one retrieval should share one commit; if
  they do not, the index was mid-publish: retrieve again.
- If two documents disagree (for example a fact's readiness and the subject area's), the validator should have
  caught it: prefer `approved`, then the higher `version`, and report the conflict.
- `status: draft` documents are usable for design but must be called drafts in your output. The publish setting
  `PUBLISH_STATUSES` decides whether drafts are in the index at all.
- Cite as `[FACT-CLAIM 0.1.0]` inline and give the commit and `source_url` list once at the end.

## Without an index

If no index is available, read the YAML from a checkout of the knowledge repo, in the same order. Folders:
`subject_areas/`, `platforms/`, `build_rules/`, `reference_designs/`, `canonical/`, `code_lists/`, `facts/`,
`dimensions/`, `kpis/`, `business_rules/`, `metric_views/`, `glossary/`. Cite the file path and the commit of the
checkout. Run `python scripts/kpi_index.py validate` first: if it fails, the knowledge is inconsistent and so will be
your design.
