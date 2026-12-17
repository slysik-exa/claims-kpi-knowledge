"""Metric compiler: turn a metric request into one SQL statement over the semantic views.

It reads four files of this repo and nothing else (the library is never read for SQL):
  library/insurance_kpi_library.yaml   business meaning: status, parameters, dimensions, required terms
  library/metric_specs.yaml            each KPI's formula as measures in glossary terms
  bindings/claims_star.yaml            glossary terms to semantic columns, parameter values, source statuses
  semantic/model.yaml                  the semantic views, their columns and the only join paths

  compile_metric(request)  -> {"sql", "params", "columns", "parameters", "versions", "knowledge_commit", ...}
  validate_layer(layer)    -> list of errors (the 4 rules; run by kpi_index.py validate)

Compilation rules (Semantic Layer spec, Metric compiler B2):
  1. Ratios sum numerator and denominator per output row, then divide with NULLIF(den, 0).
  2. Each measure is aggregated on its own date role, then joined on the period.
  3. As-of measures are evaluated once per as-of date and never summed across dates.
  4. Percentiles use PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY days) per output row.
  5. Joins come only from semantic/model.yaml; a dimension without a path is refused.
  6. Deterministic: the same request and files give byte-identical SQL.
  7. TOP equals the row cap; the caller runs the SQL through the lookup SQL guard.
User values (dates, filter values) are always bound as ? parameters; only numbers from the binding are inlined.

CLI:  python scripts/metric_compiler.py CLM-003 --period 2025-07-01 2025-10-01 --grain month --allow-draft
      python scripts/metric_compiler.py --all --out build/compiled --allow-draft
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

import yaml

REPO = Path(__file__).resolve().parent.parent
FILES = {"library": "library/insurance_kpi_library.yaml", "specs": "library/metric_specs.yaml",
         "binding": "bindings/claims_star.yaml", "model": "semantic/model.yaml"}
ROW_CAP = 200                                   # the lookup SQL guard's row cap (rag/gold_sql.py MAX_ROWS)
UNKNOWN = "(Unknown)"                           # label of the star's -1 member
CLAIM_STATUSES = ("open", "pending", "closed")  # library claim statuses
OPEN = ("open", "pending")                      # rules.claim_open_at_t
LIBRARY_STATUSES = ("draft", "approved", "retired")
REVIEW_STATUSES = ("draft", "approved")
PERIOD_GRAINS = ("month", "quarter", "year")
SNAPSHOT_GRAINS = ("month_end", "quarter_end", "year_end")
TYPES = ("count", "ratio", "percentile", "banded_count")
REQUEST_KEYS = {"metric", "period_start", "period_end", "as_of", "relative", "grain", "group_by", "filters"}
# Reference requests for --all and the snapshot tests: one period, one as-of date and a two-year range.
REFERENCE = {"period_start": "2025-07-01", "period_end": "2025-10-01", "as_of": "2025-09-30",
             "range_start": "2024-01-01", "range_end": "2026-01-01"}


class CompileError(ValueError):
    """The request cannot be compiled; the message says why in business terms."""


# ------------------------------------------------------------------ load
def _read_disk(path: str) -> str | None:
    f = REPO / path
    return f.read_text(encoding="utf-8") if f.exists() else None


def _commit() -> str:
    """HEAD of this repo, marked +worktree when the four files have uncommitted changes."""
    try:
        run = lambda *a: subprocess.run(["git", "-C", str(REPO), *a], capture_output=True, text=True,  # noqa: E731
                                        encoding="utf-8", check=True).stdout.strip()
        sha = run("rev-parse", "HEAD")
        dirty = run("status", "--porcelain", "--", *FILES.values())
        return sha + ("+worktree" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return ""


def load_layer(read: Callable[[str], str | None] | None = None, commit: str | None = None) -> dict | None:
    """The four files as dicts plus the commit, or None when the repo has none of them yet."""
    texts = {k: (read or _read_disk)(p) for k, p in FILES.items()}
    if not any(texts.values()):
        return None
    layer = {k: (yaml.safe_load(t) or {}) if t else {} for k, t in texts.items()}
    layer["missing"] = [FILES[k] for k, t in texts.items() if not t]
    layer["commit"] = _commit() if commit is None else commit
    return layer


def library_kpis(layer: dict) -> dict[str, dict]:
    return {k.get("id"): k for k in layer["library"].get("kpis") or []}


def glossary(layer: dict) -> set[str]:
    """Every glossary term and entity name, plus the specs' derived terms."""
    terms = set((layer["specs"].get("derived_terms") or {}))
    for domain in (layer["library"].get("glossary") or {}).values():
        for entity, body in (domain or {}).items():
            terms.add(entity)
            terms.update((body or {}).get("terms") or {})
    return terms


def _target(value) -> str:
    return value.get("column", "") if isinstance(value, dict) else str(value)


def _view_col(target: str) -> tuple[str, str | None]:
    """'semantic.view.col' -> (view, col); 'semantic.view' -> (view, None)."""
    parts = target.split(".")
    return parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else None


def _joins(model: dict, from_view: str, to_view: str) -> list[dict]:
    return [j for j in model.get("joins") or [] if j["from"].split(".")[0] == from_view
            and j["to"].split(".")[0] == to_view]


# ------------------------------------------------------------------ spec helpers
def _kind(m: dict) -> str | None:
    """event (period count), snapshot (as-of count) or days (per-event durations, period)."""
    if "days_from" in m:
        return "days"
    if "open_at" in m:
        return "snapshot"
    if "count" in m and "date" in m:
        return "event"
    return None


def kpi_measures(spec: dict) -> list[str]:
    """Measures a KPI spec uses, in formula order."""
    names = [spec.get("measure"), spec.get("numerator"), *(spec.get("denominator") or [])]
    return list(dict.fromkeys(n for n in names if n))


def measure_terms(name: str, measures: dict) -> set[str]:
    """Glossary terms the compiled SQL of a measure reads."""
    m = measures[name]
    kind = _kind(m)
    if kind == "days":
        return {m["days_from"]} | measure_terms(m["events"], measures)
    if kind == "snapshot":
        return {"claim", "claim.id", "claim.reported_date", "claim_status_change", "claim_status_change.claim",
                "claim_status_change.status", "claim_status_change.effective_date"}
    e = m["count"]
    terms = {"claim", "claim.id", e, m["date"]}
    if e != "claim":
        terms.add(f"{e}.claim")
    terms |= {f"{e}.{k}" for k in ("status", "previous_status") if k in m}
    if "not_empty" in m:
        terms.add(m["not_empty"])
    return terms


def spec_terms(spec: dict, measures: dict, binding: dict) -> set[str]:
    terms = set().union(*(measure_terms(n, measures) for n in kpi_measures(spec) if n in measures))
    dims = binding.get("dimensions") or {}
    return terms | {dims[d] for d in spec.get("by") or [] if d in dims}


def _spec_params(spec: dict, measures: dict) -> set[str]:
    """Parameter names a KPI spec uses, directly or through its measures."""
    used = {spec[k] for k in ("bands", "window_months") if isinstance(spec.get(k), str)}
    if isinstance(spec.get("p"), str):
        used.add(spec["p"])
    for n in kpi_measures(spec):
        m = measures.get(n) or {}
        if isinstance(m.get("older_than"), str):
            used.add(m["older_than"])
    return used


def _measure_time(name: str, measures: dict) -> str:
    return "as_of" if _kind(measures[name]) == "snapshot" else "period"


# ------------------------------------------------------------------ validate (the 4 rules)
def validate_layer(layer: dict | None) -> list[str]:
    """Errors in the library, specs, binding and model. An empty list means the compiler can trust them."""
    if layer is None:
        return []
    if layer["missing"]:
        return [f"{p}: missing (the metric layer needs all four files)" for p in layer["missing"]]
    return rule_library(layer) + rule_specs(layer) + rule_binding(layer) + rule_time(layer)


def rule_library(layer: dict) -> list[str]:
    """Rule 1: the library matches its published version and every KPI term is in the glossary."""
    f, lib, errs = FILES["library"], layer["library"], []
    ids = [k.get("id") for k in lib.get("kpis") or []]
    errs += [f"{f}: duplicate KPI id {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    listed = [line.split(" ", 1)[0] for group in (lib.get("kpi_index") or {}).values() for line in group or []]
    if sorted(listed) != sorted(set(ids)):
        errs.append(f"{f}: kpis ({len(set(ids))} ids) do not match kpi_index ({len(listed)} listed)")
    version = str(lib.get("version", ""))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        errs.append(f"{f}: version must be MAJOR.MINOR.PATCH")
    for name in ("specs", "binding"):
        if str(layer[name].get("library_version")) != version:
            errs.append(f"{FILES[name]}: library_version {layer[name].get('library_version')} is not the library's "
                        f"{version}")
    words = glossary(layer)
    for k in lib.get("kpis") or []:
        if k.get("status") not in LIBRARY_STATUSES:
            errs.append(f"{f}: {k.get('id')} status must be {' | '.join(LIBRARY_STATUSES)}")
        for t in (k.get("required_terms") or []) + (k.get("optional_terms") or []):
            if t not in words:
                errs.append(f"{f}: {k.get('id')} term {t} is not in the glossary")
    return errs


MEASURE_KEYS = {"event": {"count", "date", "status", "previous_status", "not_empty"},
                "snapshot": {"count", "open_at", "older_than"}, "days": {"days_from", "events"}}
SPEC_KEYS = {"count": {"measure"}, "ratio": {"numerator", "denominator", "scale", "window_months"},
             "percentile": {"measure", "p"}, "banded_count": {"measure", "bands"}}


def rule_specs(layer: dict) -> list[str]:
    """Rule 2: every metric spec is for a library KPI and uses only glossary terms and the KPI's own parameters.
    Library KPIs without a spec yet are reported by coverage(), not as errors, until all 72 are written."""
    f, specs, errs = FILES["specs"], layer["specs"], []
    lib, words = library_kpis(layer), glossary(layer)
    measures = specs.get("measures") or {}
    for name, m in measures.items():
        kind = _kind(m or {})
        if kind is None:
            errs.append(f"{f}: measure {name} must be a count with date, a count with open_at, or days_from")
            continue
        extra = set(m) - MEASURE_KEYS[kind]
        if extra:
            errs.append(f"{f}: measure {name} has unknown keys {', '.join(sorted(extra))}")
        terms = [m.get(k) for k in ("count", "date", "not_empty", "days_from") if m.get(k)]
        errs += [f"{f}: measure {name} uses {t}, which is not a glossary term" for t in terms if t not in words]
        if kind == "event" and not str(m["date"]).startswith(f"{m['count']}."):
            errs.append(f"{f}: measure {name} date {m['date']} is not a term of {m['count']}")
        if "not_empty" in m and not str(m["not_empty"]).startswith("claim."):
            errs.append(f"{f}: measure {name} not_empty supports claim terms only")
        for k in ("status", "previous_status"):
            bad = [s for s in m.get(k) or [] if s not in CLAIM_STATUSES]
            if bad:
                errs.append(f"{f}: measure {name} {k} {bad} is not a library status ({', '.join(CLAIM_STATUSES)})")
        if kind == "snapshot" and (m["count"] != "claim" or m["open_at"] != "t"):
            errs.append(f"{f}: measure {name} open_at counts claims at t (count: claim, open_at: t)")
        if kind == "days" and _kind(measures.get(m["events"]) or {}) != "event":
            errs.append(f"{f}: measure {name} events must name an event measure")
    for kid, s in (specs.get("kpis") or {}).items():
        if kid not in lib:
            errs.append(f"{f}: {kid} is not in the library")
            continue
        s = s or {}
        if s.get("type") not in TYPES:
            errs.append(f"{f}: {kid} type must be {' | '.join(TYPES)}")
            continue
        if s.get("time") not in ("period", "as_of"):
            errs.append(f"{f}: {kid} time must be period | as_of")
        extra = set(s) - SPEC_KEYS[s["type"]] - {"type", "time", "by"}
        if extra:
            errs.append(f"{f}: {kid} has keys its type does not use: {', '.join(sorted(extra))}")
        if s["type"] == "ratio" and not (s.get("numerator") and s.get("denominator")):
            errs.append(f"{f}: {kid} ratio needs numerator and denominator")
        if s["type"] != "ratio" and not s.get("measure"):
            errs.append(f"{f}: {kid} needs a measure")
        for n in kpi_measures(s):
            if n not in measures:
                errs.append(f"{f}: {kid} uses measure {n}, which is not defined")
        want = {"percentile": "days", "count": None, "ratio": None, "banded_count": "snapshot"}[s["type"]]
        for n in kpi_measures(s):
            kind = _kind(measures.get(n) or {})
            if (want and kind != want) or (not want and kind == "days"):
                errs.append(f"{f}: {kid} {s['type']} cannot use measure {n} ({kind})")
        if s["type"] == "percentile" and not (isinstance(s.get("p"), str) or 0 < float(s.get("p") or 0) < 1):
            errs.append(f"{f}: {kid} p must be between 0 and 1, or a parameter")
        if s["type"] == "banded_count" and not isinstance(s.get("bands"), str):
            errs.append(f"{f}: {kid} bands must name a parameter")
        own = set(lib[kid].get("parameters") or {})
        for p in sorted(_spec_params(s, measures) - own):
            errs.append(f"{f}: {kid} uses parameter {p}, which {kid} does not declare in the library")
        dims = lib[kid].get("dimensions") or []
        for d in s.get("by") or []:
            if d not in dims:
                errs.append(f"{f}: {kid} by {d} is not one of its library dimensions")
    return errs


def _same_type(value, default) -> bool:
    if isinstance(default, bool) or isinstance(value, bool):
        return isinstance(value, bool) and isinstance(default, bool)
    if isinstance(default, int):
        return isinstance(value, int)
    if isinstance(default, float):
        return isinstance(value, (int, float))
    if isinstance(default, list):
        return isinstance(value, list) and all(_same_type(v, default[0]) for v in value) if default else True
    return type(value) is type(default)


def rule_binding(layer: dict) -> list[str]:
    """Rule 3: every binding target is a column (or view) in semantic/model.yaml, parameter values match the
    library's types, and every bound KPI's required and spec terms resolve."""
    f, b, model, errs = FILES["binding"], layer["binding"], layer["model"], []
    views, words, lib = model.get("views") or {}, glossary(layer), library_kpis(layer)
    specs = layer["specs"].get("kpis") or {}
    measures = layer["specs"].get("measures") or {}
    terms = b.get("terms") or {}
    claim_view = _view_col(_target(terms.get("claim", "")))[0]
    for j in model.get("joins") or []:                       # the model's own join paths must be real columns
        for end in (j.get("from", ""), j.get("to", "")):
            v, _, c = end.partition(".")
            if c not in (views.get(v) or {}).get("columns", {}):
                errs.append(f"{FILES['model']}: join {j.get('from')} -> {j.get('to')}: {end} is not a column")
    for term, value in terms.items():
        if term not in words:
            errs.append(f"{f}: {term} is not a glossary term")
        target = _target(value)
        view, col = _view_col(target)
        if not target.startswith("semantic.") or view not in views:
            errs.append(f"{f}: {term} -> {target}: no view {view or target} in {FILES['model']}")
            continue
        if "." in term and col not in views[view].get("columns", {}):
            errs.append(f"{f}: {term} -> {target}: no column {col} in semantic.{view}")
        if "." not in term and col is not None:
            errs.append(f"{f}: {term} is an entity; bind it to a view, not a column")
        if "." in term and view != claim_view and not term.startswith("claim_status_change") \
                and len(_joins(model, claim_view, view)) != 1:
            errs.append(f"{f}: {term} -> {target}: {FILES['model']} has no single join path from {claim_view}")
    for term in b.get("unbound") or {}:
        if term in terms:
            errs.append(f"{f}: {term} is both bound and unbound")
    for term in b.get("interim") or {}:
        if term not in terms:
            errs.append(f"{f}: interim {term} is not bound")
    for src, status in (b.get("status_map") or {}).items():
        if status not in CLAIM_STATUSES:
            errs.append(f"{f}: status_map {src}: {status} is not a library status")
    all_dims = {d for k in lib.values() for d in k.get("dimensions") or []}
    for d, term in (b.get("dimensions") or {}).items():
        if d not in all_dims:
            errs.append(f"{f}: dimension {d} is not a library dimension")
        if term not in terms:
            errs.append(f"{f}: dimension {d} shows {term}, which is not bound")
    for d, grains in (b.get("grains") or {}).items():
        allowed = SNAPSHOT_GRAINS if d.endswith("_end") else PERIOD_GRAINS
        bad = [g for g in grains or [] if g not in allowed]
        if d not in all_dims or bad:
            errs.append(f"{f}: grains {d}: {bad or 'not a library dimension'} (allowed {', '.join(allowed)})")
    defaults = {p: v.get("default") for k in lib.values() for p, v in (k.get("parameters") or {}).items()}
    for p, value in (b.get("parameters") or {}).items():
        if p not in defaults:
            errs.append(f"{f}: parameter {p} is not a library parameter")
        elif not _same_type(value, defaults[p]):
            errs.append(f"{f}: parameter {p} = {value!r} does not match the library type "
                        f"({type(defaults[p]).__name__}, default {defaults[p]!r})")
    for kid, review in (b.get("kpis") or {}).items():
        if review not in REVIEW_STATUSES:
            errs.append(f"{f}: {kid} review must be {' | '.join(REVIEW_STATUSES)}")
        if kid not in specs or kid not in lib:
            errs.append(f"{f}: {kid} is bound but has no metric spec or library entry")
            continue
        need = set(lib[kid].get("required_terms") or []) | spec_terms(specs[kid], measures, b)
        missing = sorted(t for t in need if t not in terms)
        if missing:
            errs.append(f"{f}: {kid} needs unbound terms: {', '.join(missing)}")
        for d in specs[kid].get("by") or []:
            if d not in (b.get("dimensions") or {}):
                errs.append(f"{f}: {kid} is always grouped by {d}, which is not bound")
    cal = model.get("calendar") or {}
    for key in ("date", "month_end", "month_no", "month_label", "quarter_label", "year"):
        if cal.get(key) not in (views.get(cal.get("view")) or {}).get("columns", {}):
            errs.append(f"{FILES['model']}: calendar {key} is not a column of {cal.get('view')}")
    return errs


def rule_time(layer: dict) -> list[str]:
    """Rule 4: a spec's time kind matches its measures (no as-of measure in a period KPI, and the reverse)."""
    f, errs = FILES["specs"], []
    measures = layer["specs"].get("measures") or {}
    for kid, s in (layer["specs"].get("kpis") or {}).items():
        for n in kpi_measures(s or {}):
            if n in measures and _kind(measures[n]) and _measure_time(n, measures) != (s or {}).get("time"):
                kinds = {"period": "a period", "as_of": "an as-of"}
                errs.append(f"{f}: {kid} is {kinds.get((s or {}).get('time'), 'an unknown')} KPI but measure {n} is "
                            f"{_measure_time(n, measures).replace('_', '-')}")
        if (s or {}).get("window_months") and (s or {}).get("time") != "period":
            errs.append(f"{f}: {kid} window_months needs a period KPI")
    return errs


def coverage(layer: dict) -> dict:
    """How many library KPIs have a spec and a binding (printed by the validator; CI writes it)."""
    lib, specs, bound = library_kpis(layer), layer["specs"].get("kpis") or {}, layer["binding"].get("kpis") or {}
    return {"library": len(lib), "specs": len(specs), "bound": len(bound),
            "without_spec": sorted(k for k in lib if k not in specs)}


# ------------------------------------------------------------------ request
def _date(req: dict, key: str) -> dt.date | None:
    v = req.get(key)
    if v in (None, ""):
        return None
    try:
        return dt.date.fromisoformat(str(v))
    except ValueError:
        raise CompileError(f"{key} must be a date (YYYY-MM-DD), not {v!r}") from None


def _month_start(d: dt.date, add: int = 0) -> dt.date:
    n = d.year * 12 + d.month - 1 + add
    return dt.date(n // 12, n % 12 + 1, 1)


def resolve_relative(relative: str, as_of: dt.date) -> tuple[dt.date, dt.date]:
    """last_<n>_months: the n complete calendar months ending on or before as_of (as_of's month counts only
    when as_of is its last day)."""
    m = re.fullmatch(r"last_(\d{1,2})_months", relative or "")
    if not m or not 1 <= int(m.group(1)) <= 36:
        raise CompileError(f"relative must be last_<n>_months with n from 1 to 36, not {relative!r}")
    end = _month_start(as_of, 1) if (as_of + dt.timedelta(days=1)).day == 1 else _month_start(as_of)
    return _month_start(end, -int(m.group(1))), end


def _when(req: dict, kid: str, time_kind: str, grains: list[str]) -> dict:
    as_of, start, end = _date(req, "as_of"), _date(req, "period_start"), _date(req, "period_end")
    grain, rel = req.get("grain") or None, req.get("relative") or None
    if rel:
        if start or end:
            raise CompileError("give relative or period_start and period_end, not both")
        if not as_of:
            raise CompileError("relative needs as_of, the date it counts back from")
        start, end = resolve_relative(rel, as_of)
    if grain and grain not in grains:
        raise CompileError(f"{kid} cannot be returned by {grain}; it allows {', '.join(grains) or 'no grain'}")
    if time_kind == "period":
        if not (start and end):
            raise CompileError(f"{kid} is a period KPI: give period_start and period_end, or as_of with relative")
        if as_of and not rel:
            raise CompileError(f"{kid} is a period KPI: as_of only anchors a relative period")
    elif grain:
        if not (start and end):
            raise CompileError(f"{kid} by {grain} needs the range of as-of dates: period_start and period_end, "
                               "or as_of with relative")
    else:
        if not as_of or rel or start or end:
            raise CompileError(f"{kid} is an as-of KPI: give as_of, or a grain with a range of as-of dates")
    if start and end and start >= end:
        raise CompileError("period_start must be before period_end (the end is excluded)")
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return {"grain": grain, "period_start": iso(start), "period_end": iso(end),
            "as_of": iso(as_of) if time_kind == "as_of" and not grain else None, "relative": rel,
            "anchor": iso(as_of) if rel else None}


# ------------------------------------------------------------------ compile
def _lit(v) -> str:
    """A literal from the binding (trusted, but quoted anyway)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def _band_labels(edges: list[int]) -> list[str]:
    lows = [0] + [e + 1 for e in edges]
    return [f"{lo}-{hi}" for lo, hi in zip(lows, edges)] + [f"{lows[-1]}+"]


def _out_name(kpi: dict) -> str:
    name = re.sub(r"[^a-z0-9]+", "_", kpi["name"].lower()).strip("_")
    return name + ("_pct" if kpi.get("unit") == "percent" else "")


class _Sql:
    """Builds the statement as named CTEs; arguments are collected in the order their ? appear."""

    def __init__(self, layer: dict, kid: str, spec: dict, when: dict, params: dict, groups: list[str],
                 filters: list[tuple[str, str, list]], row_cap: int):
        self.b, self.model, self.spec, self.when, self.params = layer["binding"], layer["model"], spec, when, params
        self.measures = layer["specs"]["measures"]
        self.kid, self.groups, self.filters, self.row_cap = kid, groups, filters, row_cap
        self.terms = self.b["terms"]
        self.claim_view = _view_col(_target(self.terms["claim"]))[0]
        self.args: list = []
        self.ctes: list[tuple[str, str]] = []
        self.snapshot = spec["time"] == "as_of"
        self.bands = _band_labels(params[spec["bands"]]) if spec["type"] == "banded_count" else None
        self.edges = params[spec["bands"]] if self.bands else None
        w = spec.get("window_months")
        self.window = int(params[w]) if isinstance(w, str) else int(w or 0)

    # -- terms
    def col(self, term: str) -> tuple[str, str]:
        return _view_col(_target(self.terms[term]))

    def src(self, *library_statuses: str) -> str:
        """IN list of source statuses that map to the given library statuses (1 = 0 when none do)."""
        vals = sorted(s for s, lib in (self.b.get("status_map") or {}).items() if lib in library_statuses)
        return f"IN ({', '.join(_lit(v) for v in vals)})" if vals else None

    def status_in(self, expr: str, statuses) -> str:
        cond = self.src(*statuses)
        return f"{expr} {cond}" if cond else "1 = 0"

    def claim_expr(self, view: str, col: str) -> str:
        return f"f.{col}" if view == self.claim_view else f"{view}.{col}"

    # -- CTEs
    def periods(self) -> None:
        w, cal = self.when, self.model["calendar"]
        d = f"d.{cal['date']}"
        label = {"month": f"d.{cal['month_label']}", "month_end": f"d.{cal['month_label']}",
                 "quarter": f"d.{cal['quarter_label']}", "quarter_end": f"d.{cal['quarter_label']}",
                 "year": f"CAST(d.{cal['year']} AS varchar(4))", "year_end": f"CAST(d.{cal['year']} AS varchar(4))"}
        if not w["grain"] and self.snapshot:
            self.args += [w["as_of"], w["as_of"]]
            body = "SELECT CAST(? AS varchar(10)) AS period_label, CAST(? AS date) AS as_of"
        elif not w["grain"]:
            self.args += [f"{w['period_start']} to {w['period_end']}", w["period_start"], w["period_end"]]
            body = ("SELECT CAST(? AS varchar(24)) AS period_label, CAST(? AS date) AS period_start, "
                    "CAST(? AS date) AS period_end")
        elif self.snapshot:
            self.args += [w["period_start"], w["period_end"]]
            months = {"month_end": "", "quarter_end": f" AND d.{cal['month_no']} IN (3, 6, 9, 12)",
                      "year_end": f" AND d.{cal['month_no']} = 12"}[w["grain"]]
            body = (f"SELECT {label[w['grain']]} AS period_label, {d} AS as_of\n"
                    f"    FROM semantic.{cal['view']} AS d\n"
                    f"    WHERE {d} = d.{cal['month_end']}{months} AND {d} >= ? AND {d} < ?")
        else:
            self.args += [w["period_start"], w["period_end"]]
            body = (f"SELECT {label[w['grain']]} AS period_label, MIN({d}) AS period_start, "
                    f"DATEADD(day, 1, MAX({d})) AS period_end\n"
                    f"    FROM semantic.{cal['view']} AS d\n"
                    f"    WHERE {d} >= ? AND {d} < ?\n"
                    f"    GROUP BY {label[w['grain']]}")
        self.ctes.append(("periods", body))

    def claims(self, claim_terms: list[str]) -> None:
        """One row per claim in scope: the claim terms the measures read, the group-by labels, the filters."""
        cols, views = [], set()
        for term in claim_terms:
            view, col = self.col(term)
            views.add(view)
            cols.append(f"{self.claim_expr(view, col)} AS {term.split('.', 1)[1]}")
        dims = self.b["dimensions"]
        for g in self.groups:
            view, col = self.col(dims[g])
            views.add(view)
            expr = self.claim_expr(view, col)
            if self.model["views"][view]["columns"][col] != "varchar":
                expr = f"CAST({expr} AS varchar(200))"
            cols.append(f"COALESCE({expr}, {_lit(UNKNOWN)}) AS {g}")
        where = []
        for view, col, vals in self.filters:
            views.add(view)
            self.args += vals
            where.append(f"{self.claim_expr(view, col)} IN ({', '.join('?' for _ in vals)})")
        joins = []
        for view in sorted(views - {self.claim_view}):
            j = _joins(self.model, self.claim_view, view)
            if len(j) != 1:
                raise CompileError(f"no single join path from {self.claim_view} to {view} in semantic/model.yaml")
            joins.append(f"\n    LEFT JOIN semantic.{view} AS {view} ON {view}.{j[0]['to'].split('.')[1]} = "
                         f"f.{j[0]['from'].split('.')[1]}")
        body = (f"SELECT {', '.join(cols)}\n    FROM semantic.{self.claim_view} AS f" + "".join(joins)
                + (f"\n    WHERE {' AND '.join(where)}" if where else ""))
        self.ctes.append(("claims", body))

    def event_source(self, m: dict) -> tuple[str, list[str], str]:
        """FROM clause, WHERE conditions and event-date expression for an event measure (rule 2: own date role)."""
        lo = f"DATEADD(month, -{self.window}, p.period_end)" if self.window else "p.period_start"
        e = m["count"]
        if e == "claim":
            date = f"c.{m['date'].split('.', 1)[1]}"
            frm = f"FROM periods AS p\n    JOIN claims AS c ON {date} >= {lo} AND {date} < p.period_end"
        else:
            view, dcol = self.col(m["date"])
            date = f"e.{dcol}"
            frm = (f"FROM periods AS p\n    JOIN semantic.{view} AS e ON {date} >= {lo} AND {date} < p.period_end\n"
                   f"    JOIN claims AS c ON c.id = e.{self.col(e + '.claim')[1]}")
        where = []
        for k in ("status", "previous_status"):
            if k in m:
                where.append(self.status_in(f"e.{self.col(f'{e}.{k}')[1]}", m[k]))
        if "not_empty" in m:
            alias = f"c.{m['not_empty'].split('.', 1)[1]}"
            empty = self.terms[m["not_empty"]].get("empty") if isinstance(self.terms[m["not_empty"]], dict) else None
            where.append(f"{alias} IS NOT NULL" + (f" AND {alias} <> {_lit(empty)}" if empty is not None else ""))
        return frm, where, date

    def measure(self, name: str) -> None:
        m, g = self.measures[name], [f"c.{x}" for x in self.groups]
        kind = _kind(m)
        if kind == "snapshot":
            keys = ["o.period_label"] + [f"o.{x}" for x in self.groups] + (["o.age_band"] if self.bands else [])
            older = m.get("older_than")
            where = f"\n    WHERE o.age_days > {_lit(self.params[older])}" if older else ""
            body = (f"SELECT {', '.join(keys)}, COUNT(*) AS value\n    FROM open_at AS o{where}\n"
                    f"    GROUP BY {', '.join(keys)}")
        elif kind == "days":
            frm, where, date = self.event_source(self.measures[m["events"]])
            p = self.spec["p"]
            p = self.params[p] if isinstance(p, str) else p
            part = ", ".join(["p.period_label"] + g)
            body = (f"SELECT DISTINCT {part},\n"
                    f"        PERCENTILE_CONT({_lit(float(p))}) WITHIN GROUP "
                    f"(ORDER BY DATEDIFF(day, c.{m['days_from'].split('.', 1)[1]}, {date}))\n"
                    f"            OVER (PARTITION BY {part}) AS value\n    {frm}"
                    + (f"\n    WHERE {' AND '.join(where)}" if where else ""))
        else:
            frm, where, _ = self.event_source(m)
            keys = ", ".join(["p.period_label"] + g)
            body = (f"SELECT {keys}, COUNT(*) AS value\n    {frm}"
                    + (f"\n    WHERE {' AND '.join(where)}" if where else "") + f"\n    GROUP BY {keys}")
        self.ctes.append((f"m_{name}", body))

    def snapshot_ctes(self) -> None:
        """status(c, t) once per query (rules.claim_status_at_t), then Open(c, t) shared by every as-of measure."""
        view, ccol = self.col("claim_status_change.claim")
        _, scol = self.col("claim_status_change.status")
        _, dcol = self.col("claim_status_change.effective_date")
        open_in = self.src(*OPEN)
        # Same-day changes have no order in the source: an open or pending change wins the tie.
        tie = f"CASE WHEN e.{scol} {open_in} THEN 1 ELSE 0 END DESC" if open_in else f"e.{scol} DESC"
        self.ctes.append(("latest", (
            f"SELECT p.period_label, e.{ccol} AS claim_id, e.{scol} AS status,\n"
            f"        ROW_NUMBER() OVER (PARTITION BY p.period_label, e.{ccol} ORDER BY e.{dcol} DESC, {tie}) AS rn\n"
            f"    FROM periods AS p\n    JOIN semantic.{view} AS e ON e.{dcol} <= p.as_of")))
        # Before its first status change a claim is open from its reported date.
        open_src = sorted(s for s, v in self.b["status_map"].items() if v == "open")
        before_first = _lit(open_src[0] if open_src else "open")
        cols = ["p.period_label", "c.id"] + [f"c.{x}" for x in self.groups] + \
            ["DATEDIFF(day, c.reported_date, p.as_of) AS age_days"]
        if self.bands:
            cases = " ".join(f"WHEN DATEDIFF(day, c.reported_date, p.as_of) <= {e} THEN {_lit(lab)}"
                             for e, lab in zip(self.edges, self.bands))
            cols.append(f"CASE {cases} ELSE {_lit(self.bands[-1])} END AS age_band")
        self.ctes.append(("open_at", (
            f"SELECT {', '.join(cols)}\n    FROM periods AS p\n    JOIN claims AS c ON c.reported_date <= p.as_of\n"
            f"    LEFT JOIN latest AS l ON l.period_label = p.period_label AND l.claim_id = c.id AND l.rn = 1\n"
            f"    WHERE {self.status_in(f'COALESCE(l.status, {before_first})', OPEN)}")))

    def build(self, out: str, names: list[str]) -> tuple[str, list[str]]:
        spec = self.spec
        claim_terms = ["claim.id"]
        for n in names:
            m = self.measures[n]
            src = self.measures[m["events"]] if "events" in m else m
            for t in (m.get("days_from"), src.get("date"), src.get("not_empty"),
                      "claim.reported_date" if _kind(m) == "snapshot" else None):
                if t and t.startswith("claim.") and t not in claim_terms:
                    claim_terms.append(t)
        self.periods()
        self.claims(claim_terms)
        if self.snapshot:
            self.snapshot_ctes()
        if self.bands:
            vals = ", ".join(f"({i}, {_lit(lab)})" for i, lab in enumerate(self.bands, 1))
            self.ctes.append(("bands", f"SELECT b.band_no, b.age_band FROM (VALUES {vals}) AS b (band_no, age_band)"))
        for n in names:
            self.measure(n)
        key_cols = self.groups + (["age_band"] if self.bands else [])
        if self.groups:   # rows only where some measure has data
            sel = ", ".join(["period_label"] + key_cols)
            body = "\n    UNION\n    ".join(f"SELECT {sel} FROM m_{n}" for n in names)
        elif self.bands:  # every period, every band
            body = "SELECT p.period_label, b.age_band FROM periods AS p CROSS JOIN bands AS b"
        else:             # every period
            body = "SELECT p.period_label FROM periods AS p"
        self.ctes.append(("keys", body))
        alias = {n: f"m{i}" for i, n in enumerate(names, 1)}
        v = lambda n: f"COALESCE({alias[n]}.value, 0)"  # noqa: E731
        if spec["type"] == "ratio":                     # rule 1: sum, then divide once
            den = " + ".join(v(n) for n in spec["denominator"])
            value = f"{v(spec['numerator'])} * {_lit(float(spec.get('scale', 1)))} / NULLIF({den}, 0)"
        elif spec["type"] == "percentile":
            value = f"{alias[names[0]]}.value"
        else:
            value = v(names[0])
        time_cols = ["p.as_of"] if self.snapshot else ["p.period_start", "p.period_end"]
        select = ["p.period_label", *time_cols, *(f"k.{c}" for c in key_cols), f"{value} AS {out}"]
        joins = ["JOIN periods AS p ON p.period_label = k.period_label"]
        if self.bands:
            joins.append("JOIN bands AS b ON b.age_band = k.age_band")
        for n in names:
            on = " AND ".join(f"{alias[n]}.{c} = k.{c}" for c in ["period_label"] + key_cols)
            joins.append(f"LEFT JOIN m_{n} AS {alias[n]} ON {on}")
        order = [time_cols[0], *(f"k.{c}" for c in self.groups)] + (["b.band_no"] if self.bands else [])
        sql = ("WITH " + ",\n".join(f"{name} AS (\n    {body}\n)" for name, body in self.ctes)
               + f"\nSELECT TOP ({self.row_cap}) " + ",\n       ".join(select)
               + "\nFROM keys AS k\n" + "\n".join(joins) + "\nORDER BY " + ", ".join(order) + ";\n")
        return sql, ["period_label", *(c.split(".")[1] for c in time_cols), *key_cols, out]


def compile_metric(request: dict, layer: dict | None = None, *, allow_draft: bool = False,
                   row_cap: int = ROW_CAP) -> dict:
    """Compile one metric request to one SQL statement. Raises CompileError with a business-language reason."""
    layer = load_layer() if layer is None else layer
    if layer is None or layer["missing"]:
        raise CompileError("this repo has no complete metric layer (library, metric specs, binding, model)")
    extra = set(request) - REQUEST_KEYS
    if extra:
        raise CompileError(f"unknown request fields: {', '.join(sorted(extra))}")
    kid = request.get("metric")
    lib, b = library_kpis(layer), layer["binding"]
    if kid not in lib:
        raise CompileError(f"{kid!r} is not a KPI in library {layer['library'].get('version')}")
    kpi, spec = lib[kid], (layer["specs"].get("kpis") or {}).get(kid)
    label = f"{kid} {kpi['name']}"
    if kpi.get("status") == "retired":
        raise CompileError(f"{label} is retired")
    if spec is None:
        raise CompileError(f"{label} has no metric spec yet")
    review = (b.get("kpis") or {}).get(kid)
    measures = layer["specs"]["measures"]
    missing = sorted(t for t in set(kpi.get("required_terms") or []) | spec_terms(spec, measures, b)
                     if t not in b.get("terms", {}))
    if review is None or missing:
        why = f"needs terms this star does not bind: {', '.join(missing)}" if missing else "is not bound yet"
        raise CompileError(f"{label} {why} ({b.get('binding')})")
    served = kpi.get("status") == "approved" and review == "approved"
    if not served and not allow_draft:
        raise CompileError(f"{label} is not approved yet (library: {kpi.get('status')}, binding review: {review}); "
                           "a number is served only after both approvals")
    dims_lib = kpi.get("dimensions") or []
    grains = [g for d in dims_lib for g in (b.get("grains") or {}).get(d, [])
              if g in (SNAPSHOT_GRAINS if spec["time"] == "as_of" else PERIOD_GRAINS)]
    when = _when(request, kid, spec["time"], grains)

    bound_dims = b.get("dimensions") or {}
    want = list(spec.get("by") or []) + [g for g in request.get("group_by") or [] if g != "age_band"]
    for d in want:
        if d in (b.get("grains") or {}):
            raise CompileError(f"{d} is a time dimension: ask for grain instead of group_by")
        if d not in dims_lib:
            raise CompileError(f"{kid} cannot be grouped by {d}; its dimensions are {', '.join(dims_lib)}")
        if d not in bound_dims:
            raise CompileError(f"{d} is not bound in this star ({b.get('binding')})")
    groups = [d for d in dims_lib if d in want]          # library order: the same request gives the same SQL

    model, filters = layer["model"], []
    claim_view = _view_col(_target(b["terms"]["claim"]))[0]
    for key in sorted(request.get("filters") or {}):
        vals = request["filters"][key]
        vals = vals if isinstance(vals, list) else [vals]
        if not 1 <= len(vals) <= 50 or not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in vals):
            raise CompileError(f"filter {key} takes 1 to 50 text or whole-number values")
        if key in bound_dims:
            if key not in dims_lib:
                raise CompileError(f"{kid} cannot be filtered by {key}; its dimensions are {', '.join(dims_lib)}")
            view, col = _view_col(_target(b["terms"][bound_dims[key]]))
        else:
            view, _, col = key.partition(".")
            if col not in (model["views"].get(view) or {}).get("columns", {}) or view == claim_view:
                raise CompileError(f"filter {key} must be a bound dimension or a dimension column (view.column)")
            if len(_joins(model, claim_view, view)) != 1:
                raise CompileError(f"filter {key}: no single join path from {claim_view} to {view}")
        filters.append((view, col, vals))

    defaults = {p: v.get("default") for p, v in (kpi.get("parameters") or {}).items()}
    params = {p: (b.get("parameters") or {}).get(p, d) for p, d in defaults.items()}
    names = kpi_measures(spec)
    builder = _Sql(layer, kid, spec, when, params, groups, filters, row_cap)
    sql, columns = builder.build(_out_name(kpi), names)
    used = set().union(*(measure_terms(n, measures) for n in names))
    notes = [f"{t} is interim: {' '.join(str(why).split())}" for t, why in (b.get("interim") or {}).items()
             if t in used]
    notes += [p["point"] for p in layer["library"].get("open_points") or [] if p.get("kpi") == kid]
    return {"metric": kid, "name": kpi["name"], "unit": kpi.get("unit"), "time": spec["time"], "sql": sql,
            "params": builder.args, "columns": columns,
            "request": {**when, "group_by": groups, "filters": {k: v for k, v in sorted((request.get("filters")
                                                                                        or {}).items())}},
            "parameters": params, "status": {"library": kpi.get("status"), "binding": review, "served": served},
            "versions": {"library": layer["library"].get("version"), "specs": layer["specs"].get("version"),
                         "binding": b.get("version")},
            "knowledge_commit": layer.get("commit", ""), "notes": notes}


def reference_requests(layer: dict) -> dict[str, dict]:
    """Every bound KPI once for the reference period or as-of date, and at each grain it allows over two years."""
    out = {}
    lib, specs, b = library_kpis(layer), layer["specs"].get("kpis") or {}, layer["binding"]
    for kid in sorted(b.get("kpis") or {}):
        spec, dims = specs[kid], lib[kid].get("dimensions") or []
        if spec["time"] == "as_of":
            out[f"{kid}__as_of"] = {"metric": kid, "as_of": REFERENCE["as_of"]}
        else:
            out[f"{kid}__period"] = {"metric": kid, "period_start": REFERENCE["period_start"],
                                     "period_end": REFERENCE["period_end"]}
        allowed = SNAPSHOT_GRAINS if spec["time"] == "as_of" else PERIOD_GRAINS
        for g in [g for d in dims for g in (b.get("grains") or {}).get(d, []) if g in allowed]:
            out[f"{kid}__{g}"] = {"metric": kid, "grain": g, "period_start": REFERENCE["range_start"],
                                  "period_end": REFERENCE["range_end"]}
    return out


def snapshot_text(result: dict) -> str:
    return result["sql"] + "-- params: " + json.dumps(result["params"]) + "\n"


# ------------------------------------------------------------------ CLI
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("metric", nargs="?", help="KPI id, for example CLM-003")
    ap.add_argument("--period", nargs=2, metavar=("START", "END"), help="half-open period [START, END)")
    ap.add_argument("--as-of")
    ap.add_argument("--relative", help="last_<n>_months, counted back from --as-of")
    ap.add_argument("--grain", help="month | quarter | year | month_end | quarter_end | year_end")
    ap.add_argument("--group-by", nargs="*", default=[])
    ap.add_argument("--filter", action="append", default=[], help="dimension=value[,value...]")
    ap.add_argument("--allow-draft", action="store_true", help="compile KPIs that are not approved yet")
    ap.add_argument("--json", action="store_true", help="print the whole result as JSON")
    ap.add_argument("--all", action="store_true", help="compile every bound KPI at every grain it allows")
    ap.add_argument("--out", type=Path, help="with --all: write <name>.sql files here")
    args = ap.parse_args()
    layer = load_layer()
    if args.all:
        for name, req in reference_requests(layer).items():
            text = snapshot_text(compile_metric(req, layer, allow_draft=args.allow_draft))
            if args.out:
                args.out.mkdir(parents=True, exist_ok=True)
                (args.out / f"{name}.sql").write_text(text, encoding="utf-8")
            print(f"compiled {name}")
        return
    if not args.metric:
        ap.error("give a metric or --all")
    req = {"metric": args.metric, "as_of": args.as_of, "relative": args.relative, "grain": args.grain,
           "group_by": args.group_by,
           "filters": {k: v.split(",") for k, _, v in (f.partition("=") for f in args.filter)}}
    if args.period:
        req["period_start"], req["period_end"] = args.period
    try:
        result = compile_metric({k: v for k, v in req.items() if v}, layer, allow_draft=args.allow_draft)
    except CompileError as e:
        sys.exit(f"Refused: {e}")
    print(json.dumps(result, indent=2) if args.json else snapshot_text(result))


if __name__ == "__main__":
    main()
