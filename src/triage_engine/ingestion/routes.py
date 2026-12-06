"""FastAPI inbound webhook endpoints for WhatsApp, SIP/VoIP missed calls, and Web Forms."""

from __future__ import annotations

from fastapi import APIRouter, Request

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

router = APIRouter(prefix="/api/v1/webhooks/inbound", tags=["inbound-webhooks"])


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
