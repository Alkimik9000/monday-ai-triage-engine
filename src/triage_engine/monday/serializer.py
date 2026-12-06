"""Double-JSON column payload serializer handling monday.com v2 column quirks."""

from __future__ import annotations

import json
from typing import Any

from triage_engine.config import Settings
from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.triage import IntentCategory, LeadStatusLabel, TriageDecision, UrgencyTier


def resolve_target_group_id(settings: Settings, decision: TriageDecision) -> str:
    """Route item to the appropriate monday.com board group based on urgency & guardrails."""
    if (
        decision.intent in (IntentCategory.SPAM_NOISE, IntentCategory.ADVERSARIAL_HOLD)
        and decision.lead_status != LeadStatusLabel.NEEDS_HUMAN_PRICING
    ):
        return settings.monday_group_disqualified

    if decision.urgency == UrgencyTier.P1_IMMEDIATE and decision.intent not in (
        IntentCategory.SPAM_NOISE,
        IntentCategory.ADVERSARIAL_HOLD,
    ):
        return settings.monday_group_sla_urgent

    return settings.monday_group_triage_queue


def build_column_values_dict(
    settings: Settings,
    event: NormalizedInboundEvent,
    decision: TriageDecision,
) -> dict[str, Any]:
    """Construct type-accurate monday.com column dictionary prior to JSON stringification."""
    columns: dict[str, Any] = {
        settings.col_lead_key: event.contact.lead_key,
        settings.col_lead_status: {"label": decision.lead_status.value},
        settings.col_channel: {"label": event.channel.value},
        settings.col_language: {"label": decision.language.value},
        settings.col_urgency: {"label": decision.urgency.value},
        settings.col_fit_score: str(decision.fit_score),
        settings.col_intent: {"label": decision.intent.value},
        settings.col_next_action: {"text": decision.next_best_action},
        settings.col_guardrails: decision.format_guardrails_str(),
        settings.col_last_event_id: event.event_id,
    }

    if event.contact.phone_e164 and event.contact.phone_country_iso2:
        columns[settings.col_phone] = {
            "phone": event.contact.phone_e164,
            "countryShortName": event.contact.phone_country_iso2.upper(),
        }

    if event.contact.email:
        columns[settings.col_email] = {
            "email": event.contact.email,
            "text": event.contact.email,
        }

    return columns


def build_column_values_json(
    settings: Settings,
    event: NormalizedInboundEvent,
    decision: TriageDecision,
) -> str:
    """Serialize column dictionary as a UTF-8 JSON string (preserving Hebrew RTL characters)."""
    payload = build_column_values_dict(settings, event, decision)
    return json.dumps(payload, ensure_ascii=False)
