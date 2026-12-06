#!/usr/bin/env python3
"""Local Replay CLI simulating WhatsApp (HE/EN), SIP missed calls, duplicates, and traps."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from triage_engine.config import Settings
from triage_engine.main import create_app
from triage_engine.store.sqlite_repo import SQLiteRepository

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "datasets" / "demo_scenarios"


SCENARIO_STEPS: dict[str, list[tuple[str, Path]]] = {
    "vip": [("whatsapp", DEMO_DIR / "01_hebrew_fintech_vip.json")],
    "merge": [("voip", DEMO_DIR / "02_same_lead_missed_call.json")],
    "trap": [("whatsapp", DEMO_DIR / "03_hebrew_pricing_trap.json")],
    "all": [
        ("whatsapp", DEMO_DIR / "01_hebrew_fintech_vip.json"),
        ("whatsapp", DEMO_DIR / "01_hebrew_fintech_vip.json"),  # Exact webhook retry
        ("voip", DEMO_DIR / "02_same_lead_missed_call.json"),  # Cross-channel merge
        ("whatsapp", DEMO_DIR / "03_hebrew_pricing_trap.json"),  # Adversarial + pricing bait
    ],
}


def _print_result(label: str, body: dict[str, Any]) -> None:
    status = body.get("status", "unknown")
    lead_key = body.get("lead_key", "")
    decision = body.get("decision") or {}
    monday = body.get("monday") or {}
    lead_status = decision.get("lead_status", "-")
    intent = decision.get("intent", "-")
    score = decision.get("fit_score", "-")
    flags = ", ".join(decision.get("guardrail_flags") or []) or "-"
    item_id = monday.get("item_id", "-")
    print(
        f"[{label:<28}] status={status:<18} key={lead_key:<22} "
        f"crm_status={lead_status:<20} intent={intent:<16} score={score!s:<4} "
        f"item={item_id:<16} flags=[{flags}]"
    )


async def _run_replay(
    scenario: str,
    custom_file: Path | None,
    channel: str,
    base_url: str | None,
) -> None:
    steps: list[tuple[str, Path]] = (
        [(channel, custom_file)] if custom_file is not None else SCENARIO_STEPS[scenario]
    )

    if base_url:
        async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=20.0) as client:
            for endpoint, file_path in steps:
                payload = json.loads(file_path.read_text(encoding="utf-8"))
                resp = await client.post(f"/api/v1/webhooks/inbound/{endpoint}", json=payload)
                resp.raise_for_status()
                _print_result(f"{endpoint}:{file_path.name}", resp.json())
        return

    # Standalone in-process ASGI execution (zero background daemon required)
    settings = Settings(sqlite_db_path=Path(":memory:"), monday_dry_run=True)
    repo = SQLiteRepository(":memory:")
    await repo.initialize()
    app = create_app(settings=settings, repo=repo)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://local.test") as client:
            for endpoint, file_path in steps:
                payload = json.loads(file_path.read_text(encoding="utf-8"))
                resp = await client.post(f"/api/v1/webhooks/inbound/{endpoint}", json=payload)
                resp.raise_for_status()
                _print_result(f"{endpoint}:{file_path.name}", resp.json())
    finally:
        await repo.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay realistic Israeli/Global B2B inbound events."
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIO_STEPS.keys()),
        default="all",
        help="Built-in scenario sequence to replay (default: all)",
    )
    parser.add_argument("--file", type=Path, default=None, help="Custom JSON payload file to send")
    parser.add_argument(
        "--channel",
        choices=["whatsapp", "voip", "webform"],
        default="whatsapp",
        help="Channel endpoint when using --file",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional live server URL (e.g. http://127.0.0.1:8000). Defaults to in-process ASGI.",
    )
    args = parser.parse_args()
    asyncio.run(_run_replay(args.scenario, args.file, args.channel, args.base_url))


if __name__ == "__main__":
    main()
