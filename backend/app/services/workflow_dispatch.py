"""At-least-once delivery of immutable DB intents to idempotent Temporal IDs.

The dispatcher can read only its dispatch table across tenants. CAD operations
continue to authorize their principal and revision in the existing workflow.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from uuid import UUID, uuid4

from sqlalchemy import text
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.db import get_database_engine, tenant_transaction
from app.execution.canonical import canonical_sha256
from app.services.run_state import IdempotencyConflict

logger = logging.getLogger(__name__)


async def persist_dispatch(connection, *, tenant_id: UUID, principal_id: UUID,
                           workflow_id: UUID, workflow_type: str, temporal_id: str,
                           task_queue: str, payload: dict):
    if str(payload.get("tenant_id")) != str(tenant_id) or str(payload.get("workflow_run_id")) != str(workflow_id):
        raise ValueError("dispatch payload does not match its durable owner")
    digest = canonical_sha256(payload)
    await connection.execute(text("""INSERT INTO workflow_dispatches(
        workflow_id,tenant_id,principal_id,workflow_type,temporal_id,task_queue,payload,payload_hash)
        VALUES(:id,:tenant,:principal,:kind,:temporal,:queue,CAST(:payload AS jsonb),:hash)
        ON CONFLICT(workflow_id) DO NOTHING"""),
        {"id":workflow_id,"tenant":tenant_id,"principal":principal_id,"kind":workflow_type,
         "temporal":temporal_id,"queue":task_queue,"payload":json.dumps(payload),"hash":digest})
    row = (await connection.execute(text("SELECT * FROM workflow_dispatches WHERE workflow_id=:id"),
                                    {"id":workflow_id})).mappings().one()
    if (row["payload_hash"],row["temporal_id"],row["workflow_type"],row["task_queue"]) != (digest,temporal_id,workflow_type,task_queue):
        raise IdempotencyConflict("workflow dispatch was retried with different input")
    return dict(row)


async def start_dispatch(client, dispatch: dict):
    if canonical_sha256(dispatch["payload"]) != dispatch["payload_hash"]:
        raise ValueError("dispatch payload integrity check failed")
    try:
        return await client.start_workflow(
            dispatch["workflow_type"], dispatch["payload"], id=dispatch["temporal_id"],
            task_queue=dispatch["task_queue"],
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except WorkflowAlreadyStartedError:
        return client.get_workflow_handle(dispatch["temporal_id"])


async def acknowledge_dispatch(dispatch: dict):
    async with tenant_transaction(dispatch["tenant_id"], dispatch["principal_id"]) as conn:
        await conn.execute(text("""UPDATE workflow_dispatches SET status='dispatched',
            dispatched_at=COALESCE(dispatched_at,CURRENT_TIMESTAMP),lease_until=NULL,lease_token=NULL,last_error_code=NULL
            WHERE workflow_id=:id"""), {"id":dispatch["workflow_id"]})


@asynccontextmanager
async def _dispatcher_transaction():
    async with get_database_engine().begin() as conn:
        await conn.execute(text("SET LOCAL ROLE cad_agent_dispatcher"))
        yield conn


async def claim_dispatch(*, task_queues: tuple[str, ...], lease_seconds=30):
    token = uuid4()
    async with _dispatcher_transaction() as conn:
        row = (await conn.execute(text("""UPDATE workflow_dispatches SET status='dispatching',
            attempts=attempts+1,lease_token=:token,lease_until=CURRENT_TIMESTAMP+make_interval(secs=>:ttl)
            WHERE workflow_id=(SELECT workflow_id FROM workflow_dispatches
                WHERE task_queue=ANY(:queues) AND status<>'dispatched'
                  AND next_attempt_at<=CURRENT_TIMESTAMP
                  AND (lease_until IS NULL OR lease_until<CURRENT_TIMESTAMP)
                ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
            RETURNING *"""), {"token":token,"ttl":lease_seconds,"queues":list(task_queues)})).mappings().one_or_none()
        return dict(row) if row else None


async def finish_claim(dispatch: dict, *, error_code: str | None = None):
    async with _dispatcher_transaction() as conn:
        if error_code is None:
            await conn.execute(text("""UPDATE workflow_dispatches SET status='dispatched',
                dispatched_at=COALESCE(dispatched_at,CURRENT_TIMESTAMP),lease_token=NULL,lease_until=NULL,last_error_code=NULL
                WHERE workflow_id=:id AND status='dispatching' AND lease_token=:token"""),
                {"id":dispatch["workflow_id"],"token":dispatch["lease_token"]})
        else:
            await conn.execute(text("""UPDATE workflow_dispatches SET status='pending',
                lease_token=NULL,lease_until=NULL,last_error_code=:error,
                next_attempt_at=CURRENT_TIMESTAMP+make_interval(secs=>:delay)
                WHERE workflow_id=:id AND status='dispatching' AND lease_token=:token"""),
                {"id":dispatch["workflow_id"],"token":dispatch["lease_token"],"error":error_code[:200],
                 "delay":min(60,2 ** min(dispatch["attempts"],6))})


async def persist_cancellation(connection, *, tenant_id, workflow_id, temporal_id, task_queue, reason):
    """Record the first reason alongside the durable cancellation transition."""
    await connection.execute(text("""
        INSERT INTO workflow_cancel_signals(workflow_id,tenant_id,temporal_id,task_queue,reason)
        VALUES(:id,:tenant,COALESCE((SELECT temporal_id FROM workflow_dispatches
            WHERE workflow_id=:id AND tenant_id=:tenant),:temporal),COALESCE((SELECT task_queue FROM workflow_dispatches
            WHERE workflow_id=:id AND tenant_id=:tenant),:queue),:reason)
        ON CONFLICT(workflow_id) DO NOTHING
    """), {"id": workflow_id, "tenant": tenant_id, "temporal": temporal_id,
           "queue": task_queue, "reason": reason[:4000]})
    return (await connection.execute(text("""
        SELECT COALESCE(d.temporal_id, c.temporal_id) AS temporal_id, c.reason
        FROM workflow_cancel_signals c LEFT JOIN workflow_dispatches d USING (tenant_id, workflow_id)
        WHERE c.workflow_id=:id AND c.resolved_at IS NULL
    """), {"id": workflow_id})).mappings().one_or_none()


async def acknowledge_cancellation(connection, workflow_id, *, token=None):
    await connection.execute(text("""
        UPDATE workflow_cancel_signals SET resolved_at=CURRENT_TIMESTAMP, lease_token=NULL, last_error_code=NULL
        WHERE workflow_id=:id AND resolved_at IS NULL AND (CAST(:token AS uuid) IS NULL OR lease_token=:token)
    """), {"id": workflow_id, "token": token})


async def _dispatch_cancellation(client, task_queues):
    async with _dispatcher_transaction() as conn:
        row = (await conn.execute(text("""
            UPDATE workflow_cancel_signals SET attempts=attempts+1, lease_token=:token,
                next_attempt_at=CURRENT_TIMESTAMP+interval '30 seconds'
            WHERE workflow_id=(SELECT workflow_id FROM workflow_cancel_signals
                WHERE resolved_at IS NULL AND task_queue=ANY(:queues) AND next_attempt_at<=CURRENT_TIMESTAMP
                ORDER BY next_attempt_at FOR UPDATE SKIP LOCKED LIMIT 1)
            RETURNING workflow_id, reason, lease_token, attempts, COALESCE((
                SELECT d.temporal_id FROM workflow_dispatches d
                WHERE d.tenant_id=workflow_cancel_signals.tenant_id AND d.workflow_id=workflow_cancel_signals.workflow_id
            ), temporal_id) AS temporal_id
        """), {"token": uuid4(), "queues": list(task_queues)})).mappings().one_or_none()
    if row is None:
        return False
    try:
        handle = client.get_workflow_handle(row["temporal_id"])
        await asyncio.wait_for(handle.signal("cancel_requested", row["reason"]), timeout=20)
    except Exception as exc:
        async with _dispatcher_transaction() as conn:
            await conn.execute(text("""
                UPDATE workflow_cancel_signals SET lease_token=NULL, last_error_code=:error,
                    next_attempt_at=CURRENT_TIMESTAMP+make_interval(secs=>:delay)
                WHERE workflow_id=:id AND lease_token=:token AND resolved_at IS NULL
            """), {"id": row["workflow_id"], "token": row["lease_token"], "error": type(exc).__name__,
                   "delay": min(60, 2 ** min(row["attempts"], 6))})
        logger.warning("Cancellation %s will retry (%s)", row["workflow_id"], type(exc).__name__)
    else:
        async with _dispatcher_transaction() as conn:
            await acknowledge_cancellation(conn, row["workflow_id"], token=row["lease_token"])
    return True


async def dispatch_once(client, *, task_queues: tuple[str, ...]) -> bool:
    cancelled = await _dispatch_cancellation(client, task_queues)
    row = await claim_dispatch(task_queues=task_queues)
    if row is None:
        return cancelled
    try:
        await asyncio.wait_for(start_dispatch(client, row), timeout=20)
    except asyncio.CancelledError:
        # A replacement process may reclaim the expiring lease. Never mark a
        # shutdown as successful delivery or erase the durable input.
        raise
    except Exception as exc:
        await finish_claim(row, error_code=type(exc).__name__)
        logger.warning("Workflow dispatch %s will retry (%s)",row["workflow_id"],type(exc).__name__)
    else:
        await finish_claim(row)
    return True


async def run_dispatcher(client, *, task_queues: tuple[str, ...]):
    while True:
        try:
            worked = await dispatch_once(client, task_queues=task_queues)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Workflow dispatch scan unavailable (%s)",type(exc).__name__)
            worked = False
        await asyncio.sleep(0.1 if worked else 1)


async def dispatcher_readiness():
    """Fail startup if migrations or the worker's narrow dispatcher grant are missing."""
    async with _dispatcher_transaction() as conn:
        await conn.execute(text("SELECT workflow_id FROM workflow_cancel_signals LIMIT 0"))
        await conn.execute(text("SELECT workflow_id FROM workflow_dispatches LIMIT 0"))
        await conn.execute(text("UPDATE workflow_dispatches SET status=status WHERE false"))
