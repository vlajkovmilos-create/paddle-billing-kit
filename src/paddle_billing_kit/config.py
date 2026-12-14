from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

ProrationMode = Literal[
    "prorated_immediately",
    "prorated_next_billing_period",
    "full_immediately",
    "full_next_billing_period",
    "do_not_bill",
]


class PaddleSettings(BaseSettings):
    """Paddle configuration read from PADDLE_* environment variables.

    Pass ``_env_file=".env"`` when instantiating if the host app does not load .env itself.
    """

    model_config = SettingsConfigDict(env_prefix="PADDLE_", extra="ignore")

    env: Literal["sandbox", "production"] = "sandbox"
    api_key: SecretStr
    client_token: str
    webhook_secret: SecretStr
    # JSON object in env: {"pri_123": "pro", ...}
    price_plans: dict[str, str]
    # Comma-separated in env, lowest plan first: "free,basic,pro". Always a list after
    # validation; the "| str" only lets pydantic-settings (any version >= 2.5) pass the raw
    # string through when it is not JSON instead of failing.
    plan_order: list[str] | str
    # Keep access while Paddle retries a failed renewal (dunning).
    past_due_is_active: bool = True
    # Max allowed clock difference for Paddle-Signature timestamps (replay protection).
    webhook_tolerance_seconds: int = 5
    proration_billing_mode: ProrationMode = "prorated_immediately"

    @field_validator("plan_order", mode="before")
    @classmethod
    def _split_plan_order(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def _check_plans(self) -> "PaddleSettings":
        if not self.plan_order:
            raise ValueError("PADDLE_PLAN_ORDER must list at least one plan")
        if len(set(self.plan_order)) != len(self.plan_order):
            raise ValueError("PADDLE_PLAN_ORDER contains duplicates")
        unknown = set(self.price_plans.values()) - set(self.plan_order)
        if unknown:
            raise ValueError(f"PADDLE_PRICE_PLANS references plans missing from PADDLE_PLAN_ORDER: {sorted(unknown)}")
        if self.webhook_tolerance_seconds <= 0:
            raise ValueError("PADDLE_WEBHOOK_TOLERANCE_SECONDS must be positive")
        return self

    @property
    def default_plan(self) -> str:
        """Plan for users without an active subscription."""
        return self.plan_order[0]

    @property
    def active_statuses(self) -> frozenset[str]:
        statuses = {"active", "trialing"}
        if self.past_due_is_active:
            statuses.add("past_due")
        return frozenset(statuses)

    def plan_for_price(self, price_id: str | None) -> str | None:
        return self.price_plans.get(price_id) if price_id else None

    def plan_rank(self, plan: str) -> int:
        try:
            return self.plan_order.index(plan)
        except ValueError:
            raise ValueError(f"Unknown plan {plan!r}; known plans: {self.plan_order}") from None


def to_asyncpg_url(url: str) -> str:
    """Convert a libpq-style URL (as Neon provides it) to one SQLAlchemy+asyncpg accepts.

    postgresql://u:p@host/db?sslmode=require&channel_binding=require
      -> postgresql+asyncpg://u:p@host/db?ssl=require
    """
    parsed = make_url(url)
    query = dict(parsed.query)
    if "sslmode" in query:
        query.setdefault("ssl", query.pop("sslmode"))
    # asyncpg has no channel_binding option; it negotiates SCRAM itself.
    query.pop("channel_binding", None)
    return parsed.set(drivername="postgresql+asyncpg", query=query).render_as_string(hide_password=False)
