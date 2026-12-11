"""Star Schema Builder as a Microsoft Foundry agent: a sample backend for an existing front end.

The agent's instructions are this skill's SKILL.md. Its tools run here, in your backend, never in the browser:

  search_star_knowledge  hybrid search over the claims-star-knowledge index (find the entry points)
  get_knowledge          exact lookup by ref_id (follow the graph: CE-CLAIM, DIM-USER, FACT-CLAIM.claim_count ...)
  read_skill_file        the skill's references/, assets/templates/ and scripts/ files, read on demand
  profile_silver         one read-only SELECT on canonical silver (phase 2)
  validate_drafts        the knowledge repo's validator over drafted YAML (phase 9)
  submit_plan            stores the plan and the SQL for a person to approve (phase 8)

The model cannot build anything. A build runs only when a person approves a stored plan in your front end, which
calls approve_and_build() directly; that function is not a tool.

  python star_agent.py create                                       create or update the agent version
  python star_agent.py chat "Plan the claims star from silver.dbo.claim on Synapse serverless"

Environment (see FOUNDRY-AGENT.md): FOUNDRY_PROJECT_ENDPOINT, STAR_MODEL_DEPLOYMENT, STAR_AGENT_NAME,
SEARCH_ENDPOINT, STAR_SEARCH_INDEX, SILVER_ODBC, KNOWLEDGE_REPO.
Packages: azure-ai-projects>=2.0, azure-identity, azure-search-documents, pyodbc, pyyaml.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml
from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import FunctionTool, PromptAgentDefinition
from azure.identity import DefaultAzureCredential

SKILL_DIR = Path(__file__).resolve().parents[1]
ENDPOINT = os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
MODEL = os.environ.get("STAR_MODEL_DEPLOYMENT", "")
AGENT_NAME = os.environ.get("STAR_AGENT_NAME", "star-schema-builder")
SEARCH_ENDPOINT = os.environ.get("SEARCH_ENDPOINT", "")
STAR_INDEX = os.environ.get("STAR_SEARCH_INDEX", "claims-star-knowledge")
SILVER_ODBC = os.environ.get("SILVER_ODBC", "")          # a login that can only read canonical silver
KNOWLEDGE_REPO = os.environ.get("KNOWLEDGE_REPO", "")    # a checkout of claims-kpi-knowledge, for validate_drafts
MAX_TOOL_ROUNDS = 30                                     # a full design takes many lookups
CREDENTIAL = DefaultAzureCredential()

PLANS: dict[str, dict] = {}   # replace with your database: plans must survive a restart and carry who approved them

HOST_NOTE = """

## Running as a Foundry agent

You run inside an application, with these tools in place of files and shells:
- Links to `references/...`, `assets/templates/...` and `scripts/...` in these instructions: read them with
  read_skill_file when the procedure says to. Do not guess their content.
- Retrieval (the retrieval playbook): search_star_knowledge to find entry points, get_knowledge for exact lookups by
  ref_id. Keep a working set; never re-fetch an id you already have.
- Profiling: profile_silver, one SELECT at a time, using the queries in scripts/profile_canonical.sql.
- Validation: validate_drafts with every YAML file you drafted.
- Building: you cannot build. When the plan is ready, call submit_plan with the plan and the SQL of every table in
  build order, then stop and tell the user to review and approve it in the app. Never say a table was created
  unless a message from the app says the approved plan was built.
- A message that starts with [App] comes from the application, not the user: for example a build report after a
  person approved a plan. Continue from it (phase 9, then phase 10).
"""

NULLABLE_STR = {"type": ["string", "null"]}
DOC_TYPES = ["subject_area", "canonical_entity", "code_list", "dimension", "fact", "measure", "metric_view",
             "build_rule", "platform", "reference_design", "kpi_requirement", "business_rule", "glossary",
             "build_glossary"]

TOOL_SPECS: list[dict[str, Any]] = [
    {"name": "search_star_knowledge",
     "description": "Hybrid search over the governed star-building knowledge published from Git (claims-star-knowledge "
                    "index). Use it to find entry points from a loose request. Each hit has ref_id, doc_type, title, "
                    "content (a summary plus the YAML specification), version, status, source_path and git_commit.",
     "parameters": {"type": "object", "additionalProperties": False,
                    "required": ["query", "doc_types", "subject_area"],
                    "properties": {
                        "query": {"type": "string", "description": "What you are looking for, in plain words."},
                        "doc_types": {"type": ["array", "null"], "items": {"type": "string", "enum": DOC_TYPES},
                                      "description": "Optional filter; null searches every type."},
                        "subject_area": dict(NULLABLE_STR, description="For example 'claims'. Documents that apply "
                                             "to every subject area (rules, platforms) are always included.")}}},
    {"name": "get_knowledge",
     "description": "Exact lookup of knowledge documents by ref_id, for example ['CE-CLAIM', 'DIM-USER', "
                    "'FACT-CLAIM.claim_count', 'DR-013', 'SLD-009']. Deterministic; prefer it to search once you "
                    "know the ids.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["ref_ids"],
                    "properties": {"ref_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 50}}}},
    {"name": "read_skill_file",
     "description": "Read one file of the star-schema-knowledge skill: references/*.md, assets/templates/*.yaml or "
                    "scripts/profile_canonical.sql.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["path"],
                    "properties": {"path": {"type": "string", "description": "For example references/modeling-guide.md"}}}},
    {"name": "profile_silver",
     "description": "Run one read-only SELECT on canonical silver and return at most 200 rows. Use it to profile a "
                    "table that has no canonical entity contract, or to check a number before you rely on it.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["sql"],
                    "properties": {"sql": {"type": "string", "description": "One SELECT (or WITH ... SELECT)."}}}},
    {"name": "validate_drafts",
     "description": "Validate drafted knowledge YAML against the knowledge repo, together with everything already "
                    "there. Returns the errors, or an empty list when the drafts are valid.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["files"],
                    "properties": {"files": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False, "required": ["path", "content"],
                        "properties": {"path": {"type": "string", "description": "Repo path, e.g. facts/FACT-NOTE.yaml"},
                                       "content": {"type": "string", "description": "The whole YAML file."}}}}}}},
    {"name": "submit_plan",
     "description": "Store the build plan for a person to approve in the app. Nothing is created. Give every table "
                    "in build order with its full SQL, and every knowledge draft. Returns the plan id.",
     "parameters": {"type": "object", "additionalProperties": False,
                    "required": ["title", "plan_markdown", "tables", "knowledge_drafts"],
                    "properties": {
                        "title": {"type": "string"},
                        "plan_markdown": {"type": "string", "description": "The plan and decisions, readiness of "
                                          "each fact, open questions (output contract sections 1 to 3)."},
                        "tables": {"type": "array", "items": {
                            "type": "object", "additionalProperties": False, "required": ["name", "kind", "sql"],
                            "properties": {"name": {"type": "string", "description": "gold table name"},
                                           "kind": {"type": "string", "enum": ["dimension", "fact", "metric_view"]},
                                           "sql": {"type": "string"}}}},
                        "knowledge_drafts": {"type": "array", "items": {
                            "type": "object", "additionalProperties": False, "required": ["path", "content"],
                            "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}}}}},
]


# ------------------------------------------------------------------ tools (run in your backend)
def _search():
    from azure.search.documents import SearchClient
    return SearchClient(SEARCH_ENDPOINT, STAR_INDEX, CREDENTIAL)


FIELDS = ["ref_id", "doc_type", "title", "content", "version", "status", "subject_area", "source_path", "git_commit"]


def _q(s: str) -> str:
    return s.replace("'", "''")


def search_star_knowledge(query: str, doc_types: list[str] | None, subject_area: str | None) -> dict:
    flt = []
    if doc_types:
        flt.append(f"search.in(doc_type, '{_q('|'.join(doc_types))}', '|')")
    if subject_area:
        flt.append(f"(subject_area eq '{_q(subject_area)}' or subject_area eq '')")
    hits = _search().search(search_text=query, filter=" and ".join(flt) or None, select=FIELDS, top=8,
                            query_type="semantic", semantic_configuration_name="kpi-semantic")
    return {"hits": [{k: h.get(k) for k in FIELDS} for h in hits]}


def get_knowledge(ref_ids: list[str]) -> dict:
    ids = [i for i in ref_ids if "|" not in i][:50]
    hits = list(_search().search(search_text="*", filter=f"search.in(ref_id, '{_q('|'.join(ids))}', '|')",
                                 select=FIELDS, top=100))
    found = {h["ref_id"] for h in hits}
    return {"documents": [{k: h.get(k) for k in FIELDS} for h in hits],
            "not_found": [i for i in ids if i not in found]}


def read_skill_file(path: str) -> dict:
    p = (SKILL_DIR / path).resolve()
    allowed = [SKILL_DIR / "references", SKILL_DIR / "assets" / "templates", SKILL_DIR / "scripts"]
    if not any(p.is_relative_to(a.resolve()) for a in allowed) or not p.is_file():
        return {"error": f"{path} is not a file of this skill; use references/, assets/templates/ or scripts/"}
    return {"path": path, "content": p.read_text(encoding="utf-8")}


WRITE_WORDS = re.compile(r"\b(insert|update|delete|merge|drop|alter|create|truncate|exec|execute|grant|revoke|deny|"
                         r"into|openrowset|opendatasource|openquery|bulk|backup|restore|dbcc|shutdown|kill)\b", re.I)


def profile_silver(sql: str) -> dict:
    # The real guard is the login: SILVER_ODBC must only be able to read silver. This check catches mistakes early.
    s = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S).strip().rstrip(";")
    if ";" in s or not re.match(r"(?is)^\s*(select|with)\b", s) or WRITE_WORDS.search(s):
        return {"error": "only one read-only SELECT is allowed"}
    import pyodbc
    with pyodbc.connect(SILVER_ODBC, timeout=30) as con:
        cur = con.cursor()
        cur.execute(s)
        cols = [c[0] for c in cur.description]
        rows = cur.fetchmany(200)
    return {"columns": cols, "rows": [list(map(lambda v: v if isinstance(v, (int, float, str, type(None))) else str(v), r))
                                      for r in rows], "truncated": len(rows) == 200}


def validate_drafts(files: list[dict]) -> dict:
    repo = Path(KNOWLEDGE_REPO)
    sys.path.insert(0, str(repo / "scripts"))
    import kpi_index  # the knowledge repo's own validator, so the agent and the pull request check agree
    _, current = kpi_index.worktree(repo)
    drafts = {}
    for f in files:
        path = f["path"].replace("\\", "/").lstrip("/")
        if ".." in path or path.split("/")[0] + "/" not in kpi_index.REQUIRED or not path.endswith((".yaml", ".yml")):
            return {"errors": [f"{path}: not a knowledge path (folders: {', '.join(kpi_index.REQUIRED)})"]}
        try:
            drafts[path] = yaml.safe_load(f["content"])
        except yaml.YAMLError as e:
            return {"errors": [f"{path}: YAML does not parse: {e}"]}
    errors = kpi_index.validate({**current, **drafts})
    return {"errors": errors, "files_checked": len(current) + len([p for p in drafts if p not in current])}


def submit_plan(title: str, plan_markdown: str, tables: list[dict], knowledge_drafts: list[dict], *, session: str) -> dict:
    plan_id = uuid.uuid4().hex[:12]
    PLANS[plan_id] = {"id": plan_id, "session": session, "title": title, "plan_markdown": plan_markdown,
                      "tables": tables, "knowledge_drafts": knowledge_drafts, "status": "awaiting_approval"}
    return {"plan_id": plan_id, "status": "awaiting_approval",
            "next": "Tell the user to review and approve the plan in the app. Do not continue until an [App] message "
                    "says it was approved and built."}


TOOLS = {"search_star_knowledge": search_star_knowledge, "get_knowledge": get_knowledge,
         "read_skill_file": read_skill_file, "profile_silver": profile_silver, "validate_drafts": validate_drafts}


# ------------------------------------------------------------------ the agent
def _client() -> AIProjectClient:
    if not ENDPOINT or not MODEL:
        sys.exit("Set FOUNDRY_PROJECT_ENDPOINT and STAR_MODEL_DEPLOYMENT.")
    return AIProjectClient(endpoint=ENDPOINT, credential=CREDENTIAL)


def skill() -> tuple[dict, str]:
    """SKILL.md split into its frontmatter and its body."""
    _, front, body = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").split("---", 2)
    return yaml.safe_load(front), body.strip()


def instructions() -> str:
    return skill()[1] + HOST_NOTE


def create() -> str:
    front, _ = skill()
    agent = _client().agents.create_version(
        agent_name=AGENT_NAME,
        definition=PromptAgentDefinition(model=MODEL, instructions=instructions(), tools=[
            FunctionTool(name=s["name"], description=s["description"], parameters=s["parameters"], strict=True)
            for s in TOOL_SPECS]),
        description="Star Schema Builder: designs gold stars from canonical silver, grounded in Git-governed knowledge.",
        metadata={"skill": front["name"], "skill_version": str(front["metadata"]["version"]),
                  "knowledge_index": STAR_INDEX})
    return f"{agent.name} v{agent.version} on {MODEL}"


class Session:
    """One conversation (one browser session in your front end). Tool calls run here and are kept as a trace."""

    def __init__(self) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.openai = _client().get_openai_client()
        self.conversation = self.openai.conversations.create()
        self.extra = {"agent_reference": {"name": AGENT_NAME, "type": "agent_reference"}}

    def ask(self, message: str) -> dict:
        steps, plans = [], []
        resp = self.openai.responses.create(conversation=self.conversation.id, input=message, extra_body=self.extra)
        for _ in range(MAX_TOOL_ROUNDS):
            calls = [i for i in resp.output if i.type == "function_call"]
            if not calls:
                return {"answer": resp.output_text, "steps": steps, "plans": plans}
            outputs = []
            for c in calls:
                args = json.loads(c.arguments or "{}")
                try:
                    if c.name == "submit_plan":
                        result = submit_plan(**args, session=self.id)
                        plans.append(result["plan_id"])
                    elif c.name in TOOLS:
                        result = TOOLS[c.name](**args)
                    else:
                        result = {"error": f"unknown tool {c.name}"}
                except Exception as e:  # noqa: BLE001 - the model sees the failure and can correct itself
                    result = {"error": f"{type(e).__name__}: {e}"}
                steps.append({"tool": c.name, "args": args, "error": result.get("error")})
                outputs.append({"type": "function_call_output", "call_id": c.call_id,
                                "output": json.dumps(result, default=str)})
            resp = self.openai.responses.create(conversation=self.conversation.id, input=outputs, extra_body=self.extra)
        return {"answer": "Stopped: too many tool rounds without an answer.", "steps": steps, "plans": plans}


def approve_and_build(session: Session, plan_id: str, approver: str, build) -> dict:
    """Called by your front end's Approve button, after you have checked that `approver` may approve builds.

    `build(tables)` is your build runner and returns a report (rows per table, orphans, acceptance results). In the
    claims-agent repo that is warehouse/synapse/build_star.py, which rebuilds each table with CETAS. It runs with its
    own identity, the only one allowed to write gold."""
    plan = PLANS[plan_id]
    if plan["session"] != session.id or plan["status"] != "awaiting_approval":
        raise ValueError("plan is not awaiting approval in this session")
    plan.update(status="approved", approved_by=approver)
    report = build(plan["tables"])
    plan.update(status="built", report=report)
    return session.ask(f"[App] Plan {plan_id} was approved by {approver} and built. Build report:\n"
                       f"{json.dumps(report, default=str)}\nContinue with phase 9 (validate) and phase 10 (hand off).")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "create":
        print(create())
    elif cmd == "chat" and len(sys.argv) > 2:
        r = Session().ask(" ".join(sys.argv[2:]))
        print(r["answer"])
        for p in r["plans"]:
            print(f"\nPlan {p} is awaiting approval:\n{PLANS[p]['plan_markdown']}")
    else:
        sys.exit(__doc__)
