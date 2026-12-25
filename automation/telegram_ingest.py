"""Interactive Telegram remote controller & Reel reposting pipeline for @theimpactstory.

Polls Telegram Bot API (`getUpdates`) using TELEGRAM_BOT_TOKEN, strictly accepting
messages only from TELEGRAM_CHAT_ID.

Supported interactive commands & message formats:
    impact | https://instagram.com/reel/... | optional note
    https://instagram.com/reel/...
    /post <topic>            — generate a branded post draft (image + full caption) for review (NO auto-publish)
    /caption <url_or_topic>  — generate & reply with ONLY the full ready-to-post caption (no publishing)
    /hold [item]             — hold today's scheduled publish.json items (all unpublished or specific item)
    /resume [item]           — resume held items in today's publish.json back to planned
    /status [YYYY-MM-DD]     — show today's scheduled slots (09:00, 19:00, 20:00) & statuses
    /help                    — list all supported commands clearly

Usage:
    python3 -m automation.telegram_ingest --git-push
    python3 -m automation.telegram_ingest --message "impact | https://instagram.com/reel/ABC/ | Heartwarming story" --dry-run
    python3 -m automation.telegram_ingest --message "/status"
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
    blob_github_url,
    clean_caption,
    get_series_for_date,
    raw_github_url,
)
from automation.notify import (
    TELEGRAM_MAX_VIDEO_BYTES,
    edit_telegram_message,
    github_run_url,
    send_telegram_message,
    send_telegram_message_returning_id,
    send_telegram_photo,
    send_telegram_video,
    update_or_send_telegram_message,
)
from automation.publish import ComposioPublisher, check_media_urls

MANUAL_DIR = POSTS_DIR / "manual"
STATE_FILE = MANUAL_DIR / "state.json"

MAX_VIDEO_MB = 85.0  # safely below GitHub's 100 MB file cap and Instagram Reels limits
DEFAULT_SCHEDULE_SLOTS = ("09:00", "19:00", "20:00")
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


def fetch_instagram_metadata(url: str) -> dict[str, Any]:
    """Fetch Instagram Reel/post metadata via yt-dlp without downloading the video."""
    ytdlp_bin = shutil.which("yt-dlp")
    if not ytdlp_bin:
        raise IngestError("metadata_fetch", "yt-dlp is not installed in the runner environment.")

    cmd = [
        ytdlp_bin,
        "--no-playlist",
        "--no-warnings",
        "--skip-download",
        "--dump-single-json",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
        reason = err_lines[-1] if err_lines else f"yt-dlp exited with code {proc.returncode}"
        if "login required" in reason.lower() or "rate-limit" in reason.lower() or "private" in reason.lower():
            reason = f"Instagram blocked metadata fetch ({reason[:220]}). Make sure the post/Reel is public."
        raise IngestError("metadata_fetch", f"yt-dlp could not read Instagram URL: {reason[:280]}")

    try:
        raw_info = json.loads(proc.stdout)
    except Exception as exc:
        raise IngestError("metadata_fetch", f"Could not parse metadata JSON from yt-dlp: {exc}") from exc

    return {
        "title": str(raw_info.get("title") or "").strip(),
        "description": str(raw_info.get("description") or "").strip(),
        "uploader": str(raw_info.get("uploader") or raw_info.get("channel") or "").strip(),
        "uploader_id": str(raw_info.get("uploader_id") or "").strip(),
        "duration": raw_info.get("duration"),
        "timestamp": raw_info.get("timestamp"),
    }


def _strip_code_fences(raw_text: str) -> str:
    text = (raw_text or "").strip()
    text = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", text)
    text = re.sub(r"\n?```$", "", text)
    return text.strip()


def _call_gemini_text(system_instruction: str, user_prompt: str) -> tuple[str | None, str]:
    """Call Gemini Interactions API with automatic model fallback. Returns (text_or_none, model_used)."""
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return None, "fallback"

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
                return raw_text, chosen_model
        except Exception as exc:
            print(f"[telegram_ingest] Gemini model {chosen_model} failed ({type(exc).__name__}: {exc})")
    return None, "fallback"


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

    raw_text, chosen_model = _call_gemini_text(system_instruction, user_prompt)
    if raw_text:
        cleaned = clean_caption(_strip_code_fences(raw_text).strip('"').strip())
        if cleaned:
            return cleaned[:2100], chosen_model

    # Resilient fallback if Gemini is temporarily unreachable
    lead = note or title or "Moments like this remind us how much quiet kindness exists around us every day."
    fallback = clean_caption(
        f"✨ {lead}\n\n"
        "Stories of real people stepping up with warmth and heart deserve to travel far.\n\n"
        "Share this with someone who could use a little good news today 💛\n\n"
        "#TheImpactStory #CSRIndia #GoodNewsIndia #SocialImpact #KindnessMatters #IndiaInspires #PositiveIndia"
    )
    return fallback[:2100], "fallback"


def generate_topic_caption(topic: str, target: PageTarget) -> tuple[str, str]:
    """Generate a ready-to-post @theimpactstory caption for a given topic (no publishing)."""
    clean_topic = (topic or "").strip()
    system_instruction = f"""You are the editorial voice of {target.handle} (The Impact Story) — India's warm, inspiring, celebratory CSR & social impact Instagram page.

WRITE ONE READY-TO-POST INSTAGRAM CAPTION FOLLOWING THESE STRICT RULES:
1. TONE: Warm, human, uplifting, celebratory (The Better India style). Zero politics, zero negativity, zero clickbait hype.
2. STRUCTURE:
   - Line 1: Scroll-stopping warm hook with ONE tasteful emoji.
   - Body: 2 to 4 short, heartfelt paragraphs/lines capturing the topic's human impact and why it matters for India.
   - CTA: One short warm Save/Share or question engagement prompt.
   - Hashtags: 6 to 8 relevant hashtags on the last line, always starting with #TheImpactStory #CSRIndia.
3. FORBIDDEN LINES (CRITICAL OWNER RULE):
   - NEVER write "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", "Representative photo", or "Representative footage".
   - NEVER paste raw URLs into the caption.
   - Do NOT invent fake statistics, fake quotes, or unverified numbers.
4. OUTPUT ONLY THE FINAL READY-TO-POST CAPTION TEXT (no markdown fences, no preamble, no quotes)."""

    user_prompt = (
        f"Write a fresh, complete, ready-to-post Instagram caption for {target.handle} on this topic:\n\n"
        f"TOPIC: {clean_topic}"
    )

    raw_text, chosen_model = _call_gemini_text(system_instruction, user_prompt)
    if raw_text:
        cleaned = clean_caption(_strip_code_fences(raw_text).strip('"').strip())
        if cleaned:
            return cleaned[:2100], chosen_model

    fallback = clean_caption(
        f"✨ {clean_topic}\n\n"
        "When purpose meets action on the ground, communities across India grow stronger together.\n\n"
        "Save this 🔖 and share it with someone who loves seeing real social impact in India 💛\n\n"
        "#TheImpactStory #CSRIndia #GoodNewsIndia #SocialImpact #PositiveIndia #IndiaInspires #CommunityImpact"
    )
    return fallback[:2100], "fallback"


def generate_post_draft_content(topic: str, style: Any, target: PageTarget) -> tuple[dict[str, Any], str]:
    """Generate structured copy (tag, headline, body, photo queries, full caption) for `/post <topic>`."""
    clean_topic = (topic or "").strip()
    system_instruction = f"""You are the senior editorial producer for {target.handle} (The Impact Story) — India's warm, visual CSR & Social Impact page.

Return ONLY valid JSON (no markdown fences, no extra commentary) with these exact keys:
{{
  "tag": "SHORT UPPERCASE TAG PILL (2-3 words, e.g. {style.tag_default})",
  "headline": "<= 14 words human-first headline. Wrap ONE key phrase in *asterisks* for accent highlight.",
  "body": "<= 40 words warm, factual, celebratory summary for the visual card.",
  "photo_queries": ["3 concise Indian documentary photo search queries matching the topic"],
  "caption": "Complete ready-to-post Instagram caption: 1-line hook with one emoji, 2-4 heartfelt lines, warm Save/Share CTA, and 6-8 hashtags starting with #TheImpactStory #CSRIndia."
}}

STRICT RULES:
- Warm, uplifting, non-political tone (The Better India style).
- Do NOT invent fake statistics, names, or places.
- NEVER include "Source:", "Sources:", "Photo:", "Credit:", or "Representative photo" anywhere in body or caption."""

    user_prompt = (
        f"Create a fresh Instagram Feed Post draft for {target.handle} (series style: {style.name}) on this topic:\n\n"
        f"TOPIC: {clean_topic}"
    )

    raw_text, chosen_model = _call_gemini_text(system_instruction, user_prompt)
    parsed: dict[str, Any] | None = None
    if raw_text:
        candidate = _strip_code_fences(raw_text)
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(candidate[start : end + 1])
                if isinstance(obj, dict):
                    parsed = obj
            except Exception as exc:
                print(f"[telegram_ingest] Could not parse /post JSON from {chosen_model}: {exc}")

    if parsed:
        tag = str(parsed.get("tag") or style.tag_default).strip().upper()[:28] or style.tag_default
        headline = str(parsed.get("headline") or clean_topic).strip()
        body = str(parsed.get("body") or "").strip()
        raw_queries = parsed.get("photo_queries")
        photo_queries = (
            [str(q).strip() for q in raw_queries if str(q).strip()][:5]
            if isinstance(raw_queries, list)
            else []
        )
        caption = clean_caption(str(parsed.get("caption") or "").strip())
        if not caption:
            caption, _ = generate_topic_caption(clean_topic, target)
        if not body:
            body = f"Celebrating meaningful change around {clean_topic} and the people powering it across India."
        if not photo_queries:
            photo_queries = [f"{clean_topic} India", "India community impact", "India nature sunrise"]
        return (
            {
                "tag": tag,
                "headline": headline,
                "body": body,
                "photo_queries": photo_queries,
                "caption": caption[:2100],
            },
            chosen_model,
        )

    caption, cap_model = generate_topic_caption(clean_topic, target)
    words = clean_topic.split()
    hl = " ".join(words[:12]) if words else "Stories of *Real Impact* Across India"
    if "*" not in hl and len(words) >= 3:
        hl = f"{' '.join(words[:2])} *{' '.join(words[2:min(5, len(words))])}* {' '.join(words[5:12])}".strip()
    return (
        {
            "tag": style.tag_default,
            "headline": hl,
            "body": f"Spotlight on {clean_topic} — celebrating purposeful action and community-first impact across India.",
            "photo_queries": [f"{clean_topic} India", "India community smiling", "India village sunrise"],
            "caption": caption,
        },
        cap_model,
    )


def create_post_draft(
    topic: str,
    *,
    dry_run: bool = False,
    git_push: bool = False,
    source_update_id: int | None = None,
) -> dict[str, Any]:
    """Generate a branded 1080x1440 post draft (image + full caption) for Telegram review.

    NEVER publishes to Instagram or Facebook.
    """
    target = resolve_page_target("impact")
    today_ist = dt.datetime.now(IST).date()
    style = get_series_for_date(today_ist)

    # 1. Generate copy + full caption
    draft_copy, model_used = generate_post_draft_content(topic, style, target)

    ts_name, out_dir = make_timestamp_folder()
    image_path = out_dir / "post_draft.png"
    meta_path = out_dir / "meta.json"
    rel_image = f"posts/manual/{ts_name}/post_draft.png"
    github_url = blob_github_url(rel_image)

    # 2. Fetch real documentary photo (Pexels if key present -> Wikimedia Commons)
    try:
        from automation.media_fetcher import PexelsClient, WikimediaCommonsClient
    except Exception as exc:
        raise IngestError("photo_fetch", f"Missing media fetcher dependencies: {exc}") from exc

    with tempfile.TemporaryDirectory(prefix="tg_post_draft_") as td:
        scratch = Path(td)
        photo_media = None
        queries = list(draft_copy.get("photo_queries") or []) or [f"{topic} India", "India community"]

        pexels = PexelsClient()
        if pexels.api_key:
            try:
                photo_media = pexels.fetch_photo(queries, scratch)
            except Exception as exc:
                print(f"[telegram_ingest] Pexels photo fetch fallback ({exc})")

        if photo_media is None:
            wikimedia = WikimediaCommonsClient()
            try:
                photo_media = wikimedia.fetch_photo(queries, scratch)
            except Exception as exc:
                raise IngestError("photo_fetch", f"Could not fetch a real documentary photo: {exc}") from exc

        # 3. Render branded 1080x1440 feed post image
        try:
            from automation.post_renderer import render_photo_post

            render_photo_post(
                photo_path=photo_media.path,
                headline=draft_copy["headline"],
                body=draft_copy["body"],
                source_line="",
                style=style,
                out_path=image_path,
                tag=draft_copy["tag"],
            )
        except Exception as exc:
            raise IngestError("image_render", f"Failed to render branded post draft image: {exc}") from exc

    record: dict[str, Any] = {
        "type": "post_draft",
        "timestamp": ts_name,
        "received_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "update_id": source_update_id,
        "page_key": target.key,
        "target_handle": target.handle,
        "topic": topic,
        "series": style.name,
        "tag": draft_copy["tag"],
        "headline": draft_copy["headline"],
        "body": draft_copy["body"],
        "caption": draft_copy["caption"],
        "caption_model": model_used,
        "photo_source": photo_media.source_label,
        "local_path": rel_image,
        "github_blob_url": github_url,
        "raw_image_url": raw_github_url(rel_image),
        "status": "draft",
        "published": False,
    }
    meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if git_push and not dry_run:
        git_commit_and_push(
            [image_path, meta_path],
            f"Add Telegram post draft {ts_name}",
        )

    return record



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
    github_url = blob_github_url(rel_reel)

    record: dict[str, Any] = {
        "type": "reel",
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
        "github_blob_url": github_url,
        "status": "downloading",
    }

    # 1. Download via yt-dlp
    video_meta = download_reel_video(req.url, reel_path)
    record["source_meta"] = video_meta
    record["size_bytes"] = reel_path.stat().st_size
    record["size_mb"] = round(record["size_bytes"] / (1024 * 1024), 2)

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
    """Format the Reel completion reply with the FULL caption (never truncated) and GitHub blob link."""
    full_caption = str(record.get("caption") or "").strip()
    github_link = str(record.get("github_blob_url") or blob_github_url(record["local_path"]))
    size_mb = record.get("size_mb", "?")

    if dry_run:
        extra_note = ""
        size_bytes = int(record.get("size_bytes") or 0)
        if size_bytes >= TELEGRAM_MAX_VIDEO_BYTES:
            extra_note = "\nVideo preview: skipped (file is >= 50 MB Telegram upload limit — use GitHub link above)."
        return (
            f"🧪 [DRY-RUN] Reel downloaded & captioned for {record['target_handle']}\n\n"
            f"GitHub: {github_link}\n"
            f"File: {record['local_path']} ({size_mb} MB)\n"
            f"Model: {record.get('caption_model', 'gemini')}"
            f"{extra_note}\n\n"
            f"Caption:\n{full_caption}"
        )
    return (
        f"✅ Reel published to {record['target_handle']}!\n\n"
        f"Live link: {record.get('permalink')}\n"
        f"GitHub: {github_link}\n"
        f"File: {record['local_path']} ({size_mb} MB)\n"
        f"Model: {record.get('caption_model', 'gemini')}\n\n"
        f"Caption:\n{full_caption}"
    )


def _format_post_draft_reply(record: dict[str, Any]) -> str:
    """Format the `/post <topic>` draft review reply with FULL caption (never truncated)."""
    full_caption = str(record.get("caption") or "").strip()
    github_link = str(record.get("github_blob_url") or blob_github_url(record["local_path"]))
    return (
        f"📝 Post Draft Ready for Review ({record['target_handle']} — NOT published)\n\n"
        f"Topic: {record.get('topic', '')}\n"
        f"Series: {record.get('series', '')} ({record.get('tag', '')})\n"
        f"GitHub: {github_link}\n"
        f"Model: {record.get('caption_model', 'gemini')}\n\n"
        f"Caption:\n{full_caption}"
    )


def _format_error_reply(source_text: str, err: Exception, *, action_label: str | None = None) -> str:
    stage = getattr(err, "stage", "ingest")
    msg = getattr(err, "user_message", str(err))
    heading = action_label or f"Could not repost Reel to @{LOCKED_IG_USERNAME}"
    lines = [
        f"❌ {heading}",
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


def _format_help_reply() -> str:
    return (
        f"🤖 @{LOCKED_IG_USERNAME} Interactive Remote Controller\n\n"
        "Supported commands:\n"
        "• impact | <reel_url> | <optional_note>\n"
        "  or plain <reel_url>\n"
        "  Download Reel, write full Gemini caption, publish to @theimpactstory, and reply with live IG URL + full caption.\n\n"
        "• /post <topic>\n"
        "  Generate a fresh branded post draft (image + full caption) and send here for review (does NOT auto-publish).\n\n"
        "• /caption <url_or_topic>\n"
        "  Generate and reply with ONLY the full ready-to-post caption (no publishing).\n\n"
        "• /hold [item]\n"
        "  Put today's scheduled publish.json items on hold (default: all unpublished; optional: p1, reel, story).\n\n"
        "• /resume [item]\n"
        "  Resume held items in today's publish.json back to planned (default: all unpublished; optional: p1, reel, story).\n\n"
        "• /status\n"
        "  Show today's scheduled slots (09:00, 19:00, 20:00) and their current status (planned / published / held / failed).\n\n"
        "• /help\n"
        "  List all supported commands."
    )


def parse_command(text: str) -> tuple[str, str] | None:
    """Parse a leading Telegram slash command into (normalized_command, arg_text)."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    m = re.match(r"^(/[^\s@]+)(?:@[^\s]+)?(?:\s+(.*))?$", stripped, re.DOTALL)
    if not m:
        return None
    cmd = m.group(1).lower().strip()
    arg = (m.group(2) or "").strip()
    return cmd, arg


def _normalize_slot_status(item: dict[str, Any]) -> str:
    """Normalize a publish.json item's status into planned / published / held / failed."""
    raw = str(item.get("status") or "planned").strip().lower()
    if raw == "published":
        return "published"
    if raw in ("hold", "held"):
        return "held"
    if raw == "failed" or item.get("last_error"):
        return "failed"
    return "planned"


def _status_icon(status: str) -> str:
    return {
        "published": "✅",
        "planned": "🗓️",
        "held": "⏸️",
        "failed": "❌",
    }.get(status, "•")


def _parse_date_and_item_arg(arg: str) -> tuple[dt.date, str]:
    """Parse optional `[YYYY-MM-DD]` and `[item_id|slot|all]` arguments (defaults to today IST + 'all')."""
    target_date = dt.datetime.now(IST).date()
    target_item = "all"
    tokens = [t.strip() for t in (arg or "").split() if t.strip()]
    for tok in tokens:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            try:
                target_date = dt.date.fromisoformat(tok)
                continue
            except ValueError as exc:
                raise IngestError("validation", f"Invalid date '{tok}'. Use YYYY-MM-DD.") from exc
        target_item = tok.lower()
    return target_date, target_item


def _build_schedule_status_report(target_date: dt.date) -> str:
    """Build a Telegram-friendly status report for today's scheduled slots (09:00, 19:00, 20:00)."""
    now_ist = dt.datetime.now(IST)
    date_str = target_date.isoformat()
    pub_file = POSTS_DIR / date_str / "publish.json"

    header = f"📅 @{LOCKED_IG_USERNAME} Schedule Status — {date_str} ({now_ist.strftime('%H:%M IST')})"
    if not pub_file.exists():
        slot_lines = [f"• {slot} IST — not scheduled (no publish.json)" for slot in DEFAULT_SCHEDULE_SLOTS]
        return f"{header}\n\n" + "\n".join(slot_lines) + f"\n\nMissing file: posts/{date_str}/publish.json"

    try:
        doc = json.loads(pub_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise IngestError("schedule_read", f"Could not parse posts/{date_str}/publish.json: {exc}") from exc

    items = list(doc.get("items") or [])
    by_slot: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        slot = str(item.get("slot") or "").strip() or "?"
        by_slot.setdefault(slot, []).append(item)

    ordered_slots = list(DEFAULT_SCHEDULE_SLOTS)
    for slot in by_slot:
        if slot not in ordered_slots:
            ordered_slots.append(slot)

    lines: list[str] = [header, ""]
    for slot in ordered_slots:
        matched = by_slot.get(slot)
        if not matched:
            lines.append(f"• {slot} IST — not scheduled")
            continue
        for item in matched:
            norm_status = _normalize_slot_status(item)
            icon = _status_icon(norm_status)
            item_id = item.get("id", "?")
            itype = item.get("type", "post")
            entry = f"{icon} {slot} IST · {item_id} ({itype}) — {norm_status}"
            permalinks = item.get("permalinks") or {}
            ig_link = permalinks.get("instagram")
            if norm_status == "published" and ig_link:
                entry += f"\n   IG: {ig_link}"
            elif norm_status == "held" and item.get("hold_reason"):
                entry += f" ({item['hold_reason']})"
            elif norm_status == "failed" and item.get("last_error"):
                err_txt = (
                    json.dumps(item["last_error"], ensure_ascii=False)
                    if isinstance(item["last_error"], dict)
                    else str(item["last_error"])
                )
                entry += f"\n   Error: {err_txt[:220]}"
            lines.append(entry)

    return "\n".join(lines)


def _toggle_schedule_hold(
    action: str,
    arg: str,
    *,
    dry_run: bool,
    git_push: bool,
) -> dict[str, Any]:
    """Toggle hold/planned status on today's (or specified date's) publish.json."""
    target_date, target_item = _parse_date_and_item_arg(arg)
    date_str = target_date.isoformat()
    pub_file = POSTS_DIR / date_str / "publish.json"
    if not pub_file.exists():
        raise IngestError(
            "schedule_lookup",
            f"No publish.json found for {date_str} (expected posts/{date_str}/publish.json).",
        )

    try:
        doc = json.loads(pub_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise IngestError("schedule_read", f"Invalid JSON in posts/{date_str}/publish.json: {exc}") from exc

    new_status = "hold" if action == "hold" else "planned"
    display_new = "held" if new_status == "hold" else "planned"
    updated: list[str] = []
    skipped_published: list[str] = []
    matched_any = False

    for item in doc.get("items", []):
        item_id = str(item.get("id") or "").lower()
        slot = str(item.get("slot") or "").lower()
        if target_item == "all" or item_id == target_item or slot == target_item:
            matched_any = True
            if str(item.get("status") or "").lower() == "published":
                skipped_published.append(f"{item.get('slot', '?')} {item.get('id', '?')} (already published)")
                continue
            item["status"] = new_status
            if new_status == "hold":
                item["hold_reason"] = "Held via Telegram"
            else:
                item.pop("hold_reason", None)
                item.pop("last_error", None)
            updated.append(f"{item.get('slot', '?')} IST · {item.get('id', '?')} -> {display_new}")

    if not matched_any:
        available = ", ".join(str(it.get("id", "?")) for it in doc.get("items", []))
        raise IngestError(
            "validation",
            f"No item matching '{target_item}' in posts/{date_str}/publish.json (available: {available or 'none'}).",
        )

    if updated and not dry_run:
        pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if git_push:
            git_commit_and_push([pub_file], f"Telegram /{action} schedule for {date_str}")

    return {
        "type": f"schedule_{action}",
        "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
        "date": date_str,
        "action": action,
        "target_item": target_item,
        "updated": updated,
        "skipped_published": skipped_published,
        "dry_run": dry_run,
        "status": "ok",
    }


def _handle_caption_command(
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    update_id: int | None,
) -> dict[str, Any]:
    if not arg:
        send_telegram_message(
            "⚠️ Please provide a Reel URL or topic after /caption.\n\n"
            "Examples:\n"
            "• /caption https://instagram.com/reel/...\n"
            "• /caption Tata Trusts solar microgrids in rural Odisha",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "caption", "status": "usage_hint", "update_id": update_id}

    ack_id = send_telegram_message_returning_id(
        "⏳ Got it! Generating full ready-to-post caption...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        target = resolve_page_target("impact")
        m = IG_URL_RE.search(arg)
        if m:
            url = normalize_instagram_url(m.group(0))
            note = re.sub(r"\s+", " ", (arg[: m.start()] + " " + arg[m.end() :]).strip()).strip(" -|:\n\t")
            try:
                meta = fetch_instagram_metadata(url)
            except Exception as meta_exc:
                if not note:
                    raise
                print(f"[telegram_ingest] /caption metadata fetch failed ({meta_exc}); using note only.")
                meta = {}
            caption, model_used = generate_warm_caption(
                note=note,
                video_meta=meta,
                source_url=url,
                target=target,
            )
            source_ref = url
        else:
            caption, model_used = generate_topic_caption(arg, target)
            source_ref = arg

        # Reply with ONLY the full ready-to-post caption (no publishing, no truncation)
        update_or_send_telegram_message(
            ack_id,
            caption,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "caption",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": source_ref,
            "caption": caption,
            "caption_model": model_used,
            "status": "caption_ready",
            "published": False,
        }
    except Exception as exc:
        print(f"[telegram_ingest] /caption failed ({arg[:120]}): {exc}")
        err_text = _format_error_reply(f"/caption {arg}", exc, action_label="Could not generate caption")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "caption",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": arg,
            "status": "error",
            "error": str(exc),
        }


def _handle_post_command(
    topic: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
) -> dict[str, Any]:
    if not topic:
        send_telegram_message(
            "⚠️ Please provide a topic after /post.\n\n"
            "Example:\n"
            "• /post Rural women solar entrepreneurs in Rajasthan",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "post_draft", "status": "usage_hint", "update_id": update_id}

    ack_id = send_telegram_message_returning_id(
        f"⏳ Got it! Generating a fresh post draft (image + full caption) on: {topic[:160]}...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        record = create_post_draft(
            topic,
            dry_run=dry_run,
            git_push=git_push,
            source_update_id=update_id,
        )
        if ack_id:
            edit_telegram_message(
                ack_id,
                f"✅ Post draft ready for review on {record['target_handle']} (NOT published).",
                chat_id=chat_id,
                token=token,
            )

        image_file = REPO_ROOT / record["local_path"]
        send_telegram_photo(
            image_file,
            caption=f"📝 Draft post for {record['target_handle']} (NOT published) — {topic[:200]}",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        send_telegram_message(
            _format_post_draft_reply(record),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return record
    except Exception as exc:
        print(f"[telegram_ingest] /post failed ({topic[:120]}): {exc}")
        err_text = _format_error_reply(f"/post {topic}", exc, action_label="Could not create post draft")
        if ack_id:
            edit_telegram_message(
                ack_id,
                f"❌ Post draft failed at stage: {getattr(exc, 'stage', 'draft')}",
                chat_id=chat_id,
                token=token,
            )
        send_telegram_message(
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "post_draft",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "topic": topic,
            "status": "error",
            "error": str(exc),
        }


def _handle_hold_resume_command(
    action: str,
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
) -> dict[str, Any]:
    verb = "Holding" if action == "hold" else "Resuming"
    ack_id = send_telegram_message_returning_id(
        f"⏳ Got it! {verb} today's scheduled publish.json...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        result = _toggle_schedule_hold(action, arg, dry_run=dry_run, git_push=git_push)
        result["update_id"] = update_id
        icon = "⏸️" if action == "hold" else "▶️"
        prefix = "🧪 [DRY-RUN] " if dry_run else ""
        lines = [f"{prefix}{icon} Schedule updated for {result['date']} (/{action})"]
        if result["updated"]:
            lines.append("")
            lines.extend(f"• {u}" for u in result["updated"])
        else:
            lines.append("\nNo unpublished slots needed changes.")
        if result["skipped_published"]:
            lines.append("\nUnchanged (already published):")
            lines.extend(f"• {s}" for s in result["skipped_published"])
        lines.append("")
        lines.append(_build_schedule_status_report(dt.date.fromisoformat(result["date"])))
        update_or_send_telegram_message(
            ack_id,
            "\n".join(lines),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return result
    except Exception as exc:
        print(f"[telegram_ingest] /{action} failed ({arg[:120]}): {exc}")
        err_text = _format_error_reply(f"/{action} {arg}".strip(), exc, action_label=f"Could not /{action} schedule")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": f"schedule_{action}",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "status": "error",
            "error": str(exc),
        }


def _handle_status_command(
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    update_id: int | None,
) -> dict[str, Any]:
    ack_id = send_telegram_message_returning_id(
        "⏳ Checking today's @theimpactstory schedule...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )
    try:
        target_date, _ = _parse_date_and_item_arg(arg)
        report = _build_schedule_status_report(target_date)
        update_or_send_telegram_message(
            ack_id,
            report,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "status",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "date": target_date.isoformat(),
            "status": "ok",
        }
    except Exception as exc:
        print(f"[telegram_ingest] /status failed: {exc}")
        err_text = _format_error_reply(f"/status {arg}".strip(), exc, action_label="Could not read schedule status")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "status",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "status": "error",
            "error": str(exc),
        }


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
    """Handle one authorized Telegram message or command and send live progress + final replies."""
    stripped = (text or "").strip()
    if not stripped:
        return None

    parsed_cmd = parse_command(stripped)
    if parsed_cmd is not None:
        cmd, arg = parsed_cmd
        if cmd in ("/start", "/help", "/ping"):
            send_telegram_message(
                _format_help_reply(),
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return None
        if cmd == "/status":
            return _handle_status_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                update_id=update_id,
            )
        if cmd in ("/hold", "/resume"):
            return _handle_hold_resume_command(
                cmd.lstrip("/"),
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                dry_run=dry_run,
                git_push=git_push,
                update_id=update_id,
            )
        if cmd == "/caption":
            return _handle_caption_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                update_id=update_id,
            )
        if cmd == "/post":
            return _handle_post_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                dry_run=dry_run,
                git_push=git_push,
                update_id=update_id,
            )

        send_telegram_message(
            f"⚠️ Unknown command '{cmd}'.\n\n{_format_help_reply()}",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return None

    low = stripped.lower()
    req = parse_telegram_message(stripped)
    if req is None:
        # Only reply with a hint if it looks like an attempted command/repost
        if "|" in stripped or "instagram.com" in low or "instagr.am" in low:
            send_telegram_message(
                "⚠️ Couldn't find a valid Instagram Reel URL in that message.\n\n"
                "Send a Reel URL or run /help to see all supported commands.",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
        return None

    mode_label = "[DRY-RUN] " if dry_run else ""
    ack_id = send_telegram_message_returning_id(
        f"⏳ Got it! {mode_label}Processing Reel for @{LOCKED_IG_USERNAME} "
        "(downloading, writing full Gemini caption"
        + (")..." if dry_run else ", publishing)..."),
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        record = process_reel_request(
            req,
            dry_run=dry_run,
            git_push=git_push,
            source_update_id=update_id,
        )
        if ack_id:
            done_banner = (
                f"🧪 [DRY-RUN] Reel ready for {record['target_handle']} — sending full caption & preview below."
                if dry_run
                else f"✅ Reel published to {record['target_handle']}! Sending live link & full caption below."
            )
            edit_telegram_message(ack_id, done_banner, chat_id=chat_id, token=token)

        send_telegram_message(
            _format_success_reply(record, dry_run=dry_run),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )

        # In dry-run mode, send the actual MP4 video via sendVideo when under 50 MB
        if dry_run:
            reel_file = REPO_ROOT / record["local_path"]
            if reel_file.is_file() and reel_file.stat().st_size < TELEGRAM_MAX_VIDEO_BYTES:
                send_telegram_video(
                    reel_file,
                    caption=f"🎬 [DRY-RUN] Reel preview ({record.get('size_mb', '?')} MB) — {record['local_path']}",
                    chat_id=chat_id,
                    token=token,
                    reply_to_message_id=reply_to_message_id,
                )

        return record
    except Exception as exc:
        print(f"[telegram_ingest] Error processing message ({stripped[:120]}): {exc}")
        if ack_id:
            edit_telegram_message(
                ack_id,
                f"❌ Reel processing failed at stage: {getattr(exc, 'stage', 'ingest')}",
                chat_id=chat_id,
                token=token,
            )
        send_telegram_message(
            _format_error_reply(stripped, exc),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "reel",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": req.url,
            "page_key": req.page_key,
            "status": "error",
            "error": str(exc),
        }


def run_polling(*, dry_run: bool = False, git_push: bool = False, max_items: int = 5) -> int:
    """Poll Telegram getUpdates, process authorized commands & Reels, and persist state."""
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
    heavy_count = 0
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

        if heavy_count >= max_items:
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
            if record.get("type") in ("reel", "post_draft"):
                heavy_count += 1
            state.setdefault("history", []).append(
                {
                    "type": record.get("type", "reel"),
                    "timestamp": record.get("timestamp"),
                    "update_id": uid,
                    "source_url": record.get("source_url") or record.get("topic") or record.get("date"),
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
                # Commit updated state.json and any published/draft meta.json updates
                paths_to_commit = [STATE_FILE]
                for meta in MANUAL_DIR.glob("*/meta.json"):
                    paths_to_commit.append(meta)
                git_commit_and_push(paths_to_commit, f"Update Telegram bot state (offset {max_uid})")

    print(f"Processed {processed_count} Telegram command/request(s) (max_update_id={max_uid}).")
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
    parser = argparse.ArgumentParser(
        description="Interactive Telegram remote controller & Instagram Reel reposter for @theimpactstory"
    )
    parser.add_argument(
        "--message",
        default="",
        help="Optional direct message/command to process instead of polling getUpdates (e.g. '/status' or 'impact | https://... | note')",
    )
    parser.add_argument("--dry-run", action="store_true", help="Download/preview without pushing or publishing to Instagram")
    parser.add_argument("--git-push", action="store_true", help="Commit and push repo updates (manual media, schedule changes, state)")
    parser.add_argument("--max-items", type=int, default=5, help="Max heavy media items (reels/post drafts) to process per run")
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
            git_commit_and_push(paths, "Update manual Telegram bot metadata")
        if record and record.get("status") == "error":
            raise SystemExit(1)
        return

    run_polling(dry_run=args.dry_run, git_push=args.git_push, max_items=args.max_items)


if __name__ == "__main__":
    main()
