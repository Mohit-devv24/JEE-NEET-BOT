"""Resumable, duplicate-safe cache migration script.

Uses the existing storage channel (-1004467297667) message_id mapping strategy
instead of re-uploading duplicate files.
"""

import argparse
import asyncio
import json
import os

from map_existing_channel import (
    INVENTORY_PATH,
    analyze_and_map,
    build_channel_inventory,
)


def main():
    parser = argparse.ArgumentParser(
        description="Resumable, duplicate-safe channel message_id migration"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply exact matches to telegram_file_cache.json (default is dry-run analysis)",
    )
    parser.add_argument(
        "--refresh-inventory",
        action="store_true",
        help="Re-scan Telegram storage channel instead of reusing channel_inventory.json",
    )
    parser.add_argument("--max-id", type=int, default=1700)
    args = parser.parse_args()

    if not args.refresh_inventory and os.path.exists(INVENTORY_PATH):
        with open(INVENTORY_PATH, "r", encoding="utf-8") as f:
            records = json.load(f)
        print(f"Loaded {len(records)} cached channel records from {INVENTORY_PATH}")
    else:
        records = asyncio.run(build_channel_inventory(max_id=args.max_id))

    analyze_and_map(records, apply_changes=args.apply)


if __name__ == "__main__":
    main()
