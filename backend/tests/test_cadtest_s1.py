from copy import deepcopy
import json

import pytest


def contract():
    return {
        "schema_version": "cadtest-s1-contract.v1",
        "case_id": "plate",
        "objective": "Create a plate, width 20 mm. Ask about load.",
        "checks": [
            {"id": "width", "kind": "quantity", "path": ["design_brief", "critical_dimensions", 0, "value"],
             "unit_path": ["design_brief", "critical_dimensions", 0, "unit"], "value": 20, "unit": "mm", "tolerance": 0},
            {"id": "load", "kind": "contains", "path": ["design_brief", "open_questions"], "value": "load"},
        ],
    }


def requirements():
    return {"design_brief": {"critical_dimensions": [{"name": "width", "value": 2, "unit": "cm"}],
                             "open_questions": ["What is the load?"]}}


def captured(tmp_path, monkeypatch, output=None):
    from app.evaluation.integration import record_activity_result
    from app.evaluation.store import FileEvaluationStore

    monkeypatch.setenv("CAD_EVALUATION_MODE", "observe")
    run_id = record_activity_result(
        {"workflow_run_id": "s1-test", "objective": contract()["objective"]},
        "agent_v2.requirements", {"requirements": output if output is not None else requirements()},
        root=tmp_path, event_id="requirements-1",
    )
    return json.loads(FileEvaluationStore(tmp_path).path_for(run_id).read_text(encoding="utf-8"))


def test_capture_retains_requirements_and_links_event(tmp_path, monkeypatch):
    report = captured(tmp_path, monkeypatch)
    snapshots = [item for item in report["evidence"] if item["source_kind"] == "requirements_snapshot"]
    assert len(snapshots) == 1
    assert snapshots[0]["observed"]["requirements"] == requirements()
    assert any(snapshots[0]["evidence_id"] in event["evidence_ids"] for event in report["timeline"])


def test_s1_passes_explicit_checks_only(tmp_path, monkeypatch):
    from cadtest.requirements import evaluate

    result = evaluate(contract(), captured(tmp_path, monkeypatch))
    assert result["status"] == "passed"
    assert result["release_eligible"] is False
    assert result["scope"] == "explicit_requirement_predicates"
    assert result["passed_checks"] == result["total_checks"] == 2


@pytest.mark.parametrize("mutation,expected", [
    ("bound", "passed"), ("missing_contract", "undetermined"),
    ("wrong_case", "undetermined"), ("wrong_objective", "undetermined"),
    ("missing_snapshot", "undetermined"),
], ids=["bound", "missing-contract", "wrong-case", "wrong-objective", "missing-snapshot"])
def test_live_s1_uses_same_attempt_requirements(tmp_path, monkeypatch, mutation, expected):
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    specification = contract()
    case = {"id": specification["case_id"], "description": specification["objective"],
            "stage_contracts": {"S1": specification}}
    run = {"live_evaluation": captured(tmp_path, monkeypatch)}
    if mutation == "missing_contract":
        case.pop("stage_contracts")
    elif mutation == "wrong_case":
        case["id"] = "another-case"
    elif mutation == "wrong_objective":
        case["description"] += " Changed."
    elif mutation == "missing_snapshot":
        run["live_evaluation"] = None

    stages = evaluate_live_attempt(case, run, dataset_hash="a" * 64)

    assert stages["S1"]["status"] == expected
    assert stages["S1"]["release_eligible"] is False
    assert stages["S3"]["status"] == "undetermined"
    assert all(stages[f"S{index}"]["status"] == "not_implemented" for index in range(4, 8))


def test_s1_evidence_survives_downstream_modeling_failure(tmp_path, monkeypatch):
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    specification = contract()
    case = {"id": specification["case_id"], "description": specification["objective"],
            "stage_contracts": {"S1": specification}}
    run = {"live_evaluation": captured(tmp_path, monkeypatch), "executed": False}

    stages = evaluate_live_attempt(case, run, dataset_hash="a" * 64)

    assert stages["S1"]["status"] == "passed"
    assert stages["S2"]["status"] == "unavailable"


@pytest.mark.parametrize("mutation,expected", [
    ("tenfold", "failed"), ("unit", "undetermined"), ("missing", "undetermined"),
    ("question", "failed"), ("bool", "undetermined"),
], ids=["tenfold", "unknown-unit", "missing-evidence", "missing-question", "bool-is-not-number"])
def test_s1_negative_controls(tmp_path, monkeypatch, mutation, expected):
    from cadtest.requirements import evaluate

    output = requirements()
    dimension = output["design_brief"]["critical_dimensions"][0]
    if mutation == "tenfold":
        dimension["value"] = 20
    elif mutation == "unit":
        dimension["unit"] = "inch-ish"
    elif mutation == "missing":
        del dimension["value"]
    elif mutation == "question":
        output["design_brief"]["open_questions"] = []
    else:
        dimension["value"] = True
    assert evaluate(contract(), captured(tmp_path, monkeypatch, output))["status"] == expected


@pytest.mark.parametrize("mutation", ["prompt", "digest", "workflow", "conflict", "failure", "unlinked"])
def test_s1_rejects_unbound_evidence(tmp_path, monkeypatch, mutation):
    from cadtest.requirements import evaluate
    from app.evaluation.integration import record_activity_result

    report = captured(tmp_path, monkeypatch)
    snapshot = report["evidence"][0]
    if mutation == "prompt":
        changed = contract()
        changed["objective"] += " Changed."
        assert evaluate(changed, report)["status"] == "undetermined"
        return
    if mutation == "digest":
        snapshot["observed"]["requirements"] = {}
    elif mutation == "workflow":
        report["workflow_id"] = "other"
    elif mutation == "conflict":
        record_activity_result({"workflow_run_id": "s1-test", "objective": contract()["objective"]},
                               "agent_v2.requirements", {"requirements": {}}, root=tmp_path, event_id="requirements-2")
        from app.evaluation.store import FileEvaluationStore
        report = json.loads(FileEvaluationStore(tmp_path).path_for("live-s1-test").read_text(encoding="utf-8"))
    elif mutation == "failure":
        report["timeline"].append({"event_type": "operation_failed", "payload": {"activity": "agent_v2.requirements"}})
    else:
        report["timeline"] = []
    assert evaluate(contract(), report)["status"] != "passed"


def test_legacy_replay_preserves_scores_and_denominator():
    from cadtest.requirements import annotate_report
    from benchmark.cad_test_report import render_html

    original = {"summary": {"overall": {"pass_rate": 1}}, "cases": [
        {"id": "plate", "runs": [{"passed": True}, {"passed": False}]},
        {"id": "other", "runs": [{"passed": True}]},
    ]}
    before = deepcopy(original)
    result = annotate_report(original, contract())
    assert original == before
    assert result["summary"] == before["summary"]
    assert result["stage_summary"]["S1"] == {"passed": 0, "failed": 0, "undetermined": 3, "error": 0, "total": 3}
    assert result["cases"][0]["runs"][0]["passed"] is True
    page = render_html(result)
    assert "S1" in page and "implementation_pending" in page and "undetermined" in page


@pytest.mark.parametrize("mutation", ["empty", "duplicate", "nan", "bool", "unknown", "negative-tolerance"])
def test_invalid_contracts_are_rejected(mutation):
    from cadtest.requirements import validate_contract

    data = contract()
    if mutation == "empty":
        data["checks"] = []
    elif mutation == "duplicate":
        data["checks"].append(deepcopy(data["checks"][0]))
    elif mutation == "nan":
        data["checks"][0]["value"] = float("nan")
    elif mutation == "bool":
        data["checks"][0]["value"] = True
    elif mutation == "unknown":
        data["checks"][0]["kind"] = "semantic_magic"
    else:
        data["checks"][0]["tolerance"] = -1
    with pytest.raises(ValueError):
        validate_contract(data)


def test_source_quote_is_checked_against_independent_input(tmp_path, monkeypatch):
    from cadtest.requirements import evaluate

    expected = contract()
    expected["checks"] = [{"id": "source", "kind": "source_quote", "path": ["quote"], "value": "width 20 mm"}]
    assert evaluate(expected, captured(tmp_path / "good", monkeypatch, {"quote": "width 20 mm"}))["status"] == "passed"
    assert evaluate(expected, captured(tmp_path / "bad", monkeypatch, {"quote": "width 200 mm"}))["status"] == "failed"


def test_s1_cli_replay_preserves_input_and_reports_missing_evidence(tmp_path):
    from benchmark.cad_test_s1 import main

    source = tmp_path / "old.json"
    source.write_text(json.dumps({"cases": [{"id": "plate", "runs": [{"passed": True}]}]}), encoding="utf-8")
    expected = tmp_path / "contract.json"
    expected.write_text(json.dumps(contract()), encoding="utf-8")
    before = source.read_bytes()
    output = tmp_path / "result"
    assert main(["replay", "--contract", str(expected), "--input", str(source), "--out", str(output)]) == 1
    assert source.read_bytes() == before
    assert (output / "report.html").exists()
    assert main(["replay", "--contract", str(expected), "--input", str(source), "--out", str(output)]) == 2


@pytest.mark.asyncio
async def test_live_timeout_saves_error_and_does_not_claim_pass(tmp_path, monkeypatch):
    import asyncio
    from benchmark import cad_test_s1

    async def slow(_objective):
        await asyncio.sleep(10)

    monkeypatch.setattr(cad_test_s1, "generate_requirements", slow)
    report = await cad_test_s1.run_live(contract(), tmp_path, timeout=0.01)
    assert report["stage_summary"]["S1"]["error"] == 1
    assert report["stage_summary"]["S1"]["total"] == 1
    assert (tmp_path / "report.json").exists()


@pytest.mark.asyncio
async def test_live_cancellation_is_persisted_and_propagated(tmp_path, monkeypatch):
    import asyncio
    from benchmark import cad_test_s1

    async def cancelled(_objective):
        raise asyncio.CancelledError()

    monkeypatch.setattr(cad_test_s1, "generate_requirements", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await cad_test_s1.run_live(contract(), tmp_path)
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["stage_summary"]["S1"]["error"] == 1


def test_failed_activity_cannot_supply_passing_s1(tmp_path, monkeypatch):
    from cadtest.requirements import evaluate

    report = captured(tmp_path, monkeypatch)
    for event in report["timeline"]:
        if event["event_type"] == "requirement_parsed":
            event["status"] = "fail"
    assert evaluate(contract(), report)["status"] != "passed"


def test_replay_rejects_malformed_shape():
    from cadtest.requirements import annotate_report

    with pytest.raises(ValueError):
        annotate_report({"cases": [{"id": "plate", "runs": [None]}]}, contract())


def test_legacy_html_shows_s1_counts_without_erasing_legacy_metrics():
    from benchmark.cad_test_report import render_html
    from cadtest.requirements import annotate_report

    result = annotate_report({"cases": [{"id": "plate", "runs": [{}, {}]}]}, contract())
    page = render_html(result)
    assert "S1 通过 0 / 2" in page


def test_core_has_no_application_dependency():
    import ast
    from pathlib import Path
    import cadtest

    for path in Path(cadtest.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("app", "benchmark"))
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith(("app", "benchmark")) for alias in node.names)


@pytest.mark.asyncio
async def test_live_success_restores_mode_and_reports_only_s1(tmp_path, monkeypatch):
    import os
    from benchmark import cad_test_s1

    async def controlled(_objective):
        return requirements()

    monkeypatch.setenv("CAD_EVALUATION_MODE", "disabled")
    monkeypatch.setattr(cad_test_s1, "generate_requirements", controlled)
    result = await cad_test_s1.run_live(contract(), tmp_path)
    assert os.environ["CAD_EVALUATION_MODE"] == "disabled"
    assert result["stage_summary"]["S1"]["passed"] == 1
    assert result["manifest"]["full_workflow_executed"] is False
    assert "passed" not in result["cases"][0]["runs"][0]
    assert "S1 通过 1 / 1" in (tmp_path / "report.html").read_text(encoding="utf-8")


def test_capture_is_idempotent_and_disabled_mode_writes_nothing(tmp_path, monkeypatch):
    from app.evaluation.integration import record_activity_result

    captured(tmp_path / "enabled", monkeypatch)
    replayed = captured(tmp_path / "enabled", monkeypatch)
    assert len(replayed["evidence"]) == 1
    monkeypatch.setenv("CAD_EVALUATION_MODE", "disabled")
    assert record_activity_result({"workflow_run_id": "s1-disabled", "objective": "test"},
                                  "agent_v2.requirements", {"requirements": requirements()},
                                  root=tmp_path / "disabled") is None
    assert not (tmp_path / "disabled").exists()


def test_mismatching_source_quote_contract_rejected():
    from cadtest.requirements import validate_contract

    expected = contract()
    expected["checks"] = [{"id": "source", "kind": "source_quote", "path": ["quote"], "value": "invented reference"}]
    with pytest.raises(ValueError, match="independent objective"):
        validate_contract(expected)


@pytest.mark.asyncio
async def test_live_preserves_provider_context_across_timeout_boundary(tmp_path, monkeypatch):
    from benchmark import cad_test_s1
    from app.llm import _last_chat_completion_provenance

    async def controlled(_objective):
        _last_chat_completion_provenance.set({"provider": "controlled-test", "model": "test-model",
                                            "usage": {"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20}})
        return requirements()

    monkeypatch.setattr(cad_test_s1, "generate_requirements", controlled)
    result = await cad_test_s1.run_live(contract(), tmp_path)
    call = result["cases"][0]["runs"][0]["live_evaluation"]["tool_calls"][0]
    assert call["model_usage"]["total"] == 20


@pytest.mark.parametrize("report", [
    {"schema_version": "cadtest-s1-probe-report.v1"},
    {"stage_acceptance_metadata": {"mode": "historical_diagnostic_replay", "release_eligible": False}},
], ids=["stage-only", "diagnostic-replay"])
def test_stage_reports_cannot_enter_legacy_release_comparison(report):
    from benchmark.compare import compare_reports

    with pytest.raises(ValueError, match="not eligible for release comparison"):
        compare_reports(report, report)
