#!/usr/bin/env python3
"""Inspect or bootstrap groups & columns on a live monday.com Developer Sandbox board."""

from __future__ import annotations

import argparse
import asyncio
import sys

from triage_engine.config import get_settings
from triage_engine.monday.client import MondayClient
from triage_engine.monday.schema import (
    REQUIRED_COLUMNS,
    REQUIRED_GROUPS,
    build_status_column_labels,
    find_missing_status_labels,
)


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
    existing_cols = {c["title"]: c for c in board.get("columns", [])}
    status_label_map = build_status_column_labels()

    env_lines: list[str] = [f"MONDAY_BOARD_ID={board['id']}"]
    label_warnings: list[str] = []

    for env_key, grp_title in REQUIRED_GROUPS:
        grp_id = existing_groups.get(grp_title)
        if grp_id is None and provision_missing:
            created = await client.create_group(grp_title)
            grp_id = str(created["id"])
        env_lines.append(f"{env_key}={grp_id or 'MISSING_RUN_WITH_PROVISION_FLAG'}")

    for env_key, col_title, col_type in REQUIRED_COLUMNS:
        col_obj = existing_cols.get(col_title)
        col_id = str(col_obj["id"]) if col_obj else None
        if col_id is None and provision_missing:
            if col_type == "status" and env_key in status_label_map:
                created = await client.create_status_column(col_title, status_label_map[env_key])
            else:
                created = await client.create_column(col_title, col_type)
            col_id = str(created["id"])
        elif col_obj is not None and col_type == "status" and env_key in status_label_map:
            missing = find_missing_status_labels(
                col_obj.get("settings_str"),
                status_label_map[env_key],
            )
            if missing:
                label_warnings.append(
                    f"Column '{col_title}' (id={col_id}) is missing status labels: {missing}"
                )
        env_lines.append(f"{env_key}={col_id or 'MISSING_RUN_WITH_PROVISION_FLAG'}")

    print("# --- Paste into .env ---")
    for line in env_lines:
        print(line)

    if label_warnings:
        print(
            "\n# --- Warnings (required when create_labels_if_missing=false) ---", file=sys.stderr
        )
        for warning in label_warnings:
            print(f"WARNING: {warning}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect or provision monday.com sandbox board.")
    parser.add_argument(
        "--provision",
        action="store_true",
        help="Automatically create missing groups and columns (with status labels) via GraphQL v2.",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.provision))


if __name__ == "__main__":
    main()
