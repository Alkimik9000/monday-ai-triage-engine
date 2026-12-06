"""Unit tests for multi-model LLM routing, failover cascade, and telemetry calculation."""

from __future__ import annotations

import json

import httpx
import respx

from triage_engine.ai.router import LLMRouter
from triage_engine.config import Settings
from triage_engine.domain.events import WhatsAppInboundPayload
from triage_engine.domain.triage import GuardrailFlag, IntentCategory, LeadStatusLabel
from triage_engine.ingestion.normalizer import normalize_whatsapp_event


def _sample_event() -> object:
    return normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.llm_test",
            from_phone="054-555-6677",
            sender_name="Dana",
            company_name="CloudFin IL",
            text="היי, אנחנו 45 נציגים בפינטק בתל אביב ורוצים דמו היום לחיבור מוקד הטלפוניה.",
        )
    )


@respx.mock
async def test_llm_router_primary_gemini_structured_extraction() -> None:
    settings = Settings(
        triage_llm_mode="auto",
        gemini_api_key="fake-gemini-key",
        gemini_model="gemini-2.5-flash",
    )
    gemini_json = {
        "intent": "Demo / Sales",
        "urgency": "P1 - Immediate (<5m)",
        "language": "Hebrew (RTL)",
        "fit_score": 91,
        "score_rationale": "45-seat Tel Aviv fintech requesting urgent same-day demo.",
        "next_best_action": "Call Dana within 5 minutes and schedule technical demo.",
        "summary_en": "45-seat Tel Aviv fintech requesting urgent SIP-to-monday demo today.",
        "summary_he": "חברת פינטק בתל אביב עם 45 נציגים מבקשת דמו דחוף להיום.",
        "draft_followup": "שלום דנה, נשמח להציג לכם דמו מותאם היום — מתי נוח לשיחה קצרה?",
    }
    respx.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}],
                "usageMetadata": {"promptTokenCount": 420, "candidatesTokenCount": 140},
            },
        )
    )

    async with httpx.AsyncClient() as client:
        router = LLMRouter(settings, http_client=client)
        from triage_engine.domain.events import NormalizedInboundEvent

        ev = _sample_event()
        assert isinstance(ev, NormalizedInboundEvent)
        decision = await router.triage(ev, pre_flags=[])

    assert decision.telemetry.provider == "gemini"
    assert decision.telemetry.prompt_tokens == 420
    assert decision.telemetry.completion_tokens == 140
    assert decision.telemetry.estimated_cost_usd > 0
    assert decision.lead_status == LeadStatusLabel.HOT_CALL_NOW


@respx.mock
async def test_llm_router_failover_gemini_503_to_secondary_and_then_fallback() -> None:
    settings = Settings(
        triage_llm_mode="auto",
        gemini_api_key="fake-gemini-key",
        openai_compat_api_key="fake-secondary-key",
        openai_compat_model="gpt-4o-mini",
    )
    respx.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    ).mock(return_value=httpx.Response(503, text="Service Unavailable"))

    secondary_json = {
        "intent": "Enterprise API",
        "urgency": "P1 - Immediate (<5m)",
        "language": "Hebrew (RTL)",
        "fit_score": 88,
        "score_rationale": "Fintech scale signal.",
        "next_best_action": "Call immediately.",
        "summary_en": "Urgent fintech integration request.",
        "summary_he": "בקשת אינטגרציה דחופה מפינטק.",
        "draft_followup": "שלום דנה, נחזור אלייך בדקות הקרובות לתיאום הדגמה.",
    }
    sec_route = respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(secondary_json)}}],
                "usage": {"prompt_tokens": 390, "completion_tokens": 110},
            },
        )
    )

    from triage_engine.domain.events import NormalizedInboundEvent

    ev = _sample_event()
    assert isinstance(ev, NormalizedInboundEvent)

    async with httpx.AsyncClient() as client:
        router = LLMRouter(settings, http_client=client)
        decision_sec = await router.triage(ev, pre_flags=[])
        assert decision_sec.telemetry.provider == "openai_compat"
        assert decision_sec.intent == IntentCategory.ENTERPRISE_API

        # Now simulate secondary ALSO failing -> degrades gracefully to deterministic fallback
        sec_route.mock(return_value=httpx.Response(502, text="Bad Gateway"))
        decision_fb = await router.triage(ev, pre_flags=[])
        assert decision_fb.telemetry.provider == "deterministic"
        assert decision_fb.telemetry.used_fallback is True
        assert GuardrailFlag.LLM_FALLBACK_USED in decision_fb.guardrail_flags
