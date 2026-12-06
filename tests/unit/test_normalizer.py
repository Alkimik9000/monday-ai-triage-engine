"""Unit tests for Israeli/International E.164 phone parsing, email, and RTL sanitization."""

from __future__ import annotations

import pytest

from triage_engine.domain.events import WhatsAppInboundPayload
from triage_engine.ingestion.normalizer import (
    build_lead_key,
    normalize_email,
    normalize_phone,
    normalize_whatsapp_event,
    sanitize_rtl_text,
)


@pytest.mark.parametrize(
    ("raw_phone", "default_region", "expected_e164", "expected_iso2"),
    [
        ("054-765-4321", "IL", "+972547654321", "IL"),
        ("972547654321", "IL", "+972547654321", "IL"),
        ("+972-052-2112233", "IL", "+972522112233", "IL"),
        ("+972 (0)50 999 8877", "IL", "+972509998877", "IL"),
        ("00-972-58-777-8899", "IL", "+972587778899", "IL"),
        ("03-512-3456", "IL", "+97235123456", "IL"),
        ("+44 20 7946 0958", "IL", "+442079460958", "GB"),
        ("+1-202-555-0143", "IL", "+12025550143", "US"),
        ("054-111-2233", "IL", None, None),  # Unallocated IL 05X-1 range per MoC numbering plan
        ("*2700", "IL", None, None),
        ("123", "IL", None, None),
        ("", "IL", None, None),
    ],
)
def test_normalize_phone_variants(
    raw_phone: str,
    default_region: str,
    expected_e164: str | None,
    expected_iso2: str | None,
) -> None:
    e164, iso2 = normalize_phone(raw_phone, default_region=default_region)
    assert e164 == expected_e164
    assert iso2 == expected_iso2


def test_normalize_email_validation() -> None:
    assert normalize_email("  DANA.LEVI@Acme.CO.IL ") == "dana.levi@acme.co.il"
    assert normalize_email("not-an-email") is None
    assert normalize_email("") is None


def test_sanitize_rtl_strips_bidi_controls_and_preserves_scripts() -> None:
    dirty = "\u202b\u200fשלום   עולם!\x00\r\n\r\n\r\nПривет 👍\u202c"
    cleaned = sanitize_rtl_text(dirty)
    assert "\u200f" not in cleaned
    assert "\u202b" not in cleaned
    assert "\x00" not in cleaned
    assert cleaned == "שלום עולם!\n\nПривет 👍"


def test_lead_key_priority_and_whatsapp_normalization() -> None:
    assert build_lead_key("+972542112233", "a@b.com", "seed") == "phone:+972542112233"
    assert build_lead_key(None, "a@b.com", "seed") == "email:a@b.com"
    assert build_lead_key(None, None, "seed").startswith("anon:")

    ev = normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.123",
            from_phone="054-211-2233",
            sender_name="רועי",
            company_name="FinTech IL",
            text="\u200fהיי דחוף",
        )
    )
    assert ev.contact.phone_e164 == "+972542112233"
    assert ev.contact.lead_key == "phone:+972542112233"
    assert ev.contact.display_name == "FinTech IL — רועי"
    assert ev.sanitized_text == "היי דחוף"
