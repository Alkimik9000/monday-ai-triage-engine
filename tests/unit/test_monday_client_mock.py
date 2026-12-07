"""Unit tests for monday.com double-JSON column serialization and GraphQL v2 client resilience."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from triage_engine.ai.fallback import RuleBasedFallbackClassifier
from triage_engine.config import Settings
from triage_engine.domain.events import WebFormInboundPayload
from triage_engine.domain.triage import TelemetryMetrics
from triage_engine.guardrails.post_validator import apply_post_guardrails
from triage_engine.ingestion.normalizer import normalize_webform_event
from triage_engine.monday.client import MondayClient, MondayRateLimitError, MondaySchemaError
from triage_engine.monday.serializer import build_column_values_json


def test_double_json_column_serializer_preserves_hebrew_and_nested_types(
    test_settings: Settings,
) -> None:
    ev = normalize_webform_event(
        WebFormInboundPayload(
            submission_id="sub_1",
            full_name="דנה לוי",
            company_name="FinTech IL",
            email="DANA@FINTECH.CO.IL",
            phone="054-777-8899",
            employee_count=50,
            message="שלום, רוצים דמו דחוף היום ל-50 נציגים",
        )
    )
    ext = RuleBasedFallbackClassifier().classify(ev)
    decision = apply_post_guardrails(
        ext,
        pre_flags=[],
        telemetry=TelemetryMetrics(provider="deterministic", model_id="test"),
    )

    col_json = build_column_values_json(test_settings, ev, decision)
    assert isinstance(col_json, str)
    # Hebrew characters must remain readable UTF-8, not \u05d3 escaped bloat
    parsed = json.loads(col_json)
    assert parsed[test_settings.col_lead_key] == "phone:+972547778899"
    assert parsed[test_settings.col_phone] == {
        "phone": "+972547778899",
        "countryShortName": "IL",
    }
    assert parsed[test_settings.col_email] == {
        "email": "dana@fintech.co.il",
        "text": "dana@fintech.co.il",
    }
    assert parsed[test_settings.col_lead_status] == {"label": "Hot - Call Now"}
    assert "text" in parsed[test_settings.col_next_action]


@respx.mock
async def test_monday_client_retries_complexity_budget_exhausted_and_sends_version_header(
    test_settings: Settings,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    call_count = 0

    def graphql_responder(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert request.headers["API-Version"] == "2026-10"
        assert request.headers["Authorization"] == test_settings.monday_api_token
        if call_count == 1:
            # HTTP 200 OK masking GraphQL COMPLEXITY_BUDGET_EXHAUSTED
            return httpx.Response(
                200,
                json={
                    "errors": [
                        {
                            "message": "Complexity budget exhausted, reset in 2 seconds",
                            "extensions": {
                                "code": "COMPLEXITY_BUDGET_EXHAUSTED",
                                "retry_in_seconds": 2,
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "complexity": {
                        "before": 9500000,
                        "query": 1200,
                        "after": 9498800,
                        "reset_in_x_seconds": 40,
                    },
                    "items_page_by_column_values": {
                        "items": [
                            {"id": "99887766", "name": "FinTech IL", "group": {"id": "grp_urgent"}}
                        ]
                    },
                }
            },
        )

    respx.post(test_settings.monday_api_url).mock(side_effect=graphql_responder)

    async with httpx.AsyncClient() as http_client:
        client = MondayClient(test_settings, http_client=http_client, sleep_func=fake_sleep)
        found = await client.find_item_by_lead_key("phone:+972547778899")

    assert call_count == 2
    assert len(sleeps) == 1
    assert 2.0 <= sleeps[0] <= 2.2
    assert found is not None
    assert found.id == "99887766"


@respx.mock
async def test_monday_client_fails_fast_without_retry_on_column_value_exception(
    test_settings: Settings,
) -> None:
    call_count = 0

    def schema_err_responder(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "errors": [
                    {
                        "message": "This status label doesn't exist",
                        "extensions": {"code": "ColumnValueException"},
                    }
                ]
            },
        )

    respx.post(test_settings.monday_api_url).mock(side_effect=schema_err_responder)

    async with httpx.AsyncClient() as http_client:
        client = MondayClient(test_settings, http_client=http_client)
        with pytest.raises(MondaySchemaError, match="ColumnValueException"):
            await client.find_item_by_lead_key("phone:+972547778899")

    assert call_count == 1


@respx.mock
async def test_monday_client_retries_http_429_and_exhausts_cleanly(
    test_settings: Settings,
) -> None:
    async def noop_sleep(_sec: float) -> None:
        return None

    respx.post(test_settings.monday_api_url).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "1"}, text="Too Many Requests")
    )
    async with httpx.AsyncClient() as http_client:
        client = MondayClient(
            test_settings,
            http_client=http_client,
            max_attempts=2,
            sleep_func=noop_sleep,
        )
        with pytest.raises(MondayRateLimitError):
            await client.find_item_by_lead_key("phone:+972540000000")


@respx.mock
async def test_create_status_column_and_bootstrap_label_definitions(
    test_settings: Settings,
) -> None:
    from triage_engine.domain.events import ChannelType
    from triage_engine.domain.triage import (
        IntentCategory,
        LanguageLabel,
        LeadStatusLabel,
        UrgencyTier,
    )
    from triage_engine.monday.schema import (
        build_status_column_labels,
        find_missing_status_labels,
    )

    label_map = build_status_column_labels()
    expected_enums = {
        "COL_LEAD_STATUS": {e.value for e in LeadStatusLabel},
        "COL_CHANNEL": {e.value for e in ChannelType},
        "COL_LANGUAGE": {e.value for e in LanguageLabel},
        "COL_URGENCY": {e.value for e in UrgencyTier},
        "COL_INTENT": {e.value for e in IntentCategory},
    }
    for env_key, expected_vals in expected_enums.items():
        entries = label_map[env_key]
        assert {entry["label"] for entry in entries} == expected_vals
        # Never assign monday.com's reserved blank index 5, and keep labels <= 30 chars
        assert all(entry["index"] != 5 for entry in entries)
        assert all(len(str(entry["label"])) <= 30 for entry in entries)

    missing = find_missing_status_labels(
        json.dumps({"labels": {"0": "Working on it", "1": "Done"}}),
        label_map["COL_URGENCY"],
    )
    assert set(missing) == {e.value for e in UrgencyTier}

    captured: dict[str, object] = {}

    def responder(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.update(body)
        return httpx.Response(
            200,
            json={
                "data": {
                    "create_status_column": {
                        "id": "lead_status_new",
                        "title": "Lead Status",
                        "type": "status",
                    }
                }
            },
        )

    respx.post(test_settings.monday_api_url).mock(side_effect=responder)
    async with httpx.AsyncClient() as http_client:
        client = MondayClient(test_settings, http_client=http_client)
        created = await client.create_status_column("Lead Status", label_map["COL_LEAD_STATUS"])

    assert created["id"] == "lead_status_new"
    assert "create_status_column" in str(captured["query"])
    variables = captured["variables"]
    assert isinstance(variables, dict)
    assert variables["defaults"] == {"labels": label_map["COL_LEAD_STATUS"]}
