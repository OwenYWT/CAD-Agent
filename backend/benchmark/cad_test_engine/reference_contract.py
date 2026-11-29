"""Reference-backed STEP geometry policy, independent of candidate artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

try:
    from .semantic_review import SEMANTIC_REVIEW_VERSION, is_test_only_review, load_semantic_review
except ImportError:
    from semantic_review import SEMANTIC_REVIEW_VERSION, is_test_only_review, load_semantic_review


REFERENCE_CHECK_ID = "reference_solid_equivalence"
REFERENCE_REQUIREMENT_ID = "reference_solid_geometry"
POLICY_VERSION = "cad-test-reference-solid.v1"
ABSOLUTE_VOLUME_TOLERANCE_MM3 = 1e-7
RELATIVE_VOLUME_TOLERANCE = 1e-9
BOUND_TOLERANCE_MM = 1e-5


def canonical_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_reference_contract(case: Path) -> dict[str, Any]:
    try:
        metadata = json.loads((case / "case.json").read_text(encoding="utf-8"))
        case_id = metadata.get("id")
        if not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", case_id):
            raise ValueError("invalid case identity")
        scale = metadata.get("linear_scale_mm_per_source_unit")
        if type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0:
            raise ValueError("invalid physical scale")
        hashes = metadata.get("file_hashes")
        if not isinstance(hashes, dict):
            raise ValueError("missing independent reference hashes")
        actual = {}
        for name in ("reference.step", "prompt.txt", "checks.json"):
            content = (case / name).read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            if not content or hashes.get(f"data/cases/{case_id}/{name}") != digest:
                raise ValueError(f"missing or mismatched binding: {name}")
            actual[name] = digest
        checks = json.loads((case / "checks.json").read_text(encoding="utf-8"))
        if not isinstance(checks, list) or not checks:
            raise ValueError("missing requirement checks")
        requirements = {}
        identities = set()
        for check in checks:
            identity = str(check["cadtest_id"])
            requirement = check["requirement_id"]
            kind = check["requirement_type"]
            role = check.get("scoring_role", "required")
            if (identity in identities or identity == REFERENCE_CHECK_ID
                    or not isinstance(requirement, str) or not requirement
                    or not isinstance(kind, str) or not kind or role not in {"required", "diagnostic"}):
                raise ValueError("invalid requirement mapping")
            identities.add(identity)
            mapping = requirements.setdefault(requirement, {
                "requirement_id": requirement, "type": kind, "upstream_checks": [],
            })
            mapping["upstream_checks"].append({"id": identity, "role": role})
        semantic_review = load_semantic_review(case)
        mode = semantic_review.get("mode") if semantic_review.get("status") == "approved" else None
        if mode == "fixed_reference":
            for mapping in requirements.values():
                mapping.update(required_check=REFERENCE_CHECK_ID, coverage="reviewed_reference_occupancy")
        elif mode == "invariant_checks":
            required_ids = set(semantic_review["required_check_ids"])
            for mapping in requirements.values():
                mapping["required_checks"] = [row["id"] for row in mapping["upstream_checks"]
                                               if row["id"] in required_ids]
                mapping["coverage"] = "reviewed_invariant_checks"
        contract = {
            "schema_version": POLICY_VERSION,
            "policy_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "case_id": case_id,
            "reference_sha256": actual["reference.step"],
            "prompt_sha256": actual["prompt.txt"],
            "checks_sha256": actual["checks.json"],
            "linear_scale_mm_per_source_unit": scale,
            "coordinate_frame": "reference_world_mm", "alignment": "none",
            "equivalence": "solid_occupancy",
            "absolute_volume_tolerance_mm3": ABSOLUTE_VOLUME_TOLERANCE_MM3,
            "relative_volume_tolerance": RELATIVE_VOLUME_TOLERANCE,
            "bound_tolerance_mm": BOUND_TOLERANCE_MM,
            "semantic_review": semantic_review,
            "semantic_review_status": semantic_review["status"],
            "scoring_mode": mode,
            "requirement_coverage": list(requirements.values()),
        }
        return {**contract, "contract_sha256": canonical_digest(contract)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"CADTest reference contract invalid for {case.name}: {exc}") from exc


def requires_reference_contract(report: dict[str, Any]) -> bool:
    source = report.get("source") or {}
    return (source.get("kind") == "benchmark" and bool(source.get("dataset_hash"))
            and source.get("modeling_path") != "2d")


def has_current_reference_evidence(evidence: dict[str, Any]) -> bool:
    rows = [row for row in evidence.get("checks", [])
            if row.get("id") in {REFERENCE_CHECK_ID, "semantic_invariant_review"}]
    if len(rows) != 1:
        return False
    row = rows[0]
    contract = row.get("expected") or {}
    observed = row.get("observed") or {}
    try:
        review = contract.get("semantic_review") or {}
        valid_contract = (
            row.get("role") == "required" and row.get("status") in {"pass", "fail"}
            and contract.get("schema_version") == POLICY_VERSION
            and contract.get("policy_sha256") == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            and contract.get("semantic_review_status") == "approved"
            and review.get("status") == "approved"
            and review.get("schema_version") == SEMANTIC_REVIEW_VERSION
            and not is_test_only_review(review)
            and review.get("case_id") == contract.get("case_id")
            and type(contract.get("linear_scale_mm_per_source_unit")) in (int, float)
            and math.isfinite(contract["linear_scale_mm_per_source_unit"])
            and contract["linear_scale_mm_per_source_unit"] > 0
            and type(review.get("linear_scale_mm_per_source_unit")) in (int, float)
            and review["linear_scale_mm_per_source_unit"] == contract["linear_scale_mm_per_source_unit"]
            and review.get("reference_sha256") == contract.get("reference_sha256")
            and review.get("prompt_sha256") == contract.get("prompt_sha256")
            and review.get("checks_sha256") == contract.get("checks_sha256")
            and contract.get("case_id") == (evidence.get("case") or {}).get("id")
            and all(re.fullmatch(r"[a-f0-9]{64}", str(contract.get(key) or ""))
                    for key in ("reference_sha256", "prompt_sha256", "checks_sha256"))
            and contract.get("contract_sha256") == canonical_digest({
                key: value for key, value in contract.items() if key != "contract_sha256"
            })
        )
        if contract.get("scoring_mode") == "invariant_checks":
            ids = [str(value) for value in review.get("required_check_ids", [])]
            results = observed.get("required_checks")
            result_ids = [str(item.get("id")) for item in results] if isinstance(results, list) else []
            if (row.get("id") != "semantic_invariant_review" or not ids
                    or not isinstance(results, list)
                    or len(result_ids) != len(set(result_ids)) or set(result_ids) != set(ids)
                    or any(item.get("status") not in {"pass", "fail"} for item in results)):
                return False
            passed = all(item["status"] == "pass" for item in results)
            return valid_contract and row["status"] == ("pass" if passed else "fail")
        if (contract.get("scoring_mode") != "fixed_reference"
                or row.get("id") != REFERENCE_CHECK_ID
                or contract.get("coordinate_frame") != "reference_world_mm"
                or contract.get("alignment") != "none"
                or contract.get("equivalence") != "solid_occupancy"
                or contract.get("absolute_volume_tolerance_mm3") != ABSOLUTE_VOLUME_TOLERANCE_MM3
                or contract.get("relative_volume_tolerance") != RELATIVE_VOLUME_TOLERANCE
                or contract.get("bound_tolerance_mm") != BOUND_TOLERANCE_MM):
            return False
        values = [observed[key] for key in (
            "symmetric_difference_volume_mm3", "missing_volume_mm3", "excess_volume_mm3",
            "reference_volume_mm3", "volume_tolerance_mm3", "max_bound_delta_mm",
        )]
        if not valid_contract or any(type(value) not in (int, float) or not math.isfinite(value)
                                     or value < 0 for value in values) or values[3] <= 0:
            return False
        tolerance = max(ABSOLUTE_VOLUME_TOLERANCE_MM3, values[3] * RELATIVE_VOLUME_TOLERANCE)
        if not math.isclose(values[4], tolerance, rel_tol=1e-12, abs_tol=1e-15):
            return False
        if not math.isclose(values[0], values[1] + values[2], rel_tol=1e-12, abs_tol=1e-15):
            return False
        passed = values[0] <= tolerance and values[5] <= BOUND_TOLERANCE_MM
        return row["status"] == ("pass" if passed else "fail")
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
