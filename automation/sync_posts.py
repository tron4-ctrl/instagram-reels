#!/usr/bin/env python3
"""Incrementally ingest Instagram photo/video Posts into the TROY library.

Post pipeline:
URL -> shortcode dedup -> yt-dlp metadata (gallery-dl fallback) ->
first-image preview -> shared TROY classifier -> staged update ->
independent validation.

Only the first media item is stored. Carousel users open the original Instagram
post to view the remaining slides. Reel data and Reel ingestion are untouched.
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from automation import sync_reels

DATA = ROOT / "data" / "posts.json"
COVERS = ROOT / "post_covers"
LOG = ROOT / "automation" / "ingestion_log.jsonl"
COOKIE_FILE = Path("/tmp/instagram-cookies.txt")

URL_RE = re.compile(
    r"^https?://(?:www\.)?instagram\.com/p/([A-Za-z0-9_-]+)(?:/)?(?:[?#].*)?$",
    re.I,
)
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_IMAGE_EDGE = 1600
MIN_IMAGE_BYTES = 1000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_shortcode(url: str) -> str | None:
    match = URL_RE.match(str(url).strip())
    return match.group(1) if match else None


def canonical_url(shortcode: str) -> str:
    return f"https://www.instagram.com/p/{shortcode}/"


def load_posts() -> list[dict]:
    if not DATA.exists():
        return []
    value = json.loads(DATA.read_text(encoding="utf-8"))
    if not isinstance(value, list):
        raise RuntimeError("data/posts.json must contain a JSON array")
    return value


def _largest_thumbnail_url(info: dict) -> str | None:
    """Return the largest valid still-image URL from a yt-dlp info dict."""
    candidates = []
    for thumb in info.get("thumbnails") or []:
        if not isinstance(thumb, dict):
            continue
        url = thumb.get("url")
        if not isinstance(url, str) or not url:
            continue
        width = thumb.get("width") or 0
        height = thumb.get("height") or 0
        try:
            area = int(width) * int(height)
        except (TypeError, ValueError):
            area = 0
        candidates.append((area, url))

    direct = info.get("thumbnail")
    if isinstance(direct, str) and direct:
        candidates.append((0, direct))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def yt_dlp_metadata(url: str) -> dict:
    """Extract a Post and its first slide through yt-dlp's Instagram extractor.

    yt-dlp supports Instagram's logged-out public Post query when curl-cffi
    impersonation support is installed. --ignore-no-formats-error retains the
    metadata for photo-only posts. For carousels,
    --playlist-items 1 limits processing to the first slide.
    """
    cookiefile = sync_reels._cookiefile_from_env()
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-no-formats-error",
        "--skip-download",
        "--dump-single-json",
        "--no-warnings",
        "--no-progress",
        "--playlist-items",
        "1",
    ]
    if cookiefile:
        command.extend(["--cookies", cookiefile])
    command.append(url)

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "yt-dlp is not installed. Install automation/requirements.txt first."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Instagram Post metadata request timed out") from exc

    raw_output = (result.stdout or "").strip()
    info = None
    if raw_output:
        try:
            info = json.loads(raw_output)
        except json.JSONDecodeError:
            # Be tolerant of a diagnostic line before yt-dlp's JSON output.
            for line in reversed(raw_output.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    info = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue

    if result.returncode != 0 or not isinstance(info, dict):
        detail = (
            result.stderr or result.stdout or "yt-dlp returned no Post metadata"
        ).strip()
        raise RuntimeError(f"Instagram Post extraction failed: {detail[-1200:]}")

    entries = info.get("entries")
    is_carousel = isinstance(entries, list) and bool(entries)
    first = next(
        (entry for entry in entries or [] if isinstance(entry, dict)),
        None,
    )
    media_info = first or info
    image_url = _largest_thumbnail_url(media_info) or _largest_thumbnail_url(info)
    if not image_url:
        raise RuntimeError(
            "yt-dlp extracted the Post metadata but returned no first-slide thumbnail URL"
        )

    # Normalize yt-dlp's field names into the schema already consumed by TROY.
    item = {
        "description": media_info.get("description") or info.get("description") or "",
        "username": media_info.get("channel") or info.get("channel") or "",
        "fullname": media_info.get("uploader") or info.get("uploader") or "",
        "uploader_id": media_info.get("uploader_id") or info.get("uploader_id") or "",
        "timestamp": media_info.get("timestamp") or info.get("timestamp"),
        "title": info.get("title") or media_info.get("title") or "",
        "_troy_image_url": image_url,
    }
    if is_carousel:
        item["sidecar_shortcode"] = (
            info.get("id") or canonical_shortcode(url) or "carousel"
        )
    elif media_info.get("formats"):
        item["video_url"] = True

    return item


def gallery_dl_metadata(url: str) -> dict:
    """Extract Post metadata and the first media URL using gallery-dl.

    gallery-dl emits a type-2 record for the parent Post and type-3 records
    for individual media items. --range 1-1 limits media output to the first
    slide while retaining the parent Post metadata.
    """
    cookiefile = sync_reels._cookiefile_from_env()
    command = [
        sys.executable,
        "-m",
        "gallery_dl",
        "--dump-json",
        "--range",
        "1-1",
        "--no-colors",
    ]
    if cookiefile:
        command.extend(["--cookies", cookiefile])
    command.append(url)

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gallery-dl is not installed. Install automation/requirements.txt first."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("gallery-dl Instagram Post extraction timed out") from exc

    raw_output = (result.stdout or "").strip()
    if result.returncode != 0:
        detail = (
            result.stderr or raw_output or "gallery-dl returned no Post metadata"
        ).strip()
        raise RuntimeError(f"gallery-dl extraction failed: {detail[-1200:]}")
    if not raw_output:
        raise RuntimeError("gallery-dl returned empty Post metadata")

    try:
        entries = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        detail = (result.stderr or raw_output or "no JSON output").strip()
        raise RuntimeError(
            f"gallery-dl returned invalid JSON: {detail[-1200:]}"
        ) from exc

    if not isinstance(entries, list):
        raise RuntimeError("gallery-dl returned an unexpected JSON structure")

    post_info: dict = {}
    first_media_info: dict | None = None
    first_media_url: str | None = None

    for entry in entries:
        if not isinstance(entry, list) or not entry:
            continue

        # Type 2 contains the main Post metadata.
        if entry[0] == 2 and len(entry) >= 2 and isinstance(entry[1], dict):
            post_info = entry[1]

        # Type 3 contains an individual media item.
        elif entry[0] == 3 and len(entry) >= 3:
            media_info = entry[2] if isinstance(entry[2], dict) else {}
            media_number = media_info.get("num")

            # The command requests only the first item. Keep this guard in case
            # a gallery-dl version or extractor returns additional entries.
            if media_number not in (None, 1, "1"):
                continue

            first_media_info = media_info
            first_media_url = (
                media_info.get("display_url")
                or (entry[1] if isinstance(entry[1], str) else None)
            )
            break

    if not isinstance(first_media_info, dict) or not first_media_url:
        raise RuntimeError(
            "gallery-dl extracted the Post but returned no first-media image URL"
        )

    # Prevent accidentally associating media from a different Post with this URL.
    expected_shortcode = canonical_shortcode(url)
    extracted_shortcode = (
        post_info.get("post_shortcode")
        or first_media_info.get("post_shortcode")
    )
    if (
        expected_shortcode
        and extracted_shortcode
        and str(extracted_shortcode) != expected_shortcode
    ):
        raise RuntimeError(
            "gallery-dl returned media for an unexpected Post shortcode"
        )

    description = (
        post_info.get("description")
        or first_media_info.get("description")
        or ""
    )
    username = (
        post_info.get("username")
        or first_media_info.get("username")
        or ""
    )
    fullname = (
        post_info.get("fullname")
        or first_media_info.get("fullname")
        or ""
    )
    post_date = (
        post_info.get("post_date")
        or post_info.get("date")
        or first_media_info.get("post_date")
        or first_media_info.get("date")
    )

    try:
        media_count = int(
            post_info.get("count") or first_media_info.get("count") or 1
        )
    except (TypeError, ValueError):
        media_count = 1

    is_carousel = (
        media_count > 1
        or bool(post_info.get("sidecar_shortcode"))
        or bool(first_media_info.get("sidecar_shortcode"))
        or bool(post_info.get("sidecar_media_id"))
        or bool(first_media_info.get("sidecar_media_id"))
    )

    extension = str(first_media_info.get("extension") or "").lower()
    is_video = (
        extension in {"mp4", "mov", "m4v", "webm"}
        or bool(first_media_info.get("video_url"))
    )

    item = {
        "description": description,
        "username": username,
        "fullname": fullname,
        "uploader_id": (
            post_info.get("owner_id")
            or first_media_info.get("owner_id")
            or ""
        ),
        "timestamp": post_date,
        "post_date": post_date,
        "title": post_info.get("title") or "",
        "_troy_image_url": first_media_url,
    }

    if is_carousel:
        item["sidecar_shortcode"] = (
            post_info.get("sidecar_shortcode")
            or first_media_info.get("sidecar_shortcode")
            or expected_shortcode
            or "carousel"
        )
        item["sidecar_media_id"] = (
            post_info.get("sidecar_media_id")
            or first_media_info.get("sidecar_media_id")
            or post_info.get("post_id")
            or first_media_info.get("post_id")
        )

    if is_video:
        item["video_url"] = True

    return item


def _is_instagram_media_host(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme == "https" and (
        host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net")
    )


def _cookie_opener():
    jar = http.cookiejar.MozillaCookieJar(str(COOKIE_FILE))
    if COOKIE_FILE.exists():
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except Exception as exc:
            raise RuntimeError(
                "Instagram cookies could not be read as a Netscape cookie file"
            ) from exc
    return build_opener(HTTPCookieProcessor(jar))


def download_first_image(item: dict) -> tuple[bytes, str]:
    image_url = (
        item.get("_troy_image_url")
        or item.get("display_url")
        or item.get("url")
    )
    if not isinstance(image_url, str) or not _is_instagram_media_host(image_url):
        raise RuntimeError("Instagram did not return a trusted HTTPS media URL")

    request = Request(
        image_url,
        headers={
            "User-Agent": USER_AGENT,
            "Referer": "https://www.instagram.com/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    try:
        with _cookie_opener().open(request, timeout=45) as response:
            if not _is_instagram_media_host(response.geturl()):
                raise RuntimeError(
                    "Post preview redirected outside Instagram media domains"
                )
            raw = response.read(MAX_DOWNLOAD_BYTES + 1)
    except Exception as exc:
        raise RuntimeError(f"Post preview image download failed: {exc}") from exc

    if len(raw) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("Post preview image exceeds the 25 MB safety limit")
    if len(raw) < MIN_IMAGE_BYTES:
        raise RuntimeError(f"Post preview image is too small: {len(raw)} bytes")

    try:
        with Image.open(BytesIO(raw)) as image:
            image.verify()
        with Image.open(BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")

            image.thumbnail(
                (MAX_IMAGE_EDGE, MAX_IMAGE_EDGE),
                Image.Resampling.LANCZOS,
            )
            output = BytesIO()
            image.save(
                output,
                format="JPEG",
                quality=90,
                optimize=True,
                progressive=True,
            )
            data = output.getvalue()
    except Exception as exc:
        raise RuntimeError(
            f"Post preview is not a valid decodable image: {exc}"
        ) from exc

    return data, hashlib.sha256(data).hexdigest()


def _post_date(item: dict) -> str | None:
    value = item.get("post_date") or item.get("date") or item.get("timestamp")
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
    if not value:
        return None
    text = str(value).strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return None


def make_record(item: dict, url: str, existing: list[dict]) -> tuple[dict, dict]:
    shortcode = canonical_shortcode(url)
    if not shortcode:
        raise RuntimeError("invalid Instagram Post URL")

    description = str(item.get("description") or item.get("caption") or "")
    # The frontend prefixes this field with @, so prefer the actual handle.
    author = str(
        item.get("username")
        or item.get("author_username")
        or item.get("uploader_id")
        or item.get("fullname")
        or item.get("full_name")
        or item.get("author")
        or ""
    )
    supplied_title = item.get("title") or item.get("post_title") or ""
    title = sync_reels._derive_display_title(supplied_title, description, author)
    if not title or title == "Instagram Reel":
        title = f"Instagram Post {shortcode}"

    is_carousel = bool(item.get("sidecar_shortcode") or item.get("sidecar_media_id"))
    kind = "carousel" if is_carousel else ("video" if item.get("video_url") else "image")

    record = {
        "sc": shortcode,
        "u": canonical_url(shortcode),
        "t": str(title)[:1000],
        "c": "",
        "d": description[:10000],
        "a": author[:300],
        "kind": kind,
        "cov": 0,
        "sha": "",
        "dn": 1,
        "dt": _post_date(item),
        "img": f"{shortcode}.jpg",
        "ingested_at": now(),
    }

    category, score, method = sync_reels.classify(
        record,
        existing + sync_reels.load_json(sync_reels.DATA, []),
    )
    record["c"] = category
    record["cat_score"] = round(score, 4)
    record["cat_method"] = method
    return record, {"category": category, "score": score, "method": method}


def validate(records: list[dict], expected_base: list[dict] | None = None) -> None:
    shortcodes = [record.get("sc") for record in records]
    if len(shortcodes) != len(set(shortcodes)):
        raise RuntimeError("duplicate Post shortcodes detected")

    if expected_base is not None:
        new_by_shortcode = {record.get("sc"): record for record in records}
        for old in expected_base:
            current = new_by_shortcode.get(old.get("sc"))
            if current is None:
                raise RuntimeError(
                    f"regression: existing Post removed: {old.get('sc')}"
                )
            # dn is recalculated when another Post shares the same preview hash.
            for key, old_value in old.items():
                if key == "dn":
                    continue
                if current.get(key) != old_value:
                    raise RuntimeError(
                        f"regression: existing Post changed: {old.get('sc')} ({key})"
                    )

    for record in records:
        shortcode = record.get("sc", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", shortcode):
            raise RuntimeError(f"invalid Post shortcode: {shortcode}")
        if record.get("u") != canonical_url(shortcode):
            raise RuntimeError(f"Post URL mismatch: {shortcode}")
        if not record.get("c"):
            raise RuntimeError(f"missing Post category: {shortcode}")
        if record.get("kind") not in {"image", "carousel", "video"}:
            raise RuntimeError(f"invalid Post kind: {shortcode}")
        if record.get("cov") != 1:
            raise RuntimeError(f"Post preview is not marked available: {shortcode}")
        if record.get("img") != f"{shortcode}.jpg":
            raise RuntimeError(
                f"non-deterministic Post preview filename: {shortcode}"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha", ""))):
            raise RuntimeError(f"invalid Post preview SHA-256: {shortcode}")

        cover_path = COVERS / record["img"]
        if not cover_path.exists():
            raise RuntimeError(f"missing Post preview file: {shortcode}")
        digest = hashlib.sha256(cover_path.read_bytes()).hexdigest()
        if digest != record.get("sha"):
            raise RuntimeError(f"Post preview hash mismatch: {shortcode}")


def _recalculate_duplicate_counts(records: list[dict]) -> Counter:
    counts = Counter(record.get("sha") for record in records if record.get("sha"))
    for record in records:
        record["dn"] = counts.get(record.get("sha"), 1) if record.get("sha") else 1
    return counts


def publish(records: list[dict], base: list[dict]) -> None:
    validate(records, expected_base=base)
    _recalculate_duplicate_counts(records)
    original = DATA.read_bytes() if DATA.exists() else None
    try:
        sync_reels.write_json_atomic(DATA, records)
        validate(records, expected_base=base)
    except Exception:
        if original is None:
            DATA.unlink(missing_ok=True)
        else:
            DATA.write_bytes(original)
        raise


def process(url: str, dry: bool = False) -> dict:
    records = load_posts()
    shortcode = canonical_shortcode(url)
    if not shortcode:
        return {
            "status": "ignored",
            "type": "post",
            "reason": "not a valid Instagram Post URL",
        }

    if any(record.get("sc") == shortcode for record in records):
        return {
            "status": "duplicate",
            "type": "post",
            "shortcode": shortcode,
            "total": len(records),
        }

    canonical = canonical_url(shortcode)

    # Keep yt-dlp as the primary extractor. If extraction or preview download
    # fails, retry the Post with gallery-dl and its first-media metadata.
    try:
        item = yt_dlp_metadata(canonical)
        cover_data, sha = download_first_image(item)
    except Exception as yt_error:
        try:
            item = gallery_dl_metadata(canonical)
            cover_data, sha = download_first_image(item)
        except Exception as gallery_error:
            raise RuntimeError(
                "Both Instagram Post extraction methods failed. "
                f"yt-dlp: {yt_error}; gallery-dl: {gallery_error}"
            ) from gallery_error

    record, category_info = make_record(item, canonical, records)

    if dry:
        return {
            "status": "dry_run",
            "type": "post",
            "shortcode": shortcode,
            "category": record["c"],
            "kind": record["kind"],
            "cover_sha256": sha,
            "would_total": len(records) + 1,
        }

    COVERS.mkdir(parents=True, exist_ok=True)
    cover_path = COVERS / f"{shortcode}.jpg"
    staged_cover = cover_path.with_suffix(".jpg.tmp")
    staged_cover.write_bytes(cover_data)

    if hashlib.sha256(staged_cover.read_bytes()).hexdigest() != sha:
        staged_cover.unlink(missing_ok=True)
        raise RuntimeError("staged Post preview SHA-256 mismatch")

    record["cov"] = 1
    record["sha"] = sha
    record["dn"] = 1

    previous_cover = cover_path.read_bytes() if cover_path.exists() else None
    try:
        staged_cover.replace(cover_path)
        new_records = [record] + records
        publish(new_records, base=records)
        try:
            sync_reels.append_log({
                "status": "added",
                "type": "post",
                "shortcode": shortcode,
                "category": record["c"],
                "category_method": category_info["method"],
                "category_score": category_info["score"],
                "kind": record["kind"],
                "total": len(new_records),
                "cover_sha256": sha,
            })
        except OSError:
            # A logging failure must not undo a successfully validated publish.
            pass
        return {
            "status": "added",
            "type": "post",
            "shortcode": shortcode,
            "category": record["c"],
            "kind": record["kind"],
            "total": len(new_records),
            "cover_sha256": sha,
        }
    except Exception:
        if previous_cover is None:
            cover_path.unlink(missing_ok=True)
        else:
            cover_path.write_bytes(previous_cover)
        raise


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        raise SystemExit("usage: sync_posts.py URL [URL ...]")
    results = []
    for url in argv[1:]:
        try:
            results.append(process(url))
        except Exception as exc:
            sync_reels.append_log({
                "status": "error",
                "type": "post",
                "url": url,
                "reason": str(exc),
            })
            results.append({
                "status": "error",
                "type": "post",
                "url": url,
                "reason": str(exc),
            })
    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv)
