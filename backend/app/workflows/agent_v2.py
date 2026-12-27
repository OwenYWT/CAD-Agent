"""Version-isolated Temporal definition for the fused durable Agent flow."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid5

from temporalio import workflow
from app.workflows.document_queue import wait_for_document, release_document
from app.workflows.recorded_decisions import should_record_failure
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError, is_cancelled_exception
from temporalio.workflow import ActivityCancellationType
from app.workflows.model_job import ModelJobWorkflow
from app.workflows.model_job_policy import MODEL_OPERATIONS
from app.contracts.model_operations import CAD_OPERATIONS
from app.contracts.geometry_request import is_whole_world_scope
from app.contracts.machined_feature_values import principal_axis
from app.workflows.native_repair import NativeRepairBudget, RepairStopped
from app.workflows.work_accounting import WorkAccounting, WorkBudgetPolicy

from app.geometry_ir.planner import build_geometry_plan, summarize_geometry_plan
from app.topology.step_resolver import resolve_step_topology
from app.validation.durable_geometry import DurableGeometryReport
from app.validation.gate_policy import gate_blocks, geometry_preview_allowed
from app.validation.feature_evidence import (
    build_feature_evidence,
    build_feature_repair_context,
    failed_measurement_signature,
    summarize_feature_evidence,
)
from app.validation.verification.evaluator import (
    build_verification_targets,
    evaluate_verification_targets,
    summarize_verification_evidence,
    summarize_verification_targets,
)


_CONTROL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    maximum_attempts=3,
)


def _expected_geometry_dimensions(requirements: dict[str, Any], acceptance: dict | None = None) -> dict[str, float]:
    """Collect geometry dimensions for both generation and semantic edits.

    Generated plans store dimensions under ``dimensions`` while modification
    plans store changed semantic dimensions under ``target_params``.  Keeping
    this normalization at the workflow boundary prevents modification tasks
    from entering the geometry gate with an empty expected-dimension set.
    Provider-specific identifiers such as ``Pad.Length`` are deliberately not
    promoted to overall dimensions here.
    """
    result: dict[str, float] = {}
    if acceptance and acceptance.get('schema_version') == 'engineering-acceptance.v2':
        # The preview's axis-aligned bounds can only corroborate whole-world extents.
        # Intrinsic, local, ranged and toleranced dimensions have their own BRep checks.
        for check in acceptance['checks']:
            scope, comparison = check['scope'], check['comparison']
            if (check['kind'] != 'overall_dimension' or not check.get('required', True)
                    or not is_whole_world_scope(scope) or not scope.get('axis')
                    or comparison['op'] != 'eq' or comparison['unit'] != 'mm' or comparison['value'] <= 0
                    or comparison.get('tolerance_minus') or comparison.get('tolerance_plus')):
                continue
            try:
                index = principal_axis(scope['axis'])
            except ValueError:  # An oblique extent cannot be read from an axis-aligned box.
                continue
            result['xyz'[index]] = comparison['value']
        return result
    current = requirements.get('modification_plan') or requirements
    state = (current.get('design_brief') or {}).get('design_state') or current.get('design_state')
    if state:
        return dict(state['drawing_dimensions'])
    for key, value in dict(requirements.get("dimensions") or {}).items():
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric > 0:
            result[str(key)] = numeric
    semantic_aliases = {
        "length": "length",
        "width": "width",
        "height": "height",
        "thickness": "thickness",
    }
    for key, value in dict(requirements.get("target_params") or {}).items():
        normalized = str(key).strip().lower()
        semantic = semantic_aliases.get(normalized)
        if semantic is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric > 0:
            result[semantic] = numeric
    return result


def required_gate_blocks(mode: str, outcome: str) -> bool:
    """One policy rule shared by visual and DFM workflow gates."""
    if mode not in {"required", "advisory"}:
        raise ValueError(f"unsupported active gate mode: {mode}")
    return gate_blocks("dfm", mode, outcome, stage="workflow")


@workflow.defn(name="McadAgentWorkflowV2")
class McadAgentWorkflowV2:
    """Persist planning first and block execution at an explicit gate."""

    def __init__(self) -> None:
        self._confirmation: dict[str, Any] | None = None
        self._question_id: str | None = None
        self._plan_hash: str | None = None
        self._cancel_reason: str | None = None
        self._phase = "pending"
        self._plan: dict[str, Any] | None = None
        self._candidate_build_id: str | None = None
        self._validation_repair_v2 = False
        self._preserve_advisory_visual = False
        self._program_visual_repair = False
        self._scoped_geometry_targets = False
        self._geometry_preview = False
        self._advisory_dfm_recovery_v1 = False
        self._provider_streaming_v1 = False
        self._model_jobs_v1 = False
        self._native_repair_budget = None
        self._profile_constraint_handoff_v1 = False
        self._geometry_progress = False
        self._review_workspace = False
        self._measurement_repair_policy = False
        self._measurement_diagnostics = False
        self._paired_measurements = True
        self._repair_accounting_v2 = False
        self._work_accounting = None
        self._solid_count_policy = None
        self._gate_native_recovery = False

    def _accounting(self) -> WorkAccounting:
        if self._work_accounting is None:
            self._work_accounting = WorkAccounting(WorkBudgetPolicy())
        return self._work_accounting

    def _stage_used(self, scope: str, stage: str, legacy: int) -> int:
        return self._accounting().used(scope, stage) if self._repair_accounting_v2 else legacy

    def _reserve_repair(self, key: str, scope: str, stage: str) -> dict:
        if not self._repair_accounting_v2:
            return {}
        sequence = self._accounting().reserve_repair(key, scope, stage)
        return {'repair_sequence': sequence, 'repair_stage': stage,
                'work_accounting': self._accounting().snapshot()}

    @workflow.signal(name="confirmation")
    async def confirmation(self, decision: dict[str, Any]) -> None:
        if decision.get('plan_hash') and decision['plan_hash'] != self._plan_hash:
            return
        if decision.get('question_id') != self._question_id:
            return
        if self._question_id and decision.get('accepted') and not str(decision.get('note') or '').strip():
            return
        if self._confirmation is None:
            self._confirmation = {
                "accepted": bool(decision.get("accepted")),
                "note": str(decision.get("note") or "")[:4000],
            }

    @workflow.signal(name="cancel_requested")
    async def cancel_requested(self, reason: str) -> None:
        if self._cancel_reason is None:
            self._cancel_reason = str(reason or "cancelled")[:4000]

    @workflow.query(name="phase")
    def phase(self) -> str:
        return self._phase

    @workflow.query(name="agent_plan")
    def agent_plan(self) -> dict[str, Any] | None:
        return self._plan

    async def _activity(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        suffix: str,
        execution: bool = False,
    ) -> dict[str, Any]:
        if self._repair_accounting_v2 and (name in MODEL_OPERATIONS or name in CAD_OPERATIONS
                or name == 'agent_v2.execute_model'):
            accounting = self._accounting()
            accounting.reserve_work(name + ':' + suffix)
            payload = {**payload, 'work_budget_policy': accounting.policy.model_dump(mode='json'),
                       'work_accounting': accounting.snapshot()}
        if self._model_jobs_v1 and name in MODEL_OPERATIONS:
            return await self._model_job(name,payload,suffix)
        if getattr(self, "_cad_jobs_v1", False) and name in CAD_OPERATIONS:
            return await self._model_job(name,payload,suffix)
        timeout_seconds = int(payload.get("timeout_seconds") or 120)
        provider_operation = self._provider_streaming_v1 and name in {
            "agent_v2.generate_operations", "agent_v2.repair_operations"
        }
        activity_task = asyncio.create_task(
            workflow.execute_activity(
                name,
                payload,
                activity_id=f"{payload['workflow_run_id']}:{suffix}",
                start_to_close_timeout=(
                    timedelta(seconds=timeout_seconds + 120)
                    if execution
                    else timedelta(minutes=20) if provider_operation else timedelta(minutes=5)
                ),
                heartbeat_timeout=(timedelta(seconds=15) if execution or provider_operation else None),
                retry_policy=_CONTROL_RETRY,
                cancellation_type=(
                    ActivityCancellationType.TRY_CANCEL if provider_operation
                    else ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
                ),
                result_type=dict,
            )
        )
        if not execution and not provider_operation:
            return await activity_task
        cancel_wait = asyncio.create_task(
            workflow.wait_condition(lambda: self._cancel_reason is not None)
        )
        done, _ = await workflow.wait(
            {activity_task, cancel_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_wait in done and not activity_task.done():
            activity_task.cancel()
            try:
                await activity_task
            except (asyncio.CancelledError, Exception):
                pass
            raise asyncio.CancelledError
        cancel_wait.cancel()
        try:
            await cancel_wait
        except asyncio.CancelledError:
            pass
        result = await activity_task
        if self._cancel_reason is not None:
            raise asyncio.CancelledError
        return result

    async def _model_job(self, name: str, payload: dict, suffix: str) -> dict:
        if self._cancel_reason is not None:
            raise asyncio.CancelledError
        request = {'job_id':str(uuid5(UUID(payload['workflow_run_id']),suffix)),
                   'operation':name,'payload':payload}
        child = await workflow.start_child_workflow(ModelJobWorkflow.run,request,
            id=f"{payload['workflow_run_id']}:model:{suffix}",
            parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL)
        await workflow.wait_condition(lambda: child.done() or self._cancel_reason is not None)
        if self._cancel_reason is not None:
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)
            raise asyncio.CancelledError
        return await child

    async def _record_cancel(self, request: dict[str, Any]) -> dict[str, Any]:
        self._phase = "cancelling"
        if self._candidate_build_id is not None:
            await self._activity(
                "agent_v2.terminate_candidate",
                {
                    **request,
                    "candidate_build_id": self._candidate_build_id,
                    "target_status": "cancelled",
                },
                suffix="cancel-candidate",
            )
        result = await self._activity(
            "mcad.record_cancel",
            {
                **request,
                "reason": self._cancel_reason or "用户取消",
            },
            suffix="record-cancel",
        )
        self._phase = "cancelled"
        return result

    @staticmethod
    def _root_application_error(exc: Exception) -> ApplicationError | None:
        # Child workflows wrap activity failures in another FailureError.
        # Keep walking the explicit Temporal cause chain; do not infer a cause
        # from logs or from the last failed modeling attempt.
        current = exc
        root = None
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, ApplicationError):
                # These terminal decisions retain the native error as their
                # cause, but own the reason the workflow stopped repairing.
                if current.type in {'agent_freecad_repair_budget_exhausted', 'agent_freecad_repair_no_progress',
                                    'agent_work_budget_exhausted'}:
                    return current
                root = current
            current = getattr(current, "cause", None)
        return root

    @staticmethod
    def _execution_failure(exc: Exception) -> dict[str, Any] | None:
        application_error = McadAgentWorkflowV2._root_application_error(exc)
        if application_error is None:
            return None
        detail = next(
            (
                item
                for item in application_error.details
                if isinstance(item, dict)
            ),
            {},
        )
        return {
            "execution_attempt_id": detail.get("execution_attempt_id"),
            "category": str(detail.get("category") or "internal"),
            "error_code": str(
                detail.get("error_code")
                or application_error.type
                or "agent_model_execution_failed"
            ),
            "error_message": str(
                detail.get("error_message") or application_error
            )[:4000],
            "runtime_error_type": detail.get("runtime_error_type"),
            "operation_id": detail.get("operation_id"),
            "action": detail.get("action"),
            "details": detail.get("details") or {},
            "evidence": detail.get("evidence") or {},
        }

    @staticmethod
    def _design_repair_context(plan: dict[str, Any]) -> str:
        brief = plan["design_brief"]
        if state := brief.get("design_state"):
            return "Active requirements " + json.dumps([
                {k: v for k, v in row.items() if k not in {"quote", "source_id"}} for row in state["active"]
            ], ensure_ascii=False)
        objective = (brief.get("acceptance") or {}).get("objective") or plan["objective"]
        if brief.get("confirmed_inputs"):
            objective += "\n用户补充（仅明确修订的部分优先）: " + json.dumps(brief["confirmed_inputs"], ensure_ascii=False)
        dimensions = [
            f"{item['name']}={item['value']} {item.get('unit') or 'mm'}"
            for item in brief.get("critical_dimensions") or ()
            if item.get("value") is not None
        ]
        geometry_summary = summarize_geometry_plan(plan)
        verification_targets = build_verification_targets(plan)
        return (
            f"Design objective: {objective}. "
            f"Required dimensions: {', '.join(dimensions) or 'not specified'}."
            + " Preserve every requested feature, count, position and depth. "
            + "Acceptance criteria: " + json.dumps(plan["design_brief"].get("acceptance_criteria", []), ensure_ascii=False)
            + f" Geometry IR: {geometry_summary}."
            + f" Verification targets: {', '.join(target.target_id for target in verification_targets) or 'none'}."
        )

    async def _model_step(
        self,
        *,
        request: dict[str, Any],
        plan: dict[str, Any],
        candidate_build_id: str,
        step: dict[str, Any],
        step_index: int,
        plan_step_index: int,
        requirements: dict[str, Any],
        previous_source: str | None = None,
        predecessor_source_id: str | None = None,
        input_source_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        generated = await self._activity(
            "agent_v2.generate_source",
            {
                **request,
                "candidate_build_id": candidate_build_id,
                "plan": plan,
                "step": step,
                "step_index": step_index,
                "plan_step_index": plan_step_index,
                "requirements": requirements,
                "previous_source": previous_source,
                "predecessor_source_id": predecessor_source_id,
                "input_source_ids": list(input_source_ids),
            },
            suffix=f"generate-source-{step['step_key']}",
        )
        run_step_key = str(step["step_key"])
        run_step_kind = "agent_model"
        run_step_index = step_index
        repair_count = 0
        seen_signatures: list[str] = []
        while True:
            try:
                executed = await self._activity(
                    "agent_v2.execute_model",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "plan": plan,
                        "step": step,
                        "step_index": run_step_index,
                        "run_step_key": run_step_key,
                        "run_step_kind": run_step_kind,
                        "source_id": generated["source_id"],
                        "source_hash": generated["source_hash"],
                        "source_code": generated["source_code"],
                        "mode": generated["mode"],
                        "timeout_seconds": 120,
                    },
                    suffix=(
                        f"execute-model-{step['step_key']}"
                        if repair_count == 0
                        else f"execute-repair-{step['step_key']}-{repair_count:02d}"
                    ),
                    execution=True,
                )
                break
            except Exception as exc:
                failure = self._execution_failure(exc)
                if failure is None or failure["category"] not in {
                    "user_code",
                    "cad_kernel",
                    "validation",
                }:
                    raise
                if repair_count >= 2:
                    raise
                if generated["mode"] == "2d":
                    failure["mode"] = "2d"
                failure["error_message"] = (
                    f"{failure['error_message']}\n"
                    f"{self._design_repair_context(plan)}"
                )
                if getattr(self, "_engineering_acceptance_v1", False):
                    failure["engineering_acceptance"] = (plan.get("design_brief") or {}).get("acceptance")
                    if plan["design_brief"].get("design_state"):
                        failure["active_context"] = self._design_repair_context(plan)
                repair_index = repair_count + 1
                repair_step_index = 10_000 + plan_step_index * 10 + repair_index
                repaired = await self._activity(
                    "agent_v2.repair_source",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "source_id": generated["source_id"],
                        "source_hash": generated["source_hash"],
                        "failure": failure,
                        "repair_index": repair_index,
                        **self._reserve_repair(f"source:{step['step_key']}:{repair_index}", step['step_key'], 'native'),
                        "original_step_key": step["step_key"],
                        "step_index": repair_step_index,
                        "seen_signatures": seen_signatures,
                    },
                    suffix=f"repair-source-{step['step_key']}-{repair_index:02d}",
                )
                seen_signatures.append(str(repaired["signature"]))
                generated = {**generated, **repaired}
                run_step_key = str(repaired["repair_step_key"])
                run_step_kind = "agent_repair"
                run_step_index = repair_step_index
                repair_count = repair_index
        return {
            "step": step,
            "generated": generated,
            "executed": executed,
            "repair_count": repair_count,
            "seen_signatures": seen_signatures,
            "mode": generated["mode"],
        }

    async def _freecad_model_step(
        self,
        *,
        request: dict[str, Any],
        plan: dict[str, Any],
        candidate_build_id: str,
        step: dict[str, Any],
        step_index: int,
        requirements: dict[str, Any],
        base_state: dict[str, Any] | None,
        turn_index: int | None = None,
    ) -> dict[str, Any]:
        generation_step = ({**step, "step_key": f"tool-{turn_index}-{step['step_key'][:80]}"}
                           if turn_index is not None else step)
        generated = await self._activity(
            "agent_v2.generate_operations",
            {
                **request,
                "candidate_build_id": candidate_build_id,
                "plan": plan,
                "step": generation_step,
                "step_index": step_index,
                "requirements": requirements,
                "base_state": base_state,
            },
            suffix=f"generate-operations-{generation_step['step_key']}",
        )
        if request.get("native_feedback_v1") and generated.get("generator_kind") == "freecad-parameter-probe.v1":
            if request.get("probe_feedback"):
                raise ApplicationError("Repeated parameter trial on the same checkpoint",
                                       type="freecad_probe_repeated", non_retryable=True)
            key = generation_step["step_key"]
            observed = await self._activity(
                "agent_v2.probe_freecad",
                {**request, "candidate_build_id": candidate_build_id, "step": generation_step,
                 "step_index": step_index, "run_step_kind": "agent_freecad_operations",
                 "source_id": generated["source_id"], "source_hash": generated["source_hash"],
                 "timeout_seconds": 90},
                suffix=f"probe-{key}", execution=True,
            )
            # Older histories contain an inline observation. Replay its recorded
            # shape while new executions pass only the durable receipt.
            return {"probe_feedback": observed["receipt"] if "receipt" in observed else observed["observation"]}
        if "probe_feedback" in request:
            request = {k: v for k, v in request.items() if k != "probe_feedback"}
        return await self._execute_freecad_operations(
            request=request, plan=plan, candidate_build_id=candidate_build_id, step=step,
            generated=generated, base_state=base_state, run_step_key=generation_step['step_key'],
            step_index=step_index, repair_count=0, seen_signatures=[],
            suffix=f"execute-freecad-{generation_step['step_key']}", timeout=180,
        )

    async def _execute_freecad_operations(
        self, *, request, plan, candidate_build_id, step, generated, base_state, run_step_key,
        step_index, repair_count, seen_signatures, suffix, timeout, execution_context=None,
    ):
        # Local native attempts have their own limit. repair_count is the audit sequence
        # across native repairs and validation gates and must never be reset.
        original_step_key = run_step_key
        initial_count = repair_count
        profile_repair_count = 0
        cut_operation_repairs = {}
        retained_fields = dict(generated.get('retained_cut_fields', {}))
        pending_cut_fields = {}
        run_step_kind = "agent_freecad_repair" if execution_context is not None else "agent_freecad_operations"
        run_step_index = step_index
        while True:
            try:
                executed = await self._activity(
                    "agent_v2.execute_freecad",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "plan": plan,
                        "step": step,
                        "step_index": run_step_index,
                        "run_step_key": run_step_key,
                        "run_step_kind": run_step_kind,
                        "source_id": generated["source_id"],
                        "source_hash": generated["source_hash"],
                        "source_code": generated["source_code"],
                        "mode": "3d",
                        "timeout_seconds": timeout,
                        **(execution_context or {}),
                    },
                    suffix=(suffix if repair_count == initial_count else
                            f"execute-freecad-repair-{original_step_key}-{repair_count:02d}"),
                    execution=True,
                )
                if request.get('progressive_repair_v1') and self._native_repair_budget is not None:
                    self._native_repair_budget.succeeded()
                if pending_cut_fields:
                    for op in json.loads(generated['source_code'])['operations']:
                        fields = {k: v for k, v in pending_cut_fields.get(op['op_id'], {}).items()
                                  if op['args'].get(k) == v}
                        if fields:
                            retained_fields[op['op_id']] = {**retained_fields.get(op['op_id'], {}), **fields}
                break
            except Exception as exc:
                if request.get("revision_restore") is not None or (request.get('operation_context') or {}).get('native_import'):
                    raise
                failure = self._execution_failure(exc)
                if failure is None or failure["category"] not in {
                    "user_code",
                    "cad_kernel",
                    "validation",
                }:
                    raise
                budget = (int((failure.get('details') or {}).get('constraint_repair_max_attempts', 2))
                    if getattr(self, '_constraint_patches_v1', False) else 2)
                if failure['error_code'] == 'api_execution_failed':
                    budget = (failure.get('details') or {}).get('program_repair_limit', budget)
                profile_failure = (request.get('profile_replanning_v1')
                    and failure['error_code'] == 'profile_geometry_invalid')
                cut_failure = (request.get('scoped_repair_feedback_v1')
                    and failure['error_code'] == 'subtractive_feature_no_effect')
                progressive = request.get('progressive_repair_v1') and (
                    cut_failure or profile_failure or failure['error_code'].startswith('sketch_'))
                target_repair_index = None
                if progressive:
                    if self._native_repair_budget is None:
                        try:
                            policy = json.loads((failure.get('details') or {}).get('native_repair_policy_json') or '{}')
                            self._native_repair_budget = NativeRepairBudget(policy,
                                profile_constraint_handoff=self._profile_constraint_handoff_v1)
                        except (ValueError, TypeError):
                            raise ApplicationError('缺少有效且已保存的原生修复策略。原始错误：' + failure['error_message'],
                                type='agent_freecad_repair_no_progress', non_retryable=True) from exc
                    try:
                        target_repair_index = self._native_repair_budget.reserve(failure)
                    except RepairStopped as stopped:
                        raise ApplicationError(str(stopped), type=stopped.code, non_retryable=True) from exc
                if cut_failure:
                    budget = 2  # Legacy histories retain the original transaction-wide policy.
                if profile_failure:
                    budget = int((failure.get('details') or {}).get('profile_replan_max_attempts', 2))
                if not progressive and (profile_repair_count if profile_failure else repair_count - initial_count) >= budget:
                    raise
                failure["error_message"] = (
                    f"{failure['error_message']}\n"
                    f"{self._design_repair_context(plan)}"
                )
                if retained_fields:
                    failure['retained_cut_fields'] = retained_fields
                repair_index = repair_count + 1
                if getattr(self, "_engineering_acceptance_v1", False):
                    failure["engineering_acceptance"] = (plan.get("design_brief") or {}).get("acceptance")
                    if plan["design_brief"].get("design_state"):
                        failure["active_context"] = self._design_repair_context(plan)
                repair_step_index = 10_000 + repair_index
                repaired = await self._activity(
                    "agent_v2.repair_operations",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "source_id": generated["source_id"],
                        "source_hash": generated["source_hash"],
                        "failure": failure,
                        "repair_index": repair_index,
                        **({'gate_repair_index': repair_index - initial_count} if initial_count else {}),
                        **self._reserve_repair(f"native:{original_step_key}:{repair_index}", step['step_key'], 'native'),
                        "original_step_key": original_step_key,
                        "step_index": repair_step_index,
                        "seen_signatures": seen_signatures,
                        "base_state": base_state,
                        **({'profile_repair_index': profile_repair_count + 1} if profile_failure else {}),
                        **({'cut_operation_repair_index': cut_operation_repairs.get(failure.get('operation_id'), 0) + 1}
                           if cut_failure else {}),
                        **({'target_repair_index': target_repair_index,
                            'native_repair_policy': self._native_repair_budget.policy} if progressive else {}),
                    },
                    suffix=f"repair-operations-{original_step_key}-{repair_index:02d}",
                )
                seen_signatures.append(str(repaired["signature"]))
                if self._gate_native_recovery and cut_failure:
                    # The scoped cut compiler changes only direction or its private sketch frame.
                    # Keep the fields that actually changed, including across activity replays.
                    old = {op['op_id']: op for op in json.loads(generated['source_code'])['operations']}
                    for op in json.loads(repaired['source_code'])['operations']:
                        changed = {key: value for key, value in op['args'].items()
                                   if old[op['op_id']]['args'].get(key) != value}
                        if changed:
                            pending_cut_fields.setdefault(op['op_id'], {}).update(changed)
                generated = {**generated, **repaired}
                run_step_key = str(repaired["repair_step_key"])
                run_step_kind = "agent_freecad_repair"
                run_step_index = repair_step_index
                repair_count = repair_index
                if profile_failure:
                    profile_repair_count += 1
                if cut_failure:
                    key = failure.get('operation_id')
                    cut_operation_repairs[key] = cut_operation_repairs.get(key, 0) + 1
        return {
            "step": step,
            "generated": {**generated, **({'retained_cut_fields': retained_fields} if retained_fields else {})},
            "executed": executed,
            "repair_count": repair_count,
            "seen_signatures": seen_signatures,
            "mode": "3d",
            "base_state": base_state,
            **({"checkpoint_manifest_id": request["checkpoint_manifest_id"]}
               if request.get("checkpoint_manifest_id") else {}),
        }

    async def _freecad_tool_turns(self, **kwargs: Any) -> dict[str, Any]:
        request = {**kwargs.pop("request"), "checkpoint_enabled": True}
        index = 0
        while True:
            if self._repair_accounting_v2:
                self._accounting().reserve_checkpoint(f"{kwargs['step']['step_key']}:{index}")
            self._phase = f"executing:freecad:tool-{index}"
            result = await self._freecad_model_step(**kwargs, request=request, turn_index=index)
            if "probe_feedback" in result:
                # A trial consumes a turn, never a checkpoint or a candidate artifact.
                request = {**request, "probe_feedback": result["probe_feedback"]}
                index += 1
                continue
            mode = json.loads(result["generated"]["source_code"]).get("execution_mode", "final")
            if mode == "final":
                return result
            # Only a succeeded, fenced execution can advance this cursor. The
            # next model job loads its verified state from this accepted manifest.
            request.pop("probe_feedback", None)
            request = {**request, "checkpoint_manifest_id": result["executed"]["staging_manifest_id"]}
            index += 1

    async def _execute_gate_repair(self, *, request, plan, candidate_build_id, modeled, repaired,
                                   step_index, repair_count, run_key, run_kind, suffix, timeout,
                                   freecad, supersedes):
        generated = {**modeled['generated'], **repaired}
        seen = list(modeled.get('seen_signatures') or ())
        if repaired.get('signature'):
            seen.append(repaired['signature'])
        context = self._checkpoint_execution_context(modeled)
        if freecad and self._gate_native_recovery:
            result = await self._execute_freecad_operations(
                request={**request, **context}, plan=plan, candidate_build_id=candidate_build_id,
                step=modeled['step'], generated=generated, base_state=modeled.get('base_state'),
                run_step_key=run_key, step_index=step_index, repair_count=repair_count,
                seen_signatures=seen, suffix=suffix, timeout=timeout,
                execution_context={'supersedes_staging_manifest_id': supersedes})
            return {**modeled, **result}
        executed = await self._activity('agent_v2.execute_freecad' if freecad else 'agent_v2.execute_model', {
            **request, 'candidate_build_id': candidate_build_id, 'plan': plan, 'step': modeled['step'],
            'step_index': step_index, 'run_step_key': run_key, 'run_step_kind': run_kind,
            'source_id': generated['source_id'], 'source_hash': generated['source_hash'],
            'source_code': generated['source_code'], 'mode': modeled['mode'], 'timeout_seconds': timeout,
            'supersedes_staging_manifest_id': supersedes, **context}, suffix=suffix, execution=True)
        return {**modeled, 'generated': generated, 'executed': executed,
                'repair_count': repair_count, 'seen_signatures': seen}

    async def _geometry_gate(
        self,
        *,
        request: dict[str, Any],
        plan: dict[str, Any],
        candidate_build_id: str,
        modeled: dict[str, Any],
        plan_step_index: int,
        expected_dimensions: dict[str, float],
        validation_cycle: int = 0,
    ) -> dict[str, Any]:
        geometry_policy = plan["validation_policy"]["geometry"]
        if geometry_policy["mode"] != "required":
            raise ApplicationError(
                "Durable Agent V2 requires the geometry gate.",
                type="agent_geometry_policy_invalid",
                non_retryable=True,
            )
        step = modeled["step"]
        if (self._scoped_geometry_targets and step['kind'] == 'assembly_part'
                and ((plan.get('design_brief') or {}).get('acceptance') or {}).get('schema_version') == 'engineering-acceptance.v2'):
            # Assembly-wide dimensions belong to the combined artifact.
            expected_dimensions = {}
        generated = dict(modeled["generated"])
        executed = dict(modeled["executed"])
        source_solid_count = None
        if getattr(self, '_native_source_solid_count_v1', False) and (
            (request.get('operation_context') or {}).get('native_import')
            or request.get('structured_modification') and not request['structured_modification'].get('native_edits')
        ):
            source_solid_count = executed.get('source_solid_count')
            if type(source_solid_count) is not int or source_solid_count < 1:
                raise ApplicationError('缺少可验证的原生输入实体数量',type='native_source_geometry_missing',non_retryable=True)
        repair_count = int(modeled.get("repair_count") or 0)
        seen_signatures = list(modeled.get("seen_signatures") or [])
        geometry_budget = int(geometry_policy["repair_budget"])
        failed_readings = set()
        attempted_sources = set()
        validation_index = 0
        while True:
            validation_index += 1
            validation_step_key = (
                f"geometry-{step['step_key']}-{validation_index:02d}"
                if validation_cycle == 0
                else (
                    f"geometry-{step['step_key']}-v{validation_cycle:02d}-"
                    f"{validation_index:02d}"
                )
            )
            geometry = await self._activity(
                "agent_v2.validate_geometry",
                {
                    **request,
                    "candidate_build_id": candidate_build_id,
                    "staging_manifest_id": executed["staging_manifest_id"],
                    "validation_step_key": validation_step_key,
                    "step_index": (
                        20_000
                        + plan_step_index * 100
                        + validation_cycle * 10
                        + validation_index
                    ),
                    "expected_dimensions_mm": expected_dimensions,
                    "dimension_tolerance": 0.05,
                    **({'expected_solid_count': source_solid_count} if source_solid_count is not None else
                       {'expected_solid_count': self._solid_count_policy['steps'][step['step_key']]['expected_solid_count']}
                       if self._solid_count_policy is not None else {"expected_solid_count": 1}
                       if getattr(self, "_final_solid_acceptance_v1", False)
                       and request.get("operation") == "generate"
                       and plan.get("model_kind") != "profile_2d"
                       and step["kind"] != "assembly_combine"
                       and (plan.get("model_kind") != "assembly" or step["kind"] == "assembly_part")
                       else {}),
                    **({"acceptance": plan["design_brief"]["acceptance"]}
                       if getattr(self, "_engineering_acceptance_v1", False)
                       and (plan.get("design_brief") or {}).get("acceptance")
                       and step["kind"] != "assembly_part" else {}),
                    "timeout_seconds": 120,
                },
                suffix=f"validate-{validation_step_key}",
                execution=True,
            )
            geometry_report_payload = dict(geometry["report"])
            geometry_report_payload.pop("runtime_provenance", None)
            geometry_report = DurableGeometryReport.model_validate(
                geometry_report_payload
            )
            geometry_plan = build_geometry_plan(plan)
            verification_targets = build_verification_targets(plan)
            verification_evidence = evaluate_verification_targets(
                verification_targets,
                geometry_report,
                evidence_ref=str(geometry["evidence_id"]),
            )
            topology_resolutions = tuple(
                resolve_step_topology(
                    target,
                    feature_id=target.feature_id,
                    evidence_ref=str(geometry["evidence_id"]),
                    backend_object_id=str(executed["staging_manifest_id"]),
                )
                for target in verification_targets
            )
            feature_result = build_feature_evidence(
                step=step,
                generated=generated,
                executed=executed,
                geometry_report=geometry_report,
                verification_evidence=verification_evidence,
                topology_resolutions=topology_resolutions,
                geometry_plan=geometry_plan,
            )
            geometry = {
                **geometry,
                "report": geometry_report.model_dump(mode="json"),
                "geometry_plan": geometry_plan.model_dump(mode="json"),
                "verification_targets": [
                    item.model_dump(mode="json") for item in verification_targets
                ],
                "verification_evidence": [
                    item.model_dump(mode="json") for item in verification_evidence
                ],
                "topology_resolutions": [
                    item.model_dump(mode="json") for item in topology_resolutions
                ],
                "feature_evidence": feature_result.evidence.model_dump(
                    mode="json"
                ),
            }
            selection_errors = []
            measurement_errors = []
            if getattr(self, '_scoped_repair_feedback_v1', False):
                acceptance = (plan.get('design_brief') or {}).get('acceptance') or {}
                required = {c['check_id'] for c in acceptance.get('checks', []) if c.get('required', True)}
                selection_errors = [row for row in (geometry['report'].get('acceptance') or {}).get('evidence', [])
                    if row['check_id'] in required and row.get('details', {}).get('error_code') == 'acceptance_scope_invalid']
                measurement_errors = [row for row in (geometry['report'].get('acceptance') or {}).get('evidence', [])
                    if row['check_id'] in required and (
                        row.get('details', {}).get('error_code') == 'acceptance_measurement_failed'
                        or self._measurement_repair_policy and row.get('details', {}).get('cad_source_repair_allowed') is False)]
            preview = self._geometry_preview and geometry_preview_allowed(geometry['report'])
            if preview or (geometry["outcome"] == "passed" and not selection_errors and not measurement_errors):
                return {
                    **modeled,
                    "generated": generated,
                    "executed": executed,
                    "geometry": geometry,
                    "repair_count": repair_count,
                    "seen_signatures": seen_signatures,
                }
            measurement_signature = None
            if self._geometry_progress and geometry["outcome"] == "failed" and not (selection_errors or measurement_errors):
                # This loop has one base and one frozen contract. Ignore transient
                # manifest IDs, diagnostic prose and unrelated successful probes.
                evidence = (geometry["report"].get("acceptance") or {}).get("evidence", ())
                readings = tuple(sorted((row["check_id"], tuple(row["measured"])) for row in evidence
                                        if row["outcome"] == "failed" and row.get("measured")))
                # A false predicate can have different underlying measurements.
                if self._review_workspace:
                    measurement_signature = failed_measurement_signature(evidence, legacy=not self._paired_measurements)
                progress = measurement_signature or readings
                if readings and progress in failed_readings:
                    raise ApplicationError("修复后失败项及读数未变，已停止修改模型。请复核验收对象和测量范围。",
                        {"evidence_id": geometry["evidence_id"], "readings": readings,
                         "staging_manifest_id": executed["staging_manifest_id"]},
                        type="agent_acceptance_review_required", non_retryable=True)
                failed_readings.add(progress)
                attempted_sources.add(generated["source_hash"])
            geometry_used = self._stage_used(step['step_key'], 'geometry', repair_count)
            if selection_errors or measurement_errors or geometry["outcome"] != "failed" or geometry_used >= geometry_budget:
                report = geometry.get("report") or {}
                measured_artifacts = [
                    {
                        "format": item.get("format"),
                        "dimensions_mm": item.get("dimensions_mm"),
                        "issues": item.get("issues"),
                    }
                    for item in report.get("artifacts") or ()
                ]
                diagnostic_message = (
                    "Geometry validation failed. Issues: "
                    + ("; ".join(report.get("issues") or ()) or "unspecified")
                    + ". Expected dimensions: "
                    + str(report.get("expected_dimensions_mm") or {})
                    + ". Measured artifacts: "
                    + str(measured_artifacts)
                    + ". Verification evidence: "
                    + summarize_verification_evidence(verification_evidence)
                    + ". Feature evidence: "
                    + summarize_feature_evidence(feature_result.evidence)
                )
                message = diagnostic_message
                failures = []
                if selection_errors:
                    message = ('验收测量对象无法可靠定位；保留冻结要求，不能通过改写模型绕过。'
                               + '；'.join(row['check_id'] + ': ' + '; '.join(row.get('issues', []))
                                          for row in selection_errors))
                elif measurement_errors:
                    message = '独立测量内核未能完成；保留模型和冻结要求，不能通过 CAD 修复绕过。'
                    if self._measurement_diagnostics:
                        failures = [{'check_id': row['check_id'], 'error_code': row['details'].get('error_code')}
                                    for row in measurement_errors]
                        coverage = [r['check_id'] for r in failures
                                    if r['error_code'] == 'acceptance_inventory_incomplete']
                        if coverage:
                            message = ('孔位测量覆盖不完整，无法核实 ' + '、'.join(coverage)
                                       + '。已保留模型和验收条件，请复核测量范围。')
                raise ApplicationError(
                    message,
                    {
                        **({'measurement_failures': failures} if failures else {}),
                        "outcome": geometry["outcome"],
                        "evidence_id": geometry["evidence_id"],
                        "staging_manifest_id": executed["staging_manifest_id"],
                        "report_issues": list(report.get("issues") or ()),
                        "expected_dimensions_mm": dict(report.get("expected_dimensions_mm") or {}),
                        "measured_artifacts": measured_artifacts,
                        "verification_evidence": geometry.get("verification_evidence") or [],
                        "feature_evidence": geometry.get("feature_evidence") or {},
                        "failure_message": diagnostic_message,
                        **({'budget_name': 'geometry:' + step['step_key'], 'budget_used': geometry_used,
                            'budget_limit': geometry_budget, 'work_accounting': self._accounting().snapshot()}
                           if self._repair_accounting_v2 else {}),
                    },
                    type='agent_acceptance_scope_invalid' if selection_errors else 'agent_acceptance_measurement_failed'
                    if measurement_errors else "agent_geometry_validation_failed",
                    non_retryable=True,
                )
            repair_index = repair_count + 1
            failure = {
                "execution_attempt_id": geometry.get("attempt_id"),
                "category": "validation",
                "error_code": "geometry_validation_failed",
                **({"mode": "2d"} if modeled.get("mode") == "2d" else {}),
                "error_message": (
                    "Geometry validation failed. Issues: "
                    + (
                        "; ".join(geometry["report"].get("issues") or ())
                        or "unspecified"
                    )
                    + ". Expected dimensions: "
                    + str(geometry["report"].get("expected_dimensions_mm") or {})
                    + ". Measured artifacts: "
                    + str(
                        [
                            {
                                "format": item.get("format"),
                                "dimensions_mm": item.get("dimensions_mm"),
                                "issues": item.get("issues"),
                            }
                            for item in geometry["report"].get("artifacts") or ()
                        ]
                    )
                    + ". "
                    + self._design_repair_context(plan)
                    + ". Verification targets: "
                    + summarize_verification_targets(verification_targets)
                    + ". Verification evidence: "
                    + summarize_verification_evidence(verification_evidence)
                    + ". Feature evidence: "
                    + summarize_feature_evidence(feature_result.evidence)
                ),
                "runtime_error_type": "GeometryError",
                **({"engineering_acceptance": (plan.get("design_brief") or {}).get("acceptance"),
                    "measurement_evidence": geometry["report"].get("acceptance")}
                   if getattr(self, "_engineering_acceptance_v1", False) else {}),
                "repair_context": build_feature_repair_context(
                    geometry_plan=geometry_plan,
                    verification_targets=verification_targets,
                    verification_evidence=verification_evidence,
                    topology_resolutions=topology_resolutions,
                    feature_evidence=feature_result.evidence,
                    geometry_report=geometry_report,
                    expected_dimensions_mm=expected_dimensions,
                ),
            }
            if measurement_signature:
                failure["measurement_signature"] = measurement_signature
            if plan["design_brief"].get("design_state"):
                failure["active_context"] = self._design_repair_context(plan)
            if generated.get('retained_cut_fields'):
                failure['retained_cut_fields'] = generated['retained_cut_fields']
            repair_step_index = 10_000 + plan_step_index * 10 + repair_index
            freecad = plan.get("modeling_backend") == "freecad" or (
                plan.get("modeling_backend") is None
                and request.get("modeling_backend") == "freecad"
            )
            repaired = await self._activity(
                (
                    "agent_v2.repair_operations"
                    if freecad
                    else "agent_v2.repair_source"
                ),
                {
                    **request,
                    "candidate_build_id": candidate_build_id,
                    "source_id": generated["source_id"],
                    "source_hash": generated["source_hash"],
                    "failure": failure,
                    "repair_index": repair_index,
                    **({'gate_repair_index': geometry_used + 1,
                        **self._reserve_repair(f"geometry:{step['step_key']}:{geometry_used + 1}", step['step_key'], 'geometry')}
                       if self._repair_accounting_v2 else {}),
                    "original_step_key": step["step_key"],
                    "step_index": repair_step_index,
                    "seen_signatures": seen_signatures,
                    "base_state": modeled.get("base_state"),
                    **self._gate_repair_context(modeled),
                },
                suffix=f"repair-geometry-{step['step_key']}-{repair_index:02d}",
            )
            if self._geometry_progress and repaired["source_hash"] in attempted_sources:
                raise ApplicationError("修复方案与已失败的方案相同，已停止重复执行。请复核验收条件。",
                    {"evidence_id": geometry["evidence_id"], "source_hash": repaired["source_hash"]},
                    type="agent_acceptance_review_required", non_retryable=True)
            modeled = await self._execute_gate_repair(
                request=request, plan=plan, candidate_build_id=candidate_build_id,
                modeled={**modeled, 'generated': generated, 'seen_signatures': seen_signatures},
                repaired=repaired, step_index=repair_step_index, repair_count=repair_index,
                run_key=repaired['repair_step_key'], run_kind='agent_freecad_repair' if freecad else 'agent_repair',
                suffix=f"execute-geometry-repair-{step['step_key']}-{repair_index:02d}", timeout=120,
                freecad=freecad, supersedes=executed['staging_manifest_id'])
            generated, executed = modeled['generated'], modeled['executed']
            repair_count, seen_signatures = modeled['repair_count'], modeled['seen_signatures']

    async def _model_step_outcome(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return {"result": await self._model_step(**kwargs), "error": None}
        except Exception as exc:
            return {"result": None, "error": exc}

    async def _visual_gate(
        self,
        *,
        request: dict[str, Any],
        plan: dict[str, Any],
        candidate_build_id: str,
        modeled: dict[str, Any],
        plan_step_index: int,
        expected_dimensions: dict[str, float],
        validation_cycle: int = 0,
    ) -> dict[str, Any]:
        policy = plan["validation_policy"]["visual"]
        if policy["mode"] == "disabled":
            return {**modeled, "visual": None}
        current = modeled
        visual_repairs = self._stage_used(modeled['step']['step_key'], 'visual', 0)
        cycle_key = f"-c{validation_cycle:02d}" if validation_cycle else ""
        while True:
            render_index = visual_repairs + 1
            rendered = await self._activity(
                "agent_v2.render_visual",
                {
                    **request,
                    "candidate_build_id": candidate_build_id,
                    "staging_manifest_id": current["executed"]["staging_manifest_id"],
                    "validation_step_key": (
                        f"visual-{current['step']['step_key']}{cycle_key}-{render_index:02d}"
                    ),
                    "step_index": 30_000 + plan_step_index * 10 + validation_cycle * 100 + render_index,
                    "gate_mode": policy["mode"],
                    "timeout_seconds": 120,
                },
                suffix=(
                    f"render-visual-{current['step']['step_key']}{cycle_key}-{render_index:02d}"
                ),
                execution=True,
            )
            if rendered.get("outcome") == "indeterminate":
                visual = rendered
            else:
                visual = await self._activity(
                    "agent_v2.judge_visual",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "staging_manifest_id": current["executed"][
                            "staging_manifest_id"
                        ],
                        "render_attempt_id": rendered["attempt_id"],
                        "render_step_id": rendered["step_id"],
                        "renders": rendered["renders"],
                        "runtime_provenance": rendered["runtime_provenance"],
                        "objective": plan["objective"],
                        "design_brief": plan["design_brief"],
                        "gate_mode": policy["mode"],
                    },
                    suffix=(
                        f"judge-visual-{current['step']['step_key']}{cycle_key}-{render_index:02d}"
                    ),
                )
            if visual["outcome"] == "passed":
                return {**current, "visual": visual}
            if visual["outcome"] == "indeterminate":
                if gate_blocks("visual", policy["mode"], visual["outcome"], stage="workflow",
                               legacy_visual_workflow=not self._validation_repair_v2):
                    raise ApplicationError(
                        "Required visual validation is indeterminate.",
                        {
                            "outcome": "indeterminate",
                            "evidence_id": visual["evidence_id"],
                        },
                        type="agent_visual_validation_indeterminate",
                        non_retryable=True,
                    )
                return {**current, "visual": visual}
            if visual_repairs >= int(policy["repair_budget"]):
                if gate_blocks("visual", policy["mode"], visual["outcome"], stage="workflow",
                               legacy_visual_workflow=not self._validation_repair_v2):
                    raise ApplicationError(
                        "Required visual validation failed.",
                        {
                            "outcome": "failed",
                            "evidence_id": visual["evidence_id"],
                            "repair_count": visual_repairs,
                            "repair_budget": policy["repair_budget"],
                        },
                        type="agent_visual_validation_failed",
                        non_retryable=True,
                    )
                return {**current, "visual": visual}
            freecad = plan.get("modeling_backend") == "freecad" or (
                plan.get("modeling_backend") is None
                and request.get("modeling_backend") == "freecad"
            )
            # A visible mismatch can reveal a missing feature even when the
            # measured extents pass. Only regenerate a fresh, uncommitted program.
            repair_program = (
                self._program_visual_repair and freecad and plan.get("operation") == "generate"
                and current.get("base_state") is None and not current.get("checkpoint_manifest_id")
                and any(op["action"] == "api.execute" for op in
                        json.loads(current["generated"]["source_code"])["operations"])
            )
            if freecad and not repair_program and policy["mode"] == "advisory" and (
                self._preserve_advisory_visual or not self._validation_repair_v2
                or should_record_failure("agent_visual_validation_failed")
            ):
                # Geometry has already passed. An advisory visual mismatch must
                # not replace a valid typed FreeCAD plan with an unverified rewrite.
                if gate_blocks(
                    "visual",
                    policy["mode"],
                    visual["outcome"],
                    stage="workflow",
                    legacy_visual_workflow=not self._validation_repair_v2,
                ):
                    raise ApplicationError(
                        "Advisory visual validation failed; the verified FreeCAD source was preserved.",
                        {
                            "outcome": visual["outcome"],
                            "evidence_id": visual["evidence_id"],
                            "repair_count": visual_repairs,
                            "repair_budget": policy["repair_budget"],
                        },
                        type="agent_visual_validation_failed",
                        non_retryable=True,
                    )
                return {**current, "visual": visual}
            visual_repairs += 1
            repair_step_key = (
                f"visual-repair-{current['step']['step_key']}{cycle_key}-{visual_repairs:02d}"
            )
            judgment = dict(visual["report"].get("judgment") or {})
            repair_index = int(current.get("repair_count") or 0) + 1
            accounting = self._reserve_repair(repair_step_key, current['step']['step_key'], 'visual')
            if freecad:
                repaired = await self._activity(
                    "agent_v2.repair_operations",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "source_id": current["generated"]["source_id"],
                        "source_hash": current["generated"]["source_hash"],
                        "repair_step_key": repair_step_key,
                        "step_index": 40_000 + plan_step_index * 10 + validation_cycle * 100 + visual_repairs,
                        "repair_index": repair_index,
                        "gate_repair_index": visual_repairs,
                        **accounting,
                        "original_step_key": current["step"]["step_key"],
                        "seen_signatures": current.get("seen_signatures") or (),
                        "base_state": current.get("base_state"),
                        **self._gate_repair_context(current),
                        "failure": {
                            "execution_attempt_id": rendered.get("attempt_id"),
                            "category": "validation",
                            "error_code": "visual_validation_failed",
                            **({"engineering_acceptance": plan["design_brief"].get("acceptance"),
                                "visual_manifest_id": current["executed"]["staging_manifest_id"],
                                "visual_evidence_id": visual["evidence_id"]}
                               if repair_program else {}),
                            **({'retained_cut_fields': current['generated']['retained_cut_fields']} if current['generated'].get('retained_cut_fields') else {}),
                            "error_message": (
                                "Visual validation issues: "
                                + "; ".join(judgment.get("issues") or ())
                                + ". Suggestions: "
                                + "; ".join(judgment.get("suggestions") or ())
                                + ". " + self._design_repair_context(plan)
                            ),
                            "runtime_error_type": "VisualError",
                        },
                    },
                    suffix=repair_step_key,
                )
            else:
                repaired = await self._activity(
                    "agent_v2.repair_visual",
                    {
                        **request,
                        "candidate_build_id": candidate_build_id,
                        "source_id": current["generated"]["source_id"],
                        "source_hash": current["generated"]["source_hash"],
                        "repair_step_key": repair_step_key,
                        **accounting,
                        "step_index": 40_000 + plan_step_index * 10 + visual_repairs,
                        "design_context": self._design_repair_context(plan),
                        "issues": judgment.get("issues") or (),
                        "suggestions": judgment.get("suggestions") or (),
                    },
                    suffix=repair_step_key,
                )
            current = await self._execute_gate_repair(
                request=request, plan=plan, candidate_build_id=candidate_build_id, modeled=current,
                repaired=repaired, step_index=40_000 + plan_step_index * 10 + validation_cycle * 100 + visual_repairs,
                repair_count=repair_index, run_key=repair_step_key,
                run_kind='agent_freecad_repair' if freecad else 'agent_visual_repair',
                suffix=f'execute-{repair_step_key}', timeout=120,
                freecad=freecad, supersedes=current['executed']['staging_manifest_id'])
            current = await self._geometry_gate(
                request=request, plan=plan, candidate_build_id=candidate_build_id, modeled=current,
                plan_step_index=plan_step_index,
                expected_dimensions=expected_dimensions,
                validation_cycle=validation_cycle * 10 + visual_repairs,
            )

    async def _dfm_gate(
        self,
        *,
        request: dict[str, Any],
        plan: dict[str, Any],
        candidate_build_id: str,
        modeled: dict[str, Any],
        plan_step_index: int,
        expected_dimensions: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        if self._validation_repair_v2:
            return await self._dfm_gate_with_repairs(request=request, plan=plan,
                candidate_build_id=candidate_build_id, modeled=modeled,
                plan_step_index=plan_step_index, expected_dimensions=expected_dimensions or {})
        policy = plan["validation_policy"]["dfm"]
        if policy["mode"] == "disabled":
            return {**modeled, "dfm": None}
        dfm = await self._activity(
            "agent_v2.validate_dfm",
            {
                **request,
                "candidate_build_id": candidate_build_id,
                "staging_manifest_id": modeled["executed"]["staging_manifest_id"],
                "validation_step_key": f"dfm-{modeled['step']['step_key']}",
                "step_index": 50_000 + plan_step_index,
                "gate_mode": policy["mode"],
                "timeout_seconds": 120,
            },
            suffix=f"validate-dfm-{modeled['step']['step_key']}",
            execution=True,
        )
        if required_gate_blocks(policy["mode"], dfm["outcome"]):
            raise ApplicationError(
                "Required DFM validation did not pass.",
                {
                    "outcome": dfm["outcome"],
                    "evidence_id": dfm["evidence_id"],
                },
                type="agent_dfm_validation_failed",
                non_retryable=True,
            )
        return {**modeled, "dfm": dfm}

    async def _dfm_gate_with_repairs(self, *, request, plan, candidate_build_id,
                                   modeled, plan_step_index, expected_dimensions):
        policy = plan["validation_policy"]["dfm"]
        if policy["mode"] == "disabled":
            return {**modeled, "dfm": None}
        current = modeled
        repair_count = self._stage_used(modeled['step']['step_key'], 'dfm', 0)
        freecad = plan.get("modeling_backend") == "freecad" or (
            plan.get("modeling_backend") is None and request.get("modeling_backend") == "freecad")
        while True:
            key = f"dfm-{current['step']['step_key']}-{repair_count:02d}"
            dfm = await self._activity("agent_v2.validate_dfm", {
                **request, "candidate_build_id": candidate_build_id,
                "staging_manifest_id": current["executed"]["staging_manifest_id"],
                "validation_step_key": key, "step_index": 50_000 + plan_step_index * 100 + repair_count,
                "gate_mode": policy["mode"], "timeout_seconds": 120,
            }, suffix=f"validate-{key}", execution=True)
            if dfm["outcome"] == "passed":
                return {**current, "dfm": dfm}
            if dfm["outcome"] != "failed" or repair_count >= int(policy["repair_budget"]):
                if required_gate_blocks(policy["mode"], dfm["outcome"]):
                    raise ApplicationError("DFM validation did not pass within its repair budget.",
                        {"outcome": dfm["outcome"], "evidence_id": dfm["evidence_id"],
                         "repair_count": repair_count, "repair_budget": policy["repair_budget"]},
                        type="agent_dfm_validation_failed", non_retryable=True)
                return {**current, "dfm": dfm}
            retain_previous = (self._advisory_dfm_recovery_v1 and policy['mode'] == 'advisory'
                and (current.get('geometry') or {}).get('outcome') == 'passed'
                and not gate_blocks('visual', plan['validation_policy']['visual']['mode'],
                                    (current.get('visual') or {}).get('outcome')))
            previous = {**current, 'dfm': dfm}
            # Optional optimization is a separate staging alternative. Do not
            # supersede verified bytes before its replacement passes all gates.
            try:
                repair_count += 1
                repair_index = int(current.get("repair_count", 0)) + 1
                repair_key = f"dfm-repair-{current['step']['step_key']}-{repair_count:02d}"
                step_index = 60_000 + plan_step_index * 100 + repair_count
                report = dfm["report"]
                failure = {**({'retained_cut_fields': current['generated']['retained_cut_fields']}
                              if current['generated'].get('retained_cut_fields') else {}),
                           "execution_attempt_id": dfm.get("attempt_id"), "category": "validation",
                    "error_code": "dfm_validation_failed", "runtime_error_type": "DFMError",
                    "error_message": "Measured DFM findings: " + json.dumps({
                        "metrics": report.get("metrics", {}), "violations": report.get("violations", [])[:32],
                        "issues": report.get("issues", [])[:32]}, ensure_ascii=False)[:16000]
                        + ". " + self._design_repair_context(plan)}
                repaired = await self._activity("agent_v2.repair_operations" if freecad else "agent_v2.repair_source", {
                    **request, "candidate_build_id": candidate_build_id,
                    "source_id": current["generated"]["source_id"], "source_hash": current["generated"]["source_hash"],
                    "repair_step_key": repair_key, "step_index": step_index, "repair_index": repair_index,
                    "gate_repair_index": repair_count, "original_step_key": current["step"]["step_key"],
                    **self._reserve_repair(repair_key, current['step']['step_key'], 'dfm'),
                    "seen_signatures": current.get("seen_signatures", []), "base_state": current.get("base_state"),
                    "failure": failure,
                    **self._gate_repair_context(current),
                }, suffix=repair_key)
                current = await self._execute_gate_repair(
                    request=request, plan=plan, candidate_build_id=candidate_build_id, modeled=current,
                    repaired=repaired, step_index=step_index, repair_count=repair_index, run_key=repair_key,
                    run_kind='agent_freecad_repair' if freecad else 'agent_repair', suffix=f'execute-{repair_key}',
                    timeout=180, freecad=freecad, supersedes=None if retain_previous else current['executed']['staging_manifest_id'])
                current = {k: v for k, v in current.items() if k not in {"geometry", "visual", "dfm"}}
                current = await self._geometry_gate(request=request, plan=plan, candidate_build_id=candidate_build_id,
                    modeled=current, plan_step_index=plan_step_index, expected_dimensions=expected_dimensions,
                    validation_cycle=10 + repair_count)
                current = await self._visual_gate(request=request, plan=plan, candidate_build_id=candidate_build_id,
                    modeled=current, plan_step_index=plan_step_index, expected_dimensions=expected_dimensions,
                    validation_cycle=10 + repair_count)
                if self._gate_native_recovery and retain_previous and current['step']['kind'] == 'assembly_combine':
                    current['previous_dfm_assembly'] = (previous, repair_key)
            except (ActivityError, ChildWorkflowError, ApplicationError) as exc:
                if not retain_previous or self._cancel_reason is not None or is_cancelled_exception(exc):
                    raise
                cause = self._root_application_error(exc)
                return {**previous, 'optional_repair_failure': {
                    'gate': 'dfm', 'repair_step_key': repair_key,
                    'error_code': cause.type if cause else type(exc).__name__,
                }}

    async def _assembly_bom(self, request, assembly, component_ids):
        original_id = assembly['executed']['staging_manifest_id']
        while True:
            manifest_id = assembly['executed']['staging_manifest_id']
            suffix = 'native-bom' if manifest_id == original_id else f'native-bom-{manifest_id}'
            try:
                bom = await self._activity('agent_v2.generate_bom', {
                    **request, 'candidate_build_id': self._candidate_build_id, 'plan': self._plan,
                    'staging_manifest_id': manifest_id,
                    **({'component_manifest_ids': component_ids} if self._gate_native_recovery else {}),
                    **({'validation_step_key': suffix} if manifest_id != original_id else {}),
                }, suffix=suffix, execution=True)
                return assembly, bom
            except (ActivityError, ChildWorkflowError, ApplicationError) as exc:
                previous = assembly.get('previous_dfm_assembly')
                cause = self._root_application_error(exc)
                if (previous is None or self._cancel_reason is not None or is_cancelled_exception(exc)
                        or cause is None or cause.type != 'bom_source_geometry_mismatch'):
                    raise
                prior, repair_key = previous
                assembly = {**prior, 'optional_repair_failure': {
                    'gate': 'dfm', 'repair_step_key': repair_key, 'error_code': cause.type}}

    def _gate_repair_context(self, modeled):
        context = self._checkpoint_execution_context(modeled)
        executed = modeled["executed"]
        manifest = executed.get("manifest") or {}
        if manifest.get("native_changes") and manifest.get("source_hash") == modeled["generated"]["source_hash"]:
            context["repair_observation"] = {
                "manifest_id": executed["staging_manifest_id"],
                "changes": manifest["native_changes"],
            }
            # Visual/DFM repair must keep the independent checks on this exact candidate.
            geometry = modeled.get("geometry") or {}
            report = geometry.get("report") or {}
            files = manifest.get("outputs", []) + manifest.get("verification_outputs", [])
            verified = {a["sha256"] for a in report.get("artifacts", [])}
            if (geometry.get("outcome") == "passed" and report.get("acceptance") and verified
                    and verified <= {a["sha256"] for a in files}):
                context["repair_observation"]["passed_checks"] = [
                    e["check_id"] for e in report["acceptance"]["evidence"] if e["outcome"] == "passed"]
        return context

    @staticmethod
    def _checkpoint_execution_context(modeled):
        if not modeled.get("checkpoint_manifest_id"):
            return {}
        return {"checkpoint_enabled": True, "checkpoint_manifest_id": modeled["checkpoint_manifest_id"]}

    async def _wait_for_decision(self, request: dict, suffix: str = "") -> dict | None:
        self._phase = "waiting_confirmation"
        await self._activity(
            "mcad.wait_confirmation",
            request,
            suffix="wait-confirmation" + suffix,
        )
        try:
            await workflow.wait_condition(
                lambda: (
                    self._confirmation is not None
                    or self._cancel_reason is not None
                ),
                timeout=timedelta(
                    seconds=int(request["confirmation_timeout_seconds"])
                ),
                timeout_summary="Durable Agent plan confirmation deadline",
            )
        except asyncio.TimeoutError:
            self._phase = "timed_out"
            return await self._activity(
                "mcad.record_timeout",
                request,
                suffix="confirmation-timeout" + suffix,
            )
        if self._cancel_reason is not None:
            return await self._record_cancel(request)
        if not bool(
            self._confirmation and self._confirmation["accepted"]
        ):
            self._cancel_reason = (
                str(self._confirmation.get("note") or "用户拒绝执行计划")
                if self._confirmation
                else "用户拒绝执行计划"
            )
            return await self._record_cancel(request)
        await self._activity(
            "mcad.resume_after_confirmation",
            {
                **request,
                "note": str(self._confirmation.get("note") or ""),
            },
            suffix="resume-confirmation" + suffix,
        )
        return None

    @workflow.run
    async def run(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            # The dispatch marker is immutable. Released histories keep the original command order.
            deferred = request.get('deferred_document_queue') and workflow.patched('agent-v2-ready-queue-v1')
            if request.get("document_queue") and not deferred:
                await wait_for_document(self, request)
            backend_policy_v1 = workflow.patched(
                "agent-v2-backend-policy-v1"
            )
            native_assembly = (request["operation"] == "generate" and request.get("modeling_backend") in {"auto", "freecad"}
                               and workflow.patched("agent-v2-freecad-assembly-v1"))
            native_bom_v1 = workflow.patched("agent-v2-native-bom-v1")
            self._final_solid_acceptance_v1 = workflow.patched("agent-v2-final-solid-acceptance-v1")
            self._native_source_solid_count_v1 = workflow.patched('agent-v2-native-source-solid-count-v1')
            self._engineering_acceptance_v1 = workflow.patched("agent-v2-engineering-acceptance-v1")
            self._validation_repair_v2 = workflow.patched("agent-v2-validation-repair-v2")
            self._advisory_dfm_recovery_v1 = workflow.patched("agent-v2-advisory-dfm-recovery-v1")
            self._provider_streaming_v1 = workflow.patched("agent-v2-provider-streaming-v1")
            self._model_jobs_v1 = workflow.patched("agent-v2-model-jobs-v1")
            self._freecad_checkpoints_v1 = workflow.patched("agent-v2-freecad-checkpoints-v1")
            self._cad_jobs_v1 = workflow.patched("agent-v2-cad-jobs-v1")
            self._constraint_patches_v1 = workflow.patched("agent-v2-freecad-constraint-patches-v1")
            self._scoped_repair_feedback_v1 = workflow.patched('agent-v2-scoped-repair-feedback-v1')
            progressive_repair_v1 = workflow.patched('agent-v2-progressive-native-repair-v1')
            self._profile_constraint_handoff_v1 = workflow.patched('agent-v2-profile-constraint-handoff-v1')
            profile_replanning_v1 = workflow.patched('agent-v2-profile-replanning-v1')
            repair_accounting_v2 = workflow.patched('agent-v2-repair-accounting-v2')
            acceptance_bindings_v2 = workflow.patched('agent-v2-acceptance-bindings-v2') and self._engineering_acceptance_v1
            all_3d_acceptance_v1 = workflow.patched('agent-v2-all-3d-acceptance-v1') and acceptance_bindings_v2
            solid_count_policy_v2 = workflow.patched('agent-v2-solid-count-policy-v2')
            self._gate_native_recovery = workflow.patched('agent-v2-gate-native-recovery-v1')
            self._preserve_advisory_visual = workflow.patched('agent-v2-preserve-advisory-visual-v1')
            self._program_visual_repair = workflow.patched('agent-v2-program-visual-repair-v1')
            self._scoped_geometry_targets = workflow.patched('agent-v2-scoped-geometry-targets-v1')
            self._geometry_preview = workflow.patched('agent-v2-unverified-geometry-preview-v1')
            self._geometry_progress = workflow.patched('agent-v2-geometry-progress-v1')
            self._measurement_repair_policy = workflow.patched('agent-v2-measurement-repair-policy-v1')
            self._measurement_diagnostics = workflow.patched('agent-v2-measurement-diagnostics-v1')
            self._paired_measurements = workflow.patched('agent-v2-paired-measurements-v1')
            design_state_v1 = workflow.patched('agent-v2-design-state-v1')
            native_feedback_v1 = design_state_v1 and workflow.patched('agent-v2-native-feedback-v1')
            self._review_workspace = design_state_v1 and workflow.patched('agent-v2-review-workspace-v1')
            self._phase = "requirements"
            requirements_input = (
                {**request, "engineering_acceptance_v1": True,
                 **({'design_state_v1': True} if design_state_v1 else {}),
                 **({'review_workspace_v1': True} if self._review_workspace else {}),
                 **({'acceptance_bindings_v2': True} if acceptance_bindings_v2 else {}),
                 **({'all_3d_acceptance_v1': True} if all_3d_acceptance_v1 else {})}
                if self._engineering_acceptance_v1 else request)
            answers = request.get("clarifications") or []
            while True:
                self._phase = "requirements"
                requirements = await self._activity(
                    "agent_v2.requirements",
                    {**requirements_input, "clarifications": answers} if answers else requirements_input,
                    suffix=f"requirements-answer-{len(answers)}" if answers else "requirements",
                )
                if self._cancel_reason is not None:
                    return await self._record_cancel(request)
                if 'question_id' not in requirements:
                    if ('confirmed_output_formats' in requirements
                            and not (request.get('operation_context') or {}).get('output_formats_explicit')):
                        request = {**request, 'output_formats':requirements['confirmed_output_formats']}
                    if 'drawing_checks' in requirements:
                        request = {**request, 'drawing_checks':requirements['drawing_checks']}
                    if 'confirmed_manufacturing_profile' in requirements:
                        request = {**request, 'manufacturing_profile': requirements['confirmed_manufacturing_profile']}
                    break
                self._question_id = requirements['question_id']
                self._confirmation = None
                terminal = await self._wait_for_decision(
                    {**request, 'question_id':self._question_id}, suffix=f"-question-{len(answers)}")
                if terminal is not None:
                    return terminal
                answers = [*answers, {'question':requirements['question'], 'answer':self._confirmation['note'].strip(),
                                      **({'part_references':requirements['part_references']} if requirements.get('part_references') else {})}]
                if self._review_workspace:
                    # A new answer supersedes the retry's input snapshot.
                    requirements_input.pop('review_draft_event_id', None)
                self._confirmation = None
                self._question_id = None

            decomposition: dict[str, Any] | None = None
            if request["operation"] == "generate":
                self._phase = "decomposition"
                decomposition = await self._activity(
                    "agent_v2.decompose",
                    {
                        **request,
                        "requirements": requirements["requirements"],
                        "backend_policy_v1": backend_policy_v1,
                        **({"native_assembly": True} if native_assembly else {}),
                    },
                    suffix="decompose",
                )
                if self._cancel_reason is not None:
                    return await self._record_cancel(request)

            self._phase = "planning"
            planned = await self._activity(
                "agent_v2.plan",
                {
                    **request,
                    "requirements": requirements["requirements"],
                    "decomposition": (
                        decomposition["decomposition"]
                        if decomposition is not None
                        else None
                    ),
                    "backend_policy_v1": backend_policy_v1,
                    **({"native_assembly": True} if native_assembly else {}),
                    "validation_repair_v2": self._validation_repair_v2,
                    **({'repair_accounting_v2': True} if repair_accounting_v2 else {}),
                    **({'solid_count_policy_v2': True} if solid_count_policy_v2 else {}),
                },
                suffix="plan",
            )
            self._plan = dict(planned["plan"])
            self._plan_hash = planned.get('plan_hash')
            if solid_count_policy_v2:
                self._solid_count_policy = planned['solid_count_policy']
            if repair_accounting_v2:
                self._work_accounting = WorkAccounting(WorkBudgetPolicy.model_validate(planned['work_budget_policy']))
                self._repair_accounting_v2 = True

            if planned["requires_confirmation"]:
                terminal = await self._wait_for_decision(request)
                if terminal is not None:
                    return terminal

            if deferred:
                await wait_for_document(self, request)
            self._phase = "allocating_candidate"
            candidate = await self._activity(
                "agent_v2.allocate_candidate",
                {
                    **request,
                    "plan": self._plan,
                },
                suffix="allocate-candidate",
            )
            self._candidate_build_id = str(candidate["candidate_build_id"])
            self._phase = "modeling"
            previous_source: str | None = None
            predecessor_source_id: str | None = None
            manifests: list[dict[str, Any]] = []
            use_freecad = (
                self._plan.get("modeling_backend") == "freecad"
                if backend_policy_v1
                else (
                    request.get("modeling_backend") == "freecad"
                    and self._plan["model_kind"]
                    not in {"assembly", "profile_2d"}
                )
            )
            if (
                not backend_policy_v1
                and request.get("modeling_backend") == "freecad"
                and not use_freecad
            ):
                # The approved MVP excludes Assembly and 2D-profile authoring.
                # Preserve their already-working source-code path.
                request = {**request, "modeling_backend": "cadquery"}
            requirements_payload = requirements["requirements"]
            if request["operation"] == "modify" and not use_freecad:
                requirements_payload = {
                    "existing_code": request.get("existing_code") or "",
                    "modification_plan": requirements["requirements"],
                }
            modeling_offset = 3 if request["operation"] == "generate" else 2
            modeled: list[dict[str, Any]] = []
            if use_freecad:
                if progressive_repair_v1:
                    request = {**request, 'progressive_repair_v1': True}
                if self._scoped_repair_feedback_v1:
                    request = {**request, 'scoped_repair_feedback_v1': True}
                if profile_replanning_v1:
                    request = {**request, 'profile_replanning_v1': True}
                if self._freecad_checkpoints_v1:
                    request = {**request, "checkpoint_enabled": True}
                    if native_feedback_v1:
                        request["native_feedback_v1"] = True
                plan_step_index, step = next(
                    (index, item)
                    for index, item in reversed(
                        tuple(enumerate(self._plan["steps"]))
                    )
                    if item.get("output_formats")
                )
                self._phase = f"executing:freecad:{step['step_key']}"
                modeled.append(
                    await (self._freecad_tool_turns if self._freecad_checkpoints_v1
                           else self._freecad_model_step)(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        step=step,
                        step_index=modeling_offset + plan_step_index,
                        requirements=dict(requirements_payload),
                        base_state=(
                            dict(requirements["base_state"])
                            if requirements.get("base_state") is not None
                            else None
                        ),
                    )
                )
            elif self._plan["model_kind"] == "assembly":
                part_entries = [
                    (index, step)
                    for index, step in enumerate(self._plan["steps"])
                    if step["kind"] == "assembly_part"
                ]
                for offset in range(0, len(part_entries), 3):
                    self._phase = "executing:assembly-parts"
                    batch = part_entries[offset : offset + 3]
                    batch_outcomes = await asyncio.gather(
                        *(
                            self._model_step_outcome(
                                request=request,
                                plan=self._plan,
                                candidate_build_id=self._candidate_build_id,
                                step=step,
                                step_index=modeling_offset + index,
                                plan_step_index=index,
                                requirements=requirements_payload,
                            )
                            for index, step in batch
                        )
                    )
                    modeled.extend(
                        outcome["result"]
                        for outcome in batch_outcomes
                        if outcome["result"] is not None
                    )
                    if self._cancel_reason is not None:
                        return await self._record_cancel(request)
                    failed = next(
                        (
                            outcome["error"]
                            for outcome in batch_outcomes
                            if outcome["error"] is not None
                        ),
                        None,
                    )
                    if failed is not None:
                        raise failed
                combine_index, combine = next(
                    (index, step)
                    for index, step in enumerate(self._plan["steps"])
                    if step["kind"] == "assembly_combine"
                )
                part_sources = [
                    {
                        "step_key": item["step"]["step_key"],
                        "function_name": item["step"]["step_key"].replace(
                            "-", "_"
                        ),
                        "part_name": item["step"]["part_name"],
                        "position": item["step"]["part_position"],
                        "color": item["step"]["part_color"],
                        "source_code": item["generated"]["source_code"],
                        "source_id": item["generated"]["source_id"],
                    }
                    for item in modeled
                ]
                self._phase = "executing:assembly-combine"
                modeled.append(
                    await self._model_step(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        step=combine,
                        step_index=modeling_offset + combine_index,
                        plan_step_index=combine_index,
                        requirements={"part_sources": part_sources},
                        input_source_ids=tuple(
                            item["generated"]["source_id"] for item in modeled
                        ),
                    )
                )
            else:
                for plan_step_index, step in enumerate(self._plan["steps"]):
                    if self._cancel_reason is not None:
                        return await self._record_cancel(request)
                    self._phase = f"executing:{step['step_key']}"
                    result = await self._model_step(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        step=step,
                        step_index=modeling_offset + plan_step_index,
                        plan_step_index=plan_step_index,
                        requirements=requirements_payload,
                        previous_source=previous_source,
                        predecessor_source_id=predecessor_source_id,
                    )
                    modeled.append(result)
                    previous_source = str(result["generated"]["source_code"])
                    predecessor_source_id = str(result["generated"]["source_id"])
            for item in modeled:
                step = item["step"]
                generated = item["generated"]
                executed = item["executed"]
                manifests.append(
                    {
                        "step_key": step["step_key"],
                        "source_id": generated["source_id"],
                        "source_hash": generated["source_hash"],
                        "staging_manifest_id": executed["staging_manifest_id"],
                        "manifest_hash": executed["manifest_hash"],
                    }
                )
            self._phase = "validating:geometry"
            acceptance = (self._plan.get('design_brief') or {}).get('acceptance') if self._scoped_geometry_targets else None
            expected_dimensions = _expected_geometry_dimensions(requirements_payload, acceptance)
            validated: list[dict[str, Any]] = []
            for plan_step_index, item in enumerate(modeled):
                if not item["step"].get("output_formats"):
                    continue
                validated.append(
                    await self._geometry_gate(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        modeled=item,
                        plan_step_index=plan_step_index,
                        expected_dimensions=expected_dimensions,
                    )
                )
            self._phase = "validating:visual"
            visually_validated: list[dict[str, Any]] = []
            for plan_step_index, item in enumerate(validated):
                visually_validated.append(
                    await self._visual_gate(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        modeled=item,
                        plan_step_index=plan_step_index,
                        expected_dimensions=expected_dimensions,
                    )
                )
            self._phase = "validating:dfm"
            fully_validated: list[dict[str, Any]] = []
            for plan_step_index, item in enumerate(visually_validated):
                fully_validated.append(
                    await self._dfm_gate(
                        request=request,
                        plan=self._plan,
                        candidate_build_id=self._candidate_build_id,
                        modeled=item,
                        plan_step_index=plan_step_index,
                        expected_dimensions=expected_dimensions,
                    )
                )
            bom_result: dict[str, Any] | None = None
            if native_bom_v1 and self._plan["model_kind"] == "assembly" and not use_freecad:
                combine_index = next(i for i, item in enumerate(fully_validated)
                                     if item["step"]["kind"] == "assembly_combine")
                component_ids = {item['step']['step_key']: item['executed']['staging_manifest_id']
                                 for item in [*modeled, *fully_validated] if item['step']['kind'] == 'assembly_part'}
                self._phase = "validating:bom"
                fully_validated[combine_index], bom_result = await self._assembly_bom(
                    request, fully_validated[combine_index], component_ids)
            manifests = [
                {
                    "step_key": item["step"]["step_key"],
                    "source_id": item["generated"]["source_id"],
                    "source_hash": item["generated"]["source_hash"],
                    "staging_manifest_id": item["executed"][
                        "staging_manifest_id"
                    ],
                    "manifest_hash": item["executed"]["manifest_hash"],
                    "geometry_evidence_id": item["geometry"]["evidence_id"],
                    "visual_evidence_id": (
                        item["visual"]["evidence_id"] if item["visual"] else None
                    ),
                    "dfm_evidence_id": (
                        item["dfm"]["evidence_id"] if item["dfm"] else None
                    ),
                    **({'optional_repair_failure': item['optional_repair_failure']}
                       if item.get('optional_repair_failure') else {}),
                    "bom_evidence_id": (
                        bom_result["evidence_id"]
                        if (
                            bom_result is not None
                            and item["step"]["kind"] == "assembly_combine"
                        )
                        else None
                    ),
                }
                for item in fully_validated
            ]
            self._phase = "sealing"
            sealed = await self._activity(
                "agent_v2.seal_candidate",
                {
                    **request,
                    "candidate_build_id": self._candidate_build_id,
                    "plan": self._plan,
                    "selected_manifests": manifests,
                },
                suffix="seal-candidate",
            )
            self._phase = "reviewable"
            return sealed
        except asyncio.CancelledError:
            return await self._record_cancel(request)
        except Exception as exc:
            if self._provider_streaming_v1 and self._cancel_reason is not None:
                return await self._record_cancel(request)
            self._phase = "failed"
            error_code = "agent_v2_workflow_failed"
            error_message = str(exc)[:4000]
            if (
                isinstance(exc, (ActivityError, ChildWorkflowError))
                and isinstance(exc.cause, ApplicationError)
            ):
                error_code = (exc.cause.type or error_code)[:200]
                error_message = str(exc.cause)[:4000]
            elif isinstance(exc, ApplicationError):
                error_code = (exc.type or error_code)[:200]
            if workflow.patched("agent-v2-nested-failure-v1"):
                cause = self._root_application_error(exc)
                if cause is not None:
                    error_code = (cause.type or error_code)[:200]
                    error_message = str(cause)[:4000]
            if self._candidate_build_id is not None:
                await self._activity(
                    "agent_v2.terminate_candidate",
                    {
                        **request,
                        "candidate_build_id": self._candidate_build_id,
                        "target_status": "failed",
                        "error_code": error_code,
                        "error_message": error_message,
                    },
                    suffix="fail-candidate",
                )
            await self._activity(
                "mcad.record_failure",
                {
                    **request,
                    "error_code": error_code,
                    "error_message": error_message,
                },
                suffix="record-failure",
            )
            raise
        finally:
            if request.get("document_queue"):
                await release_document(request)
