"""Only requested suites join a module's database and event loop lifecycle."""
import os

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.db import close_database, get_database_engine
from app.execution.composition import get_execution_backend
from app.object_store import delete_object, reset_object_store_client
from app.temporal_client import reset_temporal_client


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def database_engine_lifecycle(migrated_database):
    yield
    await close_database()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def external_lifecycle(migrated_database):
    yield
    await close_database()
    reset_temporal_client()
    reset_object_store_client()
    get_execution_backend.cache_clear()


@pytest_asyncio.fixture(loop_scope="module")
async def clean_external_control_plane(external_lifecycle):
    if not (
        os.environ.get("CAD_AGENT_TEST_DATABASE_URL")
        and os.environ.get("CAD_AGENT_TEST_OBJECT_STORE") == "1"
        and os.environ.get("CAD_AGENT_TEST_TEMPORAL") == "1"
        and os.environ.get("TEMPORAL_TARGET")
    ):
        pytest.skip("real PostgreSQL, MinIO, Temporal, and Podman are required")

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
        for key in object_keys:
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

    await clean()
    try:
        yield
    finally:
        await clean()
