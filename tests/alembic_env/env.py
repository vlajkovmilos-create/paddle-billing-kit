"""Minimal Alembic env used by the test suite.

Tests pass an open sync connection via ``config.attributes["connection"]``
(obtained from ``AsyncConnection.run_sync``), the same pattern host apps use
with async engines.
"""

from alembic import context

from paddle_billing_kit import metadata

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=metadata)

with context.begin_transaction():
    context.run_migrations()
