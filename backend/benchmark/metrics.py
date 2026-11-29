"""Layered metric extraction for the CAD Agent eval harness.

Pure functions, no LLM / Docker / network. Everything here is computed from an
already-produced `GenerateResponse` plus the case spec, so this module is cheap to
import and trivial to unit-test (the response is duck-typed — tests can pass a
SimpleNamespace).

Metric layers (see benchmark plan):
  L0 执行    : executed                          (response.success)
  L1 几何    : watertight / printable / verdict  (validation / inspect_report)
  L2 意图    : dim_match / part_type_match / feature_match
  L3 制造    : dfm_score                         (dfm_analysis.design_score)
  过程       : attempts / one_shot / exec_time_ms

The headline per-case judgment is `passed`, which is PATH-AWARE:
  - 2D cases  : executed AND a 2D file (dxf/svg) was produced AND intent checks ok
  - 3D cases  : executed AND printable-as-expected AND intent checks ok

`verdict_pass` (inspect_report.verdict == "pass") is tracked separately as the
honesty-driven geometry headline; `passed` is the practically-usable judgment.

Design note on the `is not False` pattern: an intent check is `None` when it was
not requested for a case (no expected_dims, etc.). `None` must NEVER block a pass —
only an explicit `False` does. So composites use `x is not False`.
"""
from __future__ import annotations

import math
import re

# Feature names (the part before ':' in a plan.features string) that denote a hole.
_HOLE_FEATURE_RE = re.compile(r"hole|bore|cbore|csk|counterbore|countersink", re.I)


def parse_feature_counts(features) -> dict:
    """Parse CADPlan.features (list of 'name:k=v,k=v' strings) into aggregate counts.

    Returns a dict currently carrying {'holes': <int>}. Defensive: the feature
    strings are LLM-generated free-form text (schemas.py only enforces list[str]),
    so anything unparseable is skipped rather than raising.

    Example feature strings (prompts.py:20):
        "shell:thickness=2"
        "through_hole:diameter=3.2,count=4,pattern=rectangular,..."
        "fillet:radius=2,edges=all_vertical"
    """
    holes = 0
    if not features:
        return {"holes": 0}
    for feat in features:
        if not isinstance(feat, str) or ":" not in feat:
            # also handle a bare "hole" with no params
            if isinstance(feat, str) and _HOLE_FEATURE_RE.search(feat):
                holes += 1
            continue
        name, _, rest = feat.partition(":")
        if not _HOLE_FEATURE_RE.search(name):
            continue
        # find count=N; default 1 hole if the feature names a hole but omits count
        count = 1
        for token in rest.split(","):
            k, _, v = token.partition("=")
            if k.strip().lower() == "count":
                try:
                    count = int(float(v.strip()))
                except (ValueError, TypeError):
                    count = 1
                break
        holes += count
    return {"holes": holes}


def _bbox_extents(bbox) -> list[float] | None:
    """Return [dx, dy, dz] from a BoundingBox-like object, or None."""
    if bbox is None:
        return None
    try:
        return [
            bbox.x_max - bbox.x_min,
            bbox.y_max - bbox.y_min,
            bbox.z_max - bbox.z_min,
        ]
    except AttributeError:
        return None


def dims_match(bbox, expected: dict, tol: float = 0.10) -> bool | None:
    """Compare actual bbox extents to expected dims, orientation-independent.

    Mirrors benchmark/runner.py:62-82: sort both extent triples descending and
    compare each within relative `tol`. Returns None when there's nothing to
    compare (no expected dims, no bbox). Only expected values > 0 are checked.
    """
    if not expected:
        return None
    actual = _bbox_extents(bbox)
    if actual is None:
        return None
    actual_sorted = sorted(actual, reverse=True)
    expected_sorted = sorted(
        [expected.get("width", 0), expected.get("height", 0), expected.get("depth", 0)],
        reverse=True,
    )
    return all(
        abs(a - e) / max(e, 1) < tol
        for a, e in zip(actual_sorted, expected_sorted)
        if e > 0
    )


def _get_inspect(response):
    return getattr(response, "inspect_report", None)


def _get_validation(response):
    return getattr(response, "validation", None)


def _watertight(response) -> bool | None:
    insp = _get_inspect(response)
    if insp is not None:
        return getattr(insp, "is_watertight", None)
    val = _get_validation(response)
    if val is not None:
        return getattr(val, "is_watertight", None)
    return None


def _printable(response) -> bool | None:
    insp = _get_inspect(response)
    if insp is not None and getattr(insp, "printable", None) is not None:
        return insp.printable
    val = _get_validation(response)
    if val is not None:
        return getattr(val, "printable", None)
    return None


def _bbox(response):
    val = _get_validation(response)
    if val is not None and getattr(val, "bounding_box", None) is not None:
        return val.bounding_box
    insp = _get_inspect(response)
    if insp is not None:
        return getattr(insp, "bounding_box", None)
    return None


def _solid_count(response) -> int | None:
    """Read an explicit solid count when an authoritative response exposes it."""
    for source in (_get_inspect(response), _get_validation(response)):
        value = getattr(source, "solid_count", None) if source is not None else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _valid_solid(response) -> bool | None:
    """Read only an explicitly named valid-solid check, never an aggregate verdict."""
    for source in (_get_inspect(response), _get_validation(response)):
        if source is None:
            continue
        value = getattr(source, "valid_solid", None)
        if isinstance(value, bool):
            return value
        for check in getattr(source, "checks", ()) or ():
            name = str(getattr(check, "name", "")).casefold()
            if name in {"valid_solid", "geometry_valid", "solid_valid"}:
                status = str(getattr(check, "status", "")).casefold()
                if status in {"pass", "fail"}:
                    return status == "pass"
    return None


def _evidence(response) -> dict:
    bbox = _bbox(response)
    extents = _bbox_extents(bbox)
    solid_count = _solid_count(response)
    valid_solid = _valid_solid(response)
    return {
        "bbox_extents_mm": extents,
        "watertight": _watertight(response),
        "printable": _printable(response),
        "solid_count": solid_count,
        "valid_solid": valid_solid,
        "authority": {
            "bbox_extents_mm": "independent_geometry" if extents is not None else "unavailable",
            "watertight": "independent_geometry" if _watertight(response) is not None else "unavailable",
            "printable": "independent_geometry" if _printable(response) is not None else "unavailable",
            "solid_count": "independent_geometry" if solid_count is not None else "unavailable",
            "valid_solid": "independent_geometry" if valid_solid is not None else "unavailable",
        },
    }


def _has_2d_output(response) -> bool:
    files = getattr(response, "files", None) or {}
    return any(k in files for k in ("dxf", "svg"))


def extract_metrics(response, case: dict, wall_time_ms: int | None = None) -> dict:
    """Extract one run's flat metric dict from a GenerateResponse + case spec.

    `response` may be None (e.g. the pipeline raised); that yields an all-failed
    metric row so a crash counts as a real failure, not a gap.
    """
    path = case.get("path", "extrude_cut")
    is_2d = path == "2d"
    tol = case.get("tol", 0.10)

    if response is None:
        return {
            "executed": False, "verdict": None, "verdict_pass": None,
            "watertight": None, "printable": None,
            "dim_match": None, "part_type_match": None, "feature_match": None,
            "dfm_score": None, "attempts": 0, "one_shot": None,
            "exec_time_ms": 0, "wall_time_ms": wall_time_ms or 0,
            "error": "pipeline raised / None response", "passed": False,
            "evidence": {
                "bbox_extents_mm": None,
                "watertight": None,
                "printable": None,
                "solid_count": None,
                "valid_solid": None,
                "authority": {},
            },
        }

    executed = bool(getattr(response, "success", False))
    insp = _get_inspect(response)
    verdict = getattr(insp, "verdict", None) if insp is not None else None
    verdict_pass = verdict == "pass" if verdict is not None else None

    watertight = _watertight(response)
    printable = _printable(response)
    bbox = _bbox(response)

    # --- L2 intent ---
    dim_match = dims_match(bbox, case.get("expected_dims"), tol) if executed else None

    part_type_match = None
    exp_pt = case.get("expected_part_type")
    plan = getattr(response, "plan", None)
    if exp_pt and plan is not None:
        part_type_match = getattr(plan, "part_type", None) == exp_pt

    feature_match = None
    exp_feat = case.get("expected_features")
    if exp_feat and plan is not None:
        got = parse_feature_counts(getattr(plan, "features", None))
        # exact match on each requested key (currently only 'holes' supported)
        feature_match = all(got.get(k) == v for k, v in exp_feat.items())

    # --- L3 dfm ---
    dfm = getattr(response, "dfm_analysis", None)
    dfm_score = dfm.get("design_score") if isinstance(dfm, dict) else None

    # --- process ---
    attempts = int(getattr(response, "attempts", 0) or 0)
    one_shot = executed and attempts == 1 if attempts > 0 else None
    exec_time_ms = int(getattr(response, "execution_time_ms", 0) or 0)
    err = getattr(response, "error", None)
    error = None if err is None else str(err)

    # `passed` is gated ONLY on actual geometry facts (executed + printable + dims),
    # all of which come from the produced STL / bbox and are reliable. part_type_match
    # and feature_match derive from the planner's free-form understanding (not the
    # geometry), so they are recorded as diagnostics but must NOT gate pass/fail —
    # otherwise a geometrically-correct model fails on a classification wobble.
    intent_ok = dim_match is not False

    if is_2d:
        passed = executed and _has_2d_output(response) and intent_ok
    else:
        should_print = case.get("should_be_printable", True)
        if should_print:
            printable_ok = printable is True
        else:
            # not a printability case: require a real measured solid (inspect present)
            printable_ok = insp is not None and verdict is not None
        passed = executed and printable_ok and intent_ok

    return {
        "executed": executed,
        "verdict": verdict,
        "verdict_pass": verdict_pass,
        "watertight": watertight,
        "printable": printable,
        "dim_match": dim_match,
        "part_type_match": part_type_match,
        "feature_match": feature_match,
        "dfm_score": dfm_score,
        "attempts": attempts,
        "one_shot": one_shot,
        "exec_time_ms": exec_time_ms,
        "wall_time_ms": wall_time_ms if wall_time_ms is not None else 0,
        "error": error,
        "passed": passed,
        "evidence": _evidence(response),
    }


def apply_artifact_gate(row: dict, case: dict, evidence: dict) -> dict:
    """Require materialized, parseable artifacts before a run can pass.

    The semantic/geometry metrics and the artifact checks are intentionally
    separate: the former evaluates the design, while this gate prevents a
    successful response with missing or corrupt deliverables from being counted
    as a product success.
    """
    normalized = dict(evidence)
    if case.get("path") == "2d":
        gate_passed = normalized.get("dxf_readable") is True
    else:
        gate_passed = (
            normalized.get("step_readable") is True
            and normalized.get("stl_readable") is True
            and normalized.get("geometry_nonempty") is True
            and int(normalized.get("rendered_views") or 0) >= 4
        )

    normalized["passed"] = gate_passed
    gated = dict(row)
    gated["artifact_gate"] = normalized
    gated["passed"] = bool(row.get("passed")) and gate_passed
    return gated


# --- aggregation helpers ------------------------------------------------------

def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return (sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) ** 0.5


def _rate_stats(bool_runs: list[bool | None]) -> dict:
    """Aggregate a nullable boolean metric without treating missing as false."""
    values = [value for value in bool_runs if isinstance(value, bool)]
    xs = [1.0 if value else 0.0 for value in values]
    return {
        "mean": round(_mean(xs), 4) if xs else None,
        "std": round(_std(xs), 4) if xs else None,
        "n": len(xs),
        "total": len(bool_runs),
    }


def _status_counts(values: list[str], expected: tuple[str, ...]) -> dict:
    counts = {status: 0 for status in expected}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    counts["total"] = len(values)
    return counts


def _final_gate_status(row: dict) -> str:
    from benchmark.cad_test_gate import cad_test_delivery_passed, current_model_verdict

    if row.get("evaluation_scope") == "cad_test" or "cad_test" in row:
        if current_model_verdict(row) is None and row.get("passed") is True:
            return "unavailable"
        if row.get("passed") is True and not cad_test_delivery_passed(row):
            return "failed"
    if row.get("passed") is True:
        return "passed"
    evaluation_status = row.get("evaluation_status")
    if evaluation_status in {"pending", "blocked", "unavailable"}:
        return evaluation_status
    if row.get("executed") is True:
        return "failed"
    if row.get("executed") is False:
        return "blocked"
    return "unavailable"


def _cad_test_status(row: dict) -> str:
    from benchmark.cad_test_gate import current_model_verdict

    cad_test = row.get("cad_test")
    if not isinstance(cad_test, dict):
        return "unavailable"
    status = str(cad_test.get("status") or "").casefold()
    if status in {"passed", "pass", "succeeded", "failed", "fail"} and current_model_verdict(row) is None:
        return "unavailable"
    if status in {"passed", "pass", "succeeded"}:
        return "passed"
    if status in {"failed", "fail"}:
        return "failed"
    if status == "blocked":
        return "blocked"
    if status in {"error", "unknown", "unavailable"}:
        return "unavailable"
    if status in {"not_applicable", "not applicable", "skipped"}:
        return "not_applicable"
    return "unavailable"


def _process_status(row: dict) -> str:
    process = row.get("process_evaluation")
    if not isinstance(process, dict):
        return "unavailable"
    status = str(process.get("status") or "").casefold()
    if status in {"measured", "partial", "unavailable"}:
        return status
    return "unavailable"


def _optional_metric(row: dict, key: str) -> bool | None:
    value = row.get(key)
    if not isinstance(value, bool):
        return None
    if key == "verdict_pass" and row.get("verdict") is None:
        return None
    if key == "one_shot" and int(row.get("attempts") or 0) <= 0:
        return None
    return value


_PROCESS_VERSION = "cad-agent-process-metrics.v2"
_PROCESS_MEANS = {
    "avg_workflow_activity_count": "workflow_activity_count",
    "avg_cad_operation_count": "cad_operation_count",
    "avg_repair_count": "repair_count",
    "avg_retry_call_count": "retry_call_count",
    "avg_failed_call_count": "failed_call_count",
    "avg_total_call_count": "total_call_count",
    "avg_activity_duration_ms": "activity_duration_ms",
    "avg_total_duration_ms": "total_duration_ms",
}
_PROCESS_RATES = {
    "geometry_pass_rate": "geometry_status",
    "dfm_pass_rate": "dfm_status",
    "visual_pass_rate": "visual_status",
}


def process_metric_value(process: dict, key: str) -> float | None:
    if process.get("status") not in {"measured", "partial"}:
        return None
    value = process.get(key)
    if key in _PROCESS_RATES.values():
        return float(value == "passed") if value in ("passed", "failed") else None
    if key == "activity_duration_ms" and process.get("duration_status") != "measured":
        return None
    if key == "total_duration_ms" and process.get("total_duration_status") not in {None, "measured"}:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _process_from_stats(stats: dict) -> dict:
    return {
        "schema_version": _PROCESS_VERSION,
        "aggregation": "measured_run_micro_average",
        **{key: round(item["sum"] / item["n"], 4) if item["n"] else None
           for key, item in stats.items()},
        "metric_stats": stats,
    }


def aggregate_process(runs: list[dict]) -> dict:
    processes = [run.get("process_evaluation") if isinstance(run.get("process_evaluation"), dict) else {}
                 for run in runs]
    values = {key: [process_metric_value(process, field) for process in processes]
              for key, field in {**_PROCESS_MEANS, **_PROCESS_RATES}.items()}
    values.update(
        measured_rate=[float(process.get("status") == "measured") for process in processes],
        duration_measured_rate=[float(value is not None) for value in values["avg_activity_duration_ms"]],
        repair_gain_measured_rate=[float(process.get("status") in {"measured", "partial"}
                                         and process.get("repair_gain_status") == "measured")
                                   for process in processes],
    )
    return _process_from_stats({key: {"sum": sum(value for value in samples if value is not None),
                                      "n": sum(value is not None for value in samples), "total": len(runs)}
                                for key, samples in values.items()})


def _summarize_process(cases: list[dict]) -> dict:
    totals = aggregate_process([])["metric_stats"]
    for case in cases:
        if isinstance(case.get("runs"), list):
            process = aggregate_process(case["runs"])
        else:
            process = case["agg"].get("process_evaluation") or {}
        stats = process.get("metric_stats", {}) if process.get("schema_version") == _PROCESS_VERSION else {}
        for key, total in totals.items():
            item = stats.get(key)
            if isinstance(item, dict):
                total["sum"] += item["sum"]
                total["n"] += item["n"]
                total["total"] += item["total"]
            else:
                total["total"] += case["agg"].get("n_runs", 0)
    return _process_from_stats(totals)


def aggregate_case(runs: list[dict]) -> dict:
    """Aggregate the N per-run metric dicts of a single case.

    pass@1 = mean of `passed` across runs (expected single-shot success)
    pass@k = 1 if ANY run passed   (capability ceiling)
    pass^k = 1 if ALL runs passed  (stability)
    """
    from benchmark.cad_test_gate import current_model_verdict

    model_verdicts = [
        (None if row.get("executed") is False else current_model_verdict(row))
        if row.get("evaluation_scope") == "cad_test" or "cad_test" in row
        else row.get("passed")
        for row in runs
    ]
    evaluation_statuses = [
        "unavailable" if row.get("executed") is False or (
            row.get("evaluation_status") == "scored" and verdict is None
        ) else str(row.get("evaluation_status") or "unavailable")
        for row, verdict in zip(runs, model_verdicts)
    ]
    scored_verdicts = [value for value in model_verdicts if isinstance(value, bool)]
    pass_at_k = any(scored_verdicts) if scored_verdicts else None
    pass_stability = all(scored_verdicts) if scored_verdicts else None
    process_evaluation = aggregate_process(runs)

    return {
        "n_runs": len(runs),
        "pass@1": _rate_stats(model_verdicts),
        "pass@k": pass_at_k,
        "pass^k": pass_stability,
        "verdict_pass_rate": _rate_stats(
            [_optional_metric(r, "verdict_pass") for r in runs]
        ),
        "printable_rate": _rate_stats(
            [_optional_metric(r, "printable") for r in runs]
        ),
        "watertight_rate": _rate_stats(
            [_optional_metric(r, "watertight") for r in runs]
        ),
        "one_shot_rate": _rate_stats(
            [_optional_metric(r, "one_shot") for r in runs]
        ),
        "dim_match_rate": _rate_stats(
            [_optional_metric(r, "dim_match") for r in runs]
        ),
        "avg_attempts": round(_mean([r.get("attempts", 0) for r in runs]), 2),
        "avg_wall_ms": round(_mean([r["wall_time_ms"] for r in runs])),
        "final_gate_status": _status_counts(
            [_final_gate_status(r) for r in runs],
            ("passed", "failed", "blocked", "unavailable", "pending", "not_applicable"),
        ),
        "model_verdict_status": _status_counts(
            ["passed" if value is True else "failed" if value is False else "unavailable" for value in model_verdicts],
            ("passed", "failed", "unavailable"),
        ),
        "evaluation_status": _status_counts(
            evaluation_statuses,
            ("scored", "pending", "blocked", "unavailable", "not_required"),
        ),
        "delivery_status": _status_counts(
            [str(r.get("delivery_status") or "unavailable") for r in runs],
            ("passed", "failed", "error", "unavailable", "not_applicable"),
        ),
        "candidate_counts": {
            "generated": sum(r.get("executed") is True for r in runs),
            "scored": sum(isinstance(value, bool) for value in model_verdicts),
            "terminal_scored": sum(status == "scored" for status in evaluation_statuses),
            "blocked_or_unavailable": sum(status in {"blocked", "unavailable"} for status in evaluation_statuses),
        },
        "cad_test_status": _status_counts(
            [_cad_test_status(r) for r in runs],
            ("passed", "failed", "blocked", "unavailable", "not_applicable"),
        ),
        "process_evaluation_status": _status_counts(
            [_process_status(r) for r in runs],
            ("measured", "partial", "unavailable"),
        ),
        "process_evaluation": process_evaluation,
    }


def aggregate_summary(cases: list[dict]) -> dict:
    """Aggregate across all cases. `cases` is a list of {id, path, difficulty,
    runs:[...], agg:{...}} entries. Produces overall + per-difficulty + per-path."""
    def _collect(entries: list[dict]) -> dict:
        # pass@1: mean over cases of each case's pass@1 mean
        p1 = [c["agg"]["pass@1"]["mean"] for c in entries if c["agg"]["pass@1"]["mean"] is not None]
        passk = [float(c["agg"]["pass@k"]) for c in entries if c["agg"]["pass@k"] is not None]
        passhat = [float(c["agg"]["pass^k"]) for c in entries if c["agg"]["pass^k"] is not None]
        wall = [c["agg"]["avg_wall_ms"] for c in entries]
        scored_runs = sum(
            int(c["agg"].get("candidate_counts", {}).get("scored", 0))
            for c in entries
        )
        total_runs = sum(int(c["agg"].get("n_runs", 0)) for c in entries)
        scored_cases = sum(
            int(c["agg"].get("candidate_counts", {}).get("scored", 0)) > 0
            for c in entries
        )

        def _rate_summary(key: str) -> dict:
            values = [
                c["agg"][key]["mean"]
                for c in entries
                if c["agg"][key]["mean"] is not None
            ]
            return {
                "mean": round(_mean(values), 4) if values else None,
                "std": round(_std(values), 4) if values else None,
                "n": sum(c["agg"][key].get("n", 0) for c in entries),
                "total": sum(c["agg"][key].get("total", 0) for c in entries),
            }

        def _merge_status(key: str) -> dict:
            merged: dict[str, int] = {}
            for case in entries:
                for status, count in case["agg"].get(key, {}).items():
                    if status != "total":
                        merged[status] = merged.get(status, 0) + int(count)
            merged["total"] = sum(
                int(case["agg"].get(key, {}).get("total", 0)) for case in entries
            )
            return merged

        return {
            "n_cases": len(entries),
            "pass@1": {"mean": round(_mean(p1), 4) if p1 else None, "std": round(_std(p1), 4) if p1 else None},
            "pass@k": round(_mean(passk), 4) if passk else None,
            "pass^k": round(_mean(passhat), 4) if passhat else None,
            "pass_metric_coverage": {
                "scored_cases": scored_cases,
                "total_cases": len(entries),
                "case_coverage": scored_cases / len(entries) if entries else 0.0,
                "scored_runs": scored_runs,
                "total_runs": total_runs,
                "run_coverage": scored_runs / total_runs if total_runs else 0.0,
            },
            "verdict_pass_rate": _rate_summary("verdict_pass_rate"),
            "printable_rate": _rate_summary("printable_rate"),
            "one_shot_rate": _rate_summary("one_shot_rate"),
            "final_gate_status": _merge_status("final_gate_status"),
            "cad_test_status": _merge_status("cad_test_status"),
            "model_verdict_status": _merge_status("model_verdict_status"),
            "evaluation_status": _merge_status("evaluation_status"),
            "delivery_status": _merge_status("delivery_status"),
            "candidate_counts": {
                key: sum(int(c["agg"].get("candidate_counts", {}).get(key, 0)) for c in entries)
                for key in ("generated", "scored", "terminal_scored", "blocked_or_unavailable")
            },
            "process_evaluation_status": _merge_status("process_evaluation_status"),
            "avg_wall_ms": round(_mean(wall)),
            "process_evaluation": _summarize_process(entries),
        }

    summary = {"overall": _collect(cases)}

    by_diff = {}
    difficulties = sorted(
        {str(case.get("difficulty") or "unknown") for case in cases}
    )
    for diff in difficulties:
        entries = [
            c for c in cases if str(c.get("difficulty") or "unknown") == diff
        ]
        if entries:
            by_diff[diff] = _collect(entries)
    summary["by_difficulty"] = by_diff

    by_path = {}
    paths = sorted({c.get("path", "extrude_cut") for c in cases})
    for p in paths:
        entries = [c for c in cases if c.get("path", "extrude_cut") == p]
        if entries:
            by_path[p] = _collect(entries)
    summary["by_path"] = by_path

    return summary
