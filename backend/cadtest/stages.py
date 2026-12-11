"""Evaluate CADTest stages from one already completed candidate attempt."""

from __future__ import annotations

from typing import Any, Mapping

from .assembly import evaluate_run as evaluate_s3, validate_contract as validate_s3_contract
from .drawing import evaluate_run as evaluate_s6, validate_contract as validate_s6_contract
from .delivery import evaluate_run as evaluate_s7, validate_contract as validate_s7_contract
from .engineering import evaluate_contract as evaluate_s4_contract, validate_contract as validate_s4_contract
from .manufacturing import evaluate_run as evaluate_s5, validate_contract as validate_s5_contract
from .requirements import evaluate as evaluate_s1, validate_contract as validate_s1_contract


STAGES = tuple(f"S{index}" for index in range(1, 8))


def _undetermined(stage: str, reason: str) -> dict[str, Any]:
    return {
        "stage": stage,
        "status": "undetermined",
        "verdict": None,
        "reason": reason,
        "release_eligible": False,
    }


def _not_implemented(stage: str) -> dict[str, Any]:
    return {
        "stage": stage,
        "status": "not_implemented",
        "verdict": None,
        "reason": "stage_evaluator_not_implemented",
        "release_eligible": False,
    }


def evaluate_attempt(
    case: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, dict[str, Any]]:
    """Project S1/S2 verdicts from this attempt; never generate or score artifacts."""
    if not isinstance(case, Mapping) or not isinstance(run, Mapping):
        raise ValueError("stage evaluation requires case and run objects")
    contracts = case.get("stage_contracts")
    contracts = contracts if isinstance(contracts, Mapping) else {}
    outcomes: dict[str, dict[str, Any]] = {}

    s1_contract = contracts.get("S1")
    if isinstance(s1_contract, Mapping):
        try:
            specification = validate_s1_contract(s1_contract)
            if (specification["case_id"] != str(case.get("id"))
                    or specification["objective"] != str(case.get("description") or case.get("prompt") or "")):
                outcomes["S1"] = _undetermined("S1", "case_or_objective_contract_mismatch")
            else:
                snapshot = run.get("live_evaluation")
                outcomes["S1"] = evaluate_s1(specification, snapshot if isinstance(snapshot, dict) else {})
        except (TypeError, ValueError, KeyError):
            outcomes["S1"] = _undetermined("S1", "stage_contract_invalid")
    else:
        outcomes["S1"] = _undetermined("S1", "stage_contract_missing")

    outcomes["S2"] = _undetermined("S2", "authoritative_cadtest_receipt_required")
    s3_contract = contracts.get("S3")
    if isinstance(s3_contract, Mapping):
        try:
            specification = validate_s3_contract(s3_contract)
            if specification["case_id"] != str(case.get("id")):
                outcomes["S3"] = _undetermined("S3", "case_contract_mismatch")
            else:
                outcomes["S3"] = evaluate_s3(specification, run, dataset_hash=dataset_hash)
        except (TypeError, ValueError, KeyError):
            outcomes["S3"] = _undetermined("S3", "stage_contract_invalid")
    else:
        outcomes["S3"] = _undetermined("S3", "s3_contract_missing")

    s4_contract = contracts.get("S4")
    if isinstance(s4_contract, Mapping):
        try:
            specification = validate_s4_contract(s4_contract)
            outcomes["S4"] = evaluate_s4_contract(specification, case_id=str(case.get("id")))
        except (TypeError, ValueError, KeyError):
            outcomes["S4"] = _undetermined("S4", "stage_contract_invalid")
    else:
        outcomes["S4"] = _not_implemented("S4")

    s5_contract = contracts.get("S5")
    if isinstance(s5_contract, Mapping):
        try:
            specification = validate_s5_contract(s5_contract)
            outcomes["S5"] = evaluate_s5(specification, run, dataset_hash=dataset_hash)
        except (TypeError, ValueError, KeyError):
            outcomes["S5"] = _undetermined("S5", "stage_contract_invalid")
    else:
        outcomes["S5"] = _not_implemented("S5")

    s6_contract = contracts.get("S6")
    if isinstance(s6_contract, Mapping):
        try:
            specification = validate_s6_contract(s6_contract)
            if specification["case_id"] != str(case.get("id")):
                outcomes["S6"] = _undetermined("S6", "case_contract_mismatch")
            else:
                outcomes["S6"] = evaluate_s6(specification, run, dataset_hash=dataset_hash)
        except (TypeError, ValueError, KeyError):
            outcomes["S6"] = _undetermined("S6", "stage_contract_invalid")
    else:
        outcomes["S6"] = _not_implemented("S6")
    s7_contract = contracts.get("S7")
    if isinstance(s7_contract, Mapping):
        try:
            specification = validate_s7_contract(s7_contract)
            if specification["case_id"] != str(case.get("id")):
                outcomes["S7"] = _undetermined("S7", "case_contract_mismatch")
            else:
                outcomes["S7"] = evaluate_s7(specification, run, dataset_hash=dataset_hash)
        except (TypeError, ValueError, KeyError):
            outcomes["S7"] = _undetermined("S7", "stage_contract_invalid")
    else:
        outcomes["S7"] = _not_implemented("S7")
    return outcomes


def summarize_attempts(attempts: list[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    summaries = {
        stage: {"passed": 0, "failed": 0, "blocked": 0, "unavailable": 0, "not_applicable": 0,
                "undetermined": 0, "not_implemented": 0, "error": 0, "total": 0}
        for stage in STAGES
    }
    for attempt in attempts:
        stages = attempt.get("stage_acceptance")
        stages = stages if isinstance(stages, Mapping) else {}
        for stage in STAGES:
            result = stages.get(stage)
            status = result.get("status") if isinstance(result, Mapping) else "undetermined"
            if status not in summaries[stage]:
                status = "undetermined"
            summaries[stage][status] += 1
            summaries[stage]["total"] += 1
    return summaries
