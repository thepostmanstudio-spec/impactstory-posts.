"""Audit, queue, and safely upload @theimpactstory Reels to YouTube Shorts via dedicated OAuth.

Strictly uses YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, and YOUTUBE_REFRESH_TOKEN via
automation.publish.publish_youtube_direct (locked to @theimpactstory channel UCp-V4j8HiY2Tos6LEvotAgw).

Never bulk-uploads automatically:
  python3 -m automation.youtube_backfill --scan
  python3 -m automation.youtube_backfill --upload --date 2027-01-01 --max-uploads 1
  python3 -m automation.youtube_backfill --upload --next --max-uploads 1 --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from automation.config import (
    IST,
    LOCKED_YT_CHANNEL_ID,
    LOCKED_YT_HANDLE,
    POSTS_DIR,
    REPO_ROOT,
    raw_github_url,
)
from automation.publish import (
    format_youtube_short_metadata,
    publish_youtube_direct,
)

QUEUE_FILE = REPO_ROOT / "youtube_backfill_queue.json"
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PLACEHOLDER_YT_IDS = frozenset({"", "skipped", "retry_after_quota_reset"})


def _extract_metadata_for_mp4(date_dir: Path, mp4_path: Path) -> dict[str, Any]:
    """Gather caption, title, city, state, segment, and existing YT ID from publish.json / batch.json."""
    date_str = date_dir.name
    rel_path = mp4_path.relative_to(REPO_ROOT).as_posix()
    stem = mp4_path.stem  # e.g. 'reel', 'p2_reel', 'p4_reel_music'
    item_id = stem.split("_")[0] if stem.startswith("p") else "reel"

    caption = ""
    yt_title = ""
    city = ""
    state = ""
    segment = ""
    existing_yt_id = ""
    existing_yt_url = ""

    pub_file = date_dir / "publish.json"
    if pub_file.is_file():
        try:
            pub_doc = json.loads(pub_file.read_text(encoding="utf-8"))
            for it in pub_doc.get("items") or []:
                if not isinstance(it, dict):
                    continue
                if it.get("type") == "reel" or any(rel_path in str(u) for u in (it.get("media") or [])):
                    caption = str(it.get("caption") or caption)
                    yt_title = str(it.get("yt_title") or yt_title)
                    city = str(it.get("city") or city)
                    state = str(it.get("state") or state)
                    segment = str(it.get("segment") or it.get("category") or segment)
                    pid = str((it.get("post_ids") or {}).get("youtube") or "").strip()
                    plink = str((it.get("permalinks") or {}).get("youtube") or "").strip()
                    if pid and pid not in _PLACEHOLDER_YT_IDS:
                        existing_yt_id = pid
                        existing_yt_url = plink or f"https://www.youtube.com/shorts/{pid}"
                    break
        except Exception:
            pass

    batch_file = date_dir / "batch.json"
    if batch_file.is_file():
        try:
            bdoc = json.loads(batch_file.read_text(encoding="utf-8"))
            if item_id == "reel":
                rt = bdoc.get("reel_today") if isinstance(bdoc.get("reel_today"), dict) else {}
                if not caption:
                    caption = str(rt.get("caption") or rt.get("script") or "")
                if not yt_title:
                    hook = rt.get("hook") or rt.get("topic") or rt.get("headline") or ""
                    if isinstance(hook, list):
                        hook = " ".join(str(x) for x in hook)
                    yt_title = str(hook).strip()
                city = city or str(rt.get("city") or "")
                state = state or str(rt.get("state") or "")
                segment = segment or str(rt.get("segment") or rt.get("pillar") or "")
            else:
                for p in bdoc.get("posts") or []:
                    if isinstance(p, dict) and str(p.get("id")) == item_id:
                        caption = caption or str(p.get("reel_caption") or p.get("caption") or "")
                        yt_title = yt_title or str(p.get("headline") or "").replace("*", "")
                        segment = segment or str(p.get("pillar") or p.get("tag") or "")
                        break
        except Exception:
            pass

    if not caption:
        caption = f"Real people. Real impact. Real India. Watch this story from {date_str}. #TheImpactStory #CSRIndia"

    synthetic_item = {
        "id": item_id,
        "type": "reel",
        "caption": caption,
        "yt_title": yt_title,
        "city": city,
        "state": state,
        "segment": segment,
    }
    formatted_title, formatted_desc, formatted_tags = format_youtube_short_metadata(synthetic_item)

    return {
        "queue_id": f"{date_str}:{mp4_path.stem}",
        "intended_date": date_str,
        "item_id": item_id,
        "file_path": rel_path,
        "raw_url": raw_github_url(rel_path),
        "size_mb": round(mp4_path.stat().st_size / (1024 * 1024), 2),
        "title": formatted_title,
        "description": formatted_desc,
        "tags": formatted_tags,
        "caption": caption,
        "city": city,
        "state": state,
        "segment": segment,
        "status": "uploaded" if existing_yt_id else "pending",
        "youtube_video_id": existing_yt_id,
        "youtube_url": existing_yt_url,
        "uploaded_at": "",
    }


def _select_reels_in_date_dir(date_dir: Path) -> list[Path]:
    """Return canonical reel MP4(s) in a posts/YYYY-MM-DD/ folder without duplicating silent vs music variants."""
    if (date_dir / "reel.mp4").is_file():
        return [date_dir / "reel.mp4"]
    found: list[Path] = []
    for prefix in ("p2_reel", "p4_reel"):
        music_p = date_dir / f"{prefix}_music.mp4"
        plain_p = date_dir / f"{prefix}.mp4"
        if music_p.is_file():
            found.append(music_p)
        elif plain_p.is_file():
            found.append(plain_p)
    return found


def scan_and_update_queue(queue_path: Path = QUEUE_FILE) -> dict[str, Any]:
    """Scan all posts/YYYY-MM-DD/ folders and merge into youtube_backfill_queue.json preserving uploaded state."""
    existing_by_key: dict[str, dict[str, Any]] = {}
    if queue_path.is_file():
        try:
            old_doc = json.loads(queue_path.read_text(encoding="utf-8"))
            for row in old_doc.get("reels") or []:
                if isinstance(row, dict) and row.get("file_path"):
                    existing_by_key[str(row["file_path"])] = row
        except Exception:
            pass

    reels: list[dict[str, Any]] = []
    if POSTS_DIR.is_dir():
        for entry in sorted(POSTS_DIR.iterdir()):
            if not entry.is_dir() or not _DATE_DIR_RE.match(entry.name):
                continue
            for mp4 in _select_reels_in_date_dir(entry):
                meta = _extract_metadata_for_mp4(entry, mp4)
                prev = existing_by_key.get(meta["file_path"])
                if prev and prev.get("status") == "uploaded" and prev.get("youtube_video_id"):
                    meta["status"] = "uploaded"
                    meta["youtube_video_id"] = str(prev["youtube_video_id"])
                    meta["youtube_url"] = str(
                        prev.get("youtube_url") or f"https://www.youtube.com/shorts/{prev['youtube_video_id']}"
                    )
                    meta["uploaded_at"] = str(prev.get("uploaded_at") or "")
                reels.append(meta)

    pending_count = sum(1 for r in reels if r["status"] == "pending")
    uploaded_count = sum(1 for r in reels if r["status"] == "uploaded")

    doc = {
        "schema_version": "1.0.0",
        "brand": "@theimpactstory",
        "youtube_channel_id": LOCKED_YT_CHANNEL_ID,
        "youtube_handle": LOCKED_YT_HANDLE,
        "policy": "Manual/explicit batch backfill only — never bulk-upload automatically.",
        "updated_at_ist": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "summary": {
            "total": len(reels),
            "pending": pending_count,
            "uploaded": uploaded_count,
        },
        "reels": reels,
    }
    queue_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


def _sync_publish_json(date_str: str, video_id: str, youtube_url: str) -> None:
    """Record the uploaded YouTube video ID in posts/<date>/publish.json so hourly_publish.yml won't double-upload."""
    pub_file = POSTS_DIR / date_str / "publish.json"
    if not pub_file.is_file():
        return
    try:
        doc = json.loads(pub_file.read_text(encoding="utf-8"))
        changed = False
        for it in doc.get("items") or []:
            if isinstance(it, dict) and it.get("type") == "reel":
                post_ids = dict(it.get("post_ids") or {})
                permalinks = dict(it.get("permalinks") or {})
                post_ids["youtube"] = video_id
                permalinks["youtube"] = youtube_url
                it["post_ids"] = post_ids
                it["permalinks"] = permalinks
                if isinstance(it.get("last_error"), dict):
                    it["last_error"].pop("youtube", None)
                    if not it["last_error"]:
                        it.pop("last_error", None)
                changed = True
                break
        if changed:
            pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[youtube_backfill] Synced YouTube ID {video_id} into {pub_file.relative_to(REPO_ROOT)}", flush=True)
    except Exception as exc:
        print(f"[youtube_backfill] Warning: could not sync {pub_file}: {exc}", flush=True)


def upload_from_queue(
    *,
    target_date: str | None = None,
    max_uploads: int = 1,
    dry_run: bool = False,
    queue_path: Path = QUEUE_FILE,
) -> int:
    """Upload at most `max_uploads` pending reels (strictly matching `target_date` if given)."""
    doc = scan_and_update_queue(queue_path)
    reels: list[dict[str, Any]] = doc.get("reels") or []

    candidates = [r for r in reels if r.get("status") == "pending"]
    if target_date:
        candidates = [r for r in candidates if r.get("intended_date") == target_date]
        if not candidates:
            already = [r for r in reels if r.get("intended_date") == target_date and r.get("status") == "uploaded"]
            if already:
                print(
                    f"[youtube_backfill] Date {target_date} is ALREADY uploaded: "
                    f"{already[0].get('youtube_url')} — nothing to do."
                )
                return 0
            raise RuntimeError(f"No pending reel found in {queue_path.name} for date={target_date!r}.")

    to_process = candidates[: max(1, int(max_uploads))]
    if not to_process:
        print("[youtube_backfill] No pending reels to upload.")
        return 0

    cid = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
    csec = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
    rtok = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not dry_run and not (cid and csec and rtok):
        raise RuntimeError(
            "Missing dedicated YouTube OAuth secrets: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN."
        )

    uploaded_now = 0
    for row in to_process:
        local_mp4 = REPO_ROOT / row["file_path"]
        if not local_mp4.is_file():
            raise FileNotFoundError(f"Missing reel file on disk: {local_mp4}")

        item = {
            "id": row["item_id"],
            "type": "reel",
            "media": [row["raw_url"]],
            "local_video_path": str(local_mp4),
            "caption": row["caption"],
            "yt_title": row["title"],
            "yt_tags": row.get("tags") or [],
            "city": row.get("city") or "",
            "state": row.get("state") or "",
            "segment": row.get("segment") or "",
        }
        if dry_run:
            print(
                f"[DRY-RUN] Would upload {row['queue_id']} ({row['file_path']}, {row['size_mb']} MB)\n"
                f"          title={row['title']!r} ({len(row['title'])}/100 chars)"
            )
            uploaded_now += 1
            continue

        print(f"[youtube_backfill] Uploading {row['queue_id']} ({row['file_path']}, {row['size_mb']} MB) via dedicated YouTube OAuth...", flush=True)
        vid, yt_url = publish_youtube_direct(
            item,
            client_id=cid,
            client_secret=csec,
            refresh_token=rtok,
        )
        row["status"] = "uploaded"
        row["youtube_video_id"] = vid
        row["youtube_url"] = yt_url
        row["uploaded_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
        uploaded_now += 1
        print(f"[youtube_backfill] SUCCESS {row['queue_id']} -> {yt_url} (video_id={vid})", flush=True)
        _sync_publish_json(row["intended_date"], vid, yt_url)

    if not dry_run and uploaded_now > 0:
        doc["updated_at_ist"] = dt.datetime.now(IST).isoformat(timespec="seconds")
        doc["summary"] = {
            "total": len(reels),
            "pending": sum(1 for r in reels if r.get("status") == "pending"),
            "uploaded": sum(1 for r in reels if r.get("status") == "uploaded"),
        }
        queue_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return uploaded_now


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit and upload pending @theimpactstory Reels to YouTube Shorts.")
    parser.add_argument("--scan", action="store_true", help="Scan posts/ and refresh youtube_backfill_queue.json")
    parser.add_argument("--upload", action="store_true", help="Upload pending reel(s) using dedicated YouTube OAuth")
    parser.add_argument("--date", help="Upload ONLY the pending reel for this exact YYYY-MM-DD date")
    parser.add_argument("--max-uploads", type=int, default=1, help="Maximum reels to upload in this run (default: 1)")
    parser.add_argument("--dry-run", action="store_true", help="Validate queue and show what would upload without calling YouTube")
    args = parser.parse_args()

    if args.scan or not args.upload:
        doc = scan_and_update_queue()
        s = doc["summary"]
        print(f"[youtube_backfill] Queue updated: total={s['total']} pending={s['pending']} uploaded={s['uploaded']}")
        for r in doc["reels"]:
            mark = "UPLOADED" if r["status"] == "uploaded" else "PENDING "
            extra = f" -> {r['youtube_url']}" if r.get("youtube_url") else ""
            print(f"  [{mark}] {r['intended_date']} | {r['file_path']} ({r['size_mb']} MB) | {r['title']}{extra}")

    if args.upload:
        upload_from_queue(
            target_date=(args.date or "").strip() or None,
            max_uploads=args.max_uploads,
            dry_run=args.dry_run,
        )


if __name__ == "__main__":
    main()
