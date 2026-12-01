"""Normalize independent CADTest results for live developer reports."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
from typing import Any

from .contracts import validate_payload, utc_now
from benchmark.cad_test_engine.reference_contract import has_current_reference_evidence, requires_reference_contract
from benchmark.cad_test_gate import has_immutable_scorer_identity


_PASS_STATUSES = {"pass", "passed", "verified"}
_ERROR_STATUSES = {"evaluation_error", "error", "scorer_error"}


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value >= 0 else None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _check_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in value:
        row = _mapping(item)
        if row is None:
            continue
        normalized: dict[str, Any] = {}
        for key in ("id", "test_id", "requirement_id", "status", "role", "message", "failure_code"):
            text = _text(row.get(key))
            if text is not None:
                normalized[key] = text
        for key in ("observed", "expected"):
            value = row.get(key)
            if isinstance(value, (str, int, float, bool, list, dict)) or value is None:
                normalized[key] = deepcopy(value)
        if normalized:
            rows.append(normalized)
    return rows


def normalize_cad_test_result(
    result: Mapping[str, Any] | None,
    *,
    expected_workflow_id: str | None = None,
    expected_candidate_revision_id: str | None = None,
    expected_artifact_sha256: str | None = None,
    expected_case_id: str | None = None,
    expected_dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Return a bounded, evidence-based CADTest result.

    A reported ``pass`` is never trusted by itself. The independent scorer must
    provide a boolean score, requirement counts, and a verified artifact
    delivery result before the normalized verdict can be ``passed``.
    """

    if not isinstance(result, Mapping):
        return {
            "schema_version": "cad-test-evidence.v1",
            "status": "unavailable",
            "verdict": None,
            "model_verdict": None,
            "authority": "unavailable",
            "reason": "cad_test_result_unavailable",
        }

    score = _mapping(result.get("score")) or {}
    native = _mapping(result.get("native_delivery")) or {}
    delivery_verified = _bool(result.get("delivery_verified"))
    native_delivery_passed = _bool(native.get("passed"))
    delivery_evidence_conflict = (
        "delivery_verified" in result
        and "passed" in native
        and (
            delivery_verified is None
            or native_delivery_passed is None
            or delivery_verified != native_delivery_passed
        )
    )
    delivery_passed = delivery_verified
    if delivery_passed is None:
        delivery_passed = native_delivery_passed
    raw_status = str(result.get("status") or "").lower()
    explicit_reason = _text(result.get("reason"))
    workflow_id = _text(result.get("workflow_id"))
    candidate_revision_id = _text(
        result.get("candidate_revision_id") or result.get("revision_id")
    )
    artifact_sha256 = _text(result.get("artifact_sha256") or score.get("artifact_sha256"))
    scorer_artifact_sha256 = _text(
        result.get("scorer_artifact_sha256") or score.get("artifact_sha256")
    )
    case_id = _text(result.get("case_id"))
    dataset_hash = _text(result.get("dataset_hash"))
    workflow_match = (
        None
        if expected_workflow_id is None
        else workflow_id is not None and workflow_id == str(expected_workflow_id)
    )
    revision_match = (
        None
        if expected_candidate_revision_id is None
        else candidate_revision_id is not None
        and candidate_revision_id == str(expected_candidate_revision_id)
    )
    artifact_match = (
        None
        if expected_artifact_sha256 is None
        else artifact_sha256 is not None
        and artifact_sha256 == str(expected_artifact_sha256)
    )
    if expected_artifact_sha256 is None and scorer_artifact_sha256 is not None:
        artifact_match = (
            artifact_sha256 is not None
            and scorer_artifact_sha256 == artifact_sha256
        )
    scorer_artifact_mismatch = (
        scorer_artifact_sha256 is not None
        and (
            artifact_sha256 is None
            or scorer_artifact_sha256 != artifact_sha256
        )
    )
    identity = {
        "workflow_id": workflow_id,
        "candidate_revision_id": candidate_revision_id,
        "expected_worker_build_id": _text(result.get("expected_worker_build_id")),
        "worker_build_id": _text(result.get("worker_build_id")),
        "evaluator_build_id": _text(result.get("evaluator_build_id")),
        "workflow_match": workflow_match,
        "candidate_revision_match": revision_match,
        "artifact_sha256": artifact_sha256,
        "scorer_artifact_sha256": scorer_artifact_sha256,
        "artifact_match": artifact_match,
    }
    case_match = None if expected_case_id is None else case_id == str(expected_case_id)
    dataset_match = (
        None
        if expected_dataset_hash is None
        else dataset_hash == str(expected_dataset_hash)
    )
    identity["case_match"] = case_match
    identity["dataset_match"] = dataset_match
    expected_worker_build_id = identity["expected_worker_build_id"]
    worker_build_id = identity["worker_build_id"]
    identity["worker_build_match"] = (
        None
        if expected_worker_build_id is None
        else worker_build_id == expected_worker_build_id
    )
    identity["evaluator_build_match"] = (
        None if expected_worker_build_id is None
        else identity["evaluator_build_id"] == expected_worker_build_id
    )

    model_verdict = None
    if case_match is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_case_identity_mismatch"
    elif dataset_match is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_dataset_identity_mismatch"
    elif identity["worker_build_match"] is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_worker_identity_mismatch"
    elif identity["evaluator_build_match"] is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_evaluator_identity_mismatch"
    elif workflow_match is False or revision_match is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_identity_mismatch"
    elif scorer_artifact_mismatch:
        status = "error"
        verdict = None
        reason = "cad_test_scorer_error"
    elif artifact_match is False:
        status = "blocked"
        verdict = None
        reason = "cad_test_artifact_identity_mismatch"
    elif str(result.get("status") or "").lower() == "blocked":
        status = "blocked"
        verdict = None
        reason = _text(result.get("reason")) or "cad_test_identity_mismatch"
    elif str(result.get("status") or "").lower() == "not_applicable":
        status = "not_applicable"
        verdict = None
        reason = _text(result.get("reason")) or "cad_test_not_applicable"
    else:
        scorer_error = (
            _bool(score.get("scorer_error")) is True
            or raw_status in _ERROR_STATUSES
        )
        score_passed = _bool(score.get("passed"))
        geometry_valid = _bool(score.get("geometry_valid"))
        requirements_passed = _non_negative_int(score.get("requirements_passed"))
        requirements_total = _non_negative_int(score.get("requirements_total"))

        if delivery_evidence_conflict:
            status, verdict, reason = "error", None, "cad_test_delivery_evidence_conflict"
        elif scorer_error:
            status, verdict, reason = (
                "error",
                None,
                explicit_reason
                if raw_status == "error" and explicit_reason
                else "cad_test_scorer_error",
            )
        elif (
            score_passed is None
            or geometry_valid is None
            or requirements_passed is None
            or requirements_total is None
        ):
            status, verdict, reason = "unknown", None, "cad_test_evidence_incomplete"
        else:
            requirements_passed_all = requirements_passed == requirements_total
            model_verdict = bool(score_passed and geometry_valid and requirements_passed_all)
            if delivery_passed is None:
                status, verdict, reason = "unknown", None, "cad_test_delivery_evidence_incomplete"
            else:
                verdict = bool(model_verdict and delivery_passed)
                status = "passed" if verdict else "failed"
                reason = "cad_test_verified" if verdict else "cad_test_verification_failed"

    authority = (
        "not_applicable"
        if status == "not_applicable"
        else "independent_cad_scorer"
        if status not in {"unavailable", "unknown"}
        else "unavailable"
    )
    normalized: dict[str, Any] = {
        "schema_version": "cad-test-evidence.v1",
        "status": status,
        "verdict": verdict,
        "model_verdict": model_verdict,
        "authority": authority,
        "reason": reason,
        "error_type": _text(result.get("error_type")),
        "case": {
            "id": case_id,
            "dataset_hash": dataset_hash,
            "scorer_hash": _text(
                result.get("scorer_hash") or result.get("scorer_script_sha256")
            ),
            "scorer_image": _text(result.get("scorer_image")),
        },
        "identity": identity,
        "requirements": {
            "passed": _non_negative_int(score.get("requirements_passed")),
            "total": _non_negative_int(score.get("requirements_total")),
        },
        "checks": _check_rows(score.get("checks")),
        "artifact": {
            "sha256": artifact_sha256,
        },
        "delivery": {
            "status": (
                "error"
                if delivery_evidence_conflict
                else "passed"
                if delivery_passed is True
                else "failed"
                if delivery_passed is False
                else "unknown"
            ),
            "symmetric_difference_volume_mm3": _number(
                native.get("symmetric_difference_volume_mm3")
            ),
            "native_solids": _non_negative_int(native.get("native_solids")),
            "step_solids": _non_negative_int(native.get("step_solids")),
            "stl_facets": _non_negative_int(native.get("stl_facets")),
            "stl_bounds_match": _bool(native.get("stl_bounds_match")),
            "stl_watertight": _bool(native.get("stl_watertight")),
            "stl_self_intersections": _bool(native.get("stl_self_intersections")),
            "stl_geometry_match": _bool(native.get("stl_geometry_match")),
            "stl_symmetric_difference_volume_mm3": _number(native.get("stl_symmetric_difference_volume_mm3")),
            "stl_tolerance_mm3": _number(native.get("stl_tolerance_mm3")),
            "stl_to_step_max_surface_deviation_mm": _number(
                native.get("stl_to_step_max_surface_deviation_mm")
            ),
            "step_to_stl_max_surface_deviation_mm": _number(
                native.get("step_to_stl_max_surface_deviation_mm")
            ),
            "stl_surface_tolerance_mm": _number(native.get("stl_surface_tolerance_mm")),
        },
    }
    validate_payload(normalized)
    return normalized


def cad_test_quality_projection(evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {key: evidence.get(key) for key in ("status", "authority", "reason")}


def merge_cad_test_result(
    report: Mapping[str, Any],
    result: Mapping[str, Any] | None,
    *,
    expected_artifact_sha256: str | None = None,
    expected_case_id: str | None = None,
    expected_dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Attach normalized CADTest evidence without changing business status."""

    merged, _, _ = merge_cad_test_attempt(
        report, result, expected_artifact_sha256=expected_artifact_sha256,
        expected_case_id=expected_case_id, expected_dataset_hash=expected_dataset_hash,
    )
    return merged


def merge_cad_test_attempt(
    report: Mapping[str, Any],
    result: Mapping[str, Any] | None,
    *,
    expected_artifact_sha256: str | None = None,
    expected_case_id: str | None = None,
    expected_dataset_hash: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Return the merged snapshot and the exact attempt, including replays."""

    expected_workflow_id = _text(report.get("workflow_id"))
    expected_revision_id = _text(report.get("candidate_revision_id"))
    normalized = normalize_cad_test_result(
        result,
        expected_workflow_id=expected_workflow_id,
        expected_candidate_revision_id=expected_revision_id,
        expected_artifact_sha256=expected_artifact_sha256,
        expected_case_id=expected_case_id,
        expected_dataset_hash=expected_dataset_hash,
    )
    reference_required = requires_reference_contract(report)
    if (reference_required and normalized.get("status") in {"passed", "failed"}
            and not has_current_reference_evidence(normalized)):
        normalized.update(status="blocked", verdict=None, model_verdict=None,
                          reason="cad_test_reference_evidence_unavailable")
    if normalized.get("status") in {"passed", "failed"} and not has_immutable_scorer_identity(normalized):
        normalized.update(status="blocked", verdict=None, model_verdict=None,
                          reason="cad_test_scorer_identity_unavailable")
    merged = dict(report)
    history = deepcopy(report.get("cad_test_history") or [])
    previous = _mapping(report.get("cad_test"))
    if previous and not history:
        history.append(_history_entry(previous, 1, True))
    attempt_id = _evidence_digest(normalized)
    current_attempt = next((attempt for attempt in history if attempt.get("attempt_id") == attempt_id), None)
    replayed = current_attempt is not None
    scored = [item["evidence"] for item in history if is_current_cad_test_score(report, item["evidence"])]
    if current_attempt is None:
        applied = not scored or (
            is_current_cad_test_score(report, normalized)
            and _scored_outcome(normalized) != _scored_outcome(scored[0])
        )
        current_attempt = _history_entry(normalized, len(history) + 1, applied)
        history.append(current_attempt)
        if is_current_cad_test_score(report, normalized):
            scored.append(normalized)
    if scored:
        normalized = deepcopy(scored[0])
        if any(_scored_outcome(score) != _scored_outcome(scored[0]) for score in scored[1:]):
            normalized.update(status="blocked", verdict=None, model_verdict=None,
                              reason="cad_test_conflicting_scored_results")
    merged["cad_test_history"] = history
    merged["cad_test"] = normalized
    matrix = deepcopy(_mapping(report.get("quality_matrix")) or {})
    matrix["cad_test"] = cad_test_quality_projection(normalized)
    merged["quality_matrix"] = matrix
    return merged, deepcopy(current_attempt), replayed


def is_current_cad_test_score(report: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    return (
        evidence.get("status") in {"passed", "failed"}
        and has_immutable_scorer_identity(evidence)
        and (not requires_reference_contract(report) or has_current_reference_evidence(evidence))
    )


def has_current_cad_test_conflict(report: Mapping[str, Any]) -> bool:
    scored = [item["evidence"] for item in report.get("cad_test_history") or []
              if is_current_cad_test_score(report, item["evidence"])]
    return bool(scored) and any(
        _scored_outcome(score) != _scored_outcome(scored[0]) for score in scored[1:]
    )


def cad_test_observation_complete(report: Mapping[str, Any]) -> bool:
    score = report.get("cad_test")
    return isinstance(score, Mapping) and (
        is_current_cad_test_score(report, score) or score.get("status") == "not_applicable"
        or (score.get("status") == "blocked"
            and score.get("reason") == "cad_test_conflicting_scored_results"
            and has_current_cad_test_conflict(report))
    )


def _evidence_digest(evidence: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(evidence), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _scored_outcome(evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **{key: evidence.get(key) for key in (
            "status", "verdict", "model_verdict", "authority", "identity", "case", "requirements",
        )},
        "delivery_status": (evidence.get("delivery") or {}).get("status"),
        "checks": [{key: check.get(key) for key in (
            "id", "test_id", "requirement_id", "status", "role", "expected",
        )} for check in evidence.get("checks", [])],
    }


def _history_entry(evidence: Mapping[str, Any], sequence: int, applied: bool) -> dict[str, Any]:
    return {"attempt_id": _evidence_digest(evidence), "sequence": sequence,
            "recorded_at": utc_now(), "applied": applied, "evidence": deepcopy(evidence)}
