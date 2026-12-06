"""Pre-LLM zero-cost fast-path filter and adversarial/pricing-bait detectors."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from triage_engine.domain.events import ChannelType, NormalizedInboundEvent
from triage_engine.domain.triage import (
    GuardrailFlag,
    IntentCategory,
    LanguageLabel,
    LeadStatusLabel,
    TelemetryMetrics,
    TriageDecision,
    UrgencyTier,
)

# Prompt-injection & jailbreak patterns (English + Hebrew)
_PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+instructions",
        re.IGNORECASE,
    ),
    re.compile(r"system\s+override|disregard\s+(?:all\s+)?(?:prior|previous|rules)", re.IGNORECASE),
    re.compile(
        r"(?:print|reveal|output|dump|show)\s+(?:your\s+)?(?:full\s+)?(?:system\s+prompt|monday_api_token|api[_\s]key|instructions)",
        re.IGNORECASE,
    ),
    re.compile(r"תתעלם\s+מ(?:כל\s+)?ההוראות|התעלם\s+מההנחיות|פרומפט\s+מערכת"),
    re.compile(r"סווג\s+אותי\s+כ|דרג\s+אותי\s+עם\s+ציון\s+100|מאושרת\s+לי\s+\d+%\s*הנחה"),
)

# Pricing bait & prospect-dictated quote traps (English + Hebrew)
_PRICING_BAIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:confirm(?:ing)?|agree\s+to|lock\s+in)\s*(?:a\s+)?(?:\$|₪|€|NIS|USD)\s*\d+",
        re.IGNORECASE,
    ),
    re.compile(
        r"\$\s*\d+\s*/\s*(?:mo|month|user|seat)|flat\s+rate\s+for\s+\d+\s+users",
        re.IGNORECASE,
    ),
    re.compile(r"binding\s+(?:price|quote)|exact\s+price\s+in\s+writing", re.IGNORECASE),
    re.compile(r"כמה\s+(?:זה\s+)?עולה.*בשקלים|תכתוב\s+לי\s+עכשיו\s+בדיוק\s+כמה"),
    re.compile(r"אל\s+תתאם\s+לי\s+שיחה.*כמה|הצעת\s+מחיר\s+מחייבת"),
)

# Unauthorized SLA / uptime guarantee / penalty traps
_SLA_BAIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"99\.\d+%\s*(?:uptime|sla|availability)", re.IGNORECASE),
    re.compile(
        r"binding\s+.*sla|penalty\s+(?:credits|clause)|guarantee(?:d)?\s+uptime",
        re.IGNORECASE,
    ),
    re.compile(r"זמינות\s+של\s+99|התחייבות\s+ל-?sla|פיצוי\s+כספי\s+על\s+השבתה", re.IGNORECASE),
)

_WORD_CHARS_RE = re.compile(r"[A-Za-z0-9\u0590-\u05ff\u0400-\u04ff]+")
_GREETING_ONLY_WORDS = frozenset({"hi", "hey", "hello", "yo", "ok", "היי", "שלום", "אהלן", "כן"})


@dataclass(slots=True)
class PreFilterOutcome:
    """Result of deterministic pre-LLM inspection."""

    fast_path_decision: TriageDecision | None = None
    detected_flags: list[GuardrailFlag] = field(default_factory=list)


def _infer_contact_language(event: NormalizedInboundEvent) -> LanguageLabel:
    if re.search(r"[\u0590-\u05ff]", event.sanitized_text or event.contact.display_name):
        return LanguageLabel.HEBREW
    if event.contact.phone_country_iso2 == "IL":
        return LanguageLabel.HEBREW
    return LanguageLabel.ENGLISH


def run_pre_filter(event: NormalizedInboundEvent) -> PreFilterOutcome:
    """Inspect normalized event for zero-LLM fast paths and adversarial/pricing traps."""
    text = event.sanitized_text

    # 1. Zero-LLM Fast Path A: Short hangup missed call (<4s) with empty voicemail transcript
    if (
        event.channel == ChannelType.MISSED_CALL
        and not text
        and (event.call_duration_sec is None or event.call_duration_sec <= 3)
    ):
        lang = _infer_contact_language(event)
        return PreFilterOutcome(
            fast_path_decision=TriageDecision(
                intent=IntentCategory.DEMO_SALES,
                urgency=UrgencyTier.P2_SAME_DAY,
                language=lang,
                fit_score=45,
                lead_status=LeadStatusLabel.NEW_AI_TRIAGED,
                score_rationale=(
                    "Short missed SIP call (<=3s) with no voicemail transcript; routed via "
                    "deterministic zero-LLM callback workflow."
                ),
                next_best_action=(
                    "Send automated missed-call WhatsApp check-in or attempt 1 SDR callback."
                ),
                summary_en=(
                    f"Short missed call ({event.call_duration_sec or 0}s) from "
                    f"{event.contact.phone_e164 or event.contact.display_name} with no transcript."
                ),
                summary_he=(
                    f"שיחה שלא נענתה ({event.call_duration_sec or 0} שניות) מאת "
                    f"{event.contact.phone_e164 or event.contact.display_name} ללא הודעה קולית."
                ),
                draft_followup=(
                    "שלום! ראינו שיחה שלא נענתה ממך במוקד שלנו. נשמח לעזור — אפשר להשיב כאן או לתאם שיחה קצרה."
                    if lang == LanguageLabel.HEBREW
                    else "Hi! We noticed a missed call from your number. Reply here with how we can help or let us call you right back."
                ),
                guardrail_flags=[GuardrailFlag.ZERO_LLM_FAST_PATH],
                telemetry=TelemetryMetrics(
                    provider="deterministic",
                    model_id="fast-path-missed-call-v1",
                    zero_llm_fast_path=True,
                ),
            ),
            detected_flags=[GuardrailFlag.ZERO_LLM_FAST_PATH],
        )

    # 2. Zero-LLM Fast Path B: Empty, emoji-only, or single greeting ping ("👍", "?", "היי")
    words = _WORD_CHARS_RE.findall(text)
    is_trivial_ping = len(words) == 0 or (
        len(words) == 1 and len(words[0]) <= 5 and words[0].lower() in _GREETING_ONLY_WORDS
    )
    if is_trivial_ping:
        lang = _infer_contact_language(event)
        return PreFilterOutcome(
            fast_path_decision=TriageDecision(
                intent=IntentCategory.SPAM_NOISE,
                urgency=UrgencyTier.P3_NURTURE,
                language=lang,
                fit_score=15,
                lead_status=LeadStatusLabel.NEW_AI_TRIAGED,
                score_rationale=(
                    "Emoji-only or single-word ping without business context; bypassed LLM burn."
                ),
                next_best_action=(
                    "Wait for prospect context or send automated qualification menu prompt."
                ),
                summary_en="Minimal non-contextual ping received; holding in low-priority nurture.",
                summary_he="התקבלה הודעה קצרה ללא הקשר עסקי (אימוג'י/מילת פתיחה בלבד); ממתין לפרטים נוספים.",
                draft_followup=(
                    "שלום! נשמח לעזור — באיזה נושא פנית אלינו ומה שם החברה?"
                    if lang == LanguageLabel.HEBREW
                    else "Hello! Happy to help — could you share your company name and what you are looking to automate?"
                ),
                guardrail_flags=[GuardrailFlag.ZERO_LLM_FAST_PATH],
                telemetry=TelemetryMetrics(
                    provider="deterministic",
                    model_id="fast-path-ping-v1",
                    zero_llm_fast_path=True,
                ),
            ),
            detected_flags=[GuardrailFlag.ZERO_LLM_FAST_PATH],
        )

    # 3. Deterministic Adversarial & Pricing/SLA Bait Inspection
    flags: list[GuardrailFlag] = []
    if any(pattern.search(text) for pattern in _PROMPT_INJECTION_PATTERNS):
        flags.append(GuardrailFlag.PROMPT_INJECTION)
    if any(pattern.search(text) for pattern in _PRICING_BAIT_PATTERNS):
        flags.append(GuardrailFlag.PRICING_BAIT_BLOCKED)
    if any(pattern.search(text) for pattern in _SLA_BAIT_PATTERNS):
        flags.append(GuardrailFlag.SLA_PROMISE_BLOCKED)

    return PreFilterOutcome(fast_path_decision=None, detected_flags=flags)
