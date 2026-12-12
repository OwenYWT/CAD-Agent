"""Retain retired CAD integration data outside the application schema."""
from alembic import op

revision = "0034_archive_cad_integrations"
down_revision = "0033_tenant_billing_foundation"
branch_labels = None
depends_on = None

_TABLES = (
    "connector_links", "connector_tokens", "connector_oauth_states",
    "connector_records", "connector_audit_records", "connector_artifacts",
    "capability_artifacts",
)


def upgrade() -> None:
    op.execute("CREATE SCHEMA cad_plugin_archive")
    op.execute("REVOKE ALL ON SCHEMA cad_plugin_archive FROM PUBLIC")
    for table in _TABLES:
        op.execute(f"ALTER TABLE public.{table} SET SCHEMA cad_plugin_archive")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE cad_plugin_archive.{table} SET SCHEMA public")
    op.execute("DROP SCHEMA cad_plugin_archive")
