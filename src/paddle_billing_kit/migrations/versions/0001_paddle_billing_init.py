"""paddle_billing_kit: subscriptions and paddle_events

Revision ID: pbk_0001
Revises:
Create Date: 2026-12-14

Lives on its own Alembic branch ("paddle_billing"). Host apps add
``paddle_billing_kit:migrations/versions`` to ``version_locations`` and run
``alembic upgrade heads``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "pbk_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = ("paddle_billing",)
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "subscriptions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("paddle_customer_id", sa.String(64), nullable=False),
        sa.Column("paddle_subscription_id", sa.String(64), nullable=False),
        sa.Column("price_id", sa.String(64), nullable=True),
        sa.Column("plan", sa.String(32), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scheduled_change", postgresql.JSONB(), nullable=True),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_subscriptions"),
        sa.UniqueConstraint("paddle_subscription_id", name="uq_subscriptions_paddle_subscription_id"),
    )
    op.create_index("ix_subscriptions_user_id", "subscriptions", ["user_id"])
    op.create_index("ix_subscriptions_paddle_customer_id", "subscriptions", ["paddle_customer_id"])

    op.create_table(
        "paddle_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("event_id", sa.String(64), nullable=False),
        sa.Column("type", sa.String(64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("processed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_paddle_events"),
        sa.UniqueConstraint("event_id", name="uq_paddle_events_event_id"),
    )
    op.create_index("ix_paddle_events_type", "paddle_events", ["type"])


def downgrade() -> None:
    op.drop_index("ix_paddle_events_type", table_name="paddle_events")
    op.drop_table("paddle_events")
    op.drop_index("ix_subscriptions_paddle_customer_id", table_name="subscriptions")
    op.drop_index("ix_subscriptions_user_id", table_name="subscriptions")
    op.drop_table("subscriptions")
