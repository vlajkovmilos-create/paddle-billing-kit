"""Command line entry point, e.g. for a daily cron job:

    DATABASE_URL=... PADDLE_...=... paddle-billing-kit reconcile
"""

import argparse
import asyncio
import dataclasses
import importlib.util
import json
import logging
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from paddle_billing_kit.config import PaddleSettings, to_asyncpg_url
from paddle_billing_kit.service import PaddleBilling


def _has_asyncpg() -> bool:
    return importlib.util.find_spec("asyncpg") is not None


async def _reconcile(database_url: str) -> int:
    # Use whichever driver the host app installed; asyncpg wins if both are present.
    if _has_asyncpg():
        engine = create_async_engine(to_asyncpg_url(database_url))
        factory, dispose = async_sessionmaker(engine), engine.dispose
    else:
        url = make_url(database_url)
        if url.drivername in ("postgres", "postgresql"):
            # Be explicit: SQLAlchemy 2.1 changed the default driver to psycopg 3.
            url = url.set(drivername="postgresql+psycopg2")
        sync_engine = create_engine(url)
        factory = sessionmaker(sync_engine)

        async def dispose() -> None:
            sync_engine.dispose()

    try:
        billing = PaddleBilling(settings=PaddleSettings(), session_factory=factory)
        report = await billing.reconcile_all()
    finally:
        await dispose()
    print(json.dumps(dataclasses.asdict(report), indent=2))
    return 1 if report.errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="paddle-billing-kit")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("reconcile", help="sync all subscriptions from Paddle into the database")
    rec.add_argument("--database-url", default=os.getenv("DATABASE_URL"), help="defaults to $DATABASE_URL")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.database_url:
        parser.error("--database-url or DATABASE_URL is required")
    return asyncio.run(_reconcile(args.database_url))


if __name__ == "__main__":
    sys.exit(main())
