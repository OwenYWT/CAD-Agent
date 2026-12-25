"""Document admission composed inside the caller-owned database transaction.

The generic run state machine does not infer document mutations from payloads.
Call this boundary for model/branch operations; checks and scene reads use the
run state machine directly. Dispatch intent must be persisted before commit.
"""
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy import text

from app.domain.runs import WorkflowCreated
from app.execution.canonical import canonical_sha256
from app.repositories.runs import append_workflow_event
from app.services.cloud_documents import DocumentConflict, enqueue_operation, document_for_operation, may_modify_document
from app.services.operation_resolution import candidate_source
from app.services.run_state import create_workflow
from app.services.provider_budgets import admit as admit_provider_budget


async def native_import_is_queued(connection: AsyncConnection, workflow_id: UUID) -> bool:
    params = {"id": workflow_id}
    status = await connection.scalar(text("SELECT status FROM workflow_runs WHERE id=:id FOR UPDATE"), params)
    # Read after acquiring the lock so a concurrent admission's commit is visible.
    queued = await connection.scalar(text("SELECT EXISTS (SELECT 1 FROM cad_operations WHERE id=:id)"), params)
    if not queued and status != "pending":
        raise DocumentConflict("导入请求已结束，无法继续上传")
    return queued


async def create_document_workflow(
    connection: AsyncConnection, *, tenant_id: UUID, project_id: UUID,
    requested_by_principal_id: UUID, kind: str, idempotency_key: str,
    request_payload: dict[str, Any], import_uploaded: bool = False, defer_generation: bool = False,
) -> WorkflowCreated:
    created = await create_workflow(
        connection, tenant_id=tenant_id, project_id=project_id,
        requested_by_principal_id=requested_by_principal_id, kind=kind,
        idempotency_key=idempotency_key, request_payload=request_payload,
    )
    if created.replayed:
        if (request_payload.get("operation_context") or {}).get("rule") != "explicit_native_import":
            return created
        # Concurrent matching uploads may finish together. Promote their
        # reservation to one queued operation in the outbox transaction.
        if await native_import_is_queued(connection, created.workflow_id):
            return created
        if not import_uploaded:
            raise ValueError("导入文件尚未上传，请使用原始文件继续导入")
    if not await may_modify_document(connection, tenant_id, requested_by_principal_id, project_id):
        raise PermissionError("项目已不可用或设计权限已失效")
    await admit_provider_budget(connection, tenant_id=tenant_id, workflow_id=created.workflow_id)
    if defer_generation:
        return created
    await enqueue_operation(
        connection, workflow_id=created.workflow_id, tenant_id=tenant_id,
        principal_id=requested_by_principal_id, payload=request_payload,
        idempotency_key=idempotency_key, request_hash=canonical_sha256(request_payload),
    )
    context = request_payload.get('operation_context') or {}
    if context.get('source_candidate_revision_id'):
        candidate_id = UUID(context["source_candidate_revision_id"])
        review = (await connection.execute(text("""
            SELECT base_revision_id, base_state_version, status FROM change_sets
            WHERE tenant_id=:tenant AND project_id=:project AND branch_id=:branch
              AND candidate_revision_id=:source FOR UPDATE
        """), {"tenant": tenant_id, "project": project_id,
               "branch": UUID(request_payload["branch_id"]), "source": candidate_id})).mappings().one_or_none()
        if (review is None or review["status"] != "changes_requested"
                or str(review["base_revision_id"]) != request_payload["expected_base_revision_id"]
                or review["base_state_version"] != request_payload.get("expected_state_version")):
            raise DocumentConflict("候选续改的原始基线或审阅状态已变化，请刷新后重试")
        source = await candidate_source(connection, tenant_id=tenant_id, project_id=project_id,
                                        revision_id=candidate_id)
        if (source.kind != context["base_source_kind"] or str(source.source_id) != context["base_source_id"]
                or source.sha256 != context["base_source_sha256"] or source.code != request_payload.get("existing_code")):
            raise ValueError("候选续改来源或内容不匹配")
    rebase = request_payload.get("operation_context") or {}
    if rebase.get("rebased_from_revision_id"):
        await append_workflow_event(
            connection, tenant_id=tenant_id, workflow_id=created.workflow_id,
            event_type="document.operation_rebased", payload={key: rebase[key] for key in (
                "rebased_from_revision_id", "rebased_from_state_version",
                "rebase_evidence_hash", "base_revision_id",
            )},
        )
    return created


async def check_planning_access(connection, request) -> None:
    if not await may_modify_document(connection, request.tenant_id, request.principal_id, request.project_id):
        raise PermissionError('当前工作区的设计权限已失效')


async def generation_snapshot_version(connection: AsyncConnection, created: WorkflowCreated, payload: dict) -> int | None:
    if created.replayed:
        saved = await connection.scalar(text(
            'SELECT payload FROM workflow_dispatches WHERE workflow_id=:id'), {'id': created.workflow_id})
        return saved['expected_state_version'] if saved and saved.get('deferred_document_queue') else None
    doc = await document_for_operation(connection, payload)
    return doc['state_version']
