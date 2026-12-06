#!/usr/bin/env python3
"""Register monday.com change_status_column_value webhook pointing to local HTTPS tunnel."""

from __future__ import annotations

import argparse
import asyncio
import sys

from triage_engine.config import get_settings
from triage_engine.monday.client import MondayClient


async def _register(public_base_url: str) -> None:
    settings = get_settings()
    if not settings.is_monday_live():
        print(
            "ERROR: Configure MONDAY_API_TOKEN in .env before registering webhooks.",
            file=sys.stderr,
        )
        sys.exit(1)

    base = public_base_url.rstrip("/")
    if not base.startswith("https://"):
        print(
            "ERROR: monday.com requires an https:// public URL (Tailscale Funnel / Cloudflare / ngrok).",
            file=sys.stderr,
        )
        sys.exit(1)

    target_url = f"{base}/api/v1/webhooks/monday/{settings.monday_webhook_path_token}"
    client = MondayClient(settings)
    webhook_id = await client.register_status_webhook(target_url)
    print(
        f"Registered monday.com status webhook id={webhook_id} -> {base}/api/v1/webhooks/monday/<REDACTED>"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Register bi-directional HITL webhook on monday.com."
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Public HTTPS tunnel base URL (e.g. https://myhost.tailnet.ts.net)",
    )
    args = parser.parse_args()
    asyncio.run(_register(args.base_url))


if __name__ == "__main__":
    main()
