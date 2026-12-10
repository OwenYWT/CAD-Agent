from copy import deepcopy

import pytest


HASH = "a" * 64


def contract(**overrides):
    value = {
        "schema_version": "cadtest-s2-contract.v1",
        "case_id": "case-1",
        "dataset_hash": HASH,
        "modeling_path": "extrude_cut",
        "reference_contract_sha256": "b" * 64,
        "reference_policy": "fixed_reference",
        "required_geometry_check_id": "reference_solid_equivalence",
        "require_native_delivery": True,
        "require_parametric_editability": False,
    }
    value.update(overrides)
    return value


def run(**overrides):
    value = {
        "case_id": "case-1",
        "source": {
            "case_id": "case-1",
            "dataset_hash": HASH,
            "workflow_id": "workflow-1",
            "evaluator_build_id": "evaluator-1",
            "worker_build_id": "worker-1",
            "modeling_path": "extrude_cut",
        },
        "cad_test": {
            "schema_version": "cad-eval-score.v1",
            "authority": "independent_cad_scorer",
            "status": "passed",
            "verdict": True,
            "artifact_sha256": "c" * 64,
            "scorer_artifact_sha256": "c" * 64,
            "reference_contract_sha256": "b" * 64,
            "identity": {
                "artifact_match": True,
                "dataset_match": True,
                "case_match": True,
                "workflow_match": True,
                "evaluator_build_match": True,
                "worker_build_match": True,
            },
            "semantic_review": {"schema_version": "cad-test-semantic-review.v2",
                                 "status": "approved", "test_only": False},
            "checks": [{
                "id": "reference_solid_equivalence",
                "role": "required",
                "status": "pass",
                "observed": {"symmetric_difference_volume_mm3": 0.0},
            }],
            "delivery": {"status": "passed", "passed": True},
        },
    }
    value.update(overrides)
    return value


def test_s2_accepts_bound_passed_geometry_and_native_delivery():
    from cadtest.modeling import evaluate_run

    result = evaluate_run(contract(), run())

    assert result["status"] == "passed"
    assert result["verdict"] is True
    assert result["release_eligible"] is False


def test_live_stage_evaluator_uses_same_attempt_receipt_without_rescoring():
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    candidate = {
        "source": {"case_id": "case-1", "dataset_hash": HASH, "modeling_path": "2d",
                   "workflow_id": "workflow-1"},
        "live_evaluation": {"workflow_id": "workflow-1"},
        "live_report_status": "finished",
        "executed": True,
        "cad_test": {
            "schema_version": "cad-test-evidence.v1",
            "status": "passed",
            "verdict": True,
            "model_verdict": True,
            "authority": "independent_cad_scorer",
            "case": {"id": "case-1", "dataset_hash": HASH, "scorer_image": "sha256:" + "c" * 64},
            "identity": {**{key: True for key in (
                "case_match", "dataset_match", "workflow_match", "evaluator_build_match",
                "worker_build_match", "artifact_match",
            )}, "workflow_id": "workflow-1", "artifact_sha256": "d" * 64},
            "artifact": {"sha256": "d" * 64},
            "delivery": {"status": "passed"},
            "checks": [{"id": "dxf.reference_geometry.v1", "role": "required", "status": "pass"}],
        },
        "artifact_gate": {"dxf_readable": True, "passed": True},
    }

    result = evaluate_live_attempt(
        {"id": "case-1", "path": "2d", "description": "drawing"},
        candidate,
        dataset_hash=HASH,
    )

    assert result["S2"]["status"] == "passed"
    assert result["S2"]["evidence"]["artifact_sha256"] == "d" * 64
    assert result["S1"]["status"] == "undetermined"
    assert result["S3"]["status"] == "undetermined"
    assert all(result[f"S{index}"]["status"] == "not_implemented" for index in range(4, 8))


def test_live_s2_accepts_batch_source_identity_using_id_field():
    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    candidate = {
        "source": {"id": "case-1", "dataset_hash": HASH, "modeling_path": "2d"},
        "live_evaluation": {"workflow_id": "workflow-1"},
        "live_report_status": "finished",
        "executed": True,
        "cad_test": {
            "schema_version": "cad-test-evidence.v1",
            "status": "passed",
            "verdict": True,
            "model_verdict": True,
            "authority": "independent_cad_scorer",
            "case": {"id": "case-1", "dataset_hash": HASH, "scorer_image": "sha256:" + "c" * 64},
            "identity": {**{key: True for key in (
                "case_match", "dataset_match", "workflow_match", "evaluator_build_match",
                "worker_build_match", "artifact_match",
            )}, "workflow_id": "workflow-1", "artifact_sha256": "d" * 64},
            "artifact": {"sha256": "d" * 64},
            "delivery": {"status": "passed"},
            "checks": [{"id": "dxf.reference_geometry.v1", "role": "required", "status": "pass"}],
        },
        "artifact_gate": {"passed": True, "dxf_readable": True},
    }

    result = evaluate_live_attempt(
        {"id": "case-1", "path": "2d", "description": "drawing"},
        candidate,
        dataset_hash=HASH,
    )

    assert result["S2"]["status"] == "passed"
    assert result["S2"]["evidence"]["case_id"] == "case-1"


@pytest.mark.parametrize("mutation", [
    "wrong_workflow", "missing_workflow", "invalid_artifact_hash", "mismatched_artifact_hash",
])
def test_live_s2_rejects_receipt_not_bound_to_attempt_identity(mutation):
    from copy import deepcopy

    from benchmark.cad_test_stage_evaluator import evaluate_live_attempt

    candidate = {
        "source": {"case_id": "case-1", "dataset_hash": HASH, "workflow_id": "workflow-1",
                   "modeling_path": "2d"},
        "live_evaluation": {"workflow_id": "workflow-1"},
        "live_report_status": "finished",
        "executed": True,
        "cad_test": {
            "schema_version": "cad-test-evidence.v1", "status": "passed", "verdict": True,
            "model_verdict": True, "authority": "independent_cad_scorer",
            "case": {"id": "case-1", "dataset_hash": HASH, "scorer_image": "sha256:" + "c" * 64},
            "identity": {**{key: True for key in (
                "case_match", "dataset_match", "workflow_match", "evaluator_build_match",
                "worker_build_match", "artifact_match",
            )}, "workflow_id": "workflow-1", "artifact_sha256": "d" * 64},
            "artifact": {"sha256": "d" * 64}, "delivery": {"status": "passed"},
            "checks": [{"id": "dxf.reference_geometry.v1", "role": "required", "status": "pass"}],
        },
        "artifact_gate": {"passed": True, "dxf_readable": True},
    }
    candidate = deepcopy(candidate)
    baseline = evaluate_live_attempt(
        {"id": "case-1", "path": "2d", "description": "drawing"},
        candidate,
        dataset_hash=HASH,
    )
    assert baseline["S2"]["status"] == "passed"
    if mutation == "wrong_workflow":
        candidate["cad_test"]["identity"]["workflow_id"] = "workflow-other"
    elif mutation == "missing_workflow":
        del candidate["live_evaluation"]["workflow_id"]
    elif mutation == "invalid_artifact_hash":
        candidate["cad_test"]["artifact"]["sha256"] = "not-a-sha256"
    elif mutation == "mismatched_artifact_hash":
        candidate["cad_test"]["identity"]["artifact_sha256"] = "e" * 64

    result = evaluate_live_attempt(
        {"id": "case-1", "path": "2d", "description": "drawing"},
        candidate,
        dataset_hash=HASH,
    )

    assert result["S2"]["status"] == "undetermined"


def test_s2_reports_geometry_failure_only_with_trusted_evidence():
    from cadtest.modeling import evaluate_run

    candidate = run()
    candidate["cad_test"]["status"] = "failed"
    candidate["cad_test"]["verdict"] = False
    candidate["cad_test"]["checks"][0]["status"] = "fail"

    assert evaluate_run(contract(), candidate)["status"] == "failed"


@pytest.mark.parametrize("mutation", [
    "missing_score", "artifact", "case", "dataset", "workflow", "evaluator", "worker",
    "contradiction", "missing_check", "diagnostic_check", "test_only", "native_missing",
    "parametric_missing",
])
def test_s2_does_not_turn_untrusted_or_incomplete_evidence_into_a_verdict(mutation):
    from cadtest.modeling import evaluate_run

    specification = contract(require_parametric_editability=mutation == "parametric_missing")
    candidate = run()
    if mutation == "missing_score":
        del candidate["cad_test"]
    elif mutation == "artifact":
        candidate["cad_test"]["identity"]["artifact_match"] = False
    elif mutation == "case":
        candidate["source"]["case_id"] = "other"
    elif mutation == "dataset":
        candidate["source"]["dataset_hash"] = "d" * 64
    elif mutation == "workflow":
        candidate["cad_test"]["identity"]["workflow_match"] = False
    elif mutation == "evaluator":
        candidate["cad_test"]["identity"]["evaluator_build_match"] = False
    elif mutation == "worker":
        candidate["cad_test"]["identity"]["worker_build_match"] = False
    elif mutation == "contradiction":
        candidate["cad_test"]["status"] = "failed"
    elif mutation == "missing_check":
        candidate["cad_test"]["checks"] = []
    elif mutation == "diagnostic_check":
        candidate["cad_test"]["checks"][0]["role"] = "diagnostic"
    elif mutation == "test_only":
        candidate["cad_test"]["semantic_review"]["test_only"] = True
    elif mutation == "native_missing":
        del candidate["cad_test"]["delivery"]
    elif mutation == "parametric_missing":
        candidate["cad_test"]["parametric_editability"] = {"status": "not_certified"}

    result = evaluate_run(specification, candidate)
    assert result["status"] == "undetermined"
    assert result["verdict"] is None


def test_s2_accepts_a_bound_failed_2d_drawing_without_native_delivery():
    from cadtest.modeling import evaluate_run

    specification = contract(
        modeling_path="2d",
        reference_policy="fixed_reference",
        required_geometry_check_id="dxf.reference_geometry.v1",
        require_native_delivery=False,
    )
    candidate = run()
    candidate["source"]["modeling_path"] = "2d"
    candidate["cad_test"]["status"] = "failed"
    candidate["cad_test"]["verdict"] = False
    candidate["cad_test"]["checks"] = [{
        "id": "dxf.reference_geometry.v1", "role": "required", "status": "fail",
    }]
    del candidate["cad_test"]["delivery"]

    result = evaluate_run(specification, candidate)
    assert result["status"] == "failed"
    assert result["verdict"] is False


@pytest.mark.parametrize("mutation", ["empty", "wrong_path", "bad_hash", "bool_flag", "wrong_check"])
def test_s2_contract_rejects_ambiguous_contracts(mutation):
    from cadtest.modeling import validate_contract

    specification = contract()
    if mutation == "empty":
        specification = {}
    elif mutation == "wrong_path":
        specification["modeling_path"] = "magic"
    elif mutation == "bad_hash":
        specification["dataset_hash"] = "short"
    elif mutation == "bool_flag":
        specification["require_native_delivery"] = 1
    elif mutation == "wrong_check":
        specification["required_geometry_check_id"] = "dxf.reference_geometry.v1"

    with pytest.raises(ValueError):
        validate_contract(specification)


def test_s2_replay_preserves_legacy_fields_and_counts_every_run():
    from cadtest.modeling import annotate_report

    original = {
        "summary": {"overall": {"pass_rate": 1.0}},
        "cases": [{"id": "case-1", "runs": [
            {**run(), "passed": True}, {**run(cad_test=None), "passed": False},
        ]}],
    }
    before = deepcopy(original)
    result = annotate_report(original, contract())

    assert original == before
    assert result["summary"] == before["summary"]
    assert result["stage_summary"]["S2"] == {
        "passed": 1, "failed": 0, "undetermined": 1, "error": 0, "total": 2,
    }
    assert result["stage_summary"]["S1"]["undetermined"] == 2
    assert result["cases"][0]["runs"][0]["stage_acceptance"]["S1"]["status"] == "undetermined"
    assert result["cases"][0]["runs"][0]["passed"] is True
    assert result["stage_acceptance_metadata"]["release_eligible"] is False


def test_s2_does_not_claim_pass_when_no_run_matches_contract():
    from cadtest.modeling import annotate_report

    result = annotate_report({"cases": [{"id": "other", "runs": [run()]}]}, contract())

    assert result["stage_summary"]["S2"]["total"] == 1
    assert result["stage_summary"]["S2"]["undetermined"] == 1


def test_s2_cli_replay_writes_a_new_json_and_html_report(tmp_path):
    import json

    from benchmark.cad_test_s2 import main

    contract_path = tmp_path / "contract.json"
    source_path = tmp_path / "source.json"
    output = tmp_path / "replay"
    contract_path.write_text(json.dumps(contract()), encoding="utf-8")
    source = {"summary": {"overall": {"pass_rate": 1.0}},
              "cases": [{"id": "case-1", "runs": [{**run(), "passed": True}]}]}
    source_path.write_text(json.dumps(source), encoding="utf-8")
    before = source_path.read_bytes()

    assert main(["replay", "--contract", str(contract_path), "--input", str(source_path),
                 "--out", str(output)]) == 0
    assert source_path.read_bytes() == before
    assert (output / "report.json").exists()
    assert (output / "report.html").exists()
    assert json.loads((output / "report.json").read_text(encoding="utf-8"))["stage_summary"]["S2"]["passed"] == 1


def test_s2_report_html_shows_stage_result_and_evidence_reason():
    from benchmark.cad_test_report import render_html
    from cadtest.modeling import annotate_report

    report = annotate_report({"cases": [{"id": "case-1", "runs": [run()]}]}, contract())
    rendered = render_html(report)

    assert "S2" in rendered
    assert "trusted_geometry_and_delivery_evidence" in rendered
    assert "S2 stage summary" in rendered


def test_s2_rejects_current_score_without_independent_scorer_identity():
    from cadtest.modeling import evaluate_run

    candidate = run()
    candidate["cad_test"]["scorer_artifact_sha256"] = None
    candidate["cad_test"]["case"]= {"scorer_hash": None}
    assert evaluate_run(contract(), candidate)["status"] == "undetermined"


def test_s2_core_has_no_application_or_benchmark_dependency():
    import ast
    from pathlib import Path
    import cadtest

    for path in Path(cadtest.__file__).parent.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("app", "benchmark"))
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith(("app", "benchmark")) for alias in node.names)
