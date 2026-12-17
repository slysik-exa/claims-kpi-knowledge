"""Offline tests for the metric layer: the 4 validator rules, compiled-SQL snapshots, and refusals.

  python -m pytest tests -q                         run
  UPDATE_SNAPSHOTS=1 python -m pytest tests -q      rewrite tests/snapshots after an intended SQL change
"""
from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import metric_compiler as M  # noqa: E402

SNAPSHOTS = Path(__file__).resolve().parent / "snapshots"
LAYER = M.load_layer(commit="test")
P = {"period_start": "2025-07-01", "period_end": "2025-10-01"}


def layer(**changes):
    """A deep copy of the real layer with changes applied by callables: layer(binding=lambda b: ...)."""
    out = copy.deepcopy(LAYER)
    for part, change in changes.items():
        change(out[part])
    return out


def compile_(req, lyr=None, **kw):
    return M.compile_metric(req, lyr or LAYER, allow_draft=kw.pop("allow_draft", True), **kw)


def lib_kpi(lib, kid):
    return next(k for k in lib["kpis"] if k["id"] == kid)


# ------------------------------------------------------------------ validator: the 4 rules
def test_real_files_are_valid():
    assert M.validate_layer(LAYER) == []
    assert M.coverage(LAYER)["library"] == 72


def _set(d, path, value):
    *keys, last = path
    for k in keys:
        d = d[k]
    if value is KeyError:
        del d[last]
    else:
        d[last] = value


BROKEN = {
    # rule 1: library
    "duplicate id": ("library", lambda lib: lib["kpis"].append(dict(lib["kpis"][0])), "duplicate KPI id CLM-001"),
    "term not in glossary": ("library", lambda lib: lib["kpis"][0]["required_terms"].append("claim.colour"),
                             "term claim.colour is not in the glossary"),
    "library version drift": ("specs", lambda s: _set(s, ["library_version"], "0.3.0"), "is not the library's 0.4.0"),
    # rule 2: specs
    "spec term misspelt": ("specs", lambda s: _set(s, ["measures", "new_claims", "date"], "claim.report_date"),
                           "uses claim.report_date, which is not a glossary term"),
    "parameter of another KPI": ("specs", lambda s: _set(s, ["kpis", "CLM-008A", "p"], "close_percentile"),
                                 "CLM-008A uses parameter close_percentile, which CLM-008A does not declare"),
    "unknown measure": ("specs", lambda s: _set(s, ["kpis", "CLM-002", "measure"], "new_claim"),
                        "uses measure new_claim, which is not defined"),
    "status not in library": ("specs", lambda s: _set(s, ["measures", "close_events", "status"], ["shut"]),
                              "is not a library status"),
    # rule 3: binding and model
    "binding column misspelt": ("binding", lambda b: _set(b, ["terms", "claim.reported_date"],
                                                          "semantic.fact_claim.reported_dat"),
                                "no column reported_dat in semantic.fact_claim"),
    "binding term misspelt": ("binding", lambda b: _set(b, ["terms", "claim.reportd_date"],
                                                        "semantic.fact_claim.reported_date"),
                              "claim.reportd_date is not a glossary term"),
    "required term unbound": ("binding", lambda b: _set(b, ["terms", "claim.reported_date"], KeyError),
                              "CLM-001 needs unbound terms: claim.reported_date"),
    "parameter type": ("binding", lambda b: _set(b, ["parameters", "old_claim_days"], "365"),
                       "parameter old_claim_days = '365' does not match the library type"),
    "no join path": ("binding", lambda b: _set(b, ["terms", "claim.line_of_business"],
                                               "semantic.dim_party.party_type_code"),
                     "has no single join path from fact_claim"),
    "model join to a missing column": ("model", lambda m: _set(m, ["joins", 0, "to"], "fact_claim.nope"),
                                       "fact_claim.nope is not a column"),
    "bad status map": ("binding", lambda b: _set(b, ["status_map", "closed"], "done"),
                       "status_map closed: done is not a library status"),
    # rule 4: time kinds
    "as-of measure in a period KPI": ("specs", lambda s: _set(s, ["kpis", "CLM-002", "measure"], "open_claims"),
                                      "CLM-002 is a period KPI but measure open_claims is as-of"),
    "period measure in an as-of KPI": ("specs", lambda s: _set(s, ["kpis", "CLM-001", "measure"], "new_claims"),
                                       "CLM-001 is an as-of KPI but measure new_claims is period"),
}


@pytest.mark.parametrize("case", BROKEN)
def test_validator_fails_on_each_broken_example(case):
    part, change, message = BROKEN[case]
    errors = M.validate_layer(layer(**{part: change}))
    assert any(message in e for e in errors), errors


def test_missing_layer_file_is_an_error_and_no_layer_is_fine():
    read = lambda p: None if p == M.FILES["model"] else (M.REPO / p).read_text(encoding="utf-8")  # noqa: E731
    assert M.validate_layer(M.load_layer(read, commit="x")) == ["semantic/model.yaml: missing (the metric layer "
                                                                 "needs all four files)"]
    assert M.load_layer(lambda p: None) is None and M.validate_layer(None) == []


# ------------------------------------------------------------------ snapshots
@pytest.mark.parametrize("name", M.reference_requests(LAYER))
def test_compiled_sql_matches_snapshot(name):
    text = M.snapshot_text(compile_(M.reference_requests(LAYER)[name]))
    path = SNAPSHOTS / f"{name}.sql"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOTS.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    assert path.exists(), f"no snapshot for {name}: run with UPDATE_SNAPSHOTS=1"
    assert text == path.read_text(encoding="utf-8"), f"{name} SQL changed: review it, then UPDATE_SNAPSHOTS=1"


def test_every_bound_kpi_has_snapshots_at_every_grain():
    names = set(M.reference_requests(LAYER))
    assert len(names) == 33
    assert {"CLM-001__month_end", "CLM-003__quarter", "CLM-008B__year", "CLM-009A__as_of"} <= names


def test_deterministic_and_normalized():
    a = compile_({"metric": "CLM-001", "as_of": "2025-09-30", "group_by": ["adjuster_group", "adjuster"]})
    b = compile_({"metric": "CLM-001", "as_of": "2025-09-30", "group_by": ["adjuster", "adjuster_group"]})
    assert a["sql"] == b["sql"] and a["request"]["group_by"] == ["adjuster", "adjuster_group"]


# ------------------------------------------------------------------ compilation rules
def test_ratio_sums_then_divides_once():
    sql = compile_({"metric": "CLM-003", **P})["sql"]
    assert "COALESCE(m1.value, 0) * 100.0 / NULLIF(COALESCE(m2.value, 0) + COALESCE(m3.value, 0), 0)" in sql
    assert "AVG(" not in sql


def test_each_measure_uses_its_own_date_role():
    sql = compile_({"metric": "CLM-003", **P})["sql"]
    assert "JOIN claims AS c ON c.reported_date >= p.period_start" in sql                # new claims
    assert sql.count("JOIN semantic.claim_status_change AS e ON e.effective_date >= p.period_start") == 2


def test_status_values_come_from_the_status_map():
    sql = compile_({"metric": "CLM-003", **P})["sql"]
    assert "e.status IN ('open') AND e.previous_status IN ('closed')" in sql            # no pending in the source
    lyr = layer(binding=lambda b: b["status_map"].update({"suspended": "pending"}))
    assert "e.status IN ('open', 'suspended')" in compile_({"metric": "CLM-003", **P}, lyr)["sql"]


def test_snapshot_is_evaluated_per_as_of_date():
    r = compile_({"metric": "CLM-001", "grain": "month_end", "period_start": "2025-01-01", "period_end": "2026-01-01"})
    assert "WHERE d.full_date = d.month_end AND d.full_date >= ? AND d.full_date < ?" in r["sql"]
    assert "ROW_NUMBER() OVER (PARTITION BY p.period_label, e.claim_sk" in r["sql"]
    assert "SUM(" not in r["sql"] and r["columns"] == ["period_label", "as_of", "open_claim_inventory"]


def test_percentile_uses_parameter_and_binding_override():
    assert "PERCENTILE_CONT(0.5)" in compile_({"metric": "CLM-008A", **P})["sql"]
    assert "PERCENTILE_CONT(0.9)" in compile_({"metric": "CLM-008B", **P})["sql"]
    lyr = layer(binding=lambda b: b["parameters"].update(close_percentile=0.95))
    r = compile_({"metric": "CLM-008B", **P}, lyr)
    assert "PERCENTILE_CONT(0.95)" in r["sql"] and r["parameters"] == {"close_percentile": 0.95}


def test_bands_from_parameter():
    r = compile_({"metric": "CLM-009A", "as_of": "2025-09-30"})
    assert "(6, '731+')" in r["sql"] and "CROSS JOIN bands" in r["sql"]
    assert r["columns"] == ["period_label", "as_of", "age_band", "open_claims_by_age_band"]


def test_aged_threshold_and_trailing_window():
    assert "WHERE o.age_days > 365" in compile_({"metric": "CLM-009B", "as_of": "2025-09-30"})["sql"]
    lyr = layer(binding=lambda b: b["parameters"].update(window_months=12))
    assert "DATEADD(month, -12, p.period_end)" in compile_({"metric": "CLM-010", **P}, lyr)["sql"]


def test_group_by_joins_only_model_paths_and_labels_unknown():
    sql = compile_({"metric": "CLM-002", **P, "group_by": ["line_of_business"]})["sql"]
    assert "LEFT JOIN semantic.dim_loss_profile AS dim_loss_profile ON dim_loss_profile.loss_profile_sk = " \
           "f.loss_profile_sk" in sql
    assert "COALESCE(dim_loss_profile.lob_code, '(Unknown)') AS line_of_business" in sql


def test_caseload_is_always_by_adjuster():
    r = compile_({"metric": "CLM-004", "as_of": "2025-09-30"})
    assert r["request"]["group_by"] == ["adjuster"] and "adjuster" in r["columns"]
    assert any("current adjuster" in n for n in r["notes"])


def test_user_values_are_bound_never_inlined():
    r = compile_({"metric": "CLM-002", **P, "filters": {"line_of_business": ["O'Brien", "AUTO"]}})
    assert "O'Brien" not in r["sql"] and "IN (?, ?)" in r["sql"]
    assert r["params"] == ["2025-07-01 to 2025-10-01", "2025-07-01", "2025-10-01", "O'Brien", "AUTO"]
    assert "2025-07-01" not in r["sql"]


def test_row_cap_and_result_metadata():
    r = compile_({"metric": "CLM-024", **P}, row_cap=50)
    assert "SELECT TOP (50) " in r["sql"]
    assert r["versions"] == {"library": "0.4.0", "specs": "0.1.0", "binding": "0.1.0"}
    assert r["knowledge_commit"] == "test" and r["status"] == {"library": "draft", "binding": "draft", "served": False}
    assert any("interim" in n for n in r["notes"])
    assert not compile_({"metric": "CLM-002", **P})["notes"]              # reads no status history


def test_relative_periods_resolve_to_complete_months():
    assert M.resolve_relative("last_3_months", M.dt.date(2025, 11, 30)) == (M.dt.date(2025, 9, 1),
                                                                            M.dt.date(2025, 12, 1))
    assert M.resolve_relative("last_3_months", M.dt.date(2025, 11, 15)) == (M.dt.date(2025, 8, 1),
                                                                            M.dt.date(2025, 11, 1))
    r = compile_({"metric": "CLM-002", "as_of": "2025-11-30", "relative": "last_3_months", "grain": "month"})
    assert r["params"] == ["2025-09-01", "2025-12-01"]


def test_served_only_after_both_approvals():
    with pytest.raises(M.CompileError, match="not approved yet"):
        M.compile_metric({"metric": "CLM-002", **P}, LAYER)
    lib_only = layer(library=lambda lib: lib_kpi(lib, "CLM-002").update(status="approved"))
    with pytest.raises(M.CompileError, match="binding review: draft"):
        M.compile_metric({"metric": "CLM-002", **P}, lib_only)
    both = layer(library=lambda lib: lib_kpi(lib, "CLM-002").update(status="approved"),
                 binding=lambda b: b["kpis"].update({"CLM-002": "approved"}))
    assert M.compile_metric({"metric": "CLM-002", **P}, both)["status"]["served"] is True
    retired = layer(library=lambda lib: lib_kpi(lib, "CLM-002").update(status="retired"))
    with pytest.raises(M.CompileError, match="retired"):
        compile_({"metric": "CLM-002", **P}, retired)


REFUSED = {
    "unknown KPI": ({"metric": "CLM-999", **P}, "is not a KPI in library 0.4.0"),
    "no spec yet": ({"metric": "CLM-005A", **P}, "has no metric spec yet"),
    "unbound dimension": ({"metric": "CLM-002", **P, "group_by": ["client"]}, "client is not bound"),
    "not a KPI dimension": ({"metric": "CLM-003", **P, "group_by": ["catastrophe"]}, "cannot be grouped by catastrophe"),
    "time dimension as group": ({"metric": "CLM-002", **P, "group_by": ["month"]}, "ask for grain"),
    "grain not bound": ({"metric": "CLM-020A", **P, "grain": "month"}, "it allows no grain"),
    "grain of the other kind": ({"metric": "CLM-001", "grain": "quarter", **P}, "cannot be returned by quarter"),
    "period KPI without period": ({"metric": "CLM-002", "as_of": "2025-09-30"}, "is a period KPI"),
    "as-of KPI with a period": ({"metric": "CLM-001", **P}, "is an as-of KPI"),
    "bad date": ({"metric": "CLM-002", "period_start": "2025-13-01", "period_end": "2025-10-01"}, "must be a date"),
    "empty period": ({"metric": "CLM-002", "period_start": "2025-10-01", "period_end": "2025-10-01"},
                     "must be before period_end"),
    "unknown field": ({"metric": "CLM-002", **P, "top": 5}, "unknown request fields: top"),
    "fact column filter": ({"metric": "CLM-002", **P, "filters": {"fact_claim.claim_sk": [1]}},
                           "must be a bound dimension or a dimension column"),
    "filter without one path": ({"metric": "CLM-002", **P, "filters": {"dim_party.party_type_code": ["X"]}},
                                "no single join path"),
    "filter value type": ({"metric": "CLM-002", **P, "filters": {"line_of_business": [True]}}, "1 to 50 text"),
    "relative and dates": ({"metric": "CLM-002", **P, "as_of": "2025-11-30", "relative": "last_3_months"},
                           "not both"),
    "bad relative": ({"metric": "CLM-002", "as_of": "2025-11-30", "relative": "last_quarter"}, "last_<n>_months"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_refusals_name_the_reason(case):
    req, message = REFUSED[case]
    with pytest.raises(M.CompileError, match=message.replace("(", r"\(").replace(")", r"\)")):
        compile_(req)


def test_unbound_required_term_is_named():
    lyr = layer(binding=lambda b: b["terms"].pop("claim.catastrophe"))
    with pytest.raises(M.CompileError, match="needs terms this star does not bind: claim.catastrophe"):
        compile_({"metric": "CLM-020A", **P}, lyr)
