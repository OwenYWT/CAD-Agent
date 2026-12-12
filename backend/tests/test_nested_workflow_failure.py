import asyncio
from uuid import uuid4

import pytest
from temporalio import workflow
from temporalio.exceptions import ApplicationError, ActivityError, ChildWorkflowError
from app.workflows.agent_v2 import McadAgentWorkflowV2
from app.workflows.document_queue import release_document


def test_nested_child_failure_preserves_root_code_message_and_diagnostics():
    root = ApplicationError('invalid measurement at $.payload.base_state',
        {'category': 'internal', 'details': {'path': '$.payload.base_state'}},
        type='IntegerDomainError', non_retryable=True)
    activity = ActivityError('Activity task failed', scheduled_event_id=1, started_event_id=2,
        identity='worker', activity_type='model_jobs.submit', activity_id='submit', retry_state=None)
    activity.__cause__ = root
    child = ChildWorkflowError('Child Workflow execution failed', namespace='test',
        workflow_id='child', run_id='run', workflow_type='ModelJobWorkflow',
        initiated_event_id=1, started_event_id=2, retry_state=None)
    child.__cause__ = activity
    failure = McadAgentWorkflowV2._execution_failure(child)
    assert failure is not None
    assert failure['error_code'] == 'IntegerDomainError'
    assert '$.payload.base_state' in failure['error_message']
    assert failure['details']['path'] == '$.payload.base_state'


@pytest.mark.asyncio
async def test_discarding_worker_frame_keeps_durable_child_and_document_lease(monkeypatch):
    child = asyncio.get_running_loop().create_future()
    releases = []

    async def start_child(*args, **kwargs):
        return child

    async def wait_condition(predicate):
        assert not predicate()
        await asyncio.Event().wait()

    async def record_release(name, *args, **kwargs):
        releases.append(name)

    monkeypatch.setattr(workflow, 'start_child_workflow', start_child)
    monkeypatch.setattr(workflow, 'wait_condition', wait_condition)
    monkeypatch.setattr(workflow, 'execute_activity', record_release)
    request = {'workflow_run_id': str(uuid4())}

    async def holding_document():
        try:
            return await McadAgentWorkflowV2()._model_job('agent_v2.generate_operations', request, 'model')
        finally:
            await release_document(request)

    frame = holding_document()
    frame.send(None)  # The old worker is suspended on the running child.
    frame.close()
    assert not child.done()
    assert releases == []
