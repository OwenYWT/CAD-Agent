"""One PostgreSQL snapshot of a submitter's V2 cohort, without prompts or replies."""
from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from app.db import tenant_transaction


async def reliability_report(tenant_id: UUID, principal_id: UUID, start: datetime, end: datetime) -> dict:
    """Select submissions in [start, end). Follow their jobs to the time of the query."""
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("Provide an increasing range with time zones")
    async with tenant_transaction(tenant_id, principal_id) as conn:
        await conn.execute(text("SET LOCAL statement_timeout = '15s'"))
        return await conn.scalar(_REPORT, dict(tenant=tenant_id, principal=principal_id, start=start, end=end))


# An attempt is counted from the dispatch claim, not the pre-dispatch reservation.
# An unknown claim may have reached the provider. A reply is not a CAD verdict.
_REPORT = text("""
WITH runs AS (
    SELECT id, status, error_code, kind,
        CASE WHEN request_payload->'operation_context'->>'native_import' IS NOT NULL THEN 'import'
             WHEN request_payload->>'revision_restore' IS NOT NULL THEN 'restore'
             WHEN request_payload->>'structured_modification' IS NOT NULL THEN 'structured'
             ELSE 'agent' END AS input_type
    FROM workflow_runs
    WHERE tenant_id=:tenant AND requested_by_principal_id=:principal
      AND created_at>=:start AND created_at<:end
      AND kind IN ('mcad.agent.v2.generate', 'mcad.agent.v2.modify')
), jobs AS (
    SELECT r.kind, r.input_type, j.operation, j.id, j.workflow_run_id, j.status, j.generation,
           CASE WHEN j.status='queued' THEN j.error->>'code' END AS waiting_for
    FROM runs r JOIN model_jobs j ON j.workflow_run_id=r.id
), dispatches AS (
    SELECT j.kind, j.input_type, j.operation, b.model_job_id, b.logical_call_id, b.request_digest,
           row_number() OVER (PARTITION BY b.model_job_id, b.logical_call_id, b.request_digest
                              ORDER BY b.generation, b.attempt) AS n,
           b.response IS NOT NULL AS replied, b.receipt->>'model' AS response_model,
           b.receipt->>'finish_reason' AS finish_reason,
           e.evidence->'diagnostics'->'transport'->>'failure_phase' AS failure_phase,
           e.evidence->'diagnostics'->>'http_status' AS http_status
    FROM jobs j JOIN provider_budget_reservations b ON b.model_job_id=j.id
    JOIN provider_budget_events c ON c.reservation_id=b.id AND c.event_type='dispatch_claimed'
    LEFT JOIN provider_budget_events e ON e.reservation_id=b.id AND e.event_type IN ('released_unsent', 'unknown')
), logical AS (
    SELECT kind, input_type, operation, model_job_id, logical_call_id, request_digest,
           count(*) AS attempts, min(n) FILTER (WHERE replied) AS first_reply,
           bool_or(n=1 AND failure_phase='connection.start_tls.failed') AS first_tls_failed,
           count(*) FILTER (WHERE http_status='402') AS quota_errors,
           count(*) FILTER (WHERE finish_reason='length') AS truncated,
           max(response_model) AS response_model
    FROM dispatches GROUP BY kind, input_type, operation, model_job_id, logical_call_id, request_digest
), provider AS (
    SELECT kind, input_type, operation, count(*) AS calls, sum(attempts) AS dispatch_claims,
           count(*) FILTER (WHERE first_reply=1) AS first_replies,
           count(*) FILTER (WHERE attempts>1) AS retried,
           count(*) FILTER (WHERE first_reply>1) AS retry_replies,
           count(*) FILTER (WHERE first_reply IS NULL) AS no_reply,
           count(*) FILTER (WHERE first_tls_failed) AS first_tls_failures,
           sum(quota_errors) AS http_402, sum(truncated) AS truncated,
           array_agg(DISTINCT response_model ORDER BY response_model)
               FILTER (WHERE response_model IS NOT NULL) AS response_models
    FROM logical GROUP BY kind, input_type, operation
), stages AS (
    SELECT kind, input_type, operation, status, waiting_for, count(*) AS jobs,
           count(DISTINCT workflow_run_id) AS tasks, count(*) FILTER (WHERE generation>1) AS reclaimed
    FROM jobs GROUP BY kind, input_type, operation, status, waiting_for
), steps AS (
    SELECT r.kind, r.input_type, s.kind AS step, s.status, count(*) AS steps,
           count(DISTINCT r.id) AS tasks
    FROM runs r JOIN step_runs s ON s.workflow_run_id=r.id GROUP BY r.kind, r.input_type, s.kind, s.status
), gates AS (
    SELECT r.kind, r.input_type, e.gate, e.mode, e.outcome, count(*) AS verdicts, count(DISTINCT r.id) AS tasks
    FROM runs r JOIN agent_validation_evidence e ON e.workflow_run_id=r.id
    GROUP BY r.kind, r.input_type, e.gate, e.mode, e.outcome
), results AS (
    SELECT r.kind, r.input_type, r.status, r.error_code, count(*) AS tasks,
           count(*) FILTER (WHERE r.status='succeeded' AND EXISTS
               (SELECT 1 FROM change_sets c WHERE c.source_workflow_run_id=r.id)) AS delivered_for_review,
           count(*) FILTER (WHERE EXISTS (SELECT 1 FROM change_sets c WHERE c.source_workflow_run_id=r.id
               AND c.status='committed')) AS committed
    FROM runs r GROUP BY r.kind, r.input_type, r.status, r.error_code
)
SELECT jsonb_build_object('observed_at', now(), 'start', CAST(:start AS timestamptz), 'end', CAST(:end AS timestamptz),
    'provider', COALESCE((SELECT jsonb_agg(p ORDER BY kind, input_type, operation) FROM provider p), '[]'),
    'stages', COALESCE((SELECT jsonb_agg(j ORDER BY kind, input_type, operation, status, waiting_for) FROM stages j), '[]'),
    'steps', COALESCE((SELECT jsonb_agg(s ORDER BY kind, input_type, step, status) FROM steps s), '[]'),
    'gates', COALESCE((SELECT jsonb_agg(g ORDER BY kind, input_type, gate, mode, outcome) FROM gates g), '[]'),
    'results', COALESCE((SELECT jsonb_agg(r ORDER BY kind, input_type, status, error_code) FROM results r), '[]'))
""")
