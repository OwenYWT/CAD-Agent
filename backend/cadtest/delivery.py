"""S7 manufacturing-delivery inventory contract and evidence projection."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping


CONTRACT_SCHEMA = "cadtest-s7-contract.v1"
POLICY = "cadtest-s7-delivery-inventory.v1"
SUPPORTED_ARTIFACT_KINDS = frozenset({
    "fcstd", "step", "stl", "dxf", "pdf", "design_report",
})


def contract_digest(contract: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        contract,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, Mapping) or set(contract) != {
        "schema_version", "case_id", "applicability", "required_artifact_kinds",
    }:
        raise ValueError("S7 contract fields are incomplete or unknown")
    if contract.get("schema_version") != CONTRACT_SCHEMA:
        raise ValueError("unsupported S7 contract version")
    if not isinstance(contract.get("case_id"), str) or not contract["case_id"].strip():
        raise ValueError("S7 case_id must be a nonempty string")
    if contract.get("applicability") not in {"applicable", "not_applicable"}:
        raise ValueError("S7 applicability must be explicit")
    kinds = contract.get("required_artifact_kinds")
    if (not isinstance(kinds, list)
            or any(not isinstance(kind, str) or not kind.strip() for kind in kinds)
            or len(set(kinds)) != len(kinds)
            or not set(kinds).issubset(SUPPORTED_ARTIFACT_KINDS)):
        raise ValueError("S7 artifact kinds must be unique supported strings")
    if contract["applicability"] == "applicable" and not kinds:
        raise ValueError("applicable S7 contracts require at least one artifact kind")
    if contract["applicability"] == "not_applicable" and kinds:
        raise ValueError("not-applicable S7 contracts cannot require artifacts")
    return dict(contract)


def _result(status: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {
        "stage": "S7",
        "status": status,
        "verdict": status == "passed" if status in {"passed", "failed"} else None,
        "reason": reason,
        "policy": POLICY,
        "release_eligible": False,
        "scope": "sealed_artifact_inventory_only",
        **fields,
    }


def evaluate_contract(contract: Mapping[str, Any], *, case_id: str) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    if specification["case_id"] != case_id:
        return _result("undetermined", "case_contract_mismatch", contract_sha256=contract_sha)
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_delivery_check",
                       contract_sha256=contract_sha)
    return _result("undetermined", "delivery_evidence_missing", contract_sha256=contract_sha)


def evaluate_run(
    contract: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    if specification["applicability"] == "not_applicable":
        return _result("not_applicable", "contract_declares_no_delivery_check",
                       contract_sha256=contract_sha)
    if not isinstance(run, Mapping):
        return _result("undetermined", "delivery_run_invalid", contract_sha256=contract_sha)

    source = run.get("source")
    live = run.get("live_evaluation")
    revision_id = run.get("candidate_revision_id")
    seal = run.get("cad_test_seal")
    if (not isinstance(source, Mapping)
            or source.get("case_id", source.get("id")) != specification["case_id"]
            or source.get("dataset_hash") != dataset_hash):
        return _result("undetermined", "delivery_case_or_dataset_mismatch",
                       contract_sha256=contract_sha)
    workflow_id = live.get("workflow_id") if isinstance(live, Mapping) else None
    if (not isinstance(workflow_id, str) or not workflow_id.strip()
            or run.get("workflow_id") != workflow_id
            or not isinstance(revision_id, str) or not revision_id.strip()
            or not isinstance(seal, Mapping)
            or seal.get("candidate_revision_id") != revision_id):
        return _result("undetermined", "delivery_identity_missing_or_mismatched",
                       contract_sha256=contract_sha)

    artifacts = seal.get("artifacts")
    if not isinstance(artifacts, Mapping):
        return _result("undetermined", "delivery_inventory_invalid", contract_sha256=contract_sha)
    required = specification["required_artifact_kinds"]
    missing = [kind for kind in required if kind not in artifacts]
    if missing:
        return _result(
            "failed",
            "required_delivery_artifact_missing",
            contract_sha256=contract_sha,
            required_artifact_kinds=list(required),
            missing_artifact_kinds=missing,
            workflow_id=workflow_id,
            candidate_revision_id=revision_id,
        )

    inventory: dict[str, dict[str, Any]] = {}
    for kind in required:
        artifact = artifacts.get(kind)
        if (not isinstance(artifact, Mapping)
                or not _is_sha256(artifact.get("sha256"))
                or type(artifact.get("size_bytes")) is not int
                or artifact["size_bytes"] <= 0):
            return _result(
                "undetermined",
                "delivery_artifact_evidence_invalid",
                contract_sha256=contract_sha,
                artifact_kind=kind,
            )
        inventory[kind] = {
            "sha256": artifact["sha256"],
            "size_bytes": artifact["size_bytes"],
        }

    return _result(
        "passed",
        "sealed_delivery_inventory_complete",
        contract_sha256=contract_sha,
        required_artifact_kinds=list(required),
        artifacts=inventory,
        workflow_id=workflow_id,
        candidate_revision_id=revision_id,
    )
