"""S5 manufacturing-review contract and evidence projection."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any, Mapping


CONTRACT_SCHEMA = "cadtest-s5-contract.v1"
POLICY = "cadtest-s5-manufacturing-evidence.v1"
REPORT_SCHEMA = "durable-dfm-report.v1"


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def contract_digest(contract: Mapping[str, Any]) -> str:
    return _canonical_sha256(contract)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, Mapping) or set(contract) != {
        "schema_version", "case_id", "applicability", "process",
    }:
        raise ValueError("S5 contract fields are incomplete or unknown")
    if contract.get("schema_version") != CONTRACT_SCHEMA:
        raise ValueError("unsupported S5 contract version")
    for field in ("case_id", "process"):
        if not isinstance(contract.get(field), str) or not contract[field].strip():
            raise ValueError(f"S5 {field} must be a nonempty string")
    if contract.get("applicability") not in {"applicable", "not_applicable"}:
        raise ValueError("S5 applicability must be explicit")
    specification = dict(contract)
    contract_digest(specification)
    return specification


def _result(status: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {
        "stage": "S5",
        "status": status,
        "verdict": status == "passed" if status in {"passed", "failed"} else None,
        "reason": reason,
        "policy": POLICY,
        "release_eligible": False,
        **fields,
    }


def evaluate_contract(contract: Mapping[str, Any], *, case_id: str) -> dict[str, Any]:
    specification = validate_contract(contract)
    if specification["case_id"] != case_id:
        return _result("undetermined", "case_contract_mismatch")
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_manufacturing_check",
                       contract_sha256=contract_digest(specification))
    return _result("undetermined", "manufacturing_evidence_missing",
                   contract_sha256=contract_digest(specification))


def _sealed_step_digest(run: Mapping[str, Any]) -> str | None:
    seal = run.get("cad_test_seal")
    artifacts = seal.get("artifacts") if isinstance(seal, Mapping) else None
    step = artifacts.get("step") if isinstance(artifacts, Mapping) else None
    digest = step.get("sha256") if isinstance(step, Mapping) else None
    return digest if _is_sha256(digest) else None


def _report_status(report: Mapping[str, Any]) -> str | None:
    if report.get("schema_version") != REPORT_SCHEMA:
        return None
    outcome = report.get("outcome")
    if outcome not in {"passed", "failed", "indeterminate"}:
        return None
    if (not isinstance(report.get("process"), str) or not report["process"].strip()
            or not isinstance(report.get("material"), str) or not report["material"].strip()
            or not _is_sha256(report.get("policy_hash"))
            or not isinstance(report.get("metrics"), Mapping)
            or not isinstance(report.get("evaluated_rule_ids"), list)
            or not isinstance(report.get("unevaluated_rule_ids"), list)
            or not isinstance(report.get("violations"), list)
            or not isinstance(report.get("issues"), list)
            or not report["evaluated_rule_ids"] or report["unevaluated_rule_ids"]):
        return None
    if (any(not isinstance(rule_id, str) or not rule_id for rule_id in report["evaluated_rule_ids"])
            or len(set(report["evaluated_rule_ids"])) != len(report["evaluated_rule_ids"])):
        return None
    if outcome == "passed":
        if report["issues"] or any(
            not isinstance(violation, Mapping) or violation.get("severity") != "info"
            for violation in report["violations"]
        ):
            return None
    elif outcome == "failed":
        if not any(isinstance(item, Mapping) and item.get("severity") in {"critical", "warning"}
                   for item in report["violations"]):
            return None
    elif not report["issues"]:
        return None
    return outcome


def evaluate_run(
    contract: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_manufacturing_check",
                       contract_sha256=contract_sha)
    if not isinstance(run, Mapping):
        return _result("undetermined", "run_record_invalid", contract_sha256=contract_sha)
    source = run.get("source")
    live = run.get("live_evaluation")
    workflow_id = live.get("workflow_id") if isinstance(live, Mapping) else None
    evidence = run.get("dfm_acceptance")
    sealed_artifact_sha = _sealed_step_digest(run)
    if (not isinstance(source, Mapping)
            or source.get("case_id", source.get("id")) != specification["case_id"]
            or source.get("dataset_hash") != dataset_hash):
        return _result("undetermined", "case_or_dataset_identity_mismatch", contract_sha256=contract_sha)
    if not isinstance(evidence, Mapping):
        return _result("undetermined", "manufacturing_evidence_missing", contract_sha256=contract_sha)
    required_fields = {
        "evidence_id", "evidence_hash", "workflow_run_id", "staging_manifest_id",
        "revision_id", "selected_for_revision", "gate", "mode", "outcome", "report",
    }
    revision_id = run.get("candidate_revision_id")
    seal = run.get("cad_test_seal")
    sealed_revision_id = seal.get("candidate_revision_id") if isinstance(seal, Mapping) else None
    cad_test = run.get("cad_test")
    cad_test_identity = cad_test.get("identity") if isinstance(cad_test, Mapping) else None
    scored_revision_id = (
        cad_test_identity.get("candidate_revision_id")
        if isinstance(cad_test_identity, Mapping) else None
    )
    if (set(evidence) != required_fields
            or evidence.get("gate") != "dfm"
            or evidence.get("mode") not in {"required", "advisory"}
            or evidence.get("selected_for_revision") is not True
            or not isinstance(evidence.get("evidence_id"), str) or not evidence["evidence_id"].strip()
            or not _is_sha256(evidence.get("evidence_hash"))
            or not isinstance(evidence.get("staging_manifest_id"), str)
            or evidence.get("workflow_run_id") != workflow_id
            or evidence.get("revision_id") != revision_id
            or not isinstance(revision_id, str) or not revision_id.strip()
            or sealed_revision_id != revision_id
            or scored_revision_id != revision_id
            or sealed_artifact_sha is None):
        return _result("undetermined", "manufacturing_receipt_identity_mismatch",
                       contract_sha256=contract_sha)
    report = evidence.get("report")
    if not isinstance(report, Mapping):
        return _result("undetermined", "manufacturing_report_invalid", contract_sha256=contract_sha)
    if report.get("process") != specification["process"]:
        return _result("undetermined", "manufacturing_process_mismatch", contract_sha256=contract_sha)
    outcome = _report_status(report)
    if outcome is None or evidence.get("outcome") != outcome:
        return _result("undetermined", "manufacturing_report_incomplete_or_invalid",
                       contract_sha256=contract_sha)
    status = "undetermined" if outcome == "indeterminate" else outcome
    return _result(status, "bound_dfm_evidence_evaluated", contract_sha256=contract_sha,
                   evidence_id=evidence["evidence_id"], evidence_hash=evidence["evidence_hash"],
                   report=deepcopy(dict(report)))
