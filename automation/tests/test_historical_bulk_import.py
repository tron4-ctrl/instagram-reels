import json
from pathlib import Path

import pytest

from automation import historical_bulk_import as bulk


def _write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_queue_rejects_duplicate_shortcodes(tmp_path):
    queue = tmp_path / "queue.json"
    _write_json(queue, {
        "format": "troy-historical-import-queue-v1",
        "items": [
            {"type": "reel", "sc": "ABC123", "url": "https://www.instagram.com/reel/ABC123/"},
            {"type": "reel", "sc": "ABC123", "url": "https://www.instagram.com/reel/ABC123/"},
        ],
    })
    with pytest.raises(RuntimeError, match="Duplicate queue item"):
        bulk.load_queue(queue)


def test_queue_rejects_url_type_mismatch(tmp_path):
    queue = tmp_path / "queue.json"
    _write_json(queue, {
        "format": "troy-historical-import-queue-v1",
        "items": [
            {"type": "post", "sc": "ABC123", "url": "https://www.instagram.com/reel/ABC123/"},
        ],
    })
    with pytest.raises(RuntimeError, match="URL/type mismatch"):
        bulk.load_queue(queue)


def test_dry_run_skips_already_present_records(tmp_path, monkeypatch):
    queue = tmp_path / "queue.json"
    _write_json(queue, {
        "format": "troy-historical-import-queue-v1",
        "items": [
            {"type": "reel", "sc": "EXIST1", "url": "https://www.instagram.com/reel/EXIST1/"},
            {"type": "post", "sc": "NEWP1", "url": "https://www.instagram.com/p/NEWP1/"},
        ],
    })
    reels_path = tmp_path / "reels.json"
    posts_path = tmp_path / "posts.json"
    _write_json(reels_path, [{"sc": "EXIST1"}])
    _write_json(posts_path, [])
    monkeypatch.setattr(bulk.sync_reels, "DATA", reels_path)
    monkeypatch.setattr(bulk.sync_posts, "DATA", posts_path)

    result = bulk.process_batch(1, 25, True, queue)
    assert result["status_counts"] == {"duplicate": 1, "dry_run": 1}
    assert result["queue_total"] == 2


def test_non_dry_run_routes_reel_and_post_to_existing_processors(tmp_path, monkeypatch):
    queue = tmp_path / "queue.json"
    _write_json(queue, {
        "format": "troy-historical-import-queue-v1",
        "items": [
            {"type": "reel", "sc": "NEWREEL", "url": "https://www.instagram.com/reel/NEWREEL/"},
            {"type": "post", "sc": "NEWPOST", "url": "https://www.instagram.com/p/NEWPOST/"},
        ],
    })
    reels_path = tmp_path / "reels.json"
    posts_path = tmp_path / "posts.json"
    _write_json(reels_path, [])
    _write_json(posts_path, [])
    monkeypatch.setattr(bulk.sync_reels, "DATA", reels_path)
    monkeypatch.setattr(bulk.sync_posts, "DATA", posts_path)
    called = []

    def fake_reel(url):
        called.append(("reel", url))
        return {"status": "added", "shortcode": "NEWREEL"}

    def fake_post(url):
        called.append(("post", url))
        return {"status": "added", "shortcode": "NEWPOST"}

    monkeypatch.setattr(bulk.sync_reels, "process", fake_reel)
    monkeypatch.setattr(bulk.sync_posts, "process", fake_post)
    result = bulk.process_batch(1, 25, False, queue)

    assert called == [
        ("reel", "https://www.instagram.com/reel/NEWREEL/"),
        ("post", "https://www.instagram.com/p/NEWPOST/"),
    ]
    assert result["status_counts"] == {"added": 2}
