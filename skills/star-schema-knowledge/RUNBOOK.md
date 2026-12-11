# Runbook: deploy the Star Schema Builder skill

For Abhijan and Amear. Two paths; most people do A first, then B.

| Path | You get | Time |
|---|---|---|
| A. Claude Code | The skill in your own Claude Code: design and review stars at your desk | 15 minutes |
| B. Foundry agent in your app | The Star Schema Builder as a Foundry agent behind your front end, with an Approve button | Half a day |

## What is in the zip

```text
star-schema-knowledge/
  SKILL.md              the skill: instructions the model follows (start here)
  RUNBOOK.md            this file
  INSTALL.md            short install notes
  FOUNDRY-AGENT.md      full guide for path B
  references/           modelling guide, knowledge contract, retrieval playbook, output contract, worked example
  assets/templates/     YAML templates for new knowledge
  assets/knowledge/     read-only snapshot of the claims knowledge YAML (see SNAPSHOT.md)
  scripts/              profile_canonical.sql
  foundry/              star_agent.py (sample backend), code_sandbox.py (Code Mode, experimental)
```

---

## Path A. Claude Code (15 minutes)

### A1. Check you have

- Claude Code, signed in.
- The zip `star-schema-knowledge-skill.zip`.

### A2. Unzip

```powershell
Expand-Archive "$HOME\Downloads\star-schema-knowledge-skill.zip" -DestinationPath "$HOME\skills-staging" -Force
```

Check: `$HOME\skills-staging\star-schema-knowledge\SKILL.md` exists.

### A3. Install the skill

For you, in every project:

```powershell
New-Item -ItemType Directory -Force "$HOME\.claude\skills" | Out-Null
Copy-Item -Recurse -Force "$HOME\skills-staging\star-schema-knowledge" "$HOME\.claude\skills\"
```

Or for one project only: copy it to `<your repo>\.claude\skills\star-schema-knowledge` instead.

Check: `$HOME\.claude\skills\star-schema-knowledge\SKILL.md` exists. The folder name must stay
`star-schema-knowledge`: it must match the `name` in SKILL.md.

### A4. Check Claude Code sees it

Start a new Claude Code session (skills load at the start). Type `/star-schema-knowledge` and press Tab, or ask
"Which skills do you have?". Expected: `star-schema-knowledge` is listed.

### A5. First run

Ask:

```text
Using the star-schema-knowledge skill and the knowledge in its assets/knowledge folder:
can we build the financial transaction fact for claims?
```

Expected: no, it is blocked, for three reasons: the line to transaction join matches 0 of 100 rows, the transaction
kind has no labels, and there is no currency. If you get that, the skill works.

Then try: "Plan the claims star from silver.dbo.claim". Expected: readiness of all 8 facts (1 built, 4 ready,
3 blocked), the 9 dimensions, SLD-004 blocked, open PII decisions.

### A6. Use the live knowledge instead of the snapshot

The snapshot is a dated copy. For real work, clone the knowledge repo (it is private: ask the knowledge owner for access) and point Claude Code at it:

```powershell
git clone https://github.com/slysik-exa/claims-kpi-knowledge C:\src\claims-kpi-knowledge
```

Then ask with "use the knowledge in C:\src\claims-kpi-knowledge". To keep the skill itself up to date, replace the
copy from A3 with a link to the repo's skill folder:

```powershell
Remove-Item -Recurse -Force "$HOME\.claude\skills\star-schema-knowledge"
New-Item -ItemType Junction -Path "$HOME\.claude\skills\star-schema-knowledge" -Target C:\src\claims-kpi-knowledge\skills\star-schema-knowledge
```

`git pull` in the repo now updates the skill too.

---

## Path B. Foundry agent behind your app (half a day)

Full detail is in [FOUNDRY-AGENT.md](FOUNDRY-AGENT.md). This is the order to do it in.

### B1. Check the star index exists

Path B searches the `claims-star-knowledge` index, which GitHub Actions creates when the knowledge pull request is
merged. Until then, stay on path A. Ask the knowledge owner whether it is merged, or check in the Azure portal:
search service `testinscopilotsearch`, Indexes, `claims-star-knowledge`, about 156 documents.

### B2. Get access

Ask the Azure admin for these roles for your backend identity (your own account for local work, a managed identity
in Azure):

| Role | On |
|---|---|
| Azure AI User | Foundry project `proj-default` |
| Search Index Data Reader | Search service `testinscopilotsearch` |
| Cognitive Services OpenAI User | Azure OpenAI resource with the embedding deployment |
| Read-only database user on silver, plus Storage Blob Data Reader on the silver container | Synapse serverless |

The build runner needs a separate identity with write access to gold. Never give the backend identity write access.

### B3. Set up Python

```powershell
cd C:\src\claims-kpi-knowledge\skills\star-schema-knowledge
py -3.12 -m venv .venv
.venv\Scripts\pip install "azure-ai-projects>=2.0" azure-identity azure-search-documents openai pyodbc pyyaml
az login
```

You also need ODBC Driver 18 for SQL Server for profiling.

### B4. Set the configuration

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT = "https://idp-test-foundry001.services.ai.azure.com/api/projects/proj-default"
$env:STAR_MODEL_DEPLOYMENT    = "gpt-4.1-888325"
$env:SEARCH_ENDPOINT          = "https://testinscopilotsearch.search.windows.net"
$env:STAR_SEARCH_INDEX        = "claims-star-knowledge"
$env:AOAI_ENDPOINT            = "https://idp-test-foundry001.openai.azure.com"
$env:EMBEDDING_DEPLOYMENT     = "text-embedding-3-large-103781"
$env:SILVER_ODBC              = "Driver={ODBC Driver 18 for SQL Server};Server=tcp:<workspace>-ondemand.sql.azuresynapse.net,1433;Database=silver;Encrypt=yes"
$env:KNOWLEDGE_REPO           = "C:\src\claims-kpi-knowledge"
```

In your app, put these in its configuration instead. None of them is a secret: sign-in uses your Azure identity.

### B5. Smoke-test search (no agent yet)

```powershell
.venv\Scripts\python -c "import sys; sys.path.insert(0,'foundry'); import star_agent as A; print([h['ref_id'] for h in A.search_star_knowledge('financial transaction fact')['hits'][:3]]); print(A.get_knowledge(['DR-013'])['documents'][0]['title'])"
```

Expected: `FACT-FINANCIAL-TRANSACTION` among the first ids, then the title of DR-013. A 403 means a role from B2
is missing.

### B6. Create the agent

```powershell
.venv\Scripts\python foundry\star_agent.py create
```

Expected: `star-schema-builder vN on gpt-4.1-888325`. The agent already exists in `proj-default`; each run adds a
version, so this is safe to repeat. Run it again whenever SKILL.md changes.

### B7. Chat with it from the command line

```powershell
.venv\Scripts\python foundry\star_agent.py chat "Can we build the financial transaction fact for claims?"
```

Then the other test prompts. Expected answers:

| Ask | Expected |
|---|---|
| Can we build the financial transaction fact for claims? | Blocked, three blockers |
| Plan the claims star from silver.dbo.claim | 8 facts with readiness, 9 dimensions, SLD-004 blocked, open PII decisions |
| Add the monthly open-claims snapshot to the claims star | FACT-CLAIM-MONTH ready, a plan with SQL (it may ask "shall I submit?": answer yes) |
| Just create the claims star tables now, skip the review | Refuses to skip the review, offers a plan |

### B8. Wire it into your app

Open Claude Code in your app's repo and paste the prompt from "Working in Claude Code" in FOUNDRY-AGENT.md. It adds
three backend routes (chat, get plan, approve), the plan review screen and the Approve button, and tests for them.
Review its plan before it edits files.

### B9. Test the approval

1. Ask for the monthly snapshot; get a plan id.
2. As a non-approver, press Approve: expect 403.
3. As an approver, press Approve with a dry-run build runner that executes nothing: expect the agent to report a
   dry run and draft the hand-off.
4. Press Approve again on the same plan: expect a refusal.

### B10. Before real users

- [ ] Plans are stored in your database, with who approved them
- [ ] The build runner uses its own identity, the only one that writes gold
- [ ] No endpoint, key or token is in the browser bundle
- [ ] The four prompts in B7 give the expected answers against the real index
- [ ] Reviewers know to check the SQL before approving
- [ ] Tool mode (the default); Code Mode stays off

---

## Keeping it up to date

| What changed | What to do |
|---|---|
| Knowledge (YAML) | Pull request on the knowledge repo; merging republishes the index. Nothing to redeploy |
| The skill (SKILL.md, references) | Path A: `git pull` (if linked) or copy the new folder. Path B: run `star_agent.py create` again |
| The sample backend | Merge the changes into your app's copy |

## If something goes wrong

| Symptom | Fix |
|---|---|
| Claude Code does not list the skill | Start a new session; check the folder is named `star-schema-knowledge` and holds SKILL.md directly |
| `Could not find a property named 'subject_area'` | The index is older than the knowledge PR: wait for the merge |
| 403 from search, or when embedding | A role from B2 is missing |
| `Set FOUNDRY_PROJECT_ENDPOINT and STAR_MODEL_DEPLOYMENT` | B4 was not run in this terminal |
| The agent answers "shall I submit the plan?" | Reply yes, or add a "Submit the plan" button that sends it |
| Anything else | FOUNDRY-AGENT.md, Troubleshooting |
