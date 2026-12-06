"""Inbound channel webhook payloads and normalized lead event contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class ChannelType(StrEnum):
    """Canonical monday.com Channel Status labels."""

    WHATSAPP = "WhatsApp"
    MISSED_CALL = "Missed Call (SIP)"
    VOICE_NOTE = "Voice Note"
    WEB_FORM = "Web Form"


class WhatsAppInboundPayload(BaseModel):
    """Simulated WhatsApp Business / Cloud API inbound message event."""

    message_id: str | None = None
    from_phone: str
    sender_name: str | None = None
    company_name: str | None = None
    text: str = ""
    is_voice_note: bool = False
    voice_duration_sec: int | None = Field(default=None, ge=0)
    timestamp_iso: str | None = None


class VoipMissedCallPayload(BaseModel):
    """SIP / PBX missed-call metadata + optional transcribed voice-note."""

    call_id: str | None = None
    caller_phone: str
    caller_name: str | None = None
    company_name: str | None = None
    duration_sec: int = Field(default=0, ge=0)
    sip_trunk: str = "il-tlv-sip-01"
    voicemail_transcript: str = ""
    timestamp_iso: str | None = None


class WebFormInboundPayload(BaseModel):
    """B2B marketing website demo / contact form payload."""

    submission_id: str | None = None
    full_name: str = ""
    company_name: str = ""
    email: str = ""
    phone: str = ""
    employee_count: int | None = Field(default=None, ge=1)
    message: str = ""
    utm_source: str | None = None
    timestamp_iso: str | None = None


class NormalizedContact(BaseModel):
    """Canonicalized contact identity used for CRM upsert & deduplication."""

    display_name: str
    company_name: str | None = None
    phone_e164: str | None = None
    phone_country_iso2: str | None = None
    email: str | None = None
    lead_key: str


class NormalizedInboundEvent(BaseModel):
    """Channel-agnostic normalized inbound event entering the triage pipeline."""

    event_id: str
    channel: ChannelType
    contact: NormalizedContact
    sanitized_text: str
    raw_text: str
    call_duration_sec: int | None = None
    employee_count: int | None = None
    received_at_iso: str
    raw_payload_json: str
