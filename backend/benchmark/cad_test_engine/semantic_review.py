"""Validate the dataset's independently curated prompt-to-geometry review."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any


SEMANTIC_REVIEW_VERSION = "cad-test-semantic-review.v2"
SUPPORTED_MODES = {"fixed_reference", "invariant_checks"}
_TEST_ONLY_DECLARATION = re.compile(
    r"(?:\btest[\s_-]+only\b"
    r"|\bnot[\s_-]+human[\s_-]+reviewed\b"
    r"|\bsynthetic[\s_-]+(?:test|pipeline|fixture|approval|review)\b"
    r"|\b(?:generated|auto[\s_-]+generated)[\s_-]+(?:test|review|approval|fixture)\b)",
    re.IGNORECASE,
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_test_only_review(review: dict[str, Any]) -> bool:
    if "test_only" in review and review["test_only"] is not False:
        return True
    for key in ("reviewer", "review_note", "source", "provenance"):
        value = review.get(key)
        if isinstance(value, str) and _TEST_ONLY_DECLARATION.search(value):
            return True
    return False


def load_semantic_review(case: Path) -> dict[str, Any]:
    """Return approved only when review metadata binds the exact inputs."""
    try:
        metadata = json.loads((case / "case.json").read_text(encoding="utf-8"))
        case_id = metadata.get("id")
        review = metadata.get("semantic_review")
        if not isinstance(review, dict):
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "unreviewed",
                    "reason": "semantic_review_missing", "case_id": case_id}
        if review.get("status") == "unreviewed":
            return {**review, "schema_version": SEMANTIC_REVIEW_VERSION,
                    "status": "unreviewed", "case_id": case_id}
        if review.get("schema_version") != SEMANTIC_REVIEW_VERSION:
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                    "reason": "semantic_review_schema_unsupported", "case_id": case_id}
        if review.get("status") != "approved":
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "unreviewed",
                    "reason": "semantic_review_not_approved", "case_id": case_id}
        if not isinstance(review.get("review_id"), str) or not review["review_id"].strip():
            raise ValueError("review_id is required")
        if not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip():
            raise ValueError("reviewer is required")
        if is_test_only_review(review):
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                    "reason": "semantic_review_test_only", "case_id": case_id}
        expected_hashes = {
            "reference_sha256": _digest(case / "reference.step"),
            "prompt_sha256": _digest(case / "prompt.txt"),
            "checks_sha256": _digest(case / "checks.json"),
        }
        if any(review.get(name) != digest for name, digest in expected_hashes.items()):
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                    "reason": "semantic_review_binding_mismatch", "case_id": case_id}
        scale = metadata.get("linear_scale_mm_per_source_unit")
        reviewed_scale = review.get("linear_scale_mm_per_source_unit")
        if (not isinstance(case_id, str) or not case_id or review.get("case_id") != case_id
                or type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0
                or type(reviewed_scale) not in (int, float) or reviewed_scale != scale):
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                    "reason": "semantic_review_binding_mismatch", "case_id": case_id}
        mode = review.get("mode")
        if mode not in SUPPORTED_MODES:
            return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                    "reason": "semantic_review_mode_unsupported", "case_id": case_id}
        normalized = {**review, "case_id": case_id, **expected_hashes}
        if mode == "invariant_checks":
            checks = json.loads((case / "checks.json").read_text(encoding="utf-8"))
            check_ids = {str(item["cadtest_id"]) for item in checks}
            required_ids = review.get("required_check_ids")
            if (not isinstance(required_ids, list) or not required_ids
                    or len(required_ids) != len(set(map(str, required_ids)))
                    or not set(map(str, required_ids)).issubset(check_ids)):
                return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                        "reason": "semantic_review_check_mapping_invalid", "case_id": case_id}
            requirements = {str(item.get("requirement_id")) for item in checks}
            covered = {str(item.get("requirement_id")) for item in checks
                       if str(item["cadtest_id"]) in set(map(str, required_ids))}
            reviewed_requirements = review.get("reviewed_requirement_ids")
            if (not isinstance(reviewed_requirements, list) or not reviewed_requirements
                    or len(reviewed_requirements) != len(set(map(str, reviewed_requirements)))
                    or requirements != set(map(str, reviewed_requirements))
                    or not set(map(str, reviewed_requirements)).issubset(covered)):
                return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                        "reason": "semantic_review_requirement_uncovered", "case_id": case_id}
            normalized["required_check_ids"] = list(map(str, required_ids))
            normalized["reviewed_requirement_ids"] = list(map(str, reviewed_requirements))
        return normalized
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"schema_version": SEMANTIC_REVIEW_VERSION, "status": "blocked",
                "reason": "semantic_review_invalid", "error": type(exc).__name__}
