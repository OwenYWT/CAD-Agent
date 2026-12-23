"""Opt-in fixtures for suites using the shared PostgreSQL control plane."""
import os
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.config import settings
from app.db import close_database, get_database_engine


@pytest.fixture(scope="module")
def migrated_database():
    url = os.environ.get("CAD_AGENT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CAD_AGENT_TEST_DATABASE_URL is required")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "database_url", url)
        # env.py prioritizes this variable over sqlalchemy.url.
        patch.setenv("DATABASE_MIGRATION_URL", url)
        config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        command.upgrade(config, "head")
        yield


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def database_engine_lifecycle(migrated_database):
    yield
    await close_database()


@pytest_asyncio.fixture(loop_scope="module")
async def clean_artifact_control_plane(database_engine_lifecycle):
    if os.environ.get("CAD_AGENT_TEST_OBJECT_STORE") != "1":
        pytest.skip("real PostgreSQL and MinIO test configuration is required")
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
