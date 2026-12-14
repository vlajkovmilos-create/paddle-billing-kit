import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from paddle_billing_kit import MIGRATIONS_LOCATION, PaddleSettings
from paddle_billing_kit.db import TransactionRunner

ALEMBIC_ENV_DIR = Path(__file__).parent / "alembic_env"

WEBHOOK_SECRET = "pdl_ntfset_test_secret"


def make_settings(**overrides) -> PaddleSettings:
    values = dict(
        env="sandbox",
        api_key="pdl_sdbx_apikey_test",
        client_token="test_client_token",
        webhook_secret=WEBHOOK_SECRET,
        price_plans={"pri_basic_m": "basic", "pri_basic_y": "basic", "pri_pro_m": "pro"},
        plan_order=["free", "basic", "pro"],
    )
    values.update(overrides)
    return PaddleSettings(**values)


@pytest.fixture
def settings() -> PaddleSettings:
    return make_settings()


def alembic_config(sync_connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_ENV_DIR))
    cfg.set_main_option("version_locations", MIGRATIONS_LOCATION)
    cfg.set_main_option("path_separator", "space")
    cfg.attributes["connection"] = sync_connection
    return cfg


async def run_alembic(engine: AsyncEngine, action: str, target: str) -> None:
    def _run(sync_connection) -> None:
        getattr(command, action)(alembic_config(sync_connection), target)

    async with engine.begin() as conn:
        await conn.run_sync(_run)


@pytest.fixture(scope="session")
def database_url(tmp_path_factory):
    """TEST_DATABASE_URL (e.g. a throwaway Neon branch) or an embedded Postgres via pgserver.

    WARNING: the suite drops and truncates the package tables in that database.
    """
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        yield url
        return
    pgserver = pytest.importorskip("pgserver", reason="set TEST_DATABASE_URL or install pgserver")
    server = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
    yield server.get_uri().replace("postgresql://", "postgresql+asyncpg://", 1)
    server.cleanup()


@pytest.fixture(scope="session")
async def engine(database_url):
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS subscriptions, paddle_events, alembic_version"))
    await run_alembic(engine, "upgrade", "heads")
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
def sync_engine(database_url, engine):
    url = make_url(database_url)
    query = dict(url.query)
    if "ssl" in query:
        query["sslmode"] = query.pop("ssl")
    sync_engine = create_engine(url.set(drivername="postgresql+psycopg2", query=query))
    yield sync_engine
    sync_engine.dispose()


@pytest.fixture(params=["async", "sync"])
async def session_factory(request, engine, sync_engine):
    """Every DB test runs against both supported factory types."""
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE subscriptions, paddle_events RESTART IDENTITY"))
    if request.param == "async":
        return async_sessionmaker(engine)
    return sessionmaker(sync_engine)


async def db_scalar(session_factory, stmt):
    """Read one value regardless of the factory type."""
    return await TransactionRunner(session_factory)(lambda session: session.scalar(stmt))


@pytest.fixture
def billing(settings, session_factory):
    from paddle_billing_kit import PaddleBilling

    return PaddleBilling(settings=settings, session_factory=session_factory)


@pytest.fixture
async def client(billing):
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(billing.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def seed(settings, session_factory):
    """Store a subscription as if it came from a webhook: await seed(status="active", ...)."""
    from paddle_billing_kit.handlers import SubscriptionSnapshot, apply_snapshot

    from .factories import subscription_data

    async def _seed(**kwargs):
        snapshot = SubscriptionSnapshot.from_payload(subscription_data(**kwargs))
        return await TransactionRunner(session_factory)(lambda session: apply_snapshot(session, settings, snapshot))

    return _seed
