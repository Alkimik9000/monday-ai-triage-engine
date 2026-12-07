"""Unit tests for concurrent Tier-1/Tier-2 idempotency, multi-touch merge, and DLQ handling."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from triage_engine.ai.router import LLMRouter
from triage_engine.config import Settings
from triage_engine.domain.events import (
    VoipMissedCallPayload,
    WebFormInboundPayload,
    WhatsAppInboundPayload,
)
from triage_engine.domain.monday_models import MondayComplexityInfo
from triage_engine.domain.triage import GuardrailFlag
from triage_engine.ingestion.normalizer import (
    normalize_voip_event,
    normalize_webform_event,
    normalize_whatsapp_event,
)
from triage_engine.monday.client import MondayClient, MondaySchemaError, MondayTransientError
from triage_engine.pipeline.orchestrator import TriageOrchestrator
from triage_engine.store.sqlite_repo import SQLiteRepository


def _build_mock_monday() -> AsyncMock:
    mock_monday = AsyncMock(spec=MondayClient)
    mock_monday.is_live = True
    mock_monday.last_complexity = MondayComplexityInfo(after=9_000_000, reset_in_x_seconds=60)
    mock_monday.find_item_by_lead_key.return_value = None
    mock_monday.create_lead_item.return_value = "item_555001"
    mock_monday.update_lead_item.return_value = "item_555001"
    mock_monday.append_audit_update.return_value = "upd_888001"
    return mock_monday


async def test_concurrent_duplicate_webhook_burst_executes_once(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    llm_router = LLMRouter(test_settings)
    orchestrator = TriageOrchestrator(
        settings=test_settings,
        repo=memory_repo,
        llm_router=llm_router,
        monday_client=mock_monday,
    )

    ev = normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.CONCURRENT_BURST_1",
            from_phone="054-777-1234",
            sender_name="רועי",
            company_name="FinTech IL",
            text="אנחנו 50 נציגים ורוצים דמו דחוף היום!",
        )
    )

    results = await asyncio.gather(*[orchestrator.process(ev) for _ in range(8)])
    statuses = [r.status for r in results]
    assert statuses.count("processed_new") == 1
    assert statuses.count("duplicate_ignored") == 7
    assert mock_monday.create_lead_item.await_count == 1
    assert mock_monday.append_audit_update.await_count == 1


async def test_cross_channel_merge_normalizes_local_and_e164_to_single_monday_item(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    orchestrator = TriageOrchestrator(
        settings=test_settings,
        repo=memory_repo,
        llm_router=LLMRouter(test_settings),
        monday_client=mock_monday,
    )

    web_ev = normalize_webform_event(
        WebFormInboundPayload(
            submission_id="form_101",
            full_name="Dana Levi",
            company_name="ScaleFin",
            email="dana@scalefin.co.il",
            phone="054-999-1122",
            employee_count=20,
            message="Interested in scheduling a CRM walkthrough next week.",
        )
    )
    voip_ev = normalize_voip_event(
        VoipMissedCallPayload(
            call_id="sip_102",
            caller_phone="+972-54-999-1122",
            caller_name="Dana Levi",
            duration_sec=16,
            voicemail_transcript="היי זו דנה, מתקשרת דחוף להקדים את הדמו להיום!",
        )
    )

    r1 = await orchestrator.process(web_ev)
    r2 = await orchestrator.process(voip_ev)

    assert r1.status == "processed_new"
    assert r2.status == "processed_merged"
    assert r1.monday is not None and r2.monday is not None
    assert r1.monday.item_id == r2.monday.item_id == "item_555001"
    assert r2.decision is not None
    assert GuardrailFlag.DEDUP_MERGED in r2.decision.guardrail_flags
    assert mock_monday.create_lead_item.await_count == 1
    assert mock_monday.update_lead_item.await_count == 1
    assert mock_monday.append_audit_update.await_count == 2


async def test_schema_error_persists_event_to_dead_letter_queue(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    mock_monday.create_lead_item.side_effect = MondaySchemaError(
        "ColumnValueException: missing status label"
    )
    orchestrator = TriageOrchestrator(
        settings=test_settings,
        repo=memory_repo,
        llm_router=LLMRouter(test_settings),
        monday_client=mock_monday,
    )

    ev = normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.DLQ_TEST",
            from_phone="052-223-9876",
            text="רוצים לשמוע פרטים על המערכת ל-15 נציגים",
        )
    )
    res = await orchestrator.process(ev)
    assert res.status == "dead_lettered"
    dlq = await memory_repo.list_dead_letters()
    assert len(dlq) == 1
    assert dlq[0]["event_id"] == "wamid.DLQ_TEST"


async def test_transient_failure_releases_event_claim_so_retry_succeeds(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    mock_monday.create_lead_item.side_effect = [
        MondayTransientError("monday.com upstream HTTP 503"),
        "item_555002",
    ]
    orchestrator = TriageOrchestrator(
        settings=test_settings,
        repo=memory_repo,
        llm_router=LLMRouter(test_settings),
        monday_client=mock_monday,
    )

    ev = normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.RETRY_AFTER_503",
            from_phone="054-888-7766",
            text="אנחנו 35 נציגים ומבקשים דמו דחוף היום!",
        )
    )

    with pytest.raises(MondayTransientError):
        await orchestrator.process(ev)

    # Retry with the exact same event_id must succeed rather than short-circuit as duplicate
    retried = await orchestrator.process(ev)
    assert retried.status == "processed_new"
    assert retried.monday is not None
    assert retried.monday.item_id == "item_555002"
    assert mock_monday.create_lead_item.await_count == 2


async def test_transient_failure_after_create_merges_on_retry_without_duplicate_item(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    mock_monday.append_audit_update.side_effect = [
        MondayTransientError("Transient network drop during create_update"),
        "upd_retry_ok",
    ]
    orchestrator = TriageOrchestrator(
        settings=test_settings,
        repo=memory_repo,
        llm_router=LLMRouter(test_settings),
        monday_client=mock_monday,
    )

    ev = normalize_whatsapp_event(
        WhatsAppInboundPayload(
            message_id="wamid.PARTIAL_RETRY_1",
            from_phone="052-901-2233",
            text="רוצים לשמוע על אינטגרציית API ל-40 נציגים דחוף",
        )
    )

    with pytest.raises(MondayTransientError):
        await orchestrator.process(ev)

    # Because lead_key -> item_id was cached immediately after create_lead_item,
    # retry updates/merges the existing item instead of creating a duplicate item.
    retried = await orchestrator.process(ev)
    assert retried.status == "processed_merged"
    assert retried.monday is not None
    assert retried.monday.item_id == "item_555001"
    assert mock_monday.create_lead_item.await_count == 1
    assert mock_monday.update_lead_item.await_count == 1
