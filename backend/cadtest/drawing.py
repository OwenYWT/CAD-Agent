"""S6 planar drawing contract and evidence projection."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any, Mapping



CONTRACT_SCHEMA = "cadtest-s6-contract.v1"
POLICY = "cadtest-s6-planar-drawing.v1"
SUPPORTED_SCOPE = "planar_2d"
SUPPORTED_FORMAT = "dxf"
SUPPORTED_UNITS = "mm"
SUPPORTED_CHECK_IDS = frozenset({"dxf.reference_geometry.v1"})


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def contract_digest(contract: Mapping[str, Any]) -> str:
    return _canonical_sha256(contract)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _has_immutable_scorer_identity(evidence: Mapping[str, Any]) -> bool:
    case = evidence.get("case")
    return isinstance(case, Mapping) and re.fullmatch(
        r"sha256:[a-f0-9]{64}", str(case.get("scorer_image") or "")
    ) is not None


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version", "case_id", "applicability", "drawing_scope",
        "artifact_format", "units", "required_check_ids",
    }
    if not isinstance(contract, Mapping) or set(contract) != required:
        raise ValueError("S6 contract fields are incomplete or unknown")
    if contract.get("schema_version") != CONTRACT_SCHEMA:
        raise ValueError("unsupported S6 contract version")
    if not isinstance(contract.get("case_id"), str) or not contract["case_id"].strip():
        raise ValueError("S6 case_id must be a nonempty string")
    if contract.get("applicability") not in {"applicable", "not_applicable"}:
        raise ValueError("S6 applicability must be explicit")
    if contract.get("drawing_scope") != SUPPORTED_SCOPE:
        raise ValueError("S6 drawing scope is unsupported")
    if contract.get("artifact_format") != SUPPORTED_FORMAT:
        raise ValueError("S6 artifact format is unsupported")
    if contract.get("units") != SUPPORTED_UNITS:
        raise ValueError("S6 drawing units are unsupported")
    check_ids = contract.get("required_check_ids")
    if (not isinstance(check_ids, list)
            or any(not isinstance(value, str) or not value.strip() for value in check_ids)
            or len(set(check_ids)) != len(check_ids)
            or not set(check_ids).issubset(SUPPORTED_CHECK_IDS)):
        raise ValueError("S6 required checks must be unique nonempty strings")
    if contract.get("applicability") == "applicable" and not check_ids:
        raise ValueError("applicable S6 contracts require a deterministic check")
    return dict(contract)


def _result(status: str, reason: str, *, contract_sha256: str, **fields: Any) -> dict[str, Any]:
    result = {
        "stage": "S6",
        "status": status,
        "verdict": status == "passed" if status in {"passed", "failed"} else None,
        "reason": reason,
        "policy": POLICY,
        "release_eligible": False,
        "contract_sha256": contract_sha256,
    }
    result.update(fields)
    return result


def evaluate_contract(contract: Mapping[str, Any], *, case_id: str) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    if specification["case_id"] != case_id:
        return _result("undetermined", "case_contract_mismatch", contract_sha256=contract_sha)
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_drawing_check",
                       contract_sha256=contract_sha)
    return _result("undetermined", "drawing_evidence_missing", contract_sha256=contract_sha)


def _check_map(score: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    checks = score.get("checks")
    if not isinstance(checks, list):
        return {}
    result: dict[str, Mapping[str, Any]] = {}
    for check in checks:
        if not isinstance(check, Mapping) or not isinstance(check.get("id"), str):
            continue
        if check["id"] in result:
            return {}
        result[check["id"]] = check
    return result


def evaluate_run(
    contract: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_drawing_check",
                       contract_sha256=contract_sha)
    if not isinstance(run, Mapping):
        return _result("undetermined", "drawing_run_invalid", contract_sha256=contract_sha)
    score = run.get("cad_test")
    if not isinstance(score, Mapping):
        return _result("undetermined", "drawing_score_missing", contract_sha256=contract_sha)
    score_status = str(score.get("status") or "").casefold()
    if score_status == "blocked":
        return _result("blocked", str(score.get("reason") or "drawing_score_blocked"),
                       contract_sha256=contract_sha)
    if score_status in {"unavailable", "unknown", "error"}:
        return _result("unavailable", str(score.get("reason") or "drawing_score_unavailable"),
                       contract_sha256=contract_sha)
    if score_status not in {"passed", "failed"}:
        return _result("undetermined", "drawing_score_not_terminal", contract_sha256=contract_sha)

    source = run.get("source")
    live = run.get("live_evaluation")
    identity = score.get("identity")
    seal = run.get("cad_test_seal")
    sealed_artifacts = seal.get("artifacts") if isinstance(seal, Mapping) else None
    sealed_dxf = sealed_artifacts.get("dxf") if isinstance(sealed_artifacts, Mapping) else None
    artifact = score.get("artifact")
    artifact_sha = artifact.get("sha256") if isinstance(artifact, Mapping) else None
    sealed_sha = sealed_dxf.get("sha256") if isinstance(sealed_dxf, Mapping) else None
    revision_id = run.get("candidate_revision_id")
    if not isinstance(source, Mapping) or source.get("case_id", source.get("id")) != specification["case_id"]:
        return _result("undetermined", "drawing_identity_mismatch", contract_sha256=contract_sha)
    if source.get("modeling_path") != "2d":
        return _result("undetermined", "drawing_scope_mismatch", contract_sha256=contract_sha)
    if source.get("dataset_hash") != dataset_hash:
        return _result("undetermined", "drawing_dataset_identity_mismatch", contract_sha256=contract_sha)
    if not isinstance(identity, Mapping) or not isinstance(live, Mapping):
        return _result("undetermined", "drawing_identity_mismatch", contract_sha256=contract_sha)
    if score.get("schema_version") != "cad-test-evidence.v1" or score.get("authority") != "independent_cad_scorer":
        return _result("undetermined", "drawing_scorer_identity_missing", contract_sha256=contract_sha)
    if not _has_immutable_scorer_identity(score):
        return _result("undetermined", "drawing_scorer_identity_missing", contract_sha256=contract_sha)
    score_case = score.get("case")
    if (not isinstance(score_case, Mapping)
            or score_case.get("id") != specification["case_id"]
            or score_case.get("dataset_hash") != dataset_hash):
        return _result("undetermined", "drawing_identity_mismatch", contract_sha256=contract_sha)
    if any(identity.get(field) is not True for field in (
        "case_match", "dataset_match", "workflow_match",
        "candidate_revision_match", "artifact_match",
    )):
        return _result("undetermined", "drawing_identity_mismatch", contract_sha256=contract_sha)
    workflow_id = live.get("workflow_id")
    if (not isinstance(workflow_id, str) or not workflow_id.strip()
            or identity.get("workflow_id") != workflow_id
            or identity.get("candidate_revision_id") != revision_id
            or not isinstance(revision_id, str) or not revision_id.strip()
            or not isinstance(seal, Mapping)
            or seal.get("candidate_revision_id") != revision_id):
        return _result("undetermined", "drawing_identity_mismatch", contract_sha256=contract_sha)
    if not _is_sha256(artifact_sha) or artifact_sha != identity.get("artifact_sha256"):
        return _result("undetermined", "drawing_artifact_identity_mismatch",
                       contract_sha256=contract_sha)
    if not _is_sha256(sealed_sha):
        return _result("undetermined", "drawing_artifact_missing", contract_sha256=contract_sha)
    if sealed_sha != artifact_sha:
        return _result("undetermined", "drawing_artifact_identity_mismatch",
                       contract_sha256=contract_sha)

    checks = _check_map(score)
    required = [checks.get(check_id) for check_id in specification["required_check_ids"]]
    if any(check is None or check.get("role") != "required" for check in required):
        return _result("undetermined", "drawing_required_check_missing",
                       contract_sha256=contract_sha)
    statuses = [check.get("status") for check in required]
    if any(status not in {"pass", "fail"} for status in statuses):
        return _result("undetermined", "drawing_required_check_incomplete",
                       contract_sha256=contract_sha)
    verdict = score.get("verdict")
    if type(verdict) is not bool or verdict != (score_status == "passed"):
        return _result("undetermined", "drawing_verdict_conflict", contract_sha256=contract_sha)
    model_verdict = score.get("model_verdict")
    if type(model_verdict) is not bool or model_verdict != verdict:
        return _result("undetermined", "drawing_verdict_conflict", contract_sha256=contract_sha)
    if score_status == "passed" and any(status != "pass" for status in statuses):
        return _result("undetermined", "drawing_verdict_conflict", contract_sha256=contract_sha)
    if score_status == "failed" and all(status == "pass" for status in statuses):
        return _result("undetermined", "drawing_verdict_conflict", contract_sha256=contract_sha)
    return _result(
        score_status,
        "bound_dxf_drawing_evaluated",
        contract_sha256=contract_sha,
        artifact_format=specification["artifact_format"],
        units=specification["units"],
        artifact_sha256=artifact_sha,
        workflow_id=workflow_id,
        candidate_revision_id=revision_id,
        required_checks=deepcopy([dict(check) for check in required]),
    )
