"""Shared route-aware CADTest predicate for machine and HTML reports."""

import re
from typing import Any, Mapping
from benchmark.cad_test_engine.reference_contract import has_current_reference_evidence


def has_immutable_scorer_identity(evidence: Mapping[str, Any]) -> bool:
    case = evidence.get("case")
    return isinstance(case, Mapping) and re.fullmatch(
        r"sha256:[a-f0-9]{64}", str(case.get("scorer_image") or ""),
    ) is not None


def current_model_verdict(run: Mapping[str, Any]) -> bool | None:
    score = run.get("cad_test")
    if not isinstance(score, Mapping) or score.get("status") not in {"passed", "failed"}:
        return None
    if not has_immutable_scorer_identity(score):
        return None
    source = run.get("source") or {}
    if source.get("modeling_path") == "2d":
        checks = [row for row in score.get("checks", []) if row.get("id") == "dxf.reference_geometry.v1"]
        if len(checks) != 1 or checks[0].get("role") != "required" or checks[0].get("status") not in {"pass", "fail"}:
            return None
    elif not has_current_reference_evidence(score):
        return None
    verdict = score.get("model_verdict", score.get("verdict"))
    return verdict if isinstance(verdict, bool) else None


def live_execution_succeeded(run: Mapping[str, Any]) -> bool:
    snapshot = run.get("live_evaluation")
    status = run.get("live_report_status")
    if status is None and isinstance(snapshot, Mapping):
        status = snapshot.get("status")
    return (
        status == "finished"
        and run.get("executed") is not False
        and run.get("task_status") in (None, "succeeded")
    )


def native_delivery_verified(run: Mapping[str, Any]) -> bool:
    score = run.get("cad_test")
    delivery = score.get("delivery") if isinstance(score, Mapping) else None
    gate = run.get("artifact_gate")
    if isinstance(gate, Mapping) and "native_delivery_verified" in gate:
        return gate.get("native_delivery_verified") is True and not (
            isinstance(delivery, Mapping) and delivery.get("status") == "failed"
        )
    return isinstance(delivery, Mapping) and delivery.get("status") == "passed"


def cad_test_delivery_passed(run: Mapping[str, Any]) -> bool:
    score = run.get("cad_test")
    if (
        not isinstance(score, Mapping)
        or score.get("status") != "passed"
        or score.get("verdict") is not True
    ):
        return False
    if current_model_verdict(run) is not True:
        return False
    gate = run.get("artifact_gate")
    if isinstance(gate, Mapping) and "dxf_readable" in gate:
        delivery = score.get("delivery")
        return gate.get("dxf_readable") is True and not (
            isinstance(delivery, Mapping) and delivery.get("status") == "failed"
        )
    return native_delivery_verified(run)
