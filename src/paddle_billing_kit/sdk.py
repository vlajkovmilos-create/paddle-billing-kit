"""Thin layer over the official (synchronous) paddle-python-sdk."""

from collections.abc import Callable
from typing import TypeVar

from paddle_billing import Client, Environment, Options
from starlette.concurrency import run_in_threadpool

from paddle_billing_kit.config import PaddleSettings

T = TypeVar("T")


def build_client(settings: PaddleSettings) -> Client:
    environment = Environment.SANDBOX if settings.env == "sandbox" else Environment.PRODUCTION
    return Client(settings.api_key.get_secret_value(), options=Options(environment))


async def call(fn: Callable[..., T], *args, **kwargs) -> T:
    """Run a blocking SDK call without stalling the event loop."""
    return await run_in_threadpool(fn, *args, **kwargs)
