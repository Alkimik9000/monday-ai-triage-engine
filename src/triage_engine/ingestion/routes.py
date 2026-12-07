"""FastAPI inbound webhook endpoints for WhatsApp, SIP/VoIP missed calls, and Web Forms."""

from __future__ import annotations

import hashlib
import hmac

from fastapi import APIRouter, Depends, HTTPException, Request

from triage_engine.domain.events import (
    VoipMissedCallPayload,
    WebFormInboundPayload,
    WhatsAppInboundPayload,
)
from triage_engine.ingestion.normalizer import (
    normalize_voip_event,
    normalize_webform_event,
    normalize_whatsapp_event,
)
from triage_engine.pipeline.orchestrator import PipelineResult, TriageOrchestrator


async def verify_inbound_webhook_auth(request: Request) -> None:
    """Enforce X-Webhook-Secret or HMAC-SHA256 X-Hub-Signature-256 when configured."""
    expected: str = request.app.state.settings.inbound_webhook_secret.strip()
    if not expected:
        return

    provided_secret = request.headers.get("x-webhook-secret", "")
    if provided_secret and hmac.compare_digest(provided_secret, expected):
        return

    provided_sig = request.headers.get("x-hub-signature-256", "")
    if provided_sig:
        raw_body = await request.body()
        expected_sig = (
            "sha256=" + hmac.new(expected.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        )
        if hmac.compare_digest(provided_sig.lower(), expected_sig.lower()):
            return

    raise HTTPException(
        status_code=401,
        detail="Invalid or missing inbound webhook authentication",
    )


router = APIRouter(
    prefix="/api/v1/webhooks/inbound",
    tags=["inbound-webhooks"],
    dependencies=[Depends(verify_inbound_webhook_auth)],
)


def _get_orchestrator(request: Request) -> TriageOrchestrator:
    orchestrator: TriageOrchestrator = request.app.state.orchestrator
    return orchestrator


@router.post("/whatsapp", response_model=PipelineResult)
async def ingest_whatsapp_webhook(
    payload: WhatsAppInboundPayload,
    request: Request,
) -> PipelineResult:
    """Ingest simulated WhatsApp Cloud API text or voice-note transcript webhook."""
    region: str = request.app.state.settings.default_phone_region
    event = normalize_whatsapp_event(payload, default_region=region)
    return await _get_orchestrator(request).process(event)


@router.post("/voip", response_model=PipelineResult)
async def ingest_voip_missed_call_webhook(
    payload: VoipMissedCallPayload,
    request: Request,
) -> PipelineResult:
    """Ingest SIP / VoIP PBX missed-call metadata and optional voicemail transcript."""
    region: str = request.app.state.settings.default_phone_region
    event = normalize_voip_event(payload, default_region=region)
    return await _get_orchestrator(request).process(event)


@router.post("/webform", response_model=PipelineResult)
async def ingest_webform_webhook(
    payload: WebFormInboundPayload,
    request: Request,
) -> PipelineResult:
    """Ingest B2B website demo/contact form submission."""
    region: str = request.app.state.settings.default_phone_region
    event = normalize_webform_event(payload, default_region=region)
    return await _get_orchestrator(request).process(event)
