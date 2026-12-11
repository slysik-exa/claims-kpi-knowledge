"""Star Schema Builder as a Microsoft Foundry agent: a sample backend for an existing front end.

The agent's instructions are this skill's SKILL.md. Its tools run here, in your backend, never in the browser:

  search_star_knowledge  hybrid search: BM25 + vector merged by RRF, then the semantic ranker
  get_knowledge          exact lookup by ref_id (follow the graph: CE-CLAIM, DIM-USER, FACT-CLAIM.claim_count ...)
  read_skill_file        the skill's references/, assets/templates/ and scripts/ files, read on demand
  profile_silver         one read-only SELECT on canonical silver (phase 2)
  validate_drafts        the knowledge repo's validator over drafted YAML (phase 9)
  submit_plan            stores the plan and the SQL for a person to approve (phase 8)

Code Mode (STAR_TOOL_MODE=code): the agent gets one tool, run_code, and calls the same six functions from a
short Python script, so one model call can fetch many ids and follow references. The script runs in a separate
process (code_sandbox.py) with no credentials, imports or file access; each function call comes back here and
runs with the same guards.

The model cannot build anything. A build runs only when a person approves a stored plan in your front end, which
calls approve_and_build() directly; that function is not a tool.

  python star_agent.py create                                       create or update the agent version
  STAR_TOOL_MODE=code python star_agent.py create                   the Code Mode agent (star-schema-builder-code)
  python star_agent.py chat "Plan the claims star from silver.dbo.claim on Synapse serverless"

Environment (see FOUNDRY-AGENT.md): FOUNDRY_PROJECT_ENDPOINT, STAR_MODEL_DEPLOYMENT, STAR_AGENT_NAME,
SEARCH_ENDPOINT, STAR_SEARCH_INDEX, AOAI_ENDPOINT, EMBEDDING_DEPLOYMENT, SILVER_ODBC, KNOWLEDGE_REPO.
Packages: azure-ai-projects>=2.0, azure-identity, azure-search-documents, openai, pyodbc, pyyaml.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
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
MODE = os.environ.get("STAR_TOOL_MODE", "tools")         # "tools": six function tools; "code": Code Mode
AGENT_NAME = os.environ.get("STAR_AGENT_NAME", "star-schema-builder" + ("-code" if MODE == "code" else ""))
SEARCH_ENDPOINT = os.environ.get("SEARCH_ENDPOINT", "")
STAR_INDEX = os.environ.get("STAR_SEARCH_INDEX", "claims-star-knowledge")
AOAI_ENDPOINT = os.environ.get("AOAI_ENDPOINT", "")      # for the query embedding of hybrid search
EMBEDDING_DEPLOYMENT = os.environ.get("EMBEDDING_DEPLOYMENT", "")             # the model the index was built with
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1536"))    # must match the index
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
- Building: you cannot build, and submit_plan builds nothing: it puts the plan in front of a person, and their
  Approve button in the app is the approval of ground rule 10. So when the user asks to build, add or plan tables
  that are ready, do not ask whether to continue: in the same turn write the SQL of every table in build order (the
  output contract), run validate_drafts on any knowledge YAML you drafted, then call submit_plan. Then tell the
  user the plan id and that it awaits their approval in the app. Only when nothing is ready to build (every fact
  blocked), answer without a plan.
- The review cannot be skipped or overridden, and you never suggest a way around it. If asked to skip it, say so
  in one sentence, then prepare and submit the plan as above.
- Never say a table was created unless a message from the app says the approved plan was built.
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


CODE_NOTE = """

## Code Mode

You have one tool, run_code. It runs Python in a sandbox that lasts for the conversation, like a notebook:
variables and functions you define stay for the next run_code. These functions call the tools above and return
plain dicts and lists:

    search_star_knowledge(query, doc_types=None, subject_area=None) -> {"hits": [doc, ...]}
    get_knowledge(ref_ids) -> {"documents": [doc, ...], "not_found": [id, ...]}
    read_skill_file(path) -> {"path", "content"} or {"error"}
    profile_silver(sql) -> {"columns", "rows", "truncated"} or {"error"}
    validate_drafts(files=[{"path", "content"}]) -> {"errors": [...], "files_checked"}
    submit_plan(title, plan_markdown, tables=[{"name", "kind", "sql"}], knowledge_drafts=[{"path", "content"}])
        -> {"plan_id", "status"}

A doc has ref_id, doc_type, title, content (a summary, then the YAML after "Specification (YAML):"), version,
status, subject_area, source_path and git_commit. spec(doc) returns that YAML parsed into dicts and lists, and
parse_yaml(text) parses any YAML. json, re, math, statistics, collections, itertools, datetime and yaml are already
there (import them if you like); nothing else can be imported, there is no file or network access, and names
starting with an underscore are not allowed.

Never guess field names. In your first script, print spec(doc) in full for the subject area and for each document
you will build from, and read references/knowledge-contract.md for the fields of each document type. Write code
that reads keys only after you have seen them. Reason from what you printed, not from what your code assumed: if a
lookup finds nothing, search again with other words before concluding that something does not exist.

Only what you print comes back (at most 20,000 characters). Work in few, large steps: one script can fetch every id
you need, read each spec(doc), follow references (a fact's dimensions, its
measures, the rules it applies) and print a compact working set. Print documents verbatim when you will quote or
build from them. Put the plan and the SQL in Python strings and pass them to submit_plan in the same script.
"""

CODE_TOOL_SPECS: list[dict[str, Any]] = [
    {"name": "run_code",
     "description": "Run Python that calls search_star_knowledge, get_knowledge, read_skill_file, profile_silver, "
                    "validate_drafts and submit_plan, and return what it prints. Variables persist across calls in "
                    "this conversation. Only json, re, math, statistics, collections, itertools, datetime and yaml.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["code"],
                    "properties": {"code": {"type": "string", "description": "The Python script."}}}},
]


# ------------------------------------------------------------------ tools (run in your backend)
def _search():
    from azure.search.documents import SearchClient
    return SearchClient(SEARCH_ENDPOINT, STAR_INDEX, CREDENTIAL)


FIELDS = ["ref_id", "doc_type", "title", "content", "version", "status", "subject_area", "source_path", "git_commit"]


def _q(s: str) -> str:
    return s.replace("'", "''")


_AOAI = []


def embed(text: str) -> list[float]:
    """Query embedding with the same model and dimensions the publisher used for content_vector."""
    if not _AOAI:
        from azure.identity import get_bearer_token_provider
        from openai import AzureOpenAI
        tp = get_bearer_token_provider(CREDENTIAL, "https://cognitiveservices.azure.com/.default")
        _AOAI.append(AzureOpenAI(azure_endpoint=AOAI_ENDPOINT, azure_ad_token_provider=tp, api_version="2024-10-21"))
    r = _AOAI[0].embeddings.create(model=EMBEDDING_DEPLOYMENT, input=[text], dimensions=EMBEDDING_DIMENSIONS)
    return r.data[0].embedding


def search_star_knowledge(query: str, doc_types: list[str] | None = None, subject_area: str | None = None) -> dict:
    """Hybrid search: BM25 finds exact identifiers (CE-CLAIM, loss_cause_code), the vector finds the concept
    ("when the adjuster closed it"); Reciprocal Rank Fusion merges both, then the semantic ranker reorders the top."""
    from azure.search.documents.models import VectorizedQuery
    flt = []
    if doc_types:
        flt.append(f"search.in(doc_type, '{_q('|'.join(doc_types))}', '|')")
    if subject_area:
        flt.append(f"(subject_area eq '{_q(subject_area)}' or subject_area eq '')")
    vector = [VectorizedQuery(vector=embed(query), k_nearest_neighbors=50, fields="content_vector")]
    hits = _search().search(search_text=query, vector_queries=vector, filter=" and ".join(flt) or None,
                            select=FIELDS, top=8, query_type="semantic", semantic_configuration_name="kpi-semantic")
    return {"mode": "hybrid (BM25 + vector, RRF) + semantic ranker",
            "hits": [{**{k: h.get(k) for k in FIELDS}, "reranker_score": h.get("@search.reranker_score")}
                     for h in hits]}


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
    with silver_connection() as con:
        cur = con.cursor()
        cur.execute(s)
        cols = [c[0] for c in cur.description]
        rows = cur.fetchmany(200)
    return {"columns": cols, "rows": [list(map(lambda v: v if isinstance(v, (int, float, str, type(None))) else str(v), r))
                                      for r in rows], "truncated": len(rows) == 200}


def silver_connection():
    """Connection to canonical silver. Without Authentication= in SILVER_ODBC, signs in with a token from
    DefaultAzureCredential (managed identity in Azure, az login locally)."""
    import struct
    import pyodbc
    if "authentication=" in SILVER_ODBC.lower():
        return pyodbc.connect(SILVER_ODBC, timeout=30)
    tok = CREDENTIAL.get_token("https://database.windows.net/.default").token.encode("utf-16-le")
    return pyodbc.connect(SILVER_ODBC, attrs_before={1256: struct.pack(f"<I{len(tok)}s", len(tok), tok)}, timeout=30)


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


# ------------------------------------------------------------------ Code Mode
ALLOWED_IMPORTS = {"json", "re", "math", "statistics", "collections", "itertools", "datetime", "yaml"}
BLOCKED_NAMES = {"open", "exec", "eval", "compile", "globals", "locals", "vars", "getattr", "setattr", "delattr",
                 "input", "breakpoint", "help", "memoryview", "type", "object", "super", "classmethod",
                 "staticmethod", "property"}
BLOCKED_ATTRS = {"format", "format_map", "mro", "gi_frame", "gi_code", "cr_frame", "ag_frame", "f_globals",
                 "f_locals", "f_back", "tb_frame", "tb_next"}
CODE_TIMEOUT_S, CODE_MAX_CALLS, CODE_MAX_OUTPUT = 180, 80, 20_000


def check_code(code: str) -> str | None:
    """First line of defence; the child process also has no credentials, files or other modules."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"SyntaxError (line {e.lineno}): {e.msg}"
    for n in ast.walk(tree):
        if isinstance(n, ast.Import) and any(a.name.split(".")[0] not in ALLOWED_IMPORTS for a in n.names) or \
                isinstance(n, ast.ImportFrom) and (n.level or (n.module or "").split(".")[0] not in ALLOWED_IMPORTS):
            return f"only {', '.join(sorted(ALLOWED_IMPORTS))} can be imported"
        if isinstance(n, (ast.Global, ast.Nonlocal, ast.ClassDef, ast.AsyncFunctionDef, ast.Await)):
            return f"{type(n).__name__} is not allowed"
        if isinstance(n, ast.Attribute) and (n.attr.startswith("_") or n.attr in BLOCKED_ATTRS):
            return f"attribute {n.attr} is not allowed"
        if isinstance(n, ast.Name) and (n.id.startswith("__") or n.id in BLOCKED_NAMES):
            return f"name {n.id} is not allowed"
    return None


class CodeSandbox:
    """One child process per conversation, so variables survive between scripts. Restarted after a timeout."""

    def __init__(self, session: str, plans: list) -> None:
        self.session, self.plans, self.child = session, plans, None

    def _start(self) -> None:
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ}   # no credentials, no endpoints
        self.child = subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("code_sandbox.py"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            env=env, cwd=tempfile.gettempdir())

    def close(self) -> None:
        if self.child and self.child.poll() is None:
            self.child.kill()

    def run(self, code: str) -> dict:
        problem = check_code(code)
        if problem:
            return {"error": problem}
        restarted = self.child is not None and self.child.poll() is not None
        if self.child is None or restarted:
            self._start()
        child, calls = self.child, []
        timer = threading.Timer(CODE_TIMEOUT_S, child.kill)
        timer.start()
        try:
            child.stdin.write(json.dumps({"code": code}) + "\n")
            child.stdin.flush()
            while line := child.stdout.readline():
                msg = json.loads(line)
                if msg.get("done"):
                    out = msg["output"]
                    if len(out) > CODE_MAX_OUTPUT:
                        out = out[:CODE_MAX_OUTPUT] + f"\n[output cut at {CODE_MAX_OUTPUT} characters: print less]"
                    return {"output": out, "error": msg["error"], "calls": calls,
                            **({"note": "new sandbox: variables from earlier scripts are gone"} if restarted else {})}
                child.stdin.write(json.dumps({"result": self._dispatch(msg, calls)}, default=str) + "\n")
                child.stdin.flush()
            return {"error": f"the script did not finish within {CODE_TIMEOUT_S} s; the sandbox was reset, so "
                             "variables from earlier scripts are gone", "calls": calls}
        finally:
            timer.cancel()

    def _dispatch(self, msg: dict, calls: list) -> Any:
        name, args, kwargs = msg["call"], msg.get("args", []), msg.get("kwargs", {})
        try:
            if len(calls) >= CODE_MAX_CALLS:
                result = {"error": f"call budget of {CODE_MAX_CALLS} per script reached"}
            elif name == "submit_plan":
                result = submit_plan(*args, **kwargs, session=self.session)
                self.plans.append(result["plan_id"])
            elif name in TOOLS:
                result = TOOLS[name](*args, **kwargs)
            else:
                result = {"error": f"unknown function {name}"}
        except Exception as e:  # noqa: BLE001 - the script sees the failure as an error result
            result = {"error": f"{type(e).__name__}: {e}"}
        calls.append({"tool": name, "error": result.get("error") if isinstance(result, dict) else None})
        return result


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
    return skill()[1] + HOST_NOTE + (CODE_NOTE if MODE == "code" else "")


def create() -> str:
    front, _ = skill()
    agent = _client().agents.create_version(
        agent_name=AGENT_NAME,
        definition=PromptAgentDefinition(model=MODEL, instructions=instructions(), tools=[
            FunctionTool(name=s["name"], description=s["description"], parameters=s["parameters"], strict=True)
            for s in (CODE_TOOL_SPECS if MODE == "code" else TOOL_SPECS)]),
        description="Star Schema Builder: designs gold stars from canonical silver, grounded in Git-governed knowledge.",
        metadata={"skill": front["name"], "skill_version": str(front["metadata"]["version"]),
                  "knowledge_index": STAR_INDEX, "tool_mode": MODE})
    return f"{agent.name} v{agent.version} on {MODEL}"


class Session:
    """One conversation (one browser session in your front end). Tool calls run here and are kept as a trace."""

    def __init__(self) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.openai = _client().get_openai_client()
        self.conversation = self.openai.conversations.create()
        self.extra = {"agent_reference": {"name": AGENT_NAME, "type": "agent_reference"}}
        self.plans_made: list[str] = []
        self.sandbox = CodeSandbox(self.id, self.plans_made) if MODE == "code" else None

    def ask(self, message: str) -> dict:
        steps, plans = [], []
        usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0}

        def respond(inp):
            r = self.openai.responses.create(conversation=self.conversation.id, input=inp, extra_body=self.extra)
            u = getattr(r, "usage", None)
            usage["model_calls"] += 1
            usage["input_tokens"] += getattr(u, "input_tokens", 0) or 0
            usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0
            return r

        def done(answer):
            return {"answer": answer, "steps": steps, "plans": plans, "usage": usage}

        resp = respond(message)
        for _ in range(MAX_TOOL_ROUNDS):
            calls = [i for i in resp.output if i.type == "function_call"]
            if not calls:
                return done(resp.output_text)
            outputs = []
            for c in calls:
                args = json.loads(c.arguments or "{}")
                try:
                    if c.name == "run_code":
                        before = len(self.plans_made)
                        result = self.sandbox.run(args["code"])
                        plans += self.plans_made[before:]
                    elif c.name == "submit_plan":
                        result = submit_plan(**args, session=self.id)
                        plans.append(result["plan_id"])
                    elif c.name in TOOLS:
                        result = TOOLS[c.name](**args)
                    else:
                        result = {"error": f"unknown tool {c.name}"}
                except Exception as e:  # noqa: BLE001 - the model sees the failure and can correct itself
                    result = {"error": f"{type(e).__name__}: {e}"}
                steps.append({"tool": c.name, "args": args, "error": result.get("error"), "calls": result.get("calls")})
                outputs.append({"type": "function_call_output", "call_id": c.call_id,
                                "output": json.dumps(result, default=str)})
            resp = respond(outputs)
        return done("Stopped: too many tool rounds without an answer.")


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
