"""Opt-in drawing export through the public sandbox executor adapter."""

import hashlib
import os
import shutil
from uuid import uuid4
from xml.etree import ElementTree

import pytest

from app.execution.contracts import (
    ExecutionSpec,
    ExecutionSource,
    ExecutionStatus,
    OutputDeclaration,
    RuntimeRequirement,
)
from tests.native_runtime import native_backend


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("RUN_REAL_PODMAN") != "1", reason="requires locked sandbox"
)
@pytest.mark.parametrize(
    "draw",
    [
        "model.add_lwpolyline([(0,0),(100,0),(100,50),(0,50)], close=True)",
        "model.add_line((0,0),(100,0))",
    ],
    ids=["closed-profile","horizontal"],
)
async def test_svg_render_preserves_source_and_visible_geometry(draw):
    source = f"""import ezdxf
doc = ezdxf.new(units=ezdxf.units.MM)
model = doc.modelspace()
{draw}
doc.saveas('/sandbox/output/result.dxf')
"""
    backend = native_backend()
    runtime = backend.runtime_snapshot()
    spec = ExecutionSpec(
        **{
            k: str(uuid4())
            for k in (
                "execution_attempt_id",
                "workflow_run_id",
                "step_run_id",
                "tenant_id",
                "project_id",
                "idempotency_key",
            )
        },
        capability="mcad.model",
        operation="generate",
        mode="2d",
        source=ExecutionSource(
            language="python",
            code=source,
            sha256=hashlib.sha256(source.encode()).hexdigest(),
        ),
        outputs=(
            OutputDeclaration(name="dxf", media_type="image/vnd.dxf"),
            OutputDeclaration(name="svg", media_type="image/svg+xml"),
        ),
        runtime=RuntimeRequirement(
            image_digest=runtime.image_digest,
            platform=runtime.platform,
            sandbox_tier="ephemeral-job",
        ),
    )
    result = await backend.execute(spec)
    try:
        assert result.result.status == ExecutionStatus.SUCCEEDED, result.result.error
        assert result.files["dxf"].stat().st_size > 0
        root = ElementTree.parse(result.files["svg"]).getroot()
        assert (
            root.findall(".//{*}path")
            and float(root.get("height").removesuffix("mm")) > 0
        )
        assert float(root.get("width").removesuffix("mm")) == 100
    finally:
        if result.work_dir:
            shutil.rmtree(result.work_dir)
