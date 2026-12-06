"""Deterministic phone (E.164 IL/Global), email, and Hebrew RTL text normalizer."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

import phonenumbers
from email_validator import EmailNotValidError, validate_email
from phonenumbers import NumberParseException, PhoneNumberFormat

from triage_engine.domain.events import (
    ChannelType,
    NormalizedContact,
    NormalizedInboundEvent,
    VoipMissedCallPayload,
    WebFormInboundPayload,
    WhatsAppInboundPayload,
)

# Invisible Unicode BiDi / zero-width marks frequently injected by WhatsApp mobile clients
_BIDI_AND_CONTROL_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
# Matches +972-054-... or +972 (0)54... where callers leave the domestic trunk '0' after country code
_IL_TRUNK_ZERO_RE = re.compile(r"^\+972[\s\-]*\(?\s*0\s*\)?[\s\-]*(\d.*)$")


def sanitize_rtl_text(raw_text: str) -> str:
    """Strip invisible BiDi/control chars while preserving clean Hebrew/Cyrillic/UTF-8 text."""
    if not raw_text:
        return ""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _BIDI_AND_CONTROL_RE.sub("", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def normalize_phone(
    raw_phone: str | None,
    default_region: str = "IL",
) -> tuple[str | None, str | None]:
    """Parse messy Israeli/international phone numbers into strict (E.164, ISO-2) tuple.

    Handles '054-123-4567', '00-972-54-1234567', '+972-054-1234567', '972541234567',
    and international '+44...' / '+1...'. Returns (None, None) for short codes or invalid input.
    """
    if not raw_phone:
        return None, None

    candidate = sanitize_rtl_text(raw_phone)
    # Reject star/hash short codes like *2700 immediately
    if "*" in candidate or "#" in candidate:
        return None, None

    # Keep only leading '+', digits, spaces, hyphens, parentheses
    candidate = re.sub(r"[^\d+\s\-()]", "", candidate).strip()
    if not candidate:
        return None, None

    # Convert international 00 prefix (e.g. 00-972-58-777-8899) to '+'
    if re.match(r"^00[\s\-]*\d", candidate):
        candidate = "+" + re.sub(r"^00[\s\-]*", "", candidate)

    # Handle bare 9725... (common in WhatsApp Cloud API 'from' field without '+')
    digits_only = re.sub(r"\D", "", candidate)
    if (
        not candidate.startswith("+")
        and digits_only.startswith("972")
        and len(digits_only) in (11, 12)
    ):
        candidate = f"+{digits_only}"

    # Strip redundant domestic trunk '0' after +972 (e.g. +972-052-1112233 -> +972521112233)
    il_match = _IL_TRUNK_ZERO_RE.match(candidate)
    if il_match:
        candidate = f"+972{il_match.group(1)}"

    try:
        parsed = phonenumbers.parse(candidate, default_region.upper())
    except NumberParseException:
        return None, None

    if not phonenumbers.is_valid_number(parsed):
        return None, None

    e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    region = phonenumbers.region_code_for_number(parsed) or default_region.upper()
    return e164, region


def normalize_email(raw_email: str | None) -> str | None:
    """Validate and canonicalize an email address to lowercase."""
    if not raw_email:
        return None
    candidate = sanitize_rtl_text(raw_email).strip().lower()
    if not candidate:
        return None
    try:
        validated = validate_email(candidate, check_deliverability=False)
        return validated.normalized.lower()
    except EmailNotValidError:
        return None


def build_lead_key(
    phone_e164: str | None,
    email: str | None,
    fallback_seed: str,
) -> str:
    """Compute canonical CRM deduplication key (Phone primary -> Email -> Hash fallback)."""
    if phone_e164:
        return f"phone:{phone_e164}"
    if email:
        return f"email:{email}"
    digest = hashlib.sha256(fallback_seed.encode("utf-8")).hexdigest()[:16]
    return f"anon:{digest}"


def _compute_event_id(
    explicit_id: str | None,
    channel: ChannelType,
    lead_key: str,
    sanitized_text: str,
    timestamp_iso: str,
) -> str:
    if explicit_id and explicit_id.strip():
        return sanitize_rtl_text(explicit_id.strip())
    minute_bucket = timestamp_iso[:16]
    fingerprint = f"{channel.value}|{lead_key}|{sanitized_text}|{minute_bucket}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
    return f"evt_{digest}"


def _build_display_name(
    person_name: str | None,
    company_name: str | None,
    phone_e164: str | None,
    email: str | None,
) -> str:
    clean_person = sanitize_rtl_text(person_name or "")
    clean_company = sanitize_rtl_text(company_name or "")
    if clean_company and clean_person:
        return f"{clean_company} — {clean_person}"[:140]
    if clean_company:
        return clean_company[:140]
    if clean_person:
        return clean_person[:140]
    if phone_e164:
        return f"Inbound Caller ({phone_e164})"
    if email:
        return f"Inbound Lead ({email})"
    return "Unknown Inbound Lead"


def _now_iso(override: str | None) -> str:
    if override and override.strip():
        return override.strip()
    return datetime.now(UTC).isoformat()


def normalize_whatsapp_event(
    payload: WhatsAppInboundPayload,
    default_region: str = "IL",
) -> NormalizedInboundEvent:
    """Normalize an inbound WhatsApp message or voice-note event."""
    channel = ChannelType.VOICE_NOTE if payload.is_voice_note else ChannelType.WHATSAPP
    phone_e164, country_iso2 = normalize_phone(payload.from_phone, default_region=default_region)
    sanitized_text = sanitize_rtl_text(payload.text)
    received_iso = _now_iso(payload.timestamp_iso)
    lead_key = build_lead_key(phone_e164, None, payload.from_phone or sanitized_text)
    event_id = _compute_event_id(
        payload.message_id,
        channel,
        lead_key,
        sanitized_text,
        received_iso,
    )
    display_name = _build_display_name(
        payload.sender_name,
        payload.company_name,
        phone_e164,
        None,
    )
    return NormalizedInboundEvent(
        event_id=event_id,
        channel=channel,
        contact=NormalizedContact(
            display_name=display_name,
            company_name=sanitize_rtl_text(payload.company_name or "") or None,
            phone_e164=phone_e164,
            phone_country_iso2=country_iso2,
            email=None,
            lead_key=lead_key,
        ),
        sanitized_text=sanitized_text,
        raw_text=payload.text,
        call_duration_sec=payload.voice_duration_sec,
        received_at_iso=received_iso,
        raw_payload_json=payload.model_dump_json(),
    )


def normalize_voip_event(
    payload: VoipMissedCallPayload,
    default_region: str = "IL",
) -> NormalizedInboundEvent:
    """Normalize a SIP/VoIP missed-call + optional voice-note transcript event."""
    has_transcript = bool(sanitize_rtl_text(payload.voicemail_transcript))
    channel = (
        ChannelType.VOICE_NOTE
        if has_transcript and payload.duration_sec >= 4
        else ChannelType.MISSED_CALL
    )
    phone_e164, country_iso2 = normalize_phone(payload.caller_phone, default_region=default_region)
    sanitized_text = sanitize_rtl_text(payload.voicemail_transcript)
    received_iso = _now_iso(payload.timestamp_iso)
    lead_key = build_lead_key(phone_e164, None, payload.caller_phone or received_iso)
    event_id = _compute_event_id(
        payload.call_id,
        channel,
        lead_key,
        f"{payload.duration_sec}:{sanitized_text}",
        received_iso,
    )
    display_name = _build_display_name(
        payload.caller_name,
        payload.company_name,
        phone_e164,
        None,
    )
    return NormalizedInboundEvent(
        event_id=event_id,
        channel=channel,
        contact=NormalizedContact(
            display_name=display_name,
            company_name=sanitize_rtl_text(payload.company_name or "") or None,
            phone_e164=phone_e164,
            phone_country_iso2=country_iso2,
            email=None,
            lead_key=lead_key,
        ),
        sanitized_text=sanitized_text,
        raw_text=payload.voicemail_transcript,
        call_duration_sec=payload.duration_sec,
        received_at_iso=received_iso,
        raw_payload_json=payload.model_dump_json(),
    )


def normalize_webform_event(
    payload: WebFormInboundPayload,
    default_region: str = "IL",
) -> NormalizedInboundEvent:
    """Normalize a B2B web form submission event."""
    phone_e164, country_iso2 = normalize_phone(payload.phone, default_region=default_region)
    email = normalize_email(payload.email)
    sanitized_text = sanitize_rtl_text(payload.message)
    received_iso = _now_iso(payload.timestamp_iso)
    fallback_seed = f"{payload.full_name}|{payload.company_name}|{sanitized_text}"
    lead_key = build_lead_key(phone_e164, email, fallback_seed)
    event_id = _compute_event_id(
        payload.submission_id,
        ChannelType.WEB_FORM,
        lead_key,
        sanitized_text,
        received_iso,
    )
    display_name = _build_display_name(
        payload.full_name,
        payload.company_name,
        phone_e164,
        email,
    )
    return NormalizedInboundEvent(
        event_id=event_id,
        channel=ChannelType.WEB_FORM,
        contact=NormalizedContact(
            display_name=display_name,
            company_name=sanitize_rtl_text(payload.company_name) or None,
            phone_e164=phone_e164,
            phone_country_iso2=country_iso2,
            email=email,
            lead_key=lead_key,
        ),
        sanitized_text=sanitized_text,
        raw_text=payload.message,
        employee_count=payload.employee_count,
        received_at_iso=received_iso,
        raw_payload_json=payload.model_dump_json(),
    )
