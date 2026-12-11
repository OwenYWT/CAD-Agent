"""Reserved S4 engineering-verification contract boundary."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


CONTRACT_SCHEMA = "cadtest-s4-contract.v1"


def contract_digest(contract: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        contract,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(contract, Mapping) or set(contract) != {
        "schema_version",
        "case_id",
        "applicability",
    }:
        raise ValueError("S4 contract requires schema_version, case_id, applicability only")
    if contract.get("schema_version") != CONTRACT_SCHEMA:
        raise ValueError("unsupported S4 contract version")
    case_id = contract.get("case_id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError("S4 case_id must be a nonempty string")
    if contract.get("applicability") not in {"applicable", "not_applicable"}:
        raise ValueError("invalid S4 applicability")
    specification = dict(contract)
    contract_digest(specification)
    return specification


def evaluate_contract(contract: Mapping[str, Any], *, case_id: str) -> dict[str, Any]:
    specification = validate_contract(contract)
    if specification["case_id"] != case_id:
        return _result("undetermined", "case_contract_mismatch")
    digest = contract_digest(specification)
    if specification["applicability"] == "not_applicable":
        return _result(
            "not_applicable",
            "contract_declares_no_engineering_check",
            contract_sha256=digest,
        )
    return _result(
        "not_implemented",
        "s4_evaluator_not_implemented",
        contract_sha256=digest,
    )


def _result(status: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {
        "stage": "S4",
        "status": status,
        "verdict": None,
        "reason": reason,
        "release_eligible": False,
        **fields,
    }
