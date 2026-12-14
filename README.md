# paddle-billing-kit

Reusable [Paddle Billing](https://developer.paddle.com) integration for **FastAPI + SQLAlchemy 2.0 (async or sync) + Alembic + PostgreSQL** (works with Neon). Built on the official [`paddle-python-sdk`](https://github.com/PaddleHQ/paddle-python-sdk).

> The SDK's import name is `paddle_billing`, so this package is imported as `paddle_billing_kit`.

What you get:

- `POST /webhooks/paddle`: verifies `Paddle-Signature` over the raw body, rejects invalid or replayed requests, and processes each event idempotently.
- `subscriptions` and `paddle_events` tables with an Alembic migration on its own branch.
- `get_active_plan`, `create_portal_session`, `change_plan`, `reconcile_all`.
- A `require_plan(min_plan)` FastAPI dependency.

## Install

```bash
# async app (asyncpg):
pip install "paddle-billing-kit[asyncpg] @ git+https://github.com/vlajkovmilos-create/paddle-billing-kit.git@main"
# sync app (psycopg2):
pip install "paddle-billing-kit[psycopg2] @ git+https://github.com/vlajkovmilos-create/paddle-billing-kit.git@main"
# or, while developing: pip install -e /path/to/paddle-billing-kit
```

Requires Python 3.11+, SQLAlchemy 2.0+, pydantic-settings 2.5+, FastAPI 0.110+, Alembic 1.13+.

## Configuration

All settings come from `PADDLE_*` env vars (see `.env.example`):

| Variable | Required | Meaning |
|---|---|---|
| `PADDLE_ENV` | | `sandbox` (default) or `production` |
| `PADDLE_API_KEY` | ✓ | Server-side API key |
| `PADDLE_CLIENT_TOKEN` | ✓ | For Paddle.js on the frontend (exposed as `settings.client_token`) |
| `PADDLE_WEBHOOK_SECRET` | ✓ | Secret of the notification destination |
| `PADDLE_PRICE_PLANS` | ✓ | JSON `{"pri_…": "basic", "pri_…": "pro"}` |
| `PADDLE_PLAN_ORDER` | ✓ | `free,basic,pro`, lowest plan first. The first entry is what users without a subscription get. |
| `PADDLE_PAST_DUE_IS_ACTIVE` | | `true` (default): keep access while Paddle retries a failed renewal |
| `PADDLE_WEBHOOK_TOLERANCE_SECONDS` | | Max age of a signature timestamp, default `5` |
| `PADDLE_PRORATION_BILLING_MODE` | | Used by `change_plan`, default `prorated_immediately` |

`PaddleSettings()` does not read `.env` by itself. If your app doesn't load it, use `PaddleSettings(_env_file=".env")`.

## Wiring into an app

```python
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from paddle_billing_kit import PaddleBilling, PaddleSettings, to_asyncpg_url

engine = create_async_engine(to_asyncpg_url(os.environ["DATABASE_URL"]))
billing = PaddleBilling(
    settings=PaddleSettings(),
    session_factory=async_sessionmaker(engine),
    current_user_id=get_current_user_id,  # your auth dependency; returns the user's id (or None)
)

app = FastAPI()
app.include_router(billing.router)  # POST /webhooks/paddle


@app.get("/reports", dependencies=[Depends(billing.require_plan("pro"))])
async def reports(): ...


@app.get("/dashboard")
async def dashboard(plan: str = Depends(billing.require_plan("basic"))):
    return {"plan": plan}
```

### Sync SQLAlchemy apps

Pass a regular `sessionmaker` instead. The public API stays the same (`await billing.…`). Database work runs in Starlette's threadpool, so it never blocks the event loop and uses your existing engine and pool:

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

engine = create_engine(os.environ["DATABASE_URL"])  # postgresql+psycopg2://…
billing = PaddleBilling(settings=PaddleSettings(), session_factory=sessionmaker(engine), current_user_id=...)
```

To check access from sync code inside your own session and transaction (e.g. a `def` route or a cron task), use:

```python
plan = billing.get_active_plan_sync(db, user_id)  # db: sqlalchemy.orm.Session
```

> SQLAlchemy 2.1 changed the default driver for `postgresql://` to psycopg 3. With psycopg2, write `postgresql+psycopg2://` explicitly. The CLI already does this.

`require_plan` returns **401** if `current_user_id` returns `None`. It returns **403** with
`{"error": "plan_required", "required_plan": ..., "current_plan": ...}` if the user's plan ranks lower than `min_plan`.

### Neon notes

- psycopg2 accepts Neon's URL as is.
- `to_asyncpg_url` converts Neon's `postgresql://…?sslmode=require&channel_binding=require` into a URL asyncpg accepts.
- If you use the **pooled** host (`-pooler`, PgBouncer in transaction mode), disable asyncpg's statement cache:
  `create_async_engine(url, connect_args={"statement_cache_size": 0})`.

## Checkout: passing the user id

The webhook reads the owner from `custom_data.user_id`, so set it when opening Paddle.js checkout:

```js
Paddle.Checkout.open({
  items: [{ priceId: "pri_…", quantity: 1 }],
  customData: { user_id: "<current user id>" },
});
```

The first `user_id` stored for a subscription is kept. A later `custom_data` with a different value is logged and ignored. A subscription event that has no `user_id` and no matching stored row is still acknowledged (200), but it is recorded in `paddle_events.error` as `skipped: …`.

## Database migration (Alembic)

The migration lives on its own branch (`paddle_billing`), so it doesn't interfere with your migration history.

`alembic.ini`:

```ini
path_separator = space
version_locations = %(here)s/alembic/versions paddle_billing_kit:migrations/versions
```

`env.py`:

```python
import paddle_billing_kit
target_metadata = [Base.metadata, paddle_billing_kit.metadata]
```

Then:

```bash
alembic upgrade heads   # note: "heads", the package branch is a separate head
```

Tables: `subscriptions` and `paddle_events`. Make sure your app doesn't already have tables with these names. `user_id` is `VARCHAR(64)`, so int, UUID and string ids all work, and there is no FK to your users table.

## Webhook processing

Set the destination URL in Paddle to `https://<host>/webhooks/paddle` and subscribe to at least:
`subscription.created`, `subscription.updated`, `subscription.canceled`, `subscription.past_due`,
`transaction.completed`, `transaction.payment_failed`. The `subscription.activated`, `paused`, `resumed`, `trialing` and `imported` events are handled too.

Each delivery goes through these steps:

1. **Signature check.** HMAC-SHA256 of `"{ts}:{raw_body}"` is compared through the SDK's `PaddleSignature`. If the timestamp is outside the tolerance, the request is rejected. Invalid requests get 401 and nothing is written to the database. This check does not honour the SDK's `TEST_MODE` env var, so replay protection can't be disabled by accident.
2. **Event recorded.** The event is stored with `INSERT … ON CONFLICT (event_id) DO NOTHING` and committed.
3. **Event applied.** The event row is locked with `SELECT … FOR UPDATE`. If it is already processed, the response is `{"status": "duplicate"}`. Otherwise the change is applied and the row is marked `processed`, all in one transaction. Concurrent duplicate deliveries are serialized by the lock.
4. **Failures.** If processing fails, the endpoint returns 500 and Paddle retries. The row stays `processed=false` with `error` filled in.
5. **Out-of-order events.** Paddle does not guarantee delivery order. Each subscription stores `last_event_at` (Paddle's `updated_at`), and older states never overwrite newer ones.

State rules:

- Plan comes from the highest-ranked mapped price among the subscription's active items, so add-ons are ignored. A price missing from `PADDLE_PRICE_PLANS` gives `plan = NULL`, which grants no access.
- Active statuses are `active` and `trialing`, plus `past_due` when `PADDLE_PAST_DUE_IS_ACTIVE` is true.
- A scheduled cancellation (`scheduled_change.action == "cancel"`) keeps access until Paddle sends `subscription.canceled`.
- `transaction.*` events don't change state. They only trigger hooks.

### Hooks

```python
@billing.on("transaction.payment_failed")
async def notify(event, subscription):  # subscription may be None
    await send_email(subscription.user_id, ...)

@billing.on("*")  # every event
def log_event(event, subscription): ...
```

Hooks run **after commit, at most once** per event. A failing hook is logged and does not trigger a retry. Keep hooks fast, or have them enqueue a task.

### Transactional callbacks

Use these when your own tables must change together with the billing state, for example an `accounts.status` column that the rest of your app reads. They are sync functions that get the package's `Session` and run **inside the same transaction**. If one raises, everything rolls back: the webhook answers 500 and Paddle retries. Async functions are rejected at registration.

```python
@billing.on_subscription_saved
def sync_account(session, subscription):
    # Runs on every stored state: webhook, change_plan and reconcile_all.
    # It also runs when an out-of-order event was ignored, with the current row, so it must be idempotent.
    subs = billing.get_subscriptions_sync(session, subscription.user_id)
    account = session.get(Account, subscription.user_id)
    account.status = "active" if any(s.status == "active" for s in subs) else "inactive"


@billing.in_transaction("transaction.completed")  # "*" for every event type
def reset_quota(session, event, subscription):
    # Exactly once per processed event; not run for duplicates or skipped events.
    ...
```

Derive host state from **all** of a user's subscriptions, not only the one passed in. Otherwise a late event for an old, canceled subscription can overwrite the state of a newer active one.

## Service API

```python
await billing.get_active_plan(user_id)        # -> "pro" | ... | default plan
await billing.create_portal_session(user_id)  # -> PortalLinks(overview_url, subscriptions=[SubscriptionLinks(...)])
await billing.change_plan(user_id, "pri_…")   # -> Subscription (local row, already updated)
await billing.reconcile_all()                 # -> ReconcileReport
```

Errors are subclasses of `BillingError`: `NoCustomerError`, `NoActiveSubscriptionError`, `UnknownPriceError`. Paddle API errors are raised as the SDK's `paddle_billing.Exceptions.ApiError`.

`change_plan` loads the current items from Paddle and replaces only the plan item, keeping add-ons. It uses the configured proration mode. With `prorated_immediately`, Paddle charges right away and rejects the change if the payment fails.

## Daily reconciliation

`reconcile_all` lists every subscription in Paddle and upserts it. It repairs missed webhooks and is safe to run at any time, because of the same `last_event_at` guard. The report lists:

- `checked` and `updated`: how many subscriptions were read and how many changed;
- `skipped`: subscriptions with no user id;
- `errors`: per-subscription failures; the run continues past them;
- `missing_in_paddle`: rows that exist locally but not in Paddle.

```bash
# cron: 0 3 * * *
DATABASE_URL=postgresql://… PADDLE_API_KEY=… … paddle-billing-kit reconcile
# or: python -m paddle_billing_kit reconcile --database-url …
```

The command prints the report as JSON and exits 1 if any subscription failed.

## Testing helpers for host apps

```python
from paddle_billing_kit import build_signature_header

body = json.dumps(payload).encode()
client.post("/webhooks/paddle", content=body,
            headers={"Paddle-Signature": build_signature_header(body, secret)})
```

## Developing this package

```bash
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/pytest
```

By default the tests start an embedded PostgreSQL through `pgserver`, so no Docker is needed. To use a different database, set `TEST_DATABASE_URL=postgresql+asyncpg://…`, for example a throwaway Neon branch. **The suite drops and truncates the `subscriptions` and `paddle_events` tables there.**
