import pytest
from pydantic import ValidationError

from paddle_billing_kit import PaddleSettings

from .conftest import make_settings


def test_reads_env(monkeypatch):
    monkeypatch.setenv("PADDLE_ENV", "production")
    monkeypatch.setenv("PADDLE_API_KEY", "key")
    monkeypatch.setenv("PADDLE_CLIENT_TOKEN", "live_token")
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "secret")
    monkeypatch.setenv("PADDLE_PRICE_PLANS", '{"pri_1": "basic", "pri_2": "pro"}')
    monkeypatch.setenv("PADDLE_PLAN_ORDER", "free, basic ,pro")
    monkeypatch.setenv("PADDLE_PAST_DUE_IS_ACTIVE", "false")

    s = PaddleSettings()

    assert s.env == "production"
    assert s.api_key.get_secret_value() == "key"
    assert s.price_plans == {"pri_1": "basic", "pri_2": "pro"}
    assert s.plan_order == ["free", "basic", "pro"]
    assert s.default_plan == "free"
    assert s.active_statuses == {"active", "trialing"}


def test_secrets_are_masked():
    s = make_settings()
    assert "pdl_ntfset_test_secret" not in repr(s)


def test_plan_helpers():
    s = make_settings()
    assert s.plan_for_price("pri_pro_m") == "pro"
    assert s.plan_for_price("pri_unknown") is None
    assert s.plan_for_price(None) is None
    assert s.plan_rank("free") < s.plan_rank("basic") < s.plan_rank("pro")
    with pytest.raises(ValueError):
        s.plan_rank("enterprise")


def test_past_due_counts_as_active_by_default():
    assert "past_due" in make_settings().active_statuses


@pytest.mark.parametrize(
    "overrides",
    [
        {"env": "staging"},
        {"plan_order": []},
        {"plan_order": ["free", "pro", "pro"]},
        {"price_plans": {"pri_x": "enterprise"}},
        {"webhook_tolerance_seconds": 0},
        {"proration_billing_mode": "whenever"},
    ],
)
def test_rejects_invalid_config(overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


def test_plan_order_accepts_json_list(monkeypatch):
    monkeypatch.setenv("PADDLE_API_KEY", "key")
    monkeypatch.setenv("PADDLE_CLIENT_TOKEN", "token")
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "secret")
    monkeypatch.setenv("PADDLE_PRICE_PLANS", '{"pri_1": "pro"}')
    monkeypatch.setenv("PADDLE_PLAN_ORDER", '["free", "pro"]')
    assert PaddleSettings().plan_order == ["free", "pro"]
