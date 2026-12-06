#!/usr/bin/env python3
"""Inspect or bootstrap groups & columns on a live monday.com Developer Sandbox board."""

from __future__ import annotations

import argparse
import asyncio
import sys

from triage_engine.config import get_settings
from triage_engine.monday.client import MondayClient

REQUIRED_GROUPS = [
    ("MONDAY_GROUP_SLA_URGENT", "Action Required (SLA < 5m)"),
    ("MONDAY_GROUP_TRIAGE_QUEUE", "New / AI Triage Queue"),
    ("MONDAY_GROUP_DISQUALIFIED", "Disqualified / Guardrail Hold"),
]

REQUIRED_COLUMNS: list[tuple[str, str, str]] = [
    ("COL_LEAD_KEY", "Lead Key", "text"),
    ("COL_LEAD_STATUS", "Lead Status", "status"),
    ("COL_CHANNEL", "Channel", "status"),
    ("COL_LANGUAGE", "Language", "status"),
    ("COL_URGENCY", "Urgency", "status"),
    ("COL_FIT_SCORE", "Fit Score", "numbers"),
    ("COL_PHONE", "Phone", "phone"),
    ("COL_EMAIL", "Email", "email"),
    ("COL_INTENT", "Intent", "status"),
    ("COL_NEXT_ACTION", "Next Best Action", "long_text"),
    ("COL_GUARDRAILS", "Guardrail Flags", "text"),
    ("COL_LAST_EVENT_ID", "Last Event ID", "text"),
]


async def _run(provision_missing: bool) -> None:
    settings = get_settings()
    if not settings.is_monday_live():
        print(
            "ERROR: Set a valid MONDAY_API_TOKEN and MONDAY_DRY_RUN=false in .env first.",
            file=sys.stderr,
        )
        sys.exit(1)

    client = MondayClient(settings)
    board = await client.get_board_schema()
    print(f"Connected to monday.com Board: {board['name']} (id={board['id']})\n")

    existing_groups = {g["title"]: g["id"] for g in board.get("groups", [])}
    existing_cols = {c["title"]: c["id"] for c in board.get("columns", [])}

    env_lines: list[str] = [f"MONDAY_BOARD_ID={board['id']}"]

    for env_key, grp_title in REQUIRED_GROUPS:
        grp_id = existing_groups.get(grp_title)
        if grp_id is None and provision_missing:
            created = await client.create_group(grp_title)
            grp_id = str(created["id"])
        env_lines.append(f"{env_key}={grp_id or 'MISSING_RUN_WITH_PROVISION_FLAG'}")

    for env_key, col_title, col_type in REQUIRED_COLUMNS:
        col_id = existing_cols.get(col_title)
        if col_id is None and provision_missing:
            created = await client.create_column(col_title, col_type)
            col_id = str(created["id"])
        env_lines.append(f"{env_key}={col_id or 'MISSING_RUN_WITH_PROVISION_FLAG'}")

    print("# --- Paste into .env ---")
    for line in env_lines:
        print(line)


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect or provision monday.com sandbox board.")
    parser.add_argument(
        "--provision",
        action="store_true",
        help="Automatically create missing groups and columns via GraphQL v2.",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.provision))


if __name__ == "__main__":
    main()
