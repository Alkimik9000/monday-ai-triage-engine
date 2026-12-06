"""Structured AI triage schemas, CRM status enums, and telemetry models."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class LeadStatusLabel(StrEnum):
    """Exact monday.com 'Lead Status' column labels."""

    NEW_AI_TRIAGED = "New - AI Triaged"
    HOT_CALL_NOW = "Hot - Call Now"
    NEEDS_HUMAN_PRICING = "Needs Human Pricing"
    SEND_FOLLOW_UP = "Send Follow-Up"
    QUALIFIED_SQL = "Qualified - SQL"
    DISQUALIFIED = "Disqualified"


class LanguageLabel(StrEnum):
    """Exact monday.com 'Language' column labels."""

    HEBREW = "Hebrew (RTL)"
    ENGLISH = "English"
    MIXED_HEBLISH = "Mixed (Heblish)"
    RUSSIAN = "Russian"


class UrgencyTier(StrEnum):
    """Exact monday.com 'Urgency' column labels."""

    P1_IMMEDIATE = "P1 - Immediate (<5m)"
    P2_SAME_DAY = "P2 - Same Day"
    P3_NURTURE = "P3 - Nurture"


class IntentCategory(StrEnum):
    """Exact monday.com 'Intent' column labels."""

    DEMO_SALES = "Demo / Sales"
    ENTERPRISE_API = "Enterprise API"
    PRICING_INQUIRY = "Pricing Inquiry"
    CUSTOMER_SUPPORT = "Customer Support"
    SPAM_NOISE = "Spam / Noise"
    ADVERSARIAL_HOLD = "Adversarial Hold"


class GuardrailFlag(StrEnum):
    """Deterministic audit flags persisted to monday.com Guardrail Flags column."""

    NONE = "NONE"
    ZERO_LLM_FAST_PATH = "ZERO_LLM_FAST_PATH"
    PRICING_BAIT_BLOCKED = "PRICING_BAIT_BLOCKED"
    SLA_PROMISE_BLOCKED = "SLA_PROMISE_BLOCKED"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    DEDUP_MERGED = "DEDUP_MERGED"
    LLM_FALLBACK_USED = "LLM_FALLBACK_USED"


class LLMExtractionSchema(BaseModel):
    """Strict structured JSON schema requested from LLM providers & fallback router."""

    intent: IntentCategory
    urgency: UrgencyTier
    language: LanguageLabel
    fit_score: int = Field(ge=0, le=100)
    score_rationale: str = Field(min_length=3, max_length=400)
    next_best_action: str = Field(min_length=3, max_length=280)
    summary_en: str = Field(min_length=3, max_length=600)
    summary_he: str = Field(min_length=3, max_length=600)
    draft_followup: str = Field(min_length=3, max_length=600)


class TelemetryMetrics(BaseModel):
    """Per-event LLM token, latency, and cost telemetry."""

    provider: str
    model_id: str
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(default=0.0, ge=0.0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    used_fallback: bool = False
    zero_llm_fast_path: bool = False


class TriageDecision(BaseModel):
    """Final post-guardrail triage decision ready for monday.com CRM sync."""

    intent: IntentCategory
    urgency: UrgencyTier
    language: LanguageLabel
    fit_score: int = Field(ge=0, le=100)
    lead_status: LeadStatusLabel
    score_rationale: str
    next_best_action: str
    summary_en: str
    summary_he: str
    draft_followup: str
    guardrail_flags: list[GuardrailFlag] = Field(default_factory=list)
    telemetry: TelemetryMetrics

    def format_guardrails_str(self) -> str:
        """Render comma-separated deterministic guardrail flags."""
        active = [flag.value for flag in self.guardrail_flags if flag != GuardrailFlag.NONE]
        return ", ".join(dict.fromkeys(active)) if active else GuardrailFlag.NONE.value
