"""Shared pytest fixtures for in-memory SQLite WAL and deterministic test settings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from triage_engine.config import Settings
from triage_engine.store.sqlite_repo import SQLiteRepository


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        sqlite_db_path=Path(":memory:"),
        monday_webhook_path_token="test-secret-webhook-token-32bytes",
        monday_api_token="test-monday-token",
        monday_board_id=1234567890,
        monday_group_sla_urgent="grp_urgent",
        monday_group_triage_queue="grp_queue",
        monday_group_disqualified="grp_disqualified",
        monday_dry_run=False,
        triage_llm_mode="deterministic",
    )


@pytest.fixture
async def memory_repo() -> AsyncIterator[SQLiteRepository]:
    repo = SQLiteRepository(":memory:")
    await repo.initialize()
    try:
        yield repo
    finally:
        await repo.close()
