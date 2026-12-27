"""Planning use cases; Temporal names live in the adapter."""
from __future__ import annotations
import hashlib
import json
import re
from typing import Any
from temporalio.exceptions import ApplicationError
from sqlalchemy import text
from app.agent.durable_plan import AgentPlan, normalize_agent_plan_backend, enforce_design_validation
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.requirements import plan_requirements
from app.db import tenant_transaction
from app.domain.requirement_basis import (
    blocking_design_question, generation_formats, missing_drawing_reference, drawing_checks, stated_drawing_spans,
)
from app.execution.canonical import canonical_sha256
from app.repositories.runs import append_workflow_event, event_payload_will_change, frozen_operation_version
from app.freecad.state_contract import ParameterStateError, compile_parameter_operation_plan
from app.models.schemas import CADPlan, DesignQuestion, ManufacturingProfile, ModificationPlan
from app.workflows.logical_steps import _stored_agent_step_result, _start_agent_logical_step, _complete_agent_logical_step, _fail_agent_logical_step
from app.workflows.inputs import _agent_v2_request
from app.workflows.revision_inputs import _freecad_revision_artifact
from app.workflows.revision_inputs import _freecad_revision_state
from app.workflows.errors import planning_error

def requirements_objective(request, clarifications=()) -> str:
    """The same frozen user inputs reach new-design and modification planning."""
    basis = request.operation_context.requirement_basis if request.operation_context else None
    objective = request.objective + ('\n\n' + basis.planning_context() if basis else '')
    for turn in clarifications:
        objective += f"\n设计问题：{turn['question']}\n用户补充：{turn['answer']}"
    return objective


def requirements_sources(request, clarifications=()) -> list[dict]:
    sources = [{'source_input_id':'objective', 'source_kind':'user', 'text':request.objective}]
    basis = request.operation_context.requirement_basis if request.operation_context else None
    if basis:
        for key in ('dimensions', 'fit_notes', 'preserve', 'expected_linkage'):
            value = getattr(basis, key)
            if value:
                if key == 'dimensions' and _dimension_echo(request.objective, value):
                    continue
                sources.append({'source_input_id':'basis-'+key.replace('_','-'), 'source_kind':'confirmed', 'text':value})
    sources.extend({'source_input_id':f'answer-{i}', 'source_kind':'confirmed', 'text':turn['answer']}
                   for i, turn in enumerate(clarifications, 1))
    # Only saved user consent authorizes concept geometry. This metadata is
    # supplied by the server, never inferred from a model's proposed contract.
    formats = request.output_formats
    if getattr(request, 'operation', None) == 'generate' and request.modeling_backend == 'auto':
        formats = generation_formats(formats, request.objective, clarifications)
    profile = not set(formats) & {'step', 'stl'}
    for source in sources:
        source['execution_scope'] = 'concept_geometry' if basis and basis.concept_acknowledged else 'cad_geometry'
        source['acceptance_domain'] = 'profile' if profile else 'solid'
    return sources


def site_area_question(objective, clarifications):
    if not clarifications:
        return None
    if not re.search(r'地块|用地|场地', objective):
        return None
    target = re.search(r'(\d+(?:\.\d+)?)\s*(?:㎡|平方米|m²)', objective, re.I)
    answers = '\n'.join(turn['answer'] for turn in clarifications)
    if not target or re.search(r'非矩形|不规则|以(?:实际|上述|所给)?(?:边长|尺寸|长宽)为准|面积改为', answers):
        return None
    sides = stated_drawing_spans(answers)
    if '南北' in sides and '东西' in sides:
        length, width = sides['南北'] / 1000, sides['东西'] / 1000
    else:
        sides = {k:float(v) for k,v in re.findall(r'(长|宽)[度为：:\s]*(\d+(?:\.\d+)?)\s*(?:米|m\b)', clarifications[-1]['answer'], re.I)}
        length, width = sides.get('长'), sides.get('宽')
    if length and width and abs(length*width-float(target[1])) > .01:
        return DesignQuestion(question=f'按矩形计算，{length:g} × {width:g} = {length*width:g} 平方米，与原面积 {target[1]} 平方米不同。'
                              '请确认边界形状和采用的尺寸或面积。')
    return None


def _dimension_echo(objective: str, value: str) -> bool:
    """Discard only a provable duplicate of the unchanged original input.

    Older intake clients extracted a bare, ordered list of numbers. That list
    cannot become a new property requirement. Any edited value or labelled
    supplementary condition remains an independent confirmed source.
    """
    if value.strip() == objective.strip():
        return True
    quantity = r'\d+(?:\.\d+)?(?:\s*[×xX*]\s*\d+(?:\.\d+)?){0,2}\s*(?:mm|cm|毫米|厘米)'
    if not re.fullmatch(rf'\s*{quantity}(?:\s*[；;]\s*{quantity})*\s*', value, re.I):
        return False
    normalize = lambda text: re.sub(r'\s+', '', text).lower()
    return ([normalize(m.group()) for m in re.finditer(quantity, objective, re.I)]
            == [normalize(m.group()) for m in re.finditer(quantity, value, re.I)])


def modification_acceptance_options(request, payload, *, sources, base_state):
    # New 3D jobs share source semantics across backends. The workflow patch
    # preserves the input/decisions of released CadQuery histories; DXF/SVG-only
    # jobs retain their separate 2D validation policy.
    enabled = request.modeling_backend == 'freecad' or (
        payload.get('all_3d_acceptance_v1') and bool(set(request.output_formats) & {'step', 'stl'}))
    if not enabled or not payload.get('engineering_acceptance_v1'):
        if sources and sources[0].get('acceptance_domain') == 'profile':
            return {'requirement_sources': sources}
        return {}
    result = {'require_acceptance': True}
    if payload.get('acceptance_bindings_v2'):
        result['acceptance_version'] = 'engineering-acceptance.v2'
        if sources is not None:
            result.update(requirement_sources=sources, verified_state=base_state)
    return result


async def _save_review_draft(request, draft):
    data = draft.model_dump(mode='json')
    digest = canonical_sha256(data)
    key = f'review-draft-{digest}'
    async with tenant_transaction(request.tenant_id, request.principal_id) as conn:
        if await _stored_agent_step_result(conn, workflow_id=request.workflow_run_id,
                                           event_type='agent.requirements.draft', step_key=key):
            return
        # Never advertise a redacted projection as a resumable proposal.
        snapshot = {'step_key': key, 'revision': len(draft.history)}
        if not event_payload_will_change(data):
            snapshot.update(draft=data, digest=digest)
        await append_workflow_event(conn, tenant_id=request.tenant_id, workflow_id=request.workflow_run_id,
            event_type='agent.requirements.draft', payload=snapshot)


async def _read_review_draft(request):
    async with tenant_transaction(request.tenant_id, request.principal_id) as conn:
        source = (await conn.execute(text("""
            SELECT e.payload, w.id, w.request_payload->>'expected_state_version' AS generation
            FROM task_events e JOIN workflow_runs w ON w.id=e.workflow_run_id
            WHERE e.id=:event AND e.event_type='agent.requirements.draft'
              AND w.status IN ('failed','timed_out','cancelled')
              AND w.tenant_id=:tenant AND w.requested_by_principal_id=:principal
              AND w.project_id=:project AND w.request_payload->>'branch_id'=:branch
              AND w.request_payload->>'expected_base_revision_id'=:base
              AND (w.request_payload #>> '{operation_context,source_candidate_revision_id}')
                  IS NOT DISTINCT FROM CAST(:candidate AS text)
        """), dict(event=request.review_draft_event_id,
                    candidate=(str(request.operation_context.source_candidate_revision_id)
                               if request.operation_context and request.operation_context.source_candidate_revision_id else None), tenant=request.tenant_id,
                    principal=request.principal_id, project=request.project_id,
                    branch=str(request.branch_id), base=str(request.expected_base_revision_id)))).mappings().one_or_none()
        event = source["payload"] if source else None
        if source and request.expected_state_version is not None:
            version = source["generation"]
            if version is None:
                version = await frozen_operation_version(conn, source["id"])
            if version is None or int(version) != request.expected_state_version:
                raise ValueError("Planning draft does not match the authorized document generation")
    if not event or 'draft' not in event or event.get('digest') != canonical_sha256(event['draft']):
        raise ValueError('Planning draft is unavailable or differs from the saved version')
    return event['draft']


async def agent_requirements(payload: dict[str, Any], *, durable_planner: DurableAgentPlanner) -> dict[str, Any]:
    request = _agent_v2_request(payload)
    tenant_id = request.tenant_id
    principal_id = request.principal_id
    workflow_id = request.workflow_run_id
    clarifications = payload.get('clarifications', [])
    collaborative = payload.get('review_workspace_v1', False)
    step_key = 'agent-requirements'
    question_key = f'{step_key}-question-{len(clarifications)}'
    event_type = "agent.requirements.completed"
    async with tenant_transaction(tenant_id, principal_id) as connection:
        if payload.get('deferred_document_queue'):
            from app.services.workflow_admission import check_planning_access
            try:
                await check_planning_access(connection, request)
            except PermissionError as exc:
                raise ApplicationError(str(exc), type='permission_denied', non_retryable=True) from exc
        previous_question = await _stored_agent_step_result(connection, workflow_id=workflow_id,
            event_type='agent.requirements.question', step_key=question_key)
        if previous_question is not None:
            return previous_question
        replay = await _stored_agent_step_result(
            connection,
            workflow_id=workflow_id,
            event_type=event_type,
            step_key=step_key,
        )
        if replay is not None:
            return replay
        if collaborative and request.document_queue and request.expected_state_version is None:
            frozen_version = await frozen_operation_version(connection, workflow_id)
            request = request.model_copy(update={'expected_state_version': frozen_version})
        step_id = await _start_agent_logical_step(
            connection,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            step_key=step_key,
            step_index=0,
            kind="agent_requirements",
        )
    try:
        base_state: dict[str, Any] | None = None
        versioned = payload.get('design_state_v1', False)
        objective = request.objective if versioned else requirements_objective(request, clarifications)
        bindings = payload.get('acceptance_bindings_v2') and payload.get('engineering_acceptance_v1')
        sources = requirements_sources(request, clarifications) if bindings and not versioned else None
        formats = request.output_formats
        profile = request.manufacturing_profile
        references = {record['designation']: record for turn in clarifications for record in turn.get('part_references', [])}
        if not versioned:
            # Only activities already scheduled by the previous workflow version.
            if request.operation == 'generate' and request.modeling_backend == 'auto':
                formats = generation_formats(formats, request.objective, clarifications)
            if clarifications:
                supplied = ManufacturingProfile.model_validate(profile) if profile else None
                confirmed = ManufacturingProfile.generation_profile('\n'.join(turn['answer'] for turn in clarifications), supplied)
                profile = confirmed.model_dump(mode='json') if confirmed else None
        if request.operation_context and request.operation_context.native_import:
            source = request.operation_context.native_import
            requirements = CADPlan(description=f'导入 {source.filename}', part_type='custom', dimensions={}, features=[],
                manufacturing_profile=request.manufacturing_profile,
                design_brief={'intent_summary':f'导入 {source.filename}', 'artifact_type':'custom',
                    'acceptance_criteria':['文件可打开，实体有效且可重算；产生原生检查点与可审核候选'],
                    'functional_requirements':['FCStd 保留原生特征历史；STEP 保留实体边界，不恢复原始建模历史']})
        elif request.revision_restore is not None:
            requirements = ModificationPlan(
                description=f"从历史 FCStd 恢复版本 {request.revision_restore.source_revision_id}",
                modification_type="revision_restore",
            )
        elif versioned and request.structured_modification is None:
            previous, edits, model_context, base_formats = None, (), None, ()
            if request.operation == 'modify':
                from app.services.revision_validation import revision_design_history, revision_geometry_baseline
                from app.freecad.semantic_state import bounded_agent_context
                from uuid import UUID

                source = (request.operation_context.source_candidate_revision_id if request.operation_context else None)
                source = source or request.expected_base_revision_id
                if request.modeling_backend == 'freecad':
                    base_state = await _freecad_revision_state(request)
                    if UUID(base_state['revision_id']) != source:
                        raise ValueError('native document and requirement source revisions differ')
                async with tenant_transaction(tenant_id, principal_id) as connection:
                    previous, edits, base_formats = await revision_design_history(
                        connection, tenant_id, request.project_id, source)
                    if base_state is not None:
                        baseline = await revision_geometry_baseline(connection, request.branch_id, source)
                        base_state = {**base_state, 'verified_acceptance': baseline}
                # plan_requirements serializes this document with the other
                # inputs. Passing JSON text would escape it a second time.
                model_context = bounded_agent_context(base_state) if base_state is not None else request.existing_code
            async def notify_replan(reason):
                message = {
                    'context_changed': '标注或工程上下文已更新，已放弃未审批草稿，按最新资料重新规划。',
                    'drawing_purpose_required': '历史草稿没有区分图纸用途，已从原始输入重新规划和独立验收。',
                }[reason]
                async with tenant_transaction(tenant_id, principal_id) as connection:
                    await append_workflow_event(connection, tenant_id=tenant_id, workflow_id=workflow_id,
                        event_type='agent.requirements.replanning',
                        payload={'reason': reason, 'message': message})

            draft = await _read_review_draft(request) if request.review_draft_event_id else None
            requirements, formats = await plan_requirements(
                durable_planner.planner, request, clarifications, previous=previous, base_state=base_state,
                document=model_context, references=references, prior_edits=edits, base_formats=base_formats,
                collaborative=collaborative, resume=draft, on_replan=notify_replan,
                save_draft=lambda data: _save_review_draft(request, data))
            if isinstance(requirements, (CADPlan, ModificationPlan)) and requirements.manufacturing_profile:
                profile = requirements.manufacturing_profile.model_dump(mode='json')
        elif request.operation == "generate" and missing_drawing_reference(request.objective,
                request.operation_context.requirement_basis if request.operation_context else None, clarifications):
            requirements = DesignQuestion(question='当前任务没有可读取的图纸尺寸。请手填关键尺寸和单位，先导入支持的设计文件，或明确仅做概念方案。')
        elif request.operation == 'generate' and (area_question := site_area_question(request.objective, clarifications)):
            requirements = area_question
        elif request.operation == "generate":
            requirements = await durable_planner.requirements_generation(
                objective,
                source_objective=request.objective,
                output_formats=formats,
                **({'manufacturing_profile': profile} if profile is not None else {}),
                **({'part_references': list(references.values())} if references else {}),
                **({"require_acceptance": True} if payload.get("engineering_acceptance_v1") else {}),
                **({'acceptance_version': 'engineering-acceptance.v2'} if payload.get('acceptance_bindings_v2') else {}),
                **({'requirement_sources':sources} if sources is not None else {}),
            )
        else:
            if request.modeling_backend == "freecad":
                if request.structured_modification is not None:
                    state_artifact = await _freecad_revision_artifact(
                        request,
                        "state",
                    )
                    if str(state_artifact["sha256"]) != (
                        request.structured_modification.expected_state_sha256
                    ):
                        raise ParameterStateError(
                            "parameter_state_stale",
                            "parameter state hash differs from the committed revision",
                        )
                base_state = await _freecad_revision_state(request)
                if request.structured_modification is not None:
                    if base_state.get("schema_version") != "freecad-state.v2":
                        raise ParameterStateError(
                            "parameter_state_missing",
                            "structured parameter editing requires freecad-state.v2",
                        )
                    compile_parameter_operation_plan(
                        base_state,
                        request.structured_modification.model_dump(mode="json"),
                        output_formats=request.output_formats,
                    )
                    requirements = ModificationPlan(
                        description=request.objective if request.structured_modification.native_edits else "更新已验证的 FreeCAD 参数",
                        modification_type="structured_native_edit" if request.structured_modification.native_edits else "structured_parameter_edit",
                        target_params={
                            update.parameter_id: update.value
                            for update in request.structured_modification.parameter_updates
                        },
                    )
                    result = {
                        "step_key": step_key,
                        "operation": request.operation,
                        "requirements": requirements.model_dump(mode="json"),
                        "base_state": base_state,
                    }
                    async with tenant_transaction(
                        tenant_id,
                        principal_id,
                    ) as connection:
                        return await _complete_agent_logical_step(
                            connection,
                            tenant_id=tenant_id,
                            workflow_id=workflow_id,
                            step_id=step_id,
                            event_type=event_type,
                            result=result,
                        )
                from app.freecad.semantic_state import bounded_agent_context
                if sources is not None:
                    from app.services.revision_validation import revision_geometry_baseline
                    from uuid import UUID
                    async with tenant_transaction(tenant_id, principal_id) as connection:
                        baseline = await revision_geometry_baseline(connection, request.branch_id, UUID(base_state['revision_id']))
                    base_state = {**base_state, 'verified_acceptance':baseline}
                model_context = json.dumps(
                    bounded_agent_context(base_state),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            else:
                model_context = request.existing_code or ""
            acceptance_options = modification_acceptance_options(request, payload, sources=sources, base_state=base_state)
            requirements = await durable_planner.requirements_modification(
                model_context,
                objective,
                **({'manufacturing_profile': profile} if profile is not None else {}),
                **({'part_references': list(references.values())} if references else {}),
                **acceptance_options,
            )
            if (acceptance_options.get('require_acceptance') and isinstance(requirements, ModificationPlan)
                    and requirements.acceptance is None):
                raise ApplicationError('修改任务缺少必需的工程验收合同',
                    type='engineering_verification_unavailable', non_retryable=True)
        acceptance = (requirements.design_brief.acceptance
            if isinstance(requirements, CADPlan) and requirements.design_brief
            else getattr(requirements, 'acceptance', None))
        brief = requirements.design_brief if isinstance(requirements, CADPlan) else requirements
        if brief is not None:
            references.update((row['designation'], row) for row in brief.part_references)
            brief.part_references = list(references.values())
        result = {
            "step_key": step_key,
            "operation": request.operation,
            "requirements": requirements.model_dump(mode="json"),
            "base_state": base_state,
        }
        state = getattr(brief, 'design_state', None)
        if state and state.drawing_checks:
            result['drawing_checks'] = list(state.drawing_checks)
        if acceptance and acceptance.schema_version == 'engineering-acceptance.v2':
            result.update(requirements_digest=canonical_sha256(state.model_dump(mode='json') if state else {'objective': objective}),
                acceptance_version=acceptance.schema_version,
                comparison_policy_id=acceptance.comparison_policy_id)
        if formats != request.output_formats:
            result['confirmed_output_formats'] = list(formats)
        if not state and sources and isinstance(requirements, CADPlan) and requirements.part_type == 'profile_2d':
            checks = drawing_checks('\n'.join(source['text'] for source in sources))
            if checks and not any(re.fullmatch(r'(?:front|site|floor_\d+)_x', k) for k in requirements.dimensions):
                result['drawing_checks'] = checks
        if profile != request.manufacturing_profile:
            result['confirmed_manufacturing_profile'] = profile
        question = requirements.question if isinstance(requirements, DesignQuestion) else (
            acceptance.unresolved[0] if sources and acceptance and acceptance.unresolved else None)
        if not question and sources and isinstance(requirements, CADPlan) and brief:
            question = blocking_design_question(brief.open_questions, needs_answer=True)
        if question:
            result = {'step_key': question_key, 'question': question,
                      'question_id': canonical_sha256([str(workflow_id), question_key, question])}
            if references:
                result['part_references'] = list(references.values())
            async with tenant_transaction(tenant_id, principal_id) as connection:
                await append_workflow_event(connection, tenant_id=tenant_id, workflow_id=workflow_id,
                    event_type='agent.requirements.question', payload=result)
            return result
        if base_state and (base_state.get('engineering_evidence') or base_state.get('selection_context')):
            from app.llm import get_last_chat_completion_provenance
            provider = get_last_chat_completion_provenance()
            if provider is None:
                raise ValueError('原生文档 Agent 规划缺少真实模型调用记录')
            encoded = (json.dumps(model_context, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                       if isinstance(model_context, dict) else model_context)
            provenance = {**provider, 'context_sha256': hashlib.sha256(encoded.encode('utf-8')).hexdigest()}
            if base_state.get('selection_context'):
                result['native_context'] = {**provenance, 'selection_context': base_state['selection_context']}
            if base_state.get('engineering_evidence'):
                result['engineering_context'] = {**provenance,
                    'references':[e['source'] for e in base_state['engineering_evidence']]}
    except Exception as exc:
        error = planning_error(exc)
        await _fail_agent_logical_step(
            tenant_id=tenant_id,
            principal_id=principal_id,
            workflow_id=workflow_id,
            step_key=step_key,
            error_code=error.type or "agent_requirements_failed",
            error_message=error.message,
        )
        raise error from exc
    async with tenant_transaction(tenant_id, principal_id) as connection:
        return await _complete_agent_logical_step(
            connection,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            step_id=step_id,
            event_type=event_type,
            result=result,
        )


async def agent_plan(payload: dict[str, Any], *, durable_planner: DurableAgentPlanner) -> dict[str, Any]:
    request = _agent_v2_request(payload)
    tenant_id = request.tenant_id
    principal_id = request.principal_id
    workflow_id = request.workflow_run_id
    step_key = "agent-plan"
    event_type = "agent.plan.completed"
    step_index = 2 if request.operation == "generate" else 1
    async with tenant_transaction(tenant_id, principal_id) as connection:
        replay = await _stored_agent_step_result(
            connection,
            workflow_id=workflow_id,
            event_type=event_type,
            step_key=step_key,
        )
        if replay is not None:
            AgentPlan.model_validate(replay["plan"])
            return replay
        step_id = await _start_agent_logical_step(
            connection,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            step_key=step_key,
            step_index=step_index,
            kind="agent_plan",
        )
        selection = request.operation_context.selection_context if request.operation_context else None
        if selection:
            frozen = await connection.scalar(text(
                "SELECT arguments->'_selection_context' FROM cad_operations WHERE id=:id"), {"id": workflow_id})
    try:
        if request.operation == "generate":
            requirements = CADPlan.model_validate(payload["requirements"])
            if (
                (request.modeling_backend == "freecad" or bool(payload.get("backend_policy_v1")))
                and requirements.part_type != "profile_2d"
                and (requirements.part_type != "assembly" or payload.get("native_assembly"))
            ):
                plan = durable_planner.compose_freecad_generation(
                    request.objective,
                    requirements,
                    output_formats=request.output_formats,
                )
            else:
                plan = durable_planner.compose_generation(
                    request.objective,
                    requirements,
                    decomposition=payload.get("decomposition"),
                    output_formats=request.output_formats,
                )
        else:
            requirements = ModificationPlan.model_validate(
                payload["requirements"]
            )
            plan = durable_planner.compose_modification(
                request.objective,
                requirements,
                expected_base_revision_id=request.expected_base_revision_id,
                output_formats=request.output_formats,
            )
        if bool(payload.get("backend_policy_v1")):
            plan = normalize_agent_plan_backend(
                operation=request.operation,
                request_modeling_backend=request.modeling_backend,
                plan_candidate=plan,
            )
        if payload.get("validation_repair_v2") or not request.acceptance_enabled:
            plan = enforce_design_validation(plan, acceptance_enabled=request.acceptance_enabled, autonomous=(
                request.structured_modification is None and request.revision_restore is None
                and not (request.operation_context and request.operation_context.native_import)))
        if request.operation_context and request.operation_context.native_import:
            imported_plan = plan.temporal_payload()
            imported_plan['confirmation_policy'] = 'none'
            for gate in imported_plan['validation_policy'].values():
                gate['repair_budget'] = 0
            plan = AgentPlan.model_validate(imported_plan)
        if request.revision_restore is not None:
            restored_plan = plan.temporal_payload()
            # Restoration must fail on invalid history, never redesign it.
            for gate in restored_plan["validation_policy"].values():
                gate["repair_budget"] = 0
            restored_plan["design_brief"]["acceptance_criteria"] = [
                "历史 FCStd 可打开并重算，保留原始特征和参数",
                "新导出产物通过必需几何检查，审查提交前不改变当前版本",
            ]
            restored_plan["confirmation_reason"] = "确认从历史原生文件生成恢复候选；当前版本仅在审查提交后改变。"
            plan = AgentPlan.model_validate(restored_plan)
        plan_payload = plan.temporal_payload()
        if selection:
            # Names come from the selected checkpoint. Bind the exact grant to the plan hash.
            plan_payload['selection_context'] = selection.model_dump(mode='json')
            plan_payload['affected_objects'] = [
                dict(object_id=feature['feature_id'], object_type='feature', change='modify',
                     label=feature['kernel_name']) for feature in frozen['features']]
            plan_payload['steps'][0]['affected_object_ids'] = [f['feature_id'] for f in frozen['features']]
            plan_payload = AgentPlan.model_validate(plan_payload).temporal_payload()
        original_acceptance = (requirements.design_brief.acceptance if isinstance(requirements, CADPlan)
            and requirements.design_brief else getattr(requirements, 'acceptance', None))
        if original_acceptance and original_acceptance.schema_version == 'engineering-acceptance.v2':
            if plan.design_brief.acceptance is None or plan.design_brief.acceptance.digest() != original_acceptance.digest():
                raise ValueError('planning cannot alter the bound engineering acceptance')
        if plan.modeling_backend == "freecad" or (
            not bool(payload.get("backend_policy_v1"))
            and request.modeling_backend == "freecad"
            and plan.model_kind not in {"assembly", "profile_2d"}
        ):
            plan_payload["modeling_strategy"] = "freecad_operations"
        result = {
            "step_key": step_key,
            "plan": plan_payload,
            "requires_confirmation": (
                plan.confirmation_policy.value == "required"
            ),
            "confirmation_reason": plan.confirmation_reason,
            "plan_hash": canonical_sha256(plan_payload),
        }
        if request.manufacturing_profile:
            result["manufacturing_profile"] = request.manufacturing_profile
        if payload.get('repair_accounting_v2'):
            from app.config import settings
            from app.workflows.work_accounting import WorkBudgetPolicy
            result['work_budget_policy'] = WorkBudgetPolicy(
                max_work_units=settings.agent_max_work_units,
                max_repair_attempts=settings.agent_max_repair_attempts,
                max_checkpoint_turns=settings.agent_max_checkpoint_turns,
                max_normal_tool_calls=settings.agent_max_normal_tool_calls,
            ).model_dump(mode='json')
        if payload.get('solid_count_policy_v2'):
            from app.agent.durable_plan import resolve_solid_count_policy
            result['solid_count_policy'] = resolve_solid_count_policy(plan_payload)
    except Exception as exc:
        error = planning_error(exc)
        await _fail_agent_logical_step(
            tenant_id=tenant_id,
            principal_id=principal_id,
            workflow_id=workflow_id,
            step_key=step_key,
            error_code=error.type or "agent_plan_failed",
            error_message=error.message,
        )
        raise error from exc
    async with tenant_transaction(tenant_id, principal_id) as connection:
        return await _complete_agent_logical_step(
            connection,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            step_id=step_id,
            event_type=event_type,
            result=result,
            enter_running=True,
        )
