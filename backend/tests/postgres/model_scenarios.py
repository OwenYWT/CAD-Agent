"""Common workflow setup inside the caller's tenant transaction."""
from app.domain.runs import WorkflowStatus
from app.repositories.identity import ensure_principal
from app.repositories.projects import create_project
from app.repositories.revisions import create_initial_branch
from app.services.run_state import (
    create_attempt,
    create_step,
    create_workflow,
    transition_workflow,
)


async def seed_model_attempt(
    connection, owner, project_id, now, *, prefix, kind, request_payload, initial_manifest,
):
    await ensure_principal(connection, owner)
    await create_project(
        connection,
        project_id=project_id,
        tenant_id=owner.tenant_id,
        creator_principal_id=owner.principal_id,
        name=f"{prefix.title()} project",
        slug=f"{prefix}-{project_id.hex[:8]}",
    )
    workflow = await create_workflow(
        connection,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        requested_by_principal_id=owner.principal_id,
        kind=kind,
        idempotency_key=f"{prefix}-workflow-{project_id}",
        request_payload=request_payload,
    )
    await transition_workflow(
        connection,
        workflow.workflow_id,
        expected=WorkflowStatus.PENDING,
        target=WorkflowStatus.PLANNING,
        now=now,
    )
    await transition_workflow(
        connection,
        workflow.workflow_id,
        expected=WorkflowStatus.PLANNING,
        target=WorkflowStatus.RUNNING,
        now=now,
    )
    step = await create_step(
        connection,
        tenant_id=owner.tenant_id,
        workflow_id=workflow.workflow_id,
        step_key="model",
        step_index=1,
        kind="mcad_model",
    )
    attempt = await create_attempt(
        connection,
        tenant_id=owner.tenant_id,
        workflow_id=workflow.workflow_id,
        step_id=step.step_id,
        idempotency_key=f"{prefix}-attempt-{project_id}",
        execution_payload={"runtime": "cadquery"},
    )
    initial = await create_initial_branch(
        connection,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        created_by_principal_id=owner.principal_id,
        branch_name="main",
        initial_manifest=initial_manifest,
    )
    return workflow, attempt, initial
