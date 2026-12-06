"""Unit tests for bi-directional monday.com HITL webhook challenge, security, and loop guards."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx

from triage_engine.config import Settings
from triage_engine.domain.monday_models import MondayComplexityInfo
from triage_engine.main import create_app
from triage_engine.monday.client import MondayClient
from triage_engine.store.sqlite_repo import SQLiteRepository


def _build_mock_monday() -> AsyncMock:
    mock_monday = AsyncMock(spec=MondayClient)
    mock_monday.is_live = True
    mock_monday.last_complexity = MondayComplexityInfo(after=9_000_000, reset_in_x_seconds=60)
    mock_monday.find_item_by_lead_key.return_value = None
    mock_monday.create_lead_item.return_value = "1772099344"
    mock_monday.update_lead_item.return_value = "1772099344"
    mock_monday.append_audit_update.return_value = "upd_hitl_1"
    return mock_monday


async def test_monday_webhook_challenge_token_security_and_size_guard(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    app = create_app(
        settings=test_settings,
        repo=memory_repo,
        monday_client=_build_mock_monday(),
    )
    transport = httpx.ASGITransport(app=app)
    token = test_settings.monday_webhook_path_token

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Invalid token -> 404
        bad = await client.post("/api/v1/webhooks/monday/wrong-token", json={"challenge": "abc"})
        assert bad.status_code == 404

        # 2. Valid challenge handshake -> 200 echo
        ok = await client.post(
            f"/api/v1/webhooks/monday/{token}",
            json={"challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmd"},
        )
        assert ok.status_code == 200
        assert ok.json() == {"challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmd"}

        # 3. Payload > 64KB -> 413 Content Too Large
        oversized = await client.post(
            f"/api/v1/webhooks/monday/{token}",
            content="x" * (65 * 1024),
            headers={"content-type": "application/json"},
        )
        assert oversized.status_code == 413


async def test_hitl_send_followup_disqualified_suppression_and_loop_guard(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    mock_monday = _build_mock_monday()
    app = create_app(
        settings=test_settings,
        repo=memory_repo,
        monday_client=mock_monday,
    )
    transport = httpx.ASGITransport(app=app)
    token = test_settings.monday_webhook_path_token

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Step 1: Ingest a VIP WhatsApp lead (creates item 1772099344)
        ingest_resp = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json={
                "message_id": "wamid.HITL_LEAD_1",
                "from_phone": "054-777-8899",
                "sender_name": "רועי כהן",
                "company_name": "Kineret FinTech",
                "text": "היי, אנחנו 60 נציגים בפינטק ורוצים דמו דחוף היום!",
            },
        )
        assert ingest_resp.status_code == 200

        # Step 2: Simulate monday firing webhook back for bot-written status 'Hot - Call Now'
        bot_echo = await client.post(
            f"/api/v1/webhooks/monday/{token}",
            json={
                "event": {
                    "boardId": test_settings.monday_board_id,
                    "pulseId": 1772099344,
                    "pulseName": "Kineret FinTech — רועי כהן",
                    "columnId": test_settings.col_lead_status,
                    "value": {"label": {"text": "Hot - Call Now"}},
                    "previousValue": {"label": {"text": "New - AI Triaged"}},
                    "triggerUuid": "uuid_bot_echo_1",
                }
            },
        )
        assert bot_echo.json()["status"] == "ignored_non_trigger_status"

        # Step 3: Rep clicks 'Send Follow-Up' in monday UI
        followup_payload = {
            "event": {
                "boardId": test_settings.monday_board_id,
                "pulseId": 1772099344,
                "pulseName": "Kineret FinTech — רועי כהן",
                "columnId": test_settings.col_lead_status,
                "value": {"label": {"text": "Send Follow-Up"}},
                "previousValue": {"label": {"text": "Hot - Call Now"}},
                "triggerUuid": "uuid_human_followup_1",
            }
        }
        fu_resp = await client.post(f"/api/v1/webhooks/monday/{token}", json=followup_payload)
        assert fu_resp.json()["status"] == "followup_dispatched"
        outbox = await memory_repo.list_outbox("1772099344")
        assert len(outbox) == 1
        assert outbox[0].recipient == "+972547778899"

        # Duplicate webhook retry with identical triggerUuid is ignored
        dup_fu = await client.post(f"/api/v1/webhooks/monday/{token}", json=followup_payload)
        assert dup_fu.json()["status"] == "duplicate_trigger_ignored"

        # Step 4: Rep marks lead 'Disqualified' -> moves to Hold group & adds to DNC suppression
        disq_resp = await client.post(
            f"/api/v1/webhooks/monday/{token}",
            json={
                "event": {
                    "boardId": test_settings.monday_board_id,
                    "pulseId": 1772099344,
                    "pulseName": "Kineret FinTech — רועי כהן",
                    "columnId": test_settings.col_lead_status,
                    "value": {"label": {"text": "Disqualified"}},
                    "previousValue": {"label": {"text": "Send Follow-Up"}},
                    "triggerUuid": "uuid_human_disq_2",
                }
            },
        )
        assert disq_resp.json()["status"] == "lead_disqualified"
        mock_monday.move_item_to_group.assert_awaited_once_with(
            "1772099344",
            test_settings.monday_group_disqualified,
        )

        # Subsequent inbound ping from disqualified number is suppressed without LLM/CRM churn
        suppressed_resp = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json={
                "message_id": "wamid.HITL_AFTER_DISQ",
                "from_phone": "+972547778899",
                "text": "היי שוב, אפשר דמו?",
            },
        )
        assert suppressed_resp.json()["status"] == "suppressed_dnc"
