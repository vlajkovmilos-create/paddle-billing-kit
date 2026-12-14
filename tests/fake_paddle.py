"""In-memory stand-in for paddle_billing.Client returning real SDK entities."""

from typing import Any

from paddle_billing.Entities.CustomerPortalSession import CustomerPortalSession
from paddle_billing.Entities.Subscription import Subscription

from .factories import BASE_TIME, iso


class FakeSubscriptions:
    def __init__(self) -> None:
        self.remote: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, Any]] = []
        self.on_update = None  # callable(sub_id, operation) -> dict; default echoes new items

    def put(self, data: dict[str, Any]) -> None:
        self.remote[data["id"]] = data

    def get(self, subscription_id: str) -> Subscription:
        self.calls.append(("get", subscription_id))
        return Subscription.from_dict(self.remote[subscription_id])

    def update(self, subscription_id: str, operation) -> Subscription:
        self.calls.append(("update", (subscription_id, operation)))
        return Subscription.from_dict(self.on_update(subscription_id, operation))

    def list(self, operation=None) -> list[Subscription]:
        self.calls.append(("list", operation))
        return [Subscription.from_dict(d) for d in self.remote.values()]


class FakePortalSessions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def create(self, customer_id: str, operation) -> CustomerPortalSession:
        self.calls.append((customer_id, operation))
        ids = operation.subscription_ids
        return CustomerPortalSession.from_dict(
            {
                "id": "cpls_01",
                "customer_id": customer_id,
                "created_at": iso(BASE_TIME),
                "urls": {
                    "general": {"overview": f"https://portal.test/{customer_id}"},
                    "subscriptions": [
                        {
                            "id": sid,
                            "cancel_subscription": f"https://portal.test/{sid}/cancel",
                            "update_subscription_payment_method": f"https://portal.test/{sid}/pm",
                        }
                        for sid in ids
                    ],
                },
            }
        )


class FakePaddleClient:
    def __init__(self) -> None:
        self.subscriptions = FakeSubscriptions()
        self.customer_portal_sessions = FakePortalSessions()
