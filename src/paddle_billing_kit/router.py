import json
import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from paddle_billing_kit.handlers import WebhookEvent
from paddle_billing_kit.signature import HEADER, verify_signature

if TYPE_CHECKING:
    from paddle_billing_kit.service import PaddleBilling

logger = logging.getLogger(__name__)


def build_router(billing: "PaddleBilling") -> APIRouter:
    router = APIRouter(tags=["paddle"])

    @router.post("/webhooks/paddle", include_in_schema=False)
    async def paddle_webhook(request: Request) -> JSONResponse:
        # Signature is computed over the exact bytes Paddle sent; never re-serialize.
        raw_body = await request.body()
        settings = billing.settings
        if not verify_signature(
            raw_body,
            request.headers.get(HEADER),
            settings.webhook_secret.get_secret_value(),
            settings.webhook_tolerance_seconds,
        ):
            return JSONResponse({"detail": "invalid signature"}, status_code=401)

        try:
            event = WebhookEvent.from_payload(json.loads(raw_body))
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"detail": "malformed payload"}, status_code=400)

        try:
            result = await billing.process_event(event)
        except Exception:
            # Non-2xx makes Paddle retry the delivery later.
            logger.exception("Failed to process Paddle event %s (%s)", event.event_id, event.event_type)
            return JSONResponse({"detail": "processing failed"}, status_code=500)

        return JSONResponse({"status": result.value})

    return router
