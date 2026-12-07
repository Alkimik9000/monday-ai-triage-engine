"""Unit tests for bi-directional monday.com HITL webhook challenge, security, and loop guards."""

from __future__ import annotations

import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import httpx
import respx

from triage_engine.config import Settings
from triage_engine.domain.monday_models import MondayComplexityInfo
from triage_engine.hitl.dispatcher import HITLDispatcher
from triage_engine.main import create_app
from triage_engine.monday.client import MondayAuthError, MondayClient, MondayRateLimitError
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


async def test_inbound_webhook_auth_enforces_secret_and_hmac_signature(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    secured_settings = test_settings.model_copy(
        update={"inbound_webhook_secret": "super-secret-inbound-key"}
    )
    app = create_app(
        settings=secured_settings,
        repo=memory_repo,
        monday_client=_build_mock_monday(),
    )
    transport = httpx.ASGITransport(app=app)
    payload = {
        "message_id": "wamid.AUTH_1",
        "from_phone": "054-777-8899",
        "text": "היי, רוצים דמו ל-30 נציגים",
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing auth header -> 401
        missing = await client.post("/api/v1/webhooks/inbound/whatsapp", json=payload)
        assert missing.status_code == 401

        # Wrong secret -> 401
        wrong = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json=payload,
            headers={"X-Webhook-Secret": "wrong-secret"},
        )
        assert wrong.status_code == 401

        # Valid shared secret header -> 200
        ok_secret = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json=payload,
            headers={"X-Webhook-Secret": "super-secret-inbound-key"},
        )
        assert ok_secret.status_code == 200
        assert ok_secret.json()["status"] == "processed_new"

        # Valid HMAC-SHA256 signature header -> 200
        raw_bytes = json.dumps({**payload, "message_id": "wamid.AUTH_2"}).encode("utf-8")
        sig = (
            "sha256=" + hmac.new(b"super-secret-inbound-key", raw_bytes, hashlib.sha256).hexdigest()
        )
        ok_hmac = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sig,
            },
        )
        assert ok_hmac.status_code == 200
        assert ok_hmac.json()["status"] == "processed_merged"


async def test_middleware_rejects_malformed_content_length_and_maps_monday_errors(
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

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad_len = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            content=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": "not-an-int"},
        )
        assert bad_len.status_code == 400

        mock_monday.create_lead_item.side_effect = MondayRateLimitError(
            "Complexity exhausted", retry_after_seconds=4.2
        )
        rate_limited = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json={
                "message_id": "wamid.RATE_503",
                "from_phone": "054-777-8899",
                "text": "רוצים דמו ל-20 נציגים",
            },
        )
        assert rate_limited.status_code == 503
        assert rate_limited.headers["retry-after"] == "5"

        mock_monday.create_lead_item.side_effect = MondayAuthError("401 Unauthorized")
        auth_err = await client.post(
            "/api/v1/webhooks/inbound/whatsapp",
            json={
                "message_id": "wamid.AUTH_502",
                "from_phone": "054-777-8899",
                "text": "רוצים דמו ל-20 נציגים",
            },
        )
        assert auth_err.status_code == 502


@respx.mock
async def test_hitl_outbox_webhook_delivery_records_delivered_and_failed_statuses(
    test_settings: Settings,
    memory_repo: SQLiteRepository,
) -> None:
    outbox_url = "https://relay.example.test/outbound/followup"
    outbox_settings = test_settings.model_copy(
        update={
            "outbox_webhook_url": outbox_url,
            "outbox_webhook_secret": "outbox-hmac-secret",
        }
    )
    mock_monday = _build_mock_monday()

    captured_headers: dict[str, str] = {}

    def ok_responder(request: httpx.Request) -> httpx.Response:
        captured_headers["secret"] = request.headers.get("x-webhook-secret", "")
        captured_headers["sig"] = request.headers.get("x-hub-signature-256", "")
        expected_sig = (
            "sha256=" + hmac.new(b"outbox-hmac-secret", request.content, hashlib.sha256).hexdigest()
        )
        assert captured_headers["sig"] == expected_sig
        return httpx.Response(200, json={"accepted": True})

    route = respx.post(outbox_url).mock(side_effect=ok_responder)

    async with httpx.AsyncClient() as http_client:
        dispatcher = HITLDispatcher(
            settings=outbox_settings,
            repo=memory_repo,
            monday_client=mock_monday,
            http_client=http_client,
        )
        from triage_engine.domain.monday_models import MondayWebhookEnvelope

        env_ok = MondayWebhookEnvelope.model_validate(
            {
                "event": {
                    "boardId": outbox_settings.monday_board_id,
                    "pulseId": 990011,
                    "pulseName": "Test Lead",
                    "columnId": outbox_settings.col_lead_status,
                    "value": {"label": {"text": "Send Follow-Up"}},
                    "previousValue": {"label": {"text": "Hot - Call Now"}},
                    "triggerUuid": "uuid_outbox_ok_1",
                }
            }
        )
        res_ok = await dispatcher.handle_event(env_ok.event)
        assert res_ok.status == "followup_dispatched"
        assert res_ok.delivery_status == "delivered"
        assert captured_headers["secret"] == "outbox-hmac-secret"
        assert route.call_count == 1

        # Downstream relay 500 still persists outbox + monday audit update with delivery_failed
        respx.post(outbox_url).mock(return_value=httpx.Response(500, text="Relay down"))
        env_fail = MondayWebhookEnvelope.model_validate(
            {
                "event": {
                    "boardId": outbox_settings.monday_board_id,
                    "pulseId": 990012,
                    "pulseName": "Test Lead 2",
                    "columnId": outbox_settings.col_lead_status,
                    "value": {"label": {"text": "Send Follow-Up"}},
                    "previousValue": {"label": {"text": "New - AI Triaged"}},
                    "triggerUuid": "uuid_outbox_fail_2",
                }
            }
        )
        res_fail = await dispatcher.handle_event(env_fail.event)
        assert res_fail.status == "followup_dispatched"
        assert res_fail.delivery_status == "delivery_failed"

    entries = await memory_repo.list_outbox()
    assert [e.delivery_status for e in entries] == ["delivered", "delivery_failed"]
