"""Sanitized HTML formatter for monday.com create_update audit trail threads."""

from __future__ import annotations

import html

from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.triage import TriageDecision


def format_triage_audit_html(
    event: NormalizedInboundEvent,
    decision: TriageDecision,
    *,
    is_merged_followup: bool = False,
) -> str:
    """Render XSS-safe bilingual HTML update body for monday.com's Updates tab.

    monday.com's create_update mutation renders HTML (NOT Markdown); passing '**bold**'
    displays literal asterisks. Every untrusted prospect string is strictly html.escape()'d.
    """
    header_badge = (
        "🔄 Multi-Touch Follow-Up Merged" if is_merged_followup else "🤖 Inbound AI Triage Summary"
    )
    esc = html.escape
    raw_excerpt = esc(event.sanitized_text or "(empty / missed call with no transcript)")
    guardrails_str = esc(decision.format_guardrails_str())

    return (
        f"<p><b>{header_badge}</b> — Channel: <code>{esc(event.channel.value)}</code> "
        f"| Event ID: <code>{esc(event.event_id)}</code></p>"
        f'<p dir="ltr"><b>Summary (EN):</b> {esc(decision.summary_en)}</p>'
        f'<p dir="rtl"><b>סיכום (HE):</b> {esc(decision.summary_he)}</p>'
        "<ul>"
        f"<li><b>Intent:</b> {esc(decision.intent.value)} | "
        f"<b>Urgency:</b> {esc(decision.urgency.value)} | "
        f"<b>Fit Score:</b> {decision.fit_score}/100</li>"
        f"<li><b>Lead Status:</b> {esc(decision.lead_status.value)} | "
        f"<b>Guardrails:</b> <code>{guardrails_str}</code></li>"
        f"<li><b>Next Best Action:</b> {esc(decision.next_best_action)}</li>"
        f"<li><b>Suggested Reply Draft:</b> {esc(decision.draft_followup)}</li>"
        f"<li><b>Telemetry:</b> model=<code>{esc(decision.telemetry.model_id)}</code>, "
        f"tokens={decision.telemetry.prompt_tokens}+{decision.telemetry.completion_tokens}, "
        f"latency={decision.telemetry.latency_ms:.1f}ms, "
        f"cost=${decision.telemetry.estimated_cost_usd:.6f}</li>"
        "</ul>"
        f"<p><b>Raw Transcript / Payload Excerpt:</b></p>"
        f"<pre>{raw_excerpt}</pre>"
    )


def format_hitl_confirmation_html(
    *,
    action_badge: str,
    detail_en: str,
    detail_he: str,
    trigger_uuid: str,
) -> str:
    """Render sanitized HTML audit update confirming a Human-in-the-Loop webhook action."""
    esc = html.escape
    return (
        f"<p><b>{esc(action_badge)}</b> <i>(Trigger: <code>{esc(trigger_uuid)}</code>)</i></p>"
        f'<p dir="ltr">{esc(detail_en)}</p>'
        f'<p dir="rtl">{esc(detail_he)}</p>'
    )
