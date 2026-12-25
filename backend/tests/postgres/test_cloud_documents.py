"""Real PostgreSQL acceptance: no mocked database, queue, permissions or CAS."""
import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.config import settings
from app.db import close_database, tenant_transaction
from app.domain.identity import user_principal
from app.repositories.identity import ensure_principal
from app.repositories.projects import create_project
from app.repositories.revisions import create_initial_branch, create_candidate_change_set, compare_and_swap_branch_head
from app.services.workflow_admission import create_document_workflow as create_workflow
from app.services.cloud_documents import (DocumentConflict, acquire_operation, add_comment,
    document_snapshot, document_events, touch_presence, collaboration_snapshot)
from app.services.document_sharing import create_review_invite, accept_review_invite, workspace_principal, change_project_member, project_members

URL = os.environ.get("CAD_AGENT_TEST_DATABASE_URL", "")
pytestmark = [pytest.mark.skipif(not URL, reason="requires isolated CAD_AGENT_TEST_DATABASE_URL"),
              pytest.mark.asyncio(loop_scope="module")]


@pytest.fixture(scope="module", autouse=True)
def migrate():
    if URL:
        config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        config.set_main_option("sqlalchemy.url", URL.replace("%", "%%"))
        command.upgrade(config, "head")


@pytest_asyncio.fixture(scope="module", loop_scope="module", autouse=True)
async def engine(migrate):
    old = settings.database_url
    settings.database_url = URL
    yield
    await close_database()
    settings.database_url = old


async def seed():
    owner = user_principal(f"cloud-{uuid4()}")
    project = uuid4()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await ensure_principal(conn, owner)
        await create_project(conn, project_id=project, tenant_id=owner.tenant_id,
            creator_principal_id=owner.principal_id, name="Cloud test", slug=f"cloud-{project.hex}")
        branch = await create_initial_branch(conn, tenant_id=owner.tenant_id, project_id=project,
            created_by_principal_id=owner.principal_id, branch_name="main", initial_manifest={})
    return owner, project, branch


async def enqueue(owner, project, branch, *, key=None, version=0):
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        return await create_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind="mcad.generate",
            idempotency_key=key or str(uuid4()), request_payload={"branch_id": str(branch.branch_id),
                "expected_base_revision_id": str(branch.revision_id), "expected_state_version": version,
                "operation": "generate", "objective": "test transaction"})


async def test_document_admission_and_event_roll_back_together(monkeypatch):
    """A failure after queue insertion must leave no accepted half-task."""
    from app.services import workflow_admission
    owner, project, branch = await seed()
    key = f"rollback-{uuid4()}"
    real_enqueue = workflow_admission.enqueue_operation

    async def fail_after_enqueue(connection, **kwargs):
        await real_enqueue(connection, **kwargs)
        assert await connection.scalar(text("SELECT count(*) FROM cad_operations WHERE id=:id"),
                                       {"id": kwargs["workflow_id"]}) == 1
        raise RuntimeError("injected crash before transaction commit")

    monkeypatch.setattr(workflow_admission, "enqueue_operation", fail_after_enqueue)
    with pytest.raises(RuntimeError, match="injected crash"):
        await enqueue(owner, project, branch, key=key)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text("SELECT count(*) FROM workflow_runs WHERE idempotency_key=:key"), {"key": key}) == 0
        assert await conn.scalar(text("SELECT count(*) FROM cad_operations WHERE idempotency_key=:key"), {"key": key}) == 0
        assert await conn.scalar(text("SELECT count(*) FROM task_events WHERE tenant_id=:tenant"), {"tenant": owner.tenant_id}) == 0
        assert await conn.scalar(text("SELECT head_revision_id FROM cloud_documents WHERE id=:id"), {"id": branch.branch_id}) == branch.revision_id
    monkeypatch.setattr(workflow_admission, "enqueue_operation", real_enqueue)
    created = await enqueue(owner, project, branch, key=key)
    replayed = await enqueue(owner, project, branch, key=key)
    assert replayed.replayed and replayed.workflow_id == created.workflow_id


async def test_generic_workflow_does_not_implicitly_enqueue_document():
    from app.services.run_state import create_workflow as create_run
    owner, project, branch = await seed()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        created = await create_run(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind="read-only-contract",
            idempotency_key=str(uuid4()), request_payload={"branch_id": str(branch.branch_id),
                "expected_base_revision_id": str(branch.revision_id), "operation": "generate"})
        assert await conn.scalar(text("SELECT count(*) FROM cad_operations WHERE id=:id"), {"id": created.workflow_id}) == 0
        assert await conn.scalar(text("SELECT count(*) FROM task_events WHERE workflow_run_id=:id"), {"id": created.workflow_id}) == 1


async def test_interrupted_native_import_keeps_its_key_without_a_receipt_or_queue_entry():
    from app.services.durable_submission import ensure_workspace_identity, recover_session_submission
    from app.services.run_state import create_workflow as reserve, IdempotencyConflict, request_workflow_cancellation

    user = f"native-import-{uuid4()}"
    owner = user_principal(user)
    session, panel, key = (str(uuid4()) for _ in range(3))
    doc = await ensure_workspace_identity(owner, session_id=session, panel_id=panel, title="Import", user_id=user)
    args = dict(tenant_id=owner.tenant_id, project_id=doc.project_id, requested_by_principal_id=owner.principal_id,
                kind="mcad.agent.v2.generate", idempotency_key=key)
    payload = dict(operation="generate", branch_id=str(doc.branch_id),
                   expected_base_revision_id=str(doc.head_revision_id), expected_state_version=0,
                   operation_context={"rule": "explicit_native_import"})
    receipt = dict(session_id=session, panel_id=panel, idempotency_key=key)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        staged = await reserve(conn, **args, request_payload=payload)
    assert await recover_session_submission(owner, **receipt) is None
    with pytest.raises(IdempotencyConflict):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await reserve(conn, **args, request_payload={**payload, "manufacturing_profile": {"material": "PETG"}})
    with pytest.raises(ValueError, match="尚未上传"):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await create_workflow(conn, **args, request_payload=payload)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text("SELECT count(*) FROM cad_operations WHERE id=:id"), {"id": staged.workflow_id}) == 0
        assert await conn.scalar(text("SELECT count(*) FROM workflow_dispatches WHERE workflow_id=:id"),
                                 {"id": staged.workflow_id}) == 0
        await request_workflow_cancellation(conn, staged.workflow_id)
    with pytest.raises(DocumentConflict, match="已结束"):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await create_workflow(conn, **args, request_payload=payload, import_uploaded=True)


async def test_real_queue_serializes_and_replays_without_duplicate_mutations():
    owner, project, branch = await seed()
    first = await enqueue(owner, project, branch, key=f"replay-{branch.branch_id}")
    replay = await enqueue(owner, project, branch, key=f"replay-{branch.branch_id}")
    second = await enqueue(owner, project, branch)
    assert first.workflow_id == replay.workflow_id and replay.replayed
    results = await asyncio.gather(*(acquire_operation(owner.tenant_id, owner.principal_id, w.workflow_id) for w in (second, first)))
    assert [r["status"] for r in results] == ["waiting", "acquired"]
    assert (await acquire_operation(owner.tenant_id, owner.principal_id, first.workflow_id))["status"] == "acquired"
    # Simulate the durable terminal boundary before the worker's release call.
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("UPDATE workflow_runs SET status='failed', error_code='kernel_crash' WHERE id=:id"), {"id": first.workflow_id})
    assert (await acquire_operation(owner.tenant_id, owner.principal_id, second.workflow_id))["status"] == "acquired"
    assert (await document_snapshot(owner, branch.branch_id))["state_version"] == 0


async def test_head_commit_rollback_delta_and_aba_stale_state():
    owner, project, branch = await seed()
    queued = await enqueue(owner, project, branch)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        candidate = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=branch.branch_id, expected_base_revision_id=branch.revision_id,
            created_by_principal_id=owner.principal_id, objective="revision", idempotency_key=str(uuid4()), candidate_manifest={"version": 2})
        assert await compare_and_swap_branch_head(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=branch.branch_id, expected_head_revision_id=branch.revision_id, candidate_revision_id=candidate.candidate_revision_id)
    assert (await document_snapshot(owner, branch.branch_id))["state_version"] == 1
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("UPDATE project_branches SET head_revision_id=:head WHERE id=:id"), {"head": branch.revision_id, "id": branch.branch_id})
    snapshot = await document_snapshot(owner, branch.branch_id)
    assert snapshot["head_revision_id"] == str(branch.revision_id) and snapshot["state_version"] == 2
    with pytest.raises(DocumentConflict):
        await enqueue(owner, project, branch, version=0)
    assert (await acquire_operation(owner.tenant_id, owner.principal_id, queued.workflow_id))["error_code"] == "document_state_stale"
    events = await document_events(owner, branch.branch_id, 0)
    assert [e["payload"]["state_version"] for e in events] == [1, 2]
    assert events[-1]["payload"]["upserted"] == []


async def test_continued_checkpoint_inherits_work_order_from_reviewed_candidate():
    from app.services.cloud_documents import checkpoint
    from app.services.run_state import create_workflow as create_run

    owner, project, branch = await seed()
    order = {"work_order": "Plate", "filename_stem": "P-100", "required_formats": ["pdf"], "required_fields": []}

    async def candidate(context):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            run = await create_run(conn, tenant_id=owner.tenant_id, project_id=project,
                requested_by_principal_id=owner.principal_id, kind="mcad.agent.v2.modify",
                idempotency_key=str(uuid4()), request_payload={"operation_context": context})
            change = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
                branch_id=branch.branch_id, expected_base_revision_id=branch.revision_id,
                created_by_principal_id=owner.principal_id, objective="reviewed work order",
                idempotency_key=str(uuid4()), candidate_manifest={}, source_workflow_run_id=run.workflow_id)
            return change.candidate_revision_id

    reviewed = await candidate({"work_order": order})
    continued = await candidate({"source_candidate_revision_id": str(reviewed)})
    assert (await checkpoint(owner, branch.branch_id, continued))["work_order"] == order
    assert (await document_snapshot(owner, branch.branch_id))["work_order"] is None


async def test_candidate_cas_rejects_old_generation_after_head_returns_to_same_revision():
    """Real database ABA regression at the final shared commit boundary."""
    owner, project, branch = await seed()

    async def candidate(label):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            return await create_candidate_change_set(
                conn, tenant_id=owner.tenant_id, project_id=project,
                branch_id=branch.branch_id, expected_base_revision_id=branch.revision_id,
                created_by_principal_id=owner.principal_id, objective=label,
                idempotency_key=str(uuid4()), candidate_manifest={"change": label})

    old = await candidate("waiting for review at generation zero")
    other = await candidate("concurrent candidate")
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await compare_and_swap_branch_head(
            conn, tenant_id=owner.tenant_id, project_id=project, branch_id=branch.branch_id,
            expected_head_revision_id=branch.revision_id, candidate_revision_id=other.candidate_revision_id)
        await conn.execute(text("UPDATE project_branches SET head_revision_id=:head WHERE id=:id"),
                           {"head": branch.revision_id, "id": branch.branch_id})
    snapshot = await document_snapshot(owner, branch.branch_id)
    assert snapshot["head_revision_id"] == str(branch.revision_id) and snapshot["state_version"] == 2
    from app.services.change_sets import accept_change_set, commit_change_set, ChangeSetStateConflict
    # Staleness must stop review before missing artifact evidence could mask it.
    with pytest.raises(ChangeSetStateConflict, match="stale"):
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                                change_set_id=old.change_set_id)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        # Persist an already-accepted review to test the commit boundary alone.
        await conn.execute(text("UPDATE change_sets SET status='accepted' WHERE id=:id"), {"id": old.change_set_id})
    with pytest.raises(ChangeSetStateConflict, match="stale"):
        await commit_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                                change_set_id=old.change_set_id)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert not await compare_and_swap_branch_head(
            conn, tenant_id=owner.tenant_id, project_id=project, branch_id=branch.branch_id,
            expected_head_revision_id=branch.revision_id, candidate_revision_id=old.candidate_revision_id)
    assert (await document_snapshot(owner, branch.branch_id))["state_version"] == 2

    fresh = await candidate("explicit new candidate at generation two")
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await compare_and_swap_branch_head(
            conn, tenant_id=owner.tenant_id, project_id=project, branch_id=branch.branch_id,
            expected_head_revision_id=branch.revision_id, candidate_revision_id=fresh.candidate_revision_id)
    assert (await document_snapshot(owner, branch.branch_id))["state_version"] == 3


async def test_merge_candidate_rejects_source_aba_at_review_and_commit():
    from app.services.change_sets import accept_change_set, ChangeSetStateConflict
    owner, project, target = await seed()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        source = await create_initial_branch(conn, tenant_id=owner.tenant_id, project_id=project,
            created_by_principal_id=owner.principal_id, branch_name="source", initial_manifest={})
        workflow = await create_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind="merge",
            idempotency_key=str(uuid4()), request_payload={"objective": "database merge boundary"})
        await conn.execute(text("""INSERT INTO document_merges(id,tenant_id,project_id,document_id,
            source_document_id,source_revision_id,source_state_version,target_revision_id,target_state_version,
            common_revision_id,mode,principal_id,idempotency_key,request_hash,proposal,workflow_run_id)
            VALUES(:id,:tenant,:project,:target,:source,:source_rev,0,:target_rev,0,:target_rev,
            'source_geometry',:principal,:key,:hash,'{}',:workflow)"""), {
                "id": uuid4(), "tenant": owner.tenant_id, "project": project,
                "target": target.branch_id, "source": source.branch_id, "source_rev": source.revision_id,
                "target_rev": target.revision_id, "principal": owner.principal_id,
                "key": str(uuid4()), "hash": "a" * 64, "workflow": workflow.workflow_id})
        merged = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=target.branch_id, expected_base_revision_id=target.revision_id,
            created_by_principal_id=owner.principal_id, objective="merge", idempotency_key=str(uuid4()),
            source_workflow_run_id=workflow.workflow_id, candidate_manifest={"merged": True})
        changed = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=source.branch_id, expected_base_revision_id=source.revision_id,
            created_by_principal_id=owner.principal_id, objective="source change", idempotency_key=str(uuid4()),
            candidate_manifest={"source": "changed"})
        assert await compare_and_swap_branch_head(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=source.branch_id, expected_head_revision_id=source.revision_id,
            candidate_revision_id=changed.candidate_revision_id)
        await conn.execute(text("UPDATE project_branches SET head_revision_id=:revision WHERE id=:id"),
                           {"revision": source.revision_id, "id": source.branch_id})
    with pytest.raises(ChangeSetStateConflict, match="stale merge source"):
        await accept_change_set(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                                change_set_id=merged.change_set_id)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert not await compare_and_swap_branch_head(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=target.branch_id, expected_head_revision_id=target.revision_id,
            candidate_revision_id=merged.candidate_revision_id)
    assert (await document_snapshot(owner, target.branch_id))["state_version"] == 0


async def test_candidate_generation_cannot_be_rewritten():
    owner, project, branch = await seed()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        candidate = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=branch.branch_id, expected_base_revision_id=branch.revision_id,
            created_by_principal_id=owner.principal_id, objective="immutable generation",
            idempotency_key=str(uuid4()), candidate_manifest={})
    with pytest.raises(Exception, match="generation is immutable"):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await conn.execute(text("UPDATE change_sets SET base_state_version=99 WHERE id=:id"),
                               {"id": candidate.change_set_id})


async def test_projection_upgrade_preserves_immutable_v1_v2_and_v3_caches():
    owner, project, branch = await seed()
    import json
    legacy = {"schema_version": "cad-semantic-state.v1", "features": [], "legacy_evidence": "retained"}
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("""INSERT INTO document_checkpoints(tenant_id,document_id,revision_id,projection)
            VALUES(:tenant,:doc,:rev,CAST(:projection AS jsonb))"""),
            {"tenant": owner.tenant_id, "doc": branch.branch_id, "rev": branch.revision_id, "projection": json.dumps(legacy)})
        await conn.execute(text("""INSERT INTO document_checkpoints(tenant_id,document_id,revision_id,projector_version,projection)
            VALUES(:tenant,:doc,:rev,2,CAST(:projection AS jsonb))"""),
            {"tenant": owner.tenant_id, "doc": branch.branch_id, "rev": branch.revision_id, "projection": json.dumps(legacy)})
        await conn.execute(text("""INSERT INTO document_checkpoints(tenant_id,document_id,revision_id,projector_version,projection)
            SELECT :tenant,:doc,:rev,version,CAST(:projection AS jsonb) FROM generate_series(3,6) AS version"""),
            {"tenant": owner.tenant_id, "doc": branch.branch_id, "rev": branch.revision_id, "projection": json.dumps(legacy)})
    snapshot = await document_snapshot(owner, branch.branch_id)
    assert snapshot["projector_version"] == 7 and snapshot["features"] == []
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        rows = (await conn.execute(text("SELECT projector_version,projection FROM document_checkpoints WHERE document_id=:doc ORDER BY projector_version"),
                                  {"doc": branch.branch_id})).mappings().all()
        assert [r["projector_version"] for r in rows] == [1, 2, 3, 4, 5, 6, 7]
        assert all(r["projection"] == legacy for r in rows[:-1])
    with pytest.raises(Exception, match="document evidence is immutable"):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await conn.execute(text("UPDATE document_checkpoints SET projection='{}'::jsonb WHERE document_id=:doc"), {"doc": branch.branch_id})


async def test_viewer_presence_comments_and_tenant_isolation():
    owner, project, branch = await seed()
    viewer = user_principal(f"viewer-{uuid4()}", tenant_id=owner.tenant_id)
    outsider = user_principal(f"outsider-{uuid4()}")
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await ensure_principal(conn, viewer)
        await conn.execute(text("INSERT INTO project_memberships(tenant_id, project_id, principal_id, role) VALUES(:t,:p,:u,'viewer')"),
            {"t": owner.tenant_id, "p": project, "u": viewer.principal_id})
    assert not (await document_snapshot(viewer, branch.branch_id))["can_edit"]
    with pytest.raises(KeyError):
        await document_snapshot(outsider, branch.branch_id)
    comment = dict(revision_id=branch.revision_id, body="Review note", feature_id=None, comment_id=uuid4())
    assert not (await add_comment(viewer, branch.branch_id, **comment))["replayed"]
    assert (await add_comment(viewer, branch.branch_id, **comment))["replayed"]
    client = uuid4()
    await touch_presence(viewer, branch.branch_id, client, None)
    with pytest.raises(PermissionError):
        await touch_presence(owner, branch.branch_id, client, None)
    collaboration = await collaboration_snapshot(owner, branch.branch_id)
    assert len(collaboration["comments"]) == 1 and len(collaboration["presence"]) == 1
    with pytest.raises(PermissionError):
        await enqueue(viewer, project, branch)
    # Admission and execution protect against different races.
    async def set_role(role):
        async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
            await conn.execute(text("UPDATE project_memberships SET role=:role WHERE project_id=:p AND principal_id=:u"),
                               {"p": project, "u": viewer.principal_id, "role": role})
    await set_role("editor")
    job = await enqueue(viewer, project, branch)
    await set_role("viewer")
    assert (await acquire_operation(viewer.tenant_id, viewer.principal_id, job.workflow_id))["error_code"] == "permission_denied"


async def test_real_cross_account_invitation_does_not_grant_tenant_ownership():
    owner, project, branch = await seed()
    guest = user_principal(f"guest-{uuid4()}")
    other = user_principal(f"other-{uuid4()}")
    with pytest.raises(PermissionError):
        await workspace_principal(guest, owner.tenant_id)
    invitation = await create_review_invite(owner, branch.branch_id)
    await accept_review_invite(guest, branch.branch_id, owner.tenant_id, invitation["token"])
    await accept_review_invite(guest, branch.branch_id, owner.tenant_id, invitation["token"])
    with pytest.raises(PermissionError):
        await accept_review_invite(other, branch.branch_id, owner.tenant_id, invitation["token"])
    invited = await workspace_principal(guest, owner.tenant_id)
    snapshot = await document_snapshot(invited, branch.branch_id)
    assert not snapshot["can_edit"] and not snapshot["can_share"]
    assert (await document_snapshot(owner, branch.branch_id))["can_share"]
    with pytest.raises(PermissionError):
        await create_review_invite(invited, branch.branch_id)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text("SELECT role FROM tenant_memberships WHERE principal_id=:id"), {"id": invited.principal_id}) == "member"
        stored = await conn.scalar(text("SELECT token_hash FROM document_review_invites WHERE document_id=:doc"), {"doc": branch.branch_id})
        assert stored != invitation["token"]
        await conn.execute(text("DELETE FROM tenant_memberships WHERE tenant_id=:t AND principal_id=:p"),
            {"t": owner.tenant_id, "p": invited.principal_id})
    # Includes callers holding the previously authorized context, such as an
    # already-open stream. Project membership alone cannot retain access.
    with pytest.raises(PermissionError):
        await document_events(invited, branch.branch_id, 0)
    with pytest.raises(PermissionError):
        await accept_review_invite(guest, branch.branch_id, owner.tenant_id, invitation["token"])


async def test_queued_operation_cannot_run_after_workspace_membership_is_revoked():
    owner, project, branch = await seed()
    queued = await enqueue(owner, project, branch)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("DELETE FROM tenant_memberships WHERE tenant_id=:t AND principal_id=:p"),
            {"t": owner.tenant_id, "p": owner.principal_id})
    result = await acquire_operation(owner.tenant_id, owner.principal_id, queued.workflow_id)
    assert result == {"status": "rejected", "error_code": "permission_denied"}


async def test_late_cancelled_attempt_cannot_cancel_its_replacement_step():
    from app.services.run_state import create_step, create_attempt
    from app.execution.contracts import ExecutionStatus
    from app.workflows.activities import _mark_execution_failure

    owner, project, branch = await seed()
    run = await enqueue(owner, project, branch)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        step = await create_step(conn, tenant_id=owner.tenant_id, workflow_id=run.workflow_id,
            step_key="model", step_index=0, kind="agent_model")
        first = await create_attempt(conn, tenant_id=owner.tenant_id, workflow_id=run.workflow_id,
            step_id=step.step_id, idempotency_key=f"old-{run.workflow_id}", execution_payload={"attempt": 1})
        # Real persisted boundary after the retry fenced the older worker.
        await conn.execute(text("UPDATE execution_attempts SET status='failed', error_code='superseded_by_temporal_retry' WHERE id=:id"), {"id": first.attempt_id})
        second = await create_attempt(conn, tenant_id=owner.tenant_id, workflow_id=run.workflow_id,
            step_id=step.step_id, idempotency_key=f"new-{run.workflow_id}", execution_payload={"attempt": 2})
        await conn.execute(text("UPDATE step_runs SET status='running' WHERE id=:id"), {"id": step.step_id})
        await conn.execute(text("UPDATE execution_attempts SET status='running' WHERE id=:id"), {"id": second.attempt_id})
    await _mark_execution_failure({"tenant_id": str(owner.tenant_id), "principal_id": str(owner.principal_id)},
        attempt_id=first.attempt_id, step_id=step.step_id, status=ExecutionStatus.CANCELLED,
        error_code="late_cancellation", error_message="Expired worker noticed cancellation")
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text("SELECT status FROM step_runs WHERE id=:id"), {"id": step.step_id}) == "running"
        assert await conn.scalar(text("SELECT status FROM execution_attempts WHERE id=:id"), {"id": second.attempt_id}) == "running"


async def test_editor_invite_grants_project_edit_only_and_replay_cannot_restore_downgraded_role():
    from app.domain.projects import Permission
    from app.services.cloud_documents import authorized_document
    owner, project, branch = await seed()
    guest = user_principal(f'editor-{uuid4()}')
    invitation = await create_review_invite(owner, branch.branch_id, role='editor')
    assert (await accept_review_invite(guest, branch.branch_id, owner.tenant_id, invitation['token']))['role']=='editor'
    member = await workspace_principal(guest, owner.tenant_id)
    snapshot = await document_snapshot(member, branch.branch_id)
    assert snapshot['can_edit'] and not snapshot['can_share'] and not snapshot['can_commit']
    with pytest.raises(PermissionError):
        await create_review_invite(member, branch.branch_id, role='editor')
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        assert await conn.scalar(text('SELECT role FROM tenant_memberships WHERE principal_id=:id'), {'id':member.principal_id})=='member'
    await change_project_member(owner,branch.branch_id,member.principal_id,expected_role='editor',role='viewer')
    assert next(m for m in await project_members(owner,branch.branch_id) if m['principal_id']==member.principal_id)['role']=='viewer'
    with pytest.raises(DocumentConflict):
        await change_project_member(owner,branch.branch_id,member.principal_id,expected_role='editor',role='viewer')
    replay = await accept_review_invite(guest, branch.branch_id, owner.tenant_id, invitation['token'])
    assert replay['role']=='viewer'
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        with pytest.raises(PermissionError):
            await authorized_document(conn, member, branch.branch_id, Permission.MODIFY_DESIGN)
    await change_project_member(owner,branch.branch_id,member.principal_id,expected_role='viewer')
    with pytest.raises(PermissionError):
        await document_snapshot(member,branch.branch_id)
    with pytest.raises(PermissionError):
        await accept_review_invite(guest,branch.branch_id,owner.tenant_id,invitation['token'])


async def deferred_generation(owner, project, branch):
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        run = await create_workflow(conn, tenant_id=owner.tenant_id, project_id=project,
            requested_by_principal_id=owner.principal_id, kind="mcad.agent.v2.generate",
            idempotency_key=str(uuid4()), defer_generation=True, request_payload={
                "operation": "generate", "branch_id": str(branch.branch_id),
                "expected_base_revision_id": str(branch.revision_id),
                "expected_state_version": 0, "objective": "设计两层建筑平面图"})
        assert not await conn.scalar(text("SELECT 1 FROM cad_operations WHERE id=:id"), {"id": run.workflow_id})
        return run.workflow_id


async def test_planning_releases_document_and_ready_replay_enqueues_exactly_once(monkeypatch):
    from app.services import cloud_documents

    owner, project, branch = await seed()
    args = (owner.tenant_id, owner.principal_id)
    waiting = await deferred_generation(owner, project, branch)
    other = await enqueue(owner, project, branch)
    assert await acquire_operation(*args, other.workflow_id) == {"status": "acquired"}
    async with tenant_transaction(*args) as conn:
        await conn.execute(text("UPDATE workflow_runs SET status='failed' WHERE id=:id"), {"id":other.workflow_id})

    enqueue_once = cloud_documents.enqueue_operation

    async def lost_transaction(*args, **kwargs):
        await enqueue_once(*args, **kwargs)
        raise RuntimeError("lost connection before commit")

    with monkeypatch.context() as patch:
        patch.setattr(cloud_documents, "enqueue_operation", lost_transaction)
        with pytest.raises(RuntimeError, match="before commit"):
            await acquire_operation(*args, waiting, ready_version=0)
    async with tenant_transaction(*args) as conn:
        assert not await conn.scalar(text("SELECT 1 FROM cad_operations WHERE id=:id"), {"id":waiting})
    receipts = await asyncio.gather(*(acquire_operation(*args, waiting, ready_version=0) for _ in range(2)))
    assert receipts == [{"status":"acquired"}] * 2
    async with tenant_transaction(*args) as conn:
        assert await conn.scalar(text("""SELECT count(*) FROM cad_operations o JOIN workflow_runs w USING(id)
            WHERE id=:id AND o.status='running' AND o.request_hash=w.request_payload_hash"""), {"id":waiting}) == 1


async def test_deferred_generation_rechecks_cancel_version_and_permission_before_insertion():
    from app.services.cloud_documents import finish_operation
    from app.services.run_state import request_workflow_cancellation

    owner, project, branch = await seed()
    args = (owner.tenant_id, owner.principal_id)
    cancelled, stale, revoked = [await deferred_generation(owner, project, branch) for _ in range(3)]
    async with tenant_transaction(*args) as conn:
        await request_workflow_cancellation(conn, cancelled)
        await conn.execute(text("UPDATE cloud_documents SET state_version=state_version+1 WHERE id=:id"),
                           {"id":branch.branch_id})
    assert (await acquire_operation(*args, cancelled, ready_version=0))["error_code"] == "document_operation_terminal"
    for version in (0,1):
        assert (await acquire_operation(*args, stale, ready_version=version))["error_code"] == "document_state_stale"
    for task in (cancelled,stale):
        assert await finish_operation(*args, task, allow_unqueued=True) == {"status":"unqueued"}
    async with tenant_transaction(*args) as conn:
        await conn.execute(text("DELETE FROM tenant_memberships WHERE tenant_id=:t AND principal_id=:p"),
                           {"t":owner.tenant_id, "p":owner.principal_id})
    assert (await acquire_operation(*args, revoked, ready_version=0))["error_code"] == "permission_denied"
    assert await finish_operation(*args, revoked, allow_unqueued=True) == {"status":"unqueued"}


async def test_deleted_project_revokes_document_snapshot_and_writes():
    from app.storage.postgres_history import get_model_snapshot
    owner, project, branch = await seed()
    assert await document_snapshot(owner, branch.branch_id)
    assert await get_model_snapshot(str(branch.revision_id), context=owner)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("UPDATE projects SET status='deleted' WHERE id=:id"), {"id": project})
    with pytest.raises((PermissionError, KeyError)):
        await document_snapshot(owner, branch.branch_id)
    assert not await get_model_snapshot(str(branch.revision_id), context=owner)
    with pytest.raises((PermissionError, KeyError)):
        await enqueue(owner, project, branch)


async def test_source_less_review_cannot_be_stranded_and_can_keep_note():
    from app.services.change_sets import request_change_set_modification
    owner, project, branch = await seed()
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        change = await create_candidate_change_set(conn, tenant_id=owner.tenant_id, project_id=project,
            branch_id=branch.branch_id, expected_base_revision_id=branch.revision_id,
            created_by_principal_id=owner.principal_id, objective="review",
            idempotency_key=str(uuid4()), candidate_manifest={})
    args = dict(tenant_id=owner.tenant_id, reviewer_principal_id=owner.principal_id,
                change_set_id=change.change_set_id, review_note="keep the previous drawing")
    with pytest.raises(ValueError, match="可编辑来源"):
        await request_change_set_modification(**args)
    result = await request_change_set_modification(**args, note_only=True)
    assert result.status == "pending_review"
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        row = (await conn.execute(text("SELECT status, review_note FROM change_sets WHERE id=:id"),
                                  {"id": change.change_set_id})).one()
        assert tuple(row) == ("pending_review", args["review_note"])
    manual = await request_change_set_modification(**args, require_continuation=False)
    assert manual.status == "changes_requested"
    with pytest.raises(ValueError, match="可编辑来源"):
        await request_change_set_modification(**args, require_continuation=True)


async def test_scene_lookup_needs_matching_revision_project_and_actual_digest():
    import json
    from app.services.document_geometry import scene_mesh_artifact
    owner, project, branch = await seed()
    blob, digest = uuid4(), "a" * 64
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("""INSERT INTO document_geometry_blobs
            (id,tenant_id,project_id,geometry_sha256,runtime_digest,lod,sha256,size_bytes,object_key,metadata)
            VALUES(:id,:t,:p,:sha,'test','fine',:sha,120,'assembly/a','{}')"""),
            {"id":blob, "t":owner.tenant_id, "p":project, "sha":digest})
        scene = {"definitions":{"a":{"lods":{"fine":{"blob_id":str(blob),"sha256":digest},
            "coarse":{"blob_id":str(blob),"sha256":"b"*64}}}}}
        await conn.execute(text("""INSERT INTO document_scenes(tenant_id,document_id,revision_id,runtime_digest,projection)
            VALUES(:t,:d,:r,'test',CAST(:s AS jsonb))"""),
            {"t":owner.tenant_id,"d":branch.branch_id,"r":branch.revision_id,"s":json.dumps(scene)})
    assert (await scene_mesh_artifact(owner, branch.branch_id, branch.revision_id, digest))["size_bytes"] == 120
    for revision, sha in [(branch.revision_id, "b"*64), (uuid4(), digest)]:
        with pytest.raises(KeyError):
            await scene_mesh_artifact(owner, branch.branch_id, revision, sha)


async def test_idle_polls_recheck_access_after_removal():
    from app.services.event_relay import read_task_events
    from app.services.durable_submission import _workflow_projection
    owner, project, branch = await seed()
    run = await enqueue(owner, project, branch)
    first = await read_task_events(owner, run.workflow_id, after_sequence=0, limit=100)
    assert first["events"] and not first["has_more"]
    async def poll():
        return await read_task_events(owner, run.workflow_id, after_sequence=first["next_cursor"], limit=100)
    current = await poll()
    assert not current["events"] and not current["has_more"] and current["earliest_sequence"] == first["earliest_sequence"]
    assert "artifacts" not in await _workflow_projection(owner,run.workflow_id,poll=True)
    async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
        await conn.execute(text("UPDATE projects SET status='deleted' WHERE id=:id"),{"id":project})
    with pytest.raises(PermissionError):
        await poll()
    with pytest.raises(PermissionError):
        await _workflow_projection(owner,run.workflow_id,poll=True)
