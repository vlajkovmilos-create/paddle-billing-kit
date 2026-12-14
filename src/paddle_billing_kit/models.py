from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Identity, MetaData, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Own MetaData so host apps can pass it to Alembic alongside theirs:
#   target_metadata = [app_metadata, paddle_billing_kit.metadata]
metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)


class Base(DeclarativeBase):
    metadata = metadata


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # String so the package works with int, UUID or string user ids in host apps.
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    paddle_customer_id: Mapped[str] = mapped_column(String(64), index=True)
    paddle_subscription_id: Mapped[str] = mapped_column(String(64), unique=True)
    price_id: Mapped[str | None] = mapped_column(String(64))
    # None when price_id is not in PADDLE_PRICE_PLANS (grants no access).
    plan: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Raw Paddle scheduled_change object, e.g. {"action": "cancel", "effective_at": "...", "resume_at": null}
    scheduled_change: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Paddle timestamp of the last state applied; protects against out-of-order webhooks.
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"Subscription(user_id={self.user_id!r}, paddle_subscription_id={self.paddle_subscription_id!r}, "
            f"plan={self.plan!r}, status={self.status!r})"
        )


class PaddleEvent(Base):
    __tablename__ = "paddle_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    processed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last processing error, kept for debugging; cleared on success.
    error: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)

    def __repr__(self) -> str:
        return f"PaddleEvent(event_id={self.event_id!r}, type={self.type!r}, processed={self.processed!r})"
