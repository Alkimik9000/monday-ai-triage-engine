"""Multi-model structured LLM router (Gemini -> OpenAI-Compatible -> Deterministic Fallback)."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx
from pydantic import ValidationError

from triage_engine.ai.fallback import RuleBasedFallbackClassifier
from triage_engine.ai.prompts import SYSTEM_PROMPT, build_user_prompt
from triage_engine.config import Settings
from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.triage import (
    GuardrailFlag,
    LLMExtractionSchema,
    TelemetryMetrics,
    TriageDecision,
)
from triage_engine.guardrails.post_validator import apply_post_guardrails

logger = logging.getLogger(__name__)

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

# Per-1M token pricing table (USD) for transparent RevOps cost telemetry
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gpt-4o-mini": (0.15, 0.60),
    "deepseek/deepseek-v4.1-flash": (0.10, 0.28),
}


def _estimate_cost_usd(model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_rate, out_rate = _MODEL_PRICING_PER_1M.get(model_id, (0.15, 0.60))
    cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
    return round(cost, 7)


def _parse_llm_json(raw_content: str) -> LLMExtractionSchema:
    cleaned = _JSON_FENCE_RE.sub("", raw_content.strip()).strip()
    data = json.loads(cleaned)
    return LLMExtractionSchema.model_validate(data)


class LLMRouter:
    """Provider-agnostic structured extraction router with automatic failover & telemetry."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        fallback_classifier: RuleBasedFallbackClassifier | None = None,
    ) -> None:
        self._settings = settings
        self._external_client = http_client
        self._fallback = fallback_classifier or RuleBasedFallbackClassifier()

    async def triage(
        self,
        event: NormalizedInboundEvent,
        pre_flags: list[GuardrailFlag],
    ) -> TriageDecision:
        """Extract structured TriageDecision via configured LLM cascade + post-LLM guardrails."""
        mode = self._settings.triage_llm_mode
        attempted_remote = False
        start_perf = time.perf_counter()

        if mode != "deterministic":
            # 1. Primary Provider: Google Gemini Structured JSON
            if self._settings.gemini_api_key.strip():
                attempted_remote = True
                try:
                    extraction, telemetry = await self._call_gemini(event)
                    return apply_post_guardrails(extraction, pre_flags, telemetry)
                except (httpx.HTTPError, json.JSONDecodeError, ValidationError, KeyError) as exc:
                    logger.warning("Primary Gemini provider failed; failing over: %s", exc)

            # 2. Secondary Provider: OpenAI-Compatible Structured Endpoint
            if self._settings.openai_compat_api_key.strip():
                attempted_remote = True
                try:
                    extraction, telemetry = await self._call_openai_compat(event)
                    return apply_post_guardrails(extraction, pre_flags, telemetry)
                except (httpx.HTTPError, json.JSONDecodeError, ValidationError, KeyError) as exc:
                    logger.warning(
                        "Secondary OpenAI-compat provider failed; using fallback: %s", exc
                    )

            if mode == "live" and not attempted_remote:
                attempted_remote = True
                logger.warning("TRIAGE_LLM_MODE=live set without API keys; degrading to fallback")

        # 3. Tertiary / Offline Deterministic Classifier (Zero dropped leads)
        extraction = self._fallback.classify(event)
        elapsed_ms = round((time.perf_counter() - start_perf) * 1000.0, 2)
        telemetry = TelemetryMetrics(
            provider="deterministic",
            model_id="rule-based-bilingual-v1",
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=elapsed_ms,
            estimated_cost_usd=0.0,
            used_fallback=attempted_remote,
            zero_llm_fast_path=False,
        )
        return apply_post_guardrails(extraction, pre_flags, telemetry)

    async def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        client = httpx.AsyncClient(timeout=self._settings.llm_timeout_seconds)
        return client, True

    async def _call_gemini(
        self,
        event: NormalizedInboundEvent,
    ) -> tuple[LLMExtractionSchema, TelemetryMetrics]:
        model = self._settings.gemini_model
        base = self._settings.gemini_api_base_url.rstrip("/")
        url = f"{base}/models/{model}:generateContent"
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": build_user_prompt(event)}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
            },
        }
        client, owns_client = await self._get_client()
        t0 = time.perf_counter()
        try:
            resp = await client.post(
                url,
                params={"key": self._settings.gemini_api_key},
                json=payload,
            )
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
        finally:
            if owns_client:
                await client.aclose()

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_text = str(body["candidates"][0]["content"]["parts"][0]["text"])
        extraction = _parse_llm_json(raw_text)
        usage = body.get("usageMetadata", {})
        prompt_toks = int(usage.get("promptTokenCount", 0))
        completion_toks = int(usage.get("candidatesTokenCount", 0))
        metrics = TelemetryMetrics(
            provider="gemini",
            model_id=model,
            prompt_tokens=prompt_toks,
            completion_tokens=completion_toks,
            latency_ms=latency_ms,
            estimated_cost_usd=_estimate_cost_usd(model, prompt_toks, completion_toks),
            used_fallback=False,
            zero_llm_fast_path=False,
        )
        return extraction, metrics

    async def _call_openai_compat(
        self,
        event: NormalizedInboundEvent,
    ) -> tuple[LLMExtractionSchema, TelemetryMetrics]:
        model = self._settings.openai_compat_model
        base = self._settings.openai_compat_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(event)},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self._settings.openai_compat_api_key}",
            "Content-Type": "application/json",
        }
        client, owns_client = await self._get_client()
        t0 = time.perf_counter()
        try:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
        finally:
            if owns_client:
                await client.aclose()

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_text = str(body["choices"][0]["message"]["content"])
        extraction = _parse_llm_json(raw_text)
        usage = body.get("usage", {})
        prompt_toks = int(usage.get("prompt_tokens", 0))
        completion_toks = int(usage.get("completion_tokens", 0))
        metrics = TelemetryMetrics(
            provider="openai_compat",
            model_id=model,
            prompt_tokens=prompt_toks,
            completion_tokens=completion_toks,
            latency_ms=latency_ms,
            estimated_cost_usd=_estimate_cost_usd(model, prompt_toks, completion_toks),
            used_fallback=False,
            zero_llm_fast_path=False,
        )
        return extraction, metrics
