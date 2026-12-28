"""Real Temporal + PostgreSQL + MinIO + Podman MCAD workflow tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import socket
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from temporalio.client import WorkflowFailureError

from app.config import settings
from app.agent.assembly_planner import AssemblyPart, AssemblyPlan
from app.agent.durable_planner import DurableAgentPlanner
from app.agent.durable_repair import DurableRepairResult
from app.validation.durable_visual import DurableVisualReport, VisualJudgment
from app.agent.multi_step import BuildPhase, BuildPlan, BuildStep
from app.db import close_database, get_database_engine, tenant_transaction
from app.domain.identity import user_principal
from app.execution.composition import get_execution_backend
from tests.native_execution_adapter import CapabilityExecutionAdapter
from app.execution.contracts import ExecutionStatus
from app.object_store import delete_object, get_object, reset_object_store_client
from app.services.event_relay import (
    get_change_set_detail,
    get_task_snapshot,
    read_task_events,
)
from app.repositories.identity import ensure_principal
from app.repositories.projects import create_project
from app.repositories.revisions import (
    compare_and_swap_branch_head,
    create_candidate_change_set,
    create_initial_branch,
)
from app.services.change_sets import accept_change_set, commit_change_set
from app.temporal_client import get_temporal_client, reset_temporal_client
from app.workers.workflow_worker import (
    build_agent_v2_workflow_worker,
    build_workflow_worker,
)
from app.workflows.modeling import SourceGenerationResult
from app.workflows.modeling import DurableModelingSourceGenerator
from app.workflows.temporal import (
    McadAgentWorkflowV2Request,
    McadExecutionRequest,
    cancel_mcad_workflow,
    confirm_mcad_workflow,
    start_mcad_workflow,
    temporal_agent_v2_workflow_id,
)


REAL_FREECAD_AGENT = os.environ.get("CAD_AGENT_TEST_REAL_FREECAD_AGENT") == "1"


ROOT = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.environ.get("CAD_AGENT_TEST_DATABASE_URL", "")
RUN_EXTERNAL = (
    os.environ.get("CAD_AGENT_TEST_OBJECT_STORE") == "1"
    and os.environ.get("CAD_AGENT_TEST_TEMPORAL") == "1"
    and bool(os.environ.get("TEMPORAL_TARGET"))
)
pytestmark = [
    pytest.mark.skipif(
        not TEST_DATABASE_URL or not RUN_EXTERNAL,
        reason="real PostgreSQL, MinIO, Temporal, and Podman are required",
    ),
    pytest.mark.slow,
]


@pytest.fixture(autouse=True)
def provider_credentials_are_scoped_to_live_cases(request, monkeypatch):
    live = {
        "test_agent_v2_real_freecad_generation_validation_seal_and_commit",
        "test_agent_v2_real_visual_provider_persists_provenance",
        "test_agent_v2_real_repair_provider_persists_provenance_and_attempt",
        "test_agent_v2_real_planner_retriever_codegen_and_execution_provenance",
        "test_agent_v2_live_freecad_tools_contract",
        "test_agent_v2_live_freecad_checkpoint_contract",
        "test_live_durable_three_edit_trajectory",
    }
    if REAL_FREECAD_AGENT and os.environ.get('CAD_CONSTRAINT_LIVE_REPAIR') == '1':
        live.add('test_constraint_patch_incident_full_chain_and_owned_evidence')
    if request.node.originalname not in live:
        # The same invocation may include live-provider and controlled cases.
        # Credentials must not silently change assertions in controlled cases.
        monkeypatch.setattr(settings, "deepseek_api_key", None)


@pytest.fixture(autouse=True)
def legacy_cadquery_history(request, monkeypatch):
    """Exercise the retained pre-cutover source-code history explicitly.

    These fixtures inject CadQuery codegen/repair providers. New 3D generation
    intentionally selects FreeCAD, so running them as a new policy history no
    longer reaches their fault-injection boundary. Only the old Temporal patch
    decision is controlled; execution, fencing, artifacts and recovery stay real.
    New-policy FreeCAD is covered by the fused test and live HTTP/browser suite.
    """
    source_history_tests = {
        "test_agent_v2_confirmed_plan_seals_reviewable_candidate",
        "test_agent_v2_real_visual_provider_persists_provenance",
        "test_agent_v2_visual_mismatch_repairs_and_revalidates_geometry",
        "test_agent_v2_user_code_failure_creates_durable_repair_attempt",
        "test_agent_v2_geometry_failure_repairs_and_revalidates_new_manifest",
        "test_agent_v2_repeated_repair_failure_stops_without_second_llm_call",
        "test_agent_v2_complex_steps_survive_worker_restart_without_regeneration",
        "test_agent_v2_real_repair_provider_persists_provenance_and_attempt",
        "test_agent_v2_real_planner_retriever_codegen_and_execution_provenance",
    }
    legacy_validation_tests = source_history_tests | {
        "test_agent_v2_assembly_executes_parts_then_combine_with_source_edges",
        "test_repaired_assembly_binds_bom_to_sealed_geometry",
    }
    legacy_requirement_tests = legacy_validation_tests | {
        "test_optional_assembly_optimization_rechecks_bom_before_sealing",
        "test_agent_v2_plan_waits_before_candidate_source_or_execution",
        "test_agent_v2_assembly_partial_failure_preserves_successful_part",
        "test_agent_v2_assembly_cancel_stops_active_parts_before_execution",
    }
    if request.node.originalname not in legacy_requirement_tests:
        return
    from temporalio import workflow

    original = workflow.patched

    def legacy_patch(change_id):
        if change_id in {'agent-v2-engineering-acceptance-v1','agent-v2-final-solid-acceptance-v1'}:
            return False
        # Retain one genuine pre-model-job command history for the replay gate.
        # Other V2 cases keep the new child-workflow path enabled.
        if change_id == "agent-v2-model-jobs-v1" and request.node.originalname == "test_agent_v2_confirmed_plan_seals_reviewable_candidate":
            return False
        if change_id == "agent-v2-backend-policy-v1" and request.node.originalname in source_history_tests:
            return False
        if change_id == "agent-v2-validation-repair-v2" and request.node.originalname in legacy_validation_tests:
            return False
        return original(change_id)

    monkeypatch.setattr(workflow, "patched", legacy_patch)


@pytest.fixture(scope="module", autouse=True)
def migrated_database():
    if not TEST_DATABASE_URL or not RUN_EXTERNAL:
        yield
        return
    settings.database_url = TEST_DATABASE_URL
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.upgrade(config, "head")
    yield


@pytest_asyncio.fixture(scope="module", autouse=True, loop_scope="module")
async def external_lifecycle(migrated_database):
    if not TEST_DATABASE_URL or not RUN_EXTERNAL:
        yield
        return
    original = {
        "database_url": settings.database_url,
        "temporal_target": settings.temporal_target,
        "sandbox_runtime": settings.sandbox_runtime,
        "sandbox_command": settings.sandbox_command,
        "sandbox_image": settings.sandbox_image,
        "deepseek_api_key": settings.deepseek_api_key,
        "vision_model": settings.vision_model,
    }
    settings.database_url = TEST_DATABASE_URL
    settings.temporal_target = os.environ["TEMPORAL_TARGET"]
    settings.sandbox_runtime = os.environ.get("SANDBOX_RUNTIME", "podman")
    settings.sandbox_command = os.environ.get("SANDBOX_COMMAND", "podman")
    settings.sandbox_image = os.environ.get(
        "SANDBOX_IMAGE",
        "localhost/cad-agent-sandbox:m0-unified",
    )
    real_provider = (
        REAL_FREECAD_AGENT
        or os.environ.get("CAD_AGENT_TEST_REAL_LLM") == "1"
        or os.environ.get("CAD_AGENT_TEST_REAL_VISION") == "1"
    )
    if real_provider:
        settings.deepseek_api_key = os.environ.get(
            "DEEPSEEK_API_KEY",
            settings.deepseek_api_key,
        )
        settings.vision_model = os.environ.get(
            "VISION_MODEL",
            settings.vision_model,
        )
    else:
        # These tests intentionally cover durable orchestration without external
        # provider calls. Keep them hermetic regardless of the pytest cwd or a
        # developer's local backend/.env.
        settings.deepseek_api_key = None
    reset_temporal_client()
    reset_object_store_client()
    get_execution_backend.cache_clear()
    yield
    await close_database()
    reset_temporal_client()
    reset_object_store_client()
    get_execution_backend.cache_clear()
    for key, value in original.items():
        setattr(settings, key, value)


@pytest_asyncio.fixture(autouse=True, loop_scope="module")
async def clean_control_plane():
    if not TEST_DATABASE_URL or not RUN_EXTERNAL:
        yield
        return
    async def clean() -> None:
        async with get_database_engine().begin() as connection:
            object_keys = list(
                (
                    await connection.execute(
                        text(
                            "SELECT object_key FROM artifacts "
                            "UNION SELECT staging_object_key FROM artifact_uploads"
                        )
                    )
                ).scalars()
            )
            staging_keys = list(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT output->>'object_key'
                            FROM agent_staging_manifests,
                                 jsonb_array_elements(COALESCE(manifest->'outputs','[]'::jsonb)
                                     || COALESCE(manifest->'verification_outputs','[]'::jsonb)) output
                            """
                        )
                    )
                ).scalars()
            )
            evidence_keys = list(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT render->>'object_key'
                            FROM agent_validation_evidence
                            CROSS JOIN LATERAL jsonb_array_elements(
                                COALESCE(evidence->'renders', '[]'::jsonb)
                            ) render
                            UNION
                            SELECT evidence->'report_artifact'->>'object_key'
                            FROM agent_validation_evidence
                            WHERE evidence ? 'report_artifact'
                            """
                        )
                    )
                ).scalars()
            )
        for key in [*object_keys, *staging_keys, *evidence_keys]:
            if key:
                await delete_object(key)
        async with get_database_engine().begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE artifacts, artifact_uploads, change_sets, "
                    "project_revisions, project_branches, outbox_messages, "
                    "task_events, execution_attempts, step_runs, workflow_runs, "
                    "usage_meter_entries, audit_records, project_memberships, "
                    "projects, tenant_memberships, principals, tenants CASCADE"
                )
            )

    # A failed/timed-out test may leave a Temporal history retrying after its
    # relational fixture is cleared. Never let the next test consume that work.
    queues = (settings.temporal_task_queue, settings.temporal_agent_v2_task_queue)
    suffix = uuid4().hex[:12]
    settings.temporal_task_queue = f"{queues[0]}-{suffix}"
    settings.temporal_agent_v2_task_queue = f"{queues[1]}-{suffix}"
    await clean()
    try:
        yield
    finally:
        if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
            from pathlib import Path
            retained=Path(os.environ['CAD_AGENT_TEST_EVIDENCE_DIR'])/('run-'+suffix)
            retained.mkdir(parents=True,exist_ok=True)
            async with get_database_engine().connect() as connection:
                diagnostics={}
                for table in ('workflow_runs','step_runs','agent_validation_evidence','llm_calls'):
                    diagnostics[table]=[dict(row) for row in (await connection.execute(text('SELECT * FROM '+table))).mappings()]
                artifacts=[dict(row) for row in (await connection.execute(text('SELECT artifact_kind,object_key,sha256 FROM artifacts'))).mappings()]
            (retained/'diagnostics.json').write_text(json.dumps(diagnostics,ensure_ascii=False,default=str,indent=2))
            for artifact in artifacts:
                if artifact['artifact_kind'] in {'fcstd','step','state'}:
                    (retained/(artifact['sha256']+'.'+artifact['artifact_kind'])).write_bytes(await get_object(artifact['object_key']))
        await clean()
        settings.temporal_task_queue, settings.temporal_agent_v2_task_queue = queues


async def _seed_project(label: str):
    owner = user_principal(f"temporal-{label}-{uuid4()}")
    project_id = uuid4()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
        await ensure_principal(connection, owner)
        await create_project(
            connection,
            project_id=project_id,
            tenant_id=owner.tenant_id,
            creator_principal_id=owner.principal_id,
            name=f"Temporal {label}",
            slug=f"temporal-{project_id.hex[:12]}",
        )
        initial = await create_initial_branch(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            created_by_principal_id=owner.principal_id,
            branch_name="main",
            initial_manifest={"state": "empty"},
        )
    return owner, project_id, initial


async def _wait_for_status(owner, workflow_id, expected: set[str], timeout=30):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with tenant_transaction(
            owner.tenant_id,
            owner.principal_id,
        ) as connection:
            status = await connection.scalar(
                text("SELECT status FROM workflow_runs WHERE id=:id"),
                {"id": workflow_id},
            )
        if status in expected:
            return status
        if status in {"failed", "cancelled", "timed_out", "succeeded"}:
            async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
                diagnostic = (await connection.execute(text(
                    "SELECT status,error_code,error_message FROM workflow_runs WHERE id=:id"
                ), {"id": workflow_id})).mappings().one()
            raise AssertionError(f"Unexpected terminal workflow: {dict(diagnostic)}")
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"workflow {workflow_id} did not reach {sorted(expected)}"
    )


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.skipif(
    not REAL_FREECAD_AGENT,
    reason="set CAD_AGENT_TEST_REAL_FREECAD_AGENT=1 for the real fused flow",
)
@pytest.mark.parametrize("scope_instruction", [
    "Add a 1 mm chamfer to all outer edges. Do not chamfer the hole mouths.",
    "仅外边倒角1mm，孔口保持不变。",
], ids=["en-protected-mouths", "zh-protected-mouths"])
async def test_agent_v2_real_freecad_generation_validation_seal_and_commit(scope_instruction):
    owner, project_id, initial = await _seed_project("agent-v2-freecad-real")
    client = await get_temporal_client()
    objective = (
        "Create one rectangular plate 100 mm long, 60 mm wide and 10 mm thick. "
        "Add one centered 6 mm diameter through hole. Export STEP and STL."
    )
    request_payload = {
        "branch_id": str(initial.branch_id),
        "expected_base_revision_id": str(initial.revision_id),
        "operation": "generate",
        "modeling_backend": "freecad",
        "objective": objective,
    }
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-freecad-real-{project_id}",
            request_payload=request_payload,
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        modeling_backend="freecad",
        objective=objective,
        output_formats=("step", "stl"),
        confirmation_timeout_seconds=180,
    )

    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        for _ in range(1200):
            phase = await handle.query("phase")
            if phase == "waiting_confirmation":
                await confirm_mcad_workflow(
                    created.workflow_id,
                    accepted=True,
                    note="确认真实 FreeCAD 计划",
                    workflow_kind="mcad.agent.v2.generate",
                )
                break
            if phase.startswith("executing:") or phase.startswith("validating:"):
                break
            if phase in {"failed", "cancelled", "timed_out", "reviewable"}:
                break
            await asyncio.sleep(0.1)
        try:
            result = await asyncio.wait_for(handle.result(), timeout=300)
        except Exception as exc:
            diagnostic = await _snapshot(owner, created.workflow_id)
            raise AssertionError(
                json.dumps(diagnostic, ensure_ascii=False, default=str)
            ) from exc

    assert result["status"] == "succeeded"
    assert result["candidate_revision_id"]
    assert result["change_set_id"]
    artifacts = {item["artifact_kind"]: item for item in result["artifacts"]}
    assert {"fcstd", "state", "step", "stl"}.issubset(artifacts)
    for kind in ("fcstd", "state", "step", "stl"):
        payload = await get_object(artifacts[kind]["object_key"])
        assert len(payload) == artifacts[kind]["size_bytes"]
        assert hashlib.sha256(payload).hexdigest() == artifacts[kind]["sha256"]

    change_set_id = UUID(result["change_set_id"])
    accepted = await accept_change_set(
        tenant_id=owner.tenant_id,
        reviewer_principal_id=owner.principal_id,
        change_set_id=change_set_id,
        review_note="真实 FreeCAD 回归通过",
    )
    assert accepted.status == "accepted"
    committed = await commit_change_set(
        tenant_id=owner.tenant_id,
        reviewer_principal_id=owner.principal_id,
        change_set_id=change_set_id,
    )
    assert committed.status == "committed"
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        head = await connection.scalar(
            text("SELECT head_revision_id FROM project_branches WHERE id=:id"),
            {"id": initial.branch_id},
        )
    assert str(head) == result["candidate_revision_id"]

    generated_revision_id = UUID(result["candidate_revision_id"])
    from app.services.cloud_documents import document_snapshot, document_events, DocumentConflict
    from app.services.feature_annotations import save_annotation
    semantic = await document_snapshot(owner, initial.branch_id)
    # Annotate only the actual delivered component. A named pocket or cylinder
    # elsewhere in the document cannot prove the existence of the requested cut.
    native = json.loads(await get_object(artifacts['state']['object_key']))
    exported = [o['name'] for o in native['objects'] if o.get('release_component')]
    assert len(exported) == 1, exported
    hole_feature = next(f for f in semantic['features'] if f['kernel_name'] == exported[0])
    from tests.plate_geometry import assert_centered_cut
    assert_centered_cut(hole_feature, 3)
    annotation = dict(revision_id=generated_revision_id, expected_version=0,
        annotation_id=uuid4(), role='定位孔', intent='保持同心，适配定位销直径')
    saved = await save_annotation(owner,initial.branch_id,UUID(hole_feature['id']),**annotation)
    assert saved == {'version':1,'replayed':False}
    assert (await save_annotation(owner,initial.branch_id,UUID(hole_feature['id']),**annotation))['replayed']
    with pytest.raises(DocumentConflict):
        await save_annotation(owner,initial.branch_id,UUID(hole_feature['id']),
            **{**annotation,'annotation_id':uuid4(),'intent':'stale edit'})
    annotated = await document_snapshot(owner,initial.branch_id)
    assert annotated['state_version']==semantic['state_version']
    assert next(f for f in annotated['features'] if f['id']==hole_feature['id'])['role']=='定位孔'
    events=await document_events(owner,initial.branch_id,semantic['event_sequence'])
    assert events[-1]['event_type']=='feature.annotated'
    modify_objective = (
        "Change the existing centered through hole diameter from 6 mm to 8 mm "
        f"and preserve all other dimensions. {scope_instruction} Export STEP and STL."
    )
    modify_payload = {
        "branch_id": str(initial.branch_id),
        "expected_base_revision_id": str(generated_revision_id),
        "operation": "modify",
        "modeling_backend": "freecad",
        "objective": modify_objective,
    }
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        modified_run = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.modify",
            idempotency_key=f"agent-v2-freecad-modify-real-{project_id}",
            request_payload=modify_payload,
        )
    await save_annotation(owner,initial.branch_id,UUID(hole_feature['id']),
        **{**annotation,'annotation_id':uuid4(),'expected_version':1,'intent':'后续任务需重新确认销径'})
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
        frozen = await connection.scalar(text("SELECT arguments->'_feature_annotations' FROM cad_operations WHERE id=:id"),{'id':modified_run.workflow_id})
        assert frozen[0]['version']==1 and frozen[0]['intent']==annotation['intent']
    modify_request = McadAgentWorkflowV2Request(
        workflow_run_id=modified_run.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=generated_revision_id,
        operation="modify",
        modeling_backend="freecad",
        objective=modify_objective,
        output_formats=("step", "stl"),
        confirmation_timeout_seconds=180,
    )

    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
    ):
        modify_handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            modify_request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(modified_run.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        for _ in range(1200):
            phase = await modify_handle.query("phase")
            if phase == "waiting_confirmation":
                await confirm_mcad_workflow(
                    modified_run.workflow_id,
                    accepted=True,
                    note="确认真实 FreeCAD 参数修改",
                    workflow_kind="mcad.agent.v2.modify",
                )
                break
            if phase.startswith("executing:") or phase.startswith("validating:"):
                break
            if phase in {"failed", "cancelled", "timed_out", "reviewable"}:
                break
            await asyncio.sleep(0.1)
        try:
            modify_result = await asyncio.wait_for(
                modify_handle.result(),
                timeout=300,
            )
        except Exception as exc:
            diagnostic = await _snapshot(owner, modified_run.workflow_id)
            raise AssertionError(
                json.dumps(diagnostic, ensure_ascii=False, default=str)
            ) from exc

    assert modify_result["status"] == "succeeded"
    modified_artifacts = {
        item["artifact_kind"]: item for item in modify_result["artifacts"]
    }
    assert {"fcstd", "state", "step", "stl"}.issubset(modified_artifacts)
    modified_state_bytes = await get_object(modified_artifacts["state"]["object_key"])
    modified_state = json.loads(modified_state_bytes)
    objects = {item["name"]: item for item in modified_state["objects"]}
    assert hole_feature['kernel_name'] in objects
    assert sum(bool(obj.get('release_component')) for obj in objects.values()) == 1

    # The independent oracle below requires the exact 1 mm chamfer on all
    # twelve outer edges and unchanged mouths in both final solids.
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory(prefix='chamfer-final-') as directory:
        Path(directory).chmod(0o755)
        for kind, filename in [('fcstd','model.FCStd'),('step','model.step')]:
            payload = await get_object(modified_artifacts[kind]['object_key'])
            assert hashlib.sha256(payload).hexdigest() == modified_artifacts[kind]['sha256']
            Path(directory,filename).write_bytes(payload)
            if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
                retained=Path(os.environ['CAD_AGENT_TEST_EVIDENCE_DIR'])/str(modified_run.workflow_id)
                retained.mkdir(parents=True,exist_ok=True)
                (retained/filename).write_bytes(payload)
        verifier = Path(__file__).resolve().parents[1] / 'e2e/chamfer_scope_geometry.py'
        # The Docker daemon sees the shared task directory, not /app inside the
        # backend container. Stage the verifier beside its declared inputs.
        shared_verifier=Path(directory)/'verify.py'
        shared_verifier.write_bytes(verifier.read_bytes())
        process = await asyncio.create_subprocess_exec(
            settings.sandbox_command,'run','--rm','--network','none','--read-only',
            '--tmpfs','/tmp:rw,size=2g','-e','CAD_SCOPE_VERIFY_ARTIFACTS=1',
            '-v',f'{directory}:/sandbox/input:ro',
            '--entrypoint','/opt/freecad/bin/FreeCADCmd',settings.sandbox_image,
            '-c',"exec(compile(open('/sandbox/input/verify.py').read(), '/sandbox/input/verify.py', 'exec'))",
            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT,
        )
        measurement, _ = await process.communicate()
        assert process.returncode == 0 and b'CAD_CHAMFER_SCOPE=' in measurement, measurement.decode()

    modified_change_set_id = UUID(modify_result["change_set_id"])
    modified_accepted = await accept_change_set(
        tenant_id=owner.tenant_id,
        reviewer_principal_id=owner.principal_id,
        change_set_id=modified_change_set_id,
        review_note="真实 FreeCAD 修改回归通过",
    )
    assert modified_accepted.status == "accepted"
    modified_committed = await commit_change_set(
        tenant_id=owner.tenant_id,
        reviewer_principal_id=owner.principal_id,
        change_set_id=modified_change_set_id,
    )
    assert modified_committed.status == "committed"
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        modified_head = await connection.scalar(
            text("SELECT head_revision_id FROM project_branches WHERE id=:id"),
            {"id": initial.branch_id},
        )
    assert str(modified_head) == modify_result["candidate_revision_id"]
    current = await document_snapshot(owner,initial.branch_id)
    current_hole = next(f for f in current['features'] if f['id']==hole_feature['id'])
    assert current_hole['annotation_version']==2
    assert_centered_cut(current_hole, 4, outer_chamfer=1)
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
        reports=(await connection.execute(text("SELECT outcome,evidence FROM agent_validation_evidence WHERE workflow_run_id IN (:generated,:modified) AND gate='dfm'"),
            {'generated':created.workflow_id,'modified':modified_run.workflow_id})).mappings().all()
    assert len(reports)==2
    for row in reports:
        report=row['evidence']
        assert {'fdm_bridge_distance','fdm_min_feature'}.issubset(report['evaluated_rule_ids']),report
        assert not report['unevaluated_rule_ids'],report
        assert report['metrics']['min_feature_size_mm']>0,report
        assert report['runtime_provenance'],report
    print('CAD_FUSED_DFM_REPORT='+json.dumps([dict(r) for r in reports],ensure_ascii=False,default=str))

    stale_objective = "Change the existing hole diameter to 9 mm."
    stale_payload = {
        "branch_id": str(initial.branch_id),
        "expected_base_revision_id": str(generated_revision_id),
        "operation": "modify",
        "modeling_backend": "freecad",
        "objective": stale_objective,
    }
    # Already-stale requests are now rejected by the atomic document enqueue,
    # before starting Temporal. The separate persisted-stale test covers a
    # request that becomes stale after it was queued.
    from app.services.cloud_documents import DocumentConflict

    stale_key = f"agent-v2-freecad-stale-real-{project_id}"
    with pytest.raises(DocumentConflict):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
            await create_workflow(
                connection,
                tenant_id=owner.tenant_id,
                project_id=project_id,
                requested_by_principal_id=owner.principal_id,
                kind="mcad.agent.v2.modify",
                idempotency_key=stale_key,
                request_payload=stale_payload,
            )
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
        assert await connection.scalar(text(
            "SELECT count(*) FROM workflow_runs WHERE project_id=:project AND idempotency_key=:key"
        ), {"project": project_id, "key": stale_key}) == 0


class _V2PlannerStub:
    def __init__(self):
        self.calls = 0

    async def plan_new(self, messages):
        from app.models.schemas import CADPlan, DesignBrief

        self.calls += 1
        return CADPlan(
            description="创建 20x10x4 mm 安装支架",
            part_type="bracket",
            dimensions={"length": 20, "width": 10, "height": 4},
            features=["两个安装孔"],
            constraints=[],
            modeling_hint="extrude_cut",
            design_brief=DesignBrief(
                intent_summary="创建安装支架",
                artifact_type="bracket",
                open_questions=["必须先确认安装孔中心距，否则无法安全默认"],
            ),
        )


class _V2SolidBoxPlannerStub(_V2PlannerStub):
    async def plan_new(self, messages):
        from app.models.schemas import CADPlan, DesignBrief
        self.calls += 1
        return CADPlan(description="创建 20x10x4 mm 实心长方体", part_type="box",
            dimensions={"length":20,"width":10,"height":4}, features=[], constraints=[],
            modeling_hint="extrude", design_brief=DesignBrief(
                intent_summary="创建无孔、无圆角的实心长方体", artifact_type="box"))


class _V2DecomposerStub:
    async def decompose(self, plan, *, allow_fallback=True):
        return BuildPlan(steps=[], complexity="simple")


class _V2AssemblyStub:
    async def plan_assembly(self, plan, *, allow_fallback=True):
        return AssemblyPlan(parts=[], assembly_description="unused")


class _V2AssemblyPlannerStub:
    async def plan_new(self, messages):
        from app.models.schemas import CADPlan, DesignBrief

        return CADPlan(
            description="创建底座与上盖装配体",
            part_type="assembly",
            dimensions={"length": 30, "width": 20, "height": 8},
            features=["底座", "上盖"],
            constraints=[],
            modeling_hint="assembly_combine",
            design_brief=DesignBrief(
                intent_summary="创建底座与上盖装配体",
                artifact_type="assembly",
            ),
        )


class _V2AssemblyDecompositionStub:
    async def plan_assembly(self, plan, *, allow_fallback=True):
        return AssemblyPlan(
            assembly_description="底座与上盖上下装配",
            parts=[
                AssemblyPart(
                    name="base",
                    description="创建 30x20x5 mm 底座",
                    dimensions={"length": 30, "width": 20, "height": 5},
                    position=[0, 0, 0],
                    color="lightgray",
                ),
                AssemblyPart(
                    name="lid",
                    description="创建 30x20x3 mm 上盖",
                    dimensions={"length": 30, "width": 20, "height": 3},
                    position=[0, 0, 5],
                    color="steelblue",
                ),
            ],
        )


class _V2AssemblyModelingStub:
    def __init__(self, fail_step: str | None = None):
        self.fail_step = fail_step
        self.calls: list[str] = []

    async def generate_step_source(self, *, step, requirements, **_kwargs):
        self.calls.append(step.step_key)
        if step.step_key == self.fail_step:
            return SourceGenerationResult(
                source_code="raise ValueError('controlled part failure')\n",
                mode="3d",
                generator_kind="controlled_assembly_failure",
                provenance={
                    "provider": "controlled-provider",
                    "model": "controlled-model",
                    "provider_response_id": f"completion-{step.step_key}",
                    "request_hash": "e" * 64,
                    "response_hash": "f" * 64,
                    "finish_reason": "stop",
                    "usage": {},
                },
            )
        if step.kind == "assembly_part":
            height = 5 if step.step_key == "part-01" else 3
            source = (
                "import cadquery as cq\n"
                f"def make_{step.step_key.replace('-', '_')}():\n"
                f"    return cq.Workplane('XY').box(30, 20, {height})\n"
                f"result = make_{step.step_key.replace('-', '_')}()\n"
            )
        else:
            assert len(requirements["part_sources"]) == 2
            # Only the provider boundary is controlled in this integration
            # fixture.  The combine step must exercise the production
            # deterministic combiner so the workflow and native BOM runner
            # share the documented bottom-face-centre position contract.
            from app.agent.code_gen import CodeGenerator

            source = await CodeGenerator().generate_assembly_combiner([
                {
                    "name": item["function_name"],
                    "label": item["part_name"],
                    "code": item["source_code"],
                    "position": item["position"],
                    "color": item["color"],
                }
                for item in requirements["part_sources"]
            ])
        return SourceGenerationResult(
            source_code=source,
            mode="3d",
            generator_kind="controlled_assembly",
            provenance={
                "provider": "controlled-provider",
                "model": "controlled-model",
                "provider_response_id": f"completion-{step.step_key}",
                "request_hash": "e" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 16},
            },
        )


class _BlockingAssemblyModelingStub(_V2AssemblyModelingStub):
    def __init__(self):
        super().__init__()
        self.parts_entered = asyncio.Event()
        self.release_parts = asyncio.Event()
        self.active = 0

    async def generate_step_source(self, *, step, **kwargs):
        if step.kind == "assembly_part":
            self.active += 1
            if self.active == 2:
                self.parts_entered.set()
            try:
                await self.release_parts.wait()
            finally:
                self.active -= 1
        return await super().generate_step_source(step=step, **kwargs)


class _V2ComplexPlannerStub:
    async def plan_new(self, messages):
        from app.models.schemas import CADPlan, DesignBrief

        return CADPlan(
            description="创建带安装孔的复杂支架",
            part_type="custom",
            dimensions={"length": 30, "width": 20, "height": 5},
            features=["底板", "安装孔", "圆角"],
            constraints=[],
            modeling_hint="multi_step",
            design_brief=DesignBrief(
                intent_summary="创建复杂安装支架",
                artifact_type="bracket",
            ),
        )


class _V2ComplexDecomposerStub:
    async def decompose(self, plan, *, allow_fallback=True):
        return BuildPlan(
            complexity="complex",
            steps=[
                BuildStep(
                    phase=BuildPhase.BASE,
                    description="创建 30x20x5 mm 底板",
                ),
                BuildStep(
                    phase=BuildPhase.SECONDARY,
                    description="添加直径 4 mm 安装孔",
                ),
            ],
        )


class _ComplexCodeGeneratorStub:
    def __init__(self):
        self.calls: list[int] = []
        self.second_entered = asyncio.Event()
        self.release_second = asyncio.Event()

    async def generate_step(
        self,
        description,
        accumulated,
        step_index,
        total_steps,
        plan_context="",
    ):
        self.calls.append(step_index)
        if step_index == 1:
            self.second_entered.set()
            await self.release_second.wait()
            return "result = result.faces('>Z').workplane().hole(4)"
        return "result = cq.Workplane('XY').box(30, 20, 5)"


class _UnusedRetriever:
    async def find_similar(self, query, top_k=3, **kwargs):
        raise AssertionError("complex step generation should not retrieve examples")


def _controlled_provenance():
    return {
        "provider": "controlled-provider",
        "model": "controlled-complex-model",
        "provider_response_id": "completion-complex",
        "request_hash": "c" * 64,
        "response_hash": "d" * 64,
        "finish_reason": "stop",
        "usage": {"total_tokens": 32},
    }


class _V2ModelingStub:
    def __init__(self):
        self.calls = 0

    async def generate_step_source(self, **_kwargs):
        self.calls += 1
        source = (
            "import cadquery as cq\n"
            "length = 20\nwidth = 10\nheight = 4\n"
            "result = cq.Workplane('XY').box(length, width, height)\n"
        )
        return SourceGenerationResult(
            source_code=source,
            mode="3d",
            generator_kind="controlled_integration",
            provenance={
                "provider": "controlled-provider",
                "model": "controlled-model",
                "provider_response_id": "completion-integration-1",
                "request_hash": "a" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 24},
            },
        )


class _V2BrokenModelingStub:
    def __init__(self):
        self.calls = 0

    async def generate_step_source(self, **_kwargs):
        self.calls += 1
        source = (
            "import cadquery as cq\n"
            "result = cq.Workplane('XY').box(20, 10)\n"
        )
        return SourceGenerationResult(
            source_code=source,
            mode="3d",
            generator_kind="controlled_invalid_source",
            provenance={
                "provider": "controlled-provider",
                "model": "controlled-model",
                "provider_response_id": "completion-invalid-1",
                "request_hash": "1" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 12},
            },
        )


class _V2DimensionMismatchModelingStub:
    def __init__(self):
        self.calls = 0

    async def generate_step_source(self, **_kwargs):
        self.calls += 1
        source = (
            "import cadquery as cq\n"
            "result = cq.Workplane('XY').box(12, 10, 4)\n"
        )
        return SourceGenerationResult(
            source_code=source,
            mode="3d",
            generator_kind="controlled_dimension_mismatch",
            provenance={
                "provider": "controlled-provider",
                "model": "controlled-model",
                "provider_response_id": "completion-dimension-mismatch-1",
                "request_hash": "4" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 12},
            },
        )


class _V2RepairStub:
    def __init__(self):
        self.calls = 0

    async def repair(self, *, failure, decision, **_kwargs):
        self.calls += 1
        source = (
            "import cadquery as cq\n"
            "result = cq.Workplane('XY').box(20, 10, 4)\n"
        )
        return DurableRepairResult(
            source_code=source,
            failure_class=decision.failure_class,
            strategy=decision.strategy,
            provenance={
                "provider": "controlled-repair-provider",
                "model": "controlled-repair-model",
                "provider_response_id": "repair-completion-1",
                "request_hash": "2" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 18},
            },
        )


class _V2StillBrokenRepairStub(_V2RepairStub):
    async def repair(self, *, failure, decision, **_kwargs):
        self.calls += 1
        source = (
            "import cadquery as cq\n"
            "result = cq.Workplane('XY').box(20, 10)\n"
            "# repaired provider response remains invalid\n"
        )
        return DurableRepairResult(
            source_code=source,
            failure_class=decision.failure_class,
            strategy=decision.strategy,
            provenance={
                "provider": "controlled-repair-provider",
                "model": "controlled-repair-model",
                "provider_response_id": "repair-completion-invalid-1",
                "request_hash": "3" * 64,
                "response_hash": hashlib.sha256(source.encode()).hexdigest(),
                "finish_reason": "stop",
                "usage": {"total_tokens": 18},
            },
        )


class _V2PassingVisualStub:
    async def judge(self, **_kwargs):
        return (
            VisualJudgment(is_match=True, confidence=0.99),
            {
                "provider": "controlled-vision-provider",
                "model": "controlled-vision-model",
                "provider_response_id": "vision-completion-1",
                "request_hash": "5" * 64,
                "response_hash": "6" * 64,
                "finish_reason": "stop",
                "usage": {"total_tokens": 20},
            },
        )

    async def repair(self, **_kwargs):
        raise AssertionError("passing visual judgment must not invoke repair")

    async def report(self, *, renders, runtime_provenance, **kwargs):
        judgment, provenance = await self.judge(**kwargs)
        return DurableVisualReport(
            schema_version="durable-visual-report.v1",
            outcome="passed",
            renders=renders,
            judgment=judgment,
            runtime_provenance=runtime_provenance,
            provider_provenance=provenance,
        )


class _NativeBudgetRequirements:
    async def plan_new(self, messages, *, require_acceptance=False, **_kwargs):
        from app.models.schemas import CADPlan, DesignBrief
        from app.contracts.acceptance import AcceptanceContract
        objective=messages[-1]['content']
        contract=AcceptanceContract.model_validate({'objective':objective,'checks':[
            {'check_id':'hole-count','kind':'hole_count','nominal':1,'description':'round hole count','source_quote':objective},
            {'check_id':'hole-diameter','kind':'hole_diameter','nominal':6,'description':'round shaft diameter','source_quote':objective},
            {'check_id':'hole-depth','kind':'hole_depth','nominal':8,'description':'through depth','source_quote':objective},
            {'check_id':'hole-position','kind':'hole_position','description':'centered hole','source_quote':objective,
             'scope':{'frame':'bounds_center','axis':[0,0,1],'centers_mm':[[0,0,0]]}},
        ]}) if require_acceptance else None
        return CADPlan(description=objective, part_type='plate',
            dimensions={'length':60,'width':40,'thickness':8},
            features=['through_hole:diameter=6,position=centered'], constraints=[],
            modeling_hint='extrude_cut', design_brief=DesignBrief(intent_summary=messages[-1]['content'],
                artifact_type='plate',acceptance=contract,open_questions=['必须先确认此受控负例计划']))


class _NativeBudgetPlanner(DurableAgentPlanner):
    def __init__(self, mode):
        super().__init__(planner=_NativeBudgetRequirements())
        self.mode = mode

    def compose_freecad_generation(self, *args, **kwargs):
        from app.agent.durable_plan import ValidationGatePolicy, GateMode
        plan = super().compose_freecad_generation(*args, **kwargs)
        return plan.model_copy(update={'validation_policy':plan.validation_policy.model_copy(update={
            'visual':ValidationGatePolicy(mode=GateMode(self.mode),repair_budget=1)})})


class _InsufficientNativeRepair:
    """Only provider output is controlled; both native executions remain real."""
    def __init__(self):
        from app.freecad.operation_generator import FreeCADOperationGenerator
        self.compiler = FreeCADOperationGenerator()
        self.repairs = 0

    async def generate(self, **kwargs):
        return await self.compiler.generate(**kwargs)

    async def repair(self, *, source_code, **kwargs):
        from app.freecad.contracts import FreeCADOperationPlan
        from app.freecad.operation_generator import FreeCADOperationGenerationResult
        self.repairs += 1
        plan = FreeCADOperationPlan.model_validate_json(source_code).model_copy(update={'document_name':'InsufficientVisualRepair'})
        source = plan.model_dump_json()
        return FreeCADOperationGenerationResult(operation_plan=plan,source_code=source,
            generator_kind='controlled_negative_repair',provenance={
                **_controlled_provenance(),'provider':'controlled-negative-provider',
                'response_hash':hashlib.sha256(source.encode()).hexdigest()})


class _NativeNegativeVisual:
    """Deterministic negative vision judgments on actual rendered model images."""
    def __init__(self, outcome):
        self.outcome = outcome
        self.judgments = 0

    async def report(self, *, renders, runtime_provenance, **kwargs):
        assert renders and runtime_provenance, 'the renderer and kernel must execute'
        self.judgments += 1
        return DurableVisualReport(schema_version='durable-visual-report.v1',outcome=self.outcome,
            renders=renders,runtime_provenance=runtime_provenance,
            judgment=VisualJudgment(is_match=False,confidence=0.99) if self.outcome=='failed' else None,
            issues=('controlled negative vision: design remains unverified',),
            provider_provenance={**_controlled_provenance(),'provider':'controlled-negative-vision',
                'provider_response_id':f'negative-judgment-{self.judgments}'})


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('mode,outcome,expected_repairs,history',[
    pytest.param('advisory','failed',1, 'old-decision', id='advisory-failed-1'),
    pytest.param('advisory','failed',0, 'old-start', id='handoff-before-advisory-decision'),
    pytest.param('advisory','failed',0, None, id='advisory-failed-0'),
    pytest.param('required','failed',1, None, id='required-failed-1'),
    pytest.param('required','indeterminate',0, None, id='required-indeterminate-0'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_native_visual_negative_budget_with_real_kernel(mode, outcome, expected_repairs, history, monkeypatch):
    """T10: real PG/Temporal/FreeCAD/render/S3; controlled provider negatives."""
    from temporalio import workflow
    from temporalio.worker import Replayer
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from app.workflows.recorded_decisions import MERGE_FAILURE_PATCH
    from app.services.workflow_admission import create_document_workflow as create_workflow
    original_patch = workflow.patched
    if history:
        def historical_patch(change_id):
            if change_id == 'agent-v2-preserve-advisory-visual-v1':
                return False
            if history == 'old-decision' and change_id.startswith(MERGE_FAILURE_PATCH):
                return False
            return original_patch(change_id)
        monkeypatch.setattr(workflow, 'patched', historical_patch)
    owner, project_id, initial = await _seed_project('native-budget-'+mode+'-'+outcome)
    objective = 'Create a 60x40x8 mm plate with one centered 6 mm through hole.'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created = await create_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'native-budget-{project_id}',request_payload={'objective':objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',
        objective=objective,confirmation_timeout_seconds=90)
    client = await get_temporal_client()
    native,visual = _InsufficientNativeRepair(),_NativeNegativeVisual(outcome)
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=_NativeBudgetPlanner(mode),freecad_operations=native,durable_visual=visual):
        handle = await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        await _wait_for_status(owner,created.workflow_id,{'waiting_confirmation'})
        await confirm_mcad_workflow(created.workflow_id,accepted=True,note='Controlled negative with real native execution',
            workflow_kind='mcad.agent.v2.generate')
        with pytest.raises(WorkflowFailureError) as failure:
            await asyncio.wait_for(handle.result(),timeout=240)
        expected_error = 'agent_visual_validation_indeterminate' if outcome == 'indeterminate' else 'agent_visual_validation_failed'
        assert getattr(failure.value.cause, 'type', None) == expected_error
    if history:
        monkeypatch.setattr(workflow, 'patched', original_patch)
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
    assert native.repairs==expected_repairs and visual.judgments==expected_repairs+1
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        assert await conn.scalar(text('SELECT status FROM workflow_runs WHERE id=:id'),{'id':created.workflow_id})=='failed'
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==initial.revision_id
        for table,column in (('change_sets','source_workflow_run_id'),('artifacts','workflow_run_id')):
            assert await conn.scalar(text(f'SELECT count(*) FROM {table} WHERE {column}=:id'),{'id':created.workflow_id})==0
        gates = (await conn.execute(text('SELECT gate,mode,outcome,staging_manifest_id FROM agent_validation_evidence WHERE workflow_run_id=:id ORDER BY created_at,id'),{'id':created.workflow_id})).mappings().all()
        attempts = (await conn.execute(text('SELECT s.kind,s.step_key,a.status,a.attempt_number FROM step_runs s JOIN execution_attempts a ON a.step_run_id=s.id WHERE s.workflow_run_id=:id'),{'id':created.workflow_id})).mappings().all()
    geometry = [g for g in gates if g['gate']=='geometry']
    visions = [g for g in gates if g['gate']=='visual']
    assert len(geometry)==expected_repairs+1 and all(g['outcome']=='passed' for g in geometry)
    assert len({g['staging_manifest_id'] for g in geometry})==len(geometry)
    assert len(visions)==len(geometry) and all(g['outcome']==outcome and g['mode']==mode for g in visions)
    # Temporal can retry a timed-out infrastructure attempt without spending a
    # provider repair. The live regression witnessed a heartbeat timeout here.
    # Require exactly one successful, latest fenced attempt per logical step,
    # with all earlier attempts terminal; never equate retries to model repairs.
    for key in {a['step_key'] for a in attempts}:
        step_attempts = [a for a in attempts if a['step_key'] == key]
        winners = [a for a in step_attempts if a['status'] == 'succeeded']
        assert len(winners) == 1 and winners[0]['attempt_number'] == max(a['attempt_number'] for a in step_attempts), step_attempts
        assert all(a['status'] in {'succeeded','failed','cancelled','timed_out'} for a in step_attempts), step_attempts
    print('CAD_GATE_BUDGET='+json.dumps({'workflow_id':str(created.workflow_id),'mode':mode,'outcome':outcome,
        'repairs':native.repairs,'real_native_and_validation_attempts':len(attempts),
        'geometry_checks':len(geometry),'visual_checks':len(visions),
        'retired_infrastructure_attempts':sum(a['status'] != 'succeeded' for a in attempts),
        'head_unchanged':True,'no_submittable_candidate':True}))


class _V2MismatchThenPassingVisualStub(_V2PassingVisualStub):
    def __init__(self):
        self.judgments = 0
        self.repairs = 0

    async def report(self, *, renders, runtime_provenance, **kwargs):
        self.judgments += 1
        is_match = self.judgments > 1
        judgment = VisualJudgment(
            is_match=is_match,
            confidence=0.97,
            issues=() if is_match else ("controlled_visual_mismatch",),
            suggestions=() if is_match else ("preserve geometry and rebuild",),
        )
        return DurableVisualReport(
            schema_version="durable-visual-report.v1",
            outcome="passed" if is_match else "failed",
            renders=renders,
            judgment=judgment,
            issues=judgment.issues,
            runtime_provenance=runtime_provenance,
            provider_provenance={
                "provider": "controlled-vision-provider",
                "model": "controlled-vision-model",
                "provider_response_id": f"vision-completion-{self.judgments}",
                "request_hash": str(self.judgments) * 64,
                "response_hash": str(self.judgments + 1) * 64,
                "finish_reason": "stop",
                "usage": {"total_tokens": 20},
            },
        )

    async def repair(self, *, source_code, **_kwargs):
        self.repairs += 1
        repaired = source_code.rstrip() + "\n# controlled visual repair\n"
        return repaired, {
            "provider": "controlled-repair-provider",
            "model": "controlled-repair-model",
            "provider_response_id": "visual-repair-completion-1",
            "request_hash": "7" * 64,
            "response_hash": hashlib.sha256(repaired.encode()).hexdigest(),
            "finish_reason": "stop",
            "usage": {"total_tokens": 24},
        }


async def _snapshot(owner, workflow_id):
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        workflow = (
            await connection.execute(
                text(
                    """
                    SELECT status, last_event_sequence
                    FROM workflow_runs WHERE id=:id
                    """
                ),
                {"id": workflow_id},
            )
        ).mappings().one_or_none()
        attempts = (
            await connection.execute(
                text(
                    """
                    SELECT id, status, attempt_number, error_code
                    FROM execution_attempts
                    WHERE workflow_run_id=:id
                    ORDER BY created_at
                    """
                ),
                {"id": workflow_id},
            )
        ).mappings().all()
        artifacts = (
            await connection.execute(
                text(
                    """
                    SELECT filename, object_key, size_bytes, sha256
                    FROM artifacts WHERE workflow_run_id=:id
                    ORDER BY filename
                    """
                ),
                {"id": workflow_id},
            )
        ).mappings().all()
        change_set = (
            await connection.execute(
                text(
                    """
                    SELECT c.status, c.candidate_revision_id,
                           c.validation_summary,
                           b.head_revision_id
                    FROM change_sets c
                    JOIN project_branches b ON b.id=c.branch_id
                    WHERE c.source_workflow_run_id=:id
                    """
                ),
                {"id": workflow_id},
            )
        ).mappings().one_or_none()
        events = (
            await connection.execute(
                text(
                    """
                    SELECT sequence, event_type, payload
                    FROM task_events WHERE workflow_run_id=:id
                    ORDER BY sequence
                    """
                ),
                {"id": workflow_id},
            )
        ).mappings().all()
    return {
        "workflow": workflow,
        "attempts": attempts,
        "artifacts": artifacts,
        "change_set": change_set,
        "events": events,
    }


def _available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


async def _start_api(env: dict[str, str], port: int):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        cwd=str(ROOT),
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    deadline = asyncio.get_running_loop().time() + 20
    async with httpx.AsyncClient() as client:
        while asyncio.get_running_loop().time() < deadline:
            if process.returncode is not None:
                raise AssertionError("FastAPI exited during startup")
            try:
                response = await client.get(
                    f"http://127.0.0.1:{port}/health",
                    timeout=1,
                )
                if response.status_code == 200:
                    assert response.json()["status"] == "ok"
                    return process
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    process.kill()
    await process.wait()
    raise AssertionError("FastAPI did not become ready")


@pytest.mark.asyncio(loop_scope="module")
async def test_real_geometry_capability_reports_valid_and_corrupt_artifacts(
    tmp_path,
):
    import json
    import trimesh

    valid_stl = tmp_path / "valid.stl"
    trimesh.creation.box(extents=(20, 10, 4)).export(valid_stl)
    corrupt_step = tmp_path / "corrupt.step"
    corrupt_step.write_bytes(b"not a STEP artifact")
    adapter = CapabilityExecutionAdapter(get_execution_backend())

    valid = await adapter.execute(
        capability="geometry",
        operation="validate",
        request_id=f"geometry-valid-{uuid4()}",
        params={
            "artifacts": [{"role": "stl", "format": "stl"}],
            "expected_dimensions_mm": {
                "length": 20,
                "width": 10,
                "height": 4,
            },
            "dimension_tolerance": 0.05,
            "output": "geometry-report.json",
        },
        inputs={"stl": valid_stl},
        artifact_media_type="application/json",
        mode="analysis",
        timeout_seconds=120,
        output_bytes=4 * 1024 * 1024,
    )
    invalid = await adapter.execute(
        capability="geometry",
        operation="validate",
        request_id=f"geometry-corrupt-{uuid4()}",
        params={
            "artifacts": [{"role": "step", "format": "step"}],
            "expected_dimensions_mm": {},
            "dimension_tolerance": 0.05,
            "output": "geometry-report.json",
        },
        inputs={"step": corrupt_step},
        artifact_media_type="application/json",
        mode="analysis",
        timeout_seconds=120,
        output_bytes=4 * 1024 * 1024,
    )

    assert valid.execution.result.status is ExecutionStatus.SUCCEEDED
    assert invalid.execution.result.status is ExecutionStatus.SUCCEEDED
    valid_report = json.loads(
        valid.execution.files["artifact"].read_text(encoding="utf-8")
    )
    invalid_report = json.loads(
        invalid.execution.files["artifact"].read_text(encoding="utf-8")
    )
    assert valid_report["outcome"] == "passed"
    assert invalid_report["outcome"] == "indeterminate"
    assert invalid_report["artifacts"][0]["parseable"] is False


def _box_execution(*, delay_seconds: int = 0) -> McadExecutionRequest:
    delay = (
        f"for _ in range({delay_seconds * 10_000_000}):\n"
        "    pass\n"
        if delay_seconds
        else ""
    )
    return McadExecutionRequest(
        step_key="model",
        kind="mcad_model",
        operation="generate",
        mode="3d",
        source_code=(
            f"{delay}import cadquery as cq\n"
            "result = cq.Workplane('XY').box(20, 10, 5)\n"
        ),
        timeout_seconds=60,
    )


def _dxf_execution() -> McadExecutionRequest:
    return McadExecutionRequest(
        step_key="export-dxf",
        kind="mcad_export",
        operation="export",
        mode="2d",
        source_code=(
            "import ezdxf\n"
            "doc = ezdxf.new()\n"
            "doc.units = ezdxf.units.MM\n"
            "msp = doc.modelspace()\n"
            "msp.add_lwpolyline([(0,0),(20,0),(20,10),(0,10)], close=True)\n"
            "doc.saveas('/sandbox/output/result.dxf')\n"
        ),
        timeout_seconds=30,
    )


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_plan_waits_before_candidate_source_or_execution():
    owner, project_id, initial = await _seed_project("agent-v2-confirm")
    client = await get_temporal_client()
    planner_stub = _V2PlannerStub()
    planner = DurableAgentPlanner(
        planner=planner_stub,
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    request_payload = {
        "branch_id": str(initial.branch_id),
        "expected_base_revision_id": str(initial.revision_id),
        "operation": "generate",
        "objective": "创建 20x10x4 mm 安装支架",
    }
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-{project_id}",
            request_payload=request_payload,
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective=request_payload["objective"],
        confirmation_timeout_seconds=60,
    )

    async with build_agent_v2_workflow_worker(
        client,
        backend=object(),
        durable_planner=planner,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        assert (
            await _wait_for_status(
                owner,
                created.workflow_id,
                {"waiting_confirmation"},
            )
            == "waiting_confirmation"
        )
        async with tenant_transaction(
            owner.tenant_id,
            owner.principal_id,
        ) as connection:
            counts = (
                await connection.execute(
                    text(
                        "SELECT "
                        "(SELECT count(*) FROM change_sets "
                        " WHERE source_workflow_run_id=:id) AS candidates, "
                        "(SELECT count(*) FROM execution_attempts "
                        " WHERE workflow_run_id=:id) AS attempts, "
                        "(SELECT count(*) FROM artifacts "
                        " WHERE workflow_run_id=:id) AS artifacts"
                    ),
                    {"id": created.workflow_id},
                )
            ).mappings().one()
        assert dict(counts) == {
            "candidates": 0,
            "attempts": 0,
            "artifacts": 0,
        }
        assert planner_stub.calls == 1
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=False,
            note="拒绝当前计划",
            workflow_kind="mcad.agent.v2.generate",
        )
        result = await asyncio.wait_for(handle.result(), timeout=20)
        assert result["status"] == "cancelled"

    snapshot = await _snapshot(owner, created.workflow_id)
    assert snapshot["workflow"]["status"] == "cancelled"
    assert snapshot["attempts"] == []
    assert snapshot["artifacts"] == []
    assert snapshot["change_set"] is None


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_confirmed_plan_seals_reviewable_candidate(monkeypatch):
    from app.workflows.handlers import geometry_validation

    owner, project_id, initial = await _seed_project("agent-v2-candidate")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    modeling = _V2ModelingStub()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-candidate-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    # A slow object read must not consume the lease before the kernel starts.
    download = geometry_validation.download_object

    async def download_after_renewal(key, path):
        async with asyncio.timeout(12):
            while True:
                async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
                    renewed = await connection.scalar(text("""
                        SELECT EXISTS (SELECT 1 FROM execution_attempts a
                            JOIN step_runs s ON s.id=a.step_run_id
                            WHERE s.workflow_run_id=:run AND s.kind='agent_geometry_validation'
                              AND a.status='running'
                              AND a.last_heartbeat_at >= a.started_at + interval '5 seconds')
                    """), {"run": created.workflow_id})
                if renewed:
                    break
                await asyncio.sleep(0.1)
        return await download(key, path)

    monkeypatch.setattr(geometry_validation, "download_object", download_after_renewal)
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=modeling,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(
            owner,
            created.workflow_id,
            {"waiting_confirmation"},
        )
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认执行",
            workflow_kind="mcad.agent.v2.generate",
        )
        result = await asyncio.wait_for(handle.result(), timeout=90)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        candidate = (
            await connection.execute(
                text(
                    "SELECT status, failure_code, failure_message, candidate_revision_id, "
                    "change_set_id FROM agent_candidate_builds "
                    "WHERE workflow_run_id=:id"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        workflow_status = await connection.scalar(
            text("SELECT status FROM workflow_runs WHERE id=:id"),
            {"id": created.workflow_id},
        )
        attempt_count = await connection.scalar(
            text("SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id"),
            {"id": created.workflow_id},
        )
        source = (
            await connection.execute(
                text(
                    "SELECT source_hash, provider, model, provider_response_id, "
                    "request_hash, response_hash FROM agent_generated_sources "
                    "WHERE workflow_run_id=:id"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        manifest = (
            await connection.execute(
                text(
                    "SELECT id, manifest FROM agent_staging_manifests "
                    "WHERE workflow_run_id=:id"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        product_artifacts = await connection.scalar(
            text("SELECT count(*) FROM artifacts WHERE workflow_run_id=:id"),
            {"id": created.workflow_id},
        )
        geometry_evidence = (
            await connection.execute(
                text(
                    "SELECT outcome, evidence FROM agent_validation_evidence "
                    "WHERE workflow_run_id=:id AND gate='geometry'"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        validation_evidence = (
            await connection.execute(
                text(
                    "SELECT gate, mode, outcome, evidence "
                    "FROM agent_validation_evidence "
                    "WHERE workflow_run_id=:id ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        selected_steps = list(
            (
                await connection.execute(
                    text(
                        "SELECT sm.plan_step_key FROM agent_seal_manifests sm "
                        "JOIN agent_candidate_seals s ON s.id=sm.seal_id "
                        "WHERE s.candidate_build_id=(SELECT id FROM "
                        "agent_candidate_builds WHERE workflow_run_id=:id) "
                        "ORDER BY sm.ordinal"
                    ),
                    {"id": created.workflow_id},
                )
            ).scalars()
        )
    assert candidate["status"] == "reviewable", candidate["failure_message"]
    assert candidate["failure_code"] is None
    assert candidate["candidate_revision_id"] is not None
    assert candidate["change_set_id"] is not None
    assert workflow_status == "succeeded"
    assert attempt_count == 4
    assert modeling.calls == 1
    assert source["provider"] == "controlled-provider"
    assert source["model"] == "controlled-model"
    assert source["provider_response_id"] == "completion-integration-1"
    assert len(source["request_hash"]) == 64
    assert source["response_hash"] == source["source_hash"]
    assert len(manifest["manifest"]["outputs"]) == 2
    assert all(item["size_bytes"] > 0 for item in manifest["manifest"]["outputs"])
    assert geometry_evidence["outcome"] == "passed"
    assert geometry_evidence["evidence"]["runtime_provenance"]["image_digest"]
    assert [item["gate"] for item in validation_evidence] == [
        "geometry",
        "visual",
        "dfm",
    ]
    assert validation_evidence[1]["mode"] == "advisory"
    assert validation_evidence[1]["outcome"] == "indeterminate"
    assert len(validation_evidence[1]["evidence"]["renders"]) == 4
    assert len(validation_evidence[1]["evidence"]["issues"]) == 1
    assert validation_evidence[1]["evidence"]["issues"][0].startswith(
        "vision_provider_unavailable:"
    )
    assert validation_evidence[1]["evidence"]["provider_provenance"] is None
    assert validation_evidence[2]["mode"] == "advisory"
    assert validation_evidence[2]["outcome"] == "passed"
    assert validation_evidence[2]["evidence"]["unevaluated_rule_ids"] == []
    assert validation_evidence[2]["evidence"]["violations"] == []
    assert validation_evidence[2]["evidence"]["policy_hash"]
    assert validation_evidence[2]["evidence"]["policy_object"]["rules"]
    assert validation_evidence[2]["evidence"]["policy_object"][
        "policy_hash"
    ] == validation_evidence[2]["evidence"]["policy_hash"]
    assert validation_evidence[2]["evidence"]["runtime_provenance"][
        "image_digest"
    ]
    assert product_artifacts == 7
    assert selected_steps == ["model-main"]
    snapshot = await get_task_snapshot(owner, created.workflow_id)
    assert snapshot["agent"]["current_stage"] == "review"
    assert snapshot["agent"]["current_status"] == "reviewable"
    assert [item["gate"] for item in snapshot["agent"]["validations"]] == [
        "geometry",
        "visual",
        "dfm",
    ]
    assert snapshot["agent"]["risk_summary"]["status"] == (
        "attention_required"
    )
    page = await read_task_events(
        owner,
        created.workflow_id,
        after_sequence=0,
        limit=500,
    )
    sequences = [item["sequence"] for item in page["events"]]
    assert sequences == sorted(sequences)
    assert len(sequences) == len(set(sequences))
    projected = {
        item["event_type"]: item["projection"] for item in page["events"]
    }
    assert projected["agent.plan.completed"]["stage"] == "planning"
    assert projected["agent.source.generated"]["stage"] == "modeling"
    validation_projections = [
        item["projection"] for item in page["events"]
        if item["event_type"] == "agent.validation_evidence.recorded"
    ]
    assert [item["status"] for item in validation_projections] == [
        "success",
        "warn",
        "success",
    ]
    assert projected["agent.candidate.sealed"]["stage"] == "review"
    assert projected["agent.candidate.sealed"]["risk_count"] == 1
    change_detail = await get_change_set_detail(
        owner,
        candidate["change_set_id"],
    )
    assert change_detail["risk_summary"]["issue_count"] == 1
    assert any(
        event["event_type"] == "agent.candidate.sealed"
        and event["projection"]["stage"] == "review"
        for event in change_detail["agent_events"]
    )


@pytest.mark.skipif(
    os.environ.get("CAD_AGENT_TEST_REAL_VISION") != "1",
    reason="CAD_AGENT_TEST_REAL_VISION=1 is required for vision integration",
)
@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_real_visual_provider_persists_provenance():
    owner, project_id, initial = await _seed_project("agent-v2-real-vision")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2SolidBoxPlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-real-vision-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 实心长方体"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 实心长方体，不需要孔、圆角或其他特征",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=_V2ModelingStub(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        # This fully specified box may proceed without missing-input confirmation.
        # Pre-send the test's approval so either actual planner decision can run.
        await handle.signal("confirmation", {"accepted": True, "note": "确认真实视觉服务测试"})
        result = await asyncio.wait_for(handle.result(), timeout=180)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        visual_rows = (
            await connection.execute(
                text(
                    "SELECT outcome, evidence FROM agent_validation_evidence "
                    "WHERE workflow_run_id=:id AND gate='visual' "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        if not visual_rows:
            failure = (
                await connection.execute(
                    text(
                        "SELECT w.error_code, w.error_message, c.failure_code, "
                        "c.failure_message FROM workflow_runs w "
                        "LEFT JOIN agent_candidate_builds c "
                        "ON c.workflow_run_id=w.id WHERE w.id=:id"
                    ),
                    {"id": created.workflow_id},
                )
            ).mappings().one()
            attempts = (
                await connection.execute(
                    text(
                        "SELECT s.kind, a.status, a.error_code "
                        "FROM execution_attempts a JOIN step_runs s "
                        "ON s.id=a.step_run_id WHERE a.workflow_run_id=:id "
                        "ORDER BY a.created_at"
                    ),
                    {"id": created.workflow_id},
                )
            ).mappings().all()
            raise AssertionError(
                f"visual evidence missing: failure={dict(failure)}; "
                f"attempts={[dict(item) for item in attempts]}"
            )
    for visual in visual_rows:
        provenance = visual["evidence"]["provider_provenance"]
        assert visual["outcome"] in {"passed", "failed"}
        assert provenance["provider"] == settings.normalized_llm_provider
        assert provenance["model"] == settings.effective_vision_model
        assert provenance["provider_response_id"]
        assert len(provenance["request_hash"]) == 64
        assert len(provenance["response_hash"]) == 64


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_visual_mismatch_repairs_and_revalidates_geometry():
    owner, project_id, initial = await _seed_project("agent-v2-visual-repair")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    visual = _V2MismatchThenPassingVisualStub()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-visual-repair-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=_V2ModelingStub(),
        durable_visual=visual,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(owner, created.workflow_id, {"waiting_confirmation"})
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认视觉修复测试",
            workflow_kind="mcad.agent.v2.generate",
        )
        result = await asyncio.wait_for(handle.result(), timeout=180)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        sources = (
            await connection.execute(
                text(
                    "SELECT id, predecessor_source_id, source_hash, provider, model "
                    "FROM agent_generated_sources WHERE workflow_run_id=:id "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        manifests = (
            await connection.execute(
                text(
                    "SELECT id, supersedes_id FROM agent_staging_manifests "
                    "WHERE workflow_run_id=:id ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        gates = (
            await connection.execute(
                text(
                    "SELECT gate, outcome, staging_manifest_id, evidence "
                    "FROM agent_validation_evidence WHERE workflow_run_id=:id "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        attempts = (
            await connection.execute(
                text(
                    "SELECT s.kind, a.status FROM execution_attempts a "
                    "JOIN step_runs s ON s.id=a.step_run_id "
                    "WHERE a.workflow_run_id=:id ORDER BY a.created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        failure = (
            await connection.execute(
                text(
                    "SELECT w.error_code, w.error_message, c.failure_code, "
                    "c.failure_message FROM workflow_runs w "
                    "LEFT JOIN agent_candidate_builds c "
                    "ON c.workflow_run_id=w.id WHERE w.id=:id"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        selected_manifest_ids = set(
            (
                await connection.execute(
                    text(
                        "SELECT staging_manifest_id FROM agent_seal_manifests sm "
                        "JOIN agent_candidate_seals s ON s.id=sm.seal_id "
                        "WHERE s.candidate_build_id=(SELECT id FROM "
                        "agent_candidate_builds WHERE workflow_run_id=:id)"
                    ),
                    {"id": created.workflow_id},
                )
            ).scalars()
        )
    diagnostic = {
        "failure": dict(failure),
        "sources": [dict(item) for item in sources],
        "manifests": [dict(item) for item in manifests],
        "gates": [dict(item) for item in gates],
        "attempts": [dict(item) for item in attempts],
    }
    assert visual.judgments == 2, json.dumps(
        diagnostic,
        ensure_ascii=False,
        default=str,
        sort_keys=True,
    )
    assert visual.repairs == 1
    assert len(sources) == 2
    assert sources[1]["predecessor_source_id"] == sources[0]["id"]
    assert sources[1]["source_hash"] != sources[0]["source_hash"]
    assert sources[1]["provider"] == "controlled-repair-provider"
    assert len(manifests) == 2
    assert manifests[1]["supersedes_id"] == manifests[0]["id"]
    assert selected_manifest_ids == {manifests[1]["id"]}
    assert [(item["gate"], item["outcome"]) for item in gates] == [
        ("geometry", "passed"),
        ("visual", "failed"),
        ("geometry", "passed"),
        ("visual", "passed"),
        ("dfm", "passed"),
    ], json.dumps(diagnostic, ensure_ascii=False, default=str, sort_keys=True)
    assert gates[-1]["evidence"]["unevaluated_rule_ids"] == []
    assert gates[-1]["evidence"]["violations"] == []
    assert all(item["status"] == "succeeded" for item in attempts)
    assert [item["kind"] for item in attempts] == [
        "agent_model",
        "agent_geometry_validation",
        "agent_visual_render",
        "agent_visual_repair",
        "agent_geometry_validation",
        "agent_visual_render",
        "agent_dfm_validation",
    ]


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_user_code_failure_creates_durable_repair_attempt():
    owner, project_id, initial = await _seed_project("agent-v2-repair")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    modeling = _V2BrokenModelingStub()
    repair = _V2RepairStub()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-repair-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=modeling,
        durable_repair=repair,
        durable_visual=_V2PassingVisualStub(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(
            owner,
            created.workflow_id,
            {"waiting_confirmation"},
        )
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认执行并允许分类修复",
            workflow_kind="mcad.agent.v2.generate",
        )
        result = await asyncio.wait_for(handle.result(), timeout=90)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        steps = (
            await connection.execute(
                text(
                    "SELECT id, step_key, kind, status, error_code "
                    "FROM step_runs WHERE workflow_run_id=:id "
                    "AND kind IN ('agent_model', 'agent_repair') "
                    "ORDER BY step_index"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        attempts = (
            await connection.execute(
                text(
                    "SELECT a.status, a.error_code, s.step_key "
                    "FROM execution_attempts a JOIN step_runs s "
                    "ON s.id=a.step_run_id WHERE a.workflow_run_id=:id "
                    "ORDER BY a.created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        sources = (
            await connection.execute(
                text(
                    "SELECT id, predecessor_source_id, source_hash, provider, "
                    "model, provider_response_id FROM agent_generated_sources "
                    "WHERE workflow_run_id=:id ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        manifests = await connection.scalar(
            text(
                "SELECT count(*) FROM agent_staging_manifests "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
        repair_event = (
            await connection.execute(
                text(
                    "SELECT payload FROM task_events WHERE workflow_run_id=:id "
                    "AND event_type='agent.repair.source_generated'"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()

    assert modeling.calls == 1
    assert repair.calls == 1
    assert [(item["kind"], item["status"]) for item in steps] == [
        ("agent_model", "failed"),
        ("agent_repair", "succeeded"),
    ]
    assert [(item["status"], item["error_code"]) for item in attempts] == [
        ("failed", "user_code_failed"),
        ("succeeded", None),
        ("succeeded", None),
        ("succeeded", None),
        ("succeeded", None),
    ]
    assert len(sources) == 2
    assert sources[1]["predecessor_source_id"] == sources[0]["id"]
    assert sources[1]["source_hash"] != sources[0]["source_hash"]
    assert sources[1]["provider"] == "controlled-repair-provider"
    assert sources[1]["model"] == "controlled-repair-model"
    assert sources[1]["provider_response_id"] == "repair-completion-1"
    assert manifests == 1
    assert repair_event["payload"]["prior_source_hash"] == sources[0][
        "source_hash"
    ]
    assert repair_event["payload"]["source_hash"] == sources[1]["source_hash"]


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_geometry_failure_repairs_and_revalidates_new_manifest():
    owner, project_id, initial = await _seed_project("agent-v2-geometry-repair")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    repair = _V2RepairStub()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-geometry-repair-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=_V2DimensionMismatchModelingStub(),
        durable_repair=repair,
        durable_visual=_V2PassingVisualStub(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(
            owner,
            created.workflow_id,
            {"waiting_confirmation"},
        )
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认几何修复测试",
            workflow_kind="mcad.agent.v2.generate",
        )
        result = await asyncio.wait_for(handle.result(), timeout=120)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        attempts = (
            await connection.execute(
                text(
                    "SELECT s.kind, a.status, a.error_code FROM execution_attempts a "
                    "JOIN step_runs s ON s.id=a.step_run_id "
                    "WHERE a.workflow_run_id=:id ORDER BY a.created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        manifests = (
            await connection.execute(
                text(
                    "SELECT id, manifest FROM agent_staging_manifests "
                    "WHERE workflow_run_id=:id ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        evidence = (
            await connection.execute(
                text(
                    "SELECT staging_manifest_id, outcome, evidence "
                    "FROM agent_validation_evidence WHERE workflow_run_id=:id "
                    "AND gate='geometry' ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        visual_evidence = (
            await connection.execute(
                text(
                    "SELECT outcome, evidence FROM agent_validation_evidence "
                    "WHERE workflow_run_id=:id AND gate='visual'"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        sources = (
            await connection.execute(
                text(
                    "SELECT id, predecessor_source_id, source_hash "
                    "FROM agent_generated_sources WHERE workflow_run_id=:id "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        selected_manifest_ids = set(
            (
                await connection.execute(
                    text(
                        "SELECT staging_manifest_id FROM agent_seal_manifests sm "
                        "JOIN agent_candidate_seals s ON s.id=sm.seal_id "
                        "WHERE s.candidate_build_id=(SELECT id FROM "
                        "agent_candidate_builds WHERE workflow_run_id=:id)"
                    ),
                    {"id": created.workflow_id},
                )
            ).scalars()
        )
    assert repair.calls == 1
    assert [item["kind"] for item in attempts] == [
        "agent_model",
        "agent_geometry_validation",
        "agent_repair",
        "agent_geometry_validation",
        "agent_visual_render",
        "agent_dfm_validation",
    ]
    assert all(item["status"] == "succeeded" for item in attempts)
    assert len(manifests) == 2
    assert [item["outcome"] for item in evidence] == ["failed", "passed"]
    assert evidence[0]["staging_manifest_id"] == manifests[0]["id"]
    assert evidence[1]["staging_manifest_id"] == manifests[1]["id"]
    assert selected_manifest_ids == {manifests[1]["id"]}
    assert "artifact-00:dimension_mismatch" in evidence[0]["evidence"][
        "issues"
    ]
    assert len(sources) == 2
    assert sources[1]["predecessor_source_id"] == sources[0]["id"]
    assert sources[1]["source_hash"] != sources[0]["source_hash"]
    assert visual_evidence["outcome"] == "passed"
    assert visual_evidence["evidence"]["provider_provenance"] == {
        "finish_reason": "stop",
        "model": "controlled-vision-model",
        "request_model": None,
        "provider": "controlled-vision-provider",
        "provider_response_id": "vision-completion-1",
        "request_hash": "5" * 64,
        "response_hash": "6" * 64,
        "usage": {"total_tokens": 20},
    }


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_repeated_repair_failure_stops_without_second_llm_call():
    owner, project_id, initial = await _seed_project("agent-v2-repair-repeat")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    repair = _V2StillBrokenRepairStub()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-repair-repeat-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=_V2BrokenModelingStub(),
        durable_repair=repair,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(
            owner,
            created.workflow_id,
            {"waiting_confirmation"},
        )
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认执行",
            workflow_kind="mcad.agent.v2.generate",
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), timeout=90)

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        attempts = await connection.scalar(
            text(
                "SELECT count(*) FROM execution_attempts "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
        repair_steps = (
            await connection.execute(
                text(
                    "SELECT step_key, status, error_code FROM step_runs "
                    "WHERE workflow_run_id=:id AND kind='agent_repair' "
                    "ORDER BY step_index"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
    assert repair.calls == 1
    assert attempts == 2
    assert [item["step_key"] for item in repair_steps] == [
        "repair-model-main-01"
    ]
    assert repair_steps[0]["status"] == "failed"


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_complex_steps_survive_worker_restart_without_regeneration():
    owner, project_id, initial = await _seed_project("agent-v2-complex-restart")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2ComplexPlannerStub(),
        decomposer=_V2ComplexDecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    codegen = _ComplexCodeGeneratorStub()
    modeling = DurableModelingSourceGenerator(
        retriever=_UnusedRetriever(),
        code_generator=codegen,
        provenance_reader=_controlled_provenance,
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-complex-{project_id}",
            request_payload={"objective": "创建带安装孔的复杂支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建带安装孔的复杂支架",
        confirmation_timeout_seconds=60,
    )
    backend = get_execution_backend()
    async with build_agent_v2_workflow_worker(
        client,
        backend=backend,
        durable_planner=planner,
        durable_modeling=modeling,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await asyncio.wait_for(codegen.second_entered.wait(), timeout=60)
        async with tenant_transaction(
            owner.tenant_id,
            owner.principal_id,
        ) as connection:
            first_manifest_count = await connection.scalar(
                text(
                    "SELECT count(*) FROM agent_staging_manifests "
                    "WHERE workflow_run_id=:id"
                ),
                {"id": created.workflow_id},
            )
        assert first_manifest_count == 1

    codegen.release_second.set()
    async with build_agent_v2_workflow_worker(
        client,
        backend=backend,
        durable_planner=planner,
        durable_modeling=modeling,
    ):
        result = await asyncio.wait_for(handle.result(), timeout=90)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        steps = (
            await connection.execute(
                text(
                    "SELECT step_key, status, attempt_count FROM step_runs "
                    "WHERE workflow_run_id=:id AND kind='agent_model' "
                    "ORDER BY step_index"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        source_rows = (
            await connection.execute(
                text(
                    "SELECT source_hash, predecessor_source_id "
                    "FROM agent_generated_sources WHERE workflow_run_id=:id "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        manifest_count = await connection.scalar(
            text(
                "SELECT count(*) FROM agent_staging_manifests "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
        selected_steps = list(
            (
                await connection.execute(
                    text(
                        "SELECT sm.plan_step_key FROM agent_seal_manifests sm "
                        "JOIN agent_candidate_seals s ON s.id=sm.seal_id "
                        "WHERE s.candidate_build_id=(SELECT id FROM "
                        "agent_candidate_builds WHERE workflow_run_id=:id) "
                        "ORDER BY sm.ordinal"
                    ),
                    {"id": created.workflow_id},
                )
            ).scalars()
        )
    assert [row["status"] for row in steps] == ["succeeded", "succeeded"]
    assert [row["attempt_count"] for row in steps] == [1, 1]
    assert len(source_rows) == 2
    assert source_rows[0]["predecessor_source_id"] is None
    assert source_rows[1]["predecessor_source_id"] is not None
    assert manifest_count == 2
    assert codegen.calls.count(0) == 1
    assert selected_steps == ["model-02-secondary"]


async def _run_assembly_case(*, fail_step: str | None, modeling=None, **worker_options):
    owner, project_id, initial = await _seed_project(
        f"agent-v2-assembly-{fail_step or 'success'}"
    )
    client = await get_temporal_client()
    modeling = modeling or _V2AssemblyModelingStub(fail_step=fail_step)
    planner = DurableAgentPlanner(
        planner=_V2AssemblyPlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyDecompositionStub(),
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-assembly-{project_id}",
            request_payload={"objective": "创建底座与上盖装配体"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建底座与上盖装配体",
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=modeling,
        **worker_options,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        if fail_step is None:
            result = await asyncio.wait_for(handle.result(), timeout=120)
            assert result["status"] == "succeeded"
        else:
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), timeout=120)
    return owner, created.workflow_id, modeling


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_assembly_executes_parts_then_combine_with_source_edges():
    owner, workflow_id, modeling = await _run_assembly_case(fail_step=None)
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        steps = (
            await connection.execute(
                text(
                    "SELECT step_key, status, attempt_count FROM step_runs "
                    "WHERE workflow_run_id=:id AND kind='agent_model' "
                    "ORDER BY step_index"
                ),
                {"id": workflow_id},
            )
        ).mappings().all()
        edges = (
            await connection.execute(
                text(
                    "SELECT i.ordinal, s.step_key AS input_step "
                    "FROM agent_generated_source_inputs i "
                    "JOIN agent_generated_sources g ON g.id=i.input_source_id "
                    "JOIN step_runs s ON s.id=g.step_run_id "
                    "JOIN agent_generated_sources combined ON combined.id=i.source_id "
                    "JOIN step_runs cs ON cs.id=combined.step_run_id "
                    "WHERE i.tenant_id=:tenant_id "
                    "AND cs.workflow_run_id=:id AND cs.step_key='combine' "
                    "ORDER BY i.ordinal"
                ),
                {"tenant_id": owner.tenant_id, "id": workflow_id},
            )
        ).mappings().all()
        manifests = await connection.scalar(
            text(
                "SELECT count(*) FROM agent_staging_manifests "
                "WHERE workflow_run_id=:id"
            ),
            {"id": workflow_id},
        )
        selected_steps = list(
            (
                await connection.execute(
                    text(
                        "SELECT sm.plan_step_key FROM agent_seal_manifests sm "
                        "JOIN agent_candidate_seals s ON s.id=sm.seal_id "
                        "WHERE s.candidate_build_id=(SELECT id FROM "
                        "agent_candidate_builds WHERE workflow_run_id=:id) "
                        "ORDER BY sm.ordinal"
                    ),
                    {"id": workflow_id},
                )
            ).scalars()
        )
        bom_evidence = (
            await connection.execute(
                text(
                    "SELECT outcome, evidence FROM agent_validation_evidence "
                    "WHERE workflow_run_id=:id AND gate='bom'"
                ),
                {"id": workflow_id},
            )
        ).mappings().one()
        bom_artifacts = list(
            (
                await connection.execute(
                    text(
                        "SELECT a.artifact_kind FROM artifacts a "
                        "JOIN agent_candidate_builds b "
                        "ON b.candidate_revision_id=a.revision_id "
                        "WHERE b.workflow_run_id=:id "
                        "AND a.artifact_kind IN ('bom_json', 'bom_csv') "
                        "ORDER BY a.artifact_kind"
                    ),
                    {"id": workflow_id},
                )
            ).scalars()
        )
        sealed_bom_evidence = await connection.scalar(
            text(
                "SELECT count(*) FROM agent_seal_evidence se "
                "JOIN agent_candidate_seals s ON s.id=se.seal_id "
                "JOIN agent_candidate_builds b ON b.id=s.candidate_build_id "
                "WHERE b.workflow_run_id=:id AND se.gate='bom'"
            ),
            {"id": workflow_id},
        )
    assert [row["step_key"] for row in steps] == [
        "part-01",
        "part-02",
        "combine",
    ]
    assert all(row["status"] == "succeeded" for row in steps)
    assert all(row["attempt_count"] == 1 for row in steps)
    assert [row["input_step"] for row in edges] == ["part-01", "part-02"]
    assert manifests == 3
    assert modeling.calls.count("part-01") == 1
    assert selected_steps == ["combine"]
    assert bom_evidence["outcome"] == "passed"
    assert {
        item["role"] for item in bom_evidence["evidence"]["artifacts"]
    } == {"bom-json", "bom-csv"}
    assert bom_artifacts == ["bom_csv", "bom_json"]
    assert sealed_bom_evidence == 1


@pytest.mark.asyncio(loop_scope="module")
async def test_repaired_assembly_binds_bom_to_sealed_geometry():
    from dataclasses import replace

    class CorrectAssemblyAfterMeasurement(_V2AssemblyModelingStub):
        async def generate_step_source(self, *, step, **kwargs):
            result = await super().generate_step_source(step=step, **kwargs)
            if step.kind != 'assembly_combine':
                return result
            self.correct = result
            wrong = "import cadquery as cq\nresult = cq.Workplane('XY').box(12,20,8)\n"
            return replace(result, source_code=wrong, provenance={**result.provenance,
                           'response_hash': hashlib.sha256(wrong.encode()).hexdigest()})

        async def repair(self, *, failure, decision, **kwargs):
            assert failure['error_code'] == 'geometry_validation_failed'
            return DurableRepairResult(source_code=self.correct.source_code, failure_class=decision.failure_class,
                                       strategy=decision.strategy, provenance=self.correct.provenance)

    provider = CorrectAssemblyAfterMeasurement()
    owner, workflow_id, _ = await _run_assembly_case(fail_step=None, modeling=provider, durable_repair=provider)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        rows = (await conn.execute(text("SELECT gate, outcome, staging_manifest_id, evidence FROM "
            "agent_validation_evidence WHERE workflow_run_id=:id ORDER BY created_at,id"), {'id': workflow_id})).mappings().all()
        sealed = await conn.scalar(text("SELECT sm.staging_manifest_id FROM agent_seal_manifests sm "
            "JOIN agent_candidate_seals s ON s.id=sm.seal_id JOIN agent_candidate_builds b ON b.id=s.candidate_build_id "
            "WHERE b.workflow_run_id=:id AND sm.plan_step_key='combine'"), {'id': workflow_id})
    old, new = [row for row in rows if row['gate'] == 'geometry']
    bom, = [row for row in rows if row['gate'] == 'bom']
    assert old['outcome'] == 'failed' and old['staging_manifest_id'] != sealed
    assert new['outcome'] == bom['outcome'] == 'passed'
    assert sealed == new['staging_manifest_id'] == bom['staging_manifest_id']
    assert bom['evidence']['source_manifest_id'] == str(sealed)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("repair", ["resize", "displace"])
async def test_optional_assembly_optimization_rechecks_bom_before_sealing(repair):
    from dataclasses import replace

    class WidenSupport(_V2AssemblyModelingStub):
        async def generate_step_source(self, *, step, **kwargs):
            result = await super().generate_step_source(step=step, **kwargs)
            if step.step_key == 'part-01':
                # Full-size foot with a narrow support under the lid. The unmodified
                # component and assembly agree, with a real overhang on the lid.
                shape = "cq.Workplane('XY').box(30, 20, .5).union(cq.Workplane('XY').box(5, 5, 4.5).translate((0,0,2.5)))"
                source = result.source_code.replace("cq.Workplane('XY').box(30, 20, 5)", shape)
                assert source != result.source_code
                return replace(result, source_code=source, provenance={**result.provenance,
                               'response_hash': hashlib.sha256(source.encode()).hexdigest()})
            return result

        async def repair(self, *, source_code, failure, decision):
            assert failure['error_code'] == 'dfm_validation_failed'
            # This changes stock in the assembled file without changing the component.
            if repair == 'resize':
                changed = source_code.replace('box(5, 5, 4.5)', 'box(8, 8, 4.5)')
            else:
                changed = source_code.replace('translate((0,0,2.5))', 'translate((7,0,2.5))')
            assert changed != source_code
            return DurableRepairResult(source_code=changed, failure_class=decision.failure_class,
                                       strategy=decision.strategy, provenance=_controlled_provenance())

    provider = WidenSupport()
    owner, wid, _ = await _run_assembly_case(fail_step=None, modeling=provider, durable_repair=provider,
                                             durable_visual=_V2PassingVisualStub())
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        attempts = (await conn.execute(text("SELECT a.status,a.error_code FROM execution_attempts a "
            "JOIN step_runs s ON s.id=a.step_run_id WHERE s.workflow_run_id=:id AND s.kind='agent_bom' "
            "ORDER BY s.step_index"), {'id': wid})).mappings().all()
        change = (await conn.execute(text("SELECT risk_summary,id FROM change_sets WHERE source_workflow_run_id=:id"),
                                    {'id': wid})).mappings().one()
        geometry = (await conn.execute(text("""
            SELECT e.staging_manifest_id, e.outcome, output->>'sha256' AS step_sha256
            FROM agent_validation_evidence e
            JOIN agent_staging_manifests m ON m.id = e.staging_manifest_id
            CROSS JOIN LATERAL jsonb_array_elements(m.manifest->'outputs') AS output
            WHERE e.workflow_run_id = :id AND e.gate = 'geometry' AND output->>'format' = 'step'
            ORDER BY e.created_at, e.id
        """), {'id': wid})).mappings().all()
        bom_id = await conn.scalar(text("SELECT staging_manifest_id FROM agent_validation_evidence "
            "WHERE workflow_run_id=:id AND gate='bom' AND outcome='passed'"), {'id': wid})
    assert [row['outcome'] for row in geometry] == ['passed', 'passed']
    assert geometry[0]['staging_manifest_id'] == bom_id != geometry[1]['staging_manifest_id']
    assert [(row['status'],row['error_code']) for row in attempts] == [('failed','bom_source_geometry_mismatch'),('succeeded',None)]
    risk = next(r for r in change['risk_summary']['items'] if r['gate'] == 'dfm')
    assert risk['optional_repair_failure']['error_code'] == 'bom_source_geometry_mismatch'
    await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                            change_set_id=change['id'], review_note='保留已核对的装配；悬垂风险已知。')
    committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                                        change_set_id=change['id'])
    assert committed.status == 'committed'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        saved = (await conn.execute(text("""
            SELECT c.candidate_revision_id, b.head_revision_id, a.object_key, a.sha256
            FROM change_sets c JOIN project_branches b ON b.id = c.branch_id
            JOIN artifacts a ON a.revision_id = b.head_revision_id AND a.artifact_kind = 'step'
            WHERE c.id = :change
        """), {'change': change['id']})).mappings().one()
    saved_digest = hashlib.sha256(await get_object(saved['object_key'])).hexdigest()
    assert saved['head_revision_id'] == saved['candidate_revision_id']
    assert saved_digest == saved['sha256'] == geometry[0]['step_sha256'] != geometry[1]['step_sha256']
    if evidence_dir := os.getenv('CAD_AGENT_TEST_EVIDENCE_DIR'):
        from pathlib import Path
        Path(evidence_dir).mkdir(parents=True, exist_ok=True)
        (Path(evidence_dir) / f'assembly-rollback-{repair}.json').write_text(json.dumps({
            'workflow_id': str(wid), 'status': committed.status, 'head': str(saved['head_revision_id']),
            'bom_attempts': [dict(row) for row in attempts], 'original_step_sha256': geometry[0]['step_sha256'],
            'rejected_step_sha256': geometry[1]['step_sha256'], 'saved_step_sha256': saved_digest,
        }, indent=2))
    from temporalio.worker import Replayer
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    handle = (await get_temporal_client()).get_workflow_handle(temporal_agent_v2_workflow_id(wid))
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_assembly_partial_failure_preserves_successful_part():
    owner, workflow_id, modeling = await _run_assembly_case(fail_step="part-02")
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        steps = (
            await connection.execute(
                text(
                    "SELECT step_key, status FROM step_runs "
                    "WHERE workflow_run_id=:id AND kind='agent_model' "
                    "ORDER BY step_index"
                ),
                {"id": workflow_id},
            )
        ).mappings().all()
        manifests = (
            await connection.execute(
                text(
                    "SELECT s.step_key FROM agent_staging_manifests m "
                    "JOIN step_runs s ON s.id=m.step_run_id "
                    "WHERE m.workflow_run_id=:id"
                ),
                {"id": workflow_id},
            )
        ).scalars().all()
    by_key = {row["step_key"]: row["status"] for row in steps}
    assert by_key["part-01"] == "succeeded"
    assert by_key["part-02"] == "failed"
    assert "combine" not in by_key
    assert manifests == ["part-01"]
    assert "combine" not in modeling.calls


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_assembly_cancel_stops_active_parts_before_execution():
    owner, project_id, initial = await _seed_project("agent-v2-assembly-cancel")
    client = await get_temporal_client()
    modeling = _BlockingAssemblyModelingStub()
    planner = DurableAgentPlanner(
        planner=_V2AssemblyPlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyDecompositionStub(),
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-assembly-cancel-{project_id}",
            request_payload={"objective": "创建底座与上盖装配体"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建底座与上盖装配体",
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=modeling,
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await asyncio.wait_for(modeling.parts_entered.wait(), timeout=30)
        await handle.signal("cancel_requested", "取消装配体")
        modeling.release_parts.set()
        result = await asyncio.wait_for(handle.result(), timeout=60)
    assert result["status"] == "cancelled"
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        candidate_status = await connection.scalar(
            text(
                "SELECT status FROM agent_candidate_builds "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
        attempt_count = await connection.scalar(
            text(
                "SELECT count(*) FROM execution_attempts "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
    assert candidate_status == "cancelled"
    assert attempt_count == 0


@pytest.mark.skipif(
    os.environ.get("CAD_AGENT_TEST_REAL_LLM") != "1",
    reason="CAD_AGENT_TEST_REAL_LLM=1 is required for provider integration",
)
@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_real_repair_provider_persists_provenance_and_attempt():
    owner, project_id, initial = await _seed_project("agent-v2-real-repair")
    client = await get_temporal_client()
    planner = DurableAgentPlanner(
        planner=_V2PlannerStub(),
        decomposer=_V2DecomposerStub(),
        assembly_planner=_V2AssemblyStub(),
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-real-repair-{project_id}",
            request_payload={"objective": "创建 20x10x4 mm 安装支架"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective="创建 20x10x4 mm 安装支架",
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_planner=planner,
        durable_modeling=_V2BrokenModelingStub(),
        durable_visual=_V2PassingVisualStub(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await _wait_for_status(
            owner,
            created.workflow_id,
            {"waiting_confirmation"},
        )
        await confirm_mcad_workflow(
            created.workflow_id,
            accepted=True,
            note="确认真实修复服务测试",
            workflow_kind="mcad.agent.v2.generate",
        )
        try:
            result = await asyncio.wait_for(handle.result(), timeout=360)
            assert result["status"] == "succeeded"
        except TimeoutError:
            await handle.terminate("real repair provider test timed out")
            raise

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        sources = (
            await connection.execute(
                text(
                    "SELECT id, predecessor_source_id, source_hash, provider, "
                    "model, provider_response_id, request_hash, response_hash "
                    "FROM agent_generated_sources WHERE workflow_run_id=:id "
                    "ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        attempts = (
            await connection.execute(
                text(
                    "SELECT status, error_code FROM execution_attempts "
                    "WHERE workflow_run_id=:id ORDER BY created_at"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().all()
        manifest_count = await connection.scalar(
            text(
                "SELECT count(*) FROM agent_staging_manifests "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
    assert 2 <= len(sources) <= 3
    for previous, current in zip(sources, sources[1:]):
        assert current["predecessor_source_id"] == previous["id"]
        assert current["source_hash"] != previous["source_hash"]
        assert current["provider"] == settings.normalized_llm_provider
        assert current["model"] == settings.llm_model
        assert current["provider_response_id"]
        assert len(current["request_hash"]) == 64
        assert len(current["response_hash"]) == 64
    assert attempts[0]["status"] == "failed"
    assert attempts[0]["error_code"] == "user_code_failed"
    assert all(item["status"] == "succeeded" for item in attempts[1:])
    assert len(attempts) in {5, 7}
    assert manifest_count in {1, 2}


@pytest.mark.skipif(
    os.environ.get("CAD_AGENT_TEST_REAL_LLM") != "1",
    reason="CAD_AGENT_TEST_REAL_LLM=1 is required for provider integration",
)
@pytest.mark.asyncio(loop_scope="module")
async def test_agent_v2_real_planner_retriever_codegen_and_execution_provenance():
    owner, project_id, initial = await _seed_project("agent-v2-real-provider")
    client = await get_temporal_client()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        from app.services.workflow_admission import create_document_workflow as create_workflow

        created = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"agent-v2-real-provider-{project_id}",
            request_payload={"objective": "创建校准块"},
        )
    request = McadAgentWorkflowV2Request(
        workflow_run_id=created.workflow_id,
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        operation="generate",
        objective=(
            "创建一个 20 x 10 x 4 mm 的实心长方体校准块，单位 mm；"
            "不需要孔、圆角、倒角或其他特征；输出 STEP 和 STL。"
        ),
        confirmation_timeout_seconds=60,
    )
    async with build_agent_v2_workflow_worker(
        client,
        backend=get_execution_backend(),
        durable_visual=_V2PassingVisualStub(),
    ):
        handle = await client.start_workflow(
            "McadAgentWorkflowV2",
            request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),
            task_queue=settings.temporal_agent_v2_task_queue,
        )
        await handle.signal(
            "confirmation",
            {"accepted": True, "note": "受控真实 provider 测试确认"},
        )
        result = await asyncio.wait_for(handle.result(), timeout=180)
        assert result["status"] == "succeeded"

    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        source = (
            await connection.execute(
                text(
                    "SELECT source_hash, provider, model, provider_response_id, "
                    "request_hash, response_hash FROM agent_generated_sources "
                    "WHERE workflow_run_id=:id ORDER BY created_at DESC LIMIT 1"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one_or_none()
        if source is None:
            workflow_error = (
                await connection.execute(
                    text(
                        "SELECT status, error_code, error_message "
                        "FROM workflow_runs WHERE id=:id"
                    ),
                    {"id": created.workflow_id},
                )
            ).mappings().one()
            events = (
                await connection.execute(
                    text(
                        "SELECT event_type, payload FROM task_events "
                        "WHERE workflow_run_id=:id ORDER BY sequence"
                    ),
                    {"id": created.workflow_id},
                )
            ).mappings().all()
            raise AssertionError(
                f"real provider produced no source: {dict(workflow_error)}; "
                f"events={[dict(item) for item in events]}"
            )
        manifest = (
            await connection.execute(
                text(
                    "SELECT manifest FROM agent_staging_manifests "
                    "WHERE workflow_run_id=:id ORDER BY created_at DESC LIMIT 1"
                ),
                {"id": created.workflow_id},
            )
        ).mappings().one()
        candidate_failure = await connection.scalar(
            text(
                "SELECT failure_code FROM agent_candidate_builds "
                "WHERE workflow_run_id=:id"
            ),
            {"id": created.workflow_id},
        )
    assert source["provider"] == settings.normalized_llm_provider
    assert source["model"]
    assert source["provider_response_id"]
    assert len(source["request_hash"]) == 64
    assert len(source["response_hash"]) == 64
    assert len(source["source_hash"]) == 64
    assert manifest["manifest"]["outputs"]
    assert candidate_failure is None


@pytest.mark.asyncio(loop_scope="module")
async def test_real_plan_model_validate_confirmation_export_and_replay():
    owner, project_id, initial = await _seed_project("complete")
    client = await get_temporal_client()
    async with build_workflow_worker(client):
        workflow_id, handle = await start_mcad_workflow(
            tenant_id=owner.tenant_id,
            project_id=project_id,
            principal_id=owner.principal_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            kind="generate",
            idempotency_key=f"complete-{project_id}",
            objective="生成 20×10×5 mm 盒体并导出 DXF",
            primary=_box_execution(),
            followup=_dxf_execution(),
        )
        assert (
            await _wait_for_status(
                owner,
                workflow_id,
                {"waiting_confirmation"},
            )
            == "waiting_confirmation"
        )
        await confirm_mcad_workflow(
            workflow_id,
            accepted=True,
            note="测试确认",
        )
        result = await asyncio.wait_for(handle.result(), timeout=60)
        assert result["status"] == "succeeded"
        assert result["committed"] is True

        replay_id, replay_handle = await start_mcad_workflow(
            tenant_id=owner.tenant_id,
            project_id=project_id,
            principal_id=owner.principal_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            kind="generate",
            idempotency_key=f"complete-{project_id}",
            objective="生成 20×10×5 mm 盒体并导出 DXF",
            primary=_box_execution(),
            followup=_dxf_execution(),
        )
        assert replay_id == workflow_id
        assert (await replay_handle.result())["revision_id"] == result["revision_id"]
        await cancel_mcad_workflow(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            workflow_run_id=workflow_id,
            reason="terminal cancellation is an idempotent no-op",
        )

    snapshot = await _snapshot(owner, workflow_id)
    assert snapshot["workflow"]["status"] == "succeeded"
    assert [row["status"] for row in snapshot["attempts"]] == [
        "succeeded",
        "succeeded",
    ]
    assert len(snapshot["artifacts"]) == 3
    assert snapshot["change_set"]["status"] == "committed"
    assert (
        snapshot["change_set"]["head_revision_id"]
        == snapshot["change_set"]["candidate_revision_id"]
    )
    assert [row["sequence"] for row in snapshot["events"]] == list(
        range(1, len(snapshot["events"]) + 1)
    )
    assert (
        sum(
            row["event_type"] == "workflow.plan_recorded"
            for row in snapshot["events"]
        )
        == 1
    )
    assert any(
        row["event_type"] == "attempt.heartbeat"
        for row in snapshot["events"]
    )
    for artifact in snapshot["artifacts"]:
        payload = await get_object(artifact["object_key"])
        assert len(payload) == artifact["size_bytes"]
        assert hashlib.sha256(payload).hexdigest() == artifact["sha256"]


@pytest.mark.asyncio(loop_scope="module")
async def test_real_confirmation_timer_rejects_without_advancing_branch():
    owner, project_id, initial = await _seed_project("timeout")
    client = await get_temporal_client()
    async with build_workflow_worker(client):
        workflow_id, handle = await start_mcad_workflow(
            tenant_id=owner.tenant_id,
            project_id=project_id,
            principal_id=owner.principal_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            kind="generate",
            idempotency_key=f"timeout-{project_id}",
            objective="生成后等待确认超时",
            primary=_box_execution(),
            confirmation_timeout_seconds=1,
        )
        result = await asyncio.wait_for(handle.result(), timeout=60)
    assert result["status"] == "timed_out"
    snapshot = await _snapshot(owner, workflow_id)
    assert snapshot["workflow"]["status"] == "timed_out"
    assert snapshot["change_set"]["status"] == "rejected"
    assert snapshot["change_set"]["head_revision_id"] == initial.revision_id


@pytest.mark.asyncio(loop_scope="module")
async def test_real_cancellation_stops_execution_and_blocks_artifacts():
    owner, project_id, initial = await _seed_project("cancel")
    client = await get_temporal_client()
    async with build_workflow_worker(client):
        workflow_id, handle = await start_mcad_workflow(
            tenant_id=owner.tenant_id,
            project_id=project_id,
            principal_id=owner.principal_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            kind="generate",
            idempotency_key=f"cancel-{project_id}",
            objective="取消长时间建模",
            primary=_box_execution(delay_seconds=20),
        )
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            active = await _snapshot(owner, workflow_id)
            if (
                active["attempts"]
                and active["attempts"][-1]["status"] == "running"
            ):
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("execution attempt never reached running")
        await cancel_mcad_workflow(
            tenant_id=owner.tenant_id,
            principal_id=owner.principal_id,
            workflow_run_id=workflow_id,
            reason="集成测试取消",
        )
        result = await asyncio.wait_for(handle.result(), timeout=30)
    assert result["status"] == "cancelled"
    snapshot = await _snapshot(owner, workflow_id)
    assert snapshot["workflow"]["status"] == "cancelled"
    assert snapshot["attempts"][-1]["status"] == "cancelled"
    assert snapshot["artifacts"] == []
    assert snapshot["change_set"]["status"] == "rejected"


@pytest.mark.asyncio(loop_scope="module")
async def test_nonretryable_user_code_failure_has_no_false_success():
    owner, project_id, initial = await _seed_project("user-code-failure")
    client = await get_temporal_client()
    invalid = McadExecutionRequest(
        step_key="model",
        kind="mcad_model",
        operation="generate",
        mode="3d",
        source_code="raise ValueError('invalid dimensions')\n",
    )
    async with build_workflow_worker(client):
        workflow_id, handle = await start_mcad_workflow(
            tenant_id=owner.tenant_id,
            project_id=project_id,
            principal_id=owner.principal_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            kind="generate",
            idempotency_key=f"user-code-failure-{project_id}",
            objective="验证用户代码失败不会显示成功",
            primary=invalid,
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), timeout=30)
    snapshot = await _snapshot(owner, workflow_id)
    assert snapshot["workflow"]["status"] == "failed"
    assert len(snapshot["attempts"]) == 1
    assert snapshot["attempts"][0]["status"] == "failed"
    assert snapshot["attempts"][0]["error_code"] == "user_code_failed"
    assert snapshot["artifacts"] == []
    assert snapshot["change_set"]["status"] == "pending_review"
    assert snapshot["change_set"]["validation_summary"]["status"] == "failed"
    assert snapshot["change_set"]["head_revision_id"] == initial.revision_id


@pytest.mark.asyncio(loop_scope="module")
async def test_stale_base_fails_persisted_workflow_without_execution():
    owner, project_id, initial = await _seed_project("stale-base")
    # Enqueue against a valid head, then advance it before any worker consumes
    # the operation. Already-stale submissions now fail at the API/DB boundary.
    workflow_id, handle = await start_mcad_workflow(
        tenant_id=owner.tenant_id, project_id=project_id,
        principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, kind="modify",
        idempotency_key=f"stale-workflow-{project_id}", objective="基于过期版本修改",
        primary=_box_execution(),
    )
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        sibling = await create_candidate_change_set(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id,
            created_by_principal_id=owner.principal_id,
            idempotency_key=f"stale-sibling-{project_id}",
            objective="并发变更",
            candidate_manifest={"state": "advanced"},
        )
        assert await compare_and_swap_branch_head(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            branch_id=initial.branch_id,
            expected_head_revision_id=initial.revision_id,
            candidate_revision_id=sibling.candidate_revision_id,
        )
    client = await get_temporal_client()
    async with build_workflow_worker(client):
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), timeout=30)
    snapshot = await _snapshot(owner, workflow_id)
    assert snapshot["workflow"]["status"] == "failed"
    assert snapshot["attempts"] == []
    assert snapshot["artifacts"] == []
    assert snapshot["change_set"] is None


@pytest.mark.asyncio(loop_scope="module")
async def test_worker_process_crash_retries_with_new_fenced_attempt():
    owner, project_id, initial = await _seed_project("restart")
    workflow_id, handle = await start_mcad_workflow(
        tenant_id=owner.tenant_id,
        project_id=project_id,
        principal_id=owner.principal_id,
        branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,
        kind="generate",
        idempotency_key=f"restart-{project_id}",
        objective="Worker 崩溃后恢复",
        primary=_box_execution(delay_seconds=8),
    )
    env = {
        **os.environ,
        "DATABASE_URL": TEST_DATABASE_URL,
        "TEMPORAL_TARGET": settings.temporal_target,
        "TEMPORAL_TASK_QUEUE": settings.temporal_task_queue,
        "TEMPORAL_AGENT_V2_TASK_QUEUE": settings.temporal_agent_v2_task_queue,
        "SANDBOX_RUNTIME": settings.sandbox_runtime,
        "SANDBOX_COMMAND": settings.sandbox_command,
        "SANDBOX_IMAGE": settings.sandbox_image,
        "DURABLE_CONTROL_PLANE_ENABLED": "true",
        "AUTH_REQUIRED": "false",
    }
    api_port = _available_port()
    api = await _start_api(env, api_port)
    first = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.workers.workflow_worker",
        cwd=str(ROOT),
        env=env,
    )
    second = None
    restarted_api = None
    try:
        deadline = asyncio.get_running_loop().time() + 20
        while asyncio.get_running_loop().time() < deadline:
            snapshot = await _snapshot(owner, workflow_id)
            if snapshot["attempts"] and snapshot["attempts"][-1]["status"] == "running":
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("first worker never started an execution attempt")
        first.send_signal(signal.SIGKILL)
        await first.wait()
        api.send_signal(signal.SIGKILL)
        await api.wait()

        second = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.workers.workflow_worker",
            cwd=str(ROOT),
            env=env,
        )
        await _wait_for_status(
            owner,
            workflow_id,
            {"waiting_confirmation"},
            timeout=45,
        )
        # Keep the API down while the worker recovers. Restarting it after
        # kernel execution also avoids an unrelated memory peak on small VMs.
        restarted_api = await _start_api(env, api_port)
        await confirm_mcad_workflow(workflow_id, accepted=True, note="恢复后确认")
        result = await asyncio.wait_for(handle.result(), timeout=45)
        assert result["status"] == "succeeded"
    finally:
        for process in (first, second, api, restarted_api):
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()

    snapshot = await _snapshot(owner, workflow_id)
    assert len(snapshot["attempts"]) == 2
    assert snapshot["attempts"][0]["status"] == "failed"
    assert snapshot["attempts"][0]["error_code"] == (
        "superseded_by_temporal_retry"
    )
    assert snapshot["attempts"][1]["status"] == "succeeded"
    assert len(snapshot["artifacts"]) == 2
    assert snapshot["change_set"]["status"] == "committed"
    assert (
        snapshot["change_set"]["head_revision_id"]
        == snapshot["change_set"]["candidate_revision_id"]
    )

class _EngineeringAcceptancePlanner(DurableAgentPlanner):
    """Fault injection only at requirement interpretation, never at measurement."""
    def __init__(self, diameter):
        super().__init__(planner=_NativeBudgetRequirements())
        self.diameter=diameter

    def compose_freecad_generation(self,*args,**kwargs):
        plan=super().compose_freecad_generation(*args,**kwargs)
        contract=plan.design_brief.acceptance
        checks=tuple(c.model_copy(update={'nominal':self.diameter})
            if c.kind=='hole_diameter' and contract.schema_version=='engineering-acceptance.v1' else c for c in contract.checks)
        brief=plan.design_brief.model_copy(update={'acceptance':contract.model_copy(update={'checks':checks})})
        policy=plan.validation_policy.model_copy(update={'geometry':plan.validation_policy.geometry.model_copy(update={'repair_budget':0})})
        return plan.model_copy(update={'design_brief':brief,'validation_policy':policy})


class _RequirementsToolFixture:
    """Controlled provider replies through the real requirements parser/repair."""
    def __init__(self, objective):
        self.objective=objective
        self.calls=0

    async def create(self, **kwargs):
        from openai.types.chat import ChatCompletion
        self.calls+=1
        assert kwargs['tools'][0]['function']['name']=='submit_cad_plan'
        value=await _NativeBudgetRequirements().plan_new(
            [{'role':'user','content':self.objective}],require_acceptance=True)
        payload=value.model_dump(mode='json')
        if 'AcceptanceContractV2' in kwargs['tools'][0]['function']['parameters'].get('$defs', {}):
            from app.contracts.acceptance_v2 import AcceptanceContractV2
            from app.validation.requirement_binding import extract_requirements
            records=extract_requirements(self.objective)
            assert not records['unsupported']
            payload['design_brief']['acceptance']=AcceptanceContractV2.model_validate({'objective':self.objective,'checks':[
                {'check_id':r['property'].replace('_','-'), 'binding_ref':r['requirement_id'], 'kind':r['kind'],
                 'description':r['property'], 'source_quote':r['source_quote'], 'comparison':r['comparison'], 'scope':r['scope']}
                for r in records['requirements']]}).model_dump(mode='json')
        if self.calls==1:
            next(c for c in payload['design_brief']['acceptance']['checks'] if c['kind']=='hole_position')['scope']['axis']=None
        else:
            assert kwargs['messages'][-1]['tool_call_id']=='requirements-1'
            assert 'hole positions' in kwargs['messages'][-1]['content']
        return ChatCompletion(id=f'requirements-{self.calls}',model='controlled-requirements',created=1,
            object='chat.completion',choices=[{'index':0,'finish_reason':'tool_calls','message':{
                'role':'assistant','tool_calls':[{'id':f'requirements-{self.calls}','type':'function',
                    'function':{'name':'submit_cad_plan','arguments':json.dumps(payload)}}]}}])


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('wrong_dimension', [False, True])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_unsupported_measurement_reaches_native_execution_but_cannot_certify_success(wrong_dimension):
    from app.services.workflow_admission import create_document_workflow
    class UnsupportedMeasurement(DurableAgentPlanner):
        async def requirements_generation(self, objective, **kwargs):
            value=await _NativeBudgetRequirements().plan_new(
                [{'role':'user','content':objective}],require_acceptance=True)
            acceptance=value.design_brief.acceptance.model_copy(update={
                'verification_limits':('Controlled unsupported required measurement',)})
            if wrong_dimension:
                acceptance=acceptance.model_copy(update={'checks': tuple(
                    check.model_copy(update={'nominal':9.}) if check.kind=='hole_depth' else check
                    for check in acceptance.checks)})
            return value.model_copy(update={'design_brief':value.design_brief.model_copy(update={
                'acceptance':acceptance,'open_questions':[]})})
    owner,project_id,initial=await _seed_project('verification-unavailable')
    objective='Create a part with a required unsupported measurement.'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'unsupported-{project_id}',request_payload={'objective':objective})
    request=McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',objective=objective)
    class CountedNativeProgram(_NativeAPIProgramFixture):
        calls=0
        async def generate(self, **kwargs):
            self.calls+=1
            return await super().generate(**kwargs)
        async def repair(self, **kwargs):
            pytest.fail('Editing CAD cannot resolve an unsupported required measurement')
    native_program=CountedNativeProgram()
    client=await get_temporal_client()
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=UnsupportedMeasurement(),freecad_operations=native_program):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        with pytest.raises(WorkflowFailureError) as error:
            await handle.result()
        from app.workflows.agent_v2 import McadAgentWorkflowV2
        cause=McadAgentWorkflowV2._root_application_error(error.value)
        assert cause is not None and cause.type=='agent_geometry_validation_failed'
        assert cause.details[0]['outcome']=='indeterminate'
        assert native_program.calls==1
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        assert await conn.scalar(text("SELECT count(*) FROM task_events WHERE workflow_run_id=:id AND event_type='agent.requirements.completed'"),{'id':created.workflow_id})==1
        assert await conn.scalar(text('SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id'),{'id':created.workflow_id})>0
        assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
        status=await conn.scalar(text('SELECT status FROM workflow_runs WHERE id=:id'),{'id':created.workflow_id})
        assert status=='failed'
        assert await conn.scalar(text('SELECT error_code FROM workflow_runs WHERE id=:id'),{'id':created.workflow_id})=='agent_geometry_validation_failed'
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
            {'id':initial.branch_id})==initial.revision_id
        report=await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id':created.workflow_id})
        assert report['acceptance_contract']['verification_limits']==['Controlled unsupported required measurement']
        measured=next(row for row in report['acceptance']['evidence'] if row['check_id']=='hole-depth')
        assert measured['measured']==[8.]
        assert measured['outcome']==('failed' if wrong_dimension else 'passed')


class _NativeAPIProgramFixture:
    """Fixed native program as input; no execution or validation output is faked."""
    def __init__(self, *, missing_export=False, document_name='Model'):
        self.missing_export = missing_export
        self.document_name = document_name
        self.repairs = 0

    async def generate(self,**kwargs):
        from app.freecad.contracts import FreeCADOperationPlan
        from app.freecad.operation_generator import FreeCADOperationGenerationResult
        plan=FreeCADOperationPlan.model_validate({'document_name':self.document_name,'operations':[
            {'op_id':'native-program','action':'api.execute','args':{'source':
                "base=document.addObject('Part::Box','Base')\nbase.Length=60;base.Width=40;base.Height=8\n"
                "tool=document.addObject('Part::Cylinder','Tool');tool.Radius=3;tool.Height=8\n"
                "tool.Placement.Base=App.Vector(30,20,0)\n"
                "cut=document.addObject('Part::Cut','Final');cut.Base=base;cut.Tool=tool\n"}},
            {'op_id':'export','action':'document.export','args':{'formats':['fcstd','step','stl'],
                'objects':['MissingFinal' if self.missing_export else 'Final']}}]})
        source=plan.model_dump_json()
        return FreeCADOperationGenerationResult(operation_plan=plan,source_code=source,
            generator_kind='controlled_native_api_program',provenance={**_controlled_provenance(),
                'provider':'controlled-native-program','response_hash':hashlib.sha256(source.encode()).hexdigest()})

    async def repair(self, **kwargs):
        from app.freecad.operation_generator import FreeCADOperationGenerator
        from tests.test_freecad_agent_tools import ProviderTurns, call
        from tests.constraint_incident import fixture_provenance
        self.repairs += 1
        assert kwargs['failure']['error_code'] == 'object_not_found'
        objects = json.loads(kwargs['failure']['details']['available_objects_json'])
        assert any(obj['name'] == 'Final' for obj in objects)
        corrected = await _NativeAPIProgramFixture(document_name=self.document_name).generate()
        provider = ProviderTurns([call('freecad_execute_api', _native_tool_request(json.loads(corrected.source_code)))])
        return await FreeCADOperationGenerator(client=provider, provenance_reader=fixture_provenance).repair(**kwargs)


def _native_tool_request(plan):
    """Serialize controlled native input through the public API tool envelope."""
    assert [op['action'] for op in plan['operations']] == ['api.execute', 'document.export']
    return {**{key: value for key, value in plan.items() if key not in {'operations', 'schema_version'}},
        'op_id': plan['operations'][0]['op_id'], 'export_id': plan['operations'][1]['op_id'],
        **plan['operations'][0]['args'], **plan['operations'][1]['args']}


class _CurvedPanelToolFixture:
    """Real tool dispatch and native surface construction, controlled LLM input."""
    def __init__(self, *, invalid_repair=False):
        from types import SimpleNamespace
        from app.freecad.operation_generator import FreeCADOperationGenerator
        self.calls=0
        self.invalid_repair = invalid_repair
        self.engine=FreeCADOperationGenerator(client=SimpleNamespace(chat=SimpleNamespace(completions=self)),
            provenance_reader=lambda:{**_controlled_provenance(),'finish_reason':'tool_calls'})

    async def create(self, **kwargs):
        from openai.types.chat import ChatCompletion
        self.calls+=1
        if self.calls==1:
            name,args='freecad_discover',{'module':'Part','symbol':'Shape.makeOffsetShape'}
        else:
            name='freecad_execute_api'
            args={'operations':[
                {'op_id':'curved-panel','action':'api.execute','args':{'source':
                    "surface=Part.BezierSurface()\nsurface.increase(2,2)\n"
                    "for i,x in enumerate([-10,0,10],1):\n"
                    " for j,y in enumerate([-10,0,10],1):\n"
                    "  surface.setPole(i,j,App.Vector(x,y,[2,-2,2][i-1]+[2,-2,2][j-1]))\n"
                    "panel=document.addObject('PartDesign::Feature','Panel')\n"
                    f"panel.Shape=surface.toShape().makeOffsetShape({-1 if self.invalid_repair and self.calls > 2 else -2},1e-7,fill=True)\n"
                    + ("panel.Placement.Rotation=App.Rotation(App.Vector(0,0,1),30)\n" if self.calls>2 else '')}},
                {'op_id':'export','action':'document.export','args':{'formats':['fcstd','step','stl'],'objects':['Panel']}}]}
            args = _native_tool_request(args)
        return ChatCompletion(id=f'curve-{self.calls}',model='controlled-curved-panel',created=1,
            object='chat.completion',choices=[{'index':0,'finish_reason':'tool_calls','message':{
                'role':'assistant','tool_calls':[{'id':f'curve-{self.calls}','type':'function',
                    'function':{'name':name,'arguments':json.dumps(args)}}]}}])

    async def generate(self, **kwargs):
        return await self.engine._complete(user_payload={'task':'generate'},generator_kind='controlled_curve_tool',
            output_formats=kwargs['output_formats'],rejection_sink=kwargs.get('rejection_sink'))

    async def repair(self, **kwargs):
        # Rotate the real panel about the build axis. This changes the candidate
        # without fixing its overhangs; repeated inspection must retain failure.
        return await self.engine.repair(**kwargs)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('required_thickness,dfm_mode,invalid_repair',[
    (2,'advisory',False),(2,'required',False),(3,'advisory',False),
    (2,'advisory',True),(2,'required',True)], ids=[
        '2-advisory', '2-required', '3-advisory', '2-advisory-invalid-repair', '2-required-invalid-repair'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_curved_panel_tool_requires_whole_material_thickness_before_commit(required_thickness,dfm_mode,invalid_repair):
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from app.models.schemas import CADPlan,DesignBrief
    from app.contracts.acceptance import AcceptanceContract
    class CurveRequirements(DurableAgentPlanner):
        async def requirements_generation(self,objective,**kwargs):
            criteria=AcceptanceContract.model_validate({'objective':objective,'checks':[
                {'check_id':'whole-wall','kind':'wall_thickness','nominal':required_thickness,
                 'description':'whole panel normal thickness','source_quote':objective},
                {'check_id':'single-solid','kind':'solid_count','nominal':1,
                 'description':'one part','source_quote':objective}]})
            return CADPlan(description=objective,part_type='custom',dimensions={},features=['curved panel'],
                design_brief=DesignBrief(acceptance=criteria,open_questions=['必须确认：受控曲面验收测试']))
        async def decompose_generation(self,plan):
            return None
        def compose_freecad_generation(self,*args,**kwargs):
            from app.agent.durable_plan import GateMode
            plan=super().compose_freecad_generation(*args,**kwargs)
            # Exercise both advisory and required manufacturing gates with the
            # same geometry. Neither mode may relabel the real FDM result.
            policy=plan.validation_policy.model_copy(update={
                'geometry':plan.validation_policy.geometry.model_copy(update={'repair_budget':0}),
                'dfm':plan.validation_policy.dfm.model_copy(update={'mode':GateMode(dfm_mode),'repair_budget':0})})
            return plan.model_copy(update={'validation_policy':policy})
    owner,project_id,initial=await _seed_project('curved-panel-acceptance')
    objective=f'Create one freeform curved panel with {required_thickness} mm whole-part normal wall thickness.'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'curved-{project_id}',request_payload={'objective':objective})
    request=McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',objective=objective)
    client=await get_temporal_client();provider=_CurvedPanelToolFixture(invalid_repair=invalid_repair)
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=CurveRequirements(),durable_visual=_V2PassingVisualStub(),freecad_operations=provider):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        await _wait_for_status(owner,created.workflow_id,{'waiting_confirmation'})
        await confirm_mcad_workflow(created.workflow_id,accepted=True,note='Independent full panel measurement',workflow_kind='mcad.agent.v2.generate')
        can_commit=required_thickness==2 and dfm_mode=='advisory'
        if can_commit:
            result=await handle.result()
            assert result['status']=='succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as failure:
                await handle.result()
            assert failure.value.cause.type==('agent_dfm_validation_failed' if required_thickness==2 and not invalid_repair else 'agent_geometry_validation_failed')
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        report=await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry' ORDER BY created_at LIMIT 1"),{'id':created.workflow_id})
        wall=next(e for e in report['acceptance']['evidence'] if e['check_id']=='whole-wall')
        assert wall['method']=='whole_part_certified_normal_layer_coverage'
        assert all(abs(v-2)<1e-7 for v in wall['measured'])
        assert wall['outcome']==('passed' if required_thickness==2 else 'failed')
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==initial.revision_id
        if required_thickness==2:
            reports=(await conn.execute(text("SELECT mode,outcome,evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='dfm'"),{'id':created.workflow_id})).mappings().all()
            assert len(reports)==(1 if invalid_repair else 2)  # Invalid geometry never reaches a second DFM inspection.
            assert all(dfm['mode']==dfm_mode and dfm['outcome']=='failed' for dfm in reports)
            assert all(any(v['rule_id']=='fdm_overhang' for v in dfm['evidence']['violations']) for dfm in reports)
        if not can_commit:
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
        if can_commit and invalid_repair:
            risk = await conn.scalar(text('SELECT risk_summary FROM change_sets WHERE source_workflow_run_id=:id'), {'id':created.workflow_id})
            dfm_risk = next(item for item in risk['items'] if item['gate'] == 'dfm')
            assert dfm_risk['optional_repair_failure']['error_code'] == 'agent_geometry_validation_failed'
            sealed_geometry = await conn.scalar(text('''SELECT e.evidence FROM agent_validation_evidence e
                JOIN agent_seal_evidence s ON s.evidence_id=e.id
                WHERE e.workflow_run_id=:id AND e.gate='geometry' '''), {'id':created.workflow_id})
            assert sealed_geometry['outcome'] == 'passed'
            assert await conn.scalar(text("SELECT count(*) FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry' AND outcome='failed'"), {'id':created.workflow_id}) == 1
    if can_commit:
        from app.services.change_sets import ValidationRequired
        change_set=UUID(result['change_set_id'])
        with pytest.raises(ValidationRequired,match='风险审查意见'):
            await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,
            change_set_id=change_set,review_note='仅保存几何设计；已知悬垂需要支撑，尚不批准直接制造。')
        committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        assert committed.status=='committed'
    assert provider.calls==(3 if required_thickness==2 else 2)
    from temporalio.worker import Replayer
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


class _NativeToolProgramFixture:
    """Scripted provider calls; production tool protocol, execution and gates."""
    def __init__(self, *, fail_first=False):
        from types import SimpleNamespace
        from app.freecad.operation_generator import FreeCADOperationGenerator
        self.calls = 0
        self.fail_first = fail_first
        self.engine = FreeCADOperationGenerator(client=SimpleNamespace(chat=SimpleNamespace(completions=self)),
            provenance_reader=lambda: {**_controlled_provenance(), 'finish_reason':'tool_calls'})

    async def create(self, **kwargs):
        from openai.types.chat import ChatCompletion
        self.calls += 1
        assert kwargs['tools'] and kwargs['tool_choice']=='auto'
        if self.calls==1:
            name,args='freecad_discover',{'module':'Part','symbol':'makeBox'}
        else:
            generated=await _NativeAPIProgramFixture().generate()
            args=json.loads(generated.source_code)
            if self.calls==2 and self.fail_first:
                args['operations'][0]['args']['source']="raise RuntimeError('controlled native tool failure')"
            name='freecad_execute_api'
            args = _native_tool_request(args)
        return ChatCompletion(id=f'controlled-tool-{self.calls}',model='controlled-tools',created=1,
            object='chat.completion',choices=[{'index':0,'finish_reason':'tool_calls','message':{
                'role':'assistant','tool_calls':[{'id':f'call-{self.calls}','type':'function',
                    'function':{'name':name,'arguments':json.dumps(args)}}]}}])

    async def generate(self, **kwargs):
        return await self.engine._complete(user_payload={'task':'generate'},generator_kind='controlled_tool_protocol',
            output_formats=kwargs['output_formats'],rejection_sink=kwargs.get('rejection_sink'))

    async def repair(self, **kwargs):
        return await self.engine.repair(**kwargs)


class _LiveToolProvider:
    """Exercise the paid model tool path, bypassing only the deterministic compiler.

    Requirement/vision fixtures are explicit; CAD execution and final STEP
    acceptance remain real. This isolates tools, not end-user success rates.
    """
    def __init__(self):
        from app.freecad.operation_generator import FreeCADOperationGenerator
        self.engine = FreeCADOperationGenerator()

    async def generate(self, **kwargs):
        plan=kwargs['plan']
        return await self.engine._complete(user_payload={'task':'generate',
            'agent_plan':{'objective':plan.objective}, 'requirements':kwargs['requirements'],
            'instruction':'Before building, use freecad_describe_operation to check the exact schema of a modeling operation you will use.',
            'required_export_formats':['fcstd',*kwargs['output_formats']]},
            generator_kind='live_freecad_tools', output_formats=kwargs['output_formats'],
            rejection_sink=kwargs.get('rejection_sink'))

    async def repair(self, **kwargs):
        return await self.engine.repair(**kwargs)


class _CheckpointToolFixture(_NativeToolProgramFixture):
    """Fixed tool inputs; checkpoints, restart reads, kernel and measurements are real."""
    async def create(self, **kwargs):
        from openai.types.chat import ChatCompletion
        self.calls += 1
        payload = json.loads(kwargs['messages'][1]['content'])
        state = payload.get('base_freecad_state')
        replies = [m for m in kwargs['messages'] if m['role']=='tool']
        if state and not replies:
            name, args = 'freecad_inspect', {'objects':['Base'], 'fields':['properties','geometry']}
        else:
            name = 'freecad_execute_api'
            if not state:
                program = "base=document.addObject('Part::Box','Base')\nbase.Length=60;base.Width=40;base.Height=8"
                mode, roots, formats = 'checkpoint', ['Base'], ['fcstd']
            else:
                assert 'Base' in json.dumps(state)
                if payload.get('task')!='repair':
                    feedback=payload['execution_feedback']
                    assert feedback['status']=='executed' and feedback['saved_revision'] is None
                program = ("base=document.getObject('Base')\n"
                    "assert base is not None and abs(base.Shape.Volume-19200)<1e-6\n"
                    "tool=document.addObject('Part::Cylinder','Tool');tool.Radius=3;tool.Height=8\n"
                    "tool.Placement.Base=App.Vector(30,20,0)\n"
                    "cut=document.addObject('Part::Cut','Final');cut.Base=base;cut.Tool=tool")
                if self.fail_first and payload.get('task')!='repair':
                    # The failed attempt creates an object before failing. The
                    # repair must load the clean checkpoint, with no leaked Tool.
                    program += "\nraise RuntimeError('controlled incremental failure')"
                mode, roots, formats = 'final', ['Final'], ['fcstd','step','stl']
            args={'execution_mode':mode,'operations':[
                {'op_id':'program','action':'api.execute','args':{'source':program}},
                {'op_id':'export','action':'document.export','args':{'objects':roots,'formats':formats}}]}
            args = _native_tool_request(args)
        return ChatCompletion(id=f'checkpoint-{self.calls}',model='checkpoint-fixture',created=1,
            object='chat.completion',choices=[{'index':0,'finish_reason':'tool_calls','message':{
                'role':'assistant','tool_calls':[{'id':f'checkpoint-call-{self.calls}','type':'function',
                    'function':{'name':name,'arguments':json.dumps(args)}}]}}])

    async def generate(self, **kwargs):
        if kwargs.get('execution_feedback'):
            return await self.engine.generate(**kwargs)
        return await self.engine._complete(user_payload={'task':'generate','checkpoint_enabled':kwargs['checkpoint_enabled']},
            generator_kind='checkpoint-fixture', output_formats=kwargs['output_formats'])


class _LiveCheckpointProvider(_LiveToolProvider):
    """Paid tool-loop probe with frozen requirements, real intermediate CAD state."""
    async def generate(self, **kwargs):
        if kwargs.get('execution_feedback'):
            return await self.engine.generate(**kwargs)
        return await self.engine._complete(user_payload={
            'task':'generate','checkpoint_enabled':True,
            'agent_plan':{'objective':kwargs['plan'].objective},
            'requirements':kwargs['requirements'],
            'instruction':'Use freecad_describe_operation for a needed schema first. For this tool protocol contract, '
                'execute the plate stock as execution_mode=checkpoint, exporting fcstd; leave the hole for the '
                'next turn after the actual checkpoint is returned. Do not claim completion. The next turn '
                'must inspect that verified state, add the requested centered through hole, and export the final formats.',
            'required_export_formats':['fcstd',*kwargs['output_formats']]},
            generator_kind='live_freecad_checkpoint', output_formats=kwargs['output_formats'],
            rejection_sink=kwargs.get('rejection_sink'))


class _RestartCheckpointFixture(_CheckpointToolFixture):
    def __init__(self):
        super().__init__()
        self.entered=asyncio.Event()
        self.release=asyncio.Event()
    async def generate(self, **kwargs):
        if kwargs.get('execution_feedback') and not self.release.is_set():
            self.entered.set()
            await self.release.wait()
        return await super().generate(**kwargs)


class _SlowCheckpointFixture(_CheckpointToolFixture):
    async def create(self, **kwargs):
        response=await super().create(**kwargs)
        call=response.choices[0].message.tool_calls[0]
        if call.function.name=='freecad_execute_api':
            args=json.loads(call.function.arguments)
            if args['execution_mode']=='final':
                args['source']='import time\ntime.sleep(5)\n'+args['source']
                call.function.arguments=json.dumps(args)
        return response


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('interruption',['generation','execution','cancel'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_freecad_checkpoint_survives_worker_restart_without_rebuilding_base(interruption,monkeypatch):
    from app.services.workflow_admission import create_document_workflow
    from tests.native_runtime import native_execution_active
    owner,project_id,initial=await _seed_project('checkpoint-restart')
    objective='Create a 60x40x8 mm plate with one centered 6 mm through hole.'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'checkpoint-restart-{project_id}',request_payload={'objective':objective})
    request=McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',objective=objective)
    client=await get_temporal_client()
    generator=_RestartCheckpointFixture() if interruption=='generation' else _SlowCheckpointFixture()
    backend=get_execution_backend()
    # Inspect the real image before shortening the legacy modeling deadline.
    # Image inspection has its own test for the deliberately short deadline.
    await asyncio.to_thread(backend.runtime_snapshot)
    # A configured legacy one-second fallback must not kill the new leased CAD
    # job, including its deliberately slower real FreeCAD program.
    monkeypatch.setattr(settings,'sandbox_timeout_s',1)
    original_execute=backend.execute
    native_specs=[]
    async def observe(spec,**kwargs):
        assert spec.limits.timeout_seconds is None
        if spec.capability=='mcad.freecad':native_specs.append(spec)
        return await original_execute(spec,**kwargs)
    monkeypatch.setattr(backend,'execute',observe)
    worker_args=dict(backend=backend,durable_planner=_EngineeringAcceptancePlanner(6),
                     durable_visual=_V2PassingVisualStub(),freecad_operations=generator)
    async with build_agent_v2_workflow_worker(client,**worker_args):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        await _wait_for_status(owner,created.workflow_id,{'waiting_confirmation'})
        await confirm_mcad_workflow(created.workflow_id,accepted=True,note='Checkpoint restart contract',workflow_kind='mcad.agent.v2.generate')
        if interruption=='generation':
            await generator.entered.wait()
        else:
            # Observe native execution on either supported engine, not merely
            # a queued activity or a CLI which has not created its container.
            async def wait_native_execution():
                while len(native_specs)<2 or not await asyncio.to_thread(native_execution_active,backend):
                    await asyncio.sleep(0.05)
            await asyncio.wait_for(wait_native_execution(),120)
        async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
            before=(await conn.execute(text('SELECT id,manifest_hash FROM agent_staging_manifests WHERE workflow_run_id=:id'),{'id':created.workflow_id})).mappings().one()
        assert generator.calls==(1 if interruption=='generation' else 3)
        if interruption=='cancel':
            await cancel_mcad_workflow(tenant_id=owner.tenant_id,principal_id=owner.principal_id,
                workflow_run_id=created.workflow_id,reason='Cancel active native checkpoint continuation')
            result=await handle.result()
            assert result['status']=='cancelled'
            async def wait_native_stopped():
                while await asyncio.to_thread(native_execution_active,backend):
                    await asyncio.sleep(0.05)
            await asyncio.wait_for(wait_native_stopped(),30)
    assert not await asyncio.to_thread(native_execution_active,backend)
    if interruption=='cancel':
        async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT count(*) FROM agent_staging_manifests WHERE workflow_run_id=:id'),{'id':created.workflow_id})==1
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
        return
    # A new worker must consume the persisted native checkpoint. The provider
    # has never emitted the second transaction and no in-memory document exists.
    if interruption=='generation':generator.release.set()
    async with build_agent_v2_workflow_worker(client,**worker_args):
        result=await handle.result()
        assert result['status']=='succeeded'
    assert generator.calls==3  # one first execute, then inspect and final execute
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        after=(await conn.execute(text('SELECT id,manifest_hash FROM agent_staging_manifests WHERE workflow_run_id=:id ORDER BY created_at'),{'id':created.workflow_id})).mappings().all()
        assert len(after)==2 and dict(after[0])==dict(before)
        assert await conn.scalar(text("SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id AND status='succeeded' AND result_payload->>'source_id'=(SELECT manifest->>'source_id' FROM agent_staging_manifests WHERE id=:manifest)"),{'id':created.workflow_id,'manifest':before['id']})==1


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.skipif(not REAL_FREECAD_AGENT, reason='paid FreeCAD tool provider explicitly enabled')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_agent_v2_live_freecad_tools_contract():
    await test_native_engineering_acceptance_gates_commit(6, 'live_tools')


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.skipif(not REAL_FREECAD_AGENT, reason='paid checkpoint provider explicitly enabled')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_agent_v2_live_freecad_checkpoint_contract():
    await test_native_engineering_acceptance_gates_commit(6, 'live_checkpoints')


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('required_diameter',[6,7])
@pytest.mark.parametrize('execution_path',['typed','api','api_named_document','api_export_repair','tools','tool_repair','checkpoint','checkpoint_repair','requirements_tool'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_native_engineering_acceptance_gates_commit(required_diameter,execution_path,output_formats=('step','stl')):
    """Real Temporal→FreeCAD→STEP→S3→DB→seal/commit, controlled requirements/vision.

    The negative deliberately plans a 6 mm hole while the frozen criterion asks
    for 7 mm. A correct volume/bounds/closed-solid check must not authorize it.
    """
    from app.services.workflow_admission import create_document_workflow
    owner,project_id,initial=await _seed_project('engineering-acceptance')
    objective=f'Create a 60x40x8 mm plate with one centered {required_diameter} mm through hole.'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'engineering-{project_id}',request_payload={'objective':objective,
                'branch_id':str(initial.branch_id),'expected_base_revision_id':str(initial.revision_id),
                'output_formats':list(output_formats)})
    request=McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',objective=objective,
        output_formats=output_formats)
    client=await get_temporal_client()
    operation_generator = (_LiveCheckpointProvider() if execution_path=='live_checkpoints' else
        _LiveToolProvider() if execution_path=='live_tools' else
        _CheckpointToolFixture(fail_first=execution_path=='checkpoint_repair') if execution_path.startswith('checkpoint') else
        _NativeAPIProgramFixture(document_name='BEFORE_AFTER_PROGRAM_STATUS_INVOCATION_MODULES_GUI') if execution_path=='api_named_document' else
        # The requirement fixture answers only planning calls. Use the same independent
        # 6 mm native program for both the matching and mismatching measurement targets.
        _NativeAPIProgramFixture(missing_export=execution_path=='api_export_repair')
        if execution_path in {'api','api_export_repair','requirements_tool'} else
        _NativeToolProgramFixture(fail_first=execution_path=='tool_repair') if execution_path in {'tools','tool_repair'} else None)
    durable_planner=_EngineeringAcceptancePlanner(required_diameter)
    requirements_provider=None
    if execution_path=='requirements_tool':
        from types import SimpleNamespace
        from tests.intake_semantics import RecordedContractPlanner
        requirements_provider=_RequirementsToolFixture(objective)
        durable_planner.planner=RecordedContractPlanner()
        durable_planner.planner._client=SimpleNamespace(chat=SimpleNamespace(completions=requirements_provider))
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=durable_planner,durable_visual=_V2PassingVisualStub(),
            **({'freecad_operations':operation_generator} if operation_generator else {})):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        await _wait_for_status(owner,created.workflow_id,{'waiting_confirmation'})
        await confirm_mcad_workflow(created.workflow_id,accepted=True,note='Deterministic measurement contract test',workflow_kind='mcad.agent.v2.generate')
        if required_diameter==6:
            result=await handle.result()
            assert result['status']=='succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            assert error.value.cause.type=='agent_geometry_validation_failed'
    if requirements_provider:
        assert requirements_provider.calls==2
    if execution_path == 'api_export_repair':
        assert operation_generator.repairs == 1
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        rows=(await conn.execute(text("SELECT id,outcome,evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),{'id':created.workflow_id})).mappings().all()
        assert len(rows)==1
        report=rows[0]['evidence'];assert report['request_sha256']
        measured={e['check_id']:e for e in report['acceptance']['evidence']}
        assert measured['hole-diameter']['measured']==[6]
        criteria={c['check_id']:c for c in report['acceptance_contract']['checks']}
        assert criteria['hole-diameter'].get('nominal',criteria['hole-diameter'].get('comparison',{}).get('value'))==required_diameter
        if execution_path == 'api_export_repair':
            assert await conn.scalar(text("SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),{'id':created.workflow_id}) == 1
            assert await conn.scalar(text("SELECT count(*) FROM agent_staging_manifests m JOIN execution_attempts a ON a.id=m.execution_attempt_id WHERE m.workflow_run_id=:id AND a.status<>'succeeded'"),{'id':created.workflow_id}) == 0
        if output_formats==('stl',):
            manifest=await conn.scalar(text('SELECT manifest FROM agent_staging_manifests WHERE workflow_run_id=:id'),{'id':created.workflow_id})
            assert 'step' not in {a['format'] for a in manifest['outputs']}
            assert [a['format'] for a in manifest['verification_outputs']]==['step']
            assert any(a['sha256']==manifest['verification_outputs'][0]['sha256'] for a in report['artifacts'])
        if execution_path=='live_checkpoints':
            staged=(await conn.execute(text('SELECT manifest FROM agent_staging_manifests WHERE workflow_run_id=:id ORDER BY created_at'),{'id':created.workflow_id})).scalars().all()
            assert len(staged)>=2
            assert staged[-1]['execution_mode']=='final'
            assert any(s['execution_mode']=='checkpoint' for s in staged[:-1])
            dispatched=(await conn.execute(text("SELECT payload FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.tool_dispatched' ORDER BY sequence"),{'id':created.workflow_id})).scalars().all()
            assert len(dispatched)>=len(staged) and all(d['provider_response_id'] for d in dispatched)
            assert await conn.scalar(text("SELECT count(*) FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.tool_read' AND payload->'call'->'function'->>'name'='freecad_inspect'"),{'id':created.workflow_id})>0
        if execution_path.startswith('checkpoint'):
            from app.workflows.checkpoint_inputs import checkpoint_context
            from temporalio.exceptions import ApplicationError
            stages=(await conn.execute(text('SELECT id, candidate_build_id, manifest FROM agent_staging_manifests WHERE workflow_run_id=:id ORDER BY created_at'),{'id':created.workflow_id})).mappings().all()
            assert len(stages)==2
            first, final = stages
            assert first['manifest']['execution_mode']=='checkpoint'
            assert final['manifest']['execution_mode']=='final'
            assert final['manifest']['predecessor_checkpoint_id']==str(first['id'])
            assert {a['format'] for a in first['manifest']['outputs']}=={'fcstd','state','capability-result'}
            state, feedback=await checkpoint_context(request,first['candidate_build_id'],first['id'])
            assert any(o['name']=='Base' for o in state['objects'])
            assert not any(o['name'] in {'Tool','Final'} for o in state['objects'])
            assert feedback['engineering_validation']=='pending'
            with pytest.raises(ApplicationError, match='this workflow and candidate'):
                await checkpoint_context(request,uuid4(),first['id'])
            with pytest.raises(ApplicationError, match='execution mode'):
                await checkpoint_context(request,final['candidate_build_id'],final['id'])
            if execution_path=='checkpoint_repair':
                assert await conn.scalar(text("SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),{'id':created.workflow_id})==1
        if execution_path in {'tools','tool_repair','live_tools'}:
            dispatched=(await conn.execute(text("SELECT payload FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.tool_dispatched' ORDER BY sequence"),{'id':created.workflow_id})).scalars().all()
            if execution_path=='live_tools':
                assert dispatched and all(d['provider_response_id'] for d in dispatched)
                assert await conn.scalar(text("SELECT count(*) FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.tool_read'"),{'id':created.workflow_id}) > 0
            else:
                assert len(dispatched)==(2 if execution_path=='tool_repair' else 1)
            staged=(await conn.execute(text('SELECT a.result_payload FROM agent_staging_manifests m JOIN execution_attempts a ON a.id=m.execution_attempt_id WHERE m.workflow_run_id=:id'),{'id':created.workflow_id})).scalars().all()
            assert len(staged)==1
            receipt=staged[0]['tool_result']
            assert receipt['status']=='executed' and receipt['saved_revision'] is None
            assert receipt['engineering_validation']=='pending'
            assert receipt['source_hash']==dispatched[-1]['source_hash']
            assert receipt['source_id']==dispatched[-1]['source_id']
            if execution_path!='live_tools':
                assert operation_generator.calls==(3 if execution_path=='tool_repair' else 2)
        if required_diameter==7:
            assert rows[0]['outcome']=='failed' and measured['hole-diameter']['outcome']=='failed'
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==initial.revision_id
    from app.services.task_evidence import get_validation_evidence
    public=await get_validation_evidence(owner,created.workflow_id,rows[0]['id'])
    assert public['report']['acceptance']==report['acceptance']
    assert public['report']['acceptance_contract']==report['acceptance_contract']
    assert public['report']['request_sha256']==report['request_sha256']
    if required_diameter==6:
        change_set=UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        assert committed.status=='committed'
        if output_formats==('stl',):
            async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                exports=(await conn.execute(text('SELECT artifact_kind FROM artifacts WHERE workflow_run_id=:id'),{'id':created.workflow_id})).scalars().all()
                assert 'stl' in exports and 'step' not in exports and 'verification_step' not in exports
        if execution_path=='tools':
            from functools import partial
            from temporalio.testing import ActivityEnvironment
            from app.workflows.handlers.native_generation import agent_generate_operations
            from app.workflows.activities import execute_native_plan
            async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                job_payload=await conn.scalar(text("SELECT payload FROM model_jobs WHERE workflow_run_id=:id AND operation='agent_v2.generate_operations'"),{'id':created.workflow_id})
            # Replay after commit must return persisted results, never call the
            # provider again or rerun CAD against the now-different branch head.
            replay=await agent_generate_operations(job_payload,freecad_operations=operation_generator)
            assert replay['replayed'] and operation_generator.calls==2
            replay_execution=await ActivityEnvironment().run(
                partial(execute_native_plan, backend=get_execution_backend()), {**job_payload, **replay})
            assert replay_execution['replayed']
            assert replay_execution['tool_result']==receipt
        if execution_path in {'live_tools','live_checkpoints'} and os.environ.get('CAD_NATIVE_TOOL_REPORT'):
            async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                sources=(await conn.execute(text('SELECT provider, model, provider_response_id, request_hash, response_hash, finish_reason, usage, source_hash, source_code FROM agent_generated_sources WHERE workflow_run_id=:id ORDER BY created_at'),{'id':created.workflow_id})).mappings().all()
            Path(os.environ['CAD_NATIVE_TOOL_REPORT']).write_text(json.dumps({
                'status':'passed','workflow_id':str(created.workflow_id),'model_tool_provider':'live',
                'requirements_provider':'controlled_frozen_contract','vision_provider':'controlled_passing_fixture',
                'runtime':'real_FreeCAD_Temporal_PostgreSQL_S3','tool_calls':dispatched,
                'sources':[dict(row) for row in sources],'geometry':report,'commit_status':committed.status,
                'scope':'tool protocol integration only; not end-user model success rate',
                'execution_path':execution_path},ensure_ascii=False,indent=2))


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('required_diameter',[6,7])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_native_stl_only_delivery_keeps_exact_acceptance(required_diameter):
    await test_native_engineering_acceptance_gates_commit(required_diameter,'typed',output_formats=('stl',))


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('gap', [24, 25, 26])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_original_hook_intake_binds_external_input_and_gates_persisted_candidate(gap):
    from app.models.workflow_requests import OperationContextV1
    from app.domain.requirement_basis import RequirementBasisV1
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from temporalio.worker import Replayer
    from tests.source_intake import OBJECTIVE, SourceIntakeRequirements, SourceIntakeOperations
    owner, project_id, initial = await _seed_project('source-intake')
    context = OperationContextV1(rule='explicit_rest_operation', source_channel='rest',
        requested_operation='generate', resolved_operation='generate', submission_modeling_backend='auto',
        base_revision_id=initial.revision_id, base_source_kind='none',
        requirement_basis=RequirementBasisV1(target=OBJECTIVE, dimensions=OBJECTIVE,
            design_scope='physical_fit', concept_acknowledged=True))
    client = await get_temporal_client()
    operations = SourceIntakeOperations(gap)
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=SourceIntakeRequirements(), freecad_operations=operations):
        workflow_id, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id,
            project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='auto',
            objective=OBJECTIVE, kind='mcad.agent.v2.generate', idempotency_key='intake-' + str(project_id),
            operation_context=context, require_worker_ready=False)
        if gap < 25:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            assert McadAgentWorkflowV2._root_application_error(error.value).type == 'agent_geometry_validation_failed'
        else:
            result = await handle.result()
            assert result['status'] == 'succeeded'
    assert operations.calls == 1
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        report = await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"), {'id':workflow_id})
        saved = await conn.scalar(text('SELECT request_payload FROM workflow_runs WHERE id=:id'), {'id':workflow_id})
        assert saved['objective'] == OBJECTIVE and saved['operation_context']['requirement_basis']['concept_acknowledged']
        contract = report['acceptance_contract']
        assert contract['source_context']['external_references'][0]['comparison']['value'] == 25
        assert contract['source_context']['unverified_aspects'] == ['physical_fit', 'clamping_force']
        assert contract['checks'][0]['comparison'] == {'op':'ge', 'lower':25, 'unit':'mm'}
        assert report['acceptance']['evidence'][0]['measured'] == [gap]
        assert report['outcome'] == ('failed' if gap < 25 else 'passed')
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id':initial.branch_id}) == initial.revision_id
        assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), {'id':workflow_id}) == (0 if gap < 25 else 1)
    if gap >= 25:
        change_set = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change_set, review_note='仅验证概念几何夹口净空，未验证实物适配或夹持力。')
        committed = await commit_change_set(tenant_id=owner.tenant_id,
            reviewer_principal_id=owner.principal_id, change_set_id=change_set)
        assert committed.status == 'committed'
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id':initial.branch_id}) == UUID(result['candidate_revision_id'])
            reread = await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"), {'id':workflow_id})
            assert reread['acceptance_contract'] == contract
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('name', ['fdm','context','diameter','radius','wall','floor','annular',
                                 'cube','cube_split','cube_rectangular','chinese_box','sphere_bounds','cylinder_bounds',
                                 'source_context','source_units','source_units_split',
                                 'source_global','source_global_split','source_global_reverse','source_design_global',
                                 'motor_bracket', 'draped_vase'])
@pytest.mark.parametrize('valid', [True,False], ids=['correct','wrong-geometry'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_intake_semantics_admission_native_measurement_and_commit(name, valid):
    from app.models.workflow_requests import OperationContextV1
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from app.services.task_evidence import get_validation_evidence
    from tests.intake_semantics import intake_case, IntakeSemanticsRequirements, IntakeSemanticsOperations
    from temporalio.worker import Replayer
    objective, basis = intake_case(name)
    owner, project_id, initial = await _seed_project('intake-semantics')
    context = OperationContextV1(rule='explicit_rest_operation', source_channel='rest',
        requested_operation='generate', resolved_operation='generate', submission_modeling_backend='auto',
        base_revision_id=initial.revision_id, base_source_kind='none', requirement_basis=basis)
    planner, operations = IntakeSemanticsRequirements(name), IntakeSemanticsOperations(name, valid)
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=planner, freecad_operations=operations):
        workflow_id, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id,
            project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='auto',
            objective=objective, kind='mcad.agent.v2.generate', idempotency_key='semantics-'+str(project_id),
            operation_context=context, require_worker_ready=False)
        if valid:
            result = await handle.result()
        else:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            assert McadAgentWorkflowV2._root_application_error(error.value).type == 'agent_geometry_validation_failed'
    assert len(planner.provider.requests) == 1 and operations.calls == 1
    if valid and name == 'motor_bracket':
        assert (await get_task_snapshot(owner, workflow_id))['agent']['bom']['status'] == 'missing'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        evidence = (await conn.execute(text("SELECT id,evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id':workflow_id})).mappings().one()
        report = evidence['evidence']
        assert report['outcome'] == ('passed' if valid else 'indeterminate'
                                    if name in {'cube_rectangular', 'sphere_bounds', 'cylinder_bounds'} else 'failed')
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id':initial.branch_id}) == initial.revision_id
        assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), {'id':workflow_id}) == int(valid)
        assert not report['acceptance_contract']['verification_limits']
        if name == 'fdm':
            assert report['acceptance_contract']['verification_notices'][0]['status'] == 'unverified'
        if name == 'source_context':
            assert report['acceptance_contract']['verification_notices'][0]['status'] == 'unverified'
        if name.startswith('source_'):
            checks = [c for c in report['acceptance_contract']['checks'] if c['comparison']['unit'] == 'mm']
            assert sorted((c['kind'], c['comparison']['value']) for c in checks) == [
                ('cylinder_height', 25.), ('cylinder_radius', 20.)]
        if name == 'wall':
            values = report['acceptance']['evidence'][0]['measured']
            assert values == ([3]*4 if valid else [1]*4)
        if name.startswith('cube'):
            expected_edge = 25. if name == 'cube_split' else 100.
            assert sorted((c['kind'], c['comparison']['value']) for c in report['acceptance_contract']['checks']) == [
                ('cube_edge', expected_edge), ('cube_shape', 1.)]
        if name == 'chinese_box':
            assert sorted(c['comparison']['value'] for c in report['acceptance_contract']['checks']) == [100., 200., 300.]
        if name in {'sphere_bounds', 'cylinder_bounds'}:
            assert name.split('_')[0]+'_shape' in {c['kind'] for c in report['acceptance_contract']['checks']}
    public = await get_validation_evidence(owner, workflow_id, evidence['id'])
    assert public['report']['acceptance_contract'] == report['acceptance_contract']
    if valid:
        change_set = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change_set, review_note='核对本次独立几何测量，视觉及实物性能尚未验证。')
        committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set)
        assert committed.status == 'committed'
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id':initial.branch_id}) == UUID(result['candidate_revision_id'])
        public = await get_validation_evidence(owner, workflow_id, evidence['id'])
        assert public['report']['acceptance_contract'] == report['acceptance_contract']
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('variant',['good','wrong_groove','off_center_hole','unknown_missing_material'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_complete_assembly_geometry_controls_review_commit_and_replay(variant):
    from app.models.workflow_requests import OperationContextV1
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from app.services.task_evidence import get_validation_evidence
    from tests.rectangular_assembly import assembly_case,AssemblyRequirements,AssemblyOperations
    from temporalio.worker import Replayer
    objective,basis=assembly_case()
    owner,project_id,initial=await _seed_project('assembly-acceptance')
    context=OperationContextV1(rule='explicit_rest_operation',source_channel='rest',requested_operation='generate',
        resolved_operation='generate',submission_modeling_backend='auto',base_revision_id=initial.revision_id,
        base_source_kind='none',requirement_basis=basis)
    planner,operations=AssemblyRequirements(),AssemblyOperations(variant)
    client=await get_temporal_client()
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=planner,freecad_operations=operations):
        workflow_id,handle=await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id,project_id=project_id,
            principal_id=owner.principal_id,branch_id=initial.branch_id,expected_base_revision_id=initial.revision_id,
            operation='generate',modeling_backend='auto',objective=objective,kind='mcad.agent.v2.generate',
            idempotency_key='assembly-'+str(project_id),operation_context=context,require_worker_ready=False)
        if variant=='good':result=await handle.result()
        else:
            with pytest.raises(WorkflowFailureError) as error:await handle.result()
            assert McadAgentWorkflowV2._root_application_error(error.value).type in {
                'agent_geometry_validation_failed','engineering_verification_unavailable'}
    assert len(planner.provider.requests)==1 and operations.calls==1
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        saved=(await conn.execute(text("SELECT id,evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id':workflow_id})).mappings().one()
        report=saved['evidence'];contract=report['acceptance_contract']
        assert (report['outcome']=='passed')==(variant=='good')
        assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':workflow_id})==int(variant=='good')
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==initial.revision_id
        assert {n['category'] for n in contract['verification_notices']}=={'water_protection','manufacturing_process'}
        criteria={c['check_id']:c for c in contract['checks']}
        measured={criteria[e['check_id']]['scope']['assembly_measurement']:e for e in report['acceptance']['evidence']}
        if variant=='good':
            assert measured['envelope_height']['measured']==pytest.approx([35])
            assert measured['mounting_holes_isolated']['measured']==[1]
            assert measured['groove_width']['measured']==pytest.approx([2.4]*4)
        elif variant=='wrong_groove':assert measured['groove_depth']['outcome']=='failed'
        elif variant=='off_center_hole':assert measured['mounting_holes_centered']['outcome']=='failed'
        else:assert all(e['outcome']=='indeterminate' for e in report['acceptance']['evidence'])
    public=await get_validation_evidence(owner,workflow_id,saved['id'])
    assert public['report']['acceptance_contract']==contract
    if variant=='good':
        change_set=UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set,
            review_note='验收完整装配几何，防水等级和实际打印性能留待实物测试。')
        committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        assert committed.status=='committed'
        public=await get_validation_evidence(owner,workflow_id,saved['id'])
        assert public['report']['acceptance_contract']==contract
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
async def test_unbound_source_reaches_model_admission_without_native_dispatch():
    from app.models.workflow_requests import OperationContextV1
    from app.domain.requirement_basis import RequirementBasisV1
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    owner, project_id, initial = await _seed_project('source-preflight')
    objective = '设计一个长80mm、宽40mm、厚8mm的板，两个特殊加强筋'
    context = OperationContextV1(rule='explicit_rest_operation', source_channel='rest',
        requested_operation='generate', resolved_operation='generate', submission_modeling_backend='auto',
        base_revision_id=initial.revision_id, base_source_kind='none',
        requirement_basis=RequirementBasisV1(target=objective, dimensions=objective,
            design_scope='geometry', source_kind='user_specification', source_reference='用户指定'))
    client = await get_temporal_client()
    # Source interpretation belongs to the model. With credentials disabled,
    # the real planner must reach provider configuration, not a lexical gate.
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend()):
        workflow_id, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id,
            project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='auto',
            objective=objective, kind='mcad.agent.v2.generate', idempotency_key='preflight-' + str(project_id),
            operation_context=context, require_worker_ready=False)
        with pytest.raises(WorkflowFailureError) as error:
            await handle.result()
    cause = McadAgentWorkflowV2._root_application_error(error.value)
    assert cause.type == 'RuntimeError'
    assert settings.llm_credentials_error in cause.message
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        job = (await conn.execute(text("SELECT payload,error FROM model_jobs WHERE workflow_run_id=:id AND operation='agent_v2.requirements'"), {'id':workflow_id})).mappings().one()
        assert job['payload']['objective'] == objective.strip()
        assert job['payload']['operation_context']['requirement_basis'] == context.requirement_basis.model_dump(mode='json')
        assert job['error']['code'] == cause.type
        assert settings.llm_credentials_error in job['error']['message']
        for table in ('provider_budget_reservations','agent_staging_manifests','agent_generated_sources'):
            assert await conn.scalar(text(f'SELECT count(*) FROM {table} WHERE workflow_run_id=:id'), {'id':workflow_id}) == 0
        assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), {'id':workflow_id}) == 0
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id':initial.branch_id}) == initial.revision_id


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('clause,quote', [
    ('Chamfer 0.3.', '0.3'), ('Unknown curvature 0.3.', '0.3'),
    ('Unknown curvature 0.3\n', '0.3'), ('Chamfer 0.3 cm.', '0.3 cm'),
], ids=['chamfer-period', 'unknown-period', 'unknown-newline', 'explicit-unit'])
@pytest.mark.parametrize('split', [False, True], ids=['objective', 'confirmed'])
async def test_quantity_punctuation_reaches_model_admission_and_preserves_head(clause, quote, split):
    from app.models.workflow_requests import OperationContextV1
    from app.domain.requirement_basis import RequirementBasisV1
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from temporalio.worker import Replayer

    owner, project_id, initial = await _seed_project('quantity-punctuation')
    base = 'All dimensions are in cm. cylinder radius 2, height 2.5. '
    objective, dimensions = (base, clause) if split else (base + clause, base + clause)
    context = OperationContextV1(rule='explicit_rest_operation', source_channel='rest',
        requested_operation='generate', resolved_operation='generate', submission_modeling_backend='auto',
        base_revision_id=initial.revision_id, base_source_kind='none',
        requirement_basis=RequirementBasisV1(target=objective, dimensions=dimensions,
            design_scope='geometry', source_kind='user_specification', source_reference='用户指定'))
    client = await get_temporal_client()
    # Keep the original punctuation and cross-field text in the model job.
    # No provider credentials means no external call or native execution.
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend()):
        workflow_id, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id,
            project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
            expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='auto',
            objective=objective, kind='mcad.agent.v2.generate', idempotency_key='punctuation-' + str(project_id),
            operation_context=context, require_worker_ready=False)
        with pytest.raises(WorkflowFailureError) as error:
            await handle.result()
    cause = McadAgentWorkflowV2._root_application_error(error.value)
    assert cause.type == 'RuntimeError'
    assert settings.llm_credentials_error in cause.message
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        values = {'id': workflow_id}
        workflow = (await conn.execute(text('SELECT status,error_code,request_payload FROM workflow_runs WHERE id=:id'), values)).mappings().one()
        assert workflow['status'] == 'failed' and workflow['error_code'] == cause.type
        assert workflow['request_payload']['operation_context']['requirement_basis']['dimensions'] == context.requirement_basis.dimensions
        job = (await conn.execute(text("SELECT payload,error FROM model_jobs WHERE workflow_run_id=:id AND operation='agent_v2.requirements'"), values)).mappings().one()
        assert job['payload']['objective'] == objective.strip()
        assert job['payload']['operation_context']['requirement_basis'] == context.requirement_basis.model_dump(mode='json')
        assert quote in (context.requirement_basis.dimensions if split else job['payload']['objective'])
        saved_error = job['error']
        assert saved_error['code'] == cause.type
        assert settings.llm_credentials_error in saved_error['message']
        counts = {}
        for table in ('provider_budget_reservations', 'execution_attempts', 'agent_staging_manifests',
                      'agent_generated_sources', 'agent_validation_evidence', 'change_sets'):
            counts[table] = await conn.scalar(text(f'SELECT count(*) FROM {table} WHERE workflow_run_id=:id'
                if table != 'change_sets' else 'SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), values)
        assert not any(counts.values())
        head = await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id': initial.branch_id})
        assert head == initial.revision_id
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
    if directory := os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
        out = Path(directory) / str(workflow_id)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'model-admission.json').write_text(json.dumps({'workflow_id': str(workflow_id),
            'request': workflow['request_payload'], 'error': saved_error, 'counts': counts,
            'initial_head': str(initial.revision_id), 'head': str(head), 'replay': 'passed'}, ensure_ascii=False, indent=2))


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('explicit_two', [True, False], ids=['explicit-two', 'default-one'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_v2_requirements_multi_solid_binding_and_commit(explicit_two, *, return_context=False):
    """Controlled proposals; all execution, independent gates and persistence are real."""
    from tests.constraint_incident import IncidentRequirements, fixture_provenance
    from app.models.schemas import CADPlan, DesignBrief
    from app.freecad.contracts import FreeCADOperationPlan
    from app.freecad.operation_generator import FreeCADOperationGenerationResult
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.validation.requirement_binding import extract_source_requirements
    from app.services.workflow_admission import create_document_workflow
    from app.services.revision_validation import revision_geometry_baseline
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from temporalio.worker import Replayer

    class Requirements(IncidentRequirements):
        async def requirements_generation(self, objective, **kwargs):
            extracted = extract_source_requirements(objective, requirement_sources=kwargs.get('requirement_sources'))
            assert not extracted['unsupported']
            acceptance = AcceptanceContractV2.model_validate({'objective':objective, 'checks':[
                {'check_id':r['requirement_id'], 'binding_ref':r['requirement_id'], 'kind':r['kind'],
                 'description':r['property'], 'source_quote':r['source_quote'], 'comparison':r['comparison'], 'scope':r['scope']}
                for r in extracted['requirements']]})
            return CADPlan(description=objective, part_type='custom', dimensions={}, features=[], constraints=[],
                design_brief=DesignBrief(intent_summary=objective, artifact_type='custom', acceptance=acceptance,
                    open_questions=['确认此固定回归输入']))

    class Operations:
        async def generate(self, **kwargs):
            operations=[]
            for i in range(2):
                operations.extend([
                    {'op_id':f'sketch-{i}', 'action':'sketch.create', 'args':{'name':f'Sketch{i}', 'body':f'Body{i}'}},
                    {'op_id':f'profile-{i}', 'action':'sketch.add_profile', 'args':{'sketch':f'Sketch{i}',
                        'geometry':{'kind':'rectangle','corner':{'x':i*10,'y':0},'width_mm':2,'height_mm':2}}},
                    {'op_id':f'pad-{i}', 'action':'feature.pad', 'args':{'name':f'Pad{i}','profile':f'Sketch{i}','length_mm':2}}])
            operations.append({'op_id':'export','action':'document.export','args':{'objects':['Body0','Body1'],'formats':['fcstd','step','stl']}})
            plan=FreeCADOperationPlan.model_validate({'operations':operations})
            source=plan.model_dump_json()
            return FreeCADOperationGenerationResult(operation_plan=plan,source_code=source,
                generator_kind='controlled-two-solids',provenance=fixture_provenance(source))

    owner, project_id, initial = await _seed_project('v2-two-solids')
    objective = '体积16 mm³' + ('，两个独立实体' if explicit_two else '')
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.generate',
            idempotency_key=f'v2-solids-{project_id}',request_payload={'objective':objective})
    request=McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id,branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id,operation='generate',modeling_backend='freecad',objective=objective)
    client=await get_temporal_client()
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
            durable_planner=Requirements(),freecad_operations=Operations()):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        if explicit_two:
            result=await handle.result()
            assert result['status']=='succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            assert error.value.cause.type=='agent_geometry_validation_failed'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
        report=await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),{'id':created.workflow_id})
        assert report['acceptance_contract']['schema_version']=='engineering-acceptance.v2'
        assert all(a['solid_count']==2 for a in report['artifacts'])
        for row in report['acceptance']['evidence']:
            assert row['outcome']=='passed' and row['details']['comparison_policy_id']=='occt-confusion-v1'
            binding=row['details']['measurement_binding']
            assert binding['status']=='bound' and binding['base_revision_id']==str(initial.revision_id)
            assert binding['artifact_sha256'] in [a['sha256'] for a in report['artifacts']]
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==initial.revision_id
        if not explicit_two:
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
    if explicit_two:
        change_set=UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set,
            review_note='已核对两个独立实体和实测体积；本回归未验收视觉与制造条件。')
        committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        assert committed.status=='committed'
        async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
            revision=await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})
            baseline=await revision_geometry_baseline(conn,initial.branch_id,revision)
            assert baseline['revision_id']==str(revision) and baseline['artifact_sha256s']
            measured={m['kind']:m['values'] for m in baseline['measurements']}
            assert measured['solid_count']==[2.] and measured['volume']==pytest.approx([16.])
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
    if return_context:
        return owner,project_id,initial,UUID(result['candidate_revision_id'])


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('required_height',[3,4])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_selected_local_measurement_survives_native_edit_and_gates_commit(required_height):
    from app.agent.durable_plan import ValidationGatePolicy,GateMode
    from app.models.schemas import ModificationPlan
    from app.models.workflow_requests import OperationContextV1
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.validation.requirement_binding import extract_source_requirements
    from app.services.cloud_documents import document_snapshot
    from app.services.workflow_admission import create_document_workflow
    owner,project_id,initial,base=await test_v2_requirements_multi_solid_binding_and_commit(True,return_context=True)
    projection=await document_snapshot(owner,initial.branch_id)
    selected=next(f for f in projection['features'] if f['kernel_name']=='Body0')
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
        artifact=(await connection.execute(text("SELECT id,sha256 FROM artifacts WHERE revision_id=:id AND artifact_kind='fcstd'"),
            {'id':base})).mappings().one()
    context=OperationContextV1(rule='explicit_rest_operation',source_channel='rest',requested_operation='modify',
        resolved_operation='modify',requested_modeling_backend='freecad',submission_modeling_backend='freecad',
        base_revision_id=base,base_source_kind='fcstd_artifact',base_source_id=artifact['id'],base_source_sha256=artifact['sha256'],
        selection_context={'revision_id':base,'state_version':projection['state_version'],'feature_ids':[selected['id']]})
    objective=f'将所选对象沿局部Z轴高度改为{required_height}mm'
    class Requirements(DurableAgentPlanner):
        async def requirements_modification(self,existing_code,objective,**kwargs):
            extracted=extract_source_requirements(objective,verified_state=kwargs['verified_state'],
                requirement_sources=kwargs['requirement_sources'])
            assert not extracted['unsupported'],extracted
            acceptance=AcceptanceContractV2.model_validate({'objective':objective,'checks':[
                {'check_id':r['requirement_id'],'binding_ref':r['requirement_id'],'kind':r['kind'],
                    'description':r['property'],'source_quote':r['source_quote'],'scope':r['scope'],'comparison':r['comparison']}
                for r in extracted['requirements']]})
            # Controlled negative proposal asks for a legal edit to 3 mm even
            # when the separately frozen acceptance requires 4 mm.
            proposal=ModificationPlan(description=objective,modification_type='parameter_change',
                target_params={'Pad0.Length':3},acceptance=acceptance)
            # Exercise the real stream adapter, planner, request accounting and
            # provenance at the controlled proposal boundary. No CAD result or
            # acceptance evidence is supplied by this fixture.
            from types import SimpleNamespace
            from openai.types.chat import ChatCompletionChunk
            from app.llm import LLMClientAdapter
            from app.services import llm_usage
            from tests.test_llm_stream_integrity import Stream
            async def create(**request):
                # Selected features belong to the document data, outside system instructions.
                assert any(str(selected['id']) in message['content']
                           for message in request['messages'] if message['role'] == 'user')
                assert request['stream']
                return Stream([ChatCompletionChunk(id='controlled-local-selection',
                    object='chat.completion.chunk',created=1,model='controlled-proposals',choices=[{
                        'index':0,'delta':{'role':'assistant','tool_calls':[{'index':0,'id':'proposal',
                            'type':'function','function':{'name':'submit_modification_plan',
                                'arguments':proposal.model_dump_json()}}]},'finish_reason':'tool_calls'}])])
            self.planner._client=LLMClientAdapter(SimpleNamespace(chat=SimpleNamespace(
                completions=SimpleNamespace(create=create))),settings.model_copy(update={
                    'llm_provider':'controlled-proposals','llm_max_retries':0}),sink=llm_usage)
            return await super().requirements_modification(existing_code,objective,**kwargs)
        def compose_modification(self,*args,**kwargs):
            plan=super().compose_modification(*args,**kwargs)
            off=ValidationGatePolicy(mode=GateMode.DISABLED,repair_budget=0)
            return plan.model_copy(update={'validation_policy':plan.validation_policy.model_copy(update={
                'visual':off,'dfm':off,'geometry':plan.validation_policy.geometry.model_copy(update={'repair_budget':0})})})
    payload={'objective':objective,'branch_id':str(initial.branch_id),'expected_base_revision_id':str(base),
        'operation':'modify','modeling_backend':'freecad','operation_context':context.model_dump(mode='json')}
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
        created=await create_document_workflow(connection,tenant_id=owner.tenant_id,project_id=project_id,
            requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.modify',
            idempotency_key=f'local-edit-{project_id}',request_payload=payload)
    request=McadAgentWorkflowV2Request(**payload,workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
        project_id=project_id,principal_id=owner.principal_id)
    client=await get_temporal_client()
    async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),durable_planner=Requirements()):
        handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
        await _wait_for_status(owner,created.workflow_id,{'waiting_confirmation'})
        await confirm_mcad_workflow(created.workflow_id,accepted=True,
            note='确认固定局部高度测试输入；执行与验收使用真实内核。',workflow_kind='mcad.agent.v2.modify')
        if required_height==3:
            result=await handle.result()
            assert result['status']=='succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as failure:
                await handle.result()
            from app.workflows.agent_v2 import McadAgentWorkflowV2
            assert McadAgentWorkflowV2._root_application_error(failure.value).type=='agent_geometry_validation_failed'
    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
        report=await connection.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),{'id':created.workflow_id})
        measured=report['acceptance']['evidence'][0]
        assert measured['measured']==pytest.approx([3.])
        binding=measured['details']['measurement_binding']
        assert binding['authority_ref']['object_ref']['feature_id']==selected['id']
        assert binding['proof']['native_component']['contained_in_final_step']
        assert binding['base_revision_id']==str(base)
        assert await connection.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),{'id':initial.branch_id})==base
        if required_height==4:
            assert await connection.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),{'id':created.workflow_id})==0
    if required_height==3:
        change_set=UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,
            change_set_id=change_set,review_note='已核对所选 Body 的真实局部高度与最终 STEP 对应关系。')
        assert (await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)).status=='committed'


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('connected_fixture', [True, False], ids=['valid-baseline', 'original-self-intersecting-baseline'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_constraint_patch_incident_full_chain_and_owned_evidence(connected_fixture):
    from tests.constraint_incident import IncidentRequirements, IncidentGenerator
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.constraint_evidence import load_repair_contract, load_failure_snapshot, evidence_key
    from app.freecad.constraint_patch import verify_native_receipt
    owner, project_id, initial = await _seed_project('constraint-repair')
    objective = '设计一个可夹在 25 mm 桌板上的耳机挂钩，最终为一个连通实体'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project_id,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'constraint-{project_id}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='freecad', objective=objective)
    generator = IncidentGenerator(live_repair=os.environ.get('CAD_CONSTRAINT_LIVE_REPAIR') == '1',
                                  connected_fixture=connected_fixture)
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=IncidentRequirements(), freecad_operations=generator):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        # Complete trusted dimensions need no interactive requirements gate.
        if connected_fixture:
            result = await handle.result()
            assert result['status'] == 'succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            from app.workflows.agent_v2 import McadAgentWorkflowV2
            cause = McadAgentWorkflowV2._root_application_error(error.value)
            assert cause is not None and cause.type == 'profile_replan_rejected'
            assert 'earlier constraint proof' in str(cause)
    if not generator.live_repair:
        assert generator.repairs == (4 if connected_fixture else 2)
    assert generator.generations == (3 if connected_fixture else 2)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        events = (await conn.execute(text('SELECT event_type,payload FROM task_events WHERE workflow_run_id=:id ORDER BY sequence'),
            {'id': created.workflow_id})).mappings().all()
        sources = (await conn.execute(text('SELECT id,source_hash,source_code FROM agent_generated_sources WHERE workflow_run_id=:id ORDER BY created_at'),
            {'id': created.workflow_id})).mappings().all()
        manifests = (await conn.execute(text('SELECT manifest,execution_attempt_id FROM agent_staging_manifests WHERE workflow_run_id=:id ORDER BY created_at'),
            {'id': created.workflow_id})).mappings().all()
        failures = (await conn.execute(text("SELECT id FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),
            {'id': created.workflow_id})).scalars().all()
        assert not set(failures) & {m['execution_attempt_id'] for m in manifests}
        assert len(manifests) == (3 if connected_fixture else 1)
        checks = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id': created.workflow_id})).scalars().all()
        assert len(checks) == (1 if connected_fixture else 0)
        if connected_fixture:
            values = {item['check_id']: item for item in checks[0]['acceptance']['evidence']}
            assert values['gap']['outcome'] == values['one-solid']['outcome'] == 'passed'
        if not connected_fixture:
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),
                                     {'id': created.workflow_id}) == 0
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                     {'id': initial.branch_id}) == initial.revision_id
    diagnostics = [e['payload'] for e in events if e['event_type'] == 'agent.freecad.constraint_diagnostic']
    assert len(diagnostics) == generator.repairs + (0 if connected_fixture else 1)
    for observed in diagnostics:
        failure = {'execution_attempt_id': observed['execution_attempt_id'],
                   'details': {'constraint_diagnostic_sha256': observed['sha256']}}
        evidence = await load_failure_snapshot(request, source_id=observed['source_id'],
            source_hash=observed['source_hash'], failure=failure)
        assert evidence['snapshot']['valid_checkpoint'] is False
        with pytest.raises(ValueError, match='owned'):
            await load_failure_snapshot(request.model_copy(update={'workflow_run_id': uuid4()}),
                source_id=observed['source_id'], source_hash=observed['source_hash'], failure=failure)
    rejected = [e['payload'] for e in events if e['event_type'] == 'agent.freecad.plan_rejected']
    if not generator.live_repair:
        assert len(rejected) == generator.repairs
        for record in rejected:
            details = json.loads(await get_object(record['evidence_object_key']))
            assert details['differences'][0]['field'] == 'sketch'
            assert details['differences'][0]['after'] == 'UnrelatedSketch'
    final = sources[-1]
    certificate = await load_repair_contract(request, source_id=final['id'], source_hash=final['source_hash'])
    assert len(certificate['patches']) == generator.repairs
    native = None
    if connected_fixture:
        from app.freecad.failure_snapshot import digest
        verified = next(e['payload'] for e in events if e['event_type']=='agent.freecad.constraint_verified'
                        and e['payload']['source_id']==str(final['id']))
        saved = json.loads(await get_object(evidence_key(request, verified['sha256'])))
        assert saved['execution_attempt_id'] == str(manifests[-1]['execution_attempt_id'])
        assert saved['source_id'] == str(final['id'])
        native = saved['report']
        assert native['status'] == 'passed' and native['contract_hash'] == digest(certificate)
        assert native['parameter_probes'] and all(p['downstream_recomputed'] for p in native['parameter_probes'])
        change_set = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set,
            review_note='本测试只确认原生尺寸、约束、联动和实体检查；知悉外观参考检查未验证')
        committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set)
        assert committed.status == 'committed'
        # Check the artifact owned by the saved branch head, in a new restricted
        # FreeCAD process. The original failed incident and its criteria remain
        # unchanged; only the separate valid frozen baseline reaches this point.
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            artifact = (await conn.execute(text("SELECT a.* FROM artifacts a JOIN project_branches b ON b.head_revision_id=a.revision_id WHERE b.id=:id AND a.artifact_kind='fcstd'"),
                {'id': initial.branch_id})).mappings().one()
        payload = await get_object(artifact['object_key'])
        assert hashlib.sha256(payload).hexdigest() == artifact['sha256']
        import tempfile
        from tests.constraint_incident import acceptance
        with tempfile.TemporaryDirectory(prefix='constraint-saved-') as directory:
            Path(directory).chmod(0o755)
            Path(directory, 'model.FCStd').write_bytes(payload)
            Path(directory, 'acceptance.json').write_text(acceptance(objective).model_dump_json())
            Path(directory, 'verify.py').write_bytes((Path(__file__).resolve().parents[1]/'e2e/constraint_saved_measurements.py').read_bytes())
            process = await asyncio.create_subprocess_exec(settings.sandbox_command, 'run', '--rm',
                '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--tmpfs', '/tmp:rw,size=2g', '-v', f'{directory}:/sandbox/input:ro',
                '--entrypoint', '/opt/freecad/bin/FreeCADCmd', settings.sandbox_image,
                '-c', "exec(compile(open('/sandbox/input/verify.py').read(), '/sandbox/input/verify.py', 'exec'))",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            measured, _ = await process.communicate()
            assert process.returncode == 0 and b'CAD_CONSTRAINT_SAVED_MEASUREMENTS=' in measured and b'Traceback (most recent call last)' not in measured, measured.decode()
            if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
                retained = Path(os.environ['CAD_AGENT_TEST_EVIDENCE_DIR'])/str(created.workflow_id)
                retained.mkdir(parents=True, exist_ok=True)
                (retained/'saved.FCStd').write_bytes(payload)
                (retained/'saved-measurements.log').write_bytes(measured)
    if os.environ.get('CAD_CONSTRAINT_REPORT'):
        Path(os.environ['CAD_CONSTRAINT_REPORT']).with_suffix('.positive.json' if connected_fixture else '.negative.json').write_text(json.dumps({'status': 'passed',
            'workflow_id': str(created.workflow_id), 'repairs': generator.repairs, 'diagnostics': len(diagnostics),
            'rejections': len(rejected), 'requirements': checks[0] if checks else None, 'native_verification': native,
            'committed': connected_fixture, 'provider': 'live' if generator.live_repair else 'controlled_proposals',
            'scope': 'real Temporal, PostgreSQL, S3 and FreeCAD; DFM disabled, advisory visual availability recorded separately'}, ensure_ascii=False, indent=2))


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('scenario', ['success', 'wrong-gap', 'budget', 'crossed-incident', 'constraint-handoff'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_profile_replan_full_chain_preserves_acceptance_and_checkpoints(scenario):
    from tests.profile_replan_scenario import ProfileRequirements, ProfileGenerator
    from tests.e2e.profile_replan_fixture import acceptance
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.constraint_evidence import load_profile_contract, evidence_key
    from app.services.task_diagnostics import failure_diagnostic
    from temporalio.worker import Replayer
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    owner, project_id, initial = await _seed_project('profile-replan')
    succeeds = scenario in {'success', 'crossed-incident', 'constraint-handoff'}
    from tests.e2e.scoped_repair_fixture import prepared
    objective = (prepared()['acceptance'] if scenario == 'crossed-incident' else acceptance())['objective']
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project_id,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'profile-{project_id}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='freecad', objective=objective)
    generator = ProfileGenerator(scenario)
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=ProfileRequirements(scenario), freecad_operations=generator):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        if succeeds:
            result = await handle.result()
            assert result['status'] == 'succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as failed:
                await handle.result()
            cause = McadAgentWorkflowV2._root_application_error(failed.value)
            assert cause.type == ('agent_freecad_repair_budget_exhausted' if scenario == 'budget' else 'agent_acceptance_scope_invalid')
    assert generator.repairs == (2 if scenario in {'budget', 'constraint-handoff'} else 1)
    diagnostic = await failure_diagnostic(owner, created.workflow_id)
    assert diagnostic['snapshot']['valid_checkpoint'] is False
    assert diagnostic['snapshot']['failure']['code'] == (
        'sketch_redundant_constraints' if scenario == 'constraint-handoff' else 'profile_geometry_invalid')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        events = (await conn.execute(text('SELECT event_type,payload FROM task_events WHERE workflow_run_id=:id ORDER BY sequence'),
            {'id': created.workflow_id})).mappings().all()
        manifests = (await conn.execute(text('SELECT manifest,execution_attempt_id FROM agent_staging_manifests WHERE workflow_run_id=:id ORDER BY created_at'),
            {'id': created.workflow_id})).mappings().all()
        failures = (await conn.execute(text("SELECT id FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),
            {'id': created.workflow_id})).scalars().all()
        assert not set(failures) & {m['execution_attempt_id'] for m in manifests}
        if scenario == 'constraint-handoff':
            assert len(failures) == 2
            assert any(e['event_type'] == 'agent.freecad.constraint_verified' for e in events)
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id': initial.branch_id}) == initial.revision_id
        geometry = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id': created.workflow_id})).scalars().all()
        if scenario == 'budget':
            assert not manifests and not geometry and len(failures) == 3
        else:
            assert len(manifests) == 2
            evidence = {c['check_id']: c for c in geometry[0]['acceptance']['evidence']}
            # At 24 mm, the frozen 25 mm probe is no longer on the requested
            # inner surface. Indeterminate must block just like a failed check.
            assert evidence['gap']['outcome'] == ('passed' if succeeds else 'indeterminate')
        if not succeeds:
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), {'id': created.workflow_id}) == 0
    verified = [e['payload'] for e in events if e['event_type'] == 'agent.freecad.profile_verified']
    assert len(verified) == (0 if scenario == 'budget' else 2)
    for item in verified:
        contract = await load_profile_contract(request, source_id=item['source_id'], source_hash=item['source_hash'])
        raw = json.loads(await get_object(evidence_key(request, item['sha256'])))
        native = raw['report']
        assert native['saved_reopened'] and len(native['parameter_probes']) >= 12
        assert contract['context']['acceptance']['checks'][0]['nominal'] == 25
        with pytest.raises(ValueError, match='owned'):
            await load_profile_contract(request.model_copy(update={'workflow_run_id': uuid4()}),
                source_id=item['source_id'], source_hash=item['source_hash'])
    if succeeds:
        change_set_id = UUID(result['change_set_id'])
        from app.services.change_sets import ValidationRequired
        with pytest.raises(ValidationRequired):
            await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id)
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id,
            review_note='仅确认真实几何、参数联动和保存重开；外观及制造适配没有验收。')
        committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id)
        assert committed.status == 'committed'
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_two_failed_cuts_repair_locally_then_measure_and_commit():
    from tests.cut_repair_scenario import CutRequirements, CutGenerator, acceptance
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from temporalio.worker import Replayer
    owner, project_id, initial = await _seed_project('scoped-cuts')
    objective = acceptance()['objective']
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project_id,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'cuts-{project_id}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='freecad', objective=objective)
    generator, client = CutGenerator(), await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=CutRequirements(), freecad_operations=generator):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        result = await handle.result()
    assert result['status'] == 'succeeded' and generator.repairs == ['cut-first', 'cut-second']
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        geometry = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
            {'id': created.workflow_id})).scalars().one()
        evidence = {c['check_id']: c for c in geometry['acceptance']['evidence']}
        assert all(c['outcome'] == 'passed' for c in evidence.values())
        assert evidence['count']['measured'] == [2]
        assert evidence['depth']['measured'] == [3, 3]
        assert evidence['diameter']['measured'] == [4, 4]
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id': initial.branch_id}) == initial.revision_id
        failures = (await conn.execute(text("SELECT id FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),
            {'id': created.workflow_id})).scalars().all()
        manifests = (await conn.execute(text('SELECT execution_attempt_id FROM agent_staging_manifests WHERE workflow_run_id=:id'),
            {'id': created.workflow_id})).scalars().all()
        assert len(failures) == 2 and not set(failures) & set(manifests)
        rejected = (await conn.execute(text("SELECT payload FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.plan_rejected'"),
            {'id': created.workflow_id})).scalars().all()
    assert len(rejected) == 2
    for record in rejected:
        rejection = json.loads(await get_object(record['evidence_object_key']))
        assert rejection['differences'] == [{'field': 'length_mm', 'error_type': 'extra_forbidden',
                                             'reason': 'Extra inputs are not permitted'}]
    change_set_id = UUID(result['change_set_id'])
    await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id,
        review_note='确认真实孔数、孔径和孔深；制造适配未验收。')
    committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id)
    assert committed.status == 'committed'
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('repair_budget', [2, 8])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_multiple_cuts_and_constraints_repair_from_retained_plan_then_commit(repair_budget, monkeypatch, geometry_failure=False):
    from tests.multiple_cut_scenario import MultipleCutRequirements, MultipleCutGenerator, FIXTURE
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from temporalio.worker import Replayer
    monkeypatch.setattr(settings, 'native_repair_max_attempts', repair_budget)
    owner, project_id, initial = await _seed_project('multiple-cut-incident')
    objective = FIXTURE['acceptance']['objective']
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project_id,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'multiple-cuts-{project_id}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project_id, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='freecad', objective=objective)
    generator, client = MultipleCutGenerator(geometry_failure=geometry_failure), await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=MultipleCutRequirements(geometry_failure=geometry_failure), freecad_operations=generator):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        if repair_budget == 2:
            with pytest.raises(WorkflowFailureError) as stopped:
                await handle.result()
            cause = McadAgentWorkflowV2._root_application_error(stopped.value)
            assert cause.type == 'agent_freecad_repair_budget_exhausted'
            assert all(value in cause.message for value in ('pocket-screw', 'pocket-throat', 'pocket-clamp', '2/2'))
        else:
            result = await handle.result()
    if repair_budget == 2:
        assert len(generator.repairs) == 2
        snapshot = await get_task_snapshot(owner, created.workflow_id)
        assert snapshot['error_code'] == 'agent_freecad_repair_budget_exhausted'
        assert 'pocket-screw' in snapshot['error_message'] and '2/2' in snapshot['error_message']
        assert any(step['error_code'] == 'subtractive_feature_no_effect' for step in snapshot['steps'])
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id': initial.branch_id}) == initial.revision_id
            assert await conn.scalar(text('SELECT count(*) FROM agent_staging_manifests WHERE workflow_run_id=:id'), {'id': created.workflow_id}) == 0
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'), {'id': created.workflow_id}) == 0
        await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
        return
    assert result['status'] == 'succeeded'
    assert generator.repairs == [
        ('pocket-throat', 'subtractive_feature_no_effect'), ('pocket-clamp', 'subtractive_feature_no_effect'),
        ('pocket-screw', 'subtractive_feature_no_effect'), ('pocket-tip', 'sketch_under_constrained'),
        ('pocket-tip', 'subtractive_feature_no_effect')] + ([('export-final', 'invalid_export')] if geometry_failure else [])
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        geometries = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry' ORDER BY created_at,id"),
            {'id': created.workflow_id})).scalars().all()
        assert len(geometries) == 1 + int(geometry_failure)
        assert generator.geometry_repairs == int(geometry_failure)
        if geometry_failure:
            assert geometries[0]['outcome'] == 'failed'
        geometry = geometries[-1]
        evidence = {row['check_id']: row for row in geometry['acceptance']['evidence']}
        assert evidence['clamp_opening']['outcome'] == 'passed'
        assert evidence['clamp_opening']['measured'] == pytest.approx([25], abs=1e-7)
        assert evidence['clamp_screw_hole_count']['measured'] == [1]
        assert evidence['clamp_screw_hole_diameter']['measured'] == pytest.approx([6], abs=1e-7)
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'), {'id': initial.branch_id}) == initial.revision_id
        failures = (await conn.execute(text("SELECT id FROM execution_attempts WHERE workflow_run_id=:id AND status='failed'"),
            {'id': created.workflow_id})).scalars().all()
        manifests = (await conn.execute(text('SELECT execution_attempt_id FROM agent_staging_manifests WHERE workflow_run_id=:id'),
            {'id': created.workflow_id})).scalars().all()
        assert len(failures) == 5 + int(geometry_failure) and not set(failures) & set(manifests)
        verified = (await conn.execute(text("SELECT payload FROM task_events WHERE workflow_run_id=:id AND event_type='agent.freecad.constraint_verified'"),
            {'id': created.workflow_id})).scalars().all()
    assert verified, 'constraint repair must retain independent native verification'
    from app.workflows.constraint_evidence import evidence_key
    for row in verified:
        native = json.loads(await get_object(evidence_key(request, row['sha256'])))['report']
        assert native['status'] == 'passed' and native['parameter_probes']
        assert all(probe['downstream_recomputed'] for probe in native['parameter_probes'])
    change_set_id = UUID(result['change_set_id'])
    await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
        change_set_id=change_set_id, review_note='原冻结几何条件回归；不声明制造适配。')
    committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set_id)
    assert committed.status == 'committed'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert str(await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
            {'id': initial.branch_id})) == result['candidate_revision_id']
        artifact = (await conn.execute(text("SELECT a.* FROM artifacts a JOIN project_branches b ON b.head_revision_id=a.revision_id WHERE b.id=:id AND a.artifact_kind='fcstd'"),
            {'id': initial.branch_id})).mappings().one()
    payload = await get_object(artifact['object_key'])
    assert hashlib.sha256(payload).hexdigest() == artifact['sha256']
    import tempfile
    with tempfile.TemporaryDirectory(prefix='multiple-cuts-saved-') as directory:
        Path(directory).chmod(0o755)
        Path(directory, 'model.FCStd').write_bytes(payload)
        Path(directory, 'verify.py').write_bytes((Path(__file__).resolve().parents[1]/'e2e/multiple_cut_saved_measurements.py').read_bytes())
        process = await asyncio.create_subprocess_exec(settings.sandbox_command, 'run', '--rm',
            '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--tmpfs', '/tmp:rw,size=2g', '-v', f'{directory}:/sandbox/input:ro',
            '--entrypoint', '/opt/freecad/bin/FreeCADCmd', settings.sandbox_image,
            '-c', "exec(compile(open('/sandbox/input/verify.py').read(), '/sandbox/input/verify.py', 'exec'))",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        measured, _ = await process.communicate()
        assert process.returncode == 0 and b'CAD_MULTIPLE_CUT_SAVED=' in measured and b'Traceback (most recent call last)' not in measured, measured.decode()
        if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
            retained = Path(os.environ['CAD_AGENT_TEST_EVIDENCE_DIR'])/str(created.workflow_id)
            retained.mkdir(parents=True, exist_ok=True)
            (retained/'saved-measurements.log').write_bytes(measured)
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_geometry_repair_after_five_native_repairs_uses_own_budget(monkeypatch):
    await test_multiple_cuts_and_constraints_repair_from_retained_plan_then_commit(8, monkeypatch, geometry_failure=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.skipif(not REAL_FREECAD_AGENT, reason='explicit bounded live model evaluation required')
async def test_live_durable_three_edit_trajectory():
    """No substituted planner/tool response; every edit starts at its real predecessor."""
    import subprocess
    import tempfile
    import time
    from dataclasses import asdict
    from temporalio.worker import Replayer
    from app.services.workflow_admission import create_document_workflow
    from app.workflows.agent_v2 import McadAgentWorkflowV2

    repository = Path(__file__).resolve().parents[3]
    catalog = json.loads((repository/'docs/architecture/ci-live-cases.json').read_text())
    cases = catalog['mainline_cases']
    destination = Path(os.environ['CAD_MAINLINE_EVAL_REPORT'])
    destination.mkdir(parents=True, exist_ok=True)
    index = {'schema_version':'cad-collaboration-eval.v1','provider_kind':'live',
        'source_sha':subprocess.check_output(['git','rev-parse','HEAD'],cwd=repository,text=True).strip(),
        'dirty_workspace':bool(subprocess.check_output(['git','status','--porcelain'],cwd=repository)),
        'model_id':settings.llm_model,
        'runtime':asdict(get_execution_backend().runtime_snapshot()),
        'case_set_digest':hashlib.sha256(json.dumps(cases,sort_keys=True).encode()).hexdigest(),
        'trajectory_passed':False,'runs':[]}
    source_paths=subprocess.check_output(['git','ls-files','-z','--cached','--others','--exclude-standard','--',
        'backend/app','backend/sandbox','backend/tests','backend/requirements*.lock','frontend/src',
        'scripts/ci','docs/architecture'],cwd=repository).decode().split('\0')
    index['source_files_digest']=hashlib.sha256(json.dumps({p:hashlib.sha256((repository/p).read_bytes()).hexdigest()
        for p in sorted(set(source_paths)) if p and (repository/p).is_file()},sort_keys=True).encode()).hexdigest()
    owner, project_id, initial = await _seed_project('live-three-edits')
    client, base = await get_temporal_client(), initial.revision_id
    try:
        async with build_agent_v2_workflow_worker(client,backend=get_execution_backend()):
            for sequence, case in enumerate(cases):
                started = time.monotonic()
                row = {'case_id':case['case_id'],'base_revision_id':str(base),'terminal_outcome':'failed',
                    'commit_status':'not_committed','candidate_revision_id':None,'plan_confirmations':0}
                index['runs'].append(row)
                async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
                    created = await create_document_workflow(connection,tenant_id=owner.tenant_id,
                        project_id=project_id,requested_by_principal_id=owner.principal_id,
                        kind='mcad.agent.v2.'+case['operation'],idempotency_key=f'live-{project_id}-{sequence}',
                        request_payload={'objective':case['objective'],'branch_id':str(initial.branch_id),
                            'expected_base_revision_id':str(base),'operation':case['operation'],'modeling_backend':'freecad'})
                row['workflow_id']=str(created.workflow_id)
                request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id,
                    tenant_id=owner.tenant_id,project_id=project_id,principal_id=owner.principal_id,
                    branch_id=initial.branch_id,expected_base_revision_id=base,operation=case['operation'],
                    modeling_backend='freecad',objective=case['objective'],output_formats=('step','stl'),
                    confirmation_timeout_seconds=120)
                handle = await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
                    id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
                try:
                    for _ in range(1800):
                        phase=await handle.query('phase')
                        if phase=='waiting_confirmation' and not row['plan_confirmations']:
                            await confirm_mcad_workflow(created.workflow_id,accepted=True,note='确认评测已冻结的目标',
                                workflow_kind='mcad.agent.v2.'+case['operation'])
                            row['plan_confirmations']+=1
                        if phase.startswith(('executing:','validating:')) or phase in {'reviewable','failed','cancelled','timed_out'}:
                            break
                        await asyncio.sleep(.1)
                    result=await asyncio.wait_for(handle.result(),timeout=600)
                    assert result['status']=='succeeded', result
                    row['candidate_revision_id']=result['candidate_revision_id']
                    artifacts={a['artifact_kind']:a for a in result['artifacts']}
                    with tempfile.TemporaryDirectory(prefix='durable-eval-') as directory:
                        folder=Path(directory); folder.chmod(0o755)
                        for kind,filename in [('fcstd','model.FCStd'),('step','model.step')]:
                            data=await get_object(artifacts[kind]['object_key'])
                            assert hashlib.sha256(data).hexdigest()==artifacts[kind]['sha256']
                            (folder/filename).write_bytes(data)
                        (folder/'expected.json').write_text(json.dumps(case['expected']))
                        (folder/'verify.py').write_bytes((repository/'backend/tests/e2e/durable_eval_geometry.py').read_bytes())
                        process=await asyncio.create_subprocess_exec(settings.sandbox_command,'run','--rm',
                            '--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                            '--tmpfs','/tmp:rw,size=2g','-v',f'{directory}:/sandbox/input:ro',
                            '--entrypoint','python',settings.sandbox_image,'/sandbox/input/verify.py',
                            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
                        measured,_=await process.communicate()
                        (destination/(str(sequence)+'-geometry.log')).write_bytes(measured)
                        assert process.returncode==0 and b'CAD_DURABLE_EVAL_GEOMETRY=' in measured,measured.decode()
                    row['first_usable_seconds']=time.monotonic()-started
                    change_set=UUID(result['change_set_id'])
                    await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,
                        change_set_id=change_set,review_note='预先冻结的独立几何断言通过；保留产品审核与提交保护。')
                    committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
                    assert committed.status=='committed'
                    base=UUID(result['candidate_revision_id'])
                    row.update(terminal_outcome='passed',commit_status='committed')
                    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
                finally:
                    row['elapsed_seconds']=time.monotonic()-started
                    async with tenant_transaction(owner.tenant_id,owner.principal_id) as connection:
                        row['snapshot']=await get_task_snapshot(owner,created.workflow_id)
                        row['evidence_refs']=[dict(r) for r in (await connection.execute(text(
                            'SELECT id,gate,outcome,evidence_hash FROM agent_validation_evidence WHERE workflow_run_id=:id'),
                            {'id':created.workflow_id})).mappings()]
                        row['budget_evidence_refs']=[dict(r) for r in (await connection.execute(text(
                            'SELECT id,model_job_id,logical_call_id,attempt,status,reserved_amount,actual_amount FROM provider_budget_reservations WHERE workflow_run_id=:id'),
                            {'id':created.workflow_id})).mappings()]
                        row['frozen_requirement_refs']=[dict(r) for r in (await connection.execute(text(
                            "SELECT id,payload FROM task_events WHERE workflow_run_id=:id AND event_type='agent.requirements.completed'"),
                            {'id':created.workflow_id})).mappings()]
                    steps=row['snapshot']['steps']
                    row['repair_steps']=sum('repair' in s['kind'] for s in steps)
                    row['first_pass']=row['terminal_outcome']=='passed' and row['repair_steps']==0 and not any(s['status']=='failed' for s in steps)
                    row['failure_stage']=row['snapshot'].get('current_step_kind') if row['terminal_outcome']!='passed' else None
                    row['original_error_code']=row['snapshot'].get('error_code')
                    assert row['budget_evidence_refs'], 'mainline inference must have durable admission records'
        index['trajectory_passed']=all(r['terminal_outcome']=='passed' for r in index['runs']) and len(index['runs'])==4
        assert index['trajectory_passed']
    finally:
        index['not_started_case_ids']=[c['case_id'] for c in cases[len(index['runs']):]]
        index['metrics']={'started_tasks':len(index['runs']), 'planned_tasks':len(cases),
            'passed_tasks':sum(r['terminal_outcome']=='passed' for r in index['runs']),
            'first_pass_tasks':sum(r.get('first_pass',False) for r in index['runs']),
            'three_edit_trajectory_success':index['trajectory_passed'],
            'scope':'One frozen trajectory; not a population success-rate or improvement estimate.'}
        (destination/'trajectory.json').write_text(json.dumps(index,ensure_ascii=False,default=str,indent=2))


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('objective,depth,diameter,omit_through,expected', [
    ('一个孔径6 mm的通孔', 4, 6, False, 'agent_geometry_validation_failed'),
    ('一个孔径6 mm的通孔', 12, 6, False, 'passed'),
    ('一个孔径6 mm的通孔', 4, 6, True, 'model_contract_only'),
    ('greater than 6 mm diameter hole', 12, 6, False, 'model_contract_only'),
    ('less than 6 mm diameter hole', 12, 6, False, 'model_contract_only'),
    ('a 6 mm diameter hole, not through', 12, 6, False, 'model_contract_only'),
    ('at least 6 mm diameter hole', 12, 6, False, 'passed'),
    ('at least 6 mm diameter hole', 12, 5, False, 'agent_geometry_validation_failed'),
    ('4个直径6 mm的通孔', 12, 6, False, 'agent_geometry_validation_failed'),
    ('四个直径6 mm的通孔', 12, 6, False, 'agent_geometry_validation_failed'),
    ('孔径6mm，零个孔', 12, 6, False, 'agent_geometry_validation_failed'),
    ('over 6 mm diameter hole', 12, 6, False, 'model_contract_only'),
    ('greater-than 6 mm diameter hole', 12, 6, False, 'model_contract_only'),
    ('孔径6mm以上', 12, 6, False, 'passed'),
    ('孔径6mm以下', 12, 7, False, 'agent_geometry_validation_failed'),
    ('孔径6mm，两个实体不接触', 12, 6, False, 'model_contract_only'),
    ('孔径6mm，不增加其他特征', 12, 6, False, 'model_contract_only'),
    ('孔径6mm，-1个孔', 12, 6, False, 'model_contract_only'),
    ('盒体40×30×12mm，一个居中通孔，孔径6mm', 12, 6, False, 'model_contract_only'),
    ('板80×40×8mm，2个直径6mm的通孔，2个直径4mm的通孔。', 12, 6, False, 'agent_geometry_validation_failed'),
    ('板80×40×8mm，2个直径6mm的通孔，2个直径6mm的通孔。', 12, 6, False, 'agent_geometry_validation_failed'),
    ('盒体坐标范围为 X=0 至 80 mm、Y=0 至 55 mm、Z=0 至 32 mm。'
     '上盖坐标范围为 X=90 至 170 mm、Y=0 至 55 mm、Z=0 至 3 mm。'
     '盒体或上盖各有4个直径6mm的通孔。两个独立实体。', 12, 6, False, 'model_contract_only'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_native_model_contract_drives_geometry_and_review(objective, depth, diameter, omit_through, expected):
    await _native_source_semantics_candidate_contract(objective, depth, diameter, omit_through, expected)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('objective,depth,omit_through,expected', [
    pytest.param('贯穿圆孔直径4.6mm', 12, False, 'passed', id='zh-through-commit'),
    pytest.param('贯穿圆孔直径4.6mm', 4, False, 'agent_geometry_validation_failed', id='zh-blind-rejected'),
    pytest.param('through circular hole, diameter 4.6mm', 12, False, 'passed', id='en-through-commit'),
    pytest.param('through circular hole, diameter 4.6mm', 4, False, 'agent_geometry_validation_failed', id='en-blind-rejected'),
    pytest.param('贯穿圆孔直径4.6mm', 12, True, 'model_contract_only', id='omitted-predicate-review-rejected'),
    pytest.param('孔径4.6mm，孔沿曲折路径贯穿', 12, False, 'agent_geometry_validation_failed', id='unknown-path-rejected'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_predicate_proposals_are_frozen_and_measured(objective, depth, omit_through, expected):
    await _native_source_semantics_candidate_contract(objective, depth, 4.6, omit_through, expected,
        commit=expected == 'passed', require_passage_evidence=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('dimensions', [
    pytest.param('2个直径4mm的通孔。', id='confirmed-second-group'),
    pytest.param('孔径4mm。', id='confirmed-conflicting-diameter'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_cross_source_hole_proposals_remain_model_owned(dimensions):
    await _native_source_semantics_candidate_contract('板80×40×8mm，2个直径6mm的通孔。',
        8, 6, False, 'model_contract_only', basis_dimensions=dimensions)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('diameters,blind,expected', [
    pytest.param([6, 6, 4, 4], None, 'passed', id='correct'),
    pytest.param([6, 4], None, 'agent_geometry_validation_failed', id='missing'),
    pytest.param([6, 6, 6, 4], None, 'agent_geometry_validation_failed', id='wrong-group-count'),
    pytest.param([6, 6, 4, 5], None, 'agent_geometry_validation_failed', id='wrong-diameter'),
    pytest.param([6, 6, 4, 4, 3], None, 'agent_geometry_validation_failed', id='unmatched-extra'),
    pytest.param([6, 6, 4, 4], 2, 'agent_geometry_validation_failed', id='blind'),
    pytest.param([], None, 'agent_geometry_validation_failed', id='zero'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_mixed_hole_populations_gate_review_and_commit(diameters, blind, expected):
    await _native_source_semantics_candidate_contract('板80×40×8mm，2个直径6mm的通孔，2个直径4mm的通孔。',
        8, 6, False, expected, mixed_holes=diameters, blind_index=blind, commit=expected == 'passed')


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_additive_cross_source_hole_populations_reach_commit():
    await _native_source_semantics_candidate_contract('板80×40×8mm，2个直径6mm的通孔。',
        8, 6, False, 'passed', basis_dimensions='另有2个直径4mm的通孔。',
        mixed_holes=[6, 6, 4, 4], commit=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('extra_cut', ['conical', 'square'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_unenumerated_through_holes_cannot_create_candidates(extra_cut):
    await _native_source_semantics_candidate_contract('板80×40×8mm，2个直径6mm通孔+2个直径4mm通孔。',
        8, 6, False, 'agent_acceptance_measurement_failed', mixed_holes=[6, 6, 4, 4], extra_cut=extra_cut)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('grouped', [True, False], ids=['grouped', 'ordinary'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_nurbs_blind_bore_cannot_create_candidates(grouped):
    objective = '板80×40×8mm，' + ('2个直径6mm通孔+2个直径4mm通孔。' if grouped else '4个孔。')
    await _native_source_semantics_candidate_contract(objective, 8, 6, False,
        'agent_acceptance_measurement_failed', mixed_holes=[6, 6, 4, 4], extra_cut='nurbs_blind')


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_plus_joined_hole_groups_reach_review_and_commit():
    await _native_source_semantics_candidate_contract('板80×40×8mm，2个直径6mm通孔+2个直径4mm通孔。',
        8, 6, False, 'passed', mixed_holes=[6, 6, 4, 4], commit=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('clause,depth,omit_through,expected', [
    pytest.param('孔须打通', 12, False, 'passed', id='original-through-commit'),
    pytest.param('孔须打通', 6, False, 'agent_geometry_validation_failed', id='original-blind'),
    pytest.param('孔须打通', 6, True, 'agent_geometry_validation_failed', id='omitted-predicate'),
    pytest.param('孔需打通', 6, False, 'agent_geometry_validation_failed', id='need-blind'),
    pytest.param('孔要打通', 6, False, 'agent_geometry_validation_failed', id='want-blind'),
    pytest.param('孔要穿过整块板', 6, False, 'agent_geometry_validation_failed', id='whole-plate-blind'),
    pytest.param('孔钻到另一个零件里', 6, False, 'model_contract_only', id='unknown-action'),
    pytest.param('孔要穿过未知对象', 6, False, 'model_contract_only', id='unknown-target'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_f01_passage_proposals_preserve_contract_and_geometry_gate(clause, depth, omit_through, expected):
    await _native_source_semantics_candidate_contract(f'板40×30×12mm，孔径6mm，{clause}。',
        depth, 6, omit_through, expected, commit=expected == 'passed', require_passage_evidence=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('clause,depth,omit_through,expected', [
    pytest.param('两端开口的圆孔直径6mm', 12, False, 'passed', id='nominal-through-commit'),
    pytest.param('两端开口的圆孔直径6mm', 6, False, 'agent_geometry_validation_failed', id='nominal-blind'),
    pytest.param('两端开口的圆孔直径6mm', 6, True, 'agent_geometry_validation_failed', id='nominal-omitted'),
    pytest.param('两端均开口的圆孔直径6mm', 6, False, 'agent_geometry_validation_failed', id='variant-blind'),
    pytest.param('沿未知路径的圆孔直径6mm', 6, False, 'model_contract_only', id='unknown-prefix'),
    pytest.param('请创建一个沿未知路径的圆孔直径6mm', 6, False, 'model_contract_only', id='request-unknown-prefix'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_f02_nominal_proposals_preserve_contract_and_geometry_gate(clause, depth, omit_through, expected):
    await _native_source_semantics_candidate_contract(f'板40×30×12mm，{clause}。',
        depth, 6, omit_through, expected, commit=expected == 'passed', require_passage_evidence=True)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('objective,dimensions,depth,omit_through,expected', [
    pytest.param('板，孔径6mm，孔要穿过整块板。', '板40×30×12mm', 12, False, 'passed', id='split-through-commit'),
    pytest.param('板，孔径6mm，孔要穿过整块板。', '板40×30×12mm', 6, False, 'agent_geometry_validation_failed', id='split-blind'),
    pytest.param('板，孔径6mm，孔要穿过整块板。', '板40×30×12mm', 6, True, 'agent_geometry_validation_failed', id='split-omitted'),
    pytest.param('孔径6mm，孔须穿透板厚。', '板40×30×12mm', 12, False, 'passed', id='target-in-confirmed-field'),
    pytest.param('两端开口的圆孔直径6mm。', '板40×30×12mm', 6, False, 'agent_geometry_validation_failed', id='nominal-split-blind'),
    pytest.param('盖板孔径6mm，孔要穿过整块板。', '板40×30×12mm', 12, False, 'model_contract_only', id='different-owner'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_f03_cross_field_proposals_preserve_contract_and_geometry_gate(objective, dimensions, depth, omit_through, expected):
    await _native_source_semantics_candidate_contract(objective, depth, 6, omit_through, expected,
        basis_dimensions=dimensions, commit=expected == 'passed', require_passage_evidence=True)


async def _native_source_semantics_candidate_contract(objective, depth, diameter, omit_through, expected,
                                                     *, basis_dimensions=None, mixed_holes=None, blind_index=None,
                                                     commit=False, extra_cut=None, require_passage_evidence=False):
    """Incident proposals through real Temporal/PG/FreeCAD/STEP/S3 and review.

    Only requirements and modeling inputs are controlled. The model owns source
    interpretation; kernel execution and independent checks of its frozen
    contract are real. Intentionally incomplete proposals are review-rejected,
    never called complete user-requirement coverage or committed as successes.
    Visual/DFM checks are disabled, not reported as passing.
    """
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.freecad.contracts import FreeCADOperationPlan
    from app.freecad.operation_generator import FreeCADOperationGenerationResult
    from app.models.schemas import CADPlan, DesignBrief
    from app.services.workflow_admission import create_document_workflow
    from app.validation.requirement_binding import extract_source_requirements
    from tests.constraint_incident import IncidentRequirements, fixture_provenance

    class Requirements(IncidentRequirements):
        async def requirements_generation(self, objective, **kwargs):
            extracted = extract_source_requirements(objective, requirement_sources=kwargs.get('requirement_sources'))
            records = extracted['requirements']
            self.source_unsupported = bool(extracted['unsupported'])
            if extracted['unsupported']:
                # Retain the deliberately wrong equality from the old incident.
                # Admission must not rewrite it into the requested predicate.
                records = [{'requirement_id':'forged-equality', 'kind':'hole_diameter', 'property':'hole_diameter',
                    'source_quote':objective, 'comparison':{'op':'eq','value':6.,'unit':'mm'}, 'scope':{}}]
            checks = [{'check_id':r['requirement_id'], 'binding_ref':r['requirement_id'], 'kind':r['kind'],
                'description':r['property'], 'source_quote':r['source_quote'], 'comparison':r['comparison'], 'scope':r['scope'],
                'source_kind':r.get('source_kind', 'user'),
                **({'hole_group': r['hole_group']} if r.get('hole_group') else {})}
                for r in records if not (omit_through and r['kind']=='hole_through')]
            acceptance = AcceptanceContractV2.model_validate({'objective':objective, 'checks':checks})
            self.proposed_contract = acceptance.model_dump(mode='json')
            return CADPlan(description=objective, part_type='custom', dimensions={}, features=[], constraints=[],
                design_brief=DesignBrief(intent_summary=objective, artifact_type='custom', acceptance=acceptance))

    class Operations:
        async def generate(self, **kwargs):
            assert kwargs['requirements']['design_brief']['acceptance'] == requirements.proposed_contract
            operations = [
                {'op_id':'base-sketch','action':'sketch.create','args':{'name':'BaseSketch'}},
                {'op_id':'base-profile','action':'sketch.add_profile','args':{'sketch':'BaseSketch',
                    'geometry':{'kind':'rectangle','corner':{'x':0,'y':0},'width_mm':40,'height_mm':30}}},
                {'op_id':'base-pad','action':'feature.pad','args':{'name':'Pad','profile':'BaseSketch','length_mm':12}},
                {'op_id':'hole-sketch','action':'sketch.create','args':{'name':'HoleSketch',
                    'frame':{'origin':{'x':0,'y':0,'z':12},'normal':[0,0,1],'x_axis':[1,0,0]}}},
                {'op_id':'hole-profile','action':'sketch.add_profile','args':{'sketch':'HoleSketch',
                    'geometry':{'kind':'circle','center':{'x':20,'y':15},'radius_mm':diameter/2}}},
                {'op_id':'pocket','action':'feature.pocket','args':{'name':'Pocket','profile':'HoleSketch','length_mm':depth}},
                {'op_id':'export','action':'document.export','args':{'objects':['Body'],'formats':['fcstd','step','stl']}}]
            if mixed_holes is not None:
                operations = operations[:3]
                operations[1]['args']['geometry'].update(width_mm=80, height_mm=40)
                operations[2]['args']['length_mm'] = 8
                for index, value in enumerate(mixed_holes):
                    sketch = f'Hole{index}'
                    operations.extend([
                        {'op_id':f'sketch-{index}', 'action':'sketch.create', 'args':{'name':sketch,
                            'frame':{'origin':{'x':0,'y':0,'z':8}, 'normal':[0,0,1], 'x_axis':[1,0,0]}}},
                        {'op_id':f'circle-{index}', 'action':'sketch.add_profile', 'args':{'sketch':sketch,
                            'geometry':{'kind':'circle','center':{'x':10+index*14,'y':20},'radius_mm':value/2}}},
                        {'op_id':f'cut-{index}', 'action':'feature.pocket', 'args':{'name':f'Cut{index}',
                            'profile':sketch, 'length_mm':4 if index == blind_index else 8}}])
                if extra_cut == 'conical':
                    for name, z, radius in [('ConeLow', 0, 2), ('ConeHigh', 8, 3)]:
                        operations.extend([
                            {'op_id': name.lower(), 'action': 'sketch.create', 'args': {'name': name,
                                'frame': {'origin': {'x': 0, 'y': 0, 'z': z}, 'normal': [0,0,1], 'x_axis': [1,0,0]}}},
                            {'op_id': name.lower()+'-profile', 'action': 'sketch.add_profile', 'args': {'sketch': name,
                                'geometry': {'kind': 'circle', 'center': {'x': 68, 'y': 20}, 'radius_mm': radius}}}])
                    operations.append({'op_id': 'extra-cut', 'action': 'feature.loft', 'args': {
                        'name': 'ExtraCone', 'profiles': ['ConeLow', 'ConeHigh'], 'subtractive': True, 'ruled': True}})
                elif extra_cut == 'square':
                    operations.extend([
                        {'op_id': 'extra-sketch', 'action': 'sketch.create', 'args': {'name': 'Extra', 'offset_mm': 8}},
                        {'op_id': 'extra-profile', 'action': 'sketch.add_profile', 'args': {'sketch': 'Extra',
                            'geometry': {'kind': 'rectangle', 'corner': {'x': 66, 'y': 18}, 'width_mm': 4, 'height_mm': 4}}},
                        {'op_id': 'extra-cut', 'action': 'feature.pocket', 'args': {'name': 'ExtraSquare',
                            'profile': 'Extra', 'length_mm': 8}}])
                elif extra_cut == 'nurbs_blind':
                    # The actual public native API path, not an injected report
                    # or a replacement execution backend. API plans use the
                    # real two-operation protocol: API then document.export.
                    operations = [{'op_id': 'extra-nurbs', 'action': 'api.execute', 'args': {'source':
                        "body=document.addObject('PartDesign::Body','Body')\n"
                        "shape=Part.makeBox(80,40,8)\n"
                        "for i,d in enumerate([6,6,4,4]):\n"
                        " shape=shape.cut(Part.makeCylinder(d/2,8,App.Vector(10+i*14,20,0)))\n"
                        "for angle in (0,90,180,270):\n"
                        " tool=Part.makeCylinder(.01,4,App.Vector(68,20,4),App.Vector(0,0,1),90)\n"
                        " tool.rotate(App.Vector(68,20,4),App.Vector(0,0,1),angle)\n"
                        " shape=shape.cut(tool.toNurbs())\n"
                        "shape.check(True)\n"
                        "assert shape.isValid() and len(shape.Solids)==1\n"
                        "for z,expected in [(8,5),(0,4)]:\n"
                        " face=next(f for f in shape.Faces if isinstance(f.Surface,Part.Plane) "
                        "and abs(f.CenterOfMass.z-z)<1e-7 and abs(abs(f.normalAt(0,0).z)-1)<1e-7)\n"
                        " assert len(face.Wires)-1==expected\n"
                        "feature=body.newObject('PartDesign::Feature','ExtraNurbs')\n"
                        "feature.Shape=shape\nbody.Tip=feature\n"}}]
                operations.append({'op_id':'export', 'action':'document.export',
                    'args':{'objects':['Body'], 'formats':['fcstd','step','stl']}})
            plan = FreeCADOperationPlan.model_validate({'operations':operations})
            source = plan.model_dump_json()
            return FreeCADOperationGenerationResult(operation_plan=plan, source_code=source,
                generator_kind='retained-acceptance-incident', provenance=fixture_provenance(source))

    owner, project, initial = await _seed_project('source-semantics')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'source-semantics-{project}', request_payload={'objective':objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate',
        modeling_backend='auto' if basis_dimensions is not None else 'freecad', objective=objective,
        operation_context=None if basis_dimensions is None else {
            'rule':'explicit_rest_operation', 'source_channel':'rest', 'resolved_operation':'generate',
            'submission_modeling_backend':'auto', 'base_revision_id':initial.revision_id, 'base_source_kind':'none',
            'requirement_basis':{'target':'板', 'design_scope':'geometry', 'source_kind':'user_specification',
                                 'source_reference':'用户确认', 'dimensions':basis_dimensions}})
    requirements = Requirements()
    candidate_created = expected in {'passed', 'model_contract_only'}
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=requirements, freecad_operations=Operations()):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        if candidate_created:
            result = await handle.result()
            assert result['status'] == 'succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as error:
                await handle.result()
            from app.workflows.agent_v2 import McadAgentWorkflowV2
            assert McadAgentWorkflowV2._root_application_error(error.value).type == expected
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        values = {'id':created.workflow_id}
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                 {'id':initial.branch_id}) == initial.revision_id
        changes = (await conn.execute(text('SELECT id,status FROM change_sets WHERE source_workflow_run_id=:id'), values)).mappings().all()
        reports = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"), values)).scalars().all()
        assert len(reports) == 1
        report = reports[0]
        assert AcceptanceContractV2.model_validate(report['acceptance_contract']).model_dump(mode='json') == requirements.proposed_contract
        if omit_through:
            assert all(c['kind'] != 'hole_through' for c in report['acceptance_contract']['checks'])
        assert report['outcome'] == ('indeterminate' if extra_cut else 'passed' if candidate_created else 'failed')
        criteria = {c['check_id']:c for c in report['acceptance_contract']['checks']}
        evidence = {criteria[e['check_id']]['kind']:e for e in report['acceptance']['evidence']}
        if extra_cut:
            # An incomplete inventory blocks both publication and CAD repair.
            # The old design fixture still uses the current measurement policy.
            incomplete = [row for row in report['acceptance']['evidence']
                          if row['details'].get('error_code') == 'acceptance_inventory_incomplete']
            assert incomplete and all(row['outcome'] == 'indeterminate'
                and row['details']['cad_source_repair_allowed'] is False for row in incomplete)
            assert not await conn.scalar(text("""SELECT 1 FROM model_jobs WHERE workflow_run_id=:id
                AND operation IN ('agent_v2.repair_operations','agent_v2.repair_source')"""), values)
        if require_passage_evidence and not omit_through and not requirements.source_unsupported:
            assert {'hole_diameter', 'hole_through'} <= evidence.keys()
            assert evidence['hole_through']['measured'] == [int(depth == 12)]
            assert evidence['hole_diameter']['outcome'] == 'passed'
        observed = [diameter] if mixed_holes is None else mixed_holes
        if 'hole_diameter' in evidence:
            assert sorted(evidence['hole_diameter']['measured']) == pytest.approx([] if extra_cut else sorted(observed))
        if extra_cut == 'nurbs_blind':
            inventory = evidence['hole_count']['details']['hole_inventory']
            assert inventory['complete'] is False
            faces = inventory['coverage']['boundary_faces']
            assert any(f['surface_type']=='BSPLINE' and f['classification']=='unresolved' for f in faces)
            assert len(faces) == sum(len(s['face_indices']) for b in inventory['coverage']['source_topology'] for s in b['shells'])
        if any(c.get('hole_group') for c in criteria.values()):
            grouped = [r for r in report['acceptance']['evidence'] if criteria[r['check_id']].get('hole_group')]
            assert len({criteria[r['check_id']]['hole_group']['group_id'] for r in grouped}) == 2
            for row in grouped:
                if extra_cut:
                    assert row['outcome'] == 'indeterminate'
                    assert row['details']['reason'] == 'hole_inventory_incomplete'
                    assert row['details']['hole_inventory']['complete'] is False
                    assert 'population_evaluation' not in row['details']
                    continue
                evaluation = row['details']['population_evaluation']
                assert evaluation['feature_count'] == len(observed)
                assert evaluation['outcome'] == report['outcome']
                if candidate_created:
                    assert sorted(i for indices in evaluation['assignment'].values() for i in indices) == list(range(len(observed)))
        elif not extra_cut:
            if 'hole_count' in evidence:
                assert evidence['hole_count']['measured'] == [1]
            if 'hole_through' in evidence:
                assert evidence['hole_through']['measured'] == [int(depth==12)]
                assert evidence['hole_diameter']['outcome'] == 'passed'
        if candidate_created:
            assert len(changes) == 1 and changes[0]['status'] == 'pending_review'
            for artifact in result['artifacts']:
                if artifact['artifact_kind'] in {'fcstd','step'}:
                    data = await get_object(artifact['object_key'])
                    assert hashlib.sha256(data).hexdigest() == artifact['sha256']
        else:
            assert not changes
        if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
            retained = Path(os.environ['CAD_AGENT_TEST_EVIDENCE_DIR']) / str(created.workflow_id)
            retained.mkdir(parents=True, exist_ok=True)
            retained.joinpath('model-contract.json').write_text(json.dumps({
                'workflow_id': str(created.workflow_id), 'objective': objective, 'report': report,
                'source_coverage_verified': False, 'incomplete_model_proposal': expected == 'model_contract_only',
                'candidate_count': len(changes), 'head_revision_id': str(initial.revision_id)}, ensure_ascii=False))
    if expected == 'model_contract_only':
        # This is a documented consequence of model-owned interpretation, not
        # successful acceptance of the user's omitted or conflicting condition.
        assert not commit and (omit_through or requirements.source_unsupported)
        from app.services.change_sets import reject_change_set
        rejected = await reject_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=UUID(result['change_set_id']), review_note='测试模型合同故意遗漏或改写原始条件；拒绝候选，不视为用户需求验收通过。')
        assert rejected.status == 'rejected'
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                     {'id': initial.branch_id}) == initial.revision_id
        if os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
            (retained/'review-rejected.json').write_text(json.dumps({'status': rejected.status,
                'head_unchanged': True, 'source_coverage_verified': False}))
    if commit:
        assert expected == 'passed'
        change = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change, review_note='已核对完整孔清单、各组数量与贯穿证据；视觉和制造检查未执行。')
        committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change)
        assert committed.status == 'committed'
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                     {'id':initial.branch_id}) != initial.revision_id
    if require_passage_evidence:
        from temporalio.worker import Replayer
        from app.workflows.agent_v2 import McadAgentWorkflowV2
        await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())


COMPONENT_OBJECTIVE = ('盒体外部长方体坐标范围为 X=0 至 80 mm、Y=0 至 55 mm、Z=0 至 32 mm。'
        '4个直径4.5mm的通孔。'
        '上盖坐标范围为 X=90 至 170 mm、Y=0 至 55 mm、Z=0 至 3 mm。'
        '4个直径3.4mm的通孔。两个独立实体。')


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('lid_diameter', [3.4, 4.0])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_component_source_scopes_gate_review_and_commit(lid_diameter):
    await _component_source_candidate_contract(COMPONENT_OBJECTIVE, 4, 4, 4.5, lid_diameter, lid_diameter == 3.4)


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('phrase,box_count,lid_count,box_diameter,lid_diameter,passed', [
    pytest.param('各有', 4, 4, 6, 6, True, id='each-correct'),
    pytest.param('均有', 4, 4, 6, 6, True, id='both-correct'),
    pytest.param('各有', 0, 4, 6, 6, False, id='box-missing-holes'),
    pytest.param('均有', 4, 0, 6, 6, False, id='lid-missing-holes'),
    pytest.param('各有', 3, 4, 6, 6, False, id='box-three-holes'),
    pytest.param('均有', 4, 3, 6, 6, False, id='lid-three-holes'),
    pytest.param('各有', 4, 4, 5, 6, False, id='box-wrong-diameter'),
    pytest.param('均有', 4, 4, 6, 5, False, id='lid-wrong-diameter'),
])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_distributed_components_gate_review_and_commit(phrase, box_count, lid_count,
                                                            box_diameter, lid_diameter, passed):
    objective = ('盒体坐标范围为 X=0 至 80 mm、Y=0 至 55 mm、Z=0 至 32 mm。'
        '上盖坐标范围为 X=90 至 170 mm、Y=0 至 55 mm、Z=0 至 3 mm。'
        f'盒体和上盖{phrase}4个直径6mm的通孔。两个独立实体。')
    await _component_source_candidate_contract(objective, box_count, lid_count, box_diameter, lid_diameter, passed)


async def _component_source_candidate_contract(objective, box_count, lid_count, box_diameter, lid_diameter, passed):
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.freecad.contracts import FreeCADOperationPlan
    from app.freecad.operation_generator import FreeCADOperationGenerationResult
    from app.models.schemas import CADPlan, DesignBrief
    from app.services.workflow_admission import create_document_workflow
    from app.validation.requirement_binding import extract_requirements
    from tests.constraint_incident import IncidentRequirements, fixture_provenance

    class Requirements(IncidentRequirements):
        async def requirements_generation(self, objective, **kwargs):
            result = extract_requirements(objective)
            assert not result['unsupported']
            acceptance = AcceptanceContractV2.model_validate({'objective': objective, 'checks': [
                {'check_id': str(i), 'binding_ref': r['requirement_id'], 'kind': r['kind'],
                 'description': r['property'], 'source_quote': r['source_quote'],
                 'comparison': r['comparison'], 'scope': r['scope']}
                for i, r in enumerate(result['requirements'])]})
            return CADPlan(description=objective, part_type='custom', dimensions={}, features=[],
                design_brief=DesignBrief(intent_summary=objective, artifact_type='custom', acceptance=acceptance))

    class Operations:
        async def generate(self, **kwargs):
            operations = []
            def add(action, **args):
                operations.append({'op_id': 'op-' + str(len(operations)), 'action': action, 'args': args})
            for name, x, height, diameter, count in [('Box', 0, 32, box_diameter, box_count),
                                                    ('Lid', 90, 3, lid_diameter, lid_count)]:
                add('sketch.create', name=name + 'Base', body=name)
                add('sketch.add_profile', sketch=name + 'Base', geometry={'kind': 'rectangle',
                    'corner': {'x': x, 'y': 0}, 'width_mm': 80, 'height_mm': 55})
                add('feature.pad', name=name + 'Pad', profile=name + 'Base', length_mm=height)
                if name == 'Box':
                    add('sketch.create', name='Cavity', body=name,
                        frame={'origin': {'x': 0, 'y': 0, 'z': 32}, 'normal': [0, 0, 1], 'x_axis': [1, 0, 0]})
                    add('sketch.add_profile', sketch='Cavity', geometry={'kind': 'rectangle',
                        'corner': {'x': 3, 'y': 3}, 'width_mm': 74, 'height_mm': 49})
                    add('feature.pocket', name='CavityCut', profile='Cavity', length_mm=29)
                if not count:
                    continue
                add('sketch.create', name=name + 'Holes', body=name,
                    frame={'origin': {'x': 0, 'y': 0, 'z': 3}, 'normal': [0, 0, 1], 'x_axis': [1, 0, 0]})
                for hx, hy in [(6, 6), (74, 6), (6, 49), (74, 49)][:count]:
                    add('sketch.add_profile', sketch=name + 'Holes', geometry={'kind': 'circle',
                        'center': {'x': x + hx, 'y': hy}, 'radius_mm': diameter / 2})
                add('feature.pocket', name=name + 'HoleCut', profile=name + 'Holes', length_mm=3)
            add('document.export', objects=['Box', 'Lid'], formats=['fcstd', 'step', 'stl'])
            plan = FreeCADOperationPlan.model_validate({'operations': operations})
            source = plan.model_dump_json()
            return FreeCADOperationGenerationResult(operation_plan=plan, source_code=source,
                generator_kind='controlled-component-source', provenance=fixture_provenance(source))

    owner, project, initial = await _seed_project('source-components')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.generate',
            idempotency_key=f'components-{project}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='generate', modeling_backend='freecad', objective=objective)
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=Requirements(), freecad_operations=Operations()):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        if passed:
            result = await handle.result()
            assert result['status'] == 'succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as failure:
                await handle.result()
            from app.workflows.agent_v2 import McadAgentWorkflowV2
            assert McadAgentWorkflowV2._root_application_error(failure.value).type == 'agent_geometry_validation_failed'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                 {'id': initial.branch_id}) == initial.revision_id
        report = await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id "
                                        "AND gate='geometry' ORDER BY created_at DESC LIMIT 1"),
                                   {'id': created.workflow_id})
        criteria = {c['check_id']: c for c in report['acceptance_contract']['checks']}
        rows = report['acceptance']['evidence']
        # Independent expectations prevent a missing predicate from passing this test.
        assert len(rows) == 9
        counts = [r for r in rows if criteria[r['check_id']]['kind'] == 'hole_count']
        assert [r['measured'] for r in counts] == [[box_count], [lid_count]]
        holes = [r for r in rows if criteria[r['check_id']]['kind'] == 'hole_diameter']
        assert holes[0]['measured'] == pytest.approx([box_diameter] * box_count)
        assert holes[1]['measured'] == pytest.approx([lid_diameter] * lid_count)
        through = [r for r in rows if criteria[r['check_id']]['kind'] == 'hole_through']
        assert [r['measured'] for r in through] == [[1] * box_count, [1] * lid_count]
        assert report['outcome'] == ('passed' if passed else 'failed')
        if not passed:
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),
                                     {'id': created.workflow_id}) == 0
    if passed:
        change = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change, review_note='确认独立测量的零件边界及孔组；视觉和制造检查未执行。')
        committed = await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change)
        assert committed.status == 'committed'


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize('proposal', ['valid', 'wrong-diameter', 'missing-contract'])
@pytest.mark.usefixtures("pre_design_state_history")
async def test_cadquery_modification_requires_semantic_acceptance(proposal):
    from app.agent.durable_plan import ValidationGatePolicy, GateMode
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.models.schemas import ModificationPlan
    from app.services.workflow_admission import create_document_workflow
    from app.validation.requirement_binding import extract_requirements
    from tests.constraint_incident import fixture_provenance
    objective = '将孔径改为6mm'
    diameter = 5 if proposal == 'wrong-diameter' else 6
    source = f"import cadquery as cq\nresult = cq.Workplane('XY').box(40,30,12).faces('>Z').workplane().hole({diameter})\n"

    class Requirements(DurableAgentPlanner):
        async def requirements_modification(self, existing_code, objective, **kwargs):
            assert kwargs['require_acceptance'] and kwargs['acceptance_version'] == 'engineering-acceptance.v2'
            assert kwargs['requirement_sources'][0]['text'] == objective
            record, = extract_requirements(objective)['requirements']
            contract = AcceptanceContractV2.model_validate({'objective': objective, 'checks': [{
                'check_id': 'diameter', 'kind': 'hole_diameter', 'binding_ref': record['requirement_id'],
                'source_quote': record['source_quote'], 'description': '孔径',
                'comparison': {'op': 'eq', 'value': 6., 'unit': 'mm'}}]})
            return ModificationPlan(description=objective, modification_type='dimension_change',
                target_params={'hole_diameter': 6}, acceptance=None if proposal == 'missing-contract' else contract)
        def compose_modification(self, *args, **kwargs):
            plan = super().compose_modification(*args, **kwargs)
            off = ValidationGatePolicy(mode=GateMode.DISABLED, repair_budget=0)
            return plan.model_copy(update={'validation_policy': plan.validation_policy.model_copy(update={
                'visual': off, 'dfm': off, 'geometry': plan.validation_policy.geometry.model_copy(update={'repair_budget': 0})})})

    class Modeling:
        async def generate_step_source(self, **kwargs):
            return SourceGenerationResult(source_code=source, mode='3d', generator_kind='controlled-cadquery-modification',
                                          provenance=fixture_provenance(source))

    owner, project, initial = await _seed_project('cadquery-source')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind='mcad.agent.v2.modify',
            idempotency_key=f'cadquery-source-{project}', request_payload={'objective': objective})
    request = McadAgentWorkflowV2Request(workflow_run_id=created.workflow_id, tenant_id=owner.tenant_id,
        project_id=project, principal_id=owner.principal_id, branch_id=initial.branch_id,
        expected_base_revision_id=initial.revision_id, operation='modify', modeling_backend='cadquery',
        existing_code="import cadquery as cq\nresult = cq.Workplane('XY').box(40,30,12).faces('>Z').workplane().hole(4)\n",
        objective=objective)
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=Requirements(), durable_modeling=Modeling()):
        handle = await client.start_workflow('McadAgentWorkflowV2', request.temporal_payload(),
            id=temporal_agent_v2_workflow_id(created.workflow_id), task_queue=settings.temporal_agent_v2_task_queue)
        if proposal != 'missing-contract':
            await _wait_for_status(owner, created.workflow_id, {'waiting_confirmation'})
            await confirm_mcad_workflow(created.workflow_id, accepted=True, note='确认固定回归尺寸', workflow_kind='mcad.agent.v2.modify')
        if proposal == 'valid':
            result = await handle.result()
            assert result['status'] == 'succeeded'
        else:
            with pytest.raises(WorkflowFailureError) as failure:
                await handle.result()
            from app.workflows.agent_v2 import McadAgentWorkflowV2
            assert McadAgentWorkflowV2._root_application_error(failure.value).type == (
                'engineering_verification_unavailable' if proposal == 'missing-contract' else 'agent_geometry_validation_failed')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                 {'id': initial.branch_id}) == initial.revision_id
        reports = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry'"),
                                     {'id': created.workflow_id})).scalars().all()
        if proposal == 'missing-contract':
            assert not reports
            assert await conn.scalar(text('SELECT count(*) FROM execution_attempts WHERE workflow_run_id=:id'),
                                     {'id': created.workflow_id}) == 0
        else:
            assert len(reports) == 1
            assert reports[0]['acceptance']['evidence'][0]['measured'] == [diameter]
        if proposal != 'valid':
            assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),
                                     {'id': created.workflow_id}) == 0
    if proposal == 'valid':
        change = UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
            change_set_id=change, review_note='确认修改后的真实孔径；视觉和制造检查未执行。')
        assert (await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                                       change_set_id=change)).status == 'committed'


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.usefixtures("pre_design_state_history")
async def test_native_reference_survives_checkpoint_commit_reload_and_selected_modify(tmp_path):
    """Fixed provider plans; real Temporal, object store, reference authority and FreeCAD."""
    from app.agent.durable_plan import ValidationGatePolicy, GateMode
    from app.contracts.acceptance_v2 import AcceptanceContractV2
    from app.contracts.native_references import validate_catalog
    from app.freecad.contracts import FreeCADOperationPlan
    from app.freecad.inspection import InspectionRequest, inspect_state
    from app.freecad.operation_generator import FreeCADOperationGenerationResult
    from app.models.schemas import CADPlan, DesignBrief, ModificationPlan
    from app.models.workflow_requests import OperationContextV1
    from app.services.cloud_documents import document_snapshot
    from app.services.workflow_admission import create_document_workflow
    from benchmark.native_oracle import cases, compile_plan
    from tests.constraint_incident import IncidentRequirements, fixture_provenance
    from temporalio.worker import Replayer
    from app.workflows.agent_v2 import McadAgentWorkflowV2

    def acceptance(objective, diameter):
        return AcceptanceContractV2.model_validate({'objective':objective,'checks':[
            {'check_id':'count','binding_ref':'objective','kind':'hole_count',
             'comparison':{'op':'eq','value':6,'unit':'count'},'description':'six holes','source_quote':objective},
            {'check_id':'diameter','binding_ref':'objective','kind':'hole_diameter',
             'comparison':{'op':'eq','value':diameter,'unit':'mm'},'description':'hole diameter','source_quote':objective},
        ]})

    class Requirements(IncidentRequirements):
        async def requirements_generation(self, objective, **kwargs):
            return CADPlan(description=objective,part_type='custom',dimensions={},features=[],constraints=[],
                design_brief=DesignBrief(intent_summary=objective,artifact_type='plate',acceptance=acceptance(objective,6)))

        async def requirements_modification(self, existing_code, objective, **kwargs):
            proposal=ModificationPlan(description=objective,modification_type='add_feature',
                target_params={},acceptance=acceptance(objective,8))
            from types import SimpleNamespace
            from openai.types.chat import ChatCompletionChunk
            from app.llm import LLMClientAdapter
            from app.services import llm_usage
            from tests.test_llm_stream_integrity import Stream
            async def create(**request):
                assert request['stream']
                return Stream([ChatCompletionChunk(id='native-reference-proposal',created=1,
                    object='chat.completion.chunk',model='controlled-proposals',choices=[{
                        'index':0,'delta':{'role':'assistant','tool_calls':[{'index':0,'id':'proposal',
                            'type':'function','function':{'name':'submit_modification_plan',
                                'arguments':proposal.model_dump_json()}}]},'finish_reason':'tool_calls'}])])
            self.planner._client=LLMClientAdapter(SimpleNamespace(chat=SimpleNamespace(
                completions=SimpleNamespace(create=create))),settings.model_copy(update={
                    'llm_provider':'controlled-proposals','llm_max_retries':0}),sink=llm_usage)
            return await super().requirements_modification(existing_code,objective,**kwargs)

        def compose_modification(self, *args, **kwargs):
            plan=super().compose_modification(*args,**kwargs)
            off=ValidationGatePolicy(mode=GateMode.DISABLED,repair_budget=0)
            return plan.model_copy(update={'validation_policy':plan.validation_policy.model_copy(update={
                'visual':off,'dfm':off,'geometry':plan.validation_policy.geometry.model_copy(update={'repair_budget':0})})})

    class Operations:
        def __init__(self):
            self.calls=0
            self.selected=None

        async def generate(self, **kwargs):
            self.calls+=1
            state=kwargs['base_state']
            if kwargs['plan'].operation=='modify':
                assert state['selection_context']['topology_selector']==(None if edit=='resize' else self.selected)
                reply=inspect_state(state,InspectionRequest(objects=['Hole0'],fields=['references'],offset=32,limit=32))
                assert any(row['selector']==self.selected for row in reply['objects'][0]['references']['items'])
                raw={'operations':[
                    {'op_id':'resize','action':'property.set','args':{'object':'Hole0','property':'Diameter','value':8}},
                    {'op_id':'rim','action':'feature.chamfer','args':{'name':'Chamfer','target':'Hole0','size_mm':.5,
                        'use_all_edges':False,'selector':self.selected}},
                    {'op_id':'final','action':'document.export','args':{'formats':['fcstd','step']}}]}
                if edit=='resize':
                    raw['operations']=[raw['operations'][0],raw['operations'][-1]]
                elif edit=='chamfer':
                    raw['operations']=raw['operations'][1:]
            elif state is None:
                raw=compile_plan(cases()[0]);raw['execution_mode']='checkpoint'
                circle=next(op for op in raw['operations'] if op['op_id']=='hole-0-profile')
                circle['args']['geometry']['center']={'x':7,'y':7}
                cut_index=next(i for i,op in enumerate(raw['operations']) if op['action']=='feature.hole')
                raw['operations'][cut_index:cut_index]=[{'op_id':f'extra-circle-{i}','action':'sketch.add_profile',
                    'args':{'sketch':'Profile0','geometry':{'kind':'circle','center':{'x':x,'y':y},'radius_mm':3}}}
                    for i,(x,y) in enumerate(((20,7),(33,7),(7,23),(20,23),(33,23)))]
                raw['operations'][-1]['args']['formats']=['fcstd']
            else:
                validate_catalog(state['native_topology'])
                assert state['native_topology']['objects']['Hole0']['references']
                raw={'operations':[{'op_id':'final','action':'document.export','args':{'formats':['fcstd','step']}}]}
            plan=FreeCADOperationPlan.model_validate(raw);source=plan.model_dump_json()
            return FreeCADOperationGenerationResult(operation_plan=plan,source_code=source,
                generator_kind='native-reference-regression',provenance=fixture_provenance(source))

    owner,project_id,initial=await _seed_project('native-reference')
    client=await get_temporal_client();operations=Operations();base=initial.revision_id
    original=None
    # Exercise persisted source that bypassed generation-time selection validation.
    # A frozen edge alone cannot authorize resizing all six holes. After that
    # rejection, resize the selected feature, reload and select the same edge.
    for edit, objective in (
        ('generate', '40x30x12 mm plate with six 6 mm through holes in two rows.'),
        ('edge-only', 'Keep six holes; set Hole0 diameter to 8 mm and chamfer the selected top edge by 0.5 mm.'),
        ('resize', 'Keep six holes; set the selected Hole0 diameter to 8 mm.'),
        ('chamfer', 'Keep six 8 mm holes and chamfer the selected top edge by 0.5 mm.'),
    ):
        operation = 'generate' if edit=='generate' else 'modify'
        payload={'objective':objective,'operation':operation,'modeling_backend':'freecad',
                 'branch_id':str(initial.branch_id),'expected_base_revision_id':str(base),'output_formats':['step']}
        if operation=='modify':
            projection=await document_snapshot(owner,initial.branch_id)
            feature=next(f for f in projection['features'] if f['kernel_name']=='Hole0')
            async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                artifact=(await conn.execute(text("SELECT id,sha256 FROM artifacts WHERE revision_id=:id AND artifact_kind='fcstd'"),
                    {'id':base})).mappings().one()
            context=OperationContextV1(rule='explicit_rest_operation',source_channel='rest',requested_operation='modify',
                resolved_operation='modify',requested_modeling_backend='freecad',submission_modeling_backend='freecad',
                base_revision_id=base,base_source_kind='fcstd_artifact',base_source_id=artifact['id'],base_source_sha256=artifact['sha256'],
                selection_context={'revision_id':base,'state_version':projection['state_version'],
                    'feature_ids':[feature['id']],'topology_selector':None if edit=='resize' else operations.selected})
            payload['operation_context']=context.model_dump(mode='json')
        async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
            created=await create_document_workflow(conn,tenant_id=owner.tenant_id,project_id=project_id,
                requested_by_principal_id=owner.principal_id,kind='mcad.agent.v2.'+operation,
                idempotency_key=f'native-reference-{project_id}-{edit}',request_payload=payload)
        request=McadAgentWorkflowV2Request(**payload,workflow_run_id=created.workflow_id,tenant_id=owner.tenant_id,
            project_id=project_id,principal_id=owner.principal_id)
        async with build_agent_v2_workflow_worker(client,backend=get_execution_backend(),
                durable_planner=Requirements(),freecad_operations=operations):
            handle=await client.start_workflow('McadAgentWorkflowV2',request.temporal_payload(),
                id=temporal_agent_v2_workflow_id(created.workflow_id),task_queue=settings.temporal_agent_v2_task_queue)
            for _ in range(1800):
                phase=await handle.query('phase')
                if phase=='waiting_confirmation':
                    await confirm_mcad_workflow(created.workflow_id,accepted=True,
                        note='Confirm the fixed native-reference regression input.',workflow_kind='mcad.agent.v2.'+operation)
                if phase in {'reviewable','failed','cancelled','timed_out'}:
                    break
                await asyncio.sleep(.1)
            if edit=='edge-only':
                with pytest.raises(WorkflowFailureError) as failure:
                    await asyncio.wait_for(handle.result(),timeout=30)
                assert McadAgentWorkflowV2._root_application_error(failure.value).type=='selection_invalid'
                async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                    assert await conn.scalar(text('SELECT count(*) FROM change_sets WHERE source_workflow_run_id=:id'),
                                             {'id':created.workflow_id})==0
                assert (await document_snapshot(owner,initial.branch_id))['revision_id']==str(base)
                await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
                continue
            result=await asyncio.wait_for(handle.result(),timeout=30)
        assert result['status']=='succeeded'
        artifacts={a['artifact_kind']:a for a in result['artifacts']}
        state=json.loads(await get_object(artifacts['state']['object_key']))
        catalog=validate_catalog(state['native_topology'],artifacts['fcstd']['sha256'])
        change_set=UUID(result['change_set_id'])
        await accept_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set,
            review_note='Controlled geometry regression; manufacturing and visual performance were not evaluated.')
        committed=await commit_change_set(tenant_id=owner.tenant_id,reviewer_principal_id=owner.principal_id,change_set_id=change_set)
        assert committed.status=='committed'
        base=UUID(result['candidate_revision_id'])
        projection=await document_snapshot(owner,initial.branch_id)
        assert projection['revision_id']==str(base)
        if edit in ('generate','resize'):
            if edit=='generate':
                original=catalog
            else:
                assert catalog['objects']['Hole0']['incarnation']==original['objects']['Hole0']['incarnation']
            from app.api.documents import inspect_document, DocumentInspectionRequest
            reply=await inspect_document(initial.branch_id,DocumentInspectionRequest(revision_id=base,
                query=InspectionRequest(objects=['Hole0'],fields=['references'],offset=32,limit=32)),principal=owner)
            assert reply['artifact_sha256']==artifacts['state']['sha256']
            selected=[r for r in reply['objects'][0]['references']['items']
                      if r['selector']['subelement_kind']=='edge' and r['geometry_type']=='Part::GeomCircle'
                      and r['center_mm']==pytest.approx([33,23,12])]
            assert len(selected)==1
            if edit=='resize':
                assert selected[0]['selector']['reference_id']==operations.selected['reference_id']
                assert selected[0]['selector']['revision_id']==str(base)
            operations.selected=selected[0]['selector']
            feature=next(f for f in projection['features'] if f['kernel_name']=='Hole0')
            assert operations.selected not in feature['native_topology_bindings']
        else:
            assert catalog['objects']['Hole0']['incarnation']==original['objects']['Hole0']['incarnation']
            assert catalog['uses']==[{'feature':'Chamfer','object_name':'Hole0','reference_id':operations.selected['reference_id']}]
            tmp_path.chmod(0o755)
            for kind in ('fcstd','step'):
                value=await get_object(artifacts[kind]['object_key'])
                assert hashlib.sha256(value).hexdigest()==artifacts[kind]['sha256']
                (tmp_path/('model.'+kind)).write_bytes(value)
            code="""import sys
sys.path.insert(0,'/opt/cad-agent')
import FreeCAD as App,Part
from freecad_scene import component_shapes
d=App.openDocument('/evidence/model.fcstd')
native=Part.makeCompound([shape for _,shape in component_shapes(d)])
step=Part.read('/evidence/model.step')
for shape in (native,step):
    assert shape.isValid() and not shape.check(True)
    cones=[f for f in shape.Faces if f.Surface.TypeId=='Part::GeomCone']
    assert len(cones)==1 and abs(cones[0].Surface.Center.x-33)<1e-7 and abs(cones[0].Surface.Center.y-23)<1e-7
    cylinders=[f for f in shape.Faces if f.Surface.TypeId=='Part::GeomCylinder']
    assert len(cylinders)==6 and all(abs(f.Surface.Radius-4)<1e-7 for f in cylinders)
assert native.cut(step).Volume+step.cut(native).Volume<1e-6
print('CAD_NATIVE_REFERENCE_SERVICE_READBACK=passed')
"""
            process=await asyncio.create_subprocess_exec(settings.sandbox_command,'run','--rm','--network','none',
                '--read-only','--tmpfs','/tmp:rw,mode=1777,size=1g','-e','PYTHONPATH=/opt/cad-agent',
                '-v',f'{tmp_path}:/evidence:ro','--entrypoint','/opt/freecad/bin/FreeCADCmd',settings.sandbox_image,
                '-c',code,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
            output,_=await process.communicate()
            assert process.returncode==0 and b'CAD_NATIVE_REFERENCE_SERVICE_READBACK=passed' in output,output.decode()
        await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
    assert operations.calls==5


@pytest.mark.asyncio(loop_scope='module')
async def test_reviewed_design_state_survives_native_delivery_and_reload():
    await _reviewed_native_delivery(correct_attribution=False)


@pytest.mark.asyncio(loop_scope='module')
async def test_chat_design_only_survives_native_delivery_and_reload():
    await _reviewed_native_delivery(correct_attribution=False, design_only=True)


@pytest.mark.asyncio(loop_scope='module')
async def test_retry_reopens_only_the_pending_draft_then_requires_independent_review():
    await _reviewed_native_delivery(correct_attribution=False, retry_draft=True)


@pytest.mark.asyncio(loop_scope='module')
async def test_chat_retry_disables_pending_review_for_native_delivery():
    await _reviewed_native_delivery(correct_attribution=False, retry_draft=True, design_only=True)


@pytest.mark.asyncio(loop_scope='module')
async def test_corrected_attribution_survives_native_delivery_and_reload():
    await _reviewed_native_delivery(correct_attribution=True)


_LINKED_PLATE_SOURCE = """
plate = document.addObject('Part::Box', 'Stock')
plate.Length, plate.Width, plate.Height = 60, 40, 8
tool = document.addObject('Part::Cylinder', 'Drill')
tool.Radius, tool.Height = 3, 10
tool.Placement = App.Placement(App.Vector(30, 20, -1), App.Rotation())
tool.setExpression('Placement.Base.x', 'Stock.Length / 2')
cut = document.addObject('Part::Cut', 'Plate')
cut.Base, cut.Tool = plate, tool
document.recompute()
"""


@pytest.mark.asyncio(loop_scope='module')
async def test_freecad_parameter_trials_restore_checkpoint_and_commit_original():
    from app.freecad.operation_generator import FreeCADOperationGenerator
    from tests.test_freecad_agent_tools import ProviderTurns, call
    from tests.test_freecad_operation_generator import _provenance
    inspect = dict(objects=["Stock", "Plate"], fields=["properties", "dependencies"])
    cases = [dict(updates=[dict(parameter_id="Stock.Length", value=x, unit="mm")]) for x in (80, -2, 100)]
    provider = ProviderTurns(
        [call("freecad_describe_operation", {"action": "api.execute"}, "describe")],
        [call("freecad_execute_api", dict(execution_mode="checkpoint", objects=["Plate"],
                                           source=_LINKED_PLATE_SOURCE, formats=["fcstd"]))],
        [call("freecad_inspect", inspect)],
        [call("freecad_probe_parameters", dict(cases=cases, objects=["Plate"]))],
        [call("freecad_inspect", inspect)],
        [call("freecad_execute", dict(operations=[dict(op_id="deliver", action="document.export",
                  args=dict(formats=["fcstd", "step", "stl"], objects=["Plate"]))]))])
    generator = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)
    await _reviewed_native_delivery(correct_attribution=False, operations=generator, expect_probe=True)
    first = json.loads(provider.requests[2]["messages"][1]["content"])
    final = json.loads(provider.requests[4]["messages"][1]["content"])
    assert first["execution_feedback"] == final["execution_feedback"]
    assert "Stock" in {row["object"] for row in first["execution_feedback"]["changes"]["objects"]}
    report = final["probe_feedback"]
    assert report["checkpoint_id"] == first["execution_feedback"]["checkpoint_id"]
    assert report["persisted"] is False and report["engineering_validation"] == "pending"
    assert [item["status"] for item in report["cases"]] == ["observed", "failed", "observed"]
    for index, length in ((0, 80), (2, 100)):
        measured = report["cases"][index]["measurements"][0]
        assert measured["bounds_mm"]["max"] == pytest.approx([length, 40, 8])
        assert measured["cylindrical_faces"][0]["axis_point_mm"][0] == pytest.approx(length / 2)
    assert "freecad_probe_parameters" not in {t["function"]["name"] for t in provider.requests[4]["tools"]}


@pytest.mark.asyncio(loop_scope='module')
async def test_failed_diameter_repairs_on_original_base_and_rechecks_preserved_dimensions():
    from app.freecad.operation_generator import FreeCADOperationGenerator
    from tests.test_freecad_agent_tools import ProviderTurns, call
    from tests.test_freecad_operation_generator import _provenance

    def execute(source):
        return [call("freecad_execute_api", dict(objects=["Plate"], source=source, formats=["fcstd", "step", "stl"]))]

    provider = ProviderTurns([call("freecad_describe_operation", {"action": "api.execute"}, "describe")],
        execute(_LINKED_PLATE_SOURCE.replace("= 3, 10", "= 2, 10")), execute(_LINKED_PLATE_SOURCE))
    generator = FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)
    await _reviewed_native_delivery(correct_attribution=False, operations=generator, modes=["final", "final"])
    repair = json.loads(provider.requests[2]["messages"][1]["content"])
    assert {r["object"] for r in repair["failed_candidate"]["changes"]["objects"]} >= {"Drill", "Plate"}
    assert {c["id"]: c["outcome"] for c in repair["repair_checks"]} == {
        "bore-0": "failed", "length-0": "passed", "width-0": "passed", "thickness-0": "passed"}


@pytest.mark.asyncio(loop_scope='module')
@pytest.mark.parametrize("failure", ["tls", "quota"])
async def test_required_visual_resume_reuses_native_manifest_and_geometry(monkeypatch, failure):
    """Real workflow and artifacts. Simulate TLS EOF or 402, then a controlled SSE judgment."""
    from app.config import Settings
    from app.llm import create_llm_client
    from app.services import llm_usage
    from app.validation.durable_visual import DurableVisualValidator

    requests = []
    probes = []
    async def provider(request):
        if request.method == "GET":
            assert failure == "quota" and request.url.path == "/user/balance"
            probes.append(len(requests))
            return httpx.Response(200, json={"is_available": True, "balance_infos": []})
        requests.append(hashlib.sha256(request.content).hexdigest())
        if len(requests) == 1:
            if failure == "quota":
                return httpx.Response(402, json={"error": {"message": "Insufficient Balance"}})
            error = httpx.ConnectError("controlled TLS EOF", request=request)
            await request.extensions["trace"]("connection.start_tls.failed", {"exception": error})
            raise error
        judgment = json.dumps(dict(is_match=True, confidence=0.99,
            coverage={name: "passed" for name in ("length", "width", "thickness", "bore")}))
        chunk = dict(id="controlled", model="deepseek-flash", created=1, object="chat.completion.chunk",
                     choices=[dict(index=0, delta=dict(content=judgment), finish_reason="stop")])
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    with monkeypatch.context() as patch:
        patch.setattr("app.llm.DefaultAsyncHttpxClient", lambda **kw:
                      httpx.AsyncClient(transport=httpx.MockTransport(provider), **kw))
        endpoint = "https://api.deepseek.com" if failure == "quota" else "http://127.0.0.1:1/v1"
        client = create_llm_client(Settings(_env_file=None, deepseek_api_key="test-only",
            llm_base_url=endpoint, llm_max_retries=0), sink=llm_usage)
    monkeypatch.setattr("app.workers.model_job_worker.create_llm_client", lambda settings: client)
    try:
        await _reviewed_native_delivery(correct_attribution=False, visual=DurableVisualValidator(client=client),
                                        visual_failure=failure)
    finally:
        await client.close()
    assert len(requests) == 2 and requests[0] == requests[1]
    assert probes == ([0, 1] if failure == "quota" else [])


async def _reviewed_native_delivery(*, correct_attribution, operations=None, modes=None, expect_probe=False,
                                    visual=None, visual_failure=None, retry_draft=False, design_only=False):
    """New protocol, including the real measurement, evidence, seal and reload boundaries."""
    from app.agent.planner import Planner
    from app.services.revision_validation import revision_design_history, revision_geometry_baseline
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from tests.test_freecad_agent_tools import ProviderTurns, call

    class Review(_V2PassingVisualStub):
        async def judge(self, *, design_brief, **kwargs):
            assert design_brief['verified_geometry']['evidence']
            assert {row['format'] for row in design_brief['verified_artifacts']} == {'step', 'stl'}
            if correct_attribution:
                assert design_brief['assumptions'] == ['从上表面进刀']
                assert '从上表面进刀' not in design_brief['functional_requirements']
            judgment, provenance = await super().judge(**kwargs)
            coverage = {row['id']: 'passed' for row in design_brief['design_state']['active']}
            return judgment.model_copy(update=dict(coverage=coverage)), provenance

    owner, project_id, initial = await _seed_project('native-design-state')
    objective = '长60宽40厚8毫米的平板，居中开一个直径6毫米的通孔。'
    turns = [dict(question='修改什么？', answer=a) for a in ('宽度再加一厘米', '撤销加宽，孔不变')]
    active, obligations = [], []
    for name, axis, value in (('length', [1,0,0], 60), ('width', [0,1,0], 40),
                              ('thickness', [0,0,1], 8), ('bore', None, 6)):
        ref = dict(id=name, source_id='t1', quote=objective, condition=f'{name} {value} mm')
        active.append(dict(**ref, part_id='plate', feature_id=name, values_mm={name: value}))
        measurement = (dict(kind='overall_dimension', scope=dict(axis=axis),
                            comparison=dict(op='eq', value=value, unit='mm')) if axis else
                       dict(kind='feature_pattern', pattern=dict(feature='bore', count=1, diameter=value,
                            centered=True, through=True, total_bores=1), comparison=dict(op='eq', value=1, unit='count')))
        obligations.append(dict(**ref, evidence='geometry', measurements=[measurement]))
    proposed = list(active)
    revisions = []
    if correct_attribution:
        proposed.append({**active[-1], 'id': 'approach', 'condition': '从上表面进刀', 'values_mm': {}})
        revisions = [
            [call('review_design', dict(decision='reconsider_attribution', explanation='用户没有指定进刀方向'))],
            [call('correct_attribution', dict(active=active, moved_assumptions=['从上表面进刀']))],
        ]
    if retry_draft:
        objection = [call('review_design', dict(decision='reconsider_inspection', explanation='复核定位条件'))]
        recheck = [call('submit_inspection', dict(obligations=obligations))]
        revisions = [objection, recheck, objection, recheck]
    planner = Planner()
    design = [call('submit_design', dict(description=objective, part_type='plate', active=proposed))]
    context = None
    if design_only:
        from app.services.operation_resolution import RevisionSourceInventory, resolve_browser_submission
        context = resolve_browser_submission(
            requested_operation='generate', rule='explicit_ui_intent', panel_id='design',
            base_revision_id=initial.revision_id, inventory=RevisionSourceInventory(),
            browser_code=None, acceptance_enabled=retry_draft).operation_context
        if retry_draft:
            # Start with a reviewed chat request. After the failed review the
            # retry must request a design, never resume the pending inspection.
            planner._client = ProviderTurns([call('submit_inspection', dict(obligations=obligations))],
                                            design, objection, recheck, objection, design)
        else:
            planner._client = ProviderTurns(design)
    else:
        planner._client = ProviderTurns(
            [call('submit_inspection', dict(obligations=obligations))], design, *revisions,
            [call('review_design', dict(coverage={i['id']: [i['id']] for i in active},
                                         decision='agree', explanation='撤回加宽，保留居中孔'))])
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=DurableAgentPlanner(planner=planner), freecad_operations=operations or _NativeAPIProgramFixture(),
            durable_visual=visual or Review()):
        run_id, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id, project_id=project_id,
            principal_id=owner.principal_id, branch_id=initial.branch_id, expected_base_revision_id=initial.revision_id,
            operation='generate', modeling_backend='auto', objective=objective, clarifications=turns, operation_context=context,
            kind='mcad.agent.v2.generate', idempotency_key='reviewed-' + str(project_id), require_worker_ready=False)
        if retry_draft:
            from app.services.task_retry import retry_task
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), timeout=60)
            async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                events = (await conn.execute(text("""SELECT id, event_type FROM task_events
                    WHERE workflow_run_id=:id AND event_type IN ('agent.requirements.completed',
                      'agent.requirements.draft','agent.source.generated') ORDER BY sequence"""), {'id':run_id})).all()
            assert [row.event_type for row in events] == ['agent.requirements.draft'] * 2
            assert len(planner._client.requests) == 5
            retry_options = {'acceptance_enabled': False} if design_only else {}
            submission = await retry_task(owner, run_id, 'retry-' + str(project_id), **retry_options)
            run_id, handle = submission.workflow_run_id, submission.handle
            async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                draft_id = await conn.scalar(text("""SELECT request_payload->>'review_draft_event_id'
                    FROM workflow_runs WHERE id=:id"""), {'id':run_id})
            assert draft_id == (None if design_only else str(events[-1].id))
        result = await asyncio.wait_for(handle.result(), timeout=300)
    assert result['status'] == 'succeeded'
    if design_only:
        from temporalio.worker import Replayer
        from app.workflows.agent_v2 import McadAgentWorkflowV2
        await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
        assert len(planner._client.requests) == (6 if retry_draft else 1)
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            summary = await conn.scalar(text('SELECT validation_summary FROM change_sets WHERE source_workflow_run_id=:id'),
                                        {'id': run_id})
            assert summary['acceptance_status'] == 'not_requested' and summary['scope'] == 'cad_integrity'
            evidence = (await conn.execute(text('SELECT gate, outcome, evidence FROM agent_validation_evidence '
                                                'WHERE workflow_run_id=:id'), {'id': run_id})).all()
            geometry, = evidence
            assert (geometry.gate, geometry.outcome) == ('geometry', 'passed')
            assert geometry.evidence['request_sha256']
            assert not geometry.evidence.get('acceptance') and not geometry.evidence.get('acceptance_contract')
            assert {item['format'] for item in geometry.evidence['artifacts']} == {'step', 'stl'}
    else:
        assert len(planner._client.requests) == 3 + len(revisions)
    if visual:
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            jobs = (await conn.execute(text("""SELECT operation, generation FROM model_jobs
                WHERE workflow_run_id=:id AND status='succeeded' ORDER BY created_at"""), {"id": run_id})).all()
            assert [gen for op, gen in jobs if op == 'agent_v2.judge_visual'] == [2]
            for operation in ('execute_freecad', 'validate_geometry', 'render_visual'):
                assert [gen for op, gen in jobs if op == 'agent_v2.' + operation] == [1]
            evidence = (await conn.execute(text("""SELECT gate, staging_manifest_id, outcome
                FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate IN ('geometry','visual')
                ORDER BY gate"""), {"id": run_id})).all()
            assert [(gate, outcome) for gate, _, outcome in evidence] == [('geometry','passed'), ('visual','passed')]
            assert evidence[0][1] == evidence[1][1]
            events = (await conn.execute(text("""SELECT event_type FROM task_events WHERE workflow_run_id=:id
                AND event_type LIKE 'agent.provider.%' ORDER BY sequence"""), {"id": run_id})).scalars().all()
            assert events == ['agent.provider.paused', 'agent.provider.resumed']
        from datetime import datetime, timedelta, timezone
        from app.services.reliability import reliability_report
        now = datetime.now(timezone.utc)
        report = await reliability_report(owner.tenant_id, owner.principal_id,
                                          now - timedelta(days=1), now + timedelta(days=1))
        visual_calls, = [r for r in report['provider'] if r['operation'] == 'agent_v2.judge_visual']
        assert visual_calls['calls'] == visual_calls['retry_replies'] == 1
        assert visual_calls['first_tls_failures'] == int(visual_failure == "tls")
        assert visual_calls['http_402'] == int(visual_failure == "quota")
        assert visual_calls['first_replies'] == 0 and visual_calls['dispatch_claims'] == 2
        assert {r["gate"] for r in report["gates"] if r["outcome"] == "passed"} >= {"geometry", "visual"}
        assert report["results"][0]["delivered_for_review"] == 1 and report["results"][0]["committed"] == 0
    if operations is not None:
        from temporalio.worker import Replayer
        from app.workflows.agent_v2 import McadAgentWorkflowV2
        await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            saved_modes = (await conn.execute(text(
                "SELECT manifest->>'execution_mode' FROM agent_staging_manifests WHERE workflow_run_id=:id"
            ), {"id": run_id})).scalars().all()
            assert sorted(saved_modes) == (modes or ["checkpoint", "final"])
            if expect_probe:
                receipt = (await conn.execute(text("""
                    SELECT payload->'probe_feedback' FROM model_jobs WHERE workflow_run_id=:id
                      AND operation='agent_v2.generate_operations' AND payload->'probe_feedback' IS NOT NULL
                """), {"id": run_id})).scalar_one()
                assert receipt["schema_version"] == "freecad-probe-receipt.v1" and "cases" not in receipt
                observation = await conn.scalar(text("""
                    SELECT result_payload->'observation' FROM execution_attempts
                    WHERE workflow_run_id=:id AND id=:attempt AND status='succeeded'
                """), {"id": run_id, "attempt": UUID(receipt["attempt_id"])})
                from app.execution.canonical import canonical_sha256
                assert receipt["observation_sha256"] == canonical_sha256(observation)
            review = await conn.scalar(text(
                "SELECT validation_summary->'native_review' FROM change_sets WHERE source_workflow_run_id=:id"
            ), {"id": run_id})
            assert {r["object"] for r in review["objects"]} >= {"Stock", "Plate"}
            assert all(r["object"] != "CADAgentLedger" for r in review["objects"])
            assert all(r["change"] == "added" for r in review["objects"])
            assert len(review["checks"]) == 4 and {c["outcome"] for c in review["checks"]} == {"passed"}
            assert next(c for c in review["checks"] if c["id"] == "length-0")["measured"] == pytest.approx([60])
    change_set = UUID(result['change_set_id'])
    await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set)
    await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change_set)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        revision = await conn.scalar(text('SELECT candidate_revision_id FROM change_sets WHERE source_workflow_run_id=:id'),
                                     {'id': run_id})
        prior, edits, formats = await revision_design_history(conn, owner.tenant_id, project_id, revision)
        assert [row['text'] for row in prior['inputs']] == [objective, *[t['answer'] for t in turns]]
        assert prior['active'][1]['values_mm'] == {'width': 40}
        assert [row['id'] for row in prior['active']] == ['length', 'width', 'thickness', 'bore']
        assert 'approach' not in prior['coverage'] and not prior['retired']
        assert not edits and {'step', 'stl'} <= formats
        baseline = await revision_geometry_baseline(conn, initial.branch_id, revision)
        if design_only:
            assert baseline is None
            assert {o['evidence'] for o in prior['obligations'].values()} == {'unverified'}
        else:
            assert len(baseline['measurements']) == 4


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("format_name", ["dxf", "svg"])
async def test_reviewed_drawing_continues_from_candidate_and_reopens(format_name):
    await _drawing_candidate_round_trip(format_name, acceptance_enabled=True)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("format_name", ["dxf", "svg"])
async def test_chat_design_only_drawing_preserves_cut_profile_and_reopens(format_name):
    await _drawing_candidate_round_trip(format_name, acceptance_enabled=False)


async def _drawing_candidate_round_trip(format_name, *, acceptance_enabled):
    """Controlled provider turns, real DXF execution, verification, durable review, and file reload."""
    from app.agent.planner import Planner
    from app.services.change_sets import request_change_set_modification
    from app.services.operation_resolution import (
        RevisionSourceInventory,
        load_revision_source_inventory,
        resolve_browser_submission,
    )
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from app.object_store import get_object
    from tests.test_freecad_agent_tools import ProviderTurns, call
    from app.storage.postgres_history import get_model_snapshot

    owner, project, base = await _seed_project("drawing-revision")
    heights = (50, 60)
    planner = Planner()
    turns, objectives = [], []
    for index, height in enumerate(heights, 1):
        objective = f"请{'改为' if index == 2 else '生成'}100×{height}毫米的闭合矩形切割轮廓，交付{format_name.upper()}"
        objectives.append(objective)
        ref = dict(
            id="outline", source_id=f"t{index}", quote=objective, condition=objective
        )
        turns.extend(
            [
                [
                    call(
                        "submit_inspection",
                        dict(
                            drawing_purpose="cut_profile",
                            drawing_dimensions=dict(x=100, y=height, side_long_mm=100, side_short_mm=height),
                            drawing_checks=["cut_profile", "rectangular_outline"],
                            obligations=[
                                dict(
                                    **ref,
                                    evidence="drawing",
                                    drawing_keys=[
                                        "x",
                                        "y",
                                        "side_long_mm",
                                        "side_short_mm",
                                        "cut_profile",
                                        "rectangular_outline",
                                    ],
                                )
                            ],
                        ),
                    )
                ],
                [
                    call(
                        "submit_design",
                        dict(
                            description=objective,
                            part_type="profile_2d",
                            drawing_purpose="cut_profile",
                            output_formats=[format_name],
                            dimensions=dict(x=100, y=height),
                            active=[
                                dict(
                                    **ref,
                                    part_id="plate",
                                    feature_id="profile",
                                    values_mm=dict(x=100, y=height),
                                )
                            ],
                        ),
                    )
                ],
                [
                    call(
                        "review_design",
                        dict(
                            decision="agree",
                            explanation="核对当前尺寸和工艺要求",
                            coverage={"outline": ["outline"]},
                            **({"drawing_changes": {
                                key: dict(source_id=ref["source_id"], quote=objective, reason="短边高度按此次要求更新")
                                for key in ("y", "side_short_mm")
                            }} if index == 2 else {}),
                        ),
                    )
                ],
            ]
        )
    # Each round has inspection, design and review. A design-only turn must
    # produce the same drawing without consuming either independent response.
    planner._client = ProviderTurns(*(turns if acceptance_enabled else turns[1::3]))

    class DrawingSource(_V2ModelingStub):
        async def generate_step_source(self, **kwargs):
            height = heights[self.calls]
            stub = await super().generate_step_source(**kwargs)
            code = (
                "import ezdxf\ndoc=ezdxf.new(units=ezdxf.units.MM)\n"
                f"doc.modelspace().add_lwpolyline([(0,0),(100,0),(100,{height}),(0,{height})],close=True)\n"
                "doc.saveas('/sandbox/output/result.dxf')\n"
            )
            return SourceGenerationResult(
                source_code=code,
                mode="2d",
                generator_kind=stub.generator_kind,
                provenance={
                    **stub.provenance,
                    "response_hash": hashlib.sha256(code.encode()).hexdigest(),
                },
            )

    async def start(index, **kwargs):
        operation = "generate" if not index else "modify"
        run, handle = await start_mcad_agent_v2_workflow(
            tenant_id=owner.tenant_id,
            project_id=project,
            principal_id=owner.principal_id,
            branch_id=base.branch_id,
            expected_base_revision_id=base.revision_id,
            expected_state_version=0,
            operation=operation,
            objective=objectives[index],
            kind=f"mcad.agent.v2.{operation}",
            idempotency_key=str(uuid4()),
            require_worker_ready=False,
            confirmation_timeout_seconds=30,
            **kwargs,
        )
        if operation == "modify":
            await _wait_for_status(owner, run, {"waiting_confirmation"})
            await confirm_mcad_workflow(
                run,
                accepted=True,
                note="确认修改轮廓",
                workflow_kind=f"mcad.agent.v2.{operation}",
            )
        result = await asyncio.wait_for(handle.result(), timeout=110)
        assert result["status"] == "succeeded", result
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            change = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM change_sets WHERE source_workflow_run_id=:id"
                        ),
                        {"id": run},
                    )
                )
                .mappings()
                .one()
            )
            assert change["status"] == "pending_review"
            if not acceptance_enabled:
                assert change["validation_summary"]["acceptance_status"] == "not_requested"
                geometry, = (await conn.execute(text(
                    "SELECT gate, evidence FROM agent_validation_evidence WHERE workflow_run_id=:id"
                ), {"id": run})).all()
                assert geometry.gate == "geometry"
                assert geometry.evidence["drawing_checks"] == ["cut_profile"]
                assert geometry.evidence["expected_dimensions_mm"] == {}
            files = (
                await conn.execute(
                    text(
                        "SELECT artifact_kind,object_key FROM artifacts WHERE revision_id=:id"
                    ),
                    {"id": change["candidate_revision_id"]},
                )
            ).all()
            assert [
                f.artifact_kind for f in files if f.artifact_kind in ("dxf", "svg")
            ] == [format_name]
            return change, next(
                row.object_key for row in files if row.artifact_kind == format_name
            )

    async with build_agent_v2_workflow_worker(
        await get_temporal_client(),
        backend=get_execution_backend(),
        durable_planner=DurableAgentPlanner(planner=planner),
        durable_modeling=DrawingSource(),
    ):
        creation = {}
        if not acceptance_enabled:
            creation["operation_context"] = resolve_browser_submission(
                requested_operation="generate", rule="explicit_ui_intent", panel_id="drawing",
                base_revision_id=base.revision_id, inventory=RevisionSourceInventory(),
                browser_code=None, acceptance_enabled=False,
            ).operation_context
        change, original_file = await start(0, modeling_backend="auto", **creation)
        reviewer = dict(
            tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id
        )
        await request_change_set_modification(
            **reviewer, change_set_id=change["id"], review_note=objectives[1]
        )
        candidate_id = change["candidate_revision_id"]
        inventory = await load_revision_source_inventory(
            owner, project_id=project, revision_id=candidate_id
        )
        edit = resolve_browser_submission(
            requested_operation="modify",
            rule="explicit_ui_intent",
            panel_id="drawing",
            base_revision_id=base.revision_id,
            inventory=inventory,
            browser_code=None,
            source_candidate_revision_id=candidate_id,
            acceptance_enabled=acceptance_enabled,
        )
        updated, output = await start(
            1,
            modeling_backend=edit.modeling_backend,
            operation_context=edit.operation_context,
            existing_code=edit.existing_code,
        )
        from app.services.change_sets import ValidationRequired

        gates = updated["validation_summary"]["gates"]
        assert any(g["gate"] == "geometry" and g["outcome"] == "passed" for g in gates)
        if any(g["mode"] == "advisory" and g["outcome"] != "passed" for g in gates):
            await request_change_set_modification(
                **reviewer, change_set_id=updated["id"], review_note="请核对风险", note_only=True
            )
            with pytest.raises(ValidationRequired, match="风险审查意见"):
                await accept_change_set(**reviewer, change_set_id=updated["id"])
        await accept_change_set(
            **reviewer, change_set_id=updated["id"], review_note="已复核轮廓几何，确认建议检查仍有未判定项"
        )
        await commit_change_set(**reviewer, change_set_id=updated["id"])
    snapshot = await get_model_snapshot(
        str(updated["candidate_revision_id"]), context=owner
    )
    assert snapshot and snapshot["files"]
    assert await get_object(output) != await get_object(original_file)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.usefixtures("pre_design_state_history")
async def test_legacy_component_evidence_requires_fresh_measurement(monkeypatch):
    """A terminal validation step and pre-upgrade evidence survive a worker restart."""
    from copy import deepcopy
    from app.workflows.handlers import geometry_validation as handler

    validate = handler.agent_validate_geometry
    record = handler._record_agent_validation_outcome
    stored = []
    resumed = []

    async def record_first_as_legacy(payload, **kwargs):
        # Persist the first real measurement in the legacy wire shape. Keep
        # its terminal step, evidence hash and database constraints intact.
        if not stored:
            old = deepcopy(kwargs["evidence"])
            old.pop("request_sha256")
            for reading in old["acceptance"]["evidence"]:
                reading["details"].pop("component_selection", None)
            kwargs["evidence"] = old
        recorded = await record(payload, **kwargs)
        stored.append(str(recorded.evidence_id))
        return recorded

    async def redeliver(payload, **kwargs):
        await validate(payload, **kwargs)
        fresh = await validate(payload, **kwargs)
        replay = await validate(payload, **kwargs)
        resumed.extend([fresh, replay])
        return fresh

    monkeypatch.setattr(handler, "_record_agent_validation_outcome", record_first_as_legacy)
    monkeypatch.setattr(handler, "agent_validate_geometry", redeliver)
    await _component_source_candidate_contract(COMPONENT_OBJECTIVE, 4, 4, 4.5, 3.4, True)
    fresh, replay = resumed
    assert len(stored) == 2 and stored[0] != stored[1]
    assert not fresh["replayed"] and replay["replayed"]
    assert fresh["evidence_id"] == replay["evidence_id"] == stored[1]
    assert any(r["details"].get("component_selection") for r in fresh["report"]["acceptance"]["evidence"])


@pytest.mark.asyncio(loop_scope='module')
async def test_manifold_repair_separates_two_continuous_ducts():
    from math import pi
    from tests.installed_passages import manifold, manifold_inspection

    before, after, dfm = await _installed_passage_repair(
        manifold_inspection(), manifold(crossover=True), manifold(crossover=False),
        expected={'blocks-0': [3], 'flow-0': [1], 'flow-1': [1], 'isolation-0': [0]},
        defect='isolation-0', wrong=[1])
    for rows, count in [(before, 1), (after, 2)]:
        partition = rows['isolation-0']['details']['void_partition']
        assert partition['solid_count'] == 3 and len(partition['air_mm3']) == count
    # The inspection box clips each straight duct to 50 mm.
    assert after['isolation-0']['details']['void_partition']['air_mm3'] == pytest.approx([50*pi*3**2]*2)
    assert dfm['outcome'] == 'passed'


@pytest.mark.asyncio(loop_scope='module')
async def test_drill_jig_repair_unmasks_only_the_middle_outlet():
    from math import acos, sqrt
    from tests.installed_passages import drill_jig, jig_inspection

    before, after, dfm = await _installed_passage_repair(
        jig_inspection(), drill_jig(window_offset=3), drill_jig(window_offset=0),
        expected={'parts-0': [3], 'drills-0': [3], 'drills-1': [6, 6, 6], 'drills-2': [1, 1, 1],
                  'pattern-0': [0, 0, 0], 'installed-0': [1, 1, 1]},
        defect='installed-0', wrong=[0, 1, 1])
    for rows, status in [(before, [1, 0, 1]), (after, [1, 1, 1])]:
        inventory = rows['installed-0']['details']['hole_inventory']
        assert len(inventory['member_bounds_mm']) == 3 and len(inventory['members']) == 1
        holes = sorted(inventory['passages'], key=lambda h: h['origin'][1])
        assert [h['origin'][1] for h in holes] == pytest.approx([12, 36, 60])
        assert [h['through'] for h in holes] == status
        assert all(h['through_evidence']['blocking_material_mm3'] == 0 for h in holes)
        # One edge of the shifted window clips a circular segment at d=2 mm.
        segment = 3**2 * acos(2/3) - 2 * sqrt(3**2 - 2**2)
        blocked = [sum(h['through_evidence']['blocked_end_area_mm2']) for h in holes]
        assert blocked == pytest.approx([0, segment if rows is before else 0, 0])
    # Opening the window fixes the shaft, not the unsupported horizontal roof.
    assert dfm['outcome'] == 'failed'
    assert dfm['metrics']['bridge_span_mm'] == pytest.approx(10)
    assert 'horizontal_roof_requires_support' in dfm['issues']
    assert 'fdm_bridge_distance' in {row['rule_id'] for row in dfm['violations']}


async def _installed_passage_repair(design, initial, corrected, *, expected, defect, wrong):
    """Use controlled model replies with real FreeCAD, measurements, review and storage."""
    from temporalio.worker import Replayer
    from app.freecad.operation_generator import FreeCADOperationGenerator
    from app.services.change_sets import ValidationRequired
    from app.validation.durable_visual import DurableVisualValidator
    from app.workflows.agent_v2 import McadAgentWorkflowV2
    from app.workflows.temporal import start_mcad_agent_v2_workflow
    from tests.test_freecad_agent_tools import ProviderTurns, call
    from tests.test_freecad_operation_generator import _provenance

    class Review(DurableVisualValidator):
        async def _read_judgment(self, messages):
            content = messages[1]['content']
            assert sum(item['type'] == 'image_url' for item in content) == 4
            brief = json.loads(content[0]['text'].split('Design brief: ', 1)[1])
            facts = brief['verified_geometry']
            assert len(facts) == len(expected) and all(r['outcome'] == 'passed' for r in facts)
            coverage = {row['obligation_id']: 'passed' for row in facts}
            return VisualJudgment(is_match=True, confidence=0.99, coverage=coverage), None

    objective, planner = design
    provider = ProviderTurns([call('freecad_execute', initial)], [call('freecad_execute', corrected)])
    owner, project, base = await _seed_project('installed-passages')
    client = await get_temporal_client()
    async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
            durable_planner=DurableAgentPlanner(planner=planner), durable_visual=Review(provenance_reader=_provenance),
            freecad_operations=FreeCADOperationGenerator(client=provider, provenance_reader=_provenance)):
        run, handle = await start_mcad_agent_v2_workflow(tenant_id=owner.tenant_id, project_id=project,
            principal_id=owner.principal_id, branch_id=base.branch_id, expected_base_revision_id=base.revision_id,
            operation='generate', modeling_backend='auto', objective=objective, kind='mcad.agent.v2.generate',
            idempotency_key='installed-'+str(project), require_worker_ready=False, output_formats=('step', 'stl'))
        result = await asyncio.wait_for(handle.result(), timeout=300)
    assert result['status'] == 'succeeded' and len(provider.requests) == 2
    await Replayer(workflows=[McadAgentWorkflowV2]).replay_workflow(await handle.fetch_history())
    failure = {key: 'failed' if key == defect else 'passed' for key in expected}
    repair = json.loads(provider.requests[1]['messages'][1]['content'])
    assert {r['id']: r['outcome'] for r in repair['repair_checks']} == failure
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        reports = (await conn.execute(text("""SELECT evidence FROM agent_validation_evidence
            WHERE workflow_run_id=:run AND gate='geometry' ORDER BY created_at"""), {'run': run})).scalars().all()
        assert [r['outcome'] for r in reports] == ['failed', 'passed']
        assert reports[0]['acceptance_contract'] == reports[1]['acceptance_contract']
        steps = [next(a['sha256'] for a in r['artifacts'] if a['format'] == 'step') for r in reports]
        assert steps[0] != steps[1]
        change, revision, status, summary = (await conn.execute(text("""SELECT id, candidate_revision_id, status, validation_summary
            FROM change_sets WHERE source_workflow_run_id=:run"""), {'run': run})).one()
        assert str(change) == result['change_set_id'] and status == 'pending_review'
        gates = {gate['gate']: gate for gate in summary['gates']}
        assert gates['geometry']['outcome'] == gates['visual']['outcome'] == 'passed'
        assert gates['dfm']['mode'] == 'advisory'
        assert summary['status'] == ('passed' if gates['dfm']['outcome'] == 'passed' else 'warning')
        dfm = (await conn.execute(text("""SELECT evidence FROM agent_validation_evidence
            WHERE workflow_run_id=:run AND gate='dfm' AND id=:id"""),
            {'run': run, 'id': UUID(gates['dfm']['evidence_id'])})).scalar_one()
        stl, = [a for a in reports[1]['artifacts'] if a['format'] == 'stl']
        assert stl['is_watertight'] and dfm['metrics']['is_watertight']
        assert 'mesh_not_watertight' not in dfm['issues']
        assert dfm['metrics']['volume_mm3'] > 0
        key, digest = (await conn.execute(text("""SELECT object_key, sha256 FROM artifacts
            WHERE revision_id=:id AND artifact_kind='step'"""), {'id': revision})).one()
        assert hashlib.sha256(await get_object(key)).hexdigest() == digest == steps[1]
        if directory := os.environ.get('CAD_AGENT_TEST_EVIDENCE_DIR'):
            retained = Path(directory) / str(run)
            retained.mkdir(parents=True, exist_ok=True)
            # The selected STEP has moved to the candidate revision. Keep the
            # rejected one too, identified by its own measurement manifest.
            rejected = (await conn.execute(text("""SELECT m.manifest FROM agent_staging_manifests m
                JOIN agent_validation_evidence e ON e.staging_manifest_id=m.id
                WHERE e.workflow_run_id=:run AND e.gate='geometry' AND e.outcome='failed'"""),
                {'run': run})).scalar_one()
            output, = [a for a in rejected['outputs'] if a['format'] == 'step']
            data = await get_object(output['object_key'])
            assert hashlib.sha256(data).hexdigest() == steps[0]
            (retained / (steps[0] + '.step')).write_bytes(data)
    readings = []
    for i, report in enumerate(reports):
        rows = {row['check_id']: row for row in report['acceptance']['evidence']}
        assert len(report['acceptance']['evidence']) == len(expected) and set(rows) == set(expected)
        for key, row in rows.items():
            assert row['outcome'] == (failure[key] if i == 0 else 'passed')
            assert sorted(row['measured']) == pytest.approx(wrong if i == 0 and key == defect else expected[key])
            assert row['details']['measurement_binding']['artifact_sha256'] == steps[i]
        readings.append(rows)
    reviewer = dict(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change)
    if summary['status'] == 'warning':
        with pytest.raises(ValidationRequired, match='风险审查意见'):
            await accept_change_set(**reviewer)
    await accept_change_set(**reviewer, review_note='仅审核修正后的装配几何。保留制造检查提示，未确认可直接打印。')
    committed = await commit_change_set(**reviewer)
    assert committed.status == 'committed'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text('SELECT head_revision_id FROM project_branches WHERE id=:id'),
                                 {'id': base.branch_id}) == revision
    return *readings, dfm
