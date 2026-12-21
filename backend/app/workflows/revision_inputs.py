"""Revision inputs shared by narrow activity handlers."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID
from sqlalchemy import text
from temporalio.exceptions import ApplicationError
from app.db import tenant_transaction
from app.execution.contracts import ArtifactInput
from app.freecad.contracts import FreeCADOperationPlan
from app.object_store import download_object, get_object
from app.repositories.artifacts import committed_artifact_for_revision
from app.models.workflow_requests import (McadAgentWorkflowV2Request)

def _revision_restore_operation_plan(request: McadAgentWorkflowV2Request) -> FreeCADOperationPlan:
    restore = request.revision_restore
    if restore is None:
        raise ValueError("revision restore source is required")
    prefix = f"restore-{restore.source_revision_id.hex}"
    return FreeCADOperationPlan.model_validate({
        "operations": [
            {"op_id": f"{prefix}-inspect", "action": "document.inspect", "args": {}},
            {"op_id": f"{prefix}-export", "action": "document.export", "args": {
                "formats": list(dict.fromkeys(("fcstd", *request.output_formats))),
                "basename": "model",
            }},
        ],
    })


async def freecad_revision_artifact(request: McadAgentWorkflowV2Request, artifact_kind: str) -> dict[str, Any]:
    async with tenant_transaction(
        request.tenant_id,
        request.principal_id,
    ) as connection:
        artifact = await committed_artifact_for_revision(
            connection,
            tenant_id=request.tenant_id,
            project_id=request.project_id,
            revision_id=(
                request.revision_restore.source_revision_id
                if request.revision_restore else request.operation_context.source_candidate_revision_id
                if request.operation_context and request.operation_context.source_candidate_revision_id else request.expected_base_revision_id
            ),
            artifact_kind=artifact_kind,
        )
    if artifact is None:
        raise ApplicationError(
            f"base revision has no {artifact_kind} artifact",
            type=f"agent_freecad_base_{artifact_kind}_missing",
            non_retryable=True,
        )
    if request.revision_restore is not None and artifact_kind == "fcstd" and (
        artifact["id"] != request.revision_restore.source_artifact_id
        or str(artifact["sha256"]) != request.revision_restore.source_sha256
    ):
        raise ApplicationError(
            "historical FCStd artifact identity differs from the accepted restore request",
            type="revision_restore_source_changed", non_retryable=True,
        )
    context = request.operation_context
    if context and context.source_candidate_revision_id and artifact_kind == "fcstd" and (
            artifact['id'] != context.base_source_id or artifact['sha256'] != context.base_source_sha256):
        raise ValueError('候选检查点完整性身份不匹配')
    return artifact


async def revision_projection(request: McadAgentWorkflowV2Request) -> dict[str, Any]:
    return await _verified_projection(await freecad_revision_artifact(request, "state"))


async def review_base_projection(request: McadAgentWorkflowV2Request) -> dict[str, Any] | None:
    """Review against the submitted branch head even for replacement designs and restores."""
    async with tenant_transaction(request.tenant_id, request.principal_id) as conn:
        identity = dict(tenant_id=request.tenant_id, project_id=request.project_id,
                        revision_id=request.expected_base_revision_id)
        artifact = await committed_artifact_for_revision(conn, **identity, artifact_kind="state")
        if artifact is None:
            empty = await conn.scalar(text("""
                SELECT kind='initial' AND manifest->>'state'='empty'
                FROM project_revisions
                WHERE id=:revision_id AND project_id=:project_id AND tenant_id=:tenant_id
            """), identity)
            return {} if empty else None
    return await _verified_projection(artifact)


async def _verified_projection(artifact: dict[str, Any]) -> dict[str, Any]:
    payload = await get_object(str(artifact["object_key"]))
    if (
        len(payload) != int(artifact["size_bytes"])
        or hashlib.sha256(payload).hexdigest() != str(artifact["sha256"])
    ):
        raise ApplicationError(
            "base revision state artifact failed integrity verification",
            type="agent_freecad_base_state_rejected",
            non_retryable=True,
        )
    try:
        state = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApplicationError(
            "base revision state artifact is not valid JSON",
            type="agent_freecad_base_state_invalid",
            non_retryable=True,
        ) from exc
    if not isinstance(state, dict) or state.get("schema_version") not in {
        "freecad-state.v1",
        "freecad-state.v2",
    }:
        raise ApplicationError(
            "base revision state artifact has an unsupported schema",
            type="agent_freecad_base_state_invalid",
            non_retryable=True,
        )
    return state


async def material_parent_step(conn, request: McadAgentWorkflowV2Request):
    """Resolve the previous material reference without accepting a model-selected artifact."""
    if (request.operation != 'modify' or request.revision_restore
            or request.operation_context and request.operation_context.source_candidate_revision_id):
        return None
    parent = await conn.scalar(text("""
        SELECT p.id FROM project_revisions r JOIN project_revisions p
          ON p.id=r.parent_revision_id AND p.branch_id=r.branch_id
          AND p.tenant_id=r.tenant_id AND p.project_id=r.project_id
        WHERE r.id=:rev AND r.tenant_id=:tenant AND r.project_id=:project AND r.branch_id=:branch
    """), dict(rev=request.expected_base_revision_id, tenant=request.tenant_id,
               project=request.project_id, branch=request.branch_id))
    if parent:
        return await committed_artifact_for_revision(conn, tenant_id=request.tenant_id,
            project_id=request.project_id, revision_id=parent, artifact_kind='step')


async def freecad_revision_state(request: McadAgentWorkflowV2Request) -> dict[str, Any]:
    artifact = await freecad_revision_artifact(request, "state")
    state = await _verified_projection(artifact)
    source_revision = (request.revision_restore.source_revision_id if request.revision_restore else
                       request.operation_context.source_candidate_revision_id if request.operation_context and request.operation_context.source_candidate_revision_id else
                       request.expected_base_revision_id)
    # Freeze user-authored meaning at submission time; retries must not read
    # a later collaborator's annotation into an already accepted operation.
    async with tenant_transaction(request.tenant_id, request.principal_id) as conn:
        from app.services.revision_validation import revision_dfm_summary
        state = {**state, "revision_id": str(source_revision),
                 "dfm_summary": await revision_dfm_summary(conn, request.branch_id, source_revision)}
        review = await conn.scalar(text("""
            SELECT manifest #> '{validation,native_review}' FROM project_revisions
            WHERE id=:rev AND branch_id=:branch AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(manifest->'artifacts') a
                WHERE a->>'artifact_kind'='state' AND a->>'sha256'=:sha)
        """), {"rev": source_revision, "branch": request.branch_id, "sha": artifact["sha256"]})
        if review and review.get('comparable'):
            state['last_native_edits'] = [
                {key: obj[key] for key in ('object', 'parameters', 'omitted_parameters', 'constraint_changes') if key in obj}
                for obj in review['objects'] if obj['change'] == 'modified'
                and (obj.get('parameters') or obj.get('constraint_changes'))]
            if state['last_native_edits'] and not request.structured_modification:
                parent = await material_parent_step(conn, request)
                if parent:
                    state['material_parent_revision_id'] = str(parent['revision_id'])
        annotations = await conn.scalar(text("SELECT arguments->'_feature_annotations' FROM cad_operations WHERE id=:id"),
                                        {"id": request.workflow_run_id})
        references = await conn.scalar(text("SELECT arguments->'_engineering_evidence' FROM cad_operations WHERE id=:id"),
                                       {"id": request.workflow_run_id})
        selection = await conn.scalar(text("SELECT arguments->'_selection_context' FROM cad_operations WHERE id=:id"),
                                      {"id": request.workflow_run_id})
        if request.operation_context and request.operation_context.selection_context:
            if not selection or selection.get("parameter_state_sha256") != str(artifact["sha256"]):
                raise ValueError("冻结的选择与原生检查点不一致")
            state = {**state, "selection_context": selection}
        if references and source_revision == request.expected_base_revision_id:
            from app.services.engineering_evidence import verified_engineering_context
            state = {**state, 'engineering_evidence': await verified_engineering_context(conn, references,
                request.branch_id, request.expected_base_revision_id)}
    if annotations:
        known_names = {obj.get('name') for obj in state.get('objects', [])}
        state = {**state, "feature_annotations": [item for item in annotations if item.get('kernel_name') in known_names]}
    from app.freecad.reference_geometry import normalize_reference_state
    return normalize_reference_state(state)


async def _agent_validation_input(*, request: McadAgentWorkflowV2Request, candidate_build_id: UUID, manifest_id: UUID, temp_dir: Path, preferred_format: str='stl') -> tuple[dict[str, Any], ArtifactInput, dict[str, Path]]:
    async with tenant_transaction(
        request.tenant_id,
        request.principal_id,
    ) as connection:
        row = (
            await connection.execute(
                text(
                    """
                    SELECT manifest FROM agent_staging_manifests
                    WHERE tenant_id=:tenant_id
                      AND candidate_build_id=:candidate_build_id
                      AND workflow_run_id=:workflow_id AND id=:manifest_id
                      AND status='accepted'
                    """
                ),
                {
                    "tenant_id": request.tenant_id,
                    "candidate_build_id": candidate_build_id,
                    "workflow_id": request.workflow_run_id,
                    "manifest_id": manifest_id,
                },
            )
        ).mappings().one_or_none()
    if row is None:
        raise ApplicationError(
            "validation manifest is missing or not accepted",
            type="agent_validation_manifest_missing",
            non_retryable=True,
        )
    manifest = dict(row["manifest"])
    candidates = [
        dict(item)
        for item in manifest.get("outputs") or ()
        if str(item.get("format") or "").lower() in {"stl", "step"}
    ]
    if not any(item['format'] == preferred_format for item in candidates):
        candidates.extend(dict(item) for item in manifest.get('verification_outputs', ())
                          if item.get('format') == preferred_format)
    if not candidates:
        raise ApplicationError(
            "visual/DFM validation requires an STL or STEP output",
            type="agent_validation_model_missing",
            non_retryable=True,
        )
    item = next(
        (value for value in candidates if value["format"] == preferred_format),
        candidates[0],
    )
    model_format = str(item["format"]).lower()
    path = temp_dir / f"validation-model.{model_format}"
    downloaded = await download_object(str(item["object_key"]), path)
    if (
        downloaded["sha256"] != str(item["sha256"])
        or downloaded["size_bytes"] != int(item["size_bytes"])
    ):
        raise ApplicationError(
            "validation input object failed integrity verification",
            type="agent_validation_input_rejected",
            non_retryable=True,
        )
    artifact_id = f"{manifest_id}:model"
    declaration = ArtifactInput(
        artifact_id=artifact_id,
        filename=path.name,
        sha256=str(item["sha256"]),
        size_bytes=int(item["size_bytes"]),
        media_type=str(item["content_type"]),
    )
    return manifest, declaration, {artifact_id: path}


# Older handlers still import these names.
_freecad_revision_artifact = freecad_revision_artifact
_freecad_revision_state = freecad_revision_state
