import hashlib
import json
import math

import pytest

from app.evaluation.cad_test_evidence import merge_cad_test_result, normalize_cad_test_result
from benchmark.cad_test_engine import reference_contract
from benchmark.cad_test_gate import cad_test_delivery_passed, current_model_verdict
from benchmark.cad_test_engine.semantic_review import SEMANTIC_REVIEW_VERSION


def _case(tmp_path):
    case = tmp_path / "fixture"
    case.mkdir()
    (case / "reference.step").write_bytes(b"independent STEP reference")
    (case / "prompt.txt").write_text("Make a centered plate with an offset opening.", encoding="utf-8")
    (case / "checks.json").write_text(json.dumps([{
        "cadtest_id": 1, "cadtest_code": "check(True, 'ok', 'bad')",
        "requirement_id": "opening_offset", "requirement_type": "position",
        "requirement_description": "The opening must have the specified offset.",
        "scoring_role": "diagnostic",
    }]), encoding="utf-8")
    metadata = {"id": case.name, "linear_scale_mm_per_source_unit": 100,
                "file_hashes": {
                    f"data/cases/{case.name}/{name}": hashlib.sha256((case / name).read_bytes()).hexdigest()
                    for name in ("reference.step", "prompt.txt", "checks.json")
                }}
    metadata["semantic_review"] = {
        "schema_version": SEMANTIC_REVIEW_VERSION, "status": "approved",
        "case_id": case.name, "linear_scale_mm_per_source_unit": 100,
        "review_id": "fixture-review", "reviewer": "independent-reviewer",
        "mode": "fixed_reference",
        "reference_sha256": hashlib.sha256((case / "reference.step").read_bytes()).hexdigest(),
        "prompt_sha256": hashlib.sha256((case / "prompt.txt").read_bytes()).hexdigest(),
        "checks_sha256": hashlib.sha256((case / "checks.json").read_bytes()).hexdigest(),
    }
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    return case


def test_reference_contract_binds_independent_truth_and_fixed_coordinate_frame(tmp_path):
    case = _case(tmp_path)
    contract = reference_contract.load_reference_contract(case)
    assert contract["coordinate_frame"] == "reference_world_mm"
    assert contract["alignment"] == "none"
    assert contract["equivalence"] == "solid_occupancy"
    assert contract["requirement_coverage"][0]["required_check"] == reference_contract.REFERENCE_CHECK_ID
    assert contract["semantic_review_status"] == "approved"
    assert contract["reference_sha256"] == hashlib.sha256((case / "reference.step").read_bytes()).hexdigest()
    assert contract["contract_sha256"]


@pytest.mark.parametrize("name", ["reference.step", "prompt.txt", "checks.json"])
@pytest.mark.parametrize("damage", ["missing", "tampered", "unbound"])
def test_reference_contract_rejects_unavailable_or_unbound_truth(tmp_path, name, damage):
    case = _case(tmp_path)
    if damage == "missing":
        (case / name).unlink()
    elif damage == "tampered":
        (case / name).write_bytes(b"changed")
    else:
        metadata = json.loads((case / "case.json").read_text())
        metadata["file_hashes"].pop(f"data/cases/{case.name}/{name}")
        (case / "case.json").write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="reference contract"):
        reference_contract.load_reference_contract(case)


@pytest.mark.parametrize("scale", [0, -1, True, "100", math.inf, math.nan])
def test_reference_contract_rejects_invalid_physical_scale(tmp_path, scale):
    case = _case(tmp_path)
    metadata = json.loads((case / "case.json").read_text())
    metadata["linear_scale_mm_per_source_unit"] = scale
    (case / "case.json").write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="reference contract"):
        reference_contract.load_reference_contract(case)


@pytest.mark.parametrize("field,value", [("linear_scale_mm_per_source_unit", 1), ("id", "renamed")])
def test_approved_review_cannot_survive_changed_scoring_identity(tmp_path, field, value):
    from benchmark.cad_test_engine.semantic_review import load_semantic_review

    case = _case(tmp_path)
    assert load_semantic_review(case)["status"] == "approved"
    metadata = json.loads((case / "case.json").read_text())
    metadata[field] = value
    (case / "case.json").write_text(json.dumps(metadata))
    assert load_semantic_review(case)["status"] == "blocked"


def test_contract_fingerprint_changes_with_reference_and_prompt(tmp_path):
    case = _case(tmp_path)
    original = reference_contract.load_reference_contract(case)
    metadata = json.loads((case / "case.json").read_text())
    (case / "prompt.txt").write_text("Changed intended design.")
    metadata["file_hashes"][f"data/cases/{case.name}/prompt.txt"] = hashlib.sha256(
        (case / "prompt.txt").read_bytes()).hexdigest()
    (case / "case.json").write_text(json.dumps(metadata))
    changed = reference_contract.load_reference_contract(case)
    assert original["contract_sha256"] != changed["contract_sha256"]


def test_unreviewed_contract_does_not_claim_reference_requirement_coverage(tmp_path):
    case = _case(tmp_path)
    metadata = json.loads((case / "case.json").read_text())
    metadata.pop("semantic_review")
    (case / "case.json").write_text(json.dumps(metadata))

    contract = reference_contract.load_reference_contract(case)

    assert contract["semantic_review_status"] == "unreviewed"
    assert "required_check" not in contract["requirement_coverage"][0]


def test_invariant_contract_requires_explicit_requirement_adjudication(tmp_path):
    case = _case(tmp_path)
    metadata = json.loads((case / "case.json").read_text())
    metadata["semantic_review"].update(
        mode="invariant_checks", required_check_ids=["1"],
        reviewed_requirement_ids=["opening_offset"],
    )
    (case / "case.json").write_text(json.dumps(metadata))

    contract = reference_contract.load_reference_contract(case)

    assert contract["scoring_mode"] == "invariant_checks"
    assert contract["requirement_coverage"][0]["required_checks"] == ["1"]

    evidence = {"case": {"id": "fixture"}, "checks": [{
        "id": "semantic_invariant_review", "role": "required", "status": "pass",
        "expected": contract, "observed": {"required_checks": [{"id": "1", "status": "pass"}]},
    }]}
    assert reference_contract.has_current_reference_evidence(evidence)
    evidence["checks"][0]["observed"]["required_checks"][0]["id"] = "other"
    assert not reference_contract.has_current_reference_evidence(evidence)



def _result():
    return {"status": "pass", "case_id": "fixture", "workflow_id": "workflow",
            "scorer_image": "sha256:" + "b" * 64,
            "candidate_revision_id": "revision", "delivery_verified": True,
            "score": {"passed": True, "geometry_valid": True,
                      "requirements_passed": 1, "requirements_total": 1}}


def _report():
    return {"workflow_id": "workflow", "candidate_revision_id": "revision",
            "source": {"kind": "benchmark", "id": "fixture", "dataset_hash": "a" * 64}}


def _reference_row(contract, passed):
    return {"id": reference_contract.REFERENCE_CHECK_ID,
            "requirement_id": reference_contract.REFERENCE_REQUIREMENT_ID,
            "role": "required", "status": "pass" if passed else "fail", "expected": contract,
            "observed": {"symmetric_difference_volume_mm3": 0 if passed else 1,
                         "missing_volume_mm3": 0 if passed else 1, "excess_volume_mm3": 0,
                         "reference_volume_mm3": 1000,
                         "volume_tolerance_mm3": 1e-6, "max_bound_delta_mm": 0}}


@pytest.mark.parametrize("mode", ["fixed_reference", "invariant_checks"])
@pytest.mark.parametrize("declaration", [
    {"test_only": True}, {"test_only": None}, {"test_only": "false"},
    {"reviewer": "TEST ONLY - GENERATED; NOT HUMAN REVIEWED"},
    {"review_note": "Synthetic pipeline test only"},
], ids=["true", "null", "malformed", "reviewer", "review-note"])
def test_test_only_evidence_cannot_enter_current_results_or_metrics(tmp_path, mode, declaration):
    case = _case(tmp_path)
    metadata = json.loads((case / "case.json").read_text())
    metadata["semantic_review"].update(mode=mode, required_check_ids=["1"],
                                       reviewed_requirement_ids=["opening_offset"])
    (case / "case.json").write_text(json.dumps(metadata))
    contract = reference_contract.load_reference_contract(case)
    row = _reference_row(contract, True)
    if mode == "invariant_checks":
        row.update(id="semantic_invariant_review", observed={
            "required_checks": [{"id": "1", "status": "pass"}],
        })
    evidence = {"case": {"id": "fixture", "scorer_image": "sha256:" + "b" * 64},
                "checks": [row]}
    assert reference_contract.has_current_reference_evidence(evidence)
    contract["semantic_review"].update(declaration)
    contract["contract_sha256"] = reference_contract.canonical_digest({
        key: value for key, value in contract.items() if key != "contract_sha256"
    })
    assert not reference_contract.has_current_reference_evidence(evidence)
    historical = {**_report(), "cad_test": {
        **evidence, "status": "passed", "verdict": True, "model_verdict": True,
        "delivery": {"status": "passed"},
    }}
    assert current_model_verdict(historical) is None
    assert not cad_test_delivery_passed(historical)
    result = _result()
    result["score"]["checks"] = [row]
    merged = merge_cad_test_result(_report(), result)
    assert merged["cad_test"]["status"] == "blocked"
    assert merged["cad_test"]["reason"] == "cad_test_reference_evidence_unavailable"


def test_dataset_score_without_reference_evidence_is_blocked():
    merged = merge_cad_test_result(_report(), _result())
    assert merged["cad_test"]["status"] == "blocked"
    assert merged["cad_test"]["reason"] == "cad_test_reference_evidence_unavailable"


def test_historical_uncovered_score_cannot_pass_shared_report_gate():
    report = {**_report(), "cad_test": normalize_cad_test_result(_result())}
    assert cad_test_delivery_passed(report) is False


def test_missing_source_cannot_admit_historical_score():
    from benchmark.cad_test_report import _cad_test_run_status

    report = {"cad_test": normalize_cad_test_result(_result())}
    assert cad_test_delivery_passed(report) is False
    assert _cad_test_run_status(report) == "unavailable"


@pytest.mark.parametrize("mode", ["fixed_reference", "invariant_checks"])
def test_legacy_approval_without_scale_binding_needs_reapproval(tmp_path, mode):
    from benchmark.cad_test_engine.semantic_review import load_semantic_review

    case = _case(tmp_path)
    metadata = json.loads((case / "case.json").read_text())
    metadata["semantic_review"].update(schema_version="cad-test-semantic-review.v1", mode=mode)
    metadata["semantic_review"].pop("linear_scale_mm_per_source_unit")
    (case / "case.json").write_text(json.dumps(metadata))
    assert load_semantic_review(case)["status"] == "blocked"


@pytest.mark.parametrize("field,value", [("alignment", "best_fit"), ("bound_tolerance_mm", 100),
                                         ("reference_sha256", "unknown"), ("schema_version", "legacy")])
def test_reference_evidence_rejects_relaxed_or_unbound_policy(tmp_path, field, value):
    contract = reference_contract.load_reference_contract(_case(tmp_path))
    contract[field] = value
    contract["contract_sha256"] = reference_contract.canonical_digest({
        key: item for key, item in contract.items() if key != "contract_sha256"
    })
    evidence = {"case": {"id": "fixture"}, "checks": [_reference_row(contract, True)]}
    assert reference_contract.has_current_reference_evidence(evidence) is False


@pytest.mark.parametrize("passed", [True, False])
def test_current_reference_recheck_supersedes_legacy_uncovered_score(tmp_path, passed):
    case = _case(tmp_path)
    old = normalize_cad_test_result(_result())
    report = {**_report(), "cad_test": old}
    result = _result()
    result["score"].update(passed=passed, requirements_passed=int(passed), checks=[
        _reference_row(reference_contract.load_reference_contract(case), passed),
    ])
    merged = merge_cad_test_result(report, result)
    assert merged["cad_test"]["status"] == ("passed" if passed else "failed")
    assert len(merged["cad_test_history"]) == 2
    assert merged["cad_test_history"][0]["evidence"] == old
    assert merged["cad_test_history"][-1]["applied"] is True
