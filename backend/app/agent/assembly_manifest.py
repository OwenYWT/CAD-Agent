from __future__ import annotations

from typing import Any

from app.domain.assembly_parts import code_hash, enrich_assembly_parts, stable_part_id

__all__ = ["changed_part_ids", "code_hash", "enrich_assembly_parts", "stable_part_id"]


def changed_part_ids(before_parts: list[dict[str, Any]], after_parts: list[dict[str, Any]]) -> dict[str, list[str]]:
    before_by_id = {str(part.get("part_id") or part.get("name")): part for part in before_parts}
    after_by_id = {str(part.get("part_id") or part.get("name")): part for part in after_parts}
    before_ids = set(before_by_id)
    after_ids = set(after_by_id)
    shared_ids = sorted(before_ids & after_ids)
    return {
        "added": sorted(after_ids - before_ids),
        "removed": sorted(before_ids - after_ids),
        "changed": [
            part_id
            for part_id in shared_ids
            if before_by_id[part_id].get("code_hash") != after_by_id[part_id].get("code_hash")
            or before_by_id[part_id].get("code") != after_by_id[part_id].get("code")
            or before_by_id[part_id].get("status") != after_by_id[part_id].get("status")
        ],
        "unchanged": [
            part_id
            for part_id in shared_ids
            if before_by_id[part_id].get("code_hash") == after_by_id[part_id].get("code_hash")
            and before_by_id[part_id].get("code") == after_by_id[part_id].get("code")
            and before_by_id[part_id].get("status") == after_by_id[part_id].get("status")
        ],
    }
