"""Authorized durable task snapshots, event replay, and revision reads.

WebSocket delivery deliberately reads this persisted event log.  It is a
projection/transport concern only: workflow lifetime never depends on a socket
or an API process remaining alive.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.db import tenant_transaction
from app.domain.identity import PrincipalContext
from app.domain.selection import SelectionContextV1
from app.domain.projects import Permission
from app.agent.durable_plan import AgentPlan, ConfirmationPolicy
from app.domain.requirement_basis import blocking_design_question
from app.execution.canonical import canonical_sha256
from app.execution.contracts import ExecutionError, ExecutionErrorCategory
from app.freecad.state_contract import (
    project_state_parameters,
    read_verified_state_artifact,
)
from app.parameters import CADParameter
from app.freecad.bom_contracts import FreeCADBOMDocumentV1
from app.object_store import get_object
from app.object_store import presign_get
from app.repositories.projects import principal_has_permission


_STEP_STAGE = {
    "agent_requirements": "planning",
    "agent_decompose": "planning",
    "agent_plan": "planning",
    "agent_model": "modeling",
    "agent_repair": "repair",
    "agent_visual_repair": "repair",
    "agent_geometry_validation": "validation",
    "agent_visual_render": "validation",
    "agent_visual_validation": "validation",
    "agent_dfm_validation": "validation",
}
_STAGE_LABEL = {
    "planning": "需求与方案",
    "modeling": "执行建模",
    "repair": "自动修复",
    "validation": "工程验证",
    "review": "变更审查",
    "complete": "任务完成",
}
_STATUS_PROJECTION = {
    "pending": "queued",
    "ready": "queued",
    "planning": "running",
    "running": "running",
    "waiting_confirmation": "warn",
    "cancelling": "warn",
    "succeeded": "success",
    "reviewable": "success",
    "failed": "failed",
    "timed_out": "failed",
    "cancelled": "skipped",
    "skipped": "skipped",
    "abandoned": "skipped",
}
_GATE_LABEL = {
    "geometry": "几何检查",
    "visual": "视觉检查",
    "dfm": "DFM 检查",
}


class ConfirmationProjectionInvalid(RuntimeError):
    pass


class BOMReadError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _parameter_change_evidence(
    base_parameters: list[CADParameter],
    candidate_parameters: list[CADParameter],
) -> list[dict[str, Any]]:
    """Compare parameters only when their durable FreeCAD identity is stable."""
    before = {parameter.name: parameter for parameter in base_parameters}
    changes: list[dict[str, Any]] = []
    for parameter in candidate_parameters:
        previous = before.get(parameter.name)
        if previous is None or previous.unit != parameter.unit:
            continue
        if previous.value == parameter.value:
            continue
        changes.append({
            "parameter_id": parameter.name,
            "label": parameter.display_name,
            "before": previous.value,
            "after": parameter.value,
            "unit": parameter.unit or "",
        })
    return changes


async def _change_set_parameter_changes(
    artifact_rows: list[dict[str, Any]],
    *,
    base_revision_id: UUID,
    candidate_revision_id: UUID,
) -> list[dict[str, Any]]:
    base_artifacts = [
        row for row in artifact_rows if row["revision_id"] == base_revision_id
    ]
    candidate_artifacts = [
        row for row in artifact_rows if row["revision_id"] == candidate_revision_id
    ]
    if (
        sum(row["artifact_kind"] == "state" for row in base_artifacts) != 1
        or sum(row["artifact_kind"] == "state" for row in candidate_artifacts) != 1
    ):
        return []
    base_state, _ = await read_verified_state_artifact(base_artifacts)
    candidate_state, _ = await read_verified_state_artifact(candidate_artifacts)
    return _parameter_change_evidence(
        project_state_parameters(base_state),
        project_state_parameters(candidate_state),
    )


def _decode_execution_error(
    row: dict[str, Any],
    *,
    fallback_status: str,
) -> dict[str, Any] | None:
    raw = row.get("error_details")
    if isinstance(raw, dict) and raw:
        return ExecutionError.model_validate(raw).model_dump(mode="json")
    code = row.get("error_code")
    message = row.get("error_message")
    if not code and not message:
        return None
    return ExecutionError(
        category=(
            ExecutionErrorCategory.TIMEOUT
            if fallback_status == "timed_out"
            else ExecutionErrorCategory.INTERNAL
        ),
        code=str(
            code
            or (
                "execution_timed_out"
                if fallback_status == "timed_out"
                else "execution_failed"
            )
        ),
        message=str(
            message
            or (
                "Execution timed out"
                if fallback_status == "timed_out"
                else "Execution failed"
            )
        ),
    ).model_dump(mode="json")


def _project_task_error(
    *,
    workflow_status: str,
    steps: list[dict[str, Any]],
    workflow_error: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if workflow_status not in {"failed", "timed_out"}:
        return None
    # Repaired steps retain history; only the run identifies its terminal cause.
    if workflow_error and workflow_error.get("error_code"):
        code = str(workflow_error["error_code"])
        message = str(workflow_error.get("error_message") or "")
        terminal_status = (
            "timed_out" if "timeout" in code.lower() or "timed out" in message.lower()
            else workflow_status
        )
        for step in reversed(steps):
            if (step.get("error_code") == code and step.get("error_message") == message
                    and step.get("status") in {"failed", "timed_out"}):
                return _decode_execution_error(step, fallback_status=terminal_status)
        return _decode_execution_error(workflow_error, fallback_status=terminal_status)
    terminal_steps = [
        step for step in steps
        if step.get("status") in {"failed", "timed_out"}
    ]
    if not terminal_steps:
        return None
    step = max(
        terminal_steps,
        key=lambda item: (
            item.get("updated_at") or item.get("completed_at") or "",
            int(item.get("step_index") or 0),
        ),
    )
    terminal_attempts = [
        attempt for attempt in step.get("attempts", [])
        if attempt.get("status") in {"failed", "timed_out"}
    ]
    if terminal_attempts:
        attempt = max(
            terminal_attempts,
            key=lambda item: int(item.get("attempt_number") or 0),
        )
        error = _decode_execution_error(
            attempt,
            fallback_status=str(attempt.get("status") or workflow_status),
        )
        if error is not None:
            return error
    return _decode_execution_error(
        step,
        fallback_status=str(step.get("status") or workflow_status),
    )


def _project_task_bom(
    *,
    workflow_status: str,
    plan_payload: dict[str, Any] | None,
    steps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    change_set: dict[str, Any] | None,
    validation_rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not isinstance(plan_payload, dict):
        return None
    if plan_payload.get("model_kind") != "assembly":
        return {
            "status": "not_applicable",
            "revision_id": (
                change_set.get("candidate_revision_id") if change_set else None
            ),
            "evidence_id": None,
            "json_download_url": None,
            "csv_download_url": None,
            "error": None,
        }
    bom_step = next(
        (step for step in steps if step.get("kind") == "agent_bom"),
        None,
    )
    evidence_id = next(
        (
            row["id"]
            for row in validation_rows
            if row.get("gate") == "bom" and row.get("outcome") == "passed"
        ),
        None,
    )
    by_kind = {str(row["artifact_kind"]): row for row in artifacts}
    if (
        change_set is not None
        and evidence_id is not None
        and "bom_json" in by_kind
        and "bom_csv" in by_kind
    ):
        return {
            "status": "succeeded",
            "revision_id": change_set["candidate_revision_id"],
            "evidence_id": evidence_id,
            "json_download_url": (
                f"/api/files/{by_kind['bom_json']['workflow_run_id']}/"
                f"{by_kind['bom_json']['filename']}"
            ),
            "csv_download_url": (
                f"/api/files/{by_kind['bom_csv']['workflow_run_id']}/"
                f"{by_kind['bom_csv']['filename']}"
            ),
            "error": None,
        }
    if workflow_status == "succeeded" and bom_step is None and plan_payload.get("modeling_backend") == "freecad":
        # Native assemblies produce their BOM in the release package.
        status = "missing"
        error = None
    elif workflow_status == "cancelled":
        status = "cancelled"
        error = None
    elif workflow_status in {"failed", "timed_out"}:
        error = (
            bom_step.get("error")
            if bom_step is not None
            else _project_task_error(
                workflow_status=workflow_status,
                steps=steps,
            )
        )
        status = (
            "unsupported"
            if error and error.get("code") == "bom_runtime_unsupported"
            else "failed"
        )
    else:
        status = (
            "running"
            if bom_step and bom_step.get("status") in {"running", "succeeded"}
            else "pending"
        )
        error = None
    return {
        "status": status,
        "revision_id": None,
        "evidence_id": None,
        "json_download_url": None,
        "csv_download_url": None,
        "error": error,
    }


def _recovery_question(workflow, last_plan):
    """Recover the actual pending question, including plans recorded before question IDs."""
    last_plan = last_plan or {}
    question = None
    if workflow['status'] == 'timed_out' and last_plan.get('question_id'):
        return {key:last_plan[key] for key in ('question','question_id','part_references') if key in last_plan}
    if workflow['status'] == 'failed' and workflow['error_code'] == 'engineering_input_required':
        question = str(workflow['error_message'] or '').split('needs_clarification:')[-1].strip()
    if (not question and workflow['status'] in {'failed','timed_out'} and last_plan.get('requires_confirmation')):
        question = blocking_design_question([last_plan.get('confirmation_reason')], needs_answer=True)
    if question:
        return {'question':question, 'question_id':canonical_sha256([str(workflow['id']),question])}
    return None


def _confirmation_projection(
    *,
    workflow_status: str,
    workflow_run_id: UUID,
    plan_event_payload: dict[str, Any] | None,
    workflow_kind: str,
    request_payload: dict | None = None,
) -> dict[str, Any] | None:
    if workflow_status != "waiting_confirmation":
        return None
    # Historical V1 execution workflows keep their existing confirmation API;
    # the plan-backed card belongs to the durable Agent V2 contract.
    if not workflow_kind.startswith("mcad.agent.v2"):
        return None
    try:
        if not isinstance(plan_event_payload, dict):
            raise ValueError("plan event is missing")
        if 'question_id' in plan_event_payload:
            return {'status':'waiting', 'workflow_run_id':workflow_run_id,
                    'reason':plan_event_payload['question'], 'question_id':plan_event_payload['question_id'],
                    'part_references': plan_event_payload.get('part_references', [])}
        raw_plan = plan_event_payload.get("plan")
        if not isinstance(raw_plan, dict):
            raise ValueError("plan payload is missing")
        plan = AgentPlan.model_validate(raw_plan)
        # Workflows already waiting at deployment have the grant only in the
        # immutable request. Preserve their original plan hash for confirmation.
        original = ((request_payload or {}).get("operation_context") or {}).get("selection_context")
        selection = plan.selection_context or (SelectionContextV1.model_validate(original) if original else None)
        if (
            not bool(plan_event_payload.get("requires_confirmation"))
            or plan.confirmation_policy is not ConfirmationPolicy.REQUIRED
        ):
            raise ValueError("persisted plan does not require confirmation")
        reason = str(
            plan_event_payload.get("confirmation_reason")
            or plan.confirmation_reason
            or ""
        ).strip()
        if not reason or len(reason) > 1000:
            raise ValueError("confirmation reason is invalid")
        return {
            "status": "waiting",
            "workflow_run_id": workflow_run_id,
            "reason": reason,
            "plan_hash": canonical_sha256(raw_plan),
            **({"selection_context": selection.model_dump(mode="json")} if selection else {}),
            "affected_objects": [
                item.model_dump(mode="json") for item in plan.affected_objects
            ],
        }
    except Exception as exc:
        raise ConfirmationProjectionInvalid(
            "confirmation_projection_invalid"
        ) from exc


def _project_status(value: Any, fallback: str = "running") -> str:
    return _STATUS_PROJECTION.get(str(value or "").lower(), fallback)


def _project_candidate_lifecycle(
    *,
    candidate_status: str | None,
    change_set_status: str | None,
    workflow_status: str,
) -> dict[str, str | None]:
    """Project the user-visible lifecycle from its durable source records."""
    review_status = str(change_set_status or "")
    if review_status == "committed":
        return {
            "current_stage": "complete",
            "current_status": workflow_status,
            "candidate_status": None,
        }
    if review_status in {"rejected", "changes_requested", "rolled_back"}:
        return {
            "current_stage": "complete",
            "current_status": review_status,
            "candidate_status": None,
        }
    if review_status == "accepted":
        return {
            "current_stage": "review",
            "current_status": "accepted",
            "candidate_status": "accepted",
        }
    if review_status == "pending_review":
        return {
            "current_stage": "review",
            "current_status": candidate_status or "reviewable",
            "candidate_status": candidate_status or "reviewable",
        }
    if candidate_status == "reviewable":
        return {
            "current_stage": "review",
            "current_status": "reviewable",
            "candidate_status": "reviewable",
        }
    return {
        "current_stage": "complete" if workflow_status == "succeeded" else "planning",
        "current_status": candidate_status or workflow_status,
        "candidate_status": candidate_status,
    }


def _event_projection(
    event: dict[str, Any],
    *,
    steps_by_id: dict[str, dict[str, Any]],
    attempts_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Build a Chinese read projection without mutating persisted events."""
    event_type = str(event["event_type"])
    payload = dict(event.get("payload") or {})
    attempt = attempts_by_id.get(str(payload.get("attempt_id") or ""))
    step_id = payload.get("step_id") or payload.get("step_run_id")
    if step_id is None and attempt is not None:
        step_id = attempt.get("step_run_id")
    step = steps_by_id.get(str(step_id or ""), {})
    step_kind = str(payload.get("kind") or step.get("kind") or "")
    step_key = str(
        payload.get("step_key")
        or payload.get("repair_step_key")
        or step.get("step_key")
        or ""
    )
    stage = _STEP_STAGE.get(step_kind, "planning")
    status = "running"
    label = _STAGE_LABEL[stage]
    message = label

    if event_type == "workflow.created":
        status, message = "queued", "持久任务已创建"
    elif event_type == "workflow.state_changed":
        workflow_status = str(payload.get("status") or "")
        status = _project_status(workflow_status)
        if workflow_status == "waiting_confirmation":
            stage, label, message = "planning", "需求与方案", "计划等待确认"
        elif workflow_status == "succeeded":
            stage, label, message = "complete", "任务完成", "工程任务已完成"
        elif workflow_status in {"failed", "timed_out"}:
            message = str(payload.get("error_message") or "工程任务执行失败")
        elif workflow_status == "cancelled":
            message = "工程任务已取消"
        else:
            message = f"任务状态：{workflow_status or '运行中'}"
    elif event_type == "step.created":
        status, message = "queued", f"{label}已排队"
    elif event_type == "step.state_changed":
        value = str(payload.get("status") or "")
        status = _project_status(value)
        if status == "failed":
            message = str(payload.get("error_message") or f"{label}执行失败")
        elif status == "success":
            message = f"{label}已完成"
        elif status == "running":
            message = f"{label}进行中"
        else:
            message = f"{label}已排队"
    elif event_type == "attempt.created":
        status, message = "queued", f"{label}执行尝试已创建"
    elif event_type in {"attempt.started", "attempt.leased", "attempt.heartbeat"}:
        status, message = "running", f"{label}正在隔离环境中执行"
    elif event_type == "attempt.state_changed":
        status = _project_status(payload.get("status"))
        if status == "failed":
            message = str(payload.get("error_message") or f"{label}执行失败")
        else:
            message = f"{label}状态已更新"
    elif event_type == "attempt.completed":
        status, message = "success", f"{label}计算已完成"
    elif event_type in {"agent.provider.paused", "agent.provider.resumed"}:
        operation = payload.get("operation")
        if operation == "agent_v2.judge_visual":
            stage, label = "validation", "视觉验收"
        elif operation in {"agent_v2.generate_operations", "agent_v2.generate_source"}:
            stage, label = "modeling", _STAGE_LABEL["modeling"]
        elif operation in {"agent_v2.repair_operations", "agent_v2.repair_source", "agent_v2.repair_visual"}:
            stage, label = "repair", _STAGE_LABEL["repair"]
        if event_type == "agent.provider.resumed":
            message = f"正在重新请求模型服务，继续{label}"
        elif payload.get("reason") == "provider_balance_wait":
            status, message = "warn", f"{label}已暂停，模型服务额度恢复后将自动继续，可取消任务"
        else:
            status, message = "queued", f"{label}暂未连上模型服务，稍后将自动重试"
    elif event_type == "agent.requirements.draft":
        stage, label, status = "planning", "需求与方案", "running"
        message = "已保存设计与验收草案，正在独立复核" if "draft" in payload else "正在独立复核"
    elif event_type == "agent.requirements.completed":
        stage, label, status, message = "planning", "需求与方案", "success", "工程需求已解析"
    elif event_type == "agent.requirements.question":
        stage, label, status, message = "planning", "需求与方案", "warn", str(payload["question"])
    elif event_type == "agent.decomposition.completed":
        stage, label, status, message = "planning", "需求与方案", "success", "建模步骤已拆解"
    elif event_type == "agent.plan.completed":
        stage, label, status, message = "planning", "需求与方案", "success", "执行计划已生成"
    elif event_type == "agent.candidate_build.created":
        stage, label, status, message = "modeling", "执行建模", "running", "候选模型已开始构建"
    elif event_type == "agent.source.generated":
        generator = str(payload.get("generator_kind") or "")
        is_repair = generator.startswith("repair:")
        stage = "repair" if is_repair else "modeling"
        label = _STAGE_LABEL[stage]
        status = "success"
        message = "修复代码已生成" if is_repair else "建模代码已生成"
    elif event_type in {
        "agent.repair.source_generated",
        "agent.visual_repair.source_generated",
    }:
        stage, label, status, message = "repair", "自动修复", "success", "自动修复代码已生成"
    elif event_type == "agent.staging_manifest.accepted":
        stage, label, status, message = "modeling", "执行建模", "success", "候选工程产物已生成"
    elif event_type == "agent.validation_evidence.recorded":
        gate = str(payload.get("gate") or "")
        mode = str(payload.get("mode") or "")
        outcome = str(payload.get("outcome") or "")
        stage, label = "validation", _GATE_LABEL.get(gate, "工程验证")
        status = (
            "success"
            if outcome == "passed"
            else "failed"
            if mode == "required"
            else "warn"
        )
        message = (
            f"{label}已通过"
            if outcome == "passed"
            else f"{label}{'未能判定' if outcome == 'indeterminate' else '发现风险'}"
        )
    elif event_type == "agent.candidate.sealed":
        stage, label, status, message = "review", "变更审查", "success", "候选版本已封装，等待审查"
    elif event_type == "agent.candidate_build.state_changed":
        value = str(payload.get("status") or "")
        stage = "review" if value == "reviewable" else stage
        label = _STAGE_LABEL[stage]
        status = _project_status(value)
        message = "候选版本可以审查" if value == "reviewable" else f"候选模型状态：{value}"
    elif event_type == "change_set.accepted":
        stage, label, status, message = "review", "变更审查", "success", "变更已接受"
    elif event_type == "change_set.committed":
        stage, label, status, message = "complete", "任务完成", "success", "版本已提交"
    elif event_type == "change_set.changes_requested":
        stage, label, status, message = "review", "变更审查", "warn", "已请求修改变更"
    elif event_type == "change_set.rejected":
        stage, label, status, message = "review", "变更审查", "failed", "变更已拒绝"
    elif event_type == "change_set.rolled_back":
        stage, label, status, message = "complete", "任务完成", "warn", "版本已回滚"

    return {
        "stage": stage,
        "label": label,
        "status": status,
        "message": message,
        "step_key": step_key or None,
        "step_kind": step_kind or None,
        "attempt_number": (
            int(attempt["attempt_number"]) if attempt is not None else None
        ),
        "gate": payload.get("gate"),
        "mode": payload.get("mode"),
        "outcome": payload.get("outcome"),
        "evidence_id": payload.get("evidence_id"),
        "evidence_hash": payload.get("evidence_hash"),
        "risk_count": payload.get("risk_count"),
    }


def project_task_events(
    events: list[dict[str, Any]],
    *,
    step_rows: list[dict[str, Any]],
    attempt_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    steps_by_id = {str(row["id"]): row for row in step_rows}
    attempts_by_id = {str(row["id"]): row for row in attempt_rows}
    return [
        {
            **event,
            "projection": _event_projection(
                event,
                steps_by_id=steps_by_id,
                attempts_by_id=attempts_by_id,
            ),
        }
        for event in events
    ]


class CursorExpired(RuntimeError):
    def __init__(self, earliest_sequence: int, current_sequence: int) -> None:
        self.earliest_sequence = earliest_sequence
        self.current_sequence = current_sequence
        super().__init__(
            "事件游标早于当前保留范围；"
            f"最早序号={earliest_sequence}，当前序号={current_sequence}"
        )


async def require_project_permission(
    connection,
    *,
    context: PrincipalContext,
    project_id: UUID,
    permission: Permission,
) -> None:
    from app.services.cloud_documents import _active_workspace_member
    if not await _active_workspace_member(connection, context.tenant_id, context.principal_id):
        raise PermissionError("工作区授权已失效")
    if not await principal_has_permission(
        connection,
        tenant_id=context.tenant_id,
        project_id=project_id,
        principal_id=context.principal_id,
        permission=permission,
    ):
        raise PermissionError(
            f"principal lacks {permission.value} permission for this project"
        )


async def workflow_project_id(
    context: PrincipalContext,
    workflow_run_id: UUID,
    *,
    permission: Permission,
) -> UUID:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        project_id = await connection.scalar(
            text(
                """
                SELECT project_id FROM workflow_runs
                WHERE tenant_id=:tenant_id AND id=:workflow_run_id
                """
            ),
            {
                "tenant_id": context.tenant_id,
                "workflow_run_id": workflow_run_id,
            },
        )
        if project_id is None:
            raise KeyError(workflow_run_id)
        await require_project_permission(
            connection,
            context=context,
            project_id=project_id,
            permission=permission,
        )
        return project_id


async def get_task_snapshot(
    context: PrincipalContext,
    workflow_run_id: UUID,
) -> dict[str, Any]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        workflow = (
            await connection.execute(
                text(
                    """
                    SELECT id, project_id, requested_by_principal_id, kind,
                           status, request_payload, last_event_sequence,
                           cancellation_requested_at, error_code, error_message,
                           created_at, started_at, updated_at, completed_at
                    FROM workflow_runs
                    WHERE tenant_id=:tenant_id AND id=:workflow_run_id
                    """
                ),
                {
                    "tenant_id": context.tenant_id,
                    "workflow_run_id": workflow_run_id,
                },
            )
        ).mappings().one_or_none()
        if workflow is None:
            raise KeyError(workflow_run_id)
        await require_project_permission(
            connection,
            context=context,
            project_id=workflow["project_id"],
            permission=Permission.VIEW_PROJECT,
        )
        step_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, step_key, step_index, kind, status,
                           attempt_count, error_code, error_message,
                           error_details, updated_at, completed_at
                    FROM step_runs
                    WHERE workflow_run_id=:workflow_run_id
                    ORDER BY step_index, created_at
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().all()
        attempt_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, step_run_id, attempt_number, status, worker_id,
                           execution_payload->>'original_plan_step_key' AS plan_step_key,
                           error_code, error_message, error_details,
                           started_at, updated_at, completed_at
                    FROM execution_attempts
                    WHERE workflow_run_id=:workflow_run_id
                    ORDER BY step_run_id, attempt_number
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().all()
        artifact_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, revision_id, workflow_run_id, artifact_kind, filename,
                           content_type, size_bytes, sha256, object_key,
                           created_at
                    FROM artifacts
                    WHERE workflow_run_id=:workflow_run_id
                    ORDER BY created_at, filename
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().all()
        change_set = (
            await connection.execute(
                text(
                    """
                    SELECT c.id, c.status, c.base_revision_id, c.base_state_version,
                           c.candidate_revision_id, c.objective, c.risk_summary,
                           c.updated_at, b.head_revision_id
                    FROM change_sets c
                    JOIN project_branches b
                      ON b.tenant_id=c.tenant_id
                     AND b.project_id=c.project_id
                     AND b.id=c.branch_id
                    WHERE c.source_workflow_run_id=:workflow_run_id
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().one_or_none()
        candidate = (
            await connection.execute(
                text(
                    """
                    SELECT id, status FROM agent_candidate_builds
                    WHERE workflow_run_id=:workflow_run_id
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().one_or_none()
        plan_event_payload = await connection.scalar(
            text(
                """
                SELECT payload FROM task_events
                WHERE workflow_run_id=:workflow_run_id
                  AND event_type IN ('agent.plan.completed', 'agent.requirements.question')
                ORDER BY sequence DESC LIMIT 1
                """
            ),
            {"workflow_run_id": workflow_run_id},
        )
        diagnostic = None
        if workflow['status'] == 'failed':
            diagnostic = await connection.scalar(text("""
                SELECT event_type FROM task_events WHERE workflow_run_id=:id AND tenant_id=:tenant
                AND event_type IN ('agent.freecad.constraint_diagnostic', 'agent.freecad.plan_rejected')
                ORDER BY (event_type='agent.freecad.constraint_diagnostic') DESC, sequence DESC LIMIT 1
            """), {'id': workflow_run_id, 'tenant': context.tenant_id})
        validation_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, evidence_hash, gate, mode, outcome, evidence
                    FROM agent_validation_evidence
                    WHERE workflow_run_id=:workflow_run_id
                    ORDER BY created_at, id
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
        ).mappings().all()
        repair_count = int(
            await connection.scalar(
                text(
                    """
                    SELECT count(*) FROM agent_generated_sources
                    WHERE workflow_run_id=:workflow_run_id
                      AND generator_kind LIKE 'repair:%'
                    """
                ),
                {"workflow_run_id": workflow_run_id},
            )
            or 0
        )

    state_rows = [
        dict(row) for row in artifact_rows if row["artifact_kind"] == "state"
    ]
    parameters = []
    parameter_state_sha256 = None
    if state_rows:
        state, parameter_state_sha256 = await read_verified_state_artifact(
            state_rows
        )
        parameters = [
            parameter.model_dump(mode="json")
            for parameter in project_state_parameters(state)
        ]

    attempts_by_step: dict[UUID, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        attempt = dict(row)
        attempt["error"] = _decode_execution_error(
            attempt,
            fallback_status=str(attempt["status"]),
        )
        attempts_by_step.setdefault(row["step_run_id"], []).append(attempt)
    steps = []
    for row in step_rows:
        item = dict(row)
        item["error"] = _decode_execution_error(
            item,
            fallback_status=str(item["status"]),
        )
        item["attempts"] = attempts_by_step.get(row["id"], [])
        plan_keys = {attempt.pop("plan_step_key", None) for attempt in item["attempts"]} - {None}
        if len(plan_keys) == 1:
            item["plan_step_key"] = plan_keys.pop()
        steps.append(item)
    current_step = next(
        (
            row for row in reversed(steps)
            if row["status"] in {"running", "ready", "pending"}
        ),
        steps[-1] if steps else None,
    )
    candidate_projection = _project_candidate_lifecycle(
        candidate_status=(candidate["status"] if candidate else None),
        change_set_status=(change_set["status"] if change_set else None),
        workflow_status=str(workflow["status"]),
    )
    current_stage = (
        candidate_projection["current_stage"]
        if candidate or change_set
        else "complete"
        if workflow["status"] == "succeeded"
        else _STEP_STAGE.get(str(current_step["kind"]), "planning")
        if current_step
        else "planning"
    )
    agent_projection = None
    plan_payload = (
        plan_event_payload.get("plan")
        if isinstance(plan_event_payload, dict)
        else None
    )
    if candidate is not None or str(workflow["kind"]).startswith("mcad.agent.v2"):
        validations = []
        for row in validation_rows:
            evidence = dict(row["evidence"] or {})
            validations.append(
                {
                    "evidence_id": row["id"],
                    "evidence_hash": row["evidence_hash"],
                    "gate": row["gate"],
                    "mode": row["mode"],
                    "outcome": row["outcome"],
                    "issues": [
                        str(item) for item in evidence.get("issues") or ()
                    ],
                    "violations": [
                        dict(item) for item in evidence.get("violations") or ()
                        if isinstance(item, dict)
                    ],
                }
            )
        agent_projection = {
            "current_stage": current_stage,
            "current_step_key": current_step["step_key"] if current_step else None,
            "current_step_kind": current_step["kind"] if current_step else None,
            "current_status": (
                workflow["status"]
                if workflow["status"] in {"failed", "cancelled", "timed_out", "waiting_confirmation"}
                else candidate_projection["current_status"]
                if candidate or change_set
                else current_step["status"]
                if current_step
                else workflow["status"]
            ),
            "candidate_build_id": candidate["id"] if candidate else None,
            "candidate_status": candidate_projection["candidate_status"],
            "repair_count": repair_count,
            "plan": (
                dict(plan_payload)
                if isinstance(plan_payload, dict)
                else None
            ),
            "validations": validations,
            "risk_summary": (
                dict(change_set["risk_summary"] or {}) if change_set else None
            ),
            "bom": _project_task_bom(
                workflow_status=str(workflow["status"]),
                plan_payload=(
                    dict(plan_payload) if isinstance(plan_payload, dict) else None
                ),
                steps=steps,
                artifacts=[dict(row) for row in artifact_rows],
                change_set=dict(change_set) if change_set else None,
                validation_rows=[dict(row) for row in validation_rows],
            ),
        }
    task_error = _project_task_error(
        workflow_status=str(workflow["status"]),
        steps=steps,
        workflow_error=dict(workflow),
    )
    recovery = _recovery_question(workflow, plan_event_payload)
    kind = None
    if workflow['status'] == 'failed':
        geometry = next((r for r in reversed(validation_rows) if r['gate'] == 'geometry'), None)
        if geometry and geometry['outcome'] == 'failed' and workflow['error_code'] in {
            'agent_geometry_validation_failed', 'agent_repair_not_allowed', 'agent_acceptance_review_required'
        }:
            kind = 'geometry'
        elif diagnostic == 'agent.freecad.constraint_diagnostic':
            kind = 'constraint'
        elif diagnostic and workflow['error_code'] in {
            'engineering_input_required','operation_plan_invalid','capability_lookup_stalled'
        }:
            kind = 'planning'
    return {
        **dict(workflow),
        **({'recovery_question': recovery} if recovery else {}),
        **({'diagnostic_kind':kind} if kind else {}),
        "error": task_error,
        "steps": steps,
        "artifacts": [
            {
                **{
                    key: value
                    for key, value in dict(row).items()
                    if key not in {"object_key", "workflow_run_id"}
                },
                "download_url": (
                    f"/api/files/{workflow_run_id}/{row['filename']}"
                ),
            }
            for row in artifact_rows
        ],
        "change_set": dict(change_set) if change_set else None,
        "agent": agent_projection,
        "confirmation": _confirmation_projection(
            workflow_status=str(workflow["status"]),
            workflow_run_id=workflow_run_id,
            plan_event_payload=(
                dict(plan_event_payload)
                if isinstance(plan_event_payload, dict)
                else None
            ),
            workflow_kind=str(workflow["kind"]),
            request_payload=workflow["request_payload"],
        ),
        "parameters": parameters,
        "parameter_state_sha256": parameter_state_sha256,
    }


async def read_task_events(
    context: PrincipalContext,
    workflow_run_id: UUID,
    *,
    after_sequence: int,
    limit: int,
) -> dict[str, Any]:
    if after_sequence < 0:
        raise ValueError("after_sequence must be non-negative")
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        workflow = (
            await connection.execute(
                text(
                    """
                    SELECT project_id, last_event_sequence, status
                    FROM workflow_runs
                    WHERE tenant_id=:tenant_id AND id=:workflow_run_id
                    """
                ),
                {
                    "tenant_id": context.tenant_id,
                    "workflow_run_id": workflow_run_id,
                },
            )
        ).mappings().one_or_none()
        if workflow is None:
            raise KeyError(workflow_run_id)
        await require_project_permission(
            connection,
            context=context,
            project_id=workflow["project_id"],
            permission=Permission.VIEW_PROJECT,
        )
        current_sequence = int(workflow["last_event_sequence"])
        if after_sequence > current_sequence:
            raise ValueError(
                "after_sequence cannot be newer than the workflow event log"
            )
        earliest = await connection.scalar(
            text(
                """
                SELECT min(sequence) FROM task_events
                WHERE workflow_run_id=:workflow_run_id
                """
            ),
            {"workflow_run_id": workflow_run_id},
        )
        earliest_sequence = int(earliest or (current_sequence + 1))
        if after_sequence < earliest_sequence - 1:
            raise CursorExpired(earliest_sequence, current_sequence)
        page = {
            "workflow_run_id": workflow_run_id, "workflow_status": workflow["status"],
            "after_sequence": after_sequence, "earliest_sequence": earliest_sequence,
            "current_sequence": current_sequence,
        }
        if after_sequence == current_sequence:
            return {**page, "events": [], "next_cursor": after_sequence, "has_more": False}
        rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, workflow_run_id, sequence, event_type,
                           payload, occurred_at
                    FROM task_events
                    WHERE workflow_run_id=:workflow_run_id
                      AND sequence>:after_sequence
                    ORDER BY sequence
                    LIMIT :limit
                    """
                ),
                {
                    "workflow_run_id": workflow_run_id,
                    "after_sequence": after_sequence,
                    "limit": limit,
                },
            )
        ).mappings().all()
        step_rows = [
            dict(row)
            for row in (
                await connection.execute(
                    text(
                        "SELECT id, step_key, kind FROM step_runs "
                        "WHERE workflow_run_id=:workflow_run_id"
                    ),
                    {"workflow_run_id": workflow_run_id},
                )
            ).mappings().all()
        ]
        attempt_rows = [
            dict(row)
            for row in (
                await connection.execute(
                    text(
                        "SELECT id, step_run_id, attempt_number "
                        "FROM execution_attempts "
                        "WHERE workflow_run_id=:workflow_run_id"
                    ),
                    {"workflow_run_id": workflow_run_id},
                )
            ).mappings().all()
        ]
    events = project_task_events(
        [dict(row) for row in rows],
        step_rows=step_rows,
        attempt_rows=attempt_rows,
    )
    next_cursor = int(events[-1]["sequence"]) if events else after_sequence
    return {
        **page, "events": events, "next_cursor": next_cursor,
        "has_more": next_cursor < current_sequence,
    }


async def get_change_set_detail(
    context: PrincipalContext,
    change_set_id: UUID,
) -> dict[str, Any]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        row = (
            await connection.execute(
                text(
                    """
                    SELECT c.*, b.name AS branch_name,
                           b.head_revision_id, d.state_version AS head_state_version,
                           base.revision_number AS base_revision_number,
                           base.content_hash AS base_content_hash,
                           base.manifest AS base_manifest,
                           candidate.revision_number AS candidate_revision_number,
                           candidate.content_hash AS candidate_content_hash,
                           candidate.manifest AS candidate_manifest,
                           w.status AS workflow_status
                    FROM change_sets c
                    JOIN project_branches b ON b.id=c.branch_id
                    JOIN cloud_documents d ON d.id=b.id
                    JOIN project_revisions base ON base.id=c.base_revision_id
                    JOIN project_revisions candidate
                      ON candidate.id=c.candidate_revision_id
                    LEFT JOIN workflow_runs w ON w.id=c.source_workflow_run_id
                    WHERE c.tenant_id=:tenant_id AND c.id=:change_set_id
                    """
                ),
                {
                    "tenant_id": context.tenant_id,
                    "change_set_id": change_set_id,
                },
            )
        ).mappings().one_or_none()
        if row is None:
            raise KeyError(change_set_id)
        await require_project_permission(
            connection,
            context=context,
            project_id=row["project_id"],
            permission=Permission.VIEW_PROJECT,
        )
        artifact_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, revision_id, artifact_kind, filename,
                           content_type, size_bytes, sha256, object_key,
                           created_at
                    FROM artifacts a
                    WHERE revision_id IN (
                        :base_revision_id, :candidate_revision_id
                    )
                      AND NOT EXISTS(SELECT 1 FROM workflow_runs w WHERE w.id=a.workflow_run_id AND w.kind='mcad.scene')
                    ORDER BY revision_id, created_at, filename
                    """
                ),
                {
                    "base_revision_id": row["base_revision_id"],
                    "candidate_revision_id": row["candidate_revision_id"],
                },
            )
        ).mappings().all()
        from app.domain.projects import role_allows
        role = await connection.scalar(text("SELECT role FROM project_memberships WHERE project_id=:project AND principal_id=:principal"),
            {"project": row["project_id"], "principal": context.principal_id})
        permissions = {name: bool(role and role_allows(role, permission)) for name, permission in {
            "can_review": Permission.REVIEW_CHANGE, "can_commit": Permission.COMMIT_VERSION,
            "can_rollback": Permission.ROLLBACK_VERSION, "can_export": Permission.EXPORT_ARTIFACT}.items()}
        merge = (await connection.execute(text("""SELECT m.source_document_id, m.source_revision_id,
            m.source_state_version, d.head_revision_id AS source_head_revision_id,
            d.state_version AS source_head_state_version FROM document_merges m
            JOIN cloud_documents d ON d.id=m.source_document_id WHERE m.workflow_run_id=:workflow"""),
            {"workflow": row["source_workflow_run_id"]})).mappings().one_or_none()
        audit_rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, actor_principal_id, action, payload, occurred_at
                    FROM audit_records
                    WHERE target_type='change_set' AND target_id=:target_id
                    ORDER BY occurred_at, id
                    """
                ),
                {"target_id": str(change_set_id)},
            )
        ).mappings().all()
        agent_event_rows = []
        agent_step_rows = []
        agent_attempt_rows = []
        if row["source_workflow_run_id"]:
            agent_event_rows = (
                await connection.execute(
                    text(
                        """
                        SELECT id, workflow_run_id, sequence, event_type,
                               payload, occurred_at
                        FROM task_events
                        WHERE workflow_run_id=:workflow_run_id
                          AND (
                            event_type LIKE 'agent.%'
                            OR event_type IN (
                              'step.created', 'step.state_changed',
                              'attempt.created', 'attempt.started',
                              'attempt.completed', 'attempt.state_changed',
                              'change_set.evidence_updated',
                              'change_set.accepted',
                              'change_set.committed',
                              'change_set.changes_requested',
                              'change_set.rejected',
                              'change_set.rolled_back'
                            )
                          )
                        ORDER BY sequence
                        """
                    ),
                    {"workflow_run_id": row["source_workflow_run_id"]},
                )
            ).mappings().all()
            agent_step_rows = (
                await connection.execute(
                    text(
                        "SELECT id, step_key, kind FROM step_runs "
                        "WHERE workflow_run_id=:workflow_run_id"
                    ),
                    {"workflow_run_id": row["source_workflow_run_id"]},
                )
            ).mappings().all()
            agent_attempt_rows = (
                await connection.execute(
                    text(
                        "SELECT id, step_run_id, attempt_number "
                        "FROM execution_attempts "
                        "WHERE workflow_run_id=:workflow_run_id"
                    ),
                    {"workflow_run_id": row["source_workflow_run_id"]},
                )
            ).mappings().all()
    parameter_changes = await _change_set_parameter_changes(
        [dict(artifact) for artifact in artifact_rows],
        base_revision_id=row["base_revision_id"],
        candidate_revision_id=row["candidate_revision_id"],
    )
    artifacts = []
    for artifact in artifact_rows:
        public_artifact = {
            key: value
            for key, value in dict(artifact).items()
            if key != "object_key"
        }
        public_artifact["download_url"] = f"/api/documents/{row['branch_id']}/artifacts/{artifact['id']}"
        artifacts.append(public_artifact)
    public_fields = (
        "id",
        "project_id",
        "branch_id",
        "branch_name",
        "head_revision_id",
        "base_revision_id",
        "base_state_version",
        "head_revision_id",
        "head_state_version",
        "base_revision_number",
        "base_content_hash",
        "base_manifest",
        "candidate_revision_id",
        "candidate_revision_number",
        "candidate_content_hash",
        "candidate_manifest",
        "source_workflow_run_id",
        "objective",
        "change_summary",
        "validation_summary",
        "risk_summary",
        "status",
        "workflow_status",
        "created_at",
        "updated_at",
        "reviewed_at",
        "review_note",
        "accepted_at",
        "committed_at",
        "rolled_back_at",
    )
    item = {field: row[field] for field in public_fields}
    item.update(permissions)
    item["merge_source"] = dict(merge) if merge else None
    item["base_is_current"] = (row["base_state_version"] is not None
        and row["base_revision_id"] == row["head_revision_id"]
        and row["base_state_version"] == row["head_state_version"]
        and (not merge or (merge["source_revision_id"] == merge["source_head_revision_id"]
                          and merge["source_state_version"] == merge["source_head_state_version"])))
    item["can_rollback"] = permissions["can_rollback"] and row["status"] == "committed" and row["head_revision_id"] == row["candidate_revision_id"]
    item["change_summary"] = dict(item["change_summary"] or {})
    item["change_summary"]["parameter_changes"] = parameter_changes
    item["base_artifacts"] = [
        artifact
        for artifact in artifacts
        if artifact["revision_id"] == row["base_revision_id"]
    ]
    item["candidate_artifacts"] = [
        artifact
        for artifact in artifacts
        if artifact["revision_id"] == row["candidate_revision_id"]
    ]
    # Compatibility alias for clients that only need the candidate outputs.
    item["artifacts"] = item["candidate_artifacts"]
    item["audit_log"] = [dict(audit) for audit in audit_rows]
    item["agent_events"] = project_task_events(
        [dict(event) for event in agent_event_rows],
        step_rows=[dict(step) for step in agent_step_rows],
        attempt_rows=[dict(attempt) for attempt in agent_attempt_rows],
    )
    return item


async def change_set_workflow_id(
    context: PrincipalContext,
    change_set_id: UUID,
    *,
    permission: Permission = Permission.REVIEW_CHANGE,
) -> UUID | None:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        row = (
            await connection.execute(
                text(
                    """
                    SELECT c.project_id, c.source_workflow_run_id
                    FROM change_sets c
                    WHERE c.tenant_id=:tenant_id AND c.id=:change_set_id
                    """
                ),
                {
                    "tenant_id": context.tenant_id,
                    "change_set_id": change_set_id,
                },
            )
        ).mappings().one_or_none()
        if row is None:
            raise KeyError(change_set_id)
        await require_project_permission(
            connection,
            context=context,
            project_id=row["project_id"],
            permission=permission,
        )
        # The source identity remains valid after the Temporal history closes.
        # Callers decide separately whether the workflow can receive a signal.
        return row["source_workflow_run_id"]


async def list_project_branches(
    context: PrincipalContext,
    project_id: UUID,
) -> list[dict[str, Any]]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        await require_project_permission(
            connection,
            context=context,
            project_id=project_id,
            permission=Permission.VIEW_PROJECT,
        )
        rows = (
            await connection.execute(
                text(
                    """
                    SELECT b.id, b.project_id, b.name, b.head_revision_id,
                           b.next_revision_number, b.created_at, b.updated_at,
                           r.revision_number AS head_revision_number
                    FROM project_branches b
                    LEFT JOIN project_revisions r ON r.id=b.head_revision_id
                    WHERE b.project_id=:project_id
                    ORDER BY b.updated_at DESC, b.name
                    """
                ),
                {"project_id": project_id},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def list_branch_revisions(
    context: PrincipalContext,
    project_id: UUID,
    branch_id: UUID,
) -> list[dict[str, Any]]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        await require_project_permission(
            connection,
            context=context,
            project_id=project_id,
            permission=Permission.VIEW_PROJECT,
        )
        branch_exists = await connection.scalar(
            text(
                """
                SELECT 1 FROM project_branches
                WHERE project_id=:project_id AND id=:branch_id
                """
            ),
            {"project_id": project_id, "branch_id": branch_id},
        )
        if branch_exists is None:
            raise KeyError(branch_id)
        rows = (
            await connection.execute(
                text(
                    """
                    SELECT id, project_id, branch_id, parent_revision_id,
                           revision_number, kind, content_hash,
                           source_workflow_run_id, created_by_principal_id,
                           created_at
                    FROM project_revisions
                    WHERE project_id=:project_id AND branch_id=:branch_id
                    ORDER BY revision_number DESC
                    """
                ),
                {"project_id": project_id, "branch_id": branch_id},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def get_revision_detail(
    context: PrincipalContext,
    project_id: UUID,
    revision_id: UUID,
) -> dict[str, Any]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        await require_project_permission(
            connection,
            context=context,
            project_id=project_id,
            permission=Permission.VIEW_PROJECT,
        )
        revision = (
            await connection.execute(
                text(
                    """
                    SELECT id, project_id, branch_id, parent_revision_id,
                           revision_number, kind, content_hash, manifest,
                           source_workflow_run_id, created_by_principal_id,
                           created_at
                    FROM project_revisions
                    WHERE project_id=:project_id AND id=:revision_id
                    """
                ),
                {"project_id": project_id, "revision_id": revision_id},
            )
        ).mappings().one_or_none()
        if revision is None:
            raise KeyError(revision_id)
        artifacts = (
            await connection.execute(
                text(
                    """
                    SELECT id, artifact_kind, filename, content_type, size_bytes,
                           sha256, object_key, runtime_metadata, created_at
                    FROM artifacts a
                    WHERE project_id=:project_id AND revision_id=:revision_id
                      AND NOT EXISTS(SELECT 1 FROM workflow_runs w WHERE w.id=a.workflow_run_id AND w.kind='mcad.scene')
                    ORDER BY created_at, filename
                    """
                ),
                {"project_id": project_id, "revision_id": revision_id},
            )
        ).mappings().all()
    result = dict(revision)
    state_rows = [
        dict(row) for row in artifacts if row["artifact_kind"] == "state"
    ]
    result["parameters"] = []
    result["parameter_state_sha256"] = None
    if state_rows:
        state, state_sha256 = await read_verified_state_artifact(state_rows)
        result["parameters"] = [
            parameter.model_dump(mode="json")
            for parameter in project_state_parameters(state)
        ]
        result["parameter_state_sha256"] = state_sha256
    result["artifacts"] = []
    for artifact in artifacts:
        public_artifact = {
            key: value
            for key, value in dict(artifact).items()
            if key != "object_key"
        }
        public_artifact["download_url"] = f"/api/documents/{revision['branch_id']}/artifacts/{artifact['id']}"
        result["artifacts"].append(public_artifact)
    bom_manifest = dict(result.get("manifest") or {}).get("bom")
    if not isinstance(bom_manifest, dict):
        bom_projection = {
            "status": "missing",
            "revision_id": revision_id,
            "evidence_id": None,
            "json_download_url": None,
            "csv_download_url": None,
            "error": None,
        }
    else:
        by_kind = {
            str(item["artifact_kind"]): item for item in result["artifacts"]
        }
        succeeded = bom_manifest.get("status") == "succeeded"
        bom_projection = {
            "status": str(bom_manifest.get("status") or "missing"),
            "revision_id": revision_id,
            "evidence_id": bom_manifest.get("evidence_id"),
            "json_download_url": (
                by_kind.get("bom_json", {}).get("download_url")
                if succeeded
                else None
            ),
            "csv_download_url": (
                by_kind.get("bom_csv", {}).get("download_url")
                if succeeded
                else None
            ),
            "error": None,
        }
    result["bom"] = bom_projection
    return result


async def get_revision_bom(
    context: PrincipalContext,
    project_id: UUID,
    revision_id: UUID,
) -> dict[str, Any]:
    async with tenant_transaction(
        context.tenant_id,
        context.principal_id,
    ) as connection:
        await require_project_permission(
            connection,
            context=context,
            project_id=project_id,
            permission=Permission.VIEW_PROJECT,
        )
        revision = (
            await connection.execute(
                text(
                    """
                    SELECT manifest FROM project_revisions
                    WHERE tenant_id=:tenant_id AND project_id=:project_id
                      AND id=:revision_id
                    """
                ),
                {
                    "tenant_id": context.tenant_id,
                    "project_id": project_id,
                    "revision_id": revision_id,
                },
            )
        ).mappings().one_or_none()
        if revision is None:
            raise KeyError(revision_id)
        bom = dict(revision["manifest"] or {}).get("bom")
        if not isinstance(bom, dict):
            raise BOMReadError(
                "bom_not_found",
                "revision has no persisted BOM evidence",
                status_code=404,
            )
        if bom.get("status") == "not_applicable":
            raise BOMReadError(
                "bom_not_applicable",
                "BOM is not applicable to this revision",
                status_code=409,
            )
        rows = [
            dict(row)
            for row in (
                await connection.execute(
                    text(
                        """
                        SELECT object_key, size_bytes, sha256
                        FROM artifacts
                        WHERE tenant_id=:tenant_id AND project_id=:project_id
                          AND revision_id=:revision_id
                          AND artifact_kind='bom_json'
                        ORDER BY created_at, id
                        """
                    ),
                    {
                        "tenant_id": context.tenant_id,
                        "project_id": project_id,
                        "revision_id": revision_id,
                    },
                )
            ).mappings().all()
        ]
    if len(rows) != 1:
        raise BOMReadError(
            "bom_artifact_ambiguous" if rows else "bom_not_found",
            "revision BOM artifact is missing or ambiguous",
            status_code=409 if rows else 404,
        )
    artifact = rows[0]
    try:
        payload = await get_object(str(artifact["object_key"]))
        if (
            len(payload) != int(artifact["size_bytes"])
            or hashlib.sha256(payload).hexdigest() != str(artifact["sha256"])
        ):
            raise ValueError("integrity mismatch")
        document = FreeCADBOMDocumentV1.model_validate(json.loads(payload))
    except Exception as exc:
        raise BOMReadError(
            "bom_artifact_integrity_failed",
            "persisted BOM artifact failed integrity verification",
            status_code=503,
        ) from exc
    return document.model_dump(mode="json")
