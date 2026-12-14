import time

import pytest
from sqlalchemy import func, select

from paddle_billing_kit import PaddleEvent, build_signature_header, verify_signature

from .conftest import WEBHOOK_SECRET
from .factories import event, signed, subscription_data

BODY = b'{"event_id":"evt_1","event_type":"subscription.created"}'
NOW = 1_800_000_000


def header(body=BODY, secret=WEBHOOK_SECRET, ts=NOW):
    return build_signature_header(body, secret, ts)


def test_valid_signature():
    assert verify_signature(BODY, header(), WEBHOOK_SECRET, now=NOW)


def test_matches_paddle_documented_format():
    # h1 = HMAC-SHA256(secret, f"{ts}:{raw_body}") — computed independently of our helper.
    import hashlib
    import hmac

    digest = hmac.new(WEBHOOK_SECRET.encode(), f"{NOW}:".encode() + BODY, hashlib.sha256).hexdigest()
    assert verify_signature(BODY, f"ts={NOW};h1={digest}", WEBHOOK_SECRET, now=NOW)


@pytest.mark.parametrize(
    "body,sig_header",
    [
        (BODY + b" ", header()),  # body modified (even whitespace)
        (BODY, header(secret="wrong")),  # wrong secret
        (BODY, None),  # missing header
        (BODY, ""),
        (BODY, "garbage"),
        (BODY, f"ts={NOW}"),  # no h1
        (BODY, "ts=abc;h1=00"),
        (BODY, f"ts={NOW};h1=a=b"),
        (BODY, f"ts={NOW};v1=00"),  # unknown key
        (b"\xff\xfe", build_signature_header(b"\xff\xfe", WEBHOOK_SECRET, NOW)),  # non-UTF-8 body
    ],
)
def test_rejects_invalid(body, sig_header):
    assert not verify_signature(body, sig_header, WEBHOOK_SECRET, now=NOW)


def test_accepts_if_any_h1_matches():
    valid = header().split("h1=")[1]
    assert verify_signature(BODY, f"ts={NOW};h1={'0' * 64};h1={valid}", WEBHOOK_SECRET, now=NOW)


@pytest.mark.parametrize("skew", [-6, 6, -3600])
def test_rejects_timestamp_outside_tolerance(skew):
    assert not verify_signature(BODY, header(ts=NOW + skew), WEBHOOK_SECRET, tolerance_seconds=5, now=NOW)


@pytest.mark.parametrize("skew", [-5, 0, 5])
def test_accepts_timestamp_within_tolerance(skew):
    assert verify_signature(BODY, header(ts=NOW + skew), WEBHOOK_SECRET, tolerance_seconds=5, now=NOW)


def test_sdk_test_mode_env_does_not_disable_replay_protection(monkeypatch):
    monkeypatch.setenv("TEST_MODE", "1")
    assert not verify_signature(BODY, header(ts=NOW - 3600), WEBHOOK_SECRET, now=NOW)


async def _event_count(session_factory) -> int:
    async with session_factory() as s:
        return await s.scalar(select(func.count()).select_from(PaddleEvent))


async def test_endpoint_rejects_bad_signature_without_db_writes(client, session_factory):
    body, headers = signed(event("subscription.created", subscription_data()), secret="wrong")
    resp = await client.post("/webhooks/paddle", content=body, headers=headers)
    assert resp.status_code == 401
    assert await _event_count(session_factory) == 0


async def test_endpoint_rejects_replayed_request(client, session_factory):
    body, headers = signed(event("subscription.created", subscription_data()), timestamp=int(time.time()) - 600)
    resp = await client.post("/webhooks/paddle", content=body, headers=headers)
    assert resp.status_code == 401
    assert await _event_count(session_factory) == 0


async def test_endpoint_verifies_raw_bytes_not_reparsed_json(client):
    # Same JSON semantics, different bytes: the signature must not match.
    body, headers = signed(event("subscription.created", subscription_data()))
    altered = body.replace(b'": ', b'":')
    assert altered != body
    resp = await client.post("/webhooks/paddle", content=altered, headers=headers)
    assert resp.status_code == 401


async def test_endpoint_accepts_valid_signature(client):
    body, headers = signed(event("subscription.created", subscription_data()))
    resp = await client.post("/webhooks/paddle", content=body, headers=headers)
    assert resp.status_code == 200
    assert resp.json() == {"status": "processed"}


async def test_endpoint_rejects_malformed_payload_with_valid_signature(client):
    bad_payloads = (
        b"not json",
        b'{"event_id": "evt_1"}',
        b'{"event_id":"e","event_type":"t","occurred_at":"x","data":{}}',
    )
    for raw in bad_payloads:
        resp = await client.post(
            "/webhooks/paddle", content=raw, headers={"Paddle-Signature": build_signature_header(raw, WEBHOOK_SECRET)}
        )
        assert resp.status_code == 400
