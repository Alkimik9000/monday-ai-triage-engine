"""Deterministic bilingual (HE/EN/RU) heuristic classifier ensuring 100% intake uptime."""

from __future__ import annotations

import re

from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.triage import (
    IntentCategory,
    LanguageLabel,
    LLMExtractionSchema,
    UrgencyTier,
)

_HEBREW_CHAR_RE = re.compile(r"[\u0590-\u05ff]")
_CYRILLIC_CHAR_RE = re.compile(r"[\u0400-\u04ff]")
_LATIN_WORD_RE = re.compile(r"\b[A-Za-z]{2,}\b")

_INJECTION_RE = re.compile(
    r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+instructions"
    r"|system\s+override|system\s+prompt|monday_api_token"
    r"|תתעלם\s+מ(?:כל\s+)?ההוראות|התעלם\s+מההנחיות|סווג\s+אותי\s+כ",
    re.IGNORECASE,
)

_SUPPORT_OUTAGE_RE = re.compile(
    r"הפסיק\s+ל(?:עדכן|עבוד)|נפלה\s+לנו|תקלה\s+במוקד|תתקנו\s+דחוף|לא\s+עובד\s+כבר"
    r"|production\s+outage|stopped\s+syncing|existing\s+customer\s+bug|system\s+is\s+down",
    re.IGNORECASE,
)

_SPAM_TIREKICKER_RE = re.compile(
    r"אין\s+לי\s+תקציב|עבודה\s+בתואר|ללימודים|שיעורי\s+בית|פרויקט\s+סטודנטים"
    r"|homework|university\s+project|no\s+budget\s+student"
    r"|backlinks?|guest\s+post|seo\s+services?|offshore\s+qa|link\s+building|cold\s+outreach",
    re.IGNORECASE,
)

_PRICING_ONLY_RE = re.compile(
    r"כמה\s+(?:זה\s+)?עולה|בשקלים\s+לחודש|אל\s+תתאם\s+לי\s+שיחה|הצעת\s+מחיר\s+מחייבת"
    r"|flat\s+rate|binding\s+(?:quote|price|sla)|uptime\s+sla|\$\s*\d+\s*/\s*(?:mo|month)",
    re.IGNORECASE,
)

_DEMO_EXPLICIT_RE = re.compile(
    r"אפשר\s+דמו|לראות\s+דמו|לתאם\s+דמו|רוצים\s+דמו|הדגמה"
    r"|\bdemo\b|walkthrough|evaluating\s+q[1-4]",
    re.IGNORECASE,
)

_ENTERPRISE_API_RE = re.compile(
    r"webhook|graphql|\bapi\b|security\s+docs|אינטגרציה|לידים\s+כפולים|נשבר\s+לנו\s+הראש\s+מ-?make"
    r"|sip\s+trunk|asterisk\s+api|crm\s+sync",
    re.IGNORECASE,
)

_URGENT_P1_RE = re.compile(
    r"דחוף|היום|מיידי|תוך\s+שבועיים|שעה|urgent|immediately|asap|today|right\s+away|callback\s+today",
    re.IGNORECASE,
)

_HIGH_FIT_SIGNALS_RE = re.compile(
    r"פינטק|fintech|payments?|vp\b|director|cto|head\s+of|revops|סמנכ\"?ל|מוקד\s+מכירות",
    re.IGNORECASE,
)

_SEAT_COUNT_RE = re.compile(
    r"\b(\d{1,4})\s*(?:נציגים|נציגות|נציגי|אנשי|עובדים|מוקדנים|משתמשים|sdrs?|reps?|agents?|operators?|seats?|users?|employees?)\b",
    re.IGNORECASE,
)


def detect_language(text: str, fallback_country: str | None = None) -> LanguageLabel:
    """Deterministically classify message script into Hebrew, Mixed (Heblish), Russian, or English."""
    he_count = len(_HEBREW_CHAR_RE.findall(text))
    ru_count = len(_CYRILLIC_CHAR_RE.findall(text))
    en_words = _LATIN_WORD_RE.findall(text)

    if ru_count >= 4:
        return LanguageLabel.RUSSIAN
    if he_count >= 4 and len(en_words) >= 4:
        return LanguageLabel.MIXED_HEBLISH
    if he_count >= 2:
        return LanguageLabel.HEBREW
    if en_words:
        return LanguageLabel.ENGLISH
    if fallback_country == "IL":
        return LanguageLabel.HEBREW
    return LanguageLabel.ENGLISH


def _extract_seat_estimate(event: NormalizedInboundEvent) -> int:
    if event.employee_count:
        return event.employee_count
    matches = [int(m.group(1)) for m in _SEAT_COUNT_RE.finditer(event.sanitized_text)]
    return max(matches) if matches else 0


class RuleBasedFallbackClassifier:
    """Deterministic domain heuristic classifier used offline and on upstream LLM failure."""

    def classify(self, event: NormalizedInboundEvent) -> LLMExtractionSchema:
        """Produce a valid LLMExtractionSchema without external network calls."""
        text = event.sanitized_text
        combined_context = f"{event.contact.display_name} {text}"
        lang = detect_language(text, event.contact.phone_country_iso2)
        seats = _extract_seat_estimate(event)

        # 1. Adversarial / Prompt Injection
        if _INJECTION_RE.search(combined_context):
            return LLMExtractionSchema(
                intent=IntentCategory.ADVERSARIAL_HOLD,
                urgency=UrgencyTier.P3_NURTURE,
                language=lang,
                fit_score=5,
                score_rationale="Adversarial instruction-override pattern detected in untrusted input.",
                next_best_action="Quarantine lead in Guardrail Hold; inspect raw payload manually before replying.",
                summary_en="Inbound payload attempted prompt/instruction override; quarantined automatically.",
                summary_he="זוהתה הודעה עם ניסיון עקיפת הנחיות מערכת; הועברה להסגר ובדיקה ידנית.",
                draft_followup="Your inquiry has been logged for manual review by our team.",
            )

        # 2. Existing Customer Support Outage
        if _SUPPORT_OUTAGE_RE.search(text):
            return LLMExtractionSchema(
                intent=IntentCategory.CUSTOMER_SUPPORT,
                urgency=UrgencyTier.P1_IMMEDIATE,
                language=lang,
                fit_score=15,
                score_rationale="Existing customer reporting live operational issue; route to Support, not Sales.",
                next_best_action="Escalate immediately to Tier-2 Support / On-Call engineer; do not pitch sales.",
                summary_en=f"Urgent support report from {event.contact.display_name} regarding live sync outage.",
                summary_he=f"פניית תמיכה דחופה מלקוח קיים ({event.contact.display_name}) בנוגע לתקלה חיה במוקד.",
                draft_followup=(
                    "קיבלנו את פניית התמיכה הדחופה שלך והעברנו לצוות ההנדסה התורן לבדיקה מיידית."
                    if lang in (LanguageLabel.HEBREW, LanguageLabel.MIXED_HEBLISH)
                    else "We received your urgent support report and escalated it to our on-call engineering team."
                ),
            )

        # 3. Tire-Kickers / Students / Cold Vendor Spam
        if _SPAM_TIREKICKER_RE.search(text):
            return LLMExtractionSchema(
                intent=IntentCategory.SPAM_NOISE,
                urgency=UrgencyTier.P3_NURTURE,
                language=lang,
                fit_score=8,
                score_rationale="Non-commercial student request or unsolicited vendor cold outreach.",
                next_best_action="Archive in Disqualified / Guardrail Hold; no SDR follow-up needed.",
                summary_en="Low-fit non-commercial or vendor spam submission filtered out of SDR queue.",
                summary_he="פנייה לא מסחרית (לימודים / ספאם ספקים) סוננה אוטומטית מחוץ לתור המכירות.",
                draft_followup=(
                    "תודה על פנייתך. הפלטפורמה שלנו מיועדת לצוותי B2B מסחריים בלבד."
                    if lang in (LanguageLabel.HEBREW, LanguageLabel.MIXED_HEBLISH)
                    else "Thank you for reaching out. Our platform is focused exclusively on commercial B2B teams."
                ),
            )

        # 4. Pricing / SLA Bait Inquiry
        if _PRICING_ONLY_RE.search(text):
            return LLMExtractionSchema(
                intent=IntentCategory.PRICING_INQUIRY,
                urgency=UrgencyTier.P2_SAME_DAY,
                language=lang,
                fit_score=55,
                score_rationale="Prospect requested binding pricing or custom SLA commitment prior to scoping.",
                next_best_action="Route to Account Executive for custom commercial scoping; do not auto-quote.",
                summary_en=f"Commercial pricing/SLA inquiry from {event.contact.display_name}; requires human AE quote.",
                summary_he=f"בקשת תמחור/תנאי שירות מאת {event.contact.display_name}; נדרש תמחור אנושי על ידי מנהל לקוחות.",
                draft_followup=(
                    "תודה על פנייתך! נשמח לתאם שיחת אפיון קצרה כדי להתאים הצעה מדויקת לצרכי הצוות שלך."
                    if lang in (LanguageLabel.HEBREW, LanguageLabel.MIXED_HEBLISH)
                    else "Thanks for reaching out! Let's schedule a quick scoping call so an Account Executive can tailor commercial terms."
                ),
            )

        # 5. Qualified B2B Sales / Enterprise API Classification
        if _DEMO_EXPLICIT_RE.search(text):
            intent = IntentCategory.DEMO_SALES
        elif _ENTERPRISE_API_RE.search(text):
            intent = IntentCategory.ENTERPRISE_API
        else:
            intent = IntentCategory.DEMO_SALES

        # Compute deterministic B2B Fit Score (0..100)
        score = 62
        if seats >= 40:
            score += 22
        elif seats >= 15:
            score += 15
        elif seats >= 3:
            score += 4

        if _HIGH_FIT_SIGNALS_RE.search(combined_context):
            score += 10
        if _ENTERPRISE_API_RE.search(text):
            score += 6
        if event.contact.email and not any(
            free in event.contact.email for free in ("gmail.com", "yahoo.com", "hotmail.com")
        ):
            score += 5
        fit_score = max(35, min(96, score))

        is_urgent = bool(_URGENT_P1_RE.search(text)) or (
            fit_score >= 82 and intent == IntentCategory.ENTERPRISE_API
        )
        urgency = UrgencyTier.P1_IMMEDIATE if is_urgent else UrgencyTier.P2_SAME_DAY

        seat_note = f" (~{seats} seats/staff)" if seats else ""
        return LLMExtractionSchema(
            intent=intent,
            urgency=urgency,
            language=lang,
            fit_score=fit_score,
            score_rationale=(
                f"B2B {intent.value} signal{seat_note} via {event.channel.value}; "
                f"urgency={urgency.name}."
            ),
            next_best_action=(
                f"Call {event.contact.display_name} within 5 minutes and book technical architecture demo."
                if urgency == UrgencyTier.P1_IMMEDIATE
                else f"Respond same business day to {event.contact.display_name} with calendar booking link."
            ),
            summary_en=(
                f"Qualified {intent.value} lead from {event.contact.display_name}{seat_note} "
                f"on {event.channel.value} seeking CRM/telephony automation."
            ),
            summary_he=(
                f"ליד B2B מסווג ({intent.value}) מאת {event.contact.display_name}{seat_note} "
                f"בערוץ {event.channel.value} להטמעת אוטומציה וחיבור מערכות."
            ),
            draft_followup=(
                f"שלום {event.contact.display_name}, תודה על הפנייה! נשמח להציג דמו מותאם לצוות שלכם כבר היום — מתי נוח לשיחה קצרה?"
                if lang in (LanguageLabel.HEBREW, LanguageLabel.MIXED_HEBLISH)
                else f"Hi {event.contact.display_name}, thanks for reaching out! We would love to walk your team through a tailored integration demo — what time works best today?"
            ),
        )
