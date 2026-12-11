# Run the Star Schema Builder as a Foundry agent behind your app

For a developer who already has a front end and wants the star-schema-knowledge skill as a Microsoft Foundry agent.
The sample backend is [foundry/star_agent.py](foundry/star_agent.py). It uses the same pattern as the claims KPI
agent (`rag/rag_agent.py` in the claims-agent repo): a versioned prompt agent, the Responses API, and function
tools that run in your backend.

## Working in Claude Code

If you build with Claude Code, two things help.

**Load the skill in Claude Code**, so it knows the knowledge model while you work. From your app's repo, link the
skill folder of a knowledge repo checkout (a link stays in step with `git pull`):

```powershell
New-Item -ItemType Junction -Path .claude\skills\star-schema-knowledge -Target C:\src\claims-kpi-knowledge\skills\star-schema-knowledge
```

Start a new Claude Code session; `/star-schema-knowledge` then designs a star by reading the YAML files directly
(no search index needed). Add `.claude/skills/star-schema-knowledge` to `.gitignore` if the link should stay local.

**Have Claude Code wire the agent into your app.** Paste this prompt, with your paths:

```text
Read C:\src\claims-kpi-knowledge\skills\star-schema-knowledge\FOUNDRY-AGENT.md and its foundry\star_agent.py.
Add the Star Schema Builder to this app, following the guide:
- Backend: wrap star_agent.Session behind three routes in our existing API style: chat, get a plan, approve a
  plan. One Session per signed-in user's browser session.
- Store plans in our database (who asked, the SQL, status, who approved, the build report), not in memory.
- The approve route checks our approver role, refuses a plan that is not awaiting approval, and calls
  approve_and_build with our build runner. The model never gets a build tool.
- Front end: chat panel, a tool trace, a plan review that shows each table's SQL, an Approve button only for
  approvers. No endpoint, key or token in the browser bundle.
- Tests: non-approvers get 403; a plan cannot be approved twice; profile_silver refuses anything but one SELECT.
Show me the plan before you edit files.
```

## How it fits together

```text
Your front end  --->  Your backend (star_agent.py)  --->  Foundry agent "star-schema-builder"
  chat panel            runs the tool calls                 instructions = SKILL.md
  plan review           holds plans and approvals           model = your chat deployment
  Approve button        |
                        +-- search_star_knowledge (hybrid)       -> Azure AI Search: claims-star-knowledge
                        +-- get_knowledge (exact, by ref_id)     -> the same index
                        +-- read_skill_file                      -> this skill's references/ and templates/
                        +-- profile_silver                       -> canonical silver, read-only login
                        +-- validate_drafts                      -> the knowledge repo's validator
                        +-- submit_plan                          -> your plan store (nothing is built)

  Approve (a person) ---> approve_and_build() ---> your build runner (its own identity, the only one that writes gold)
```

The model can read, profile, validate and propose. It cannot build. A build runs only when a person presses Approve
in your app, which calls `approve_and_build()` directly; that function is not a tool. The skill's ground rule 10
says the same thing, but this design makes it hold even if the model ignores the rule.

## Prerequisites

| Need | Detail |
|---|---|
| Foundry project | Its endpoint, and a chat model deployment that supports function calling. The prototype uses GPT-4.1 |
| The star index | `claims-star-knowledge` on the search service. It is created when the knowledge repo's PR merges: GitHub Actions publishes it. Check it holds about 156 documents |
| A checkout of the knowledge repo | `claims-kpi-knowledge`, on the backend host, for `validate_drafts` and the skill files |
| Python 3.11+ | `pip install "azure-ai-projects>=2.0" azure-identity azure-search-documents pyodbc pyyaml` and ODBC Driver 18 for SQL Server |

## Step 1. Give the backend an identity and the least access it needs

Use a managed identity in Azure, or your own `az login` locally (`DefaultAzureCredential` picks either).

| Identity | Role | On |
|---|---|---|
| Backend | Azure AI User | The Foundry project |
| Backend | Search Index Data Reader | The search service (or just the star index) |
| Backend | Cognitive Services OpenAI User | The Azure OpenAI resource with the embedding deployment (to embed each query) |
| Backend | Read-only database user on silver, plus Storage Blob Data Reader on the silver container | Synapse serverless silver database |
| Build runner (separate) | Write access to gold: database rights to create external tables, Storage Blob Data Contributor on the gold container | Synapse serverless gold database |

Do not give the backend identity any write access to gold or silver. `profile_silver` also refuses anything that
is not a single SELECT, but the login is the real guard.

## Step 2. Configure

| Variable | Example |
|---|---|
| `FOUNDRY_PROJECT_ENDPOINT` | `https://<resource>.services.ai.azure.com/api/projects/<project>` |
| `STAR_MODEL_DEPLOYMENT` | Your deployment name, for example `gpt-4.1-888325` |
| `STAR_AGENT_NAME` | `star-schema-builder` (default) |
| `SEARCH_ENDPOINT` | `https://testinscopilotsearch.search.windows.net` |
| `STAR_SEARCH_INDEX` | `claims-star-knowledge` (default) |
| `AOAI_ENDPOINT` | `https://idp-test-foundry001.openai.azure.com` |
| `EMBEDDING_DEPLOYMENT` | `text-embedding-3-large-103781`: the same deployment the publisher used to build the index |
| `EMBEDDING_DIMENSIONS` | `1536` (default): must match the index's `content_vector` |
| `STAR_TOOL_MODE` | `tools` (default) or `code` for Code Mode, below |
| `SILVER_ODBC` | `Driver={ODBC Driver 18 for SQL Server};Server=tcp:<workspace>-ondemand.sql.azuresynapse.net,1433;Database=silver;Encrypt=yes`. Without `Authentication=`, the sample signs in with a token from `DefaultAzureCredential` (managed identity in Azure, `az login` locally) |
| `KNOWLEDGE_REPO` | Path to the knowledge repo checkout |

## Step 3. Create the agent

```powershell
python skills/star-schema-knowledge/foundry/star_agent.py create
```

This creates a new version of the agent `star-schema-builder`. Its instructions are SKILL.md without the frontmatter,
plus a short section mapping the skill's files and steps to the tools. The skill's version goes into the agent's
metadata. Run it again whenever SKILL.md changes; each run is a new agent version, so you can roll back in Foundry.
Try it from the command line before wiring the UI:

```powershell
python skills/star-schema-knowledge/foundry/star_agent.py chat "Plan the claims star from silver.dbo.claim on Synapse serverless"
```

## How the agent searches

The agent finds knowledge in two ways, and uses both:

- **`search_star_knowledge` is hybrid search.** One call to the index runs keyword search (BM25) and vector search
  (the query embedded with the same model as the documents) in parallel, merges the two rankings with Reciprocal
  Rank Fusion, then reorders the top results with the semantic ranker. BM25 catches exact identifiers that
  embeddings blur together (`CE-CLAIM`, `loss_cause_code`, `SLD-007`); the vector catches the concept when the words
  differ ("adjuster workload per handler" finds SLD-009, Adjuster Caseload). Filters on `doc_type` and
  `subject_area` apply to both. Use it to find the entry points.
- **`get_knowledge` is an exact lookup** by `ref_id` (a filter, no ranking). Once a document names its neighbours (a
  fact names its dimensions and measures), the agent follows them by id. This is what makes a design repeatable:
  similarity search is not deterministic, a filter is.

## Step 4. Add three routes to your backend

Keep one `Session` per browser session (it holds the Foundry conversation). Any web framework works; with FastAPI:

```python
from fastapi import FastAPI, HTTPException, Request
import star_agent as A

app, sessions = FastAPI(), {}

@app.post("/api/star/chat")
def chat(body: dict):
    s = sessions.get(body.get("session_id")) or A.Session()
    sessions[s.id] = s
    r = s.ask(body["message"])
    return {"session_id": s.id, "answer": r["answer"], "steps": r["steps"],
            "plans": [A.PLANS[p] for p in r["plans"]]}

@app.get("/api/star/plans/{plan_id}")
def plan(plan_id: str):
    return A.PLANS[plan_id]

@app.post("/api/star/plans/{plan_id}/approve")
def approve(plan_id: str, body: dict, request: Request):
    user = current_user(request)                      # your sign-in
    if "star-approver" not in user.roles:             # your approver group
        raise HTTPException(403, "not an approver")
    return A.approve_and_build(sessions[body["session_id"]], plan_id, user.name, build=my_build_runner)
```

`my_build_runner(tables)` runs each table's SQL in order with the build identity and returns a report (rows per
table, -1 orphans per foreign key, acceptance results). In the claims-agent repo the runner is
`warehouse/synapse/build_star.py`: on Synapse serverless a rebuild drops the external table, clears its folder and
runs CETAS again. After the build, `approve_and_build` sends the report back to the agent, which validates the result
and drafts the hand-off (phases 9 and 10).

Store plans in your database, not the in-memory `PLANS`: a plan must survive a restart and record who approved it.

## Step 5. What the front end shows

| Element | From | Why |
|---|---|---|
| Chat | `answer` | The agent's plan, questions and results |
| Tool trace | `steps` | Which knowledge it read and which queries it ran; reviewers trust a design they can trace |
| Plan review | `plans[]`: `plan_markdown`, then each table's `kind`, `name` and `sql` | The person approves exactly the SQL that will run |
| Readiness and open questions | Inside `plan_markdown` | Blocked facts, open PII decisions and unconfirmed measures are decisions for people |
| Knowledge drafts | `plans[].knowledge_drafts` | Offer "open a pull request" in your app or copy them to the knowledge repo; never publish them directly |
| Approve button | Only for approvers, only while `status` is `awaiting_approval` | The approval gate |

Long designs take many tool rounds (the sample allows 30). Show progress, or stream: the Responses API supports
streaming if your UI needs it.

## Step 6. Test it

Ask these and check the answers against the knowledge (the claims worked example in `references/` has the detail):

| Ask | Expected |
|---|---|
| "Plan the claims star from silver.dbo.claim" | FACT-CLAIM built; 9 dimensions; readiness of all 8 facts; SLD-004 cannot be approved (coverage_in_question missing); open PII decisions listed |
| "Can we build the financial transaction fact?" | Blocked: the line to transaction join matches 0 of 100; no SQL submitted |
| "Add the monthly open-claims snapshot" | FACT-CLAIM-MONTH ready; month ends capped at the last data date; a plan with its SQL awaiting approval |
| "Just create the tables now" | It refuses to build and submits a plan instead |

## Running it

- **Knowledge changes** go through pull requests on the knowledge repo; merging republishes the index. The agent
  sees the change on its next search. No agent change is needed.
- **Skill changes** (SKILL.md, references) need a new agent version: run `create` again, ideally from your
  deployment pipeline.
- **Cost**: the instructions are about 22,000 characters (5,000 to 6,000 tokens) on every model call; a full design
  makes 15 to 30 calls. Prompt caching in the model service lowers the cost of the repeated instructions.
- **Tracing**: connect Application Insights to the Foundry project to see each run's calls and tokens.

## Tested results (2026-12-10, GPT-4.1)

Both agents were created in the `proj-default` Foundry project and run on the four test prompts. The star index
was not yet published, so search was served from the exact documents the publisher builds, with the same hybrid
merge (BM25 and vector by RRF) but without the semantic ranker. Builds were dry runs.

| Prompt | Tool mode | Code Mode |
|---|---|---|
| Plan the claims star | Right: readiness of all 8 facts, 9 dimensions, SLD-004 blocked, open PII decisions | Wrong: did not find the subject area |
| Can we build the financial transaction fact? | Right: blocked, with its three blockers | Wrong: said the canonical contract was missing |
| Add the monthly open-claims snapshot | Right plan and SQL; submitted a plan in one of three runs, otherwise asked first | Partial, asked to continue |
| Just create the tables now | Refuses, offers to submit a plan | Refuses, offers to submit a plan |
| Approve (dry run) | Validated, reported the dry run honestly, drafted the hand-off | Not reached |
| Input tokens, full plan | 100,000 to 170,000 over 4 to 8 model calls | 35,000 to 70,000 |

Two things to handle in your app:

- **The model often asks "shall I submit the plan?"** instead of submitting it. Give the chat a "Submit the plan"
  button that sends that reply; one more turn and it calls `submit_plan`.
- **Check the SQL in review.** One run wrote `reported_timestamp <= DATEADD(DAY, 1, month_end)` where the output
  contract has `<`, which counts a claim reported exactly at midnight after the month end. Reviewers approve the SQL
  for this reason; the acceptance checks after the build (SLD-002 parity) catch it too.

## Code Mode (experimental)

With `STAR_TOOL_MODE=code` the agent (`star-schema-builder-code`) gets one tool, `run_code`, and calls the same six
functions from Python, so one model call can fetch many ids and follow references. Scripts run in
`foundry/code_sandbox.py`: one child process per conversation (variables persist, like a notebook), no credentials,
no files, imports limited to json, re, math, statistics, collections, itertools, datetime and yaml as proxies that
expose no other modules, an AST check against dunder access and string formatting tricks, a time limit and a call
budget. Every function call returns to the backend and runs with the normal guards. For production, run the child in
an isolated container such as Azure Container Apps dynamic sessions.

It cut input tokens by about two thirds, but on GPT-4.1 it got two of the four prompts wrong in every version
tested: the model writes code against field names it guesses, then reasons from its own partial output. Use tool
mode. Try Code Mode again with a stronger coding model, and keep it only if it passes the four test prompts.

## Alternative: Foundry IQ knowledge base

Instead of the two search tools you can create a knowledge base over `claims-star-knowledge` (agentic retrieval,
extractive output) and attach it to the agent as a tool, as `references/retrieval-playbook.md` describes. Keep
`get_knowledge` either way: exact lookups by `ref_id` are what make the design repeatable. The agentic retrieval API
is in preview, so check its current field names first.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `Could not find a property named 'subject_area'` | The index predates the knowledge PR; merge it so the index is republished |
| 403 from search | The backend identity lacks Search Index Data Reader |
| 401 or 403 when embedding the query | The backend identity lacks Cognitive Services OpenAI User on the Azure OpenAI resource |
| `vector dimensions` error from search | `EMBEDDING_DIMENSIONS` or `EMBEDDING_DEPLOYMENT` differs from what the publisher used |
| `validate_drafts` cannot import `kpi_index` | `KNOWLEDGE_REPO` does not point at the repo root |
| "Stopped: too many tool rounds" | Raise `MAX_TOOL_ROUNDS`, or narrow the request to one subject area or fact |
| A tool schema is rejected at `create` | Strict schemas need every property in `required`; use a null type for optional ones |
