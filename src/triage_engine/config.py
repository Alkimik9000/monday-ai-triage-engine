"""Application configuration validated via Pydantic BaseSettings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed environment settings for monday-ai-triage-engine."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application & local storage
    app_env: str = "development"
    log_level: str = "INFO"
    sqlite_db_path: Path = Field(default=Path("data/triage_state.sqlite3"))
    default_phone_region: str = "IL"

    # Webhook security
    monday_webhook_path_token: str = "dev-webhook-secret-token-change-me-32chars"
    # Optional shared secret for /api/v1/webhooks/inbound/* (supports X-Webhook-Secret or X-Hub-Signature-256)
    inbound_webhook_secret: str = ""

    # Optional outbound HITL follow-up webhook (when empty, persists to local SQLite hitl_outbox only)
    outbox_webhook_url: str = ""
    outbox_webhook_secret: str = ""
    outbox_timeout_seconds: float = 8.0

    # monday.com GraphQL v2 API
    monday_api_url: str = "https://api.monday.com/v2"
    monday_api_version: str = "2026-10"
    monday_api_token: str = ""
    monday_board_id: int = 1849201942

    # Board group IDs
    monday_group_sla_urgent: str = "topics"
    monday_group_triage_queue: str = "new_group"
    monday_group_disqualified: str = "disqualified_group"

    # Board column IDs
    col_lead_key: str = "lead_key"
    col_lead_status: str = "lead_status"
    col_channel: str = "channel_source"
    col_language: str = "language_detected"
    col_urgency: str = "urgency_tier"
    col_fit_score: str = "fit_score"
    col_phone: str = "contact_phone"
    col_email: str = "contact_email"
    col_intent: str = "intent_category"
    col_next_action: str = "next_best_action"
    col_guardrails: str = "guardrail_flags"
    col_last_event_id: str = "last_event_id"

    monday_dry_run: bool = False

    # Multi-model LLM routing
    triage_llm_mode: Literal["auto", "live", "deterministic"] = "auto"
    llm_timeout_seconds: float = 8.0

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_api_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    openai_compat_api_key: str = ""
    openai_compat_model: str = "gpt-4o-mini"
    openai_compat_base_url: str = "https://api.openai.com/v1"

    def is_monday_live(self) -> bool:
        """Return True when live monday.com GraphQL calls should be executed."""
        if self.monday_dry_run:
            return False
        token = self.monday_api_token.strip()
        return bool(token) and not token.startswith("replace-with-")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
