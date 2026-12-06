"""Live monday.com Developer Sandbox integration test (create -> merge -> verify -> delete)."""

from __future__ import annotations

import os
import random

import pytest

from triage_engine.ai.router import LLMRouter
from triage_engine.config import get_settings
from triage_engine.domain.events import VoipMissedCallPayload, WhatsAppInboundPayload
from triage_engine.ingestion.normalizer import normalize_voip_event, normalize_whatsapp_event
from triage_engine.monday.client import MondayClient
from triage_engine.pipeline.orchestrator import TriageOrchestrator
from triage_engine.store.sqlite_repo import SQLiteRepository


@pytest.mark.monday_live
async def test_live_monday_sandbox_full_lifecycle_with_teardown() -> None:
    settings = get_settings()
    if os.getenv("RUN_LIVE_MONDAY_TESTS") != "1" or not settings.is_monday_live():
        pytest.skip(
            "Live monday.com sandbox test skipped (set RUN_LIVE_MONDAY_TESTS=1 and MONDAY_API_TOKEN)"
        )

    suffix = random.randint(200000, 999999)
    raw_local_phone = f"054-{suffix // 1000:03d}-{suffix % 1000:04d}"[:12]
    repo = SQLiteRepository(":memory:")
    await repo.initialize()
    monday_client = MondayClient(settings)
    orchestrator = TriageOrchestrator(
        settings=settings,
        repo=repo,
        llm_router=LLMRouter(settings),
        monday_client=monday_client,
    )

    created_item_id: str | None = None
    try:
        ev1 = normalize_whatsapp_event(
            WhatsAppInboundPayload(
                message_id=f"wamid.LIVE_E2E_{suffix}_1",
                from_phone=raw_local_phone,
                sender_name="בדיקת אוטומציה",
                company_name=f"[E2E-TEST-{suffix}] Tel Aviv Sandbox",
                text="היי, אנחנו 40 נציגים ומבקשים דמו דחוף היום לחיבור monday.",
            )
        )
        r1 = await orchestrator.process(ev1)
        assert r1.status == "processed_new"
        assert r1.monday is not None
        created_item_id = r1.monday.item_id

        ev2 = normalize_voip_event(
            VoipMissedCallPayload(
                call_id=f"sip.LIVE_E2E_{suffix}_2",
                caller_phone=ev1.contact.phone_e164 or raw_local_phone,
                duration_sec=12,
                voicemail_transcript="הודעת המשך מאותו מספר לבדיקת מיזוג לידים.",
            )
        )
        r2 = await orchestrator.process(ev2)
        assert r2.status == "processed_merged"
        assert r2.monday is not None
        assert r2.monday.item_id == created_item_id
    finally:
        if created_item_id is not None:
            await monday_client.delete_item(created_item_id)
        await repo.close()
