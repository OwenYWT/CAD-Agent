"""S1 checks explicit predicates against captured requirements, not CAD geometry."""

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path


POLICY = "cadtest-s1-explicit-predicates.v1"
UNITS = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4}
STAGES = {
    "S1": "工程知识与需求依据", "S2": "设计与建模", "S3": "虚拟装配",
    "S4": "工程验证", "S5": "DFM 与修复", "S6": "工程图", "S7": "制造交付",
}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _path_valid(path):
    return isinstance(path, list) and bool(path) and all(
        (isinstance(item, str) and bool(item)) or (type(item) is int and item >= 0) for item in path
    )


def validate_contract(contract):
    if not isinstance(contract, dict) or set(contract) != {"schema_version", "case_id", "objective", "checks"}:
        raise ValueError("S1 contract requires schema_version, case_id, objective, checks only")
    if contract["schema_version"] != "cadtest-s1-contract.v1":
        raise ValueError("unsupported S1 contract version")
    if any(not isinstance(contract[key], str) or not contract[key].strip() for key in ("case_id", "objective")):
        raise ValueError("S1 case_id and objective must be nonempty strings")
    checks = contract["checks"]
    if not isinstance(checks, list) or not checks:
        raise ValueError("S1 requires at least one independent check")
    identifiers = set()
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError("invalid S1 check")
        identifier = check.get("id")
        if not isinstance(identifier, str) or not identifier.strip() or identifier in identifiers:
            raise ValueError("S1 check IDs must be unique nonempty strings")
        identifiers.add(identifier)
        kind = check.get("kind")
        keys = {"id", "kind", "path", "value"}
        if kind == "quantity":
            keys |= {"unit_path", "unit", "tolerance"}
            if (not _path_valid(check.get("unit_path")) or check.get("unit") not in UNITS
                    or not _number(check.get("value")) or not _number(check.get("tolerance"))
                    or check["tolerance"] < 0):
                raise ValueError("invalid S1 quantity or unit/tolerance")
        elif kind in ("contains", "source_quote", "equals"):
            if not isinstance(check.get("value"), str) or not check["value"].strip():
                raise ValueError("S1 text check requires a nonempty literal")
            if kind == "source_quote" and check["value"] not in contract["objective"]:
                raise ValueError("source_quote must quote the independent objective exactly")
        else:
            raise ValueError("unsupported S1 check kind")
        if set(check) != keys or not _path_valid(check.get("path")):
            raise ValueError("invalid S1 check fields/path")
    digest(contract)
    return contract


def snapshot_evidence(payload, result):
    observed = {
        "schema_version": "cadtest-requirements-snapshot.v1",
        "workflow_id": str(payload["workflow_run_id"]),
        "objective": payload.get("objective"),
        "requirements": deepcopy(result.get("requirements")),
    }
    checksum = digest(observed)
    return {
        "evidence_id": "requirements-" + checksum,
        "source_kind": "requirements_snapshot",
        "source_ref": "agent_v2.requirements",
        "authority": "observed",
        "artifact_sha256": checksum,
        "observed": observed,
        "details": {"scope": "requirements_capture", "cryptographic_authentication": False},
    }


def _at(value, path):
    for part in path:
        if type(part) is int and isinstance(value, list):
            value = value[part]
        elif isinstance(part, str) and isinstance(value, dict):
            value = value[part]
        else:
            raise KeyError(part)
    return value


def _check(check, requirements):
    outcome = {"id": check["id"], "kind": check["kind"], "status": "undetermined",
               "expected": check["value"], "path": check["path"]}
    try:
        actual = _at(requirements, check["path"])
        outcome["actual"] = actual
        if check["kind"] == "quantity":
            unit = _at(requirements, check["unit_path"])
            if not _number(actual) or not isinstance(unit, str) or unit not in UNITS:
                raise ValueError("unsupported observed quantity/unit")
            converted = actual * UNITS[unit] / UNITS[check["unit"]]
            outcome.update(actual_unit=unit, expected_unit=check["unit"], normalized_value=converted)
            if not math.isfinite(converted):
                raise ValueError("non-finite converted quantity")
            passed = abs(converted - check["value"]) <= check["tolerance"]
        elif check["kind"] == "contains":
            values = actual if isinstance(actual, list) else [actual]
            if not all(isinstance(value, str) for value in values):
                raise ValueError("expected text or text list")
            passed = any(check["value"] in value for value in values)
        else:
            if not isinstance(actual, str):
                raise ValueError("expected text")
            passed = actual == check["value"]
        outcome.update(status="passed" if passed else "failed", reason="predicate_satisfied" if passed else "predicate_mismatch")
    except (KeyError, IndexError, ValueError, TypeError):
        outcome["reason"] = "missing_or_unsupported_observation"
    return outcome


def unavailable(reason, status="undetermined"):
    return {"stage": "S1", "status": status, "reason": reason, "scope": "explicit_requirement_predicates",
            "release_eligible": False, "passed_checks": 0, "total_checks": 0, "checks": []}


def evaluate(contract, snapshot):
    validate_contract(contract)
    if not isinstance(snapshot, dict):
        raise ValueError("S1 snapshot must be an object")
    result = unavailable("requirements_evidence_missing")
    result.update(policy=POLICY, contract_sha256=digest(contract), contract=deepcopy(contract),
                  evaluator_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  total_checks=len(contract["checks"]))
    events = snapshot.get("timeline", [])
    evidence_items = snapshot.get("evidence", [])
    if (not isinstance(events, list) or not isinstance(evidence_items, list)
            or not all(isinstance(item, dict) for item in [*events, *evidence_items])
            or any(not isinstance(event.get("payload", {}), dict) or
                   not isinstance(event.get("evidence_ids", []), list) for event in events)):
        raise ValueError("invalid S1 evidence/timeline shape")
    if any(event.get("event_type") == "operation_failed" and
           event.get("payload", {}).get("activity") == "agent_v2.requirements" for event in events):
        result.update(status="error", reason="requirements_execution_failed")
        return result
    evidence = [item for item in evidence_items if item.get("source_kind") == "requirements_snapshot"]
    if not evidence:
        return result
    if len(evidence) != 1:
        result["reason"] = "conflicting_requirement_snapshots"
        return result
    receipt = evidence[0]
    observed = receipt.get("observed", {})
    if not isinstance(observed, dict):
        raise ValueError("invalid S1 observed snapshot")
    try:
        checksum = digest(observed)
    except (TypeError, ValueError):
        result["reason"] = "invalid_snapshot"
        return result
    linked = any(event.get("event_type") == "requirement_parsed" and
                 receipt.get("evidence_id") in event.get("evidence_ids", []) for event in events)
    if any(event.get("event_type") == "requirement_parsed" and event.get("status") in
           {"fail", "error", "blocked", "skipped"} for event in events):
        result.update(status="error", reason="requirements_activity_not_successful")
        return result
    if (receipt.get("artifact_sha256") != checksum or receipt.get("evidence_id") != "requirements-" + checksum
            or receipt.get("source_ref") != "agent_v2.requirements" or not linked
            or observed.get("schema_version") != "cadtest-requirements-snapshot.v1"
            or not snapshot.get("workflow_id") or observed.get("workflow_id") != snapshot["workflow_id"]
            or observed.get("objective") != contract["objective"]):
        result["reason"] = "snapshot_binding_mismatch"
        return result
    outcomes = [_check(check, observed.get("requirements")) for check in contract["checks"]]
    statuses = {check["status"] for check in outcomes}
    status = "failed" if "failed" in statuses else "undetermined" if "undetermined" in statuses else "passed"
    result.update(status=status, reason="explicit_checks_evaluated", checks=outcomes,
                  evidence_sha256=checksum, passed_checks=sum(check["status"] == "passed" for check in outcomes))
    return result


def stage_results(s1=None):
    return {stage: (s1 or unavailable("contract_or_evidence_missing")) if stage == "S1" else
            {"stage": stage, "status": "implementation_pending", "reason": "not_implemented"} for stage in STAGES}


def annotate_report(report, contract):
    validate_contract(contract)
    if not isinstance(report, dict) or not isinstance(report.get("cases"), list):
        raise ValueError("S1 report must contain cases")
    result = deepcopy(report)
    counts = {"passed": 0, "failed": 0, "undetermined": 0, "error": 0, "total": 0}
    for case in result.get("cases", []):
        if not isinstance(case, dict) or not isinstance(case.get("runs"), list):
            raise ValueError("S1 case must contain runs")
        for attempt in case.get("runs", []):
            if not isinstance(attempt, dict):
                raise ValueError("S1 attempt must be an object")
            snapshot = attempt.get("live_evaluation") or {}
            s1 = evaluate(contract, snapshot) if case.get("id") == contract["case_id"] else unavailable("case_contract_missing")
            attempt["stage_acceptance"] = stage_results(s1)
            counts[s1["status"]] += 1
            counts["total"] += 1
    result["stage_summary"] = {"S1": counts}
    result["stage_acceptance_metadata"] = {"policy": POLICY, "release_eligible": False,
        "scope": "explicit_requirement_predicates", "contract_sha256": digest(contract),
        "limitations": ["No general semantic or external knowledge verification", "Hashes bind content; they do not authenticate imported reports",
                        "S2-S7 implementation_pending; legacy scores are unchanged"]}
    return result
