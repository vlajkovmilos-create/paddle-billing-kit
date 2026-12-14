"""SQL operations. All functions run inside the caller's transaction."""

from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from paddle_billing_kit.models import PaddleEvent, Subscription


async def record_event(
    session: AsyncSession, event_id: str, event_type: str, occurred_at: datetime, payload: dict[str, Any]
) -> None:
    """Insert the event once; duplicates are silently ignored."""
    stmt = (
        insert(PaddleEvent)
        .values(event_id=event_id, type=event_type, occurred_at=occurred_at, payload=payload)
        .on_conflict_do_nothing(index_elements=[PaddleEvent.event_id])
    )
    await session.execute(stmt)


async def lock_event(session: AsyncSession, event_id: str) -> PaddleEvent | None:
    """Row lock serializes concurrent deliveries of the same event."""
    stmt = select(PaddleEvent).where(PaddleEvent.event_id == event_id).with_for_update()
    return await session.scalar(stmt)


async def get_subscription(session: AsyncSession, paddle_subscription_id: str) -> Subscription | None:
    stmt = select(Subscription).where(Subscription.paddle_subscription_id == paddle_subscription_id)
    return await session.scalar(stmt)


async def get_user_id_for_subscription(session: AsyncSession, paddle_subscription_id: str) -> str | None:
    stmt = select(Subscription.user_id).where(Subscription.paddle_subscription_id == paddle_subscription_id)
    return await session.scalar(stmt)


async def list_user_subscriptions(session: AsyncSession, user_id: str) -> list[Subscription]:
    stmt = (
        select(Subscription)
        .where(Subscription.user_id == user_id)
        .order_by(Subscription.updated_at.desc(), Subscription.id.desc())
    )
    return list(await session.scalars(stmt))


async def upsert_subscription(
    session: AsyncSession,
    *,
    user_id: str,
    paddle_customer_id: str,
    paddle_subscription_id: str,
    price_id: str | None,
    plan: str | None,
    status: str,
    current_period_end: datetime | None,
    scheduled_change: dict[str, Any] | None,
    state_at: datetime | None,
) -> Subscription | None:
    """Insert or update a subscription atomically.

    The update only happens when ``state_at`` is not older than the stored
    ``last_event_at``, so out-of-order webhooks cannot roll state back.
    Returns None when the incoming state was stale. ``user_id`` is never
    changed on update.
    """
    stmt = insert(Subscription).values(
        user_id=user_id,
        paddle_customer_id=paddle_customer_id,
        paddle_subscription_id=paddle_subscription_id,
        price_id=price_id,
        plan=plan,
        status=status,
        current_period_end=current_period_end,
        scheduled_change=scheduled_change,
        last_event_at=state_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Subscription.paddle_subscription_id],
        set_={
            "paddle_customer_id": stmt.excluded.paddle_customer_id,
            "price_id": stmt.excluded.price_id,
            "plan": stmt.excluded.plan,
            "status": stmt.excluded.status,
            "current_period_end": stmt.excluded.current_period_end,
            "scheduled_change": stmt.excluded.scheduled_change,
            "last_event_at": func.coalesce(stmt.excluded.last_event_at, Subscription.last_event_at),
            "updated_at": func.now(),
        },
        where=or_(
            Subscription.last_event_at.is_(None),
            stmt.excluded.last_event_at.is_(None),
            Subscription.last_event_at <= stmt.excluded.last_event_at,
        ),
    ).returning(Subscription)
    result = await session.scalars(stmt, execution_options={"populate_existing": True})
    return result.one_or_none()


async def list_subscription_ids(session: AsyncSession) -> list[str]:
    return list(await session.scalars(select(Subscription.paddle_subscription_id)))
