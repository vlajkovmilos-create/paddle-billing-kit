from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from paddle_billing_kit import metadata

from .conftest import run_alembic


async def test_migration_matches_models(engine):
    def _diff(sync_connection):
        ctx = MigrationContext.configure(sync_connection, opts={"compare_server_default": False})
        return compare_metadata(ctx, metadata)

    async with engine.connect() as conn:
        diff = await conn.run_sync(_diff)
    assert diff == []


async def test_downgrade_and_upgrade_roundtrip(engine):
    def _tables(sync_connection):
        return set(inspect(sync_connection).get_table_names())

    await run_alembic(engine, "downgrade", "paddle_billing@base")
    async with engine.connect() as conn:
        assert not {"subscriptions", "paddle_events"} & await conn.run_sync(_tables)

    await run_alembic(engine, "upgrade", "heads")
    async with engine.connect() as conn:
        assert {"subscriptions", "paddle_events"} <= await conn.run_sync(_tables)
