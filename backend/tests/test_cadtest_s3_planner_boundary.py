from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.mark.asyncio
async def test_s3_assembly_live_request_preserves_assembly_modeling_path(tmp_path):
    from benchmark.live import LiveBenchmarkContext, run_live_case

    calls = []
    workflow_id = uuid4()

    async def submit(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(workflow_run_id=workflow_id, handle=object())

    async def wait(*args, **kwargs):
        return SimpleNamespace(success=True, needs_confirmation=False)

    context = LiveBenchmarkContext(
        principal=object(),
        project_id=uuid4(),
        branch_id=uuid4(),
        expected_base_revision_id=uuid4(),
        report_root=tmp_path,
        timeout_seconds=0.01,
        worker_build_id="build-s3",
    )

    await run_live_case(
        {
            "id": "cad-agent-s3-assembly-0001",
            "description": "Create an assembly",
            "path": "assembly",
            "stage_contracts": {
                "S3": {
                    "schema_version": "cadtest-s3-contract.v2",
                    "artifact_format": "step",
                },
            },
        },
        context=context,
        repeat_index=1,
        submitter=submit,
        waiter=wait,
    )

    assert calls[0]["source_modeling_path"] == "assembly"
    assert set(calls[0]["output_formats"]) == {"step", "stl"}
