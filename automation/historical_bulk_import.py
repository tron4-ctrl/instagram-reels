#!/usr/bin/env python3
"""Safely process a numbered batch from the TROY historical-import queue.

Every item is handed to the existing Reel or Post processor. The processors
remain the source of truth for extraction, covers, classification, validation,
and shortcode-level duplicate protection.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from automation import sync_posts, sync_reels  # noqa: E402

QUEUE = ROOT / ".github" / "imports" / "historical_import_queue.json"
SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def load_queue(path: Path = QUEUE) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("format") != "troy-historical-import-queue-v1":
        raise RuntimeError("Unsupported or malformed historical import queue")
    items = payload.get("items")
    if not isinstance(items, list):
        raise RuntimeError("Historical import queue must contain an items array")

    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise RuntimeError(f"Queue item {index} is not an object")
        item_type = item.get("type")
        shortcode = item.get("sc")
        url = item.get("url")
        if item_type not in {"reel", "post"}:
            raise RuntimeError(f"Queue item {index} has invalid type: {item_type!r}")
        if not isinstance(shortcode, str) or not SHORTCODE_RE.fullmatch(shortcode):
            raise RuntimeError(f"Queue item {index} has invalid shortcode")
        prefix = "reel" if item_type == "reel" else "p"
        expected = f"https://www.instagram.com/{prefix}/{shortcode}/"
        if url != expected:
            raise RuntimeError(f"Queue URL/type mismatch for {shortcode}: {url!r}")
        key = (item_type, shortcode)
        if key in seen:
            raise RuntimeError(f"Duplicate queue item: {item_type}/{shortcode}")
        seen.add(key)
    return items


def _shortcodes(path: Path) -> set[str]:
    if not path.exists():
        return set()
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise RuntimeError(f"Expected a JSON array in {path}")
    result = set()
    for record in records:
        if isinstance(record, dict) and isinstance(record.get("sc"), str):
            result.add(record["sc"])
    return result


def process_batch(
    batch_number: int,
    batch_size: int = 25,
    dry_run: bool = False,
    queue_path: Path = QUEUE,
) -> dict:
    if batch_number < 1:
        raise ValueError("batch_number must be at least 1")
    if not 1 <= batch_size <= 50:
        raise ValueError("batch_size must be between 1 and 50")

    items = load_queue(queue_path)
    total_batches = (len(items) + batch_size - 1) // batch_size
    if batch_number > total_batches:
        raise ValueError(
            f"batch_number {batch_number} is out of range; queue has {total_batches} batches"
        )

    start = (batch_number - 1) * batch_size
    selected = items[start : start + batch_size]
    results: list[dict] = []

    for item in selected:
        item_type = item["type"]
        shortcode = item["sc"]
        url = item["url"]
        data_path = sync_reels.DATA if item_type == "reel" else sync_posts.DATA

        # Re-read the current library before each item. The existing processors
        # repeat the same shortcode guard internally, before contacting Instagram.
        if shortcode in _shortcodes(data_path):
            result = {
                "status": "duplicate",
                "type": item_type,
                "shortcode": shortcode,
                "reason": "already present in the current library",
            }
        elif dry_run:
            result = {
                "status": "dry_run",
                "type": item_type,
                "shortcode": shortcode,
                "url": url,
            }
        else:
            try:
                result = (
                    sync_reels.process(url)
                    if item_type == "reel"
                    else sync_posts.process(url)
                )
                result.setdefault("type", item_type)
            except Exception as exc:  # Continue the batch; failed items can be retried.
                result = {
                    "status": "error",
                    "type": item_type,
                    "shortcode": shortcode,
                    "url": url,
                    "reason": str(exc),
                }
                try:
                    sync_reels.append_log(result)
                except OSError:
                    pass
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)

    counts: dict[str, int] = {}
    for result in results:
        status = str(result.get("status", "unknown"))
        counts[status] = counts.get(status, 0) + 1

    summary = {
        "batch_number": batch_number,
        "batch_size": batch_size,
        "total_batches": total_batches,
        "queue_total": len(items),
        "queue_range_1based": [start + 1, start + len(selected)],
        "dry_run": dry_run,
        "status_counts": counts,
        "results": results,
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-number", type=int, required=True)
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--queue", type=Path, default=QUEUE)
    args = parser.parse_args()
    try:
        summary = process_batch(
            batch_number=args.batch_number,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            queue_path=args.queue,
        )
    except Exception as exc:
        raise SystemExit(str(exc)) from exc
    print("\nBATCH SUMMARY")
    print(json.dumps({k: v for k, v in summary.items() if k != "results"}, indent=2))
    if summary["status_counts"].get("error"):
        print("Some items failed. Successful items remain committed if validation and push succeed; rerun this same batch to retry failures.")


if __name__ == "__main__":
    main()
