"""Validate the KPI knowledge in this repo and publish it to Azure AI Search.

This repo is the source of truth for KPI definitions, business rules, metric metadata and the glossary, and for
the star-building knowledge (canonical entity contracts, code lists, facts, dimensions, measures, metric views,
build rules, platforms, reference designs and subject areas).
The search indexes are read copies built from a commit of this repo; every index document records the commit,
the file path and a link to the file on GitHub. Two indexes, so the KPI question agent never sees build documents:
  SEARCH_INDEX       (claims-kpi-knowledge)   kpi, business_rule, table, glossary          -> answers KPI questions
  STAR_SEARCH_INDEX  (claims-star-knowledge)  star-building types + business_rule, glossary -> builds the star

    python scripts/kpi_index.py validate             # schema and reference checks on committed HEAD (every pull request)
    python scripts/kpi_index.py validate --worktree  # the same checks on the files on disk, before you commit
    python scripts/kpi_index.py publish              # build, embed and upsert the committed HEAD (runs on merge to main)
    python scripts/kpi_index.py publish --dry-run    # build and embed, do not write to the indexes

Sign-in: DefaultAzureCredential (GitHub Actions: OIDC via azure/login; laptop: az login). No keys.
Settings (environment): SEARCH_ENDPOINT, SEARCH_INDEX, STAR_SEARCH_INDEX, AOAI_ENDPOINT, EMBEDDING_DEPLOYMENT, EMBEDDING_DIMENSIONS,
PUBLISH_STATUSES, SOURCE_REPO_URL.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
SEARCH_ENDPOINT = os.environ.get("SEARCH_ENDPOINT", "https://testinscopilotsearch.search.windows.net")
SEARCH_INDEX = os.environ.get("SEARCH_INDEX") or "claims-kpi-knowledge"
STAR_SEARCH_INDEX = os.environ.get("STAR_SEARCH_INDEX") or "claims-star-knowledge"
AOAI_ENDPOINT = os.environ.get("AOAI_ENDPOINT", "https://idp-test-foundry001.openai.azure.com")
EMBEDDING_DEPLOYMENT = os.environ.get("EMBEDDING_DEPLOYMENT", "text-embedding-3-large-103781")
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1536"))
PUBLISH_STATUSES = [s.strip() for s in os.environ.get("PUBLISH_STATUSES", "approved,draft").split(",") if s.strip()]

REQUIRED = {
    "kpis/": ["id", "name", "version", "status", "kind", "unit", "definition", "formula", "sql_reference", "certified"],
    "business_rules/": ["id", "title", "version", "status", "rule"],
    "metrics/": ["id", "title", "version", "status", "tables"],
    "glossary/": ["id", "title", "version", "status", "terms"],
    # star-building knowledge (read by the Star Schema Builder, not by the KPI question agent)
    "subject_areas/": ["id", "title", "version", "status", "owner", "subject_area", "business_processes", "bus_matrix"],
    "canonical/": ["id", "title", "version", "status", "owner", "subject_area", "entity", "silver_table", "grain",
                   "business_key", "acord", "columns"],
    "code_lists/": ["id", "title", "version", "status", "owner", "subject_area", "lists"],
    "dimensions/": ["id", "title", "version", "status", "owner", "subject_area", "gold_name", "grain", "business_key",
                    "surrogate_key", "scd_type", "unknown_member", "acord", "attributes"],
    "facts/": ["id", "title", "version", "status", "owner", "subject_area", "gold_name", "fact_type", "grain",
               "grain_source", "readiness", "dimensions", "measures"],
    "metric_views/": ["id", "title", "version", "status", "owner", "subject_area", "gold_name", "facts", "measures"],
    "build_rules/": ["id", "title", "version", "status", "owner", "severity", "rule"],
    "platforms/": ["id", "title", "version", "status", "owner", "engine", "constraints"],
    "reference_designs/": ["id", "title", "version", "status", "owner", "repository", "design_file"],
}
QA_TYPES = ("kpi", "business_rule", "table", "glossary")
BUILD_TYPES = ("subject_area", "canonical_entity", "code_list", "dimension", "fact", "measure", "metric_view",
               "build_rule", "platform", "reference_design", "kpi_requirement", "business_rule", "glossary",
               "build_glossary")
DOC_TYPES = tuple(dict.fromkeys(QA_TYPES + BUILD_TYPES))
INDEXES = {SEARCH_INDEX: QA_TYPES, STAR_SEARCH_INDEX: BUILD_TYPES}

# allowed values in the star-building documents
COLUMN_ROLES = ("business_key", "foreign_key", "source_id", "attribute", "code", "flag", "date", "measure_source",
                "free_text", "audit")
CLASSIFICATIONS = ("public", "internal", "sensitive", "pii")
GOLD_USES = ("dimension_attribute", "foreign_key", "fact_date", "measure", "degenerate", "candidate", "exclude")
ACORD_FITS = ("exact", "approximate", "missing")
FACT_TYPES = ("transaction", "periodic_snapshot", "accumulating_snapshot", "factless")
READINESS = ("built", "ready", "blocked")
ADDITIVITY = ("additive", "semi_additive", "non_additive")
JOINS = ("inner", "left_unknown")
PII_STATUS = ("open", "approved", "rejected")
LABELS_STATUS = ("missing", "partial", "complete")
# expected container type of fields the checks walk; a wrong shape is reported instead of crashing
SHAPES = {"columns": list, "relationships": list, "attributes": list, "roles": list, "dimensions": list,
          "measures": list, "milestones": list, "derived_columns": list, "degenerate_dimensions": list,
          "dq_flags": list, "lists": list, "business_processes": list, "bus_matrix": dict, "unknown_member": dict,
          "grain_source": dict, "readiness": dict, "requires": dict, "acord": dict, "certified": dict}
ANCHOR_JOIN_MIN = 0.95  # DR-013


# ------------------------------------------------------------------ Git
def git(*args: str, repo: Path = REPO) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          check=True).stdout


def repo_url(repo: Path = REPO) -> str:
    url = os.environ.get("SOURCE_REPO_URL", "")
    if not url:
        try:
            url = git("remote", "get-url", "origin", repo=repo).strip()
        except subprocess.CalledProcessError:
            return ""
    url = re.sub(r"^git@github\.com:", "https://github.com/", url)
    return re.sub(r"\.git$", "", url)


def _meta(sha: str, repo: Path = REPO) -> dict:
    meta = dict(zip(["commit", "author", "committed_at", "subject"],
                    git("log", "-1", "--format=%H%n%an%n%cI%n%s", sha, repo=repo).strip().split("\n", 3)))
    meta.update(short=sha[:7], repo_url=repo_url(repo), dirty=bool(git("status", "--porcelain", repo=repo).strip()))
    return meta


def head(repo: Path = REPO, ref: str = "HEAD") -> tuple[dict, dict[str, dict]]:
    """Committed YAML at a ref (uncommitted edits are never published) plus commit metadata."""
    sha = git("rev-parse", ref, repo=repo).strip()
    meta = _meta(sha, repo)
    files = {p: yaml.safe_load(git("show", f"{sha}:{p}", repo=repo))
             for p in git("ls-tree", "-r", "--name-only", sha, repo=repo).split()
             if p.endswith((".yaml", ".yml")) and p.split("/")[0] + "/" in REQUIRED}
    return meta, files


def worktree(repo: Path = REPO) -> tuple[dict, dict[str, dict]]:
    """YAML as it is on disk, including uncommitted edits. For validate only; never published."""
    meta = _meta(git("rev-parse", "HEAD", repo=repo).strip(), repo)
    meta.update(short=meta["short"] + "+worktree")
    files = {f.relative_to(repo).as_posix(): yaml.safe_load(f.read_text(encoding="utf-8"))
             for folder in REQUIRED for f in sorted((repo / folder).rglob("*")) if f.suffix in (".yaml", ".yml")}
    return meta, files


def metric_layer(use_worktree: bool, repo: Path = REPO):
    """The metric layer (library, metric specs, binding, model; see metric_compiler.py) at HEAD or on disk."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import metric_compiler as M
    sha = git("rev-parse", "HEAD", repo=repo).strip()

    def read(path: str) -> str | None:
        if use_worktree:
            f = repo / path
            return f.read_text(encoding="utf-8") if f.exists() else None
        try:
            return git("show", f"{sha}:{path}", repo=repo)
        except subprocess.CalledProcessError:
            return None
    return M, M.load_layer(read, commit=sha)


# ------------------------------------------------------------------ validate
def validate(files: dict[str, dict]) -> list[str]:
    errors, seen = [], {}
    for path, doc in sorted(files.items()):
        folder = path.split("/")[0] + "/"
        missing = [f for f in REQUIRED[folder] if f not in (doc or {})]
        if missing:
            errors.append(f"{path}: missing {', '.join(missing)}")
            continue
        if doc["id"] in seen:
            errors.append(f"{path}: duplicate id {doc['id']} (also in {seen[doc['id']]})")
        seen[doc["id"]] = path
        if doc["status"] not in ("draft", "approved", "retired"):
            errors.append(f"{path}: status must be draft | approved | retired")
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(doc["version"])):
            errors.append(f"{path}: version must be MAJOR.MINOR.PATCH")
        if folder == "kpis/":
            sql = doc["sql_reference"]
            if not re.search(r"\bgold\.claims_\w+", sql):
                errors.append(f"{path}: sql_reference must read gold.claims_* objects")
            if re.search(r"\b(bronze|silver|metadata|sys)\s*\.", sql, re.I):
                errors.append(f"{path}: sql_reference may read only the gold star")
            if doc["kind"] not in ("period", "as_of"):
                errors.append(f"{path}: kind must be period | as_of")
            for r in doc.get("business_rules", []):
                if not any(d and d.get("id") == r for p, d in files.items() if p.startswith("business_rules/")):
                    errors.append(f"{path}: business rule {r} does not exist")
            for f in ("object", "column"):
                if f not in doc["certified"]:
                    errors.append(f"{path}: certified.{f} is required")
    bad = {e.split(":")[0] for e in errors}
    try:
        errors += validate_star({p: d for p, d in files.items() if p not in bad})
    except Exception as e:  # a shape the checks did not foresee: report it, do not crash the pull request check
        errors.append(f"star checks stopped on malformed input: {type(e).__name__}: {e}")
    return errors


def _shape_errors(path: str, d: dict) -> list[str]:
    out = []
    for k, t in SHAPES.items():
        never_empty = k in ("readiness", "grain_source", "unknown_member", "requires", "certified", "acord")
        if k in d and (d[k] is not None or never_empty) and not isinstance(d[k], t):
            out.append(f"{path}: {k} must be a {t.__name__}")
    for k in ("synonyms", "keywords"):
        if isinstance(d.get(k), list) and not all(isinstance(x, str) for x in d[k]):
            bad = [x for x in d[k] if not isinstance(x, str)]
            out.append(f"{path}: every {k} entry must be text; quote {', '.join(map(repr, bad))} in the YAML")
    for k in ("columns", "attributes", "dimensions", "measures", "milestones", "lists", "business_processes"):
        if k == "dimensions" and path.startswith("reference_designs/"):
            continue  # a list of DIM ids there
        if isinstance(d.get(k), list) and not all(isinstance(x, dict) for x in d[k]):
            out.append(f"{path}: every item of {k} must be a mapping")
    return out


def pii_open(files: dict[str, dict]) -> list[str]:
    """Columns and attributes kept in gold on an open PII decision: warnings for the summary, not errors."""
    out = []
    for path, d in sorted(files.items()):
        for c in (d or {}).get("columns", []) + (d or {}).get("attributes", []):
            pd = c.get("pii_decision") if isinstance(c, dict) else None
            if isinstance(pd, dict) and pd.get("status") == "open":
                out.append(f"{d['id']}.{c.get('name')}")
    return out


def validate_star(files: dict[str, dict]) -> list[str]:
    """Allowed values and cross references of the star-building knowledge, plus KPI requires blocks."""
    errs: list[str] = []
    for path, d in sorted(files.items()):
        errs += _shape_errors(path, d)
    if errs:
        return errs
    by: dict[str, dict[str, tuple[str, dict]]] = {}
    for path, d in files.items():
        by.setdefault(path.split("/")[0], {})[d["id"]] = (path, d)
    ce = {i: {c.get("name") for c in d.get("columns", [])} for i, (_, d) in by.get("canonical", {}).items()}
    code_lists = {f"{d['id']}.{x['name']}" for _, d in by.get("code_lists", {}).values() for x in d.get("lists", [])}
    dims, facts, kpis = by.get("dimensions", {}), by.get("facts", {}), by.get("kpis", {})
    mvs, plats, rds = by.get("metric_views", {}), by.get("platforms", {}), by.get("reference_designs", {})
    known = {"DR": set(by.get("build_rules", {})), "BR": set(by.get("business_rules", {}))}

    def enum(path: str, value, allowed: tuple, field: str) -> None:
        if value not in allowed:
            errs.append(f"{path}: {field} must be one of {' | '.join(map(str, allowed))} (got {value!r})")

    def refs(path: str, ids, pool, kind: str) -> None:
        for i in ids or []:
            if i not in pool:
                errs.append(f"{path}: unknown {kind} {i}")

    def ce_refs(path: str, text, where: str) -> None:
        for ent, col in re.findall(r"\b(CE-[A-Z]+(?:-[A-Z]+)*)\.([a-z][a-z0-9_]*)", str(text or "")):
            if ent not in ce:
                errs.append(f"{path}: {where} names unknown canonical entity {ent}")
            elif col not in ce[ent]:
                errs.append(f"{path}: {where} names {ent}.{col}, which is not a column of {ent}")

    def pii_check(path: str, item: dict, where: str, in_gold: bool) -> None:
        pd = item.get("pii_decision")
        if pd is not None:
            if not isinstance(pd, dict):
                errs.append(f"{path}: {where} pii_decision must be a mapping {{status, keep_in_gold, decision, approved_by}}")
                return
            enum(path, pd.get("status"), PII_STATUS, f"{where} pii_decision.status")
            if pd.get("status") == "approved" and not pd.get("approved_by"):
                errs.append(f"{path}: {where} pii_decision approved without approved_by (DR-009)")
            if pd.get("status") == "rejected" and in_gold:
                errs.append(f"{path}: {where} pii_decision is rejected but the column reaches gold (DR-009)")
        elif in_gold and item.get("classification") in ("pii", "sensitive"):
            errs.append(f"{path}: {where} is {item['classification']} and reaches gold without a pii_decision (DR-009)")

    def acord_check(path: str, a, where: str) -> None:
        enum(path, (a or {}).get("fit"), ACORD_FITS, f"{where}acord.fit")
        if (a or {}).get("fit") == "exact" and not a.get("reviewed_by"):
            errs.append(f"{path}: {where}acord fit exact needs reviewed_by (DR-006)")

    def rule_refs(path: str, ids) -> None:
        for r in ids or []:
            if r not in known.get(str(r)[:2], set()):
                errs.append(f"{path}: unknown rule {r}")

    for i, (path, d) in by.get("code_lists", {}).items():
        for x in d["lists"]:
            enum(path, x.get("labels_status"), LABELS_STATUS, f"list {x.get('name')} labels_status")
    gold_names: dict[str, str] = {}
    for folder in ("dimensions", "facts", "metric_views"):
        for i, (path, d) in by.get(folder, {}).items():
            g = str(d["gold_name"]).split(".")[-1]
            if g in gold_names:
                errs.append(f"{path}: gold_name {g} is also used by {gold_names[g]}")
            gold_names[g] = path

    # canonical entity contracts
    for i, (path, d) in by.get("canonical", {}).items():
        names = [c.get("name") for c in d["columns"]]
        if len(names) != len(set(names)):
            errs.append(f"{path}: duplicate column names")
        if d["business_key"] not in names:
            errs.append(f"{path}: business_key {d['business_key']} is not a column")
        acord_check(path, d["acord"], "")
        for c in d["columns"]:
            where = f"column {c.get('name')}"
            missing = [f for f in ("name", "type", "meaning", "role", "classification") if f not in c]
            if missing:
                errs.append(f"{path}: {where} missing {', '.join(missing)}")
                continue
            enum(path, c["role"], COLUMN_ROLES, f"{where} role")
            enum(path, c["classification"], CLASSIFICATIONS, f"{where} classification")
            use = (c.get("gold") or {}).get("use")
            if use is not None:
                enum(path, use, GOLD_USES, f"{where} gold.use")
            if c.get("code_list") and c["code_list"] not in code_lists:
                errs.append(f"{path}: {where} code_list {c['code_list']} does not exist")
            pii_check(path, c, where, use not in (None, "exclude", "candidate"))
            if c["role"] == "business_key" and use == "foreign_key":
                errs.append(f"{path}: {where} is the business key and cannot be a fact foreign key")
            if "acord" in c:
                acord_check(path, c["acord"], f"{where} ")
        for r in d.get("relationships", []):
            if r.get("column") not in names:
                errs.append(f"{path}: relationship column {r.get('column')} is not a column")
            ce_refs(path, r.get("references"), f"relationship {r.get('column')}")

    # dimensions
    for i, (path, d) in dims.items():
        enum(path, d["scd_type"], (0, 1, 2), "scd_type")
        if (d["unknown_member"] or {}).get("key") != -1:
            errs.append(f"{path}: unknown_member.key must be -1 (DR-004)")
        if "build_state" in d:
            enum(path, d["build_state"], ("built", "planned"), "build_state")
        acord_check(path, d["acord"], "")
        refs(path, d.get("source_entities"), ce, "canonical entity")
        names = [a.get("name") for a in d["attributes"]]
        if len(names) != len(set(names)):
            errs.append(f"{path}: duplicate attribute names")
        for a in d["attributes"]:
            if "type" not in a:
                errs.append(f"{path}: attribute {a.get('name')} has no type (DR-015)")
            ce_refs(path, a.get("source"), f"attribute {a.get('name')} source")
            if a.get("code_list") and a["code_list"] not in code_lists:
                errs.append(f"{path}: attribute {a.get('name')} code_list {a['code_list']} does not exist")
            pii_check(path, a, f"attribute {a.get('name')}", True)
        for r in d.get("roles", []):
            ce_refs(path, r.get("source"), f"role {r.get('role')} source")
        rule_refs(path, d.get("rules"))

    # facts and their measures
    fact_cols: dict[str, set] = {}
    blocked_cols: dict[str, set] = {}
    for i, (path, d) in facts.items():
        enum(path, d["fact_type"], FACT_TYPES, "fact_type")
        gs = d["grain_source"] or {}
        if gs.get("entity") not in ce:
            errs.append(f"{path}: grain_source.entity {gs.get('entity')} is not a canonical entity")
        elif gs.get("key") not in ce[gs["entity"]]:
            errs.append(f"{path}: grain_source.key {gs.get('key')} is not a column of {gs['entity']}")
        state = (d["readiness"] or {}).get("state")
        enum(path, state, READINESS, "readiness.state")
        if state == "blocked" and not d["readiness"].get("blockers"):
            errs.append(f"{path}: a blocked fact must list its blockers")
        cols, fks, blocked, seen_dims = set(), [], set(), {}
        for x in d["dimensions"]:
            seen_dims.setdefault(x.get("dimension"), []).append(x.get("role"))
            if x.get("state") == "blocked" or x.get("source") == "missing":
                blocked.add(x.get("fk"))
            if x.get("required") and x.get("join", "inner") != "inner":
                errs.append(f"{path}: required join to {x.get('dimension')} must be inner (DR-013)")
            if x.get("dimension") not in dims:
                errs.append(f"{path}: unknown dimension {x.get('dimension')}")
            fks.append(x.get("fk"))
            cols.add(x.get("fk"))
            ce_refs(path, x.get("source"), f"dimension {x.get('dimension')} source")
            if "join" in x:
                enum(path, x["join"], JOINS, f"dimension {x.get('dimension')} join")
            m = re.match(r"\s*(\d+)\s*/\s*(\d+)", str(x.get("profile", "")))
            if x.get("required") and m and int(m[2]) and int(m[1]) / int(m[2]) < ANCHOR_JOIN_MIN and state != "blocked":
                errs.append(f"{path}: required join to {x['dimension']} matches {m[1]}/{m[2]}, below "
                            f"{ANCHOR_JOIN_MIN:.0%}; readiness must be blocked (DR-013)")
        dup = sorted({f for f in fks if fks.count(f) > 1})
        if dup:
            errs.append(f"{path}: foreign key used twice: {', '.join(map(str, dup))}")
        for dim, roles in seen_dims.items():
            if len(roles) > 1 and (None in roles or len(set(roles)) < len(roles)):
                errs.append(f"{path}: {dim} is joined more than once, so each use needs its own role (DR-007)")
        date_fks = {x.get("fk") for x in d["dimensions"] if x.get("dimension") == "DIM-DATE"}
        for ms in d.get("milestones", []):
            if ms.get("source") == "missing":
                continue  # a planned milestone: not a column until silver has it
            cols |= {ms.get("timestamp_column"), ms.get("date_key")}
            ce_refs(path, ms.get("source"), f"milestone {ms.get('name')}")
            if ms.get("date_key") and ms["date_key"] not in date_fks:
                errs.append(f"{path}: milestone {ms.get('name')} date key {ms['date_key']} has no DIM-DATE role (DR-005)")
        names = []
        for m in d["measures"]:
            missing = [f for f in ("name", "expression", "additivity") if f not in m]
            if missing:
                errs.append(f"{path}: measure {m.get('name')} missing {', '.join(missing)} (DR-008)")
                continue
            names.append(m["name"])
            if m.get("state") == "blocked":
                blocked.add(m["name"])
            if "type" not in m:
                errs.append(f"{path}: measure {m['name']} needs a type (DR-015)")
            enum(path, m["additivity"], ADDITIVITY, f"measure {m['name']} additivity")
            if m["additivity"] == "semi_additive" and not m.get("non_additive_over"):
                errs.append(f"{path}: semi_additive measure {m['name']} needs non_additive_over (DR-008)")
            if m["additivity"] == "non_additive" and not m.get("aggregate_with"):
                errs.append(f"{path}: non_additive measure {m['name']} needs aggregate_with (DR-008)")
            for sc in m.get("source_columns", []):
                ce_refs(path, sc, f"measure {m['name']}")
        if len(names) != len(set(names)):
            errs.append(f"{path}: duplicate measure names")
        cols |= set(names)
        cols |= {x.get("name") for x in d.get("derived_columns", []) + d.get("degenerate_dimensions", [])
                 + d.get("dq_flags", [])}
        blocked |= {x.get("name") for x in d.get("derived_columns", []) if x.get("state") == "blocked"}
        for x in d.get("degenerate_dimensions", []):
            ce_refs(path, x.get("source"), f"degenerate dimension {x.get('name')}")
        refs(path, d.get("unlocks_kpis"), kpis, "KPI")
        for k in d.get("unlocks_kpis") or []:
            if k in kpis and (kpis[k][1].get("requires") or {}).get("fact") not in (None, i):
                errs.append(f"{path}: unlocks {k}, but {k} requires {kpis[k][1]['requires']['fact']}")
        rule_refs(path, d.get("rules_applied"))
        fact_cols[i] = cols
        blocked_cols[i] = blocked

    # KPI requires (optional on drafts, required to approve)
    for i, (path, d) in kpis.items():
        rq = d.get("requires")
        if not rq:
            if d["status"] == "approved":
                errs.append(f"{path}: an approved KPI must declare requires (DR-016)")
            continue
        f = rq.get("fact")
        if f not in facts:
            errs.append(f"{path}: requires.fact {f} does not exist")
            continue
        fd = facts[f][1]
        refs(path, [m for m in rq.get("measures", []) if m not in {x.get("name") for x in fd["measures"]}],
             (), f"measure on {f}:")
        fdims = {x.get("dimension") for x in fd["dimensions"]}
        for x in rq.get("dimensions", []):
            if x not in dims:
                errs.append(f"{path}: requires dimension {x} does not exist")
            elif x not in fdims:
                errs.append(f"{path}: requires dimension {x}, which {f} does not join")
        roles = {x.get("role") for x in fd["dimensions"] if x.get("dimension") == "DIM-DATE"}
        for r in rq.get("date_roles") or ([rq["date_role"]] if rq.get("date_role") else []):
            if r not in roles:
                errs.append(f"{path}: date role {r} is not a DIM-DATE role on {f}")
        for c in rq.get("columns", []):
            if c not in fact_cols.get(f, set()):
                errs.append(f"{path}: requires column {c}, which {f} does not have")
        used = set(re.findall(r"[a-z_][a-z0-9_]*", d.get("sql_reference", ""))) & fact_cols.get(f, set())
        unlisted = used - set(rq.get("columns", [])) - set(rq.get("measures", []))
        if unlisted:
            errs.append(f"{path}: sql_reference reads {', '.join(sorted(unlisted))}, which requires does not list")
        mv = rq.get("metric_view")
        if mv and mv not in mvs:
            errs.append(f"{path}: requires.metric_view {mv} does not exist")
        elif mv:
            mvd = mvs[mv][1]
            if f not in mvd["facts"]:
                errs.append(f"{path}: metric view {mv} does not read {f}")
            if d["certified"].get("column") not in {m.get("name") for m in mvd["measures"]}:
                errs.append(f"{path}: certified column {d['certified'].get('column')} is not a measure of {mv}")
        if d["status"] == "approved":
            if fd["readiness"].get("state") == "blocked":
                errs.append(f"{path}: an approved KPI cannot depend on blocked fact {f}")
            hit = sorted((set(rq.get("columns", [])) | set(rq.get("measures", []))) & blocked_cols.get(f, set()))
            if hit:
                errs.append(f"{path}: an approved KPI cannot depend on blocked column(s) {', '.join(hit)} (DR-016)")

    # metric views
    for i, (path, d) in mvs.items():
        refs(path, d["facts"], facts, "fact")
        refs(path, [x.get("dimension") for x in d.get("dimensions", [])], dims, "dimension")
        refs(path, [m["kpi"] for m in d["measures"] if m.get("kpi")], kpis, "KPI")

    # build rules, platforms, reference designs
    for i, (path, d) in by.get("build_rules", {}).items():
        enum(path, d["severity"], ("must", "should"), "severity")
    for i, (path, d) in plats.items():
        if not d["constraints"]:
            errs.append(f"{path}: constraints must not be empty")
        rule_refs(path, d.get("rules"))
    for i, (path, d) in rds.items():
        refs(path, d.get("facts"), facts, "fact")
        refs(path, d.get("dimensions"), dims, "dimension")
        refs(path, d.get("metric_views"), mvs, "metric view")
        refs(path, [d["platform"]] if d.get("platform") else [], plats, "platform")

    # subject areas: the bus matrix must match the fact files
    for i, (path, d) in by.get("subject_areas", {}).items():
        refs(path, d.get("canonical_entities"), ce, "canonical entity")
        refs(path, d.get("code_lists"), by.get("code_lists", {}), "code list")
        refs(path, (d.get("conformed_dimensions") or []) + (d.get("local_dimensions") or []), dims, "dimension")
        refs(path, d.get("metric_views"), mvs, "metric view")
        refs(path, d.get("kpis"), kpis, "KPI")
        rule_refs(path, d.get("build_rules"))
        refs(path, [d["platform"]] if d.get("platform") else [], plats, "platform")
        refs(path, [d["reference_design"]] if d.get("reference_design") else [], rds, "reference design")
        listed = set()
        for bp in d["business_processes"]:
            f = bp.get("fact")
            listed.add(f)
            if f not in facts:
                errs.append(f"{path}: business process {bp.get('process')} names unknown fact {f}")
            elif bp.get("readiness") != facts[f][1]["readiness"].get("state"):
                errs.append(f"{path}: readiness of {f} is {facts[f][1]['readiness'].get('state')} in its file, "
                            f"{bp.get('readiness')} here")
        for f, (fp, fd) in facts.items():
            if fd.get("subject_area") == d["subject_area"] and f not in listed:
                errs.append(f"{path}: fact {f} is not in business_processes")
        for f in listed - set(d["bus_matrix"] or {}):
            errs.append(f"{path}: fact {f} has no bus_matrix row")
        for f, row in (d["bus_matrix"] or {}).items():
            if f not in facts:
                errs.append(f"{path}: bus_matrix row {f} is not a fact")
                continue
            want = {x.get("dimension") for x in facts[f][1]["dimensions"]}
            if set(row) != want:
                errs.append(f"{path}: bus_matrix row {f} lists {sorted(set(row) - want)} extra and "
                            f"{sorted(want - set(row))} missing compared with {facts[f][0]}")
    return errs


# ------------------------------------------------------------------ documents
def _key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-=]", "_", s)


def build_documents(meta: dict, files: dict[str, dict]) -> list[dict]:
    docs = []

    def add(path: str, d: dict, **doc) -> None:
        doc.update(version=d["version"], status=d["status"], subject_area=str(d.get("subject_area") or ""),
                   source_path=path, git_commit=meta["commit"],
                   git_committed_at=meta["committed_at"], source_repo=meta["repo_url"],
                   source_url=f"{meta['repo_url']}/blob/{meta['commit']}/{path}" if meta["repo_url"] else "")
        for k, v in (("synonyms", []), ("sql_reference", ""), ("kind", ""), ("unit", "")):
            doc.setdefault(k, v)
        doc["synonyms"] = [str(x) for x in doc["synonyms"] if x is not None]   # the index field is text only
        doc.setdefault("embed_text", f"{doc['title']}. {doc['content']}")
        docs.append(doc)

    for path, d in sorted(files.items()):
        if not d or d.get("status") not in PUBLISH_STATUSES:
            continue
        if path.startswith("kpis/"):
            cert = d["certified"]
            content = (f"KPI {d['id']} {d['name']} ({d['kind']} KPI, unit: {d['unit']}). Definition: {d['definition']} "
                       f"Formula: {d['formula']} Parameters: {', '.join(d.get('parameters', []))}. "
                       f"Business rules: {', '.join(d.get('business_rules', []))}. "
                       f"Synonyms: {', '.join(d.get('synonyms', []))}. "
                       f"Certified source: {cert['object']} column {cert['column']}; "
                       f"DAX measure '{cert.get('dax_measure', '')}'."
                       + (f" Open question: {d['open_question']}" if d.get("open_question") else ""))
            add(path, d, id=_key(f"kpi-{d['id']}"), doc_type="kpi", ref_id=d["id"], title=f"{d['id']} {d['name']}",
                content=content, synonyms=d.get("synonyms", []), sql_reference=d["sql_reference"], kind=d["kind"],
                unit=d["unit"],
                embed_text=f"{d['name']}. {d['definition']} {d['formula']} Also called: {', '.join(d.get('synonyms', []))}")
        elif path.startswith("business_rules/"):
            add(path, d, id=_key(f"rule-{d['id']}"), doc_type="business_rule", ref_id=d["id"],
                title=f"{d['id']} {d['title']}", content=d["rule"], synonyms=d.get("keywords", []))
        elif path.startswith("metrics/"):
            for t in d["tables"]:
                cols = "; ".join(f"{c}: {v}" if v else c for c, v in t["columns"].items())
                grain = f" Grain: {t['grain']}." if t.get("grain") else ""
                add(path, d, id=_key(f"table-{t['name']}"), doc_type="table", ref_id=t["name"],
                    title=f"{t['name']} ({t['role']})",
                    content=f"Table {t['name']}, {t['role']}, in the {d['title']}.{grain} Columns: {cols}. "
                            f"{d.get('description', '')} {d.get('data_coverage', '')}")
        elif path.startswith("glossary/"):
            for t in d["terms"]:
                add(path, d, id=_key(f"term-{t['term']}"),
                    doc_type="build_glossary" if d.get("audience") == "build" else "glossary", ref_id=t["term"],
                    title=f"Glossary: {t['term']}", content=t["meaning"])
        else:
            star_documents(path, d, add)
    for path, d in sorted(files.items()):  # what each KPI needs from the star, for the build index
        if path.startswith("kpis/") and d and d.get("status") in PUBLISH_STATUSES and d.get("requires"):
            rq = d["requires"]
            summary = (f"KPI {d['id']} {d['name']} ({d['kind']}, {d['unit']}) needs fact {rq.get('fact')}, measures "
                       f"{', '.join(rq.get('measures', []))}, dimensions {', '.join(rq.get('dimensions', []))}, date role "
                       f"{rq.get('date_role')}" + (f", columns {', '.join(rq['columns'])}" if rq.get("columns") else "")
                       + f"; certified in {d['certified']['object']} column {d['certified']['column']}. "
                       f"Definition: {d['definition']} Formula: {d['formula']}")
            add(path, d, id=_key(f"kpireq-{d['id']}"), doc_type="kpi_requirement", ref_id=d["id"],
                title=f"{d['id']} {d['name']}: what the star must provide",
                content=summary + "\n\nSpecification (YAML):\n" + _yaml({
                    "requires": rq, "certified": d["certified"], "business_rules": d.get("business_rules", []),
                    "parameters": d.get("parameters", []), "sql_reference": d["sql_reference"]}),
                sql_reference=d["sql_reference"], kind=d["kind"], unit=d["unit"], synonyms=d.get("synonyms", []),
                embed_text=summary)
    return docs


def _yaml(d: dict, drop: tuple = ("id", "title", "version", "status")) -> str:
    return yaml.safe_dump({k: v for k, v in d.items() if k not in drop}, sort_keys=False, allow_unicode=True,
                          width=10000, default_flow_style=False).strip()


def _spec(summary: str, d: dict) -> str:
    return f"{summary}\n\nSpecification (YAML):\n{_yaml(d)}"


def star_documents(path: str, d: dict, add) -> None:
    """Index documents for the star-building folders: a plain summary (embedded) plus the full YAML (returned)."""
    folder = path.split("/")[0]
    if folder == "subject_areas":
        procs = "; ".join(f"{b['process']} -> {b['fact']} ({b.get('fact_type')}, {b.get('readiness')})"
                          for b in d["business_processes"])
        s = (f"Subject area {d['subject_area']}: {d.get('description', '')} Business processes: {procs}. "
             f"Conformed dimensions: {', '.join(d.get('conformed_dimensions', []))}.")
        add(path, d, id=_key(f"sa-{d['id']}"), doc_type="subject_area", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), embed_text=s)
    elif folder == "canonical":
        cols = [c["name"] for c in d["columns"]]
        s = (f"Canonical entity {d['id']} is silver table {d['silver_table']}, {d['grain']}, business key "
             f"{d['business_key']}. {d.get('description', '')} ACORD concept: {d.get('acord', {}).get('concept')} "
             f"({d.get('acord', {}).get('fit')}). Columns: {', '.join(cols)}.")
        add(path, d, id=_key(f"ce-{d['id']}"), doc_type="canonical_entity", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), synonyms=cols, embed_text=s)
    elif folder == "code_lists":
        for x in d["lists"]:
            s = (f"Code list {d['id']}.{x['name']} (labels {x.get('labels_status')}), used by "
                 f"{', '.join(x.get('used_by', []))}. {d.get('rule', '')}")
            add(path, d, id=_key(f"cl-{d['id']}-{x['name']}"), doc_type="code_list", ref_id=f"{d['id']}.{x['name']}",
                title=f"Code list {x['name']}", content=_spec(s, x), synonyms=x.get("used_by", []), embed_text=s)
    elif folder == "dimensions":
        attrs = [a["name"] for a in d["attributes"]]
        roles = ", ".join(r["role"] for r in d.get("roles", []))
        s = (f"Dimension {d['id']} builds gold {d['gold_name']} ({d.get('build_state', '')}): {d['grain']}. "
             f"Surrogate key {d['surrogate_key']}, business key {d['business_key']}, SCD type {d['scd_type']}, "
             f"unknown member -1. " + (f"Roles: {roles}. " if roles else "") + f"Attributes: {', '.join(attrs)}.")
        add(path, d, id=_key(f"dim-{d['id']}"), doc_type="dimension", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), synonyms=[d["gold_name"]] + attrs, embed_text=s)
    elif folder == "facts":
        meas = [m["name"] for m in d["measures"]]
        rd = d["readiness"]
        s = (f"Fact {d['id']} builds gold {d['gold_name']}, a {d['fact_type']} fact for {d.get('business_process', '')}. "
             f"Grain: {d['grain']} (from {d['grain_source'].get('entity')}). Readiness: {rd.get('state')}"
             + (f"; blockers: {' '.join(rd.get('blockers', [])).rstrip('.')}" if rd.get("blockers") else "") + ". "
             f"Dimensions: {', '.join(sorted({x['dimension'] for x in d['dimensions']}))}. Measures: {', '.join(meas)}.")
        add(path, d, id=_key(f"fact-{d['id']}"), doc_type="fact", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), synonyms=[d["gold_name"]] + meas, embed_text=s)
        for m in d["measures"]:
            ms = (f"Measure {m['name']} on fact {d['id']} ({d['gold_name']}): {m.get('expression')}. Additivity: "
                  f"{m.get('additivity')}" + (f", aggregate with {m['aggregate_with']}" if m.get("aggregate_with") else "")
                  + (f", not additive over {', '.join(m['non_additive_over'])}" if m.get("non_additive_over") else "")
                  + f". Unit: {m.get('unit', '')}." + (f" {m['description']}" if m.get("description") else "")
                  + (f" State: {m['state']}." if m.get("state") else ""))
            add(path, d, id=_key(f"measure-{d['id']}-{m['name']}"), doc_type="measure", ref_id=f"{d['id']}.{m['name']}",
                title=f"Measure {m['name']} ({d['gold_name']})", content=_spec(ms, dict(m, fact=d["id"])),
                unit=str(m.get("unit", "")), synonyms=[m["name"]], embed_text=ms)
    elif folder == "metric_views":
        s = (f"Metric view {d['id']} is {d['gold_name']} over {', '.join(d['facts'])}: {d.get('grain', '')}. Measures: "
             + ", ".join(f"{m['name']}" + (f" ({m['kpi']})" if m.get("kpi") else "") for m in d["measures"]) + ".")
        add(path, d, id=_key(f"mv-{d['id']}"), doc_type="metric_view", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), synonyms=[d["gold_name"]] + [m["name"] for m in d["measures"]], embed_text=s)
    elif folder == "build_rules":
        s = f"Build rule {d['id']} ({d['severity']}): {d['title']}. {d['rule']}"
        add(path, d, id=_key(f"dr-{d['id']}"), doc_type="build_rule", ref_id=d["id"], title=f"{d['id']} {d['title']}",
            content=_spec(s, d), synonyms=d.get("keywords", []), embed_text=s)
    elif folder == "platforms":
        s = (f"Build platform {d['id']} ({d['engine']}): {d['title']}. Constraints: " + " ".join(d["constraints"]))
        add(path, d, id=_key(f"platform-{d['id']}"), doc_type="platform", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), embed_text=s)
    elif folder == "reference_designs":
        s = (f"Reference design {d['id']}: {d['title']}. Design file {d['design_file']} in {d['repository']}. "
             f"Patterns: " + " ".join(d.get("patterns_to_copy", [])))
        add(path, d, id=_key(f"rd-{d['id']}"), doc_type="reference_design", ref_id=d["id"], title=d["title"],
            content=_spec(s, d), embed_text=s)


# ------------------------------------------------------------------ Azure
def credential():
    from azure.identity import DefaultAzureCredential
    return DefaultAzureCredential(exclude_interactive_browser_credential=True)


def embed(texts: list[str], cred=None) -> list[list[float]]:
    from azure.identity import get_bearer_token_provider
    from openai import AzureOpenAI
    tp = get_bearer_token_provider(cred or credential(), "https://cognitiveservices.azure.com/.default")
    client = AzureOpenAI(azure_endpoint=AOAI_ENDPOINT, azure_ad_token_provider=tp, api_version="2024-10-21")
    out: list[list[float]] = []
    for i in range(0, len(texts), 16):
        r = client.embeddings.create(model=EMBEDDING_DEPLOYMENT, input=texts[i:i + 16], dimensions=EMBEDDING_DIMENSIONS)
        out.extend(d.embedding for d in r.data)
    return out


def clients(cred=None, api_key: str = "", index: str = SEARCH_INDEX):
    from azure.core.credentials import AzureKeyCredential
    from azure.search.documents import SearchClient
    from azure.search.documents.indexes import SearchIndexClient
    c = AzureKeyCredential(api_key) if api_key else (cred or credential())
    return SearchIndexClient(SEARCH_ENDPOINT, c), SearchClient(SEARCH_ENDPOINT, index, c)


def index_definition(name: str = SEARCH_INDEX):
    from azure.search.documents.indexes.models import (
        HnswAlgorithmConfiguration, SearchableField, SearchField, SearchFieldDataType, SearchIndex, SemanticConfiguration,
        SemanticField, SemanticPrioritizedFields, SemanticSearch, SimpleField, VectorSearch, VectorSearchProfile)
    S = SearchFieldDataType
    fields = [
        SimpleField(name="id", type=S.String, key=True),
        SimpleField(name="doc_type", type=S.String, filterable=True, facetable=True),
        SearchableField(name="ref_id", type=S.String, filterable=True),
        SearchableField(name="title", type=S.String),
        SearchableField(name="content", type=S.String),
        SearchableField(name="synonyms", collection=True, type=S.String),
        SimpleField(name="sql_reference", type=S.String),
        SimpleField(name="kind", type=S.String, filterable=True),
        SimpleField(name="unit", type=S.String),
        SimpleField(name="version", type=S.String, filterable=True),
        SimpleField(name="status", type=S.String, filterable=True, facetable=True),
        SimpleField(name="subject_area", type=S.String, filterable=True, facetable=True),
        SimpleField(name="source_path", type=S.String, filterable=True),
        SimpleField(name="source_repo", type=S.String, filterable=True),
        SimpleField(name="source_url", type=S.String),
        SimpleField(name="git_commit", type=S.String, filterable=True),
        SimpleField(name="git_committed_at", type=S.String),
        SearchField(name="content_vector", type=S.Collection(S.Single), searchable=True,
                    vector_search_dimensions=EMBEDDING_DIMENSIONS, vector_search_profile_name="hnsw-profile"),
    ]
    return SearchIndex(
        name=name, fields=fields,
        vector_search=VectorSearch(algorithms=[HnswAlgorithmConfiguration(name="hnsw")],
                                   profiles=[VectorSearchProfile(name="hnsw-profile", algorithm_configuration_name="hnsw")]),
        semantic_search=SemanticSearch(default_configuration_name="kpi-semantic", configurations=[SemanticConfiguration(
            name="kpi-semantic", prioritized_fields=SemanticPrioritizedFields(
                title_field=SemanticField(field_name="title"), content_fields=[SemanticField(field_name="content")],
                keywords_fields=[SemanticField(field_name="synonyms")]))]))


def publish_azure(docs: list[dict], cred=None, api_key: str = "", index: str = SEARCH_INDEX) -> dict:
    wrong = sorted({d["doc_type"] for d in docs} - set(INDEXES.get(index, QA_TYPES)))
    if wrong:
        raise ValueError(f"refusing to publish {', '.join(wrong)} documents to {index}; use for_index(docs, index)")
    idx, sc = clients(cred, api_key, index)
    idx.create_or_update_index(index_definition(index))
    res = sc.merge_or_upload_documents([{k: v for k, v in d.items() if k != "embed_text"} for d in docs])
    keep = {d["id"] for d in docs}
    stale = [r["id"] for r in sc.search("*", select=["id"], top=1000) if r["id"] not in keep]
    if stale:
        sc.delete_documents([{"id": i} for i in stale])
    return {"uploaded": sum(1 for r in res if r.succeeded), "deleted_stale": len(stale)}


def counts(docs: list[dict]) -> dict:
    return {t: sum(d["doc_type"] == t for d in docs) for t in DOC_TYPES}


def for_index(docs: list[dict], index: str) -> list[dict]:
    return [d for d in docs if d["doc_type"] in INDEXES[index]]


# ------------------------------------------------------------------ CLI
def _summary(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["validate", "publish"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--worktree", action="store_true", help="validate the files on disk instead of committed HEAD")
    args = ap.parse_args()
    if args.worktree and args.command == "publish":
        sys.exit("--worktree is for validate only: only committed YAML is published")

    meta, files = worktree() if args.worktree else head()
    errors = validate(files)
    M, layer = metric_layer(args.worktree)
    try:                      # the 4 metric layer rules: library, specs, binding, time kinds
        errors += M.validate_layer(layer)
    except Exception as e:  # malformed input the rules did not foresee: report it, do not crash the check
        errors.append(f"metric layer checks stopped on malformed input: {type(e).__name__}: {e}")
    if errors:
        _summary(["### KPI knowledge validation failed", ""] + [f"- {e}" for e in errors])
        sys.exit(1)
    docs = build_documents(meta, files)
    lines = [f"### KPI knowledge @ `{meta['short']}`", "", f"{len(files)} YAML files valid.", ""]
    open_pii = pii_open(files)
    if open_pii:
        lines += [f"Warning: {len(open_pii)} personal or sensitive columns reach gold on an open decision (DR-009): "
                  + ", ".join(open_pii), ""]
    for index in INDEXES:
        c = {k: v for k, v in counts(for_index(docs, index)).items() if v}
        lines.append(f"- `{index}`: {len(for_index(docs, index))} documents: "
                     + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in c.items()))
    if layer and not errors:
        cov = M.coverage(layer)
        lines.append(f"- metric layer: library {layer['library'].get('version')}, {cov['library']} KPIs, "
                     f"{cov['specs']} with a metric spec, {cov['bound']} bound to {layer['binding'].get('binding')}")
    lines.append("")
    if args.command == "validate":
        lines += ["| File | Id | Version | Status |", "|---|---|---|---|"]
        lines += [f"| `{p}` | {d.get('id')} | {d.get('version')} | {d.get('status')} |" for p, d in sorted(files.items())]
        _summary(lines)
        return
    cred = credential()
    vectors = embed([d["embed_text"] for d in docs], cred)
    for d, v in zip(docs, vectors):
        d["content_vector"] = v
    lines.append(f"Embedded with `{EMBEDDING_DEPLOYMENT}` ({EMBEDDING_DIMENSIONS} dimensions).")
    if args.dry_run:
        lines.append("Dry run: indexes not changed.")
    else:
        for index in INDEXES:
            r = publish_azure(for_index(docs, index), cred, index=index)
            lines.append(f"Published to `{index}` at {SEARCH_ENDPOINT}: {r['uploaded']} upserted, "
                         f"{r['deleted_stale']} stale removed, at {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.")
    _summary(lines)


if __name__ == "__main__":
    main()
