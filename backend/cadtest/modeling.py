"""S2 geometry and modeling-evidence acceptance for CADTest reports."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping


POLICY = "cadtest-s2-modeling-evidence.v1"
SCHEMA_VERSION = "cadtest-s2-contract.v1"
SCORE_SCHEMA_VERSION = "cad-eval-score.v1"
LEGACY_SCORE_SCHEMA_VERSION = "cad-test-evidence.v1"
STAGE = "S2"
MODEL_PATHS = {"extrude_cut", "2d"}
REFERENCE_POLICIES = {"fixed_reference", "invariant_checks"}
GEOMETRY_CHECKS = {
    "extrude_cut": {"reference_solid_equivalence", "semantic_invariant_review"},
    "2d": {"dxf.reference_geometry.v1"},
}
IDENTITY_FIELDS = (
    "artifact_match", "dataset_match", "case_match", "workflow_match",
    "evaluator_build_match", "worker_build_match",
)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()


def _sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        character in "0123456789abcdef" for character in value
    )


def _finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, Mapping):
        raise ValueError("S2 contract must be an object")
    required = {
        "schema_version", "case_id", "dataset_hash", "modeling_path",
        "reference_contract_sha256", "reference_policy", "required_geometry_check_id",
        "require_native_delivery", "require_parametric_editability",
    }
    if set(contract) != required:
        raise ValueError("S2 contract fields are incomplete or unknown")
    if contract["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported S2 contract version")
    if not isinstance(contract["case_id"], str) or not contract["case_id"].strip():
        raise ValueError("S2 case_id must be a nonempty string")
    for key in ("dataset_hash", "reference_contract_sha256"):
        if not _sha256(contract[key]):
            raise ValueError(f"S2 {key} must be a lowercase SHA-256")
    path = contract["modeling_path"]
    if path not in MODEL_PATHS:
        raise ValueError("unsupported S2 modeling_path")
    if contract["reference_policy"] not in REFERENCE_POLICIES:
        raise ValueError("unsupported S2 reference_policy")
    if contract["required_geometry_check_id"] not in GEOMETRY_CHECKS[path]:
        raise ValueError("S2 geometry check does not match modeling_path")
    for key in ("require_native_delivery", "require_parametric_editability"):
        if type(contract[key]) is not bool:
            raise ValueError(f"S2 {key} must be boolean")
    if path == "2d" and contract["require_native_delivery"]:
        raise ValueError("2D S2 contracts cannot require native delivery")
    return dict(contract)


def _result(status: str, reason: str, *, verdict: bool | None = None, **extra: Any) -> dict[str, Any]:
    result = {
        "stage": STAGE,
        "status": status,
        "verdict": verdict,
        "reason": reason,
        "policy": POLICY,
        "release_eligible": False,
    }
    result.update(extra)
    return result


def _score_for_run(run: Mapping[str, Any]) -> Mapping[str, Any] | None:
    score = run.get("cad_test")
    return score if isinstance(score, Mapping) else None


def _source_matches(contract: Mapping[str, Any], run: Mapping[str, Any]) -> bool:
    source = run.get("source")
    if not isinstance(source, Mapping):
        return False
    return (
        source.get("case_id", run.get("case_id")) == contract["case_id"]
        and source.get("dataset_hash") == contract["dataset_hash"]
        and source.get("modeling_path") == contract["modeling_path"]
    )


def _identity_matches(score: Mapping[str, Any]) -> bool:
    identity = score.get("identity")
    if not isinstance(identity, Mapping):
        return False
    return all(identity.get(field) is True for field in IDENTITY_FIELDS)


def _semantic_review_is_approved(score: Mapping[str, Any]) -> bool:
    review = score.get("semantic_review")
    if not isinstance(review, Mapping):
        checks = score.get("checks")
        if isinstance(checks, list):
            reference = next((item for item in checks
                              if isinstance(item, Mapping)
                              and item.get("id") in {"reference_solid_equivalence", "semantic_invariant_review"}), None)
            expected = reference.get("expected") if isinstance(reference, Mapping) else None
            review = expected.get("semantic_review") if isinstance(expected, Mapping) else None
    declarations = " ".join(str(review.get(key, "")) for key in
                             ("reviewer", "review_note", "source", "provenance")).lower()
    test_only_declaration = any(token in declarations for token in
                                ("test only", "test-only", "synthetic", "generated approval",
                                 "generated review", "not human reviewed", "not human-reviewed"))
    return (
        isinstance(review, Mapping)
        and review.get("status") == "approved"
        and review.get("test_only") is not True
        and review.get("schema_version") == "cad-test-semantic-review.v2"
        and not test_only_declaration
    )


def _required_check(contract: Mapping[str, Any], score: Mapping[str, Any]) -> Mapping[str, Any] | None:
    checks = score.get("checks")
    if not isinstance(checks, list):
        return None
    matches = [item for item in checks if isinstance(item, Mapping)
               and item.get("id") == contract["required_geometry_check_id"]]
    if len(matches) != 1:
        return None
    check = matches[0]
    if check.get("role") != "required" or check.get("status") not in {"pass", "fail"}:
        return None
    return check


def _delivery_matches(contract: Mapping[str, Any], score: Mapping[str, Any], run: Mapping[str, Any]) -> bool:
    if not contract["require_native_delivery"]:
        return True
    delivery = score.get("delivery")
    if not isinstance(delivery, Mapping) or delivery.get("status") != "passed":
        return False
    if delivery.get("passed") is True:
        return True
    gate = run.get("artifact_gate")
    return isinstance(gate, Mapping) and gate.get("native_delivery_verified") is True


def _parametric_matches(contract: Mapping[str, Any], score: Mapping[str, Any]) -> bool:
    if not contract["require_parametric_editability"]:
        return True
    evidence = score.get("parametric_editability")
    return isinstance(evidence, Mapping) and evidence.get("status") == "passed" and evidence.get("passed") is True


def evaluate_run(contract: Mapping[str, Any], run: Mapping[str, Any]) -> dict[str, Any]:
    specification = validate_contract(contract)
    if not isinstance(run, Mapping):
        return _result("undetermined", "run_record_invalid")
    if not _source_matches(specification, run):
        return _result("undetermined", "case_dataset_or_modeling_identity_mismatch")
    score = _score_for_run(run)
    if score is None:
        return _result("undetermined", "cad_test_evidence_missing")
    if score.get("schema_version") != SCORE_SCHEMA_VERSION:
        if score.get("schema_version") != LEGACY_SCORE_SCHEMA_VERSION:
            return _result("undetermined", "score_schema_unsupported")
    if score.get("authority") not in {None, "independent_cad_scorer"}:
        return _result("undetermined", "score_authority_is_not_independent")
    if not _identity_matches(score):
        return _result("undetermined", "score_identity_unbound")
    artifact_sha256 = score.get("artifact_sha256")
    if artifact_sha256 is None and isinstance(score.get("artifact"), Mapping):
        artifact_sha256 = score["artifact"].get("sha256")
    scorer_artifact_sha256 = score.get("scorer_artifact_sha256")
    identity = score.get("identity")
    if scorer_artifact_sha256 is None and isinstance(identity, Mapping):
        scorer_artifact_sha256 = identity.get("scorer_artifact_sha256")
    if artifact_sha256 != scorer_artifact_sha256:
        return _result("undetermined", "candidate_and_scorer_artifact_mismatch")
    reference_contract_sha256 = score.get("reference_contract_sha256")
    check = _required_check(specification, score)
    if reference_contract_sha256 is None and isinstance(check, Mapping):
        expected = check.get("expected")
        if isinstance(expected, Mapping):
            reference_contract_sha256 = expected.get("contract_sha256")
    if reference_contract_sha256 != specification["reference_contract_sha256"]:
        return _result("undetermined", "reference_contract_identity_mismatch")
    scorer_identity = score.get("scorer_artifact_sha256")
    if scorer_identity is None and isinstance(score.get("identity"), Mapping):
        scorer_identity = score["identity"].get("scorer_script_sha256")
    if scorer_identity is None and isinstance(score.get("case"), Mapping):
        scorer_identity = score["case"].get("scorer_hash")
    if not _sha256(scorer_identity):
        return _result("undetermined", "scorer_artifact_identity_missing")
    if not _semantic_review_is_approved(score):
        return _result("undetermined", "semantic_review_not_formally_approved")
    if check is None:
        return _result("undetermined", "required_geometry_check_missing_or_invalid")
    status = score.get("status")
    verdict = score.get("verdict")
    expected_status = "passed" if check["status"] == "pass" else "failed"
    expected_verdict = check["status"] == "pass"
    if status != expected_status or verdict is not expected_verdict:
        return _result("undetermined", "score_status_check_verdict_conflict")
    if not _delivery_matches(specification, score, run):
        return _result("undetermined", "native_delivery_evidence_missing_or_failed")
    if not _parametric_matches(specification, score):
        return _result("undetermined", "parametric_editability_evidence_missing")
    return _result(
        "passed" if expected_verdict else "failed",
        "trusted_geometry_and_delivery_evidence",
        verdict=expected_verdict,
        geometry_check=deepcopy(dict(check)),
        semantic_review=deepcopy(dict(score["semantic_review"])),
    )


def _empty_counts() -> dict[str, int]:
    return {"passed": 0, "failed": 0, "undetermined": 0, "error": 0, "total": 0}


def _legacy_s1_placeholder() -> dict[str, Any]:
    return {
        "stage": "S1",
        "status": "undetermined",
        "verdict": None,
        "reason": "legacy_report_has_no_s1_evidence",
        "release_eligible": False,
    }


def annotate_report(report: Mapping[str, Any], contract: Mapping[str, Any]) -> dict[str, Any]:
    specification = validate_contract(contract)
    if not isinstance(report, Mapping) or not isinstance(report.get("cases"), list):
        raise ValueError("S2 report must contain cases")
    result = deepcopy(dict(report))
    counts = _empty_counts()
    for case in result["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("runs"), list):
            raise ValueError("S2 case must contain runs")
        for run in case["runs"]:
            if not isinstance(run, dict):
                raise ValueError("S2 attempt must be an object")
            if case.get("id") != specification["case_id"]:
                stage = _result("undetermined", "case_contract_missing")
            else:
                stage = evaluate_run(specification, run)
            acceptance = run.setdefault("stage_acceptance", {})
            acceptance.setdefault("S1", _legacy_s1_placeholder())
            acceptance[STAGE] = stage
            counts[stage["status"]] = counts.get(stage["status"], 0) + 1
            counts["total"] += 1
    summaries = result.setdefault("stage_summary", {})
    summaries.setdefault("S1", {
        "passed": 0, "failed": 0, "undetermined": counts["total"], "error": 0,
        "total": counts["total"],
    })
    summaries[STAGE] = counts
    result.setdefault("stage_acceptance_metadata", {}).update({
        "policy": POLICY,
        "release_eligible": False,
        "scope": "bound_geometry_and_native_delivery_evidence",
        "contract_sha256": digest(specification),
        "limitations": [
            "S2 does not prove autonomous CAD planning or feature-tree editability unless explicitly evidenced",
            "test_only semantic reviews are diagnostic only",
            "legacy scores remain unchanged and are never upgraded by replay",
        ],
    })
    return result
