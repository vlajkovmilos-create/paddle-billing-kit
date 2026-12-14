import httpx
import pytest
from fastapi import Depends, FastAPI, Header

from paddle_billing_kit import PaddleBilling


async def current_user_id(x_user: str | None = Header(default=None)) -> str | None:
    # Stand-in for the host app's auth dependency.
    return x_user


@pytest.fixture
async def app_client(settings, session_factory):
    billing = PaddleBilling(settings=settings, session_factory=session_factory, current_user_id=current_user_id)
    app = FastAPI()

    @app.get("/basic", dependencies=[Depends(billing.require_plan("basic"))])
    async def basic_route():
        return {"ok": True}

    @app.get("/pro")
    async def pro_route(plan: str = Depends(billing.require_plan("pro"))):
        return {"plan": plan}

    @app.get("/free", dependencies=[Depends(billing.require_plan("free"))])
    async def free_route():
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_user_without_subscription(app_client):
    resp = await app_client.get("/basic", headers={"x-user": "u1"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == {"error": "plan_required", "required_plan": "basic", "current_plan": "free"}
    assert (await app_client.get("/free", headers={"x-user": "u1"})).status_code == 200


async def test_lower_plan_is_rejected_higher_accepted(app_client, seed):
    await seed(user_id="u1", price_ids=("pri_basic_m",))
    assert (await app_client.get("/basic", headers={"x-user": "u1"})).status_code == 200
    resp = await app_client.get("/pro", headers={"x-user": "u1"})
    assert resp.status_code == 403
    assert resp.json()["detail"]["current_plan"] == "basic"


async def test_higher_plan_passes_lower_requirement(app_client, seed):
    await seed(user_id="u1", price_ids=("pri_pro_m",))
    assert (await app_client.get("/basic", headers={"x-user": "u1"})).status_code == 200
    resp = await app_client.get("/pro", headers={"x-user": "u1"})
    assert resp.json() == {"plan": "pro"}


async def test_canceled_subscription_loses_access(app_client, seed):
    await seed(user_id="u1", status="canceled")
    assert (await app_client.get("/basic", headers={"x-user": "u1"})).status_code == 403


async def test_other_users_subscription_does_not_count(app_client, seed):
    await seed(user_id="u2")
    assert (await app_client.get("/basic", headers={"x-user": "u1"})).status_code == 403


async def test_unauthenticated(app_client):
    assert (await app_client.get("/basic")).status_code == 401


def test_unknown_plan_fails_at_definition(settings, session_factory):
    billing = PaddleBilling(settings=settings, session_factory=session_factory, current_user_id=current_user_id)
    with pytest.raises(ValueError, match="enterprise"):
        billing.require_plan("enterprise")


def test_requires_current_user_dependency(settings, session_factory):
    billing = PaddleBilling(settings=settings, session_factory=session_factory)
    with pytest.raises(RuntimeError):
        billing.require_plan("basic")
