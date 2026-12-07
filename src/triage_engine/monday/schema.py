"""Canonical monday.com board group, column, and status-label schema definitions."""

from __future__ import annotations

import json
from typing import Any

from triage_engine.domain.events import ChannelType
from triage_engine.domain.triage import (
    IntentCategory,
    LanguageLabel,
    LeadStatusLabel,
    UrgencyTier,
)

REQUIRED_GROUPS: list[tuple[str, str]] = [
    ("MONDAY_GROUP_SLA_URGENT", "Action Required (SLA < 5m)"),
    ("MONDAY_GROUP_TRIAGE_QUEUE", "New / AI Triage Queue"),
    ("MONDAY_GROUP_DISQUALIFIED", "Disqualified / Guardrail Hold"),
]

REQUIRED_COLUMNS: list[tuple[str, str, str]] = [
    ("COL_LEAD_KEY", "Lead Key", "text"),
    ("COL_LEAD_STATUS", "Lead Status", "status"),
    ("COL_CHANNEL", "Channel", "status"),
    ("COL_LANGUAGE", "Language", "status"),
    ("COL_URGENCY", "Urgency", "status"),
    ("COL_FIT_SCORE", "Fit Score", "numbers"),
    ("COL_PHONE", "Phone", "phone"),
    ("COL_EMAIL", "Email", "email"),
    ("COL_INTENT", "Intent", "status"),
    ("COL_NEXT_ACTION", "Next Best Action", "long_text"),
    ("COL_GUARDRAILS", "Guardrail Flags", "text"),
    ("COL_LAST_EVENT_ID", "Last Event ID", "text"),
]

# Skip index 5 (monday.com's default blank/gray slot) when assigning explicit status indices.
_STATUS_INDICES = (0, 1, 2, 3, 4, 6, 7, 8, 9, 10)


def build_status_column_labels() -> dict[str, list[dict[str, Any]]]:
    """Build monday.com CreateStatusLabelInput arrays from canonical domain enums."""
    specs: dict[str, list[tuple[str, str, bool]]] = {
        "COL_LEAD_STATUS": [
            (LeadStatusLabel.NEW_AI_TRIAGED.value, "bright_blue", False),
            (LeadStatusLabel.HOT_CALL_NOW.value, "stuck_red", False),
            (LeadStatusLabel.NEEDS_HUMAN_PRICING.value, "working_orange", False),
            (LeadStatusLabel.SEND_FOLLOW_UP.value, "purple", False),
            (LeadStatusLabel.QUALIFIED_SQL.value, "done_green", True),
            (LeadStatusLabel.DISQUALIFIED.value, "american_gray", False),
        ],
        "COL_CHANNEL": [
            (ChannelType.WHATSAPP.value, "done_green", False),
            (ChannelType.MISSED_CALL.value, "working_orange", False),
            (ChannelType.VOICE_NOTE.value, "purple", False),
            (ChannelType.WEB_FORM.value, "bright_blue", False),
        ],
        "COL_LANGUAGE": [
            (LanguageLabel.HEBREW.value, "bright_blue", False),
            (LanguageLabel.ENGLISH.value, "teal", False),
            (LanguageLabel.MIXED_HEBLISH.value, "purple", False),
            (LanguageLabel.RUSSIAN.value, "indigo", False),
        ],
        "COL_URGENCY": [
            (UrgencyTier.P1_IMMEDIATE.value, "stuck_red", False),
            (UrgencyTier.P2_SAME_DAY.value, "working_orange", False),
            (UrgencyTier.P3_NURTURE.value, "sky", False),
        ],
        "COL_INTENT": [
            (IntentCategory.DEMO_SALES.value, "done_green", False),
            (IntentCategory.ENTERPRISE_API.value, "dark_indigo", False),
            (IntentCategory.PRICING_INQUIRY.value, "working_orange", False),
            (IntentCategory.CUSTOMER_SUPPORT.value, "bright_blue", False),
            (IntentCategory.SPAM_NOISE.value, "american_gray", False),
            (IntentCategory.ADVERSARIAL_HOLD.value, "dark_red", False),
        ],
    }
    result: dict[str, list[dict[str, Any]]] = {}
    for env_key, entries in specs.items():
        labels: list[dict[str, Any]] = []
        for pos, (label_text, color, is_done) in enumerate(entries):
            item: dict[str, Any] = {
                "label": label_text,
                "color": color,
                "index": _STATUS_INDICES[pos],
            }
            if is_done:
                item["is_done"] = True
            labels.append(item)
        result[env_key] = labels
    return result


def find_missing_status_labels(
    settings_str: str | None,
    required_labels: list[dict[str, Any]],
) -> list[str]:
    """Return required label strings absent from an existing monday.com status column."""
    if not settings_str:
        return [str(entry["label"]) for entry in required_labels]
    try:
        parsed = json.loads(settings_str)
    except json.JSONDecodeError:
        return [str(entry["label"]) for entry in required_labels]
    raw_labels = parsed.get("labels")
    existing: set[str] = set()
    if isinstance(raw_labels, dict):
        existing = {str(val) for val in raw_labels.values() if val}
    elif isinstance(raw_labels, list):
        existing = {
            str(entry.get("label") or entry.get("name") or "")
            for entry in raw_labels
            if isinstance(entry, dict)
        }
    return [str(entry["label"]) for entry in required_labels if str(entry["label"]) not in existing]
