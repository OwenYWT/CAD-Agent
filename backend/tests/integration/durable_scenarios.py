"""Shared API and WebSocket scenario setup, preserving each test's inputs."""
import asyncio
from uuid import uuid4

from sqlalchemy import text

from app.db import tenant_transaction
from app.domain.identity import api_key_principal
from app.repositories.identity import ensure_principal
from app.repositories.projects import create_project
from app.repositories.revisions import create_initial_branch
from app.workflows.temporal import McadExecutionRequest


async def seed_project(owner_key: str, *, name: str, slug_prefix: str):
    owner = api_key_principal(owner_key)
    project_id = uuid4()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        await ensure_principal(connection, owner)
        await create_project(
            connection,
            project_id=project_id,
            tenant_id=owner.tenant_id,
            creator_principal_id=owner.principal_id,
            name=name,
            slug=f"{slug_prefix}-{project_id.hex[:12]}",
        )
        initial = await create_initial_branch(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            created_by_principal_id=owner.principal_id,
            branch_name="main",
            initial_manifest={"state": "empty"},
        )
    return owner, project_id, initial


def box_execution(x: int, y: int, z: int) -> McadExecutionRequest:
    return McadExecutionRequest(
        step_key="model",
        kind="mcad_model",
        operation="generate",
        mode="3d",
        source_code=(
            "import cadquery as cq\n"
            f"result = cq.Workplane('XY').box({x}, {y}, {z})\n"
        ),
        timeout_seconds=60,
    )


async def wait_for_status(owner, workflow_id, expected: set[str], timeout=40):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with tenant_transaction(
            owner.tenant_id,
            owner.principal_id,
        ) as connection:
            status = await connection.scalar(
                text("SELECT status FROM workflow_runs WHERE id=:id"),
                {"id": workflow_id},
            )
        if status in expected:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"workflow did not reach {expected}")
