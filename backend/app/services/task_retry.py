"""Explicit retry from immutable task input, with current permission/base checks."""
from uuid import UUID

from sqlalchemy import text

from app.db import tenant_transaction

from app.domain.design_state import confirmed_design_answers
from app.domain.projects import Permission
from app.services.event_relay import get_task_snapshot, workflow_project_id
from app.services.durable_submission import submit_durable_workflow
from app.repositories.runs import frozen_operation_version
from app.models.workflow_requests import (OperationContextV1)


def retry_input(snapshot: dict, events=(), *, acceptance_enabled: bool | None = None) -> dict:
    if snapshot['status'] not in {'failed', 'timed_out', 'cancelled'}:
        raise ValueError('只有已失败、超时或取消的任务可以重试')
    if snapshot['kind'] not in {'mcad.agent.v2.generate', 'mcad.agent.v2.modify'}:
        raise ValueError('此任务不支持直接重试，请回到对应操作入口')
    payload = snapshot['request_payload']
    if payload.get('structured_modification') or payload.get('revision_restore'):
        raise ValueError('参数和恢复任务需要重新确认租约与版本，请回到属性或版本入口')
    context = OperationContextV1.model_validate(payload['operation_context']) if payload.get('operation_context') else None
    if acceptance_enabled is not None:
        if context is None or not context.can_select_acceptance:
            raise ValueError('只有对话建模任务可以在重试时选择验收')
        context = OperationContextV1.model_validate({
            **payload['operation_context'], 'acceptance_enabled': acceptance_enabled,
        })
    answers = list(payload.get('clarifications') or [])
    answers.extend(confirmed_design_answers(events))
    return dict(
        **({'clarifications': answers} if answers else {}),
        project_id=UUID(str(snapshot['project_id'])),
        branch_id=UUID(payload['branch_id']),
        expected_base_revision_id=UUID(payload['expected_base_revision_id']),
        expected_state_version=payload.get('expected_state_version'),
        operation=payload['operation'],
        objective=payload['objective'],
        output_formats=list(payload['output_formats']),
        code=payload.get('existing_code'),
        manufacturing_profile=payload.get('manufacturing_profile'),
        modeling_backend=payload.get('modeling_backend', 'cadquery'),
        operation_context=context,
        selection_context=context.selection_context if context else None,
    )


async def retry_task(principal, workflow_run_id: UUID, idempotency_key: str, *,
                     question_id: str | None = None, answer: str = '',
                     acceptance_enabled: bool | None = None):
    await workflow_project_id(principal, workflow_run_id, permission=Permission.MODIFY_DESIGN)
    snapshot = await get_task_snapshot(principal, workflow_run_id)
    async with tenant_transaction(principal.tenant_id, principal.principal_id) as conn:
        events = await conn.execute(text("""
            SELECT event_type, payload FROM task_events
            WHERE tenant_id=:tenant AND workflow_run_id=:workflow
              AND event_type IN ('agent.requirements.question','workflow.confirmed')
            ORDER BY sequence
        """), {'tenant': principal.tenant_id, 'workflow': workflow_run_id})
        args = retry_input(snapshot, events, acceptance_enabled=acceptance_enabled)
        # Only a terminal, unfinished planning step can donate a draft. Never
        # carry it past a new answer, an approved plan or a change of principal.
        # A mode change starts fresh planning. Only an inspected request
        # retried with inspection still enabled can resume its unfinished draft.
        original = snapshot['request_payload'].get('operation_context') or {}
        if (not snapshot.get('recovery_question') and original.get('acceptance_enabled', True)
                and acceptance_enabled is not False):
            draft_id = await conn.scalar(text("""
                SELECT CASE WHEN e.event_type='agent.requirements.draft' AND e.payload ? 'draft' THEN e.id END
                FROM task_events e JOIN workflow_runs w ON w.id=e.workflow_run_id
                WHERE w.id=:workflow AND w.requested_by_principal_id=:principal
                  AND e.event_type IN ('agent.requirements.draft','agent.requirements.completed',
                                       'agent.requirements.question')
                ORDER BY e.sequence DESC LIMIT 1
            """), {'workflow': workflow_run_id, 'principal': principal.principal_id})
            if draft_id:
                args['review_draft_event_id'] = draft_id
        if args['expected_state_version'] is None:
            args['expected_state_version'] = await frozen_operation_version(conn, workflow_run_id)
    pending = snapshot.get('recovery_question')
    if question_id != (pending or {}).get('question_id'):
        from app.services.run_state import IdempotencyConflict
        raise IdempotencyConflict('请核对原任务的补充问题')
    if pending:
        if not answer.strip():
            raise ValueError('请输入原任务所缺的设计信息')
        args.setdefault('clarifications', []).append({
            'question':pending['question'], 'answer':answer.strip(),
            'source_workflow_run_id':str(workflow_run_id), 'question_id':question_id,
            **({'part_references':pending['part_references']} if pending.get('part_references') else {})})
        # One immutable continuation per terminal question, even across reconnects.
        idempotency_key = f'answer:{workflow_run_id}:{question_id}'
    elif answer.strip():
        raise ValueError('此任务没有待回答的问题')
    # submit_durable_workflow rechecks permission, immutable input and the exact
    # base generation. An old task must never silently retarget a newer Head.
    return await submit_durable_workflow(principal, idempotency_key=idempotency_key, **args)
