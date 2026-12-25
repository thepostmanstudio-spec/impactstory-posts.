"""Telegram-to-Instagram Reel reposting pipeline for @theimpactstory.

Polls Telegram Bot API (`getUpdates`) using TELEGRAM_BOT_TOKEN, strictly accepting
messages only from TELEGRAM_CHAT_ID.

Accepted message formats:
    pagekey | https://instagram.com/reel/... | optional note
    pagekey | https://instagram.com/reel/...
    https://instagram.com/reel/...
    https://instagram.com/reel/... optional note

Pipeline for each valid Reel message:
1. Validate pagekey against the locked page registry (default: `impact` -> @theimpactstory / 30356690913932651).
2. Download the Reel video + metadata via `yt-dlp` (ensuring H.264/AAC MP4 with faststart).
3. Save to `posts/manual/<timestamp>/reel.mp4` + `meta.json` and commit/push to `main` so GitHub Raw serves HTTP 200.
4. Generate a warm @theimpactstory caption via Gemini API (strictly NO "Source:" or "Representative" lines).
5. Publish directly to @theimpactstory via Composio Connect MCP:
   INSTAGRAM_POST_IG_USER_MEDIA (media_type=REELS, share_to_feed=True)
   -> INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH
6. Reply to TELEGRAM_CHAT_ID with the live Instagram Reel permalink (or a clear error message).

Usage:
    python3 -m automation.telegram_ingest --git-push
    python3 -m automation.telegram_ingest --message "impact | https://instagram.com/reel/ABC/ | Heartwarming story" --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from automation.config import (
    IST,
    LOCKED_IG_USER_ID,
    LOCKED_IG_USERNAME,
    POSTS_DIR,
    REPO_BRANCH,
    REPO_ROOT,
    clean_caption,
    raw_github_url,
)
from automation.notify import github_run_url, send_telegram_message
from automation.publish import ComposioPublisher, check_media_urls

MANUAL_DIR = POSTS_DIR / "manual"
STATE_FILE = MANUAL_DIR / "state.json"

MAX_VIDEO_MB = 85.0  # safely below GitHub's 100 MB file cap and Instagram Reels limits
IG_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/(?:(?:[A-Za-z0-9._]+/)?(?:reel|reels|p|tv)|share(?:/reel|/p)?)/([A-Za-z0-9_-]+)/?[^\s|]*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PageTarget:
    key: str
    ig_user_id: str
    ig_username: str
    handle: str


# Hard-locked page registry (only @theimpactstory is permitted)
PAGE_REGISTRY: dict[str, PageTarget] = {
    "impact": PageTarget(
        key="impact",
        ig_user_id=LOCKED_IG_USER_ID,
        ig_username=LOCKED_IG_USERNAME,
        handle=f"@{LOCKED_IG_USERNAME}",
    ),
    "theimpactstory": PageTarget(
        key="impact",
        ig_user_id=LOCKED_IG_USER_ID,
        ig_username=LOCKED_IG_USERNAME,
        handle=f"@{LOCKED_IG_USERNAME}",
    ),
    "@theimpactstory": PageTarget(
        key="impact",
        ig_user_id=LOCKED_IG_USER_ID,
        ig_username=LOCKED_IG_USERNAME,
        handle=f"@{LOCKED_IG_USERNAME}",
    ),
}


@dataclass
class ParsedRequest:
    page_key: str
    url: str
    note: str


class IngestError(RuntimeError):
    """Structured error with a user-friendly stage label for Telegram replies."""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.user_message = message


def normalize_instagram_url(url: str) -> str:
    """Normalize Instagram reel/post URL to a clean canonical form without tracking query noise."""
    raw = url.strip()
    m = IG_URL_RE.search(raw)
    if not m:
        return raw
    raw_match = m.group(0)
    shortcode = m.group(1)
    low = raw_match.lower()
    if "/share/" in low:
        try:
            resp = requests.get(
                raw_match,
                allow_redirects=True,
                timeout=15,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.url and "/share/" not in resp.url.lower():
                m2 = IG_URL_RE.search(resp.url)
                if m2:
                    raw_match = m2.group(0)
                    shortcode = m2.group(1)
                    low = raw_match.lower()
        except Exception:
            return raw_match
        if "/share/" in low:
            return raw_match
    if "/reel/" in low or "/reels/" in low:
        return f"https://www.instagram.com/reel/{shortcode}/"
    if "/tv/" in low:
        return f"https://www.instagram.com/tv/{shortcode}/"
    return f"https://www.instagram.com/p/{shortcode}/"


def parse_telegram_message(text: str) -> ParsedRequest | None:
    """Parse `pagekey | https://instagram.com/reel/... | optional note` or a plain Reel URL.

    Returns None if the message does not contain an Instagram URL.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|")]
        if len(parts) >= 2 and IG_URL_RE.search(parts[1]):
            page_key = parts[0].lower().strip() or "impact"
            url = normalize_instagram_url(parts[1])
            note = " | ".join(p for p in parts[2:] if p).strip()
            return ParsedRequest(page_key=page_key, url=url, note=note)
        # Fallback if URL was placed in the first segment: `https://... | note`
        if IG_URL_RE.search(parts[0]):
            url = normalize_instagram_url(parts[0])
            note = " | ".join(p for p in parts[1:] if p).strip()
            return ParsedRequest(page_key="impact", url=url, note=note)
        return None

    m = IG_URL_RE.search(cleaned)
    if not m:
        return None

    url = normalize_instagram_url(m.group(0))
    # Any extra text outside the URL becomes the optional note
    leftover = (cleaned[: m.start()] + " " + cleaned[m.end() :]).strip()
    leftover = re.sub(r"\s+", " ", leftover).strip(" -:\n\t")
    return ParsedRequest(page_key="impact", url=url, note=leftover)


def resolve_page_target(page_key: str) -> PageTarget:
    key = (page_key or "impact").strip().lower()
    target = PAGE_REGISTRY.get(key)
    if not target:
        supported = ", ".join(sorted({p.key for p in PAGE_REGISTRY.values()}))
        raise IngestError(
            "validation",
            f"Unknown page key '{page_key}'. Supported page key(s): {supported} (@{LOCKED_IG_USERNAME}).",
        )
    return target


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"last_update_id": 0, "processed_update_ids": [], "history": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        data.setdefault("last_update_id", 0)
        data.setdefault("processed_update_ids", [])
        data.setdefault("history", [])
        return data
    except Exception:
        return {"last_update_id": 0, "processed_update_ids": [], "history": []}


def save_state(state: dict[str, Any]) -> None:
    MANUAL_DIR.mkdir(parents=True, exist_ok=True)
    # Keep state compact (last 500 update IDs and last 100 repost records)
    state["processed_update_ids"] = list(state.get("processed_update_ids", []))[-500:]
    state["history"] = list(state.get("history", []))[-100:]
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def poll_telegram_updates(token: str, offset: int = 0) -> list[dict[str, Any]]:
    """Fetch pending updates from Telegram Bot API (`getUpdates`)."""
    params: dict[str, Any] = {
        "timeout": 0,
        "limit": 50,
        "allowed_updates": json.dumps(["message"]),
    }
    if offset > 0:
        params["offset"] = offset
    resp = requests.get(
        f"https://api.telegram.org/bot{token}/getUpdates",
        params=params,
        timeout=25,
    )
    if not resp.ok:
        raise IngestError("telegram_poll", f"Telegram getUpdates HTTP {resp.status_code}: {resp.text[:300]}")
    payload = resp.json()
    if not payload.get("ok"):
        raise IngestError("telegram_poll", f"Telegram getUpdates API error: {payload}")
    return list(payload.get("result") or [])


def acknowledge_telegram_offset(token: str, next_offset: int) -> None:
    """Confirm processed update IDs on Telegram's server so they are not re-delivered."""
    if next_offset <= 0:
        return
    try:
        requests.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"offset": next_offset, "limit": 1, "timeout": 0},
            timeout=15,
        )
    except Exception as exc:
        print(f"[telegram_ingest] Non-fatal offset ack failed: {exc}")


def _probe_video_streams(path: Path) -> dict[str, Any]:
    """Return basic codec/duration metadata via ffprobe (empty dict if ffprobe unavailable)."""
    if not shutil.which("ffprobe"):
        return {}
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return {}
        return json.loads(proc.stdout)
    except Exception:
        return {}


def _ensure_instagram_mp4(src: Path, dst: Path) -> None:
    """Ensure the output MP4 uses H.264 + AAC + faststart and fits within MAX_VIDEO_MB."""
    size_mb = src.stat().st_size / (1024 * 1024)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        if size_mb > MAX_VIDEO_MB:
            raise IngestError(
                "video_check",
                f"Downloaded video is {size_mb:.1f} MB (limit {MAX_VIDEO_MB:.0f} MB) and ffmpeg is unavailable.",
            )
        shutil.copy2(src, dst)
        return

    probe = _probe_video_streams(src)
    streams = probe.get("streams") or []
    vcodec = next((s.get("codec_name", "") for s in streams if s.get("codec_type") == "video"), "")
    acodec = next((s.get("codec_name", "") for s in streams if s.get("codec_type") == "audio"), "")
    needs_transcode = (vcodec not in ("h264", "")) or (acodec not in ("aac", "")) or (size_mb > 48.0)

    if not needs_transcode:
        # Fast remux with moov atom at front for instant Instagram streaming
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(dst),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and dst.exists() and dst.stat().st_size > 10_000:
            return

    # Transcode cleanly to Instagram-compatible H.264 + AAC MP4
    crf = "26" if size_mb > 48.0 else "22"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0 or not dst.exists():
        raise IngestError("video_transcode", f"ffmpeg failed preparing Reel MP4: {res.stderr[-300:]}")

    final_mb = dst.stat().st_size / (1024 * 1024)
    if final_mb > MAX_VIDEO_MB:
        raise IngestError(
            "video_size",
            f"Reel is {final_mb:.1f} MB after compression (exceeds {MAX_VIDEO_MB:.0f} MB repo limit).",
        )


def download_reel_video(url: str, output_mp4: Path) -> dict[str, Any]:
    """Download an Instagram Reel with yt-dlp and return extracted source metadata."""
    ytdlp_bin = shutil.which("yt-dlp")
    if not ytdlp_bin:
        raise IngestError("download", "yt-dlp is not installed in the runner environment.")

    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tg_reel_dl_") as td:
        td_path = Path(td)
        out_tmpl = str(td_path / "reel.%(ext)s")
        cmd = [
            ytdlp_bin,
            "--no-playlist",
            "--no-warnings",
            "--write-info-json",
            "-f",
            "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b[ext=mp4]/bv*+ba/b",
            "--merge-output-format",
            "mp4",
            "--retries",
            "3",
            "-o",
            out_tmpl,
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
            reason = err_lines[-1] if err_lines else f"yt-dlp exited with code {proc.returncode}"
            if "login required" in reason.lower() or "rate-limit" in reason.lower() or "private" in reason.lower():
                reason = f"Instagram blocked download ({reason[:220]}). Make sure the Reel is public."
            raise IngestError("download", f"yt-dlp could not download Reel: {reason[:280]}")

        video_files = [
            p
            for p in td_path.iterdir()
            if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")
        ]
        if not video_files:
            raise IngestError("download", "yt-dlp finished but produced no video file (link may be a photo post, not a Reel).")
        raw_video = max(video_files, key=lambda p: p.stat().st_size)

        meta: dict[str, Any] = {}
        info_files = list(td_path.glob("*.info.json"))
        if info_files:
            try:
                raw_info = json.loads(info_files[0].read_text(encoding="utf-8"))
                meta = {
                    "title": str(raw_info.get("title") or "").strip(),
                    "description": str(raw_info.get("description") or "").strip(),
                    "uploader": str(raw_info.get("uploader") or raw_info.get("channel") or "").strip(),
                    "uploader_id": str(raw_info.get("uploader_id") or "").strip(),
                    "duration": raw_info.get("duration"),
                    "timestamp": raw_info.get("timestamp"),
                }
            except Exception:
                meta = {}

        _ensure_instagram_mp4(raw_video, output_mp4)
        return meta


def generate_warm_caption(
    *,
    note: str,
    video_meta: dict[str, Any],
    source_url: str,
    target: PageTarget,
) -> tuple[str, str]:
    """Generate a warm @theimpactstory Reel caption via Gemini API.

    Returns (caption, model_used). Strictly strips any Source/Representative lines.
    """
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    title = str(video_meta.get("title") or "").strip()
    description = str(video_meta.get("description") or "").strip()[:1200]
    uploader = str(video_meta.get("uploader") or "").strip()

    system_instruction = f"""You are the editorial voice of {target.handle} (The Impact Story) — India's warm, inspiring, celebratory social impact and good-news Instagram page.

WRITE ONE INSTAGRAM REEL CAPTION FOLLOWING THESE STRICT RULES:
1. TONE: Warm, human, uplifting, celebratory (The Better India style). Zero politics, zero negativity, zero clickbait hype.
2. STRUCTURE:
   - Line 1: Scroll-stopping warm hook with ONE tasteful emoji.
   - Body: 2 to 4 short, heartfelt lines capturing the story and why it matters. Use the owner's note as the primary angle if provided.
   - CTA: One short warm engagement prompt (e.g., "Share this with someone who needs a smile today 💛" or "Save this for a reminder of the good around us ✨").
   - Hashtags: 6 to 8 relevant hashtags on the last line, always starting with #TheImpactStory #CSRIndia.
3. FORBIDDEN LINES (CRITICAL OWNER RULE):
   - NEVER write "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", "Representative photo", or "Representative footage" anywhere in the caption.
   - NEVER paste raw URLs into the caption.
   - Do NOT invent fake statistics, names, or places that aren't in the context.
4. OUTPUT ONLY THE FINAL CAPTION TEXT (no markdown fences, no preamble, no quotes). Keep under 1,600 characters."""

    context_parts: list[str] = []
    if note:
        context_parts.append(f"OWNER NOTE / ANGLE: {note}")
    if title:
        context_parts.append(f"ORIGINAL REEL TITLE: {title}")
    if uploader:
        context_parts.append(f"ORIGINAL CREATOR NAME (for context only): {uploader}")
    if description:
        context_parts.append(f"ORIGINAL REEL DESCRIPTION:\n{description}")
    if not context_parts:
        context_parts.append(
            f"No text metadata was available for this Reel ({source_url}). "
            "Write a short, genuine, warm, uplifting Indian human-interest / everyday kindness Reel caption without inventing specific names or fake numbers."
        )

    user_prompt = (
        "Craft a fresh, original, warm Instagram Reel caption for @theimpactstory based on the context below. "
        "Rewrite completely in our own voice — never copy sentences verbatim.\n\n"
        + "\n\n".join(context_parts)
    )

    if api_key:
        from google import genai

        primary_model = (os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
        models_to_try = list(
            dict.fromkeys([primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
        )
        client = genai.Client(api_key=api_key)
        for chosen_model in models_to_try:
            try:
                interaction = client.interactions.create(
                    model=chosen_model,
                    system_instruction=system_instruction,
                    input=user_prompt,
                )
                raw_text = (interaction.output_text or "").strip()
                if raw_text:
                    # Strip accidental code fences or surrounding quotes
                    raw_text = re.sub(r"^```[a-zA-Z]*\n?", "", raw_text)
                    raw_text = re.sub(r"\n?```$", "", raw_text).strip().strip('"').strip()
                    cleaned = clean_caption(raw_text)
                    if cleaned:
                        return cleaned[:2100], chosen_model
            except Exception as exc:
                print(f"[telegram_ingest] Gemini model {chosen_model} failed ({type(exc).__name__}: {exc})")

    # Resilient fallback if Gemini is temporarily unreachable
    lead = note or title or "Moments like this remind us how much quiet kindness exists around us every day."
    fallback = clean_caption(
        f"✨ {lead}\n\n"
        "Stories of real people stepping up with warmth and heart deserve to travel far.\n\n"
        "Share this with someone who could use a little good news today 💛\n\n"
        "#TheImpactStory #CSRIndia #GoodNewsIndia #SocialImpact #KindnessMatters #IndiaInspires #PositiveIndia"
    )
    return fallback[:2100], "fallback"


def _run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=check,
    )


def git_commit_and_push(paths: list[Path], commit_message: str) -> None:
    """Stage specific files, commit if changed, pull --rebase, and push to REPO_BRANCH."""
    rel_paths = [str(p.relative_to(REPO_ROOT)) for p in paths if p.exists()]
    if not rel_paths:
        return

    try:
        _run_git(["add", *rel_paths])
        diff = _run_git(["diff", "--cached", "--quiet"], check=False)
        if diff.returncode == 0:
            return
        _run_git(["commit", "-m", commit_message])
        _run_git(["pull", "--rebase", "origin", REPO_BRANCH])
        _run_git(["push", "origin", REPO_BRANCH])
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()[-300:]
        raise IngestError("git_push", f"Failed to commit/push media to GitHub: {detail}") from exc


def wait_for_public_url(url: str, timeout_s: int = 60) -> None:
    """Wait until raw.githubusercontent.com serves HTTP 200/206 for the pushed Reel."""
    deadline = time.time() + timeout_s
    last_missing: list[str] = []
    while time.time() < deadline:
        missing = check_media_urls([url])
        if not missing:
            return
        last_missing = missing
        time.sleep(3)
    raise IngestError(
        "media_hosting",
        f"Committed reel.mp4 is not yet reachable at raw GitHub URL after {timeout_s}s: {', '.join(last_missing)}",
    )


def make_timestamp_folder() -> tuple[str, Path]:
    """Create a unique IST timestamp folder under posts/manual/<timestamp>/."""
    base = dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    candidate = MANUAL_DIR / base
    idx = 2
    while candidate.exists():
        candidate = MANUAL_DIR / f"{base}_{idx}"
        idx += 1
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate.name, candidate


def process_reel_request(
    req: ParsedRequest,
    *,
    dry_run: bool = False,
    git_push: bool = False,
    source_update_id: int | None = None,
) -> dict[str, Any]:
    """Run the full download -> commit -> caption -> publish pipeline for one Reel request."""
    target = resolve_page_target(req.page_key)
    ts_name, out_dir = make_timestamp_folder()
    reel_path = out_dir / "reel.mp4"
    meta_path = out_dir / "meta.json"
    rel_reel = f"posts/manual/{ts_name}/reel.mp4"
    video_url = raw_github_url(rel_reel)

    record: dict[str, Any] = {
        "timestamp": ts_name,
        "received_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "update_id": source_update_id,
        "page_key": target.key,
        "target_handle": target.handle,
        "target_ig_user_id": target.ig_user_id,
        "source_url": req.url,
        "note": req.note,
        "local_path": rel_reel,
        "raw_video_url": video_url,
        "status": "downloading",
    }

    # 1. Download via yt-dlp
    video_meta = download_reel_video(req.url, reel_path)
    record["source_meta"] = video_meta
    record["size_mb"] = round(reel_path.stat().st_size / (1024 * 1024), 2)

    # 2. Generate warm Gemini caption (no Source/Representative lines)
    caption, model_used = generate_warm_caption(
        note=req.note,
        video_meta=video_meta,
        source_url=req.url,
        target=target,
    )
    record["caption"] = caption
    record["caption_model"] = model_used
    record["status"] = "downloaded"
    meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if dry_run:
        record["status"] = "dry_run"
        meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return record

    # 3. Commit & push reel.mp4 so Meta / Composio can fetch it via raw.githubusercontent.com
    if git_push:
        git_commit_and_push(
            [reel_path, meta_path],
            f"Add manual Telegram reel {ts_name} ({target.key})",
        )
        wait_for_public_url(video_url, timeout_s=60)
    else:
        missing = check_media_urls([video_url])
        if missing:
            raise IngestError(
                "media_hosting",
                f"reel.mp4 was saved locally ({rel_reel}) but --git-push was not set so {video_url} is not live yet.",
            )

    # 4. Publish directly to @theimpactstory (30356690913932651) via Composio Connect MCP
    consumer_key = os.getenv("COMPOSIO_CONSUMER_KEY", "").strip()
    if not consumer_key:
        raise IngestError("publish", "Missing COMPOSIO_CONSUMER_KEY secret — cannot publish to Instagram.")

    try:
        publisher = ComposioPublisher(consumer_key)
        publisher.verify_ig_page_lock()
        media_id, permalink = publisher.publish_instagram(
            {
                "type": "reel",
                "media": [video_url],
                "caption": caption,
                "share_to_feed": True,
            }
        )
    except Exception as exc:
        record["status"] = "publish_failed"
        record["error"] = str(exc)
        meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        raise IngestError("instagram_publish", f"Composio/Instagram publish failed: {exc}") from exc

    record["status"] = "published"
    record["ig_media_id"] = media_id
    record["permalink"] = permalink or f"https://www.instagram.com/{target.ig_username}/"
    record["published_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
    meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


def _format_success_reply(record: dict[str, Any], *, dry_run: bool = False) -> str:
    caption_preview = str(record.get("caption") or "").strip()
    if len(caption_preview) > 500:
        caption_preview = caption_preview[:497] + "..."
    if dry_run:
        return (
            f"🧪 [DRY-RUN] Reel downloaded & captioned for {record['target_handle']}\n\n"
            f"File: {record['local_path']} ({record.get('size_mb', '?')} MB)\n"
            f"Model: {record.get('caption_model', 'gemini')}\n\n"
            f"Caption preview:\n{caption_preview}"
        )
    return (
        f"✅ Reel published to {record['target_handle']}!\n\n"
        f"Live link: {record.get('permalink')}\n"
        f"Archived: {record['local_path']} ({record.get('size_mb', '?')} MB)\n\n"
        f"Caption:\n{caption_preview}"
    )


def _format_error_reply(source_text: str, err: Exception) -> str:
    stage = getattr(err, "stage", "ingest")
    msg = getattr(err, "user_message", str(err))
    lines = [
        f"❌ Could not repost Reel to @{LOCKED_IG_USERNAME}",
        "",
        f"Stage: {stage}",
        f"Error: {msg}",
    ]
    if source_text:
        lines.append(f"Input: {source_text[:180]}")
    run_url = github_run_url()
    if run_url:
        lines.append(f"Logs: {run_url}")
    return "\n".join(lines)


def handle_single_message(
    text: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None = None,
) -> dict[str, Any] | None:
    """Handle one authorized Telegram message and send the reply."""
    stripped = (text or "").strip()
    if not stripped:
        return None

    low = stripped.lower()
    if low in ("/start", "/help", "/status", "/ping"):
        send_telegram_message(
            f"👋 @{LOCKED_IG_USERNAME} Telegram Reel Repost Bot is active!\n\n"
            "Send either:\n"
            "• impact | https://instagram.com/reel/... | optional note\n"
            "• https://instagram.com/reel/...\n\n"
            "I will download the Reel, archive it to posts/manual/, craft a warm Gemini caption, "
            f"publish it to @{LOCKED_IG_USERNAME}, and reply with the live link.",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return None

    req = parse_telegram_message(stripped)
    if req is None:
        # Only reply with a hint if it looks like an attempted command/repost
        if "|" in stripped or "instagram.com" in low or "instagr.am" in low or stripped.startswith("/"):
            send_telegram_message(
                "⚠️ Couldn't find a valid Instagram Reel URL in that message.\n\n"
                "Accepted formats:\n"
                "• impact | https://instagram.com/reel/... | optional note\n"
                "• https://instagram.com/reel/...",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
        return None

    try:
        record = process_reel_request(
            req,
            dry_run=dry_run,
            git_push=git_push,
            source_update_id=update_id,
        )
        send_telegram_message(
            _format_success_reply(record, dry_run=dry_run),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return record
    except Exception as exc:
        print(f"[telegram_ingest] Error processing message ({stripped[:120]}): {exc}")
        send_telegram_message(
            _format_error_reply(stripped, exc),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": req.url,
            "page_key": req.page_key,
            "status": "error",
            "error": str(exc),
        }


def run_polling(*, dry_run: bool = False, git_push: bool = False, max_items: int = 5) -> int:
    """Poll Telegram getUpdates, process authorized Reel messages, and persist state."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        raise IngestError(
            "config",
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID environment variable.",
        )

    state = load_state()
    last_uid = int(state.get("last_update_id") or 0)
    processed_set = set(int(x) for x in state.get("processed_update_ids", []))

    updates = poll_telegram_updates(token, offset=last_uid + 1 if last_uid > 0 else 0)
    if not updates:
        print("No new Telegram updates.")
        return 0

    max_uid = last_uid
    processed_count = 0
    state_changed = False

    for upd in updates:
        uid = int(upd.get("update_id") or 0)
        if uid in processed_set:
            if uid > max_uid:
                max_uid = uid
            continue

        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        msg_id = msg.get("message_id")
        text = str(msg.get("text") or msg.get("caption") or "").strip()

        # STRICT SECURITY CHECK: only accept messages from TELEGRAM_CHAT_ID
        if chat_id != allowed_chat_id:
            print(f"[telegram_ingest] Ignored update {uid} from unauthorized chat_id={chat_id!r}")
            processed_set.add(uid)
            if uid > max_uid:
                max_uid = uid
            state_changed = True
            continue

        if processed_count >= max_items:
            print(f"[telegram_ingest] Reached max_items={max_items} for this run; deferring remaining updates.")
            break

        record = handle_single_message(
            text,
            chat_id=allowed_chat_id,
            token=token,
            reply_to_message_id=int(msg_id) if msg_id is not None else None,
            dry_run=dry_run,
            git_push=git_push,
            update_id=uid,
        )
        processed_set.add(uid)
        if uid > max_uid:
            max_uid = uid
        state_changed = True
        if record is not None:
            processed_count += 1
            state.setdefault("history", []).append(
                {
                    "timestamp": record.get("timestamp"),
                    "update_id": uid,
                    "source_url": record.get("source_url"),
                    "status": record.get("status"),
                    "permalink": record.get("permalink"),
                    "error": record.get("error"),
                }
            )

    if state_changed or max_uid > last_uid:
        state["last_update_id"] = max_uid
        state["processed_update_ids"] = sorted(processed_set)
        if not dry_run:
            save_state(state)
            acknowledge_telegram_offset(token, max_uid + 1)
            if git_push:
                # Commit updated state.json and any published meta.json updates
                paths_to_commit = [STATE_FILE]
                for meta in MANUAL_DIR.glob("*/meta.json"):
                    paths_to_commit.append(meta)
                git_commit_and_push(paths_to_commit, f"Update Telegram repost state (offset {max_uid})")

    print(f"Processed {processed_count} Telegram Reel request(s) (max_update_id={max_uid}).")
    return processed_count


def has_pending_updates() -> bool:
    """Read-only check for unseen authorized Telegram updates (never advances offset)."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        return False
    state = load_state()
    last_uid = int(state.get("last_update_id") or 0)
    processed_set = set(int(x) for x in state.get("processed_update_ids", []))
    try:
        updates = poll_telegram_updates(token, offset=last_uid + 1 if last_uid > 0 else 0)
    except Exception as exc:
        print(f"[telegram_ingest] --check-pending poll failed: {exc}")
        return False
    for upd in updates:
        uid = int(upd.get("update_id") or 0)
        if uid in processed_set:
            continue
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        if chat_id == allowed_chat_id:
            return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll Telegram Bot API and repost Instagram Reels to @theimpactstory")
    parser.add_argument(
        "--message",
        default="",
        help="Optional direct message to process instead of polling getUpdates (e.g. 'impact | https://... | note')",
    )
    parser.add_argument("--dry-run", action="store_true", help="Download & caption without pushing or publishing to Instagram")
    parser.add_argument("--git-push", action="store_true", help="Commit and push posts/manual/<ts>/reel.mp4 before publishing")
    parser.add_argument("--max-items", type=int, default=5, help="Max reels to process per run")
    parser.add_argument(
        "--check-pending",
        action="store_true",
        help="Read-only check: print PENDING or NONE without consuming Telegram updates",
    )
    args = parser.parse_args()

    if args.check_pending:
        print("PENDING" if has_pending_updates() else "NONE")
        return

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if args.message.strip():
        record = handle_single_message(
            args.message.strip(),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=None,
            dry_run=args.dry_run,
            git_push=args.git_push,
        )
        if args.git_push and not args.dry_run and MANUAL_DIR.exists():
            paths = list(MANUAL_DIR.glob("*/meta.json"))
            if STATE_FILE.exists():
                paths.append(STATE_FILE)
            git_commit_and_push(paths, "Update manual Telegram repost metadata")
        if record and record.get("status") == "error":
            raise SystemExit(1)
        return

    run_polling(dry_run=args.dry_run, git_push=args.git_push, max_items=args.max_items)


if __name__ == "__main__":
    main()
