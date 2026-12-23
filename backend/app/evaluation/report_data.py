"""Read timeline entries and indexed evidence from evaluation reports."""
from collections.abc import Mapping
from typing import Any


def timeline(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    value = report.get("timeline")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def evidence_by_id(report: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    value = report.get("evidence")
    if not isinstance(value, list):
        return {}
    return {
        str(item["evidence_id"]): item
        for item in value
        if isinstance(item, Mapping) and item.get("evidence_id")
    }
