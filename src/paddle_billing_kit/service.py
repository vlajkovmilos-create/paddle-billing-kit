import enum
import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fastapi import APIRouter
from paddle_billing import Client
from paddle_billing.Entities.Subscriptions import SubscriptionProrationBillingMode
from paddle_billing.Resources.CustomerPortalSessions.Operations import CreateCustomerPortalSession
from paddle_billing.Resources.Shared.Operations import Pager
from paddle_billing.Resources.Subscriptions.Operations import ListSubscriptions, UpdateSubscription
from paddle_billing.Resources.Subscriptions.Operations.Update import SubscriptionUpdateItem
from sqlalchemy import func, update
from sqlalchemy.orm import Session

from paddle_billing_kit import handlers, repository, sdk
from paddle_billing_kit.config import PaddleSettings
from paddle_billing_kit.db import SessionFactory, TransactionRunner
from paddle_billing_kit.handlers import SkipEvent, SubscriptionSnapshot, WebhookEvent
from paddle_billing_kit.models import PaddleEvent, Subscription

logger = logging.getLogger(__name__)

Hook = Callable[[WebhookEvent, Subscription | None], Awaitable[None] | None]
# Transactional callbacks: sync, run inside the same DB transaction as the change.
SavedCallback = Callable[[Session, Subscription], None]
TxHandler = Callable[[Session, WebhookEvent, Subscription | None], None]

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
        session_factory: SessionFactory,
        current_user_id: Callable[..., Any] | None = None,
        paddle_client: Client | None = None,
    ) -> None:
        """
        :param session_factory: ``async_sessionmaker`` (async apps) or ``sessionmaker`` (sync apps).
        :param current_user_id: the host app's FastAPI dependency returning the
            authenticated user's id; required only for ``require_plan``.
        :param paddle_client: pre-built SDK client (mainly for tests); built from settings otherwise.
        """
        self.settings = settings
        self._tx = TransactionRunner(session_factory)
        self._current_user_id = current_user_id
        self._client = paddle_client
        self._hooks: dict[str, list[Hook]] = defaultdict(list)
        self._saved_callbacks: list[SavedCallback] = []
        self._tx_handlers: dict[str, list[TxHandler]] = defaultdict(list)
        self._router: APIRouter | None = None

    @property
    def client(self) -> Client:
        if self._client is None:
            self._client = sdk.build_client(self.settings)
        return self._client

    # -- Access control -----------------------------------------------------

    async def get_active_plan(self, user_id: str | int) -> str:
        """Highest plan among the user's active subscriptions, else the default plan."""
        return await self._tx(lambda session: self.get_active_plan_sync(session, user_id))

    def get_active_plan_sync(self, session: Session, user_id: str | int) -> str:
        """Same as ``get_active_plan``, using the caller's sync session (and transaction)."""
        best = self._best_active(repository.list_user_subscriptions(session, str(user_id)))
        return best.plan if best and best.plan else self.settings.default_plan

    def get_subscriptions_sync(self, session: Session, user_id: str | int) -> list[Subscription]:
        """All stored subscriptions of a user, newest first (any status)."""
        return repository.list_user_subscriptions(session, str(user_id))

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
        subscriptions = await self._tx(lambda session: repository.list_user_subscriptions(session, str(user_id)))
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

        subscriptions = await self._tx(lambda session: repository.list_user_subscriptions(session, str(user_id)))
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
        snapshot = SubscriptionSnapshot.from_entity(updated)
        return await self._tx(lambda session: self._save_snapshot(session, snapshot))

    async def reconcile_all(self) -> ReconcileReport:
        """Pull every subscription from Paddle and repair local state (run daily).

        Stale data never overwrites newer webhook state thanks to the
        ``last_event_at`` guard, so this is safe to run at any time.
        """
        report = ReconcileReport()

        def fetch_all() -> list[SubscriptionSnapshot]:
            collection = self.client.subscriptions.list(ListSubscriptions(pager=Pager(per_page=200)))
            return [SubscriptionSnapshot.from_entity(sub) for sub in collection]

        def reconcile_one(session: Session, snapshot: SubscriptionSnapshot) -> bool:
            before = repository.get_subscription(session, snapshot.subscription_id)
            before_state = _state(before) if before else None
            row = self._save_snapshot(session, snapshot)
            return _state(row) != before_state

        snapshots = await sdk.call(fetch_all)
        seen: set[str] = set()

        for snapshot in snapshots:
            report.checked += 1
            seen.add(snapshot.subscription_id)
            try:
                if await self._tx(lambda session, snap=snapshot: reconcile_one(session, snap)):
                    report.updated += 1
            except SkipEvent:
                report.skipped.append(snapshot.subscription_id)
            except Exception as exc:
                logger.exception("Reconcile failed for %s", snapshot.subscription_id)
                report.errors[snapshot.subscription_id] = repr(exc)

        local_ids = await self._tx(repository.list_subscription_ids)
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

    def on_subscription_saved(self, fn: SavedCallback) -> SavedCallback:
        """Register ``fn(session, subscription)``, run in the same transaction every time a
        subscription state is stored (webhook, ``change_plan``, ``reconcile_all``).

        Use it to keep the host app's own tables in sync. It receives the current
        stored row (also when an out-of-order event was ignored), so it must be
        idempotent. Raising rolls the whole change back: the webhook answers 500
        and Paddle retries.
        """
        _require_sync(fn)
        self._saved_callbacks.append(fn)
        return fn

    def in_transaction(self, event_type: str) -> Callable[[TxHandler], TxHandler]:
        """Register ``fn(session, event, subscription)`` for an event type (``"*"`` for all),
        run inside the event's transaction, exactly once per successfully processed event.

        Raising rolls the event back (500, Paddle retries).
        """

        def decorator(fn: TxHandler) -> TxHandler:
            _require_sync(fn)
            self._tx_handlers[event_type].append(fn)
            return fn

        return decorator

    def _save_snapshot(
        self, session: Session, snapshot: SubscriptionSnapshot, event_at: datetime | None = None
    ) -> Subscription:
        row = handlers.apply_snapshot(session, self.settings, snapshot, event_at)
        self._run_saved_callbacks(session, row)
        return row

    def _run_saved_callbacks(self, session: Session, row: Subscription) -> None:
        for callback in self._saved_callbacks:
            callback(session, row)

    async def process_event(self, event: WebhookEvent) -> ProcessResult:
        """Idempotently apply a verified webhook event."""
        # Step 1: persist the delivery on its own, so a failed attempt stays visible.
        await self._tx(
            lambda session: repository.record_event(
                session, event.event_id, event.event_type, event.occurred_at, event.payload
            )
        )

        # Step 2: lock, check, apply and mark processed in one transaction.
        try:
            result, subscription = await self._tx(lambda session: self._apply_event(session, event))
        except Exception as exc:
            await self._record_error(event.event_id, exc)
            raise

        if result is not ProcessResult.DUPLICATE:
            await self._run_hooks(event, subscription)
        return result

    def _apply_event(self, session: Session, event: WebhookEvent) -> tuple[ProcessResult, Subscription | None]:
        stored = repository.lock_event(session, event.event_id)
        assert stored is not None
        if stored.processed:
            return ProcessResult.DUPLICATE, None
        subscription: Subscription | None = None
        try:
            with session.begin_nested():
                subscription = handlers.handle_event(session, self.settings, event)
                if subscription is not None and event.event_type in handlers.SUBSCRIPTION_EVENTS:
                    self._run_saved_callbacks(session, subscription)
                for handler in [*self._tx_handlers.get(event.event_type, []), *self._tx_handlers.get("*", [])]:
                    handler(session, event, subscription)
            stored.error = None
            result = ProcessResult.PROCESSED
        except SkipEvent as exc:
            logger.warning("Paddle event %s skipped: %s", event.event_id, exc)
            stored.error = f"skipped: {exc}"
            result = ProcessResult.SKIPPED
        stored.processed = True
        stored.processed_at = func.now()
        return result, subscription

    async def _record_error(self, event_id: str, exc: Exception) -> None:
        stmt = update(PaddleEvent).where(PaddleEvent.event_id == event_id).values(error=repr(exc)[:2000])
        try:
            await self._tx(lambda session: session.execute(stmt))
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


def _require_sync(fn: Callable[..., Any]) -> None:
    if inspect.iscoroutinefunction(fn):
        raise TypeError("transactional callbacks must be sync functions (they get a sync Session)")


def _state(row: Subscription) -> tuple[Any, ...]:
    return (
        row.paddle_customer_id,
        row.price_id,
        row.plan,
        row.status,
        row.current_period_end,
        row.scheduled_change,
    )
