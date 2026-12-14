"""Parsing of Paddle payloads and the per-event state transitions."""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from paddle_billing.Entities.Subscription import Subscription as SdkSubscription
from sqlalchemy.ext.asyncio import AsyncSession

from paddle_billing_kit import repository
from paddle_billing_kit.config import PaddleSettings
from paddle_billing_kit.models import Subscription

logger = logging.getLogger(__name__)

# Every subscription.* event carries the full subscription entity, so all of them
# go through the same upsert. The ones not explicitly requested cost nothing to support.
SUBSCRIPTION_EVENTS = frozenset(
    {
        "subscription.created",
        "subscription.updated",
        "subscription.canceled",
        "subscription.past_due",
        "subscription.activated",
        "subscription.paused",
        "subscription.resumed",
        "subscription.trialing",
        "subscription.imported",
    }
)
TRANSACTION_EVENTS = frozenset({"transaction.completed", "transaction.payment_failed"})


class SkipEvent(Exception):
    """The event is valid but cannot be applied; it is recorded and acknowledged."""


def _parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _scheduled_change(action: str, effective_at: datetime, resume_at: datetime | None) -> dict[str, Any]:
    # One canonical shape for webhook and API data, so comparisons are stable.
    return {
        "action": action,
        "effective_at": effective_at.isoformat(),
        "resume_at": resume_at.isoformat() if resume_at else None,
    }


def _user_id_from_custom_data(custom_data: Any) -> str | None:
    if isinstance(custom_data, dict) and custom_data.get("user_id") not in (None, ""):
        return str(custom_data["user_id"])
    return None


@dataclass(frozen=True)
class WebhookEvent:
    event_id: str
    event_type: str
    occurred_at: datetime
    data: dict[str, Any]
    payload: dict[str, Any]

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "WebhookEvent":
        """Raise KeyError/TypeError/ValueError on a malformed payload."""
        data = payload["data"]
        if not isinstance(data, dict):
            raise TypeError("data must be an object")
        return cls(
            event_id=str(payload["event_id"]),
            event_type=str(payload["event_type"]),
            occurred_at=datetime.fromisoformat(payload["occurred_at"]),
            data=data,
            payload=payload,
        )


@dataclass(frozen=True)
class SubscriptionSnapshot:
    """Subset of a Paddle subscription we persist, from either a webhook or the API."""

    subscription_id: str
    customer_id: str
    status: str
    price_ids: tuple[str, ...]
    user_id: str | None
    current_period_end: datetime | None
    scheduled_change: dict[str, Any] | None
    updated_at: datetime | None

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> "SubscriptionSnapshot":
        period = data.get("current_billing_period") or {}
        change = data.get("scheduled_change")
        return cls(
            subscription_id=data["id"],
            customer_id=data["customer_id"],
            status=data["status"],
            price_ids=tuple(
                item["price"]["id"] for item in data.get("items", []) if item.get("status") != "inactive"
            ),
            user_id=_user_id_from_custom_data(data.get("custom_data")),
            current_period_end=_parse_ts(period.get("ends_at")),
            scheduled_change=(
                _scheduled_change(
                    change["action"], datetime.fromisoformat(change["effective_at"]), _parse_ts(change.get("resume_at"))
                )
                if change
                else None
            ),
            updated_at=_parse_ts(data.get("updated_at")),
        )

    @classmethod
    def from_entity(cls, sub: SdkSubscription) -> "SubscriptionSnapshot":
        change = sub.scheduled_change
        return cls(
            subscription_id=sub.id,
            customer_id=sub.customer_id,
            status=sub.status.value,
            price_ids=tuple(item.price.id for item in sub.items if item.status.value != "inactive"),
            user_id=_user_id_from_custom_data(sub.custom_data.data if sub.custom_data else None),
            current_period_end=sub.current_billing_period.ends_at if sub.current_billing_period else None,
            scheduled_change=(
                _scheduled_change(change.action.value, change.effective_at, change.resume_at) if change else None
            ),
            updated_at=sub.updated_at,
        )


def select_price(settings: PaddleSettings, price_ids: tuple[str, ...]) -> tuple[str | None, str | None]:
    """Pick the item that defines the plan: the highest-ranked mapped price wins (add-ons are ignored)."""
    mapped = [(settings.plan_rank(plan), pid, plan) for pid in price_ids if (plan := settings.plan_for_price(pid))]
    if mapped:
        _, price_id, plan = max(mapped)
        return price_id, plan
    if price_ids:
        logger.warning("Paddle subscription has no price in PADDLE_PRICE_PLANS: %s", price_ids)
    return (price_ids[0] if price_ids else None), None


async def apply_snapshot(
    session: AsyncSession,
    settings: PaddleSettings,
    snapshot: SubscriptionSnapshot,
    event_at: datetime | None = None,
) -> Subscription:
    """Upsert a snapshot unless a newer state was already stored. Returns the current row."""
    # custom_data only seeds ownership; an existing row keeps its user_id.
    existing_user_id = await repository.get_user_id_for_subscription(session, snapshot.subscription_id)
    user_id = existing_user_id or snapshot.user_id
    if user_id is None:
        raise SkipEvent(f"subscription {snapshot.subscription_id} has no custom_data.user_id")
    if existing_user_id and snapshot.user_id and snapshot.user_id != existing_user_id:
        logger.warning(
            "custom_data.user_id mismatch for %s: stored %s, got %s; keeping stored",
            snapshot.subscription_id,
            existing_user_id,
            snapshot.user_id,
        )

    price_id, plan = select_price(settings, snapshot.price_ids)
    row = await repository.upsert_subscription(
        session,
        user_id=user_id,
        paddle_customer_id=snapshot.customer_id,
        paddle_subscription_id=snapshot.subscription_id,
        price_id=price_id,
        plan=plan,
        status=snapshot.status,
        current_period_end=snapshot.current_period_end,
        scheduled_change=snapshot.scheduled_change,
        state_at=snapshot.updated_at or event_at,
    )
    if row is None:
        logger.info("Ignoring stale state for %s", snapshot.subscription_id)
        row = await repository.get_subscription(session, snapshot.subscription_id)
        assert row is not None
    return row


async def handle_event(session: AsyncSession, settings: PaddleSettings, event: WebhookEvent) -> Subscription | None:
    """Apply one event inside the caller's transaction. Returns the affected subscription, if any."""
    if event.event_type in SUBSCRIPTION_EVENTS:
        snapshot = SubscriptionSnapshot.from_payload(event.data)
        return await apply_snapshot(session, settings, snapshot, event.occurred_at)

    if event.event_type in TRANSACTION_EVENTS:
        # Status changes arrive as subscription.* events; transactions only feed hooks.
        subscription_id = event.data.get("subscription_id")
        return await repository.get_subscription(session, subscription_id) if subscription_id else None

    logger.debug("Ignoring unhandled Paddle event type %s", event.event_type)
    return None
