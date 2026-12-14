"""Run sync ORM code against either an async or a sync session factory.

All database logic in this package is written once, against ``Session``.
Async apps pass an ``async_sessionmaker`` and the code runs via
``AsyncSession.run_sync``; sync apps pass a ``sessionmaker`` and the code runs
in Starlette's threadpool, so the event loop is never blocked.
"""

from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

T = TypeVar("T")

SessionFactory = async_sessionmaker | sessionmaker


def _finish(session: Session) -> None:
    # Detach everything before commit so returned rows stay readable afterwards
    # (no expire-on-commit, no lazy loads on a closed session). Flush first so
    # pending changes on those objects are not lost.
    session.flush()
    session.expunge_all()


class TransactionRunner:
    def __init__(self, factory: SessionFactory) -> None:
        if not isinstance(factory, async_sessionmaker | sessionmaker):
            raise TypeError("session_factory must be a sqlalchemy sessionmaker or async_sessionmaker")
        self._factory = factory
        self.is_async = isinstance(factory, async_sessionmaker)

    async def __call__(self, fn: Callable[[Session], T]) -> T:
        """Run ``fn(session)`` in its own transaction; commit on success, roll back on error."""
        if self.is_async:
            async with self._factory() as session, session.begin():
                return await session.run_sync(self._wrap(fn))
        return await run_in_threadpool(self._run_sync, fn)

    def _run_sync(self, fn: Callable[[Session], T]) -> T:
        with self._factory() as session, session.begin():
            return self._wrap(fn)(session)

    @staticmethod
    def _wrap(fn: Callable[[Session], T]) -> Callable[[Session], T]:
        def run(session: Session) -> T:
            result = fn(session)
            _finish(session)
            return result

        return run
