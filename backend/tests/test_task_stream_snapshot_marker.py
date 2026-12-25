from app.api.tasks import _task_snapshot_marker


def test_waiting_confirmation_changes_the_stream_snapshot_marker() -> None:
    pending = {
        "status": "pending",
        "confirmation": None,
        "change_set": None,
    }
    waiting = {
        "status": "waiting_confirmation",
        "confirmation": {
            "workflow_run_id": "workflow-1",
            "plan_hash": "a" * 64,
        },
        "change_set": None,
    }

    assert _task_snapshot_marker(pending) != _task_snapshot_marker(waiting)


def test_identical_confirmation_snapshot_is_not_republished() -> None:
    snapshot = {
        "status": "waiting_confirmation",
        "confirmation": {
            "workflow_run_id": "workflow-1",
            "plan_hash": "a" * 64,
        },
        "change_set": {
            "id": "change-1",
            "status": "pending_review",
        },
    }

    assert _task_snapshot_marker(snapshot) == _task_snapshot_marker(dict(snapshot))


def test_step_and_plan_updates_are_republished_without_a_workflow_status_change():
    before={"status":"running","last_event_sequence":4}
    after={"status":"running","last_event_sequence":5}
    assert _task_snapshot_marker(before) != _task_snapshot_marker(after)


def test_no_snapshot_reads_on_idle_stream_and_status_changes_still_publish(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4
    from app.api import tasks

    run = uuid4()
    monkeypatch.setattr(tasks, "settings", SimpleNamespace(durable_control_plane_enabled=True))
    monkeypatch.setattr(tasks, "websocket_auth_token", lambda ws: ("token", None))
    monkeypatch.setattr(tasks, "verify_ws_token", AsyncMock(return_value=True))
    monkeypatch.setattr(tasks, "resolve_ws_principal", AsyncMock(return_value=object()))
    initial = {"status":"running", "last_event_sequence":3}
    waiting = {**initial, "status":"waiting_confirmation", "confirmation":{"question_id":"q"}}
    snapshots = AsyncMock(side_effect=[initial, waiting])
    monkeypatch.setattr(tasks, "get_task_snapshot", snapshots)
    pages = AsyncMock(side_effect=[dict(events=[], has_more=False, current_sequence=3, workflow_status=status)
                                    for status in ("running", "waiting_confirmation")])
    monkeypatch.setattr(tasks, "read_task_events", pages)
    socket = SimpleNamespace(query_params={"after_sequence":"3"},accept=AsyncMock(),send_json=AsyncMock(),
        receive=AsyncMock(side_effect=[{"type":"websocket.receive"},{"type":"websocket.disconnect"}]))
    asyncio.run(tasks.durable_task_websocket(socket,run))
    assert snapshots.await_count == 2
    assert [call.args[0]["data"] for call in socket.send_json.await_args_list] == [initial, waiting]
