from __future__ import annotations

from typing import Literal

from app.validation.verification.contracts import VerificationTarget

from .contracts import TopologyResolution
from .resolver import TopologyResolver


def resolve_step_topology(
    target: VerificationTarget,
    *,
    feature_id: str | None = None,
    backend: Literal["cadquery", "step"] = "step",
    backend_object_id: str | None = None,
    revision_id: str | None = None,
    evidence_ref: str | None = None,
) -> TopologyResolution:
    resolver = TopologyResolver()
    return resolver.resolve_target(
        target,
        feature_id=feature_id,
        backend=backend,
        backend_object_id=backend_object_id,
        revision_id=revision_id,
        evidence_ref=evidence_ref,
    )
