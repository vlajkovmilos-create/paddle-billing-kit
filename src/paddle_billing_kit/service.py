import enum
import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter
from paddle_billing import Client
from paddle_billing.Entities.Subscriptions import SubscriptionProrationBillingMode
from paddle_billing.Resources.CustomerPortalSessions.Operations import CreateCustomerPortalSession
from paddle_billing.Resources.Shared.Operations import Pager
from paddle_billing.Resources.Subscriptions.Operations import ListSubscriptions, UpdateSubscription
from paddle_billing.Resources.Subscriptions.Operations.Update import SubscriptionUpdateItem
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paddle_billing_kit import handlers, repository, sdk
from paddle_billing_kit.config import PaddleSettings
from paddle_billing_kit.handlers import SkipEvent, SubscriptionSnapshot, WebhookEvent
from paddle_billing_kit.models import PaddleEvent, Subscription

logger = logging.getLogger(__name__)

Hook = Callable[[WebhookEvent, Subscription | None], Awaitable[None] | None]

# Statuses where Paddle accepts item changes.
_CHANGEABLE_STATUSES = frozenset({"active", "trialing"})


class ProcessResult(enum.StrEnum):
    PROCESSED = "processed"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"


class BillingError(Exception):
    """Base class for errors raised by the service functions."""


class NoCustomerError(BillingError):
    """The user has never had a Paddle subscription."""


class NoActiveSubscriptionError(BillingError):
    """The user has no subscription that can be changed."""


class UnknownPriceError(BillingError, ValueError):
    """The price id is not in PADDLE_PRICE_PLANS."""


@dataclass(frozen=True)
class SubscriptionLinks:
    subscription_id: str
    cancel_url: str
    update_payment_method_url: str


@dataclass(frozen=True)
class PortalLinks:
    overview_url: str
    subscriptions: list[SubscriptionLinks]


@dataclass
class ReconcileReport:
    checked: int = 0
    updated: int = 0
    # No custom_data.user_id and no local row: cannot be attributed to a user.
    skipped: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    # Local rows Paddle did not return (should not happen; worth investigating).
    missing_in_paddle: list[str] = field(default_factory=list)


class PaddleBilling:
    """Entry point: holds config, DB access and the Paddle client for one app."""

    def __init__(
        self,
        settings: PaddleSettings,
        session_factory: async_sessionmaker[AsyncSession],
        current_user_id: Callable[..., Any] | None = None,
        paddle_client: Client | None = None,
    ) -> None:
        """
        :param current_user_id: the host app's FastAPI dependency returning the
            authenticated user's id; required only for ``require_plan``.
        :param paddle_client: pre-built SDK client (mainly for tests); built from settings otherwise.
        """
        self.settings = settings
        self._session_factory = session_factory
        self._current_user_id = current_user_id
        self._client = paddle_client
        self._hooks: dict[str, list[Hook]] = defaultdict(list)
        self._router: APIRouter | None = None

    @property
    def client(self) -> Client:
        if self._client is None:
            self._client = sdk.build_client(self.settings)
        return self._client

    # -- Access control -----------------------------------------------------

    async def get_active_plan(self, user_id: str | int) -> str:
        """Highest plan among the user's active subscriptions, else the default plan."""
        async with self._session_factory() as session:
            subscriptions = await repository.list_user_subscriptions(session, str(user_id))
        best = self._best_active(subscriptions)
        return best.plan if best and best.plan else self.settings.default_plan

    def require_plan(self, min_plan: str) -> Callable[..., Awaitable[str]]:
        """FastAPI dependency: 403 unless the current user's plan ranks >= ``min_plan``."""
        from paddle_billing_kit.dependencies import make_require_plan

        return make_require_plan(self, min_plan)

    def _best_active(self, subscriptions: list[Subscription]) -> Subscription | None:
        active = [
            s for s in subscriptions if s.status in self.settings.active_statuses and s.plan in self.settings.plan_order
        ]
        return max(active, key=lambda s: self.settings.plan_rank(s.plan), default=None)

    # -- Paddle API ---------------------------------------------------------

    async def create_portal_session(self, user_id: str | int) -> PortalLinks:
        """Create an authenticated customer portal session for the user."""
        async with self._session_factory() as session:
            subscriptions = await repository.list_user_subscriptions(session, str(user_id))
        if not subscriptions:
            raise NoCustomerError(f"user {user_id} has no Paddle customer")
        customer_id = subscriptions[0].paddle_customer_id
        subscription_ids = [
            s.paddle_subscription_id
            for s in subscriptions
            if s.paddle_customer_id == customer_id and s.status != "canceled"
        ]
        portal = await sdk.call(
            self.client.customer_portal_sessions.create,
            customer_id,
            CreateCustomerPortalSession(subscription_ids=subscription_ids),
        )
        return PortalLinks(
            overview_url=portal.urls.general.overview,
            subscriptions=[
                SubscriptionLinks(u.id, u.cancel_subscription, u.update_subscription_payment_method)
                for u in portal.urls.subscriptions
            ],
        )

    async def change_plan(self, user_id: str | int, new_price_id: str) -> Subscription:
        """Swap the plan item of the user's subscription; add-on items are kept."""
        new_plan = self.settings.plan_for_price(new_price_id)
        if new_plan is None:
            raise UnknownPriceError(f"{new_price_id} is not in PADDLE_PRICE_PLANS")

        async with self._session_factory() as session:
            subscriptions = await repository.list_user_subscriptions(session, str(user_id))
        changeable = [s for s in subscriptions if s.status in _CHANGEABLE_STATUSES]
        if not changeable:
            raise NoActiveSubscriptionError(f"user {user_id} has no active subscription")
        current = self._best_active(changeable) or changeable[0]
        if current.price_id == new_price_id:
            return current

        # Paddle replaces the whole item list, so start from its current items.
        remote = await sdk.call(self.client.subscriptions.get, current.paddle_subscription_id)
        items: list[SubscriptionUpdateItem] = []
        replaced = False
        for item in remote.items:
            if item.status.value == "inactive":
                continue
            if self.settings.plan_for_price(item.price.id) and not replaced:
                items.append(SubscriptionUpdateItem(price_id=new_price_id, quantity=1))
                replaced = True
            elif not self.settings.plan_for_price(item.price.id):
                items.append(SubscriptionUpdateItem(price_id=item.price.id, quantity=item.quantity))
        if not replaced:
            items.insert(0, SubscriptionUpdateItem(price_id=new_price_id, quantity=1))

        updated = await sdk.call(
            self.client.subscriptions.update,
            current.paddle_subscription_id,
            UpdateSubscription(
                items=items,
                proration_billing_mode=SubscriptionProrationBillingMode(self.settings.proration_billing_mode),
            ),
        )
        # Store Paddle's answer right away; the subscription.updated webhook will confirm it.
        async with self._session_factory() as session, session.begin():
            row = await handlers.apply_snapshot(session, self.settings, SubscriptionSnapshot.from_entity(updated))
            session.expunge(row)
        return row

    async def reconcile_all(self) -> ReconcileReport:
        """Pull every subscription from Paddle and repair local state (run daily).

        Stale data never overwrites newer webhook state thanks to the
        ``last_event_at`` guard, so this is safe to run at any time.
        """
        report = ReconcileReport()

        def fetch_all() -> list[SubscriptionSnapshot]:
            collection = self.client.subscriptions.list(ListSubscriptions(pager=Pager(per_page=200)))
            return [SubscriptionSnapshot.from_entity(sub) for sub in collection]

        snapshots = await sdk.call(fetch_all)
        seen: set[str] = set()

        for snapshot in snapshots:
            report.checked += 1
            seen.add(snapshot.subscription_id)
            try:
                async with self._session_factory() as session, session.begin():
                    before = await repository.get_subscription(session, snapshot.subscription_id)
                    before_state = _state(before) if before else None
                    row = await handlers.apply_snapshot(session, self.settings, snapshot)
                    if _state(row) != before_state:
                        report.updated += 1
            except SkipEvent:
                report.skipped.append(snapshot.subscription_id)
            except Exception as exc:
                logger.exception("Reconcile failed for %s", snapshot.subscription_id)
                report.errors[snapshot.subscription_id] = repr(exc)

        async with self._session_factory() as session:
            local_ids = await repository.list_subscription_ids(session)
        report.missing_in_paddle = sorted(set(local_ids) - seen)
        logger.info("Paddle reconcile finished: %s", report)
        return report

    # -- Webhooks -----------------------------------------------------------

    @property
    def router(self) -> APIRouter:
        if self._router is None:
            from paddle_billing_kit.router import build_router

            self._router = build_router(self)
        return self._router

    def on(self, event_type: str) -> Callable[[Hook], Hook]:
        """Register a hook run after an event is committed (``"*"`` matches all).

        Hooks run at most once per event: a failing hook is logged, not retried.
        Keep them fast or hand work off to a task queue.
        """

        def decorator(fn: Hook) -> Hook:
            self._hooks[event_type].append(fn)
            return fn

        return decorator

    async def process_event(self, event: WebhookEvent) -> ProcessResult:
        """Idempotently apply a verified webhook event."""
        # Step 1: persist the delivery on its own, so a failed attempt stays visible.
        async with self._session_factory() as session, session.begin():
            await repository.record_event(
                session, event.event_id, event.event_type, event.occurred_at, event.payload
            )

        # Step 2: lock, check, apply and mark processed in one transaction.
        try:
            async with self._session_factory() as session, session.begin():
                stored = await repository.lock_event(session, event.event_id)
                assert stored is not None
                if stored.processed:
                    return ProcessResult.DUPLICATE
                subscription: Subscription | None = None
                try:
                    async with session.begin_nested():
                        subscription = await handlers.handle_event(session, self.settings, event)
                    stored.error = None
                    result = ProcessResult.PROCESSED
                except SkipEvent as exc:
                    logger.warning("Paddle event %s skipped: %s", event.event_id, exc)
                    stored.error = f"skipped: {exc}"
                    result = ProcessResult.SKIPPED
                stored.processed = True
                stored.processed_at = func.now()
                if subscription is not None:
                    # Detach so hooks can read it after commit without lazy loads.
                    session.expunge(subscription)
        except Exception as exc:
            await self._record_error(event.event_id, exc)
            raise

        await self._run_hooks(event, subscription)
        return result

    async def _record_error(self, event_id: str, exc: Exception) -> None:
        try:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    update(PaddleEvent).where(PaddleEvent.event_id == event_id).values(error=repr(exc)[:2000])
                )
        except Exception:
            logger.exception("Could not record error for Paddle event %s", event_id)

    async def _run_hooks(self, event: WebhookEvent, subscription: Subscription | None) -> None:
        for hook in [*self._hooks.get(event.event_type, []), *self._hooks.get("*", [])]:
            try:
                result = hook(event, subscription)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("Paddle hook %r failed for event %s", hook, event.event_id)


def _state(row: Subscription) -> tuple[Any, ...]:
    return (
        row.paddle_customer_id,
        row.price_id,
        row.plan,
        row.status,
        row.current_period_end,
        row.scheduled_change,
    )
