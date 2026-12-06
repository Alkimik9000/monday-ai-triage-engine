"""FastAPI routes for monday.com bi-directional webhook challenge & status events."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from triage_engine.domain.monday_models import MondayChallengePayload, MondayWebhookEnvelope

router = APIRouter(tags=["monday-hitl-webhook"])


@router.post("/api/v1/webhooks/monday/{webhook_token}")
async def receive_monday_webhook(
    webhook_token: str,
    request: Request,
) -> dict[str, Any]:
    """Handle monday.com URL Challenge Verification and status-change HITL events."""
    settings = request.app.state.settings
    expected_token: str = settings.monday_webhook_path_token

    # Constant-time secret check; return 404 so internet scanners receive zero signal
    if not hmac.compare_digest(webhook_token, expected_token):
        raise HTTPException(status_code=404, detail="Not Found")

    raw_body: dict[str, Any] = await request.json()

    # 1. URL Challenge Verification MUST execute BEFORE parsing event fields
    if "challenge" in raw_body:
        challenge_model = MondayChallengePayload.model_validate(raw_body)
        return {"challenge": challenge_model.challenge}

    # 2. Parse incoming status-change event and dispatch deterministically
    envelope = MondayWebhookEnvelope.model_validate(raw_body)
    dispatcher = request.app.state.hitl_dispatcher
    result = await dispatcher.handle_event(envelope.event)
    return dict(result.model_dump())
