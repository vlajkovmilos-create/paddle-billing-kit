import asyncio

from sqlalchemy import func, select

from paddle_billing_kit import PaddleEvent, Subscription, handlers

from .factories import event, signed, subscription_data


async def post(client, payload):
    body, headers = signed(payload)
    return await client.post("/webhooks/paddle", content=body, headers=headers)


async def count(session_factory, model) -> int:
    async with session_factory() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def get_event(session_factory, event_id) -> PaddleEvent:
    async with session_factory() as s:
        return await s.scalar(select(PaddleEvent).where(PaddleEvent.event_id == event_id))


async def test_duplicate_delivery_is_processed_once(client, billing, session_factory):
    calls = []
    billing.on("subscription.created")(lambda ev, sub: calls.append(ev.event_id))
    payload = event("subscription.created", subscription_data())

    first = await post(client, payload)
    second = await post(client, payload)

    assert first.json() == {"status": "processed"}
    assert second.status_code == 200
    assert second.json() == {"status": "duplicate"}
    assert await count(session_factory, PaddleEvent) == 1
    assert await count(session_factory, Subscription) == 1
    assert calls == [payload["event_id"]]

    stored = await get_event(session_factory, payload["event_id"])
    assert stored.processed and stored.processed_at is not None and stored.error is None
    assert stored.type == "subscription.created"
    assert stored.payload == payload


async def test_concurrent_duplicate_deliveries(client, billing, session_factory):
    calls = []

    async def slow_hook(ev, sub):
        calls.append(ev.event_id)

    billing.on("*")(slow_hook)
    payload = event("subscription.created", subscription_data())

    responses = await asyncio.gather(*(post(client, payload) for _ in range(5)))

    statuses = sorted(r.json()["status"] for r in responses)
    assert all(r.status_code == 200 for r in responses)
    assert statuses == ["duplicate"] * 4 + ["processed"]
    assert calls == [payload["event_id"]]
    assert await count(session_factory, PaddleEvent) == 1


async def test_failed_processing_returns_500_and_retry_succeeds(client, session_factory, monkeypatch):
    original = handlers.handle_event
    attempts = 0

    async def flaky(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("db hiccup")
        return await original(*args, **kwargs)

    monkeypatch.setattr(handlers, "handle_event", flaky)
    payload = event("subscription.created", subscription_data())

    first = await post(client, payload)
    assert first.status_code == 500
    stored = await get_event(session_factory, payload["event_id"])
    assert stored is not None and not stored.processed
    assert "db hiccup" in stored.error
    assert await count(session_factory, Subscription) == 0

    # Paddle retries the same event.
    retry = await post(client, payload)
    assert retry.json() == {"status": "processed"}
    stored = await get_event(session_factory, payload["event_id"])
    assert stored.processed and stored.error is None
    assert await count(session_factory, Subscription) == 1


async def test_failing_hook_does_not_fail_webhook(client, billing, session_factory):
    def broken(ev, sub):
        raise ValueError("boom")

    billing.on("subscription.created")(broken)
    resp = await post(client, event("subscription.created", subscription_data()))
    assert resp.json() == {"status": "processed"}
    assert await count(session_factory, Subscription) == 1


async def test_missing_user_id_is_acknowledged_and_recorded(client, session_factory):
    payload = event("subscription.created", subscription_data(user_id=None))

    resp = await post(client, payload)

    assert resp.status_code == 200
    assert resp.json() == {"status": "skipped"}
    stored = await get_event(session_factory, payload["event_id"])
    assert stored.processed and "custom_data.user_id" in stored.error
    assert await count(session_factory, Subscription) == 0


async def test_unknown_event_type_is_acknowledged(client, session_factory):
    payload = event("customer.updated", {"id": "ctm_01", "updated_at": "2026-12-01T10:00:00Z"})
    resp = await post(client, payload)
    assert resp.json() == {"status": "processed"}
    assert (await get_event(session_factory, payload["event_id"])).processed
