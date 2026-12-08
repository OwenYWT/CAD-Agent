import copy

import pytest

from benchmark import metrics
from benchmark.live import _process_evaluation


def _run(process):
    return {"executed": True, "passed": False, "wall_time_ms": 10, "process_evaluation": process}


def _process(status="passed", duration=None):
    result = {"status": "measured", "geometry_status": status, "dfm_status": status,
              "visual_status": status, "total_duration_status": "measured"}
    if duration is not None:
        result.update(activity_duration_ms=duration, duration_status="measured", total_duration_ms=duration)
    return result


@pytest.mark.parametrize("missing", [None, {}, {"status": "unavailable"},
                                     {"status": "partial", "geometry_status": "unknown"}],
                         ids=["none", "empty-object", "unavailable", "partial"])
def test_missing_process_measurements_only_reduce_coverage(missing):
    aggregate = metrics.aggregate_case([_run(_process()), _run(missing)])["process_evaluation"]
    for name in ("geometry_pass_rate", "dfm_pass_rate", "visual_pass_rate"):
        assert aggregate[name] == 1.0
        assert aggregate["metric_stats"][name] == {"sum": 1.0, "n": 1, "total": 2}
    assert aggregate["measured_rate"] == 0.5
    assert metrics.aggregate_case([_run(missing)])["process_evaluation"]["geometry_pass_rate"] is None


def test_partial_measurements_keep_real_failures_and_reject_unavailable_claims():
    runs = [_run(_process()), _run({"status": "partial", "geometry_status": "failed"}),
            _run({**_process(), "status": "unavailable"})]
    process = metrics.aggregate_case(runs)["process_evaluation"]
    assert process["geometry_pass_rate"] == 0.5
    assert process["dfm_pass_rate"] == process["visual_pass_rate"] == 1.0
    assert process["metric_stats"]["geometry_pass_rate"]["n"] == 2
    assert process["metric_stats"]["dfm_pass_rate"]["n"] == 1


def test_process_summary_weights_measured_runs_and_preserves_zero():
    cases = []
    for name, processes in [
        ("one", [_process(duration=0)]),
        ("three", [_process("failed", duration=200)] * 3),
        ("missing", [{"status": "unavailable"}]),
    ]:
        cases.append({"id": name, "difficulty": "simple", "path": "2d",
                      "agg": metrics.aggregate_case([_run(process) for process in processes])})
    summary = metrics.aggregate_summary(cases)
    for group in (summary["overall"], summary["by_difficulty"]["simple"], summary["by_path"]["2d"]):
        process = group["process_evaluation"]
        assert process["geometry_pass_rate"] == 0.25
        assert process["avg_activity_duration_ms"] == 150.0
        assert process["metric_stats"]["avg_activity_duration_ms"] == {"sum": 600.0, "n": 4, "total": 5}
        assert process["duration_measured_rate"] == 0.8


@pytest.mark.parametrize("value", [False, -1, float("nan"), float("inf"), "10"])
def test_invalid_or_unmeasured_duration_is_not_a_zero_sample(value):
    runs = [_run(_process(duration=100)), _run(_process(duration=value)),
            _run({**_process(duration=900), "duration_status": "unavailable", "total_duration_status": "unavailable"})]
    process = metrics.aggregate_case(runs)["process_evaluation"]
    assert process["avg_activity_duration_ms"] == 100
    assert process["metric_stats"]["avg_activity_duration_ms"]["n"] == 1
    assert process["duration_measured_rate"] == pytest.approx(1 / 3, abs=1e-4)


def test_process_projection_does_not_synthesize_missing_counts_or_duration():
    missing = _process_evaluation({"quality_matrix": {"geometry": {"status": "passed"}}})
    for name in ("workflow_activity_count", "cad_operation_count", "repair_count", "candidate_count",
                 "total_call_count", "retry_call_count", "failed_call_count", "total_duration_ms"):
        assert missing[name] is None
    empty_calls = _process_evaluation({"tool_calls": []})
    assert empty_calls["status"] == "measured"
    assert empty_calls["total_call_count"] == empty_calls["failed_call_count"] == 0


def test_legacy_process_aggregates_require_raw_rows_for_recalculation():
    runs = [_run(_process(duration=100)), _run({"status": "unavailable"})]
    old = metrics.aggregate_case(runs)
    old["process_evaluation"] = {"geometry_pass_rate": 0.5, "avg_activity_duration_ms": 50}
    case = {"id": "old", "agg": old}
    without_rows = metrics.aggregate_summary([case])["overall"]["process_evaluation"]
    assert without_rows["geometry_pass_rate"] is None
    assert without_rows["avg_activity_duration_ms"] is None
    with_rows = metrics.aggregate_summary([{**case, "runs": runs}])["overall"]["process_evaluation"]
    assert with_rows["geometry_pass_rate"] == 1.0
    assert with_rows["avg_activity_duration_ms"] == 100
    assert old["process_evaluation"]["geometry_pass_rate"] == 0.5


def test_html_process_rates_show_measured_denominator_and_total_coverage():
    from benchmark.cad_test_report import _case_table, render_html

    runs = [_run(_process(duration=100)), _run({"status": "unavailable"})]
    report = {"cases": [{"id": "process-case", "runs": copy.deepcopy(runs)}]}
    for output in (render_html(report), _case_table(report)):
        assert "1 / 1（测量覆盖 1 / 2）" in output
        assert "100 ms" in output
        assert "50 ms" not in output
    report["cases"][0]["runs"] = [runs[1]]
    assert "未记录（测量覆盖 0 / 1）" in _case_table(report)
