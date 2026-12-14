from datetime import timedelta

from sqlalchemy import select

from paddle_billing_kit import Subscription

from .conftest import db_scalar
from .factories import BASE_TIME, event, iso, signed, subscription_data


async def send(client, event_type, data, **kwargs):
    body, headers = signed(event(event_type, data, **kwargs))
    resp = await client.post("/webhooks/paddle", content=body, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["status"]


async def load(session_factory, sub_id="sub_01") -> Subscription:
    return await db_scalar(session_factory, select(Subscription).where(Subscription.paddle_subscription_id == sub_id))


def at(minutes: int):
    return BASE_TIME + timedelta(minutes=minutes)


async def test_created_stores_subscription(client, session_factory):
    await send(client, "subscription.created", subscription_data(status="trialing", user_id=42))

    sub = await load(session_factory)
    assert sub.user_id == "42"
    assert sub.paddle_customer_id == "ctm_01"
    assert sub.price_id == "pri_pro_m"
    assert sub.plan == "pro"
    assert sub.status == "trialing"
    assert sub.current_period_end == BASE_TIME + timedelta(days=30)
    assert sub.last_event_at == BASE_TIME


async def test_full_lifecycle(client, session_factory):
    await send(client, "subscription.created", subscription_data(price_ids=("pri_basic_m",), updated_at=at(0)))
    assert (await load(session_factory)).plan == "basic"

    # Upgrade
    await send(client, "subscription.updated", subscription_data(price_ids=("pri_pro_m",), updated_at=at(1)))
    sub = await load(session_factory)
    assert (sub.plan, sub.price_id, sub.status) == ("pro", "pri_pro_m", "active")

    # Renewal fails
    await send(client, "subscription.past_due", subscription_data(status="past_due", updated_at=at(2)))
    assert (await load(session_factory)).status == "past_due"

    # Payment recovered
    await send(client, "subscription.updated", subscription_data(status="active", updated_at=at(3)))
    assert (await load(session_factory)).status == "active"

    # Cancel at period end: still active, change is scheduled
    change = {"action": "cancel", "effective_at": iso(at(60 * 24 * 30)), "resume_at": None}
    await send(client, "subscription.updated", subscription_data(scheduled_change=change, updated_at=at(4)))
    sub = await load(session_factory)
    assert sub.status == "active"
    assert sub.scheduled_change == {**change, "effective_at": at(60 * 24 * 30).isoformat()}

    # Period ends
    await send(
        client, "subscription.canceled", subscription_data(status="canceled", period_end=None, updated_at=at(5))
    )
    sub = await load(session_factory)
    assert sub.status == "canceled"
    assert sub.scheduled_change is None
    assert sub.current_period_end is None


async def test_out_of_order_event_does_not_roll_back_state(client, session_factory):
    # Paddle delivered "canceled" before the older "updated".
    await send(client, "subscription.canceled", subscription_data(status="canceled", updated_at=at(10)))
    status = await send(client, "subscription.updated", subscription_data(status="active", updated_at=at(5)))

    assert status == "processed"
    sub = await load(session_factory)
    assert sub.status == "canceled"
    assert sub.last_event_at == at(10)


async def test_same_timestamp_is_applied(client, session_factory):
    await send(client, "subscription.created", subscription_data(status="trialing", updated_at=at(0)))
    await send(client, "subscription.activated", subscription_data(status="active", updated_at=at(0)))
    assert (await load(session_factory)).status == "active"


async def test_later_events_without_custom_data_use_stored_user(client, session_factory):
    await send(client, "subscription.created", subscription_data(user_id="user-1", updated_at=at(0)))
    data = subscription_data(user_id=None, status="paused", updated_at=at(1))
    status = await send(client, "subscription.updated", data)

    assert status == "processed"
    sub = await load(session_factory)
    assert (sub.user_id, sub.status) == ("user-1", "paused")


async def test_custom_data_cannot_reassign_owner(client, session_factory):
    await send(client, "subscription.created", subscription_data(user_id="user-1", updated_at=at(0)))
    await send(client, "subscription.updated", subscription_data(user_id="attacker", updated_at=at(1)))
    assert (await load(session_factory)).user_id == "user-1"


async def test_unmapped_price_grants_no_plan(client, session_factory):
    await send(client, "subscription.created", subscription_data(price_ids=("pri_legacy",)))
    sub = await load(session_factory)
    assert (sub.price_id, sub.plan) == ("pri_legacy", None)


async def test_highest_plan_wins_with_addons(client, session_factory):
    await send(client, "subscription.created", subscription_data(price_ids=("pri_addon", "pri_basic_m", "pri_pro_m")))
    sub = await load(session_factory)
    assert (sub.price_id, sub.plan) == ("pri_pro_m", "pro")


async def test_transaction_events_reach_hooks_with_subscription(client, billing, session_factory):
    seen = []
    billing.on("transaction.completed")(lambda ev, sub: seen.append(("completed", sub and sub.plan)))
    billing.on("transaction.payment_failed")(lambda ev, sub: seen.append(("failed", sub and sub.status)))

    await send(client, "subscription.created", subscription_data())
    txn = {"id": "txn_01", "status": "completed", "customer_id": "ctm_01", "subscription_id": "sub_01",
           "custom_data": {"user_id": "user-1"}}
    await send(client, "transaction.completed", txn)
    await send(client, "transaction.payment_failed", {**txn, "status": "past_due"})
    await send(client, "transaction.completed", {**txn, "id": "txn_02", "subscription_id": None})

    assert seen == [("completed", "pro"), ("failed", "active"), ("completed", None)]
    # Transactions don't change subscription state.
    assert (await load(session_factory)).status == "active"
