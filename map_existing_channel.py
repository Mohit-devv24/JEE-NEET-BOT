import socket

# Force IPv4 on macOS to eliminate 15-30s IPv6 DNS timeouts
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(*args, **kwargs):
    responses = _orig_getaddrinfo(*args, **kwargs)
    ipv4_res = [r for r in responses if r[0] == socket.AF_INET]
    return ipv4_res if ipv4_res else responses
socket.getaddrinfo = _ipv4_getaddrinfo

import argparse
import asyncio
import base64
import json
import os
import struct
from telethon import TelegramClient
from telethon.sessions import MemorySession

# Neutralize Telethon's internal update loop to prevent unwanted disconnects
async def _dummy_update_loop(self):
    while self.is_connected():
        await asyncio.sleep(60)

TelegramClient._update_loop = _dummy_update_loop

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TG_CACHE_PATH = os.path.join(BASE_DIR, "telegram_file_cache.json")
MANIFEST_PATH = os.path.join(BASE_DIR, "files_manifest.json")
INVENTORY_PATH = os.path.join(BASE_DIR, "channel_inventory.json")
UNMATCHED_REPORT_PATH = os.path.join(BASE_DIR, "unmatched_cache_report.json")

API_ID = 38678516
API_HASH = "68453370d1d55ec8bb7a702e9a511de4"
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_STORAGE_ID = -1004467297667


def decode_bot_file_id_doc_id(file_id: str):
    """Extract the 64-bit Telegram document.id from a Bot API file_id string."""
    s = file_id + "=" * (-len(file_id) % 4)
    raw = base64.urlsafe_b64decode(s)
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == 0:
            out.extend(b"\x00" * raw[i + 1])
            i += 2
        else:
            out.append(raw[i])
            i += 1
    if len(out) >= 24:
        type_id, _dc_id = struct.unpack_from("<ii", out, 0)
        has_ref = bool(type_id & (1 << 25))
        pos = 8
        if has_ref:
            ref_len = out[pos]
            if ref_len == 254:
                ref_len = int.from_bytes(out[pos + 1:pos + 4], "little")
                pos += 4 + ref_len
                pos += (-pos) % 4
            else:
                pos += 1 + ref_len
                pos += (-pos) % 4
        if pos + 16 <= len(out):
            doc_id, _access_hash = struct.unpack_from("<qq", out, pos)
            return doc_id
    return None


async def build_channel_inventory(max_id: int = 1700):
    """Read-only scan of CHANNEL_STORAGE_ID messages using Telethon channels.getMessages."""
    client = TelegramClient(MemorySession(), API_ID, API_HASH)
    await client.start(bot_token=BOT_TOKEN)
    records = []
    empty_streak = 0
    for start in range(1, max_id + 1, 100):
        ids = list(range(start, start + 100))
        msgs = await client.get_messages(CHANNEL_STORAGE_ID, ids=ids)
        non_empty = 0
        for m in msgs:
            if m is None:
                continue
            non_empty += 1
            doc = getattr(m, "document", None)
            if not doc:
                continue
            fname = None
            for a in doc.attributes:
                if hasattr(a, "file_name"):
                    fname = a.file_name
                    break
            records.append({
                "msg_id": m.id,
                "doc_id": doc.id,
                "size": doc.size,
                "file_name": fname,
                "caption": m.text or "",
            })
        if non_empty == 0:
            empty_streak += 1
            if empty_streak >= 2:
                break
        else:
            empty_streak = 0
        print(f"Scanned {start}..{start + 99} (docs so far: {len(records)})", flush=True)
    await client.disconnect()

    with open(INVENTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    return records


def analyze_and_map(records, apply_changes: bool = False):
    with open(TG_CACHE_PATH, "r", encoding="utf-8") as f:
        cache = json.load(f)
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = {item["id"]: item for item in json.load(f)}

    by_doc_id = {}
    by_fname = {}
    for rec in records:
        did = rec["doc_id"]
        if did not in by_doc_id or rec["msg_id"] < by_doc_id[did]["msg_id"]:
            by_doc_id[did] = rec
        if rec["file_name"]:
            by_fname.setdefault(rec["file_name"], []).append(rec)

    existing_int = 0
    matched_doc_id = {}
    matched_unique_fname = {}
    ambiguous = []
    unmatched = []

    for drive_id, val in cache.items():
        if isinstance(val, int):
            existing_int += 1
            continue
        if not isinstance(val, str):
            continue

        m_info = manifest.get(drive_id, {})
        fname = m_info.get("name", "")
        path = m_info.get("path", "")

        did = decode_bot_file_id_doc_id(val)
        if did and did in by_doc_id:
            matched_doc_id[drive_id] = by_doc_id[did]["msg_id"]
            continue

        cands = by_fname.get(fname, [])
        if len(cands) == 1:
            matched_unique_fname[drive_id] = cands[0]["msg_id"]
        elif len(cands) > 1:
            ambiguous.append({
                "drive_id": drive_id,
                "name": fname,
                "path": path,
                "old_file_id": val,
                "candidate_msg_ids": [c["msg_id"] for c in cands],
            })
        else:
            unmatched.append({
                "drive_id": drive_id,
                "name": fname,
                "path": path,
                "old_file_id": val,
            })

    report = {
        "total_cache_entries": len(cache),
        "already_int_msg_id": existing_int,
        "matched_exact_doc_id": len(matched_doc_id),
        "matched_unique_filename": len(matched_unique_fname),
        "ambiguous_count": len(ambiguous),
        "unmatched_count": len(unmatched),
        "ambiguous": ambiguous,
        "unmatched": unmatched,
    }
    with open(UNMATCHED_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    print("\n=== EXISTING CHANNEL MAPPING ANALYSIS ===")
    print(f"Total cache entries:          {len(cache)}")
    print(f"Already int msg_id (kept):    {existing_int}")
    print(f"Matched by exact doc_id:      {len(matched_doc_id)}")
    print(f"Matched by unique filename:   {len(matched_unique_fname)}")
    print(f"Ambiguous (skipped):          {len(ambiguous)}")
    print(f"Unmatched (not in channel):   {len(unmatched)}")
    print(f"Report saved to: {UNMATCHED_REPORT_PATH}")

    if apply_changes:
        updated = 0
        for k, msg_id in {**matched_doc_id, **matched_unique_fname}.items():
            if isinstance(cache.get(k), str):
                cache[k] = msg_id
                updated += 1
        tmp_path = TG_CACHE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
        os.replace(tmp_path, TG_CACHE_PATH)
        print(f"Applied {updated} exact channel message_id mappings to {TG_CACHE_PATH}")


def main():
    parser = argparse.ArgumentParser(description="Map existing storage channel message_ids to telegram_file_cache.json")
    parser.add_argument("--apply", action="store_true", help="Apply exact matches to telegram_file_cache.json")
    parser.add_argument("--cached-inventory", action="store_true", help="Reuse existing channel_inventory.json instead of scanning Telegram")
    parser.add_argument("--max-id", type=int, default=1700, help="Max message ID to scan in channel")
    args = parser.parse_args()

    if args.cached_inventory and os.path.exists(INVENTORY_PATH):
        with open(INVENTORY_PATH, "r", encoding="utf-8") as f:
            records = json.load(f)
        print(f"Loaded {len(records)} document records from {INVENTORY_PATH}")
    else:
        records = asyncio.run(build_channel_inventory(max_id=args.max_id))

    analyze_and_map(records, apply_changes=args.apply)


if __name__ == "__main__":
    main()
