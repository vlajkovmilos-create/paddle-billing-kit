"""Command line entry point, e.g. for a daily cron job:

    DATABASE_URL=... PADDLE_...=... paddle-billing-kit reconcile
"""

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import sys

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from paddle_billing_kit.config import PaddleSettings, to_asyncpg_url
from paddle_billing_kit.service import PaddleBilling


async def _reconcile(database_url: str) -> int:
    engine = create_async_engine(to_asyncpg_url(database_url))
    try:
        billing = PaddleBilling(settings=PaddleSettings(), session_factory=async_sessionmaker(engine))
        report = await billing.reconcile_all()
    finally:
        await engine.dispose()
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
