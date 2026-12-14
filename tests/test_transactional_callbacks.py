"""on_subscription_saved / in_transaction: host-app state changes commit or roll back with the event."""

from datetime import timedelta

import pytest
from sqlalchemy import Integer, MetaData, String, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from paddle_billing_kit import PaddleBilling, PaddleEvent, Subscription

from .conftest import db_scalar
from .factories import BASE_TIME, event, signed, subscription_data
from .fake_paddle import FakePaddleClient


class HostBase(DeclarativeBase):
    metadata = MetaData()


class Account(HostBase):
    """Stand-in for a host table such as NoShowStop's ``salons``."""

    __tablename__ = "test_host_accounts"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    renewals: Mapped[int] = mapped_column(Integer, default=0)


def make_sync_account(billing: PaddleBilling):
    def sync_account(session: Session, subscription: Subscription) -> None:
        # Derive from ALL of the user's subscriptions, like a real host app should.
        statuses = {s.status for s in billing.get_subscriptions_sync(session, subscription.user_id)}
        status = next((s for s in ("active", "trialing", "past_due") if s in statuses), "canceled")
        account = session.get(Account, subscription.user_id) or Account(user_id=subscription.user_id, renewals=0)
        account.status = status
        session.add(account)

    return sync_account


def count_renewal(session: Session, ev, subscription: Subscription | None) -> None:
    if subscription is None:
        return
    account = session.get(Account, subscription.user_id)
    account.renewals += 1


@pytest.fixture
async def accounts(engine, session_factory):
    async with engine.begin() as conn:
        await conn.run_sync(HostBase.metadata.create_all)
        await conn.execute(text("TRUNCATE test_host_accounts"))


@pytest.fixture
def paddle():
    return FakePaddleClient()


@pytest.fixture
def billing(settings, session_factory, paddle, accounts):
    billing = PaddleBilling(settings=settings, session_factory=session_factory, paddle_client=paddle)
    billing.on_subscription_saved(make_sync_account(billing))
    billing.in_transaction("transaction.completed")(count_renewal)
    return billing


async def post(client, payload):
    body, headers = signed(payload)
    return await client.post("/webhooks/paddle", content=body, headers=headers)


async def account(session_factory, user_id="user-1") -> Account | None:
    return await db_scalar(session_factory, select(Account).where(Account.user_id == user_id))


def t(minutes: int):
    return BASE_TIME + timedelta(minutes=minutes)


async def test_webhook_keeps_host_table_in_sync(client, session_factory):
    await post(client, event("subscription.created", subscription_data(updated_at=t(0))))
    assert (await account(session_factory)).status == "active"

    await post(client, event("subscription.past_due", subscription_data(status="past_due", updated_at=t(1))))
    assert (await account(session_factory)).status == "past_due"

    await post(client, event("subscription.canceled", subscription_data(status="canceled", updated_at=t(2))))
    assert (await account(session_factory)).status == "canceled"


async def test_stale_event_leaves_host_state_consistent(client, session_factory):
    await post(client, event("subscription.canceled", subscription_data(status="canceled", updated_at=t(5))))
    await post(client, event("subscription.updated", subscription_data(status="active", updated_at=t(1))))
    assert (await account(session_factory)).status == "canceled"


async def test_late_cancel_of_old_subscription_keeps_new_one_active(client, session_factory):
    await post(client, event("subscription.created", subscription_data(sub_id="sub_old", updated_at=t(0))))
    await post(client, event("subscription.created", subscription_data(sub_id="sub_new", updated_at=t(1))))
    await post(
        client, event("subscription.canceled", subscription_data(sub_id="sub_old", status="canceled", updated_at=t(2)))
    )
    assert (await account(session_factory)).status == "active"


async def test_failing_callback_rolls_back_and_retry_succeeds(client, billing, session_factory):
    fail = {"on": True}

    def flaky(session, subscription):
        if fail["on"]:
            raise RuntimeError("host table locked")

    billing.on_subscription_saved(flaky)
    payload = event("subscription.created", subscription_data())

    assert (await post(client, payload)).status_code == 500
    assert await db_scalar(session_factory, select(Subscription)) is None
    assert await account(session_factory) is None
    stored = await db_scalar(session_factory, select(PaddleEvent))
    assert not stored.processed and "host table locked" in stored.error

    fail["on"] = False
    assert (await post(client, payload)).json() == {"status": "processed"}
    assert (await account(session_factory)).status == "active"


async def test_in_transaction_handler_runs_once_per_event(client, session_factory):
    await post(client, event("subscription.created", subscription_data()))
    txn = event("transaction.completed", {"id": "txn_1", "subscription_id": "sub_01", "customer_id": "ctm_01"})

    await post(client, txn)
    await post(client, txn)  # duplicate delivery

    assert (await account(session_factory)).renewals == 1


async def test_failing_in_transaction_handler_rolls_back_event(client, billing, session_factory):
    def broken(session, ev, subscription):
        account = session.get(Account, "user-1")
        account.renewals = 99  # must not be committed
        raise RuntimeError("boom")

    billing.in_transaction("transaction.completed")(broken)
    await post(client, event("subscription.created", subscription_data()))
    txn = event("transaction.completed", {"id": "txn_1", "subscription_id": "sub_01", "customer_id": "ctm_01"})

    assert (await post(client, txn)).status_code == 500
    assert (await account(session_factory)).renewals == 0


async def test_skipped_event_runs_no_transactional_code(client, billing, session_factory):
    calls = []
    billing.in_transaction("*")(lambda session, ev, sub: calls.append(ev.event_type))
    resp = await post(client, event("subscription.created", subscription_data(user_id=None)))
    assert resp.json() == {"status": "skipped"}
    assert calls == []
    assert await db_scalar(session_factory, select(Account)) is None


async def test_reconcile_runs_saved_callback(billing, paddle, session_factory):
    paddle.subscriptions.put(subscription_data(sub_id="sub_a", user_id="u1", status="past_due"))
    paddle.subscriptions.put(subscription_data(sub_id="sub_b", user_id="u2"))

    def picky(session, subscription):
        if subscription.user_id == "u2":
            raise RuntimeError("cannot sync u2")

    billing.on_subscription_saved(picky)
    report = await billing.reconcile_all()

    assert (await account(session_factory, "u1")).status == "past_due"
    assert list(report.errors) == ["sub_b"]
    # The failed item rolled back entirely, package row included.
    assert await account(session_factory, "u2") is None
    assert await db_scalar(session_factory, select(Subscription).where(Subscription.user_id == "u2")) is None


async def test_change_plan_runs_saved_callback(billing, paddle, session_factory, client):
    await post(client, event("subscription.created", subscription_data(price_ids=("pri_basic_m",))))
    paddle.subscriptions.put(subscription_data(price_ids=("pri_basic_m",)))
    seen = []
    billing.on_subscription_saved(lambda session, sub: seen.append(sub.plan))
    paddle.subscriptions.on_update = lambda sub_id, op: subscription_data(
        price_ids=tuple(i.price_id for i in op.items), updated_at=t(1)
    )

    await billing.change_plan("user-1", "pri_pro_m")

    assert seen == ["pro"]


def test_async_callbacks_are_rejected(billing):
    async def callback(session, subscription): ...

    with pytest.raises(TypeError):
        billing.on_subscription_saved(callback)
    with pytest.raises(TypeError):
        billing.in_transaction("transaction.completed")(callback)
