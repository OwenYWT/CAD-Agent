from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from app.domain.runs import WorkflowStatus
from app.services.durable_submission import DurableSubmission, _compatibility_response
from app.workflows import agent_v2
from app.workflows.handlers import lifecycle
from benchmark.cad_test_report import _failure_category, render_html


@pytest.mark.asyncio
@pytest.mark.parametrize("patched", [True, False])
async def test_queue_database_cancellation_without_signal(monkeypatch, patched):
    import asyncio
    from types import SimpleNamespace
    from app.workflows import document_queue

    monkeypatch.setattr(document_queue.workflow, "patched", lambda name: patched)
    instance = SimpleNamespace(_cancel_reason=None, _activity=AsyncMock(return_value={
        "status": "cancelled", "error_code": "document_operation_terminal",
    }))
    with pytest.raises(asyncio.CancelledError if patched else ApplicationError):
        await document_queue.wait_for_document(instance, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("signal_first", [False, True])
async def test_queue_cancellation_completes_real_temporal_workflow(tmp_path, version, signal_first):
    import asyncio
    import os
    from datetime import timedelta
    from temporalio import activity
    from temporalio.client import Client, WorkflowExecutionStatus
    from temporalio.worker import Replayer, Worker
    from app.workflows.definitions import McadDurableWorkflow

    target = os.getenv("CAD_TEST_TEMPORAL_TEST_TARGET")
    if not target:
        pytest.skip("set CAD_TEST_TEMPORAL_TEST_TARGET to a test Temporal endpoint")
    client = await Client.connect(target)
    workflow_type = McadDurableWorkflow if version == "v1" else agent_v2.McadAgentWorkflowV2
    acquire_started = asyncio.Event()
    release_acquire = asyncio.Event()
    calls = []

    @activity.defn(name="document.acquire")
    async def acquire(payload: dict) -> dict:
        acquire_started.set()
        await release_acquire.wait()
        return {"status": "cancelled", "error_code": "document_operation_terminal"}

    @activity.defn(name="mcad.record_cancel")
    async def cancel(payload: dict) -> dict:
        calls.append("cancel")
        return {"status": "cancelled"}

    @activity.defn(name="mcad.record_failure")
    async def failure(payload: dict) -> dict:
        calls.append("failure")
        return {"status": "failed"}

    @activity.defn(name="document.release")
    async def release(payload: dict) -> dict:
        calls.append("release")
        return {"status": "released"}

    workflow_id = str(uuid4())
    queue = f"qa-cancel-{workflow_id}"
    async with Worker(client, task_queue=queue, workflows=[workflow_type], activities=[acquire, cancel, failure, release]):
        handle = await client.start_workflow(
            workflow_type.run, {"workflow_run_id": workflow_id, "document_queue": True},
            id=workflow_id, task_queue=queue, execution_timeout=timedelta(seconds=30),
        )
        try:
            await asyncio.wait_for(acquire_started.wait(), 10)
            if signal_first:
                await handle.signal("cancel_requested", "user cancelled")
            release_acquire.set()
            assert await asyncio.wait_for(handle.result(), 15) == {"status": "cancelled"}
            assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
            assert calls == ["cancel", "release"]
            history = await handle.fetch_history()
            (tmp_path / "history.json").write_text(history.to_json(), encoding="utf-8")
            await Replayer(workflows=[workflow_type]).replay_workflow(history)
        finally:
            release_acquire.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled", "timed_out"])
async def test_late_failure_preserves_persisted_terminal_status(monkeypatch, status):
    @asynccontextmanager
    async def transaction(*args):
        yield object()

    monkeypatch.setattr(lifecycle, "tenant_transaction", transaction)
    monkeypatch.setattr(lifecycle, "_workflow_status", AsyncMock(return_value=WorkflowStatus(status)))
    transition = AsyncMock()
    monkeypatch.setattr(lifecycle, "transition_workflow", transition)
    payload = {key: str(uuid4()) for key in ("tenant_id", "principal_id", "workflow_run_id")}
    payload.update(error_code="late_error", error_message="A late failure must not replace the outcome")

    first = await lifecycle.record_failure(payload)
    second = await lifecycle.record_failure(payload)

    assert first == second == {"status": status, "replayed": True}
    transition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "planning", "running", "waiting_confirmation", "cancelling"])
async def test_failure_transitions_active_workflow_and_preserves_diagnostic(monkeypatch, status):
    connection = object()

    @asynccontextmanager
    async def transaction(*args):
        yield connection

    monkeypatch.setattr(lifecycle, "tenant_transaction", transaction)
    monkeypatch.setattr(lifecycle, "_workflow_status", AsyncMock(return_value=WorkflowStatus(status)))
    transition = AsyncMock()
    monkeypatch.setattr(lifecycle, "transition_workflow", transition)
    workflow_id = uuid4()
    result = await lifecycle.record_failure({
        "tenant_id": str(uuid4()), "principal_id": str(uuid4()),
        "workflow_run_id": str(workflow_id), "error_code": "provider_timeout",
        "error_message": "Provider timed out",
    })
    assert result == {"status": "failed", "error_code": "provider_timeout", "error_message": "Provider timed out"}
    transition.assert_awaited_once_with(
        connection, workflow_id, expected=WorkflowStatus(status), target=WorkflowStatus.FAILED,
        error_code="provider_timeout", error_message="Provider timed out",
    )


@pytest.mark.parametrize("status,error_type", [
    ("cancelled", "WorkflowCancelled"), ("timed_out", "WorkflowTimedOut"),
    ("failed", "WorkflowFailed"), ("pending", "WorkflowPending"),
    ("running", "WorkflowPending"), ("cancelling", "WorkflowPending"),
    ("succeeded", None),
])
@pytest.mark.parametrize("explicit_error", [False, True])
def test_compatibility_response_uses_terminal_specific_defaults(status, error_type, explicit_error):
    submission = DurableSubmission(uuid4(), None, uuid4(), uuid4(), uuid4(), "generate")
    persisted = {"status": status, "request_payload": {}}
    if explicit_error:
        persisted.update(error_code="provider_failed", error_message="Original diagnostic")
    response = _compatibility_response(submission, {
        "workflow": persisted, "artifacts": [], "change_set": None, "attempt_count": 0,
    })

    assert response.task_status == status
    assert response.success is (status == "succeeded")
    if status == "succeeded":
        assert response.error is None
    elif explicit_error:
        assert response.error == {"type": "provider_failed", "message": "Original diagnostic"}
    else:
        assert response.error["type"] == error_type
        assert ("仍在运行" in response.error["message"]) is (error_type == "WorkflowPending")


@pytest.mark.parametrize("status,category", [
    ("cancelled", "任务已取消"), ("timed_out", "任务执行超时"), ("failed", "任务执行失败"),
])
@pytest.mark.parametrize("string_error", [False, True])
def test_report_terminal_status_overrides_stale_pending_error(status, category, string_error):
    run = {"task_status": status, "passed": False,
           "error": {"type": "WorkflowPending", "message": "持久任务仍在运行"}}
    if string_error:
        run["error"] = str(run["error"])
    assert _failure_category(run) == category
    output = render_html({"cases": [{"id": "case", "runs": [run]}]})
    assert category in output
    assert "执行超时或仍在运行" not in output


@pytest.mark.parametrize("status,category", [
    ("cancelled", "任务已取消"), ("timed_out", "任务执行超时"), ("failed", "需求解析失败"),
    ("running", "执行超时或仍在运行"),
])
def test_failure_category_preserves_stage_details_only_for_failed_tasks(status, category):
    run = {
        "task_status": status, "passed": False, "error": {"type": "WorkflowPending"},
        "live_evaluation": {"tool_calls": [{"name": "agent_v2.requirements", "status": "failed"}]},
    }
    assert _failure_category(run) == category


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("cancel_kind", ["signal", "direct", "wrapped"])
@pytest.mark.parametrize("patched", [True, False])
async def test_cancel_does_not_depend_on_provider_streaming_initialization(monkeypatch, early, cancel_kind, patched):
    instance = agent_v2.McadAgentWorkflowV2()
    instance._provider_streaming_v1 = not early
    calls = []

    async def interrupt(*args, **kwargs):
        if cancel_kind == "signal":
            instance._cancel_reason = "user cancelled"
            raise ApplicationError("terminal document", type="document_operation_terminal")
        if cancel_kind == "wrapped":
            raise ActivityError(
                "Activity failed", scheduled_event_id=1, started_event_id=2,
                identity="worker", activity_type="document.acquire", activity_id="acquire",
                retry_state=None,
            ) from CancelledError("Activity cancellation")
        raise CancelledError("Activity cancellation")

    async def activity(name, payload, **kwargs):
        calls.append(name)
        if name == "agent_v2.requirements":
            return await interrupt()
        return {"status": "cancelled"}

    monkeypatch.setattr(agent_v2, "wait_for_document", interrupt)
    release = AsyncMock()
    monkeypatch.setattr(agent_v2, "release_document", release)
    monkeypatch.setattr(
        agent_v2.workflow, "patched",
        lambda name: patched if name == "agent-v2-terminal-cancellation-v1" else True,
    )
    monkeypatch.setattr(instance, "_activity", activity)

    if patched or (not early and cancel_kind == "signal"):
        result = await instance.run({"document_queue": early})
        assert result["status"] == "cancelled"
        assert "mcad.record_cancel" in calls
        assert "mcad.record_failure" not in calls
    else:
        with pytest.raises((ApplicationError, ActivityError, CancelledError)):
            await instance.run({"document_queue": early})
        assert "mcad.record_failure" in calls
        assert "mcad.record_cancel" not in calls

    assert release.await_count == int(early)
