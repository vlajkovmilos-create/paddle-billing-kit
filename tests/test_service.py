from datetime import timedelta

import pytest
from sqlalchemy import select

from paddle_billing_kit import (
    NoActiveSubscriptionError,
    NoCustomerError,
    PaddleBilling,
    Subscription,
    UnknownPriceError,
    to_asyncpg_url,
)
from paddle_billing_kit.cli import main as cli_main

from .conftest import db_scalar, make_settings
from .factories import BASE_TIME, _item, subscription_data
from .fake_paddle import FakePaddleClient


@pytest.fixture
def paddle():
    return FakePaddleClient()


@pytest.fixture
def billing(settings, session_factory, paddle):
    return PaddleBilling(settings=settings, session_factory=session_factory, paddle_client=paddle)


async def load(session_factory, sub_id) -> Subscription | None:
    return await db_scalar(session_factory, select(Subscription).where(Subscription.paddle_subscription_id == sub_id))


# -- get_active_plan -------------------------------------------------------


async def test_active_plan_defaults_to_first_plan(billing):
    assert await billing.get_active_plan("nobody") == "free"


@pytest.mark.parametrize(
    "status,expected",
    [("active", "pro"), ("trialing", "pro"), ("past_due", "pro"), ("paused", "free"), ("canceled", "free")],
)
async def test_active_plan_by_status(billing, seed, status, expected):
    await seed(user_id="u1", status=status)
    assert await billing.get_active_plan("u1") == expected


async def test_past_due_can_be_treated_as_inactive(session_factory, seed):
    billing = PaddleBilling(settings=make_settings(past_due_is_active=False), session_factory=session_factory)
    await seed(user_id="u1", status="past_due")
    assert await billing.get_active_plan("u1") == "free"


async def test_active_plan_picks_highest_and_accepts_int_ids(billing, seed):
    await seed(user_id="7", sub_id="sub_a", price_ids=("pri_basic_m",))
    await seed(user_id="7", sub_id="sub_b", price_ids=("pri_pro_m",))
    await seed(user_id="7", sub_id="sub_c", price_ids=("pri_legacy",))
    assert await billing.get_active_plan(7) == "pro"


# -- create_portal_session -------------------------------------------------


async def test_portal_requires_customer(billing):
    with pytest.raises(NoCustomerError):
        await billing.create_portal_session("u1")


async def test_portal_session_links(billing, seed, paddle):
    await seed(user_id="u1", sub_id="sub_a", customer_id="ctm_9")
    await seed(user_id="u1", sub_id="sub_old", customer_id="ctm_9", status="canceled")

    links = await billing.create_portal_session("u1")

    customer_id, operation = paddle.customer_portal_sessions.calls[0]
    assert customer_id == "ctm_9"
    assert operation.subscription_ids == ["sub_a"]
    assert links.overview_url == "https://portal.test/ctm_9"
    assert [(s.subscription_id, s.cancel_url) for s in links.subscriptions] == [
        ("sub_a", "https://portal.test/sub_a/cancel")
    ]


# -- change_plan -----------------------------------------------------------


async def test_change_plan_rejects_unknown_price(billing, seed, paddle):
    await seed(user_id="u1")
    with pytest.raises(UnknownPriceError):
        await billing.change_plan("u1", "pri_nope")
    assert paddle.subscriptions.calls == []


@pytest.mark.parametrize("status", [None, "canceled", "paused", "past_due"])
async def test_change_plan_requires_changeable_subscription(billing, seed, status):
    if status:
        await seed(user_id="u1", status=status)
    with pytest.raises(NoActiveSubscriptionError):
        await billing.change_plan("u1", "pri_pro_m")


async def test_change_plan_to_same_price_is_noop(billing, seed, paddle):
    await seed(user_id="u1", price_ids=("pri_pro_m",))
    sub = await billing.change_plan("u1", "pri_pro_m")
    assert sub.plan == "pro"
    assert paddle.subscriptions.calls == []


async def test_change_plan_swaps_plan_item_and_keeps_addons(billing, seed, paddle, session_factory):
    await seed(user_id="u1", price_ids=("pri_basic_m",))
    remote = subscription_data(price_ids=("pri_basic_m", "pri_addon"))
    remote["items"][1]["quantity"] = 3
    remote["items"].append(_item("pri_removed", BASE_TIME, status="inactive"))
    paddle.subscriptions.put(remote)

    def on_update(sub_id, operation):
        return subscription_data(
            sub_id=sub_id,
            price_ids=tuple(i.price_id for i in operation.items),
            updated_at=BASE_TIME + timedelta(minutes=1),
        )

    paddle.subscriptions.on_update = on_update

    sub = await billing.change_plan("u1", "pri_pro_m")

    _, (sub_id, operation) = paddle.subscriptions.calls[-1]
    assert sub_id == "sub_01"
    assert [(i.price_id, i.quantity) for i in operation.items] == [("pri_pro_m", 1), ("pri_addon", 3)]
    assert operation.proration_billing_mode.value == "prorated_immediately"
    assert (sub.plan, sub.price_id) == ("pro", "pri_pro_m")
    stored = await load(session_factory, "sub_01")
    assert (stored.plan, stored.price_id, stored.user_id) == ("pro", "pri_pro_m", "u1")


# -- reconcile_all ---------------------------------------------------------


async def test_reconcile_all(billing, seed, paddle, session_factory):
    t = lambda m: BASE_TIME + timedelta(minutes=m)  # noqa: E731
    # Local state missed a cancellation.
    await seed(user_id="u1", sub_id="sub_missed", updated_at=t(0))
    paddle.subscriptions.put(subscription_data(sub_id="sub_missed", user_id="u1", status="canceled", updated_at=t(5)))
    # Never received subscription.created.
    paddle.subscriptions.put(subscription_data(sub_id="sub_new", user_id="u2", updated_at=t(1)))
    # Cannot be attributed to a user.
    paddle.subscriptions.put(subscription_data(sub_id="sub_orphan", user_id=None, updated_at=t(1)))
    # Paddle's list is older than a webhook we already applied.
    await seed(user_id="u3", sub_id="sub_fresh", status="past_due", updated_at=t(10))
    paddle.subscriptions.put(subscription_data(sub_id="sub_fresh", user_id="u3", status="active", updated_at=t(9)))
    # Exists only locally.
    await seed(user_id="u4", sub_id="sub_ghost")

    report = await billing.reconcile_all()

    assert report.checked == 4
    assert report.updated == 2
    assert report.skipped == ["sub_orphan"]
    assert report.errors == {}
    assert report.missing_in_paddle == ["sub_ghost"]
    assert (await load(session_factory, "sub_missed")).status == "canceled"
    assert (await load(session_factory, "sub_new")).user_id == "u2"
    assert (await load(session_factory, "sub_fresh")).status == "past_due"
    assert await load(session_factory, "sub_orphan") is None

    again = await billing.reconcile_all()
    assert again.updated == 0


async def test_reconcile_continues_after_item_error(billing, paddle, monkeypatch):
    from paddle_billing_kit import handlers

    paddle.subscriptions.put(subscription_data(sub_id="sub_bad"))
    paddle.subscriptions.put(subscription_data(sub_id="sub_ok", user_id="u2"))
    original = handlers.apply_snapshot

    def flaky(session, settings, snapshot, *args):
        if snapshot.subscription_id == "sub_bad":
            raise RuntimeError("boom")
        return original(session, settings, snapshot, *args)

    monkeypatch.setattr(handlers, "apply_snapshot", flaky)
    report = await billing.reconcile_all()
    assert list(report.errors) == ["sub_bad"]
    assert report.updated == 1


# -- helpers ---------------------------------------------------------------


def test_to_asyncpg_url_handles_neon_urls():
    url = "postgresql://u:p%40ss@ep-x.eu-central-1.aws.neon.tech/db?sslmode=require&channel_binding=require"
    assert to_asyncpg_url(url) == "postgresql+asyncpg://u:p%40ss@ep-x.eu-central-1.aws.neon.tech/db?ssl=require"
    assert to_asyncpg_url("postgres://u@h/db").startswith("postgresql+asyncpg://")


async def test_get_active_plan_sync_uses_callers_session(billing, seed, sync_engine):
    from sqlalchemy.orm import Session

    await seed(user_id="u1", price_ids=("pri_basic_m",))
    with Session(sync_engine) as session:
        assert billing.get_active_plan_sync(session, "u1") == "basic"
        assert billing.get_active_plan_sync(session, "nobody") == "free"


def test_rejects_unknown_session_factory(settings):
    with pytest.raises(TypeError):
        PaddleBilling(settings=settings, session_factory=lambda: None)


@pytest.mark.parametrize("driver", ["asyncpg", "psycopg2"])
def test_cli_reconcile(monkeypatch, database_url, engine, capsys, driver):
    from paddle_billing_kit import cli

    monkeypatch.setattr(cli, "_has_asyncpg", lambda: driver == "asyncpg")
    if driver == "psycopg2":
        database_url = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    for key, value in {
        "PADDLE_API_KEY": "k",
        "PADDLE_CLIENT_TOKEN": "t",
        "PADDLE_WEBHOOK_SECRET": "s",
        "PADDLE_PRICE_PLANS": '{"pri_pro_m": "pro"}',
        "PADDLE_PLAN_ORDER": "free,pro",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(PaddleBilling, "client", property(lambda self: FakePaddleClient()))

    assert cli_main(["reconcile", "--database-url", database_url]) == 0
    assert '"checked": 0' in capsys.readouterr().out
