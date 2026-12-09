"""Validate the KPI knowledge in this repo and publish it to Azure AI Search.

This repo is the source of truth for KPI definitions, business rules, metric metadata and the glossary.
The search index is a read copy built from a commit of this repo; every index document records the commit,
the file path and a link to the file on GitHub.

    python scripts/kpi_index.py validate          # schema checks (runs on every pull request)
    python scripts/kpi_index.py publish           # build, embed and upsert the committed HEAD (runs on merge to main)
    python scripts/kpi_index.py publish --dry-run # build and embed, do not write to the index

Sign-in: DefaultAzureCredential (GitHub Actions: OIDC via azure/login; laptop: az login). No keys.
Settings (environment): SEARCH_ENDPOINT, SEARCH_INDEX, AOAI_ENDPOINT, EMBEDDING_DEPLOYMENT, EMBEDDING_DIMENSIONS,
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
SEARCH_INDEX = os.environ.get("SEARCH_INDEX", "claims-kpi-knowledge")
AOAI_ENDPOINT = os.environ.get("AOAI_ENDPOINT", "https://idp-test-foundry001.openai.azure.com")
EMBEDDING_DEPLOYMENT = os.environ.get("EMBEDDING_DEPLOYMENT", "text-embedding-3-large-103781")
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1536"))
PUBLISH_STATUSES = [s.strip() for s in os.environ.get("PUBLISH_STATUSES", "approved,draft").split(",") if s.strip()]

REQUIRED = {
    "kpis/": ["id", "name", "version", "status", "kind", "unit", "definition", "formula", "sql_reference", "certified"],
    "business_rules/": ["id", "title", "version", "status", "rule"],
    "metrics/": ["id", "title", "version", "status", "tables"],
    "glossary/": ["id", "title", "version", "status", "terms"],
}
DOC_TYPES = ("kpi", "business_rule", "table", "glossary")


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


def head(repo: Path = REPO, ref: str = "HEAD") -> tuple[dict, dict[str, dict]]:
    """Committed YAML at a ref (uncommitted edits are never published) plus commit metadata."""
    sha = git("rev-parse", ref, repo=repo).strip()
    meta = dict(zip(["commit", "author", "committed_at", "subject"],
                    git("log", "-1", "--format=%H%n%an%n%cI%n%s", sha, repo=repo).strip().split("\n", 3)))
    meta.update(short=sha[:7], repo_url=repo_url(repo), dirty=bool(git("status", "--porcelain", repo=repo).strip()))
    files = {p: yaml.safe_load(git("show", f"{sha}:{p}", repo=repo))
             for p in git("ls-tree", "-r", "--name-only", sha, repo=repo).split()
             if p.endswith((".yaml", ".yml")) and p.split("/")[0] + "/" in REQUIRED}
    return meta, files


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
    return errors


# ------------------------------------------------------------------ documents
def _key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-=]", "_", s)


def build_documents(meta: dict, files: dict[str, dict]) -> list[dict]:
    docs = []

    def add(path: str, d: dict, **doc) -> None:
        doc.update(version=d["version"], status=d["status"], source_path=path, git_commit=meta["commit"],
                   git_committed_at=meta["committed_at"], source_repo=meta["repo_url"],
                   source_url=f"{meta['repo_url']}/blob/{meta['commit']}/{path}" if meta["repo_url"] else "")
        for k, v in (("synonyms", []), ("sql_reference", ""), ("kind", ""), ("unit", "")):
            doc.setdefault(k, v)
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
                add(path, d, id=_key(f"term-{t['term']}"), doc_type="glossary", ref_id=t["term"],
                    title=f"Glossary: {t['term']}", content=t["meaning"])
    return docs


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


def clients(cred=None, api_key: str = ""):
    from azure.core.credentials import AzureKeyCredential
    from azure.search.documents import SearchClient
    from azure.search.documents.indexes import SearchIndexClient
    c = AzureKeyCredential(api_key) if api_key else (cred or credential())
    return SearchIndexClient(SEARCH_ENDPOINT, c), SearchClient(SEARCH_ENDPOINT, SEARCH_INDEX, c)


def index_definition():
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
        SimpleField(name="source_path", type=S.String, filterable=True),
        SimpleField(name="source_repo", type=S.String, filterable=True),
        SimpleField(name="source_url", type=S.String),
        SimpleField(name="git_commit", type=S.String, filterable=True),
        SimpleField(name="git_committed_at", type=S.String),
        SearchField(name="content_vector", type=S.Collection(S.Single), searchable=True,
                    vector_search_dimensions=EMBEDDING_DIMENSIONS, vector_search_profile_name="hnsw-profile"),
    ]
    return SearchIndex(
        name=SEARCH_INDEX, fields=fields,
        vector_search=VectorSearch(algorithms=[HnswAlgorithmConfiguration(name="hnsw")],
                                   profiles=[VectorSearchProfile(name="hnsw-profile", algorithm_configuration_name="hnsw")]),
        semantic_search=SemanticSearch(default_configuration_name="kpi-semantic", configurations=[SemanticConfiguration(
            name="kpi-semantic", prioritized_fields=SemanticPrioritizedFields(
                title_field=SemanticField(field_name="title"), content_fields=[SemanticField(field_name="content")],
                keywords_fields=[SemanticField(field_name="synonyms")]))]))


def publish_azure(docs: list[dict], cred=None, api_key: str = "") -> dict:
    idx, sc = clients(cred, api_key)
    idx.create_or_update_index(index_definition())
    res = sc.merge_or_upload_documents([{k: v for k, v in d.items() if k != "embed_text"} for d in docs])
    keep = {d["id"] for d in docs}
    stale = [r["id"] for r in sc.search("*", select=["id"], top=1000) if r["id"] not in keep]
    if stale:
        sc.delete_documents([{"id": i} for i in stale])
    return {"uploaded": sum(1 for r in res if r.succeeded), "deleted_stale": len(stale)}


def counts(docs: list[dict]) -> dict:
    return {t: sum(d["doc_type"] == t for d in docs) for t in DOC_TYPES}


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
    args = ap.parse_args()

    meta, files = head()
    errors = validate(files)
    if errors:
        _summary(["### KPI knowledge validation failed", ""] + [f"- {e}" for e in errors])
        sys.exit(1)
    docs = build_documents(meta, files)
    c = counts(docs)
    lines = [f"### KPI knowledge @ `{meta['short']}`", "",
             f"{len(files)} YAML files valid -> {len(docs)} index documents: "
             + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in c.items()), ""]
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
        lines.append("Dry run: index not changed.")
    else:
        r = publish_azure(docs, cred)
        lines.append(f"Published to `{SEARCH_INDEX}` at {SEARCH_ENDPOINT}: {r['uploaded']} upserted, "
                     f"{r['deleted_stale']} stale removed, at {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.")
    _summary(lines)


if __name__ == "__main__":
    main()
