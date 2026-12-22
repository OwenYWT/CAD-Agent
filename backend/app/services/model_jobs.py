"""Durable model execution independent of Temporal activity wall clocks.

Only short enqueue/read/cancel operations run as Temporal activities. Worker
leases guard ownership. The provider adapter detects stalled model responses.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager
import json
import logging
from uuid import UUID

from sqlalchemy import text
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.db import get_database_engine, tenant_transaction
from app.execution.canonical import canonical_sha256
from app.execution.model_fence import assert_model_execution_current
from app.model_job_context import ModelJobContext, model_job_context
from app.repositories.runs import append_workflow_event
from app.services.llm_usage import UsageContext, usage_context
from app.contracts.model_operations import CAD_OPERATIONS, DURABLE_OPERATIONS, MODEL_OPERATIONS, ModelHandlers
from app.contracts.provider_budget import ProviderPaused, provider_budget_context
from app.services.provider_budgets import PgProviderBudget, admit as admit_provider_budget, freeze_policy, run_provider_settlements

logger = logging.getLogger(__name__)
LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 3


@asynccontextmanager
async def dispatcher():
    async with get_database_engine().begin() as conn:
        await conn.execute(text('SET LOCAL ROLE cad_agent_model_dispatch'))
        yield conn


async def submit(request: dict) -> dict:
    payload = request['payload']
    operation = request['operation']
    if operation not in DURABLE_OPERATIONS:
        raise ApplicationError('Unsupported model operation', type='model_job_operation_invalid', non_retryable=True)
    digest = canonical_sha256({'operation': operation, 'payload': payload})
    values = dict(id=UUID(request['job_id']), tenant=UUID(payload['tenant_id']),
                  principal=UUID(payload['principal_id']), run=UUID(payload['workflow_run_id']),
                  operation=operation, payload=json.dumps(payload, allow_nan=False), digest=digest)
    async with tenant_transaction(values['tenant'], values['principal']) as conn:
        owner = (await conn.execute(text('SELECT requested_by_principal_id,status,cancellation_requested_at '
            'FROM workflow_runs WHERE id=:run FOR UPDATE'), values)).mappings().one()
        if str(owner['requested_by_principal_id']) != str(values['principal']):
            raise PermissionError('Model job principal differs from task submitter')
        if owner['status'] in {'failed','cancelled','timed_out','succeeded','cancelling'} or owner['cancellation_requested_at']:
            return {'status': 'cancelled'}
        if not await conn.scalar(text('SELECT 1 FROM provider_budget_policies WHERE workflow_run_id=:run'), values):
            # Runs admitted before this ledger existed have no auditable spend
            # baseline. Apply request limits prospectively; never claim a hard
            # currency guarantee for their already dispatched calls.
            from app.config import settings
            policy = freeze_policy(mode='requests', request_limit=settings.provider_budget_request_limit,
                                   month_request_limit=settings.provider_budget_tenant_month_request_limit)
            policy['legacy_admission'] = True
            await admit_provider_budget(conn, tenant_id=values['tenant'], workflow_id=values['run'], policy=policy)
        await conn.execute(text("""INSERT INTO model_jobs
            (id,tenant_id,principal_id,workflow_run_id,operation,payload,payload_hash)
            VALUES(:id,:tenant,:principal,:run,:operation,CAST(:payload AS json),:digest)
            ON CONFLICT(id) DO NOTHING"""), values)
        row = (await conn.execute(text('SELECT * FROM model_jobs WHERE id=:id'), values)).mappings().one()
        if row['payload_hash'] != digest or row['workflow_run_id'] != values['run']:
            raise ApplicationError('Model job input changed on replay', type='model_job_input_conflict', non_retryable=True)
        return {'status': row['status']}


async def read(request: dict) -> dict:
    p = request['payload']
    async with tenant_transaction(UUID(p['tenant_id']), UUID(p['principal_id'])) as conn:
        row = (await conn.execute(text('SELECT status,result,error FROM model_jobs WHERE id=:id '
            'AND workflow_run_id=:run AND principal_id=:principal'),
            dict(id=UUID(request['job_id']), run=UUID(p['workflow_run_id']), principal=UUID(p['principal_id'])))).mappings().one()
        return dict(row)


async def cancel(request: dict) -> dict:
    p = request['payload']
    async with tenant_transaction(UUID(p['tenant_id']), UUID(p['principal_id'])) as conn:
        await conn.execute(text("""UPDATE model_jobs SET cancel_requested=true,
            status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
            completed_at=CASE WHEN status='queued' THEN now() ELSE completed_at END
            WHERE id=:id AND workflow_run_id=:run AND principal_id=:principal
              AND status IN ('queued','running')"""),
            dict(id=UUID(request['job_id']), run=UUID(p['workflow_run_id']), principal=UUID(p['principal_id'])))
    return {'status': 'cancellation_requested'}


async def claim(operations: Collection[str] = DURABLE_OPERATIONS) -> dict | None:
    async with dispatcher() as conn:
        row = (await conn.execute(text("""WITH next AS (
            SELECT id FROM model_jobs WHERE operation=ANY(CAST(:operations AS text[]))
              AND ((status='queued' AND (lease_until IS NULL OR lease_until <= now()))
                   OR (status='running' AND lease_until < now()))
            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
        ) UPDATE model_jobs j SET status='running',generation=generation+1,
            lease_until=now()+(:lease * interval '1 second')
            FROM next WHERE j.id=next.id RETURNING j.*"""),
            {'lease': LEASE_SECONDS, 'operations': list(operations)})).mappings().one_or_none()
    if row and row['generation'] > 1:
        await PgProviderBudget(row).close_superseded_attempts()
    return dict(row) if row else None


async def renew(job: dict) -> bool:
    async with tenant_transaction(job['tenant_id'], job['principal_id']) as conn:
        return bool(await conn.scalar(text("""UPDATE model_jobs j
            SET lease_until=now()+(:lease * interval '1 second')
            WHERE j.id=:id AND j.generation=:generation AND j.status='running' AND NOT j.cancel_requested
              AND EXISTS(SELECT 1 FROM workflow_runs w WHERE w.id=j.workflow_run_id
                AND w.status NOT IN ('failed','cancelled','timed_out','succeeded','cancelling')
                AND w.cancellation_requested_at IS NULL)
            RETURNING j.id"""), {**job, 'lease': LEASE_SECONDS}))


async def finish(job: dict, *, status: str, result=None, error=None):
    async with tenant_transaction(job['tenant_id'], job['principal_id']) as conn:
        await conn.execute(text("""UPDATE model_jobs SET
            status=CASE WHEN cancel_requested THEN 'cancelled' ELSE :status END,
            result=CASE WHEN cancel_requested THEN NULL ELSE CAST(:result AS json) END,
            error=CASE WHEN cancel_requested THEN NULL ELSE CAST(:error AS json) END,
            lease_until=NULL,completed_at=now()
            WHERE id=:id AND generation=:generation AND status='running'"""),
            {**job, 'status': status, 'result': json.dumps(result, allow_nan=False),
             'error': json.dumps(error, allow_nan=False)})


async def _pause(job: dict, pause: ProviderPaused):
    """Delay the same job without occupying a runner, releasing its document or ending the child."""
    previous = job.get("error") or {}
    connection = pause.code == "provider_connection_wait"
    marker = dict(code=pause.code, logical_call_id=pause.logical_call_id, request_digest=pause.request_digest,
                  balance_rejected=pause.rejected or (previous.get("logical_call_id") == pause.logical_call_id
                                                      and previous.get("balance_rejected", False)),
                  connection_retried=connection or previous.get("connection_retried", False))
    async with tenant_transaction(job['tenant_id'], job['principal_id']) as conn:
        # Lock the parent first, as in other fenced writes. Respect cancellation
        # between the final provider attempt and this transition.
        await assert_model_execution_current(conn, ModelJobContext(job['id'], job['generation']))
        await conn.execute(text("""UPDATE model_jobs SET status='queued', error=CAST(:marker AS json),
            lease_until=now()+(:delay * interval '1 second') WHERE id=:id AND generation=:generation"""),
            {**job, 'marker': json.dumps(marker), 'delay': 15 if connection else 60})
        if previous != marker or pause.rejected:
            await append_workflow_event(conn, tenant_id=job['tenant_id'], workflow_id=job['workflow_run_id'],
                event_type='agent.provider.paused', payload={'operation': job['operation'], 'reason': pause.code})


async def execute(job: dict, operations: ModelHandlers, *, balance_restored: Callable[[], Awaitable[bool]] | None = None):
    """Run one fenced job. Cancellation closes the actual provider connection."""
    async def invoke():
        recover = job['operation'] in MODEL_OPERATIONS and (
            job['operation'] != 'agent_v2.judge_visual' or job['payload'].get('gate_mode') == 'required')
        context = model_job_context.set(ModelJobContext(job['id'], job['generation'],
                                                        recover_provider=recover, prior_pause=job.get('error')))
        usage = usage_context.set(UsageContext(job['tenant_id'],job['principal_id'],
            job['workflow_run_id'],job['operation'],job['generation']))
        budget = provider_budget_context.set(PgProviderBudget(job))
        try:
            if canonical_sha256({'operation':job['operation'],'payload':job['payload']}) != job['payload_hash']:
                raise ValueError('Model job payload integrity mismatch')
            # While the account is blocked, a poll should not reopen a document,
            # reconstruct prior tool turns or download the same four renders.
            marker = job.get('error') or {}
            if (marker.get('code') == 'provider_balance_wait' and balance_restored is not None
                    and not await balance_restored()):
                raise ProviderPaused(marker['code'], marker['logical_call_id'], marker['request_digest'])
            return await operations[job['operation']](job['payload'])
        finally:
            provider_budget_context.reset(budget)
            usage_context.reset(usage)
            model_job_context.reset(context)

    async def keep_lease():
        while True:
            if not await renew(job):
                return
            await asyncio.sleep(HEARTBEAT_SECONDS)

    if not await renew(job):
        await finish(job,status='cancelled')
        return
    work = asyncio.create_task(invoke())
    lease = asyncio.create_task(keep_lease())
    recovering = False
    try:
        done, _ = await asyncio.wait({work,lease},return_when=asyncio.FIRST_COMPLETED)
        if lease in done:
            # A lost lease or cancellation must stop the call before any retry.
            work.cancel()
            await asyncio.gather(work,return_exceptions=True)
            recovering = True
            lease.result()  # Preserve a real database failure for recovery.
            await finish(job,status='cancelled')
            return
        try:
            result = await work
        except ProviderPaused as pause:
            recovering = True
            await _pause(job, pause)
            return
        recovering = True
        await finish(job,status='succeeded',result=result)
    except asyncio.CancelledError:
        work.cancel()
        await asyncio.gather(work,return_exceptions=True)
        # Worker shutdown: release for recovery; user cancellation stays terminal.
        async with tenant_transaction(job['tenant_id'],job['principal_id']) as conn:
            await conn.execute(text("""UPDATE model_jobs SET
                status=CASE WHEN cancel_requested THEN 'cancelled' ELSE 'queued' END,lease_until=NULL
                WHERE id=:id AND generation=:generation AND status='running'"""),job)
        raise
    except Exception as exc:
        if recovering:
            # Losing database connectivity is not a failed model response.
            # Leave the fenced lease for takeover once the database recovers.
            raise
        error = {'code': getattr(exc,'type',None) or getattr(exc,'code',None) or type(exc).__name__,
                 'message': (exc.message if isinstance(exc,ApplicationError) else str(exc))[:4000],
                 'details': list(exc.details) if isinstance(exc,ApplicationError) else []}
        await finish(job,status='failed',error=error)
    finally:
        work.cancel()
        lease.cancel()
        await asyncio.gather(work,lease,return_exceptions=True)


async def run_model_jobs(operations: ModelHandlers, *, concurrency: int = 4,
                         balance_restored: Callable[[], Awaitable[bool]] | None = None):
    running: dict[asyncio.Task, str] = {}
    cad_operations = CAD_OPERATIONS.intersection(operations)
    # A mixed worker keeps one slot available for CAD even when model calls stall.
    model_limit = max(1, concurrency - 1) if cad_operations else concurrency
    settlements = asyncio.create_task(run_provider_settlements())
    try:
        while True:
            for task in tuple(running):
                if task.done():
                    del running[task]
                    if not task.cancelled() and task.exception():
                        exc = task.exception()
                        logger.error('Model job worker failed; expired lease will recover',
                                     exc_info=(type(exc),exc,exc.__traceback__))
            while len(running) < concurrency:
                model_count = sum(name in MODEL_OPERATIONS for name in running.values())
                eligible = operations.keys() if model_count < model_limit else cad_operations
                job = await claim(eligible)
                if job is None:
                    break
                running[asyncio.create_task(execute(job, operations, balance_restored=balance_restored))] = job['operation']
            await asyncio.sleep(0.5)
    finally:
        settlements.cancel()
        for task in running:
            task.cancel()
        await asyncio.gather(settlements,*running,return_exceptions=True)


@activity.defn(name='model_jobs.submit')
async def submit_activity(request: dict) -> dict:
    return await submit(request)


@activity.defn(name='model_jobs.read')
async def read_activity(request: dict) -> dict:
    return await read(request)


@activity.defn(name='model_jobs.cancel')
async def cancel_activity(request: dict) -> dict:
    return await cancel(request)
