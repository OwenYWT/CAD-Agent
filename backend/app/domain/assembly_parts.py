"""Stable identifiers shared by saved legacy assemblies and edit resolution."""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from typing import Any


def stable_part_id(name: str, existing_ids: set[str] | None = None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "part"
    existing_ids = existing_ids or set()
    candidate = base
    index = 2
    while candidate in existing_ids:
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def code_hash(code: str) -> str:
    normalized = code.strip().replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def enrich_assembly_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    existing_ids: set[str] = set()
    for index, raw_part in enumerate(parts):
        part = deepcopy(raw_part)
        name = str(part.get("name") or f"part-{index + 1}")
        part_id = stable_part_id(str(part.get("part_id") or name), existing_ids)
        existing_ids.add(part_id)
        part["part_id"] = part_id
        part.setdefault("name", name)
        part.setdefault("description", "")
        part.setdefault("status", "success")
        part.setdefault("position", [0, 0, 0])
        part.setdefault("color", "lightgray")
        part_code = str(part.get("code") or "")
        part["code"] = part_code
        if part_code:
            part["code_hash"] = code_hash(part_code)
        else:
            part.setdefault("code_hash", code_hash(part_code))
        enriched.append(part)
    return enriched
