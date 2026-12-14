"""Reusable Paddle Billing integration for FastAPI + SQLAlchemy 2.0 + PostgreSQL."""

from paddle_billing_kit.config import PaddleSettings, to_asyncpg_url
from paddle_billing_kit.handlers import WebhookEvent
from paddle_billing_kit.models import Base, PaddleEvent, Subscription, metadata
from paddle_billing_kit.service import (
    BillingError,
    NoActiveSubscriptionError,
    NoCustomerError,
    PaddleBilling,
    PortalLinks,
    ProcessResult,
    ReconcileReport,
    SubscriptionLinks,
    UnknownPriceError,
)
from paddle_billing_kit.signature import build_signature_header, verify_signature

# Value for Alembic's ``version_locations`` in host apps.
MIGRATIONS_LOCATION = "paddle_billing_kit:migrations/versions"

__all__ = [
    "MIGRATIONS_LOCATION",
    "Base",
    "BillingError",
    "NoActiveSubscriptionError",
    "NoCustomerError",
    "PaddleBilling",
    "PaddleEvent",
    "PaddleSettings",
    "PortalLinks",
    "ProcessResult",
    "ReconcileReport",
    "Subscription",
    "SubscriptionLinks",
    "UnknownPriceError",
    "WebhookEvent",
    "build_signature_header",
    "metadata",
    "to_asyncpg_url",
    "verify_signature",
]
