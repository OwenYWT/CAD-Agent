"""Stage projections over evidence from one existing CADTest live attempt."""

from __future__ import annotations

import re
from typing import Any, Mapping

from benchmark.cad_test_gate import current_model_verdict
from cadtest.stages import STAGES, evaluate_attempt


_S2_IDENTITY_FIELDS = (
    "case_match", "dataset_match", "workflow_match", "evaluator_build_match",
    "worker_build_match", "artifact_match",
)


def _s2_result(status: str, reason: str, *, verdict: bool | None = None,
               evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    result = {
        "stage": "S2",
        "status": status,
        "verdict": verdict,
        "reason": reason,
        "release_eligible": False,
    }
    if evidence is not None:
        result["evidence"] = dict(evidence)
    return result


def evaluate_live_attempt(
    case: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, dict[str, Any]]:
    """Evaluate stages without invoking the planner, workflow, or scorer again."""
    outcomes = evaluate_attempt(case, run, dataset_hash=dataset_hash)
    score = run.get("cad_test")
    source = run.get("source")
    if not isinstance(score, Mapping):
        outcomes["S2"] = _s2_result("unavailable", "cad_test_score_missing")
        return outcomes
    if not isinstance(source, Mapping):
        outcomes["S2"] = _s2_result("undetermined", "live_source_identity_missing")
        return outcomes

    score_status = str(score.get("status") or "").casefold()
    if score_status == "blocked":
        outcomes["S2"] = _s2_result("blocked", str(score.get("reason") or "cad_test_blocked"))
        return outcomes
    if score_status in {"unavailable", "unknown"}:
        outcomes["S2"] = _s2_result("unavailable", str(score.get("reason") or "cad_test_unavailable"))
        return outcomes
    if score_status == "error":
        outcomes["S2"] = _s2_result("error", str(score.get("reason") or "cad_test_error"))
        return outcomes
    if score_status not in {"passed", "failed"}:
        outcomes["S2"] = _s2_result("undetermined", "cad_test_score_not_terminal")
        return outcomes

    identity = score.get("identity")
    if not isinstance(identity, Mapping) or any(identity.get(key) is not True for key in _S2_IDENTITY_FIELDS):
        outcomes["S2"] = _s2_result("undetermined", "cad_test_identity_unbound")
        return outcomes
    case_record = score.get("case")
    source_case_id = source.get("case_id", source.get("id"))
    if (not isinstance(case_record, Mapping)
            or case_record.get("id") != str(case.get("id"))
            or case_record.get("dataset_hash") != dataset_hash
            or source_case_id != str(case.get("id"))
            or source.get("dataset_hash") != dataset_hash):
        outcomes["S2"] = _s2_result("undetermined", "case_or_dataset_identity_mismatch")
        return outcomes

    live_evaluation = run.get("live_evaluation")
    live_workflow_id = (
        live_evaluation.get("workflow_id")
        if isinstance(live_evaluation, Mapping)
        else None
    )
    score_identity = score.get("identity")
    score_workflow_id = score_identity.get("workflow_id") if isinstance(score_identity, Mapping) else None
    source_workflow_id = source.get("workflow_id")
    if (not isinstance(live_workflow_id, str) or not live_workflow_id.strip()
            or score_workflow_id != live_workflow_id
            or (source_workflow_id is not None and source_workflow_id != live_workflow_id)):
        outcomes["S2"] = _s2_result("undetermined", "workflow_identity_mismatch")
        return outcomes

    artifact = score.get("artifact")
    artifact_sha256 = artifact.get("sha256") if isinstance(artifact, Mapping) else None
    identity_artifact_sha256 = score_identity.get("artifact_sha256")
    if (not isinstance(artifact_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", artifact_sha256) is None
            or identity_artifact_sha256 != artifact_sha256):
        outcomes["S2"] = _s2_result("undetermined", "artifact_digest_missing_or_mismatched")
        return outcomes

    model_verdict = current_model_verdict(run)
    score_verdict = score.get("verdict")
    if (model_verdict is None or type(score_verdict) is not bool
            or score_verdict != (score_status == "passed")
            or (score_status == "passed" and model_verdict is not True)):
        outcomes["S2"] = _s2_result("undetermined", "trusted_model_verdict_missing_or_conflicting")
        return outcomes

    outcomes["S2"] = _s2_result(
        "passed" if score_verdict else "failed",
        "trusted_cadtest_geometry_and_delivery_result",
        verdict=score_verdict,
        evidence={
            "workflow_id": live_workflow_id,
            "case_id": case_record.get("id"),
            "dataset_hash": case_record.get("dataset_hash"),
            "artifact_sha256": artifact_sha256,
            "checks": [
                {key: check.get(key) for key in ("id", "role", "status")}
                for check in score.get("checks", []) if isinstance(check, Mapping)
            ],
        },
    )
    return outcomes
