"""Durable cancellation signals and indexed membership for immutable CAD scenes."""
from alembic import op

revision = "0035_review_reliability"
down_revision = "0034_archive_cad_integrations"
branch_labels = None
depends_on = None


def upgrade():
    # An incomplete backfill must abort migration instead of hiding other tenants' rows.
    op.execute("SET LOCAL row_security = off")
    op.execute("""CREATE TABLE workflow_cancel_signals (
        workflow_id uuid PRIMARY KEY, tenant_id uuid NOT NULL, temporal_id text NOT NULL,
        task_queue text NOT NULL, reason text NOT NULL, attempts integer NOT NULL DEFAULT 0,
        lease_token uuid, next_attempt_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
        resolved_at timestamptz, last_error_code text,
        FOREIGN KEY(tenant_id,workflow_id) REFERENCES workflow_runs(tenant_id,id)
    )""")
    op.execute("""CREATE INDEX workflow_cancel_due ON workflow_cancel_signals(task_queue,next_attempt_at)
        WHERE resolved_at IS NULL""")
    op.execute("""INSERT INTO workflow_cancel_signals(workflow_id,tenant_id,temporal_id,task_queue,reason)
        SELECT d.workflow_id,d.tenant_id,d.temporal_id,d.task_queue,'恢复已登记的取消请求'
        FROM workflow_dispatches d JOIN workflow_runs w ON w.id=d.workflow_id AND w.tenant_id=d.tenant_id
        WHERE w.status='cancelling' AND w.cancellation_requested_at IS NOT NULL""")
    op.execute("""CREATE FUNCTION resolve_terminal_cancellation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE workflow_cancel_signals SET resolved_at=CURRENT_TIMESTAMP, lease_token=NULL
                WHERE workflow_id=NEW.id AND tenant_id=NEW.tenant_id AND resolved_at IS NULL;
            RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER resolve_terminal_cancellation AFTER UPDATE OF status ON workflow_runs
        FOR EACH ROW WHEN (NEW.cancellation_requested_at IS NOT NULL AND
            NEW.status IN ('succeeded','failed','cancelled','timed_out'))
        EXECUTE FUNCTION resolve_terminal_cancellation()""")

    op.execute("""CREATE TABLE document_scene_meshes (
        tenant_id uuid NOT NULL, document_id uuid NOT NULL, revision_id uuid NOT NULL,
        runtime_digest text NOT NULL, scene_schema text NOT NULL, sha256 text NOT NULL, blob_id uuid NOT NULL,
        PRIMARY KEY(document_id,revision_id,sha256,runtime_digest,scene_schema,blob_id),
        FOREIGN KEY(document_id,revision_id,runtime_digest,scene_schema)
            REFERENCES document_scenes(document_id,revision_id,runtime_digest,scene_schema) ON DELETE CASCADE
    )""")
    # A database trigger also covers writers from the previous release during rolling upgrades.
    op.execute("LOCK TABLE document_scenes IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""CREATE FUNCTION index_scene_meshes() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO document_scene_meshes
                SELECT DISTINCT NEW.tenant_id, NEW.document_id, NEW.revision_id, NEW.runtime_digest,
                       NEW.scene_schema, lod->>'sha256', (lod->>'blob_id')::uuid
                FROM jsonb_path_query(NEW.projection,'$.definitions.*.lods.*') AS lod;
            RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER index_scene_meshes AFTER INSERT ON document_scenes
        FOR EACH ROW EXECUTE FUNCTION index_scene_meshes()""")
    op.execute("""INSERT INTO document_scene_meshes
        SELECT DISTINCT tenant_id, document_id, revision_id, runtime_digest, scene_schema,
                        lod->>'sha256', (lod->>'blob_id')::uuid
        FROM document_scenes CROSS JOIN LATERAL jsonb_path_query(projection,'$.definitions.*.lods.*') AS lod""")
    for table in ("document_scene_meshes", "workflow_cancel_signals"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY {table}_tenant ON {table}
            TO cad_agent_runtime,cad_agent_worker,cad_agent_migrator
            USING (tenant_id=nullif(current_setting('app.tenant_id',true),'')::uuid)
            WITH CHECK (tenant_id=nullif(current_setting('app.tenant_id',true),'')::uuid)""")
        op.execute(f"GRANT SELECT,INSERT ON {table} TO cad_agent_runtime,cad_agent_worker,cad_agent_migrator")
    op.execute("""CREATE POLICY workflow_cancel_background ON workflow_cancel_signals
        TO cad_agent_dispatcher USING (true)""")
    op.execute("GRANT SELECT ON workflow_cancel_signals TO cad_agent_dispatcher")
    op.execute("""GRANT UPDATE(attempts, lease_token, next_attempt_at, resolved_at, last_error_code)
        ON workflow_cancel_signals TO cad_agent_dispatcher,cad_agent_runtime,cad_agent_worker,cad_agent_migrator""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM workflow_cancel_signals WHERE resolved_at IS NULL)
        THEN RAISE EXCEPTION 'Resolve pending cancellation signals before downgrade'; END IF; END $$""")
    op.execute("DROP TRIGGER index_scene_meshes ON document_scenes")
    op.execute("DROP FUNCTION index_scene_meshes()")
    op.execute("DROP TABLE document_scene_meshes")
    op.execute("DROP TRIGGER resolve_terminal_cancellation ON workflow_runs")
    op.execute("DROP FUNCTION resolve_terminal_cancellation()")
    op.execute("DROP TABLE workflow_cancel_signals")
