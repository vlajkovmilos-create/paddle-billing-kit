"""Builders for realistic Paddle webhook payloads (shape per Paddle Billing API v1)."""

import itertools
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from paddle_billing_kit import build_signature_header

from .conftest import WEBHOOK_SECRET

_counter = itertools.count(1)
BASE_TIME = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _item(price_id: str, updated_at: datetime, quantity: int = 1, status: str = "active") -> dict[str, Any]:
    product = {
        "id": "pro_01",
        "name": "App",
        "status": "active",
        "tax_category": "standard",
        "created_at": iso(BASE_TIME),
        "updated_at": iso(BASE_TIME),
    }
    return {
        "status": status,
        "quantity": quantity,
        "recurring": True,
        "created_at": iso(BASE_TIME),
        "updated_at": iso(updated_at),
        "previously_billed_at": iso(BASE_TIME),
        "next_billed_at": None,
        "trial_dates": None,
        "price": {
            "id": price_id,
            "product_id": "pro_01",
            "description": price_id,
            "unit_price": {"amount": "1000", "currency_code": "EUR"},
            "quantity": {"minimum": 1, "maximum": 100},
            "status": "active",
            "billing_cycle": {"interval": "month", "frequency": 1},
            "created_at": iso(BASE_TIME),
            "updated_at": iso(BASE_TIME),
        },
        "product": product,
    }


def subscription_data(
    *,
    sub_id: str = "sub_01",
    customer_id: str = "ctm_01",
    status: str = "active",
    price_ids: tuple[str, ...] = ("pri_pro_m",),
    user_id: str | int | None = "user-1",
    updated_at: datetime = BASE_TIME,
    period_end: datetime | None = BASE_TIME + timedelta(days=30),
    scheduled_change: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": sub_id,
        "status": status,
        "customer_id": customer_id,
        "address_id": "add_01",
        "business_id": None,
        "currency_code": "EUR",
        "created_at": iso(BASE_TIME),
        "updated_at": iso(updated_at),
        "started_at": iso(BASE_TIME),
        "first_billed_at": iso(BASE_TIME),
        "next_billed_at": iso(period_end) if period_end else None,
        "paused_at": None,
        "canceled_at": None,
        "collection_mode": "automatic",
        "billing_cycle": {"interval": "month", "frequency": 1},
        "current_billing_period": (
            {"starts_at": iso(BASE_TIME), "ends_at": iso(period_end)} if period_end else None
        ),
        "scheduled_change": scheduled_change,
        "items": [_item(pid, updated_at) for pid in price_ids],
        "custom_data": {"user_id": user_id} if user_id is not None else None,
    }


def event(event_type: str, data: dict[str, Any], *, occurred_at: datetime | None = None, event_id: str | None = None):
    return {
        "event_id": event_id or f"evt_{next(_counter):04d}",
        "event_type": event_type,
        "occurred_at": iso(occurred_at or datetime.fromisoformat(data.get("updated_at", iso(BASE_TIME)))),
        "notification_id": f"ntf_{next(_counter):04d}",
        "data": data,
    }


def signed(payload: dict[str, Any], secret: str = WEBHOOK_SECRET, timestamp: int | None = None):
    body = json.dumps(payload).encode()
    headers = {"Paddle-Signature": build_signature_header(body, secret, timestamp), "Content-Type": "application/json"}
    return body, headers
