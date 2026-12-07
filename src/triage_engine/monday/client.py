"""Resilient async monday.com GraphQL v2 client with complexity tracking and smart retries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from triage_engine.config import Settings
from triage_engine.domain.events import NormalizedInboundEvent
from triage_engine.domain.monday_models import MondayBoardItemRef, MondayComplexityInfo
from triage_engine.domain.triage import TriageDecision
from triage_engine.monday.queries import (
    APPEND_AUDIT_UPDATE_MUTATION,
    CREATE_COLUMN_MUTATION,
    CREATE_GROUP_MUTATION,
    CREATE_LEAD_ITEM_MUTATION,
    CREATE_STATUS_COLUMN_MUTATION,
    DELETE_ITEM_MUTATION,
    FIND_LEAD_BY_KEY_QUERY,
    GET_BOARD_SCHEMA_QUERY,
    MOVE_ITEM_TO_GROUP_MUTATION,
    REGISTER_STATUS_WEBHOOK_MUTATION,
    UPDATE_LEAD_COLUMNS_MUTATION,
)
from triage_engine.monday.serializer import build_column_values_json

logger = logging.getLogger(__name__)

_RESET_SECONDS_RE = re.compile(r"reset\s+in\s+(\d+(?:\.\d+)?)\s+seconds?", re.IGNORECASE)

_RATE_LIMIT_CODES = frozenset(
    {
        "COMPLEXITY_BUDGET_EXHAUSTED",
        "ComplexityException",
        "RateLimitExceeded",
        "MAX_CONCURRENCY_EXCEEDED",
    }
)


class MondayAPIError(Exception):
    """Base exception for monday.com GraphQL API failures."""


class MondayAuthError(MondayAPIError):
    """Raised on 401/403 authentication or permission errors (non-retryable)."""


class MondaySchemaError(MondayAPIError):
    """Raised on ColumnValueException, invalid column/board IDs, or schema errors (non-retryable)."""


class MondayTransientError(MondayAPIError):
    """Raised on 5xx or transport errors (retryable with exponential backoff)."""


class MondayRateLimitError(MondayAPIError):
    """Raised on HTTP 429 or GraphQL COMPLEXITY_BUDGET_EXHAUSTED (retryable using reset window)."""

    def __init__(self, message: str, retry_after_seconds: float = 1.0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(0.01, retry_after_seconds)


SleepCallable = Callable[[float], Awaitable[None]]


class MondayClient:
    """Typed monday.com GraphQL v2 client handling headers, double-JSON columns, and budgets."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        *,
        max_attempts: int = 3,
        max_backoff_seconds: float = 30.0,
        complexity_low_watermark: int = 100_000,
        sleep_func: SleepCallable = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._external_client = http_client
        self._max_attempts = max(1, max_attempts)
        self._max_backoff_seconds = max_backoff_seconds
        self._complexity_low_watermark = complexity_low_watermark
        self._sleep = sleep_func
        self.last_complexity = MondayComplexityInfo()

    @property
    def is_live(self) -> bool:
        """True when configured with a live monday.com API token and dry-run is disabled."""
        return self._settings.is_monday_live()

    async def execute_graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute parameterized GraphQL request with complexity inspection & bounded retries."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._send_once(query, variables or {})
            except MondayRateLimitError as exc:
                if attempt >= self._max_attempts:
                    raise
                jitter = random.uniform(0.01, 0.15)
                delay = min(exc.retry_after_seconds + jitter, self._max_backoff_seconds)
                logger.warning(
                    "monday.com complexity/rate limit hit (attempt %d/%d); sleeping %.2fs: %s",
                    attempt,
                    self._max_attempts,
                    delay,
                    exc,
                )
                await self._sleep(delay)
            except MondayTransientError as exc:
                if attempt >= self._max_attempts:
                    raise
                delay = min(
                    (0.4 * (2 ** (attempt - 1))) + random.uniform(0.01, 0.1),
                    self._max_backoff_seconds,
                )
                logger.warning(
                    "monday.com transient transport/5xx error (attempt %d/%d); sleeping %.2fs: %s",
                    attempt,
                    self._max_attempts,
                    delay,
                    exc,
                )
                await self._sleep(delay)

    async def _send_once(
        self,
        query: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        headers = {
            "Authorization": self._settings.monday_api_token,
            "Content-Type": "application/json",
            "API-Version": self._settings.monday_api_version,
        }
        payload = {"query": query, "variables": variables}

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.post(self._settings.monday_api_url, headers=headers, json=payload)
        except httpx.TransportError as exc:
            raise MondayTransientError(f"Transport failure reaching monday.com: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if resp.status_code in (401, 403):
            raise MondayAuthError(f"monday.com authentication rejected ({resp.status_code})")

        if resp.status_code == 429:
            retry_hdr = resp.headers.get("Retry-After", "1")
            try:
                retry_sec = float(retry_hdr)
            except ValueError:
                retry_sec = 1.0
            raise MondayRateLimitError("HTTP 429 Too Many Requests", retry_after_seconds=retry_sec)

        if resp.status_code >= 500:
            raise MondayTransientError(f"monday.com upstream HTTP {resp.status_code}")

        if resp.status_code >= 400:
            raise MondaySchemaError(f"monday.com HTTP {resp.status_code}: {resp.text[:300]}")

        body: dict[str, Any] = resp.json()
        self._inspect_graphql_errors(body)

        data: dict[str, Any] = body.get("data") or {}
        if "complexity" in data and isinstance(data["complexity"], dict):
            comp = MondayComplexityInfo.model_validate(data["complexity"])
            self.last_complexity = comp
            if (
                comp.after is not None
                and comp.after < self._complexity_low_watermark
                and comp.reset_in_x_seconds
            ):
                pause = min(float(comp.reset_in_x_seconds) + 0.1, self._max_backoff_seconds)
                logger.info(
                    "Proactive complexity throttle: remaining=%d (<%d), sleeping %.2fs",
                    comp.after,
                    self._complexity_low_watermark,
                    pause,
                )
                await self._sleep(pause)

        return data

    def _inspect_graphql_errors(self, body: dict[str, Any]) -> None:
        """Detect GraphQL failures masked behind HTTP 200 OK."""
        root_code = str(body.get("error_code") or "")
        root_msg = str(body.get("error_message") or "")
        errors_list: list[dict[str, Any]] = body.get("errors") or []

        if not root_code and not errors_list:
            return

        # Inspect structured GraphQL errors array first
        for err in errors_list:
            msg = str(err.get("message") or root_msg or "Unknown GraphQL error")
            ext: dict[str, Any] = err.get("extensions") or {}
            ext_code = str(ext.get("code") or root_code or "")

            if ext_code in _RATE_LIMIT_CODES or "complexity" in msg.lower():
                retry_val = ext.get("retry_in_seconds") or ext.get("reset_in_x_seconds")
                if retry_val is not None:
                    retry_sec = float(retry_val)
                else:
                    match = _RESET_SECONDS_RE.search(msg)
                    retry_sec = float(match.group(1)) if match else 1.0
                raise MondayRateLimitError(msg, retry_after_seconds=retry_sec)

            raise MondaySchemaError(f"{ext_code or 'GraphQLError'}: {msg}")

        # Fallback for legacy top-level error_code payloads
        if root_code in _RATE_LIMIT_CODES:
            match = _RESET_SECONDS_RE.search(root_msg)
            retry_sec = float(match.group(1)) if match else 1.0
            raise MondayRateLimitError(root_msg or root_code, retry_after_seconds=retry_sec)

        raise MondaySchemaError(f"{root_code}: {root_msg}")

    async def get_board_schema(self) -> dict[str, Any]:
        """Introspect board groups and columns (Day 1 bootstrap & diagnostics)."""
        data = await self.execute_graphql(
            GET_BOARD_SCHEMA_QUERY,
            {"boardId": [str(self._settings.monday_board_id)]},
        )
        boards = data.get("boards") or []
        if not boards:
            raise MondaySchemaError(f"Board {self._settings.monday_board_id} not found")
        return dict(boards[0])

    async def create_group(self, group_name: str) -> dict[str, Any]:
        """Create a board group on monday.com."""
        data = await self.execute_graphql(
            CREATE_GROUP_MUTATION,
            {"boardId": str(self._settings.monday_board_id), "groupName": group_name},
        )
        return dict(data["create_group"])

    async def create_column(
        self,
        title: str,
        column_type: str,
        defaults: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a board column via GraphQL."""
        variables: dict[str, Any] = {
            "boardId": str(self._settings.monday_board_id),
            "title": title,
            "columnType": column_type,
        }
        if defaults is not None:
            variables["defaults"] = json.dumps(defaults, ensure_ascii=False)
        data = await self.execute_graphql(CREATE_COLUMN_MUTATION, variables)
        return dict(data["create_column"])

    async def create_status_column(
        self,
        title: str,
        labels: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Create a typed status column with explicit label/color/index defaults."""
        variables: dict[str, Any] = {
            "boardId": str(self._settings.monday_board_id),
            "title": title,
            "defaults": {"labels": labels},
        }
        data = await self.execute_graphql(CREATE_STATUS_COLUMN_MUTATION, variables)
        return dict(data["create_status_column"])

    async def find_item_by_lead_key(self, lead_key: str) -> MondayBoardItemRef | None:
        """Query monday.com items_page_by_column_values for an existing Lead Key."""
        if not self.is_live:
            return None

        data = await self.execute_graphql(
            FIND_LEAD_BY_KEY_QUERY,
            {
                "boardId": str(self._settings.monday_board_id),
                "columnId": self._settings.col_lead_key,
                "leadKey": lead_key,
            },
        )
        page = data.get("items_page_by_column_values") or {}
        items = page.get("items") or []
        if not items:
            return None

        first = items[0]
        grp = first.get("group") or {}
        return MondayBoardItemRef(
            id=str(first["id"]),
            name=str(first.get("name") or ""),
            group_id=str(grp["id"]) if grp.get("id") else None,
        )

    async def create_lead_item(
        self,
        group_id: str,
        event: NormalizedInboundEvent,
        decision: TriageDecision,
    ) -> str:
        """Create a new lead item with JSON-stringified column values; returns item_id."""
        col_json = build_column_values_json(self._settings, event, decision)
        if not self.is_live:
            digest = hashlib.sha256(event.contact.lead_key.encode("utf-8")).hexdigest()[:10]
            return f"dryrun_{digest}"

        data = await self.execute_graphql(
            CREATE_LEAD_ITEM_MUTATION,
            {
                "boardId": str(self._settings.monday_board_id),
                "groupId": group_id,
                "itemName": event.contact.display_name,
                "columnValues": col_json,
            },
        )
        created = data.get("create_item") or {}
        return str(created["id"])

    async def update_lead_item(
        self,
        item_id: str,
        event: NormalizedInboundEvent,
        decision: TriageDecision,
    ) -> str:
        """Update columns on an existing monday.com item via change_multiple_column_values."""
        col_json = build_column_values_json(self._settings, event, decision)
        if not self.is_live:
            return item_id

        data = await self.execute_graphql(
            UPDATE_LEAD_COLUMNS_MUTATION,
            {
                "boardId": str(self._settings.monday_board_id),
                "itemId": str(item_id),
                "columnValues": col_json,
            },
        )
        updated = data.get("change_multiple_column_values") or {}
        return str(updated.get("id") or item_id)

    async def append_audit_update(self, item_id: str, body_html: str) -> str:
        """Post structured HTML triage summary + transcript to item's Updates thread."""
        if not self.is_live:
            digest = hashlib.sha256(f"{item_id}:{body_html}".encode()).hexdigest()[:10]
            return f"dryrun_upd_{digest}"

        data = await self.execute_graphql(
            APPEND_AUDIT_UPDATE_MUTATION,
            {"itemId": str(item_id), "bodyHtml": body_html},
        )
        upd = data.get("create_update") or {}
        return str(upd["id"])

    async def move_item_to_group(self, item_id: str, group_id: str) -> None:
        """Move item into target SLA or Disqualified group."""
        if not self.is_live:
            return
        await self.execute_graphql(
            MOVE_ITEM_TO_GROUP_MUTATION,
            {"itemId": str(item_id), "groupId": group_id},
        )

    async def delete_item(self, item_id: str) -> None:
        """Delete an item (used exclusively in sandbox integration test teardown)."""
        if not self.is_live:
            return
        await self.execute_graphql(DELETE_ITEM_MUTATION, {"itemId": str(item_id)})

    async def register_status_webhook(self, webhook_url: str) -> str:
        """Register change_status_column_value webhook on COL_LEAD_STATUS."""
        config_json = json.dumps({"columnId": self._settings.col_lead_status})
        data = await self.execute_graphql(
            REGISTER_STATUS_WEBHOOK_MUTATION,
            {
                "boardId": str(self._settings.monday_board_id),
                "url": webhook_url,
                "config": config_json,
            },
        )
        hook = data.get("create_webhook") or {}
        return str(hook["id"])
