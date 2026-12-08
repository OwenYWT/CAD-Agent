"""Stage projections over evidence from one existing CADTest live attempt."""

from __future__ import annotations

from typing import Any, Mapping

from cadtest.stages import evaluate_attempt


def evaluate_live_attempt(
    case: Mapping[str, Any],
    run: Mapping[str, Any],
    *,
    dataset_hash: str,
) -> dict[str, dict[str, Any]]:
    """Evaluate S1 without invoking the planner, workflow, or scorer again."""
    return evaluate_attempt(case, run, dataset_hash=dataset_hash)
