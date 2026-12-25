"""Candidate edits must bind a unique, verified source without changing the committed baseline."""

import hashlib
from uuid import uuid4
import pytest

from app.services.operation_resolution import (
    RevisionSourceInventory,
    TrustedBaseSource,
    resolve_browser_submission,
)


@pytest.mark.parametrize("kind", ["agent_generated_source", "fcstd_artifact"])
def test_verified_candidate_can_continue_with_same_base(kind):
    code = "from ezdxf import new" if kind == "agent_generated_source" else None
    source = TrustedBaseSource(
        kind, uuid4(), hashlib.sha256((code or "native").encode()).hexdigest(), code
    )
    inventory = (
        RevisionSourceInventory(cadquery=(source,))
        if code
        else RevisionSourceInventory(fcstd=(source,))
    )
    candidate, base = uuid4(), uuid4()
    resolution = resolve_browser_submission(
        requested_operation="modify",
        rule="explicit_ui_intent",
        panel_id="panel",
        base_revision_id=base,
        inventory=inventory,
        browser_code=None,
        source_candidate_revision_id=candidate,
    )
    context = resolution.operation_context
    assert (
        context.source_candidate_revision_id == candidate
        and context.base_revision_id == base
    )
    assert (
        context.base_source_id == source.source_id and resolution.existing_code == code
    )
    assert type(context).model_validate(context.model_dump()) == context
    with pytest.raises(ValueError):
        resolve_browser_submission(
            requested_operation="generate",
            rule="explicit_ui_intent",
            panel_id="panel",
            base_revision_id=base,
            inventory=RevisionSourceInventory(),
            browser_code=None,
            source_candidate_revision_id=candidate,
        )
