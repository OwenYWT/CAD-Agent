"""Leased, versioned FreeCAD parameter observations without a staging manifest."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from sqlalchemy import text
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.config import settings
from app.contracts.native_references import NativeReferenceError, validate_catalog
from app.db import tenant_transaction
from app.domain.runs import StepStatus
from app.execution.backend import ExecutionBackend
from app.execution.canonical import canonical_sha256
from app.execution.contracts import (
    ArtifactInput, ExecutionSource, ExecutionSpec, ExecutionStatus, OutputDeclaration,
    ResourceLimits, RuntimeRequirement,
)
from app.freecad.parameter_probe import PROBE_KIND, RECEIPT_KIND, ProbeResult, ProbeSource
from app.object_store import download_object
from app.workflows.handlers.native_generation import load_probe_source
from app.services.run_state import complete_attempt, transition_step
from app.workflows.checkpoint_inputs import checkpoint_artifact, checkpoint_context, checkpoint_manifest
from app.workflows.execution_support import (
    mark_execution_failure, prepare_agent_execution_attempt, stored_execution_result,
    execution_identity, maintain_attempt_lease,
)
from app.workflows.inputs import agent_v2_request, payload_uuid
from app.workflows.revision_inputs import freecad_revision_artifact, freecad_revision_state


class _ProbeExecutionFailure(Exception):
    def __init__(self, result):
        self.result = result
        super().__init__(result.error.message if result.error else "Parameter probe failed")


def _invalid(message):
    return ApplicationError(message, type="freecad_probe_rejected", non_retryable=True)


async def _inputs(request, source, candidate_id):
    if source.checkpoint_id:
        manifest = await checkpoint_manifest(request, candidate_id, source.checkpoint_id)
        artifact = checkpoint_artifact(manifest, "fcstd")
        original = None
        if request.operation_context and request.operation_context.selection_context:
            original = await freecad_revision_state(request)
        state, _ = await checkpoint_context(request, candidate_id, source.checkpoint_id, original)
    elif request.operation == "modify":
        artifact = await freecad_revision_artifact(request, "fcstd")
        state = await freecad_revision_state(request)
    else:
        raise _invalid("A trial requires an existing document")
    if artifact["sha256"] != source.fcstd_sha256:
        raise _invalid("Probe source does not match the verified document")
    catalog = state.get("native_topology")
    if catalog is not None:
        try:
            catalog = validate_catalog(catalog, source.fcstd_sha256)
        except NativeReferenceError as exc:
            raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc
    return artifact, source.request.compile(state), catalog


def _observation(raw, source, digest):
    try:
        raw = ProbeResult.model_validate(raw).model_dump(mode="json", exclude_unset=True)
    except ValueError as exc:
        raise _invalid("Invalid parameter observation format") from exc
    results = raw["cases"]
    if (raw["source_hash"] != digest or raw["fcstd_sha256"] != source.fcstd_sha256
            or len(results) != len(source.request.cases)):
        raise _invalid("Probe result is not bound to its inputs")
    for i, result in enumerate(results):
        updates = source.request.cases[i].model_dump(mode="json")["updates"]
        if result["index"] != i or (result.get("parameter_id") is not None and
                                    result["parameter_id"] not in {u.get("parameter_id") for u in updates}):
            raise _invalid("Probe result case mismatch")
        if result["status"] == "observed":
            measurements = result["measurements"]
            paired = len(measurements) == 2 and all(m["status"] == "measured" for m in measurements)
            if ([m["object"] for m in measurements] != list(source.request.objects)
                    or paired != (result.get("minimum_distance_mm") is not None)
                    or paired != (result.get("interference_volume_mm3") is not None)):
                raise _invalid("Probe measurement target mismatch")
        result["updates"] = updates
    return {"schema_version": raw["schema_version"], "source_hash": digest, "cases": results,
            "base_fcstd_sha256": source.fcstd_sha256, "checkpoint_id": str(source.checkpoint_id) if source.checkpoint_id else None,
            "persisted": False, "engineering_validation": "pending"}


async def _run(backend, request, payload, source, attempt, step, directory):
    artifact, cases, catalog = await _inputs(request, source, payload_uuid(payload, "candidate_build_id"))
    path = directory / "base.FCStd"
    download = await download_object(artifact["object_key"], path)
    if download["sha256"] != source.fcstd_sha256 or download["size_bytes"] != artifact["size_bytes"]:
        raise _invalid("Trial document failed integrity check")
    digest = payload["source_hash"]
    context = request.operation_context
    revision = (context.source_candidate_revision_id if context else None) or request.expected_base_revision_id
    code = json.dumps({
        "schema_version": "mcad-capability-task.v1", "capability": "freecad",
        "operation": "parameter_probe", "inputs": {"base": path.name},
        "params": {"schema_version": PROBE_KIND, "fcstd_sha256": source.fcstd_sha256,
                   "expected_revision_id": str(revision), "native_topology": catalog,
                   "source_hash": digest, "cases": cases, "objects": source.request.objects},
    }, allow_nan=False, sort_keys=True)
    snapshot = await asyncio.to_thread(backend.runtime_snapshot)
    spec = ExecutionSpec(
        execution_attempt_id=str(attempt), workflow_run_id=str(request.workflow_run_id),
        step_run_id=str(step), tenant_id=str(request.tenant_id), project_id=str(request.project_id),
        expected_base_revision_id=str(request.expected_base_revision_id),
        idempotency_key=f"agent-v2:probe:{attempt}:{digest}", capability="mcad.freecad",
        operation="parameter_probe", mode="3d",
        source=ExecutionSource(language="json", code=code, sha256=hashlib.sha256(code.encode()).hexdigest()),
        inputs=(ArtifactInput(artifact_id="base", filename=path.name, sha256=source.fcstd_sha256,
                              size_bytes=artifact["size_bytes"], media_type=artifact["content_type"]),),
        outputs=tuple(OutputDeclaration(name=name, media_type="application/json", max_size_bytes=limit)
                      for name, limit in (("probe", 128 * 1024), ("capability-result", 2 * 1024 * 1024))),
        runtime=RuntimeRequirement(image_digest=snapshot.image_digest, platform=snapshot.platform,
                                   sandbox_tier="ephemeral-job"),
        # The runtime also applies the file limit to container setup and FreeCAD scratch
        # files. Keep its default, and bound the two returned files above.
        limits=ResourceLimits.from_configured_memory(settings.sandbox_memory_limit, timeout_seconds=90,
            memory_bytes=1536 * 1024 * 1024, cpu_millis=2000, pids=512),
    )
    outcome = await backend.execute(spec, materialized_inputs={"base": path})
    try:
        if activity.in_activity() and activity.is_cancelled():
            raise asyncio.CancelledError
        if outcome.result.status != ExecutionStatus.SUCCEEDED:
            raise _ProbeExecutionFailure(outcome.result)
        raw = json.loads(outcome.files["probe"].read_text(encoding="utf-8"))
        return _observation(raw, source, digest)
    finally:
        if outcome.work_dir is not None:
            shutil.rmtree(outcome.work_dir, ignore_errors=True)


def _receipt(result, step_key):
    """The measured arrays stay on the fenced attempt. Temporal only needs this reference."""
    observation = result["observation"]
    return {"status": "observed", "attempt_id": result["attempt_id"], "receipt": {
        "schema_version": RECEIPT_KIND, "attempt_id": result["attempt_id"], "step_key": step_key,
        "source_hash": observation["source_hash"], "observation_sha256": canonical_sha256(observation),
    }}


async def agent_probe_freecad(payload: dict, *, backend: ExecutionBackend) -> dict:
    request = agent_v2_request(payload)
    if (not payload.get("native_feedback_v1") or not payload.get("checkpoint_enabled")
            or request.structured_modification or request.revision_restore
            or request.operation_context and request.operation_context.native_import):
        raise _invalid("Trials are only allowed in versioned modeling turns")
    workflow_id, tenant = request.workflow_run_id, request.tenant_id
    key = payload["step"]["step_key"]
    async with tenant_transaction(tenant, request.principal_id) as conn:
        source = await load_probe_source(conn, request, payload)
        stored = await stored_execution_result(conn, workflow_id=workflow_id, step_key=key)
        if stored:
            observed = stored.get("observation") or {}
            if (observed.get("source_hash") != payload["source_hash"] or
                    observed.get("base_fcstd_sha256") != source.fcstd_sha256):
                raise _invalid("Stored observation is not bound to this trial")
            return _receipt(stored, key)
        head = await conn.scalar(text("SELECT head_revision_id FROM project_branches "
            "WHERE tenant_id=:tenant AND project_id=:project AND id=:branch"),
            {"tenant": tenant, "project": request.project_id, "branch": request.branch_id})
        if head != source.revision_id:
            raise _invalid("Trial revision is no longer the branch head")
    attempt, step, token, generation = await prepare_agent_execution_attempt(
        payload, temporal_attempt=execution_identity().attempt)
    lease = dict(lease_token=token, lease_generation=generation)
    try:
        async with maintain_attempt_lease(tenant_id=tenant, principal_id=request.principal_id,
                                           attempt_id=attempt, **lease):
            with tempfile.TemporaryDirectory(prefix="freecad-probe-") as directory:
                observation = await _run(backend, request, payload, source, attempt, step, Path(directory))
        result = {"status": "observed", "attempt_id": str(attempt), "observation": observation}
        async with tenant_transaction(tenant, request.principal_id) as conn:
            await complete_attempt(conn, attempt, **lease, result_payload=result)
            await transition_step(conn, step, expected=StepStatus.RUNNING, target=StepStatus.SUCCEEDED)
        return _receipt(result, key)
    except _ProbeExecutionFailure as exc:
        error = exc.result.error
        code = error.code if error else "freecad_probe_failed"
        await mark_execution_failure(payload, attempt_id=attempt, step_id=step,
            status=exc.result.status, error_code=code, error_message=str(exc), error=error)
        raise ApplicationError(str(exc), type=code, non_retryable=not (error and error.retryable)) from exc
    except (Exception, asyncio.CancelledError) as exc:
        cancelled = isinstance(exc, asyncio.CancelledError)
        await mark_execution_failure(payload, attempt_id=attempt, step_id=step,
            status=ExecutionStatus.CANCELLED if cancelled else ExecutionStatus.FAILED,
            error_code=getattr(exc, "type", None) or "freecad_probe_failed", error_message=str(exc)[:2000])
        raise
