"""S3 virtual-assembly contract and evidence evaluation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from typing import Any, Mapping


POLICY = "cadtest-s3-virtual-assembly.v1"
CONTRACT_SCHEMA = "cadtest-s3-contract.v1"
CONTRACT_SCHEMA_V2 = "cadtest-s3-contract.v2"
POLICY_V2 = "cadtest-s3-step-assembly.v2"
RECEIPT_SCHEMA = "cadtest-s3-receipt.v1"
CHECK_KINDS = {"minimum_clearance", "no_interference"}


def contract_digest(contract: Mapping[str, Any]) -> str:
    payload = json.dumps(
        contract,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _finite_nonnegative(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, Mapping):
        raise ValueError("S3 contract must be an object")
    common = {"schema_version", "case_id", "applicability", "components", "checks"}
    version = contract.get("schema_version")
    if version == CONTRACT_SCHEMA_V2:
        common |= {"artifact_format"}
    if set(contract) != common or version not in {CONTRACT_SCHEMA, CONTRACT_SCHEMA_V2}:
        raise ValueError("S3 contract fields or schema version are invalid")
    if version == CONTRACT_SCHEMA_V2 and contract.get("artifact_format") != "step":
        raise ValueError("S3 v2 contracts must evaluate a sealed STEP artifact")
    if not isinstance(contract.get("case_id"), str) or not contract["case_id"].strip():
        raise ValueError("S3 case_id must be a nonempty string")
    applicability = contract.get("applicability")
    components = contract.get("components")
    checks = contract.get("checks")
    if applicability not in {"applicable", "not_applicable"}:
        raise ValueError("S3 applicability must be explicit")
    if not isinstance(components, list) or not isinstance(checks, list):
        raise ValueError("S3 components and checks must be lists")
    component_ids: set[str] = set()
    for component in components:
        component_fields = {"id", "quantity"}
        if version == CONTRACT_SCHEMA_V2:
            component_fields |= {"bounds_mm", "tolerance_mm"}
        if not isinstance(component, Mapping) or set(component) != component_fields:
            raise ValueError("invalid S3 component entry")
        identifier = component.get("id")
        quantity = component.get("quantity")
        if (not isinstance(identifier, str) or not identifier.strip() or identifier in component_ids
                or type(quantity) is not int or quantity < 1):
            raise ValueError("S3 component IDs must be unique and quantities positive")
        component_ids.add(identifier)
        if version == CONTRACT_SCHEMA_V2:
            bounds = component.get("bounds_mm")
            tolerance = component.get("tolerance_mm")
            if (not isinstance(bounds, Mapping) or set(bounds) != {"min", "max"}
                    or not _finite_nonnegative(tolerance)
                    or not isinstance(bounds.get("min"), list)
                    or not isinstance(bounds.get("max"), list)
                    or len(bounds["min"]) != 3 or len(bounds["max"]) != 3
                    or any(not _finite_nonnegative(value) for value in (*bounds["min"], *bounds["max"]))
                    or any(low >= high for low, high in zip(bounds["min"], bounds["max"]))):
                raise ValueError("invalid S3 geometric component selector")
    if version == CONTRACT_SCHEMA_V2:
        for index, first in enumerate(components):
            for second in components[index + 1:]:
                first_bounds, second_bounds = first["bounds_mm"], second["bounds_mm"]
                tolerance = first["tolerance_mm"] + second["tolerance_mm"]
                ambiguous = all(
                    first_bounds["min"][axis] - tolerance <= second_bounds["max"][axis] + tolerance
                    and second_bounds["min"][axis] - tolerance <= first_bounds["max"][axis] + tolerance
                    for axis in range(3)
                )
                if ambiguous:
                    raise ValueError("S3 component selectors are ambiguous")
    if applicability == "not_applicable":
        if components or checks:
            raise ValueError("not-applicable S3 contracts cannot declare assembly checks")
        return dict(contract)
    if not components or not checks:
        raise ValueError("applicable S3 contracts require components and checks")

    check_ids: set[str] = set()
    for check in checks:
        if not isinstance(check, Mapping):
            raise ValueError("invalid S3 check entry")
        identifier = check.get("id")
        kind = check.get("kind")
        if not isinstance(identifier, str) or not identifier.strip() or identifier in check_ids:
            raise ValueError("S3 check IDs must be unique nonempty strings")
        check_ids.add(identifier)
        if kind not in CHECK_KINDS:
            raise ValueError("unsupported S3 check kind")
        expected_keys = {"id", "kind", "component_a", "component_b"}
        if kind == "minimum_clearance":
            expected_keys.add("minimum_mm")
            if not _finite_nonnegative(check.get("minimum_mm")):
                raise ValueError("S3 minimum clearance must be finite and non-negative")
        else:
            expected_keys.add("maximum_overlap_volume_mm3")
            if not _finite_nonnegative(check.get("maximum_overlap_volume_mm3")):
                raise ValueError("S3 maximum overlap volume must be finite and non-negative")
        pair = (check.get("component_a"), check.get("component_b"))
        if (set(check) != expected_keys or pair[0] == pair[1]
                or any(item not in component_ids for item in pair)):
            raise ValueError("S3 check components or fields are invalid")
    contract_digest(contract)
    return dict(contract)


def _result(status: str, reason: str, **fields: Any) -> dict[str, Any]:
    result = {
        "stage": "S3",
        "status": status,
        "verdict": status == "passed" if status in {"passed", "failed"} else None,
        "reason": reason,
        "policy": POLICY,
        "release_eligible": False,
    }
    result.update(fields)
    return result


def _sealed_fcstd_digest(run: Mapping[str, Any]) -> str | None:
    seal = run.get("cad_test_seal")
    artifacts = seal.get("artifacts") if isinstance(seal, Mapping) else None
    fcstd = artifacts.get("fcstd") if isinstance(artifacts, Mapping) else None
    digest = fcstd.get("sha256") if isinstance(fcstd, Mapping) else None
    return digest if _is_sha256(digest) else None


def _sealed_artifact_digest(run: Mapping[str, Any], artifact_format: str) -> str | None:
    seal = run.get("cad_test_seal")
    artifacts = seal.get("artifacts") if isinstance(seal, Mapping) else None
    artifact = artifacts.get(artifact_format) if isinstance(artifacts, Mapping) else None
    digest = artifact.get("sha256") if isinstance(artifact, Mapping) else None
    return digest if _is_sha256(digest) else None


def evaluate_run(
    contract: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, Any]:
    specification = validate_contract(contract)
    contract_sha = contract_digest(specification)
    policy = POLICY_V2 if specification["schema_version"] == CONTRACT_SCHEMA_V2 else POLICY
    def result(status: str, reason: str, **fields: Any) -> dict[str, Any]:
        return _result(status, reason, policy=policy, **fields)
    if specification["applicability"] == "not_applicable":
        return result("not_applicable", "contract_declares_no_assembly", contract_sha256=contract_sha)
    if not isinstance(run, Mapping):
        return result("undetermined", "run_record_invalid", contract_sha256=contract_sha)

    source = run.get("source")
    live = run.get("live_evaluation")
    receipt = run.get("assembly_acceptance")
    workflow_id = live.get("workflow_id") if isinstance(live, Mapping) else None
    case_id = str(run.get("case_id") or "")
    candidate_revision_id = run.get("candidate_revision_id")
    artifact_format = specification.get("artifact_format", "fcstd")
    expected_artifact = _sealed_artifact_digest(run, artifact_format)
    if not isinstance(source, Mapping):
        return result("undetermined", "live_source_identity_missing", contract_sha256=contract_sha)
    if (case_id != specification["case_id"]
            or source.get("case_id", source.get("id")) != case_id
            or source.get("dataset_hash") != dataset_hash):
        return result("undetermined", "case_or_dataset_identity_mismatch", contract_sha256=contract_sha)
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        return result("unavailable", "live_workflow_identity_missing", contract_sha256=contract_sha)
    if not isinstance(receipt, Mapping):
        return result("unavailable", "assembly_check_receipt_missing", contract_sha256=contract_sha)
    if receipt.get("status") in {"unavailable", "error"}:
        return result("unavailable", str(receipt.get("reason") or "assembly_checker_unavailable"),
                      contract_sha256=contract_sha)

    expected_identity = {
        "case_id": case_id,
        "dataset_hash": dataset_hash,
        "workflow_id": workflow_id,
        "candidate_revision_id": candidate_revision_id,
        "artifact_sha256": expected_artifact,
        "contract_sha256": contract_sha,
    }
    if (receipt.get("schema_version") != RECEIPT_SCHEMA
            or receipt.get("status") != "completed"
            or not _is_sha256(receipt.get("checker_sha256"))
            or any(receipt.get(key) != value or value is None for key, value in expected_identity.items())):
        return result("undetermined", "assembly_receipt_identity_mismatch_or_incomplete",
                      contract_sha256=contract_sha)

    checks = receipt.get("checks")
    if not isinstance(checks, list) or len(checks) != len(specification["checks"]):
        return result("undetermined", "assembly_check_coverage_incomplete", contract_sha256=contract_sha)
    by_id: dict[str, Mapping[str, Any]] = {}
    for check in checks:
        if not isinstance(check, Mapping) or not isinstance(check.get("id"), str):
            return result("undetermined", "assembly_check_receipt_invalid", contract_sha256=contract_sha)
        if check["id"] in by_id:
            return result("undetermined", "assembly_check_receipt_duplicate", contract_sha256=contract_sha)
        by_id[check["id"]] = check
    outcomes = []
    for expected in specification["checks"]:
        measured = by_id.get(expected["id"])
        if measured is None or measured.get("status") not in {"pass", "fail"}:
            return result("undetermined", "assembly_check_coverage_incomplete",
                          contract_sha256=contract_sha)
        outcomes.append({"id": expected["id"], "status": measured["status"],
                         "measurement": deepcopy(measured.get("measurement"))})
    inventory = receipt.get("component_inventory")
    if not isinstance(inventory, list) or len(inventory) != len(specification["components"]):
        return result("undetermined", "component_inventory_incomplete", contract_sha256=contract_sha)
    inventory_by_id: dict[str, Mapping[str, Any]] = {}
    for item in inventory:
        if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
            return result("undetermined", "component_inventory_invalid", contract_sha256=contract_sha)
        if item["id"] in inventory_by_id:
            return result("undetermined", "component_inventory_duplicate", contract_sha256=contract_sha)
        if type(item.get("actual")) is not int or item["actual"] < 0:
            return result("undetermined", "component_inventory_invalid", contract_sha256=contract_sha)
        inventory_by_id[item["id"]] = item
    inventory_results = []
    for expected in specification["components"]:
        observed = inventory_by_id.get(expected["id"])
        if observed is None or observed.get("expected") != expected["quantity"]:
            return result("undetermined", "component_inventory_mismatch", contract_sha256=contract_sha)
        inventory_results.append({
            "id": expected["id"],
            "expected": expected["quantity"],
            "actual": observed["actual"],
            "status": "pass" if observed["actual"] == expected["quantity"] else "fail",
        })
    failed = (any(item["status"] == "fail" for item in outcomes)
              or any(item["status"] == "fail" for item in inventory_results))
    return result(
        "failed" if failed else "passed",
        "required_assembly_check_failed" if failed else "required_assembly_checks_passed",
        contract_sha256=contract_sha,
        artifact_sha256=expected_artifact,
        artifact_format=artifact_format,
        workflow_id=workflow_id,
        candidate_revision_id=candidate_revision_id,
        checker_sha256=receipt["checker_sha256"],
        component_inventory=inventory_results,
        checks=outcomes,
    )
