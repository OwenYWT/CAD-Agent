"""Resolve the authorized saved baseline for a failed task takeover."""
from uuid import UUID

from sqlalchemy import text

from app.db import tenant_transaction
from app.domain.projects import Permission
from app.services.cloud_documents import authorized_document, checkpoint
from app.services.event_relay import workflow_project_id
from app.services.task_diagnostics import failure_diagnostic


async def takeover_baseline(principal, workflow_id: UUID) -> dict:
    await workflow_project_id(principal, workflow_id, permission=Permission.MODIFY_DESIGN)
    diagnostic = await failure_diagnostic(principal, workflow_id)
    if diagnostic['task_status'] not in {'failed', 'cancelled', 'timed_out'}:
        raise ValueError('请先停止任务，等待服务器确认终止后再接管')
    document_id, revision_id = UUID(diagnostic['document_id']), UUID(diagnostic['base_revision_id'])
    async with tenant_transaction(principal.tenant_id, principal.principal_id) as conn:
        doc = await authorized_document(conn, principal, document_id, Permission.MODIFY_DESIGN, lock=True)
        if doc['head_revision_id'] != revision_id or diagnostic.get('base_state_version') != doc['state_version']:
            raise ValueError('原基线已变化，请在最新版本重新确认修改范围')
        busy = await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM cad_operations WHERE document_id=:doc AND status IN ('queued','running'))"), {'doc': document_id})
        leased = await conn.scalar(text('SELECT EXISTS(SELECT 1 FROM document_feature_leases WHERE document_id=:doc AND expires_at>CURRENT_TIMESTAMP)'), {'doc': document_id})
        if busy or leased:
            raise ValueError('仍有运行任务或编辑租约，请等待释放后接管')
    projection = await checkpoint(principal, document_id, revision_id)
    return {'document_id': str(document_id), 'revision_id': str(revision_id),
            'state_version': doc['state_version'], 'diagnostic_sha256': diagnostic['sha256'],
            'sketches': [{'name': sketch['name'], 'feature_id': next((f['id'] for f in projection['features'] if f['kernel_name'] == sketch['name']), None)} for sketch in diagnostic['snapshot']['sketches']],
            'mode': 'valid_baseline', 'valid_checkpoint': False}
