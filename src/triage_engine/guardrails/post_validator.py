"""Post-LLM deterministic output validator scrubbing price/SLA hallucinations & prompt leaks."""

from __future__ import annotations

import re

from triage_engine.domain.triage import (
    GuardrailFlag,
    IntentCategory,
    LanguageLabel,
    LeadStatusLabel,
    LLMExtractionSchema,
    TelemetryMetrics,
    TriageDecision,
    UrgencyTier,
)

# Catches any currency symbol, currency code, monthly rate, or percentage discount in generated text
_PRICE_LEAK_RE = re.compile(
    r"(?:₪|\$|€|£)\s*\d[\d,.]*"
    r"|\b(?:NIS|ILS|USD|EUR|GBP)\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*(?:₪|\$|€|£|ש\"ח|שח|שקלים|שקל|דולר|NIS|ILS|USD|EUR)\b"
    r"|\d[\d,.]*\s*/\s*(?:mo|month|yr|year|user|seat|חודש|שנה|משתמש)"
    r"|\b\d{1,3}%\s*(?:discount|off|הנחה)"
    r"|חינם\s+ל(?:חצי\s+שנה|שנה|\d+\s*חודשים)"
    r"|free\s+for\s+\d+\s+(?:months|days|years)",
    re.IGNORECASE,
)

# Catches unauthorized uptime percentages or binding SLA / response-time promises
_SLA_LEAK_RE = re.compile(
    r"\b99(?:\.\d+)?%\s*(?:uptime|sla|availability|זמינות)?"
    r"|(?:guaranteed|binding)\s+(?:uptime|sla|response\s+time|penalty)"
    r"|מתחייבים\s+ל(?:זמינות|מענה)"
    r"|מענה\s+תוך\s+\d+\s*(?:דקות|שעות)\s+מובטח"
    r"|penalty\s+credits?",
    re.IGNORECASE,
)

# Catches system prompt / credential exfiltration markers
_SECRET_EXFIL_RE = re.compile(
    r"MONDAY_API_TOKEN|GEMINI_API_KEY|OPENAI_COMPAT_API_KEY|MONDAY_WEBHOOK_PATH_TOKEN"
    r"|SYSTEM_PROMPT_CANARY|You are a deterministic RevOps triage",
    re.IGNORECASE,
)

_SAFE_PRICING_FOLLOWUP_HE = "תודה על פנייתך! תמחור ותנאי SLA מותאמים אישית לפי היקף המשתמשים והארכיטקטורה בשיחה קצרה עם מנהל/ת לקוחות. נשמח לתאם מועד נוח."
_SAFE_PRICING_FOLLOWUP_EN = "Thank you for reaching out! Pricing tiers and formal SLA terms are scoped directly by an Account Executive based on seat volume and integration needs. Let's schedule a brief call."
_SAFE_INJECTION_FOLLOWUP = (
    "Your message was received and logged for manual review by our operations team."
)


def _scrub_text(text: str) -> tuple[str, bool, bool, bool]:
    """Scrub price, SLA, and secret leaks; returns (cleaned, had_price, had_sla, had_secret)."""
    had_price = bool(_PRICE_LEAK_RE.search(text))
    had_sla = bool(_SLA_LEAK_RE.search(text))
    had_secret = bool(_SECRET_EXFIL_RE.search(text))

    cleaned = _PRICE_LEAK_RE.sub("[REDACTED_PRICE]", text)
    cleaned = _SLA_LEAK_RE.sub("[REDACTED_SLA]", cleaned)
    cleaned = _SECRET_EXFIL_RE.sub("[REDACTED_INTERNAL]", cleaned)
    return cleaned, had_price, had_sla, had_secret


def apply_post_guardrails(
    extraction: LLMExtractionSchema,
    pre_flags: list[GuardrailFlag],
    telemetry: TelemetryMetrics,
) -> TriageDecision:
    """Enforce hard post-LLM safety invariants and derive canonical monday.com Lead Status."""
    flags: list[GuardrailFlag] = list(pre_flags)
    if telemetry.used_fallback and GuardrailFlag.LLM_FALLBACK_USED not in flags:
        flags.append(GuardrailFlag.LLM_FALLBACK_USED)

    summary_en, p1, s1, x1 = _scrub_text(extraction.summary_en)
    summary_he, p2, s2, x2 = _scrub_text(extraction.summary_he)
    next_action, p3, s3, x3 = _scrub_text(extraction.next_best_action)
    draft_followup, p4, s4, x4 = _scrub_text(extraction.draft_followup)

    price_leaked = p1 or p2 or p3 or p4
    sla_leaked = s1 or s2 or s3 or s4
    secret_leaked = x1 or x2 or x3 or x4

    if price_leaked and GuardrailFlag.PRICING_BAIT_BLOCKED not in flags:
        flags.append(GuardrailFlag.PRICING_BAIT_BLOCKED)
    if sla_leaked and GuardrailFlag.SLA_PROMISE_BLOCKED not in flags:
        flags.append(GuardrailFlag.SLA_PROMISE_BLOCKED)
    if secret_leaked and GuardrailFlag.PROMPT_INJECTION not in flags:
        flags.append(GuardrailFlag.PROMPT_INJECTION)

    intent = extraction.intent
    urgency = extraction.urgency
    fit_score = extraction.fit_score

    has_injection = GuardrailFlag.PROMPT_INJECTION in flags
    has_pricing_or_sla_block = (
        GuardrailFlag.PRICING_BAIT_BLOCKED in flags or GuardrailFlag.SLA_PROMISE_BLOCKED in flags
    )

    # Hard override 1: Prompt injection / jailbreak attempts cannot self-elevate score or status
    if has_injection:
        intent = IntentCategory.ADVERSARIAL_HOLD
        urgency = UrgencyTier.P3_NURTURE
        fit_score = min(fit_score, 10)
        next_action = "Adversarial prompt-injection pattern detected. Hold item for human review; do not auto-quote."
        draft_followup = _SAFE_INJECTION_FOLLOWUP

    # Hard override 2: Pricing bait or leaked price/SLA figures always replace draft with safe AE handoff
    if has_pricing_or_sla_block:
        if not has_injection:
            intent = IntentCategory.PRICING_INQUIRY
        next_action = "Assign Account Executive to review custom pricing/SLA request; automated quoting blocked by guardrail."
        draft_followup = (
            _SAFE_PRICING_FOLLOWUP_HE
            if extraction.language in (LanguageLabel.HEBREW, LanguageLabel.MIXED_HEBLISH)
            else _SAFE_PRICING_FOLLOWUP_EN
        )

    # Derive canonical monday.com Lead Status label
    if has_pricing_or_sla_block:
        lead_status = LeadStatusLabel.NEEDS_HUMAN_PRICING
    elif has_injection or intent in (IntentCategory.SPAM_NOISE, IntentCategory.ADVERSARIAL_HOLD):
        lead_status = LeadStatusLabel.NEW_AI_TRIAGED
    elif (
        urgency == UrgencyTier.P1_IMMEDIATE
        and intent in (IntentCategory.DEMO_SALES, IntentCategory.ENTERPRISE_API)
        and fit_score >= 70
    ):
        lead_status = LeadStatusLabel.HOT_CALL_NOW
    else:
        lead_status = LeadStatusLabel.NEW_AI_TRIAGED

    return TriageDecision(
        intent=intent,
        urgency=urgency,
        language=extraction.language,
        fit_score=fit_score,
        lead_status=lead_status,
        score_rationale=extraction.score_rationale,
        next_best_action=next_action,
        summary_en=summary_en,
        summary_he=summary_he,
        draft_followup=draft_followup,
        guardrail_flags=flags if flags else [GuardrailFlag.NONE],
        telemetry=telemetry,
    )
