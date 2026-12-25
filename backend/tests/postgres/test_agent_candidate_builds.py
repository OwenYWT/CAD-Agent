"""Real PostgreSQL candidate-build and staging-evidence contracts."""
from __future__ import annotations

import asyncio
import os
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.db import get_database_engine, tenant_transaction
from app.domain.identity import user_principal
from app.domain.revisions import CandidateBuildStatus
from app.repositories.agent_candidates import (
    CandidateBuildConflict,
    StaleExecutionAttempt,
    ValidationEvidenceConflict,
    accept_staging_manifest,
    create_agent_candidate_build,
    create_candidate_seal,
    get_generated_source_for_step,
    record_generated_source,
    record_validation_evidence,
    transition_agent_candidate_build,
)
from app.repositories.identity import ensure_principal
from app.repositories.projects import create_project
from app.repositories.revisions import create_initial_branch
from app.services.run_state import (
    StaleLease,
    complete_attempt,
    create_attempt,
    create_step,
    create_workflow,
    lease_attempt,
    start_attempt,
    transition_step,
    transition_workflow,
)
from app.domain.runs import StepStatus, WorkflowStatus


TEST_DATABASE_URL = os.environ.get("CAD_AGENT_TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.usefixtures("database_engine_lifecycle"),
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="CAD_AGENT_TEST_DATABASE_URL is required for real PostgreSQL tests",
    ),
]


@pytest_asyncio.fixture(autouse=True, loop_scope="module")
async def clean_control_plane():
    if not TEST_DATABASE_URL:
        yield
        return
    async with get_database_engine().begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE agent_candidate_seals, agent_validation_evidence, "
                "agent_staging_manifests, agent_candidate_builds, artifacts, "
                "artifact_uploads, change_sets, project_revisions, "
                "project_branches, outbox_messages, task_events, "
                "execution_attempts, step_runs, workflow_runs, "
                "usage_meter_entries, audit_records, project_memberships, "
                "projects, tenant_memberships, principals, tenants CASCADE"
            )
        )
    yield


async def _seed():
    owner = user_principal(f"candidate-owner-{uuid4()}")
    project_id = uuid4()
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        await ensure_principal(connection, owner)
        await create_project(
            connection,
            project_id=project_id,
            tenant_id=owner.tenant_id,
            creator_principal_id=owner.principal_id,
            name="Candidate Build",
            slug=f"candidate-{project_id.hex[:8]}",
        )
        initial = await create_initial_branch(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            created_by_principal_id=owner.principal_id,
            branch_name="main",
            initial_manifest={"state": "empty"},
        )
        workflow = await create_workflow(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            requested_by_principal_id=owner.principal_id,
            kind="mcad.agent.v2.generate",
            idempotency_key=f"candidate-{uuid4()}",
            request_payload={"objective": "创建支架"},
        )
        await transition_workflow(
            connection,
            workflow.workflow_id,
            expected=WorkflowStatus.PENDING,
            target=WorkflowStatus.PLANNING,
        )
        await transition_workflow(
            connection,
            workflow.workflow_id,
            expected=WorkflowStatus.PLANNING,
            target=WorkflowStatus.RUNNING,
        )
        candidate = await create_agent_candidate_build(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            branch_id=initial.branch_id,
            base_revision_id=initial.revision_id,
            workflow_id=workflow.workflow_id,
            created_by_principal_id=owner.principal_id,
            plan={"schema_version": "durable-agent-plan.v1", "objective": "创建支架"},
        )
        step = await create_step(
            connection,
            tenant_id=owner.tenant_id,
            workflow_id=workflow.workflow_id,
            step_key="model-main",
            step_index=3,
            kind="agent_model",
        )
        await transition_step(
            connection,
            step.step_id,
            expected=StepStatus.PENDING,
            target=StepStatus.READY,
        )
        await transition_step(
            connection,
            step.step_id,
            expected=StepStatus.READY,
            target=StepStatus.RUNNING,
        )
        attempt = await create_attempt(
            connection,
            tenant_id=owner.tenant_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            idempotency_key=f"attempt-{uuid4()}",
            execution_payload={"operation": "model"},
        )
        lease = await lease_attempt(
            connection,
            attempt.attempt_id,
            worker_id="candidate-test",
            lease_seconds=60,
        )
        await start_attempt(
            connection,
            attempt.attempt_id,
            lease_token=lease.token,
            lease_generation=lease.generation,
        )
    return owner, project_id, initial, workflow, candidate, step, attempt, lease


async def _succeed_attempt(owner, attempt, step, lease):
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        await complete_attempt(
            connection,
            attempt.attempt_id,
            lease_token=lease.token,
            lease_generation=lease.generation,
            result_payload={"status": "succeeded"},
        )
        await transition_step(
            connection,
            step.step_id,
            expected=StepStatus.RUNNING,
            target=StepStatus.SUCCEEDED,
        )


@pytest.mark.asyncio(loop_scope="module")
async def test_reclaimed_lease_interrupts_preparation_and_preserves_new_owner():
    from app.workflows.execution_support import maintain_attempt_lease

    owner, _, _, _, _, step, attempt, lease = await _seed()
    async with asyncio.timeout(12):
        with pytest.raises(StaleLease):
            async with maintain_attempt_lease(
                tenant_id=owner.tenant_id, principal_id=owner.principal_id,
                attempt_id=attempt.attempt_id, lease_token=lease.token, lease_generation=lease.generation,
            ):
                async with tenant_transaction(owner.tenant_id, owner.principal_id) as connection:
                    # lease_attempt compares against the worker clock. A remote
                    # PostgreSQL host can be ahead even for this local test.
                    expired = datetime.now(timezone.utc) - timedelta(seconds=1)
                    await connection.execute(text("""
                        UPDATE execution_attempts SET leased_until=:expired
                        WHERE id=:attempt
                    """), {"attempt": attempt.attempt_id, "expired": expired})
                    successor = await lease_attempt(connection, attempt.attempt_id, worker_id="replacement")
                    await start_attempt(connection, attempt.attempt_id,
                                        lease_token=successor.token, lease_generation=successor.generation)
                await asyncio.Event().wait()

    await _succeed_attempt(owner, attempt, step, successor)


@pytest.mark.asyncio(loop_scope="module")
async def test_candidate_create_and_terminal_lifecycle_are_idempotent():
    owner, project_id, initial, workflow, candidate, *_ = await _seed()
    plan = {"schema_version": "durable-agent-plan.v1", "objective": "创建支架"}
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        replay = await create_agent_candidate_build(
            connection,
            tenant_id=owner.tenant_id,
            project_id=project_id,
            branch_id=initial.branch_id,
            base_revision_id=initial.revision_id,
            workflow_id=workflow.workflow_id,
            created_by_principal_id=owner.principal_id,
            plan=plan,
        )
        with pytest.raises(CandidateBuildConflict):
            await create_agent_candidate_build(
                connection,
                tenant_id=owner.tenant_id,
                project_id=project_id,
                branch_id=initial.branch_id,
                base_revision_id=initial.revision_id,
                workflow_id=workflow.workflow_id,
                created_by_principal_id=owner.principal_id,
                plan={**plan, "objective": "不同目标"},
            )
        failed = await transition_agent_candidate_build(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            expected=CandidateBuildStatus.BUILDING,
            target=CandidateBuildStatus.FAILED,
            failure_code="model_failed",
            failure_message="kernel error",
        )
        replayed_failure = await transition_agent_candidate_build(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            expected=CandidateBuildStatus.BUILDING,
            target=CandidateBuildStatus.FAILED,
            failure_code="model_failed",
            failure_message="kernel error",
        )
    assert replay.replayed is True
    assert replay.candidate_build_id == candidate.candidate_build_id
    assert failed.status is CandidateBuildStatus.FAILED
    assert replayed_failure.replayed is True


@pytest.mark.asyncio(loop_scope="module")
async def test_generated_source_is_provenanced_immutable_and_idempotent():
    owner, _, _, workflow, candidate, step, *_ = await _seed()
    source = "import cadquery as cq\nresult = cq.Workplane('XY').box(20, 10, 4)\n"
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        recorded = await record_generated_source(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            source_code=source,
            generator_kind="generate",
            provider="controlled-provider",
            model="controlled-model",
            provider_response_id="completion-123",
            request_hash="a" * 64,
            response_hash="b" * 64,
            finish_reason="stop",
            usage={"total_tokens": 12},
        )
        replay = await record_generated_source(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            source_code=source,
            generator_kind="generate",
            provider="controlled-provider",
            model="controlled-model",
            provider_response_id="completion-123",
            request_hash="a" * 64,
            response_hash="b" * 64,
            finish_reason="stop",
            usage={"total_tokens": 12},
        )
        stored = await get_generated_source_for_step(
            connection,
            tenant_id=owner.tenant_id,
            workflow_id=workflow.workflow_id,
            step_key="model-main",
        )
        with pytest.raises(CandidateBuildConflict):
            await record_generated_source(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                source_code=source.replace("20", "21"),
                generator_kind="generate",
                provider="controlled-provider",
                model="controlled-model",
                request_hash="a" * 64,
                response_hash="c" * 64,
            )
        with pytest.raises(Exception, match="permission denied|immutable"):
            await connection.execute(
                text(
                    "UPDATE agent_generated_sources "
                    "SET source_code='changed' WHERE id=:id"
                ),
                {"id": recorded.source_id},
            )
    assert replay.source_id == recorded.source_id
    assert replay.replayed is True
    assert stored is not None
    assert stored["source_hash"] == hashlib.sha256(source.encode()).hexdigest()
    assert stored["provider_response_id"] == "completion-123"


@pytest.mark.asyncio(loop_scope="module")
async def test_staging_manifest_requires_current_succeeded_lease_and_replays():
    owner, _, _, workflow, candidate, step, attempt, lease = await _seed()
    manifest = {
        "schema_version": "agent-staging-manifest.v1",
        "source_sha256": "a" * 64,
        "outputs": [
            {
                "name": "step",
                "object_key": "staging/output.step",
                "sha256": "b" * 64,
                "size_bytes": 123,
            }
        ],
    }
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        with pytest.raises(StaleExecutionAttempt):
            await accept_staging_manifest(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                attempt_id=attempt.attempt_id,
                lease_generation=lease.generation,
                lease_token=lease.token,
                manifest=manifest,
            )
    await _succeed_attempt(owner, attempt, step, lease)
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        with pytest.raises(StaleExecutionAttempt):
            await accept_staging_manifest(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                attempt_id=attempt.attempt_id,
                lease_generation=lease.generation,
                lease_token="stale-token",
                manifest=manifest,
            )
        accepted = await accept_staging_manifest(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            attempt_id=attempt.attempt_id,
            lease_generation=lease.generation,
            lease_token=lease.token,
            manifest=manifest,
        )
        replayed = await accept_staging_manifest(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            attempt_id=attempt.attempt_id,
            lease_generation=lease.generation,
            lease_token=lease.token,
            manifest=manifest,
        )
        with pytest.raises(CandidateBuildConflict):
            await accept_staging_manifest(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                attempt_id=attempt.attempt_id,
                lease_generation=lease.generation,
                lease_token=lease.token,
                manifest={**manifest, "source_sha256": "c" * 64},
            )
    assert replayed.staging_manifest_id == accepted.staging_manifest_id
    assert replayed.replayed is True


@pytest.mark.asyncio(loop_scope="module")
async def test_evidence_is_candidate_scoped_immutable_and_idempotent():
    owner, _, _, workflow, candidate, step, attempt, lease = await _seed()
    await _succeed_attempt(owner, attempt, step, lease)
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        manifest = await accept_staging_manifest(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            attempt_id=attempt.attempt_id,
            lease_generation=lease.generation,
            lease_token=lease.token,
            manifest={"schema_version": "agent-staging-manifest.v1", "outputs": []},
        )
        evidence = await record_validation_evidence(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            attempt_id=attempt.attempt_id,
            staging_manifest_id=manifest.staging_manifest_id,
            gate="artifact_integrity",
            mode="required",
            outcome="passed",
            evidence={"verified": True},
        )
        replay = await record_validation_evidence(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            workflow_id=workflow.workflow_id,
            step_id=step.step_id,
            attempt_id=attempt.attempt_id,
            staging_manifest_id=manifest.staging_manifest_id,
            gate="artifact_integrity",
            mode="required",
            outcome="passed",
            evidence={"verified": True},
        )
        with pytest.raises(ValidationEvidenceConflict):
            await record_validation_evidence(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=uuid4(),
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                staging_manifest_id=manifest.staging_manifest_id,
                gate="geometry",
                mode="required",
                outcome="passed",
                evidence={"solid": True},
            )
        with pytest.raises(KeyError):
            await record_validation_evidence(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                workflow_id=workflow.workflow_id,
                step_id=step.step_id,
                attempt_id=uuid4(),
                staging_manifest_id=manifest.staging_manifest_id,
                gate="geometry",
                mode="required",
                outcome="passed",
                evidence={"solid": True},
            )
        with pytest.raises(Exception, match="permission denied|immutable"):
            await connection.execute(
                text(
                    "UPDATE agent_validation_evidence "
                    "SET outcome='failed' WHERE id=:id"
                ),
                {"id": evidence.evidence_id},
            )
    assert replay.evidence_id == evidence.evidence_id
    assert replay.replayed is True


@pytest.mark.asyncio(loop_scope="module")
async def test_seal_identity_is_one_per_candidate_and_content_bound():
    owner, *_rest = await _seed()
    candidate = _rest[3]
    selection = {"manifest_ids": [str(uuid4())]}
    async with tenant_transaction(
        owner.tenant_id,
        owner.principal_id,
    ) as connection:
        created = await create_candidate_seal(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            seal_key="seal-once",
            selection=selection,
        )
        replay = await create_candidate_seal(
            connection,
            tenant_id=owner.tenant_id,
            candidate_build_id=candidate.candidate_build_id,
            seal_key="seal-once",
            selection=selection,
        )
        with pytest.raises(CandidateBuildConflict):
            await create_candidate_seal(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                seal_key="seal-once",
                selection={"manifest_ids": [str(uuid4())]},
            )
        with pytest.raises(CandidateBuildConflict):
            await create_candidate_seal(
                connection,
                tenant_id=owner.tenant_id,
                candidate_build_id=candidate.candidate_build_id,
                seal_key="another-seal",
                selection=selection,
            )
    assert replay.seal_id == created.seal_id
    assert replay.replayed is True


@pytest.mark.asyncio(loop_scope="module")
async def test_agent_candidate_tables_force_tenant_rls_and_worker_permissions():
    expected_tables = {
        "agent_generated_sources",
        "agent_generated_source_inputs",
        "agent_candidate_builds",
        "agent_staging_manifests",
        "agent_validation_evidence",
        "agent_candidate_seals",
        "agent_seal_manifests",
        "agent_seal_evidence",
    }
    async with get_database_engine().connect() as connection:
        rls = (
            await connection.execute(
                text(
                    "SELECT relname, relrowsecurity, relforcerowsecurity "
                    "FROM pg_class WHERE relname = ANY(:tables)"
                ),
                {"tables": list(expected_tables)},
            )
        ).mappings().all()
        privileges = {
            table: {
                permission: bool(
                    await connection.scalar(
                        text(
                            "SELECT has_table_privilege("
                            "'cad_agent_worker', :table, :permission)"
                        ),
                        {"table": table, "permission": permission},
                    )
                )
                for permission in ("SELECT", "INSERT", "UPDATE", "DELETE")
            }
            for table in expected_tables
        }
    assert {row["relname"] for row in rls} == expected_tables
    assert all(row["relrowsecurity"] and row["relforcerowsecurity"] for row in rls)
    assert privileges["agent_staging_manifests"] == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": False,
        "DELETE": False,
    }
    assert privileges["agent_validation_evidence"] == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": False,
        "DELETE": False,
    }
    assert privileges["agent_generated_sources"] == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": False,
        "DELETE": False,
    }
    assert privileges["agent_generated_source_inputs"] == {
        "SELECT": True,
        "INSERT": True,
        "UPDATE": False,
        "DELETE": False,
    }
    for table in ("agent_seal_manifests", "agent_seal_evidence"):
        assert privileges[table] == {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": False,
            "DELETE": False,
        }


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("missing_manifest", [None, "invalid", str(uuid4())], ids=["complete", "invalid", "missing"])
async def test_continue_verified_drawing_from_empty_head_without_trusting_browser_code(missing_manifest):
    from app.repositories.revisions import create_candidate_change_set
    from app.services.change_sets import request_change_set_modification, accept_change_set, ChangeSetStateConflict
    from app.services.operation_resolution import load_revision_source_inventory, resolve_browser_submission
    from app.services.workflow_admission import create_document_workflow
    owner, project, base, workflow, build, step, attempt, lease = await _seed()
    code = 'import ezdxf\ndrawing = ezdxf.new()\n'
    digest = hashlib.sha256(code.encode()).hexdigest()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        source = await record_generated_source(conn, tenant_id=owner.tenant_id,
            candidate_build_id=build.candidate_build_id, workflow_id=workflow.workflow_id, step_id=step.step_id,
            source_code=code, generator_kind="generate", provider="controlled-provider", model="controlled-model",
            provider_response_id="test", request_hash="a"*64, response_hash="b"*64, finish_reason="stop", usage={})
    await _succeed_attempt(owner, attempt, step, lease)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        manifest = await accept_staging_manifest(conn, tenant_id=owner.tenant_id, candidate_build_id=build.candidate_build_id,
            workflow_id=workflow.workflow_id, step_id=step.step_id, attempt_id=attempt.attempt_id,
            lease_generation=lease.generation, lease_token=lease.token, manifest={"schema_version":"agent-staging-manifest.v1",
                "source_id": str(source.source_id), "source_hash": digest, "outputs": []})
        change = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=base.branch_id, expected_base_revision_id=base.revision_id,
            created_by_principal_id=owner.principal_id, objective="2D", idempotency_key=str(uuid4()),
            source_workflow_run_id=workflow.workflow_id, candidate_manifest={
                "schema_version":"mcad-agent-revision-manifest.v1","workflow_run_id":str(workflow.workflow_id),
                "candidate_build_id":str(build.candidate_build_id),"selected_manifests":[{
                    "staging_manifest_id":str(manifest.staging_manifest_id), "manifest_hash":manifest.manifest_hash,
                    "source_id":str(source.source_id),"source_hash":digest}] + (
                        [{"staging_manifest_id": missing_manifest, "manifest_hash": "0"*64}]
                        if missing_manifest else []
                    )})
    args = dict(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id, change_set_id=change.change_set_id)
    if missing_manifest:
        with pytest.raises(ValueError, match="清单"):
            await request_change_set_modification(**args, review_note="add another hole")
        saved = await request_change_set_modification(**args, review_note="核查来源", note_only=True)
        assert saved.status == "pending_review"
        return
    review = await request_change_set_modification(**args, review_note="add another hole")
    assert review.status == "changes_requested"
    with pytest.raises(ChangeSetStateConflict):
        await accept_change_set(**args)
    inventory = await load_revision_source_inventory(owner, project_id=project, revision_id=change.candidate_revision_id)
    resolution = resolve_browser_submission(requested_operation="modify", rule="explicit_ui_intent",
        panel_id="drawing", base_revision_id=base.revision_id, inventory=inventory, browser_code=None,
        source_candidate_revision_id=change.candidate_revision_id)
    assert resolution.modeling_backend == "cadquery" and resolution.existing_code == code

    async def submit(content):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            return await create_document_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
                requested_by_principal_id=owner.principal_id, kind="mcad.agent.v2.modify", idempotency_key=str(uuid4()),
                request_payload={"branch_id":str(base.branch_id), "operation":"modify", "expected_state_version":0,
                    "expected_base_revision_id":str(base.revision_id), "objective":"change drawing",
                    "existing_code":content, "operation_context":resolution.operation_context.model_dump(mode="json")})
    with pytest.raises(ValueError, match="内容不匹配"):
        await submit(code + "# altered")
    assert (await submit(resolution.existing_code)).workflow_id
