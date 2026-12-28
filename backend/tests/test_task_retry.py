from copy import deepcopy
from uuid import uuid4
import pytest
from app.services.task_retry import retry_input


@pytest.mark.asyncio
@pytest.mark.parametrize('objective', ['继续', ' 重试！ ', 'continue.',
    '当前上下文：机械设计。请先限定修改范围，再执行以下请求并验证结果：继续'])
async def test_submission_does_not_reinterpret_free_form_input_as_a_retry(objective, monkeypatch):
    from app.services import durable_submission as submission

    class ReachedPlannerPayload(Exception):
        pass

    def capture(**kwargs):
        assert kwargs['objective'] == objective.strip()
        raise ReachedPlannerPayload

    monkeypatch.setattr(submission, 'mcad_agent_v2_request_payload', capture)
    args = retry_input(original())
    args.update(objective=objective, manufacturing_profile=None)
    with pytest.raises(ValueError, match='objective must contain'):
        await submission.submit_durable_workflow(None, idempotency_key='new', **{**args, 'objective': '   '})
    with pytest.raises(ReachedPlannerPayload):
        await submission.submit_durable_workflow(None, idempotency_key='new', **args)


def original():
    return {'id':str(uuid4()),'project_id':str(uuid4()),'kind':'mcad.agent.v2.generate','status':'failed',
        'request_payload':{'branch_id':str(uuid4()),'expected_base_revision_id':str(uuid4()),
          'expected_state_version':3,'operation':'generate','objective':'手机壳，保留用户原始尺寸 60 × 40 × 8 mm',
          'modeling_backend':'auto','output_formats':['step','stl'],
          'manufacturing_profile':{'material_name':'TPU'}}}


def test_retry_preserves_original_objective_profile_outputs_and_generation():
    task=original();before=deepcopy(task);args=retry_input(task)
    assert args['objective']==task['request_payload']['objective']
    assert args['manufacturing_profile']==task['request_payload']['manufacturing_profile']
    assert args['expected_state_version']==3
    assert str(args['expected_base_revision_id'])==task['request_payload']['expected_base_revision_id']
    assert args['output_formats']==['step','stl']
    assert task==before


def test_retry_carries_each_answer_once_without_plan_approvals_or_unanswered_questions():
    task = original()
    first = {'question': '开发板型号？', 'answer': 'DEV-A'}
    task['request_payload']['clarifications'] = [first]
    events = [
        ('agent.requirements.question', {'question': 'USB 方向？'}),
        ('workflow.confirmed', {'note': ' 朝左 '}),
        ('workflow.confirmed', {'note': '批准方案'}),
        ('agent.requirements.question', {'question': '颜色？'}),
    ]
    answers = retry_input(task, events)['clarifications']
    assert answers == [first, {'question': 'USB 方向？', 'answer': '朝左'}]
    assert task['request_payload']['clarifications'] == [first]
    task['request_payload']['clarifications'] = answers
    assert retry_input(task)['clarifications'] == answers


@pytest.mark.parametrize('status',['running','planning','pending','waiting_confirmation','succeeded'])
def test_active_and_successful_tasks_cannot_be_retried(status):
    task=original();task['status']=status
    with pytest.raises(ValueError):retry_input(task)


@pytest.mark.parametrize('field',['structured_modification','revision_restore'])
def test_retry_does_not_reuse_expired_edit_leases_or_restore_approval(field):
    task=original();task['request_payload'][field]={'expired':True}
    with pytest.raises(ValueError):retry_input(task)


@pytest.mark.parametrize("enabled", [None, False, True])
def test_retry_preserves_native_selection_and_engineering_basis(enabled):
    task = original()
    payload = task['request_payload']
    payload.update(operation='modify', modeling_backend='freecad')
    task['kind'] = 'mcad.agent.v2.modify'
    payload['operation_context'] = {
        'rule': 'explicit_ui_intent', 'source_channel': 'session_websocket',
        'panel_id': 'panel', 'requested_operation': 'modify', 'resolved_operation': 'modify',
        'submission_modeling_backend': 'freecad',
        'base_revision_id': payload['expected_base_revision_id'], 'base_source_kind': 'fcstd_artifact',
        'base_source_id': str(uuid4()), 'base_source_sha256': 'a' * 64,
        'selection_context': {'revision_id': payload['expected_base_revision_id'], 'state_version': 3,
            'feature_ids': [str(uuid4())]},
        'requirement_basis': {'target': '手机壳', 'source_kind': 'reference',
            'source_reference': '用户图纸第 2 页', 'dimensions': '壁厚 2 mm', 'concept_acknowledged': False},
    }
    args = retry_input(task, acceptance_enabled=enabled)
    assert args['operation_context'].acceptance_enabled is (enabled is not False)
    assert args['selection_context'].model_dump(mode='json')['feature_ids'] == payload['operation_context']['selection_context']['feature_ids']
    assert args['operation_context'].requirement_basis.dimensions == '壁厚 2 mm'
    assert str(args['selection_context'].revision_id) == payload['expected_base_revision_id']


@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_retry_accepts_only_explicit_booleans_or_omission(value):
    from app.api.tasks import TaskRetryRequest
    assert TaskRetryRequest(idempotency_key="key").acceptance_enabled is None
    with pytest.raises(ValueError):
        TaskRetryRequest(idempotency_key="key", acceptance_enabled=value)


@pytest.mark.parametrize("channel", [None, "rest", "explicit_modify_part"])
def test_retry_cannot_disable_checks_for_non_chat_sources(channel):
    task = original()
    if channel:
        task['request_payload']['operation_context'] = dict(
            rule="explicit_rest_operation" if channel == "rest" else channel,
            source_channel="rest" if channel == "rest" else "session_websocket",
            panel_id=None if channel == "rest" else "main", resolved_operation="generate",
            submission_modeling_backend="auto", base_revision_id=task['request_payload']['expected_base_revision_id'],
            base_source_kind="none")
    retry_input(task)
    with pytest.raises(ValueError, match="对话"):
        retry_input(task, acceptance_enabled=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_answer", [False, True], ids=["retry", "answer"])
@pytest.mark.parametrize("original_mode,selected", [
    (True, False), (False, False), (True, True), (False, True), (True, None), (False, None),
])
async def test_retry_api_only_resumes_compatible_review_drafts(monkeypatch, original_mode, selected, with_answer):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.api import tasks
    from app.services import task_retry
    from tests.test_chat_acceptance import chat

    previous = chat(enabled=original_mode)
    payload = {**previous.temporal_payload(), 'expected_state_version': 3}
    original_payload = deepcopy(payload)
    snapshot = dict(status='failed', kind='mcad.agent.v2.generate',
                    project_id=previous.project_id, request_payload=payload)
    principal = SimpleNamespace(tenant_id=uuid4(), principal_id=uuid4())
    result = SimpleNamespace(workflow_run_id=uuid4(), project_id=previous.project_id,
                             branch_id=previous.branch_id, expected_base_revision_id=previous.expected_base_revision_id)
    connection = AsyncMock()
    connection.execute.return_value = [('agent.requirements.question', {'question':'材料？'}),
                                       ('workflow.confirmed', {'note':'PLA'})]
    draft = uuid4()
    connection.scalar.return_value = draft

    @asynccontextmanager
    async def transaction(*args):
        yield connection

    submit = AsyncMock(return_value=result)
    monkeypatch.setattr(task_retry, 'tenant_transaction', transaction)
    monkeypatch.setattr(task_retry, 'get_task_snapshot', AsyncMock(return_value=snapshot))
    monkeypatch.setattr(task_retry, 'workflow_project_id', AsyncMock())
    monkeypatch.setattr(task_retry, 'submit_durable_workflow', submit)
    monkeypatch.setattr(tasks, 'get_task_snapshot', AsyncMock(return_value={'status':'pending'}))
    choice = {} if selected is None else {'acceptance_enabled': selected}
    parent = uuid4()
    expected_key = 'retry'
    answers = [{'question': '材料？', 'answer': 'PLA'}]
    if with_answer:
        pending = {'question_id': 'a' * 64, 'question': '厚度？'}
        snapshot['recovery_question'] = pending
        choice.update(question_id=pending['question_id'], answer=' 3 mm ')
        answers.append({**pending, 'answer': '3 mm', 'source_workflow_run_id': str(parent)})
        expected_key = f"answer:{parent}:{pending['question_id']}"
    request = tasks.TaskRetryRequest(idempotency_key='retry', **choice)
    response = await tasks.retry_failed_task(parent, request, principal)
    assert response['workflow_run_id'] == str(result.workflow_run_id)
    submitted = submit.await_args.kwargs
    effective = original_mode if selected is None else selected
    assert submitted['operation_context'].acceptance_enabled is effective
    can_resume = original_mode and effective and not with_answer
    assert submitted.get('review_draft_event_id') == (draft if can_resume else None)
    assert connection.scalar.await_count == int(can_resume)
    assert submitted['idempotency_key'] == expected_key
    assert submitted['clarifications'] == answers
    assert submitted['objective'] == previous.objective
    assert submitted['expected_base_revision_id'] == previous.expected_base_revision_id
    assert payload == original_payload


def test_terminal_question_keeps_evidence_separate_from_plan_approval():
    from app.services.event_relay import _recovery_question
    task = original()
    task.update(status="timed_out",error_code="confirmation_timeout")
    legacy = {"confirmation_reason":"必须确认：场地的长宽是多少？", "requires_confirmation":True}
    pending = _recovery_question(task, legacy)
    assert pending["question"] == legacy["confirmation_reason"]
    assert _recovery_question(task, legacy) == pending
    assert _recovery_question(task, {**legacy,"confirmation_reason":"必须确认此执行计划"}) is None
    question = {"question":"尺寸？", "question_id":"a"*64}
    assert _recovery_question(task, {**question, "step_key":"internal"}) == question
    task.update(status="failed",error_code="engineering_input_required",
                error_message="engineering_input_required: needs_clarification: 请明确采用的单位")
    actual = _recovery_question(task, legacy)
    assert actual["question"] == "请明确采用的单位"
    assert actual["question_id"] != pending["question_id"]
    task["status"] = "cancelled"
    assert _recovery_question(task, question) is None
