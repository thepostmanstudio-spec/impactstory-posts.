"""Interactive Telegram remote controller & Reel reposting pipeline for @theimpactstory.

Polls Telegram Bot API (`getUpdates`) using TELEGRAM_BOT_TOKEN, strictly accepting
messages only from TELEGRAM_CHAT_ID.

Supported explicit commands & message formats (parsed first without invoking intent routing):
    impact | https://instagram.com/reel/... | optional note
    https://instagram.com/reel/...
    /post <topic>            — generate a branded post draft (image + full caption) for review (NO auto-publish)
    /caption <url_or_topic>  — generate & reply with ONLY the full ready-to-post caption (no publishing)
    /slots [YYYY-MM-DD]      — show today's scheduled slots & quick reschedule/publish hints
    /move <id> <HH:MM>       — reschedule an unpublished item in today's publish.json
    /postnow <id>            — publish a scheduled item from today's publish.json immediately
    /hold [item]             — hold today's scheduled publish.json items (all unpublished or specific item)
    /resume [item]           — resume held items in today's publish.json back to planned
    /status [YYYY-MM-DD]     — show today's scheduled slots & statuses (planned / published / held / failed)
    /help                    — list all supported commands clearly

Natural Language Intent Router:
    Plain text messages in English, Hindi, or Marathi are classified via Gemini structured JSON
    into create_post, caption_only, status, slots, move_slot, post_now, hold, resume, help, or unknown.

Usage:
    python3 -m automation.telegram_ingest --git-push
    python3 -m automation.telegram_ingest --message "impact | https://instagram.com/reel/ABC/ | Heartwarming story" --dry-run
    python3 -m automation.telegram_ingest --message "/status"
"""
from __future__ import annotations

import argparse
import base64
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
from automation.publish import ComposioPublisher, check_media_urls, run_publisher

MANUAL_DIR = POSTS_DIR / "manual"
STATE_FILE = MANUAL_DIR / "state.json"

MAX_VIDEO_MB = 85.0  # safely below GitHub's 100 MB file cap and Instagram Reels limits
DEFAULT_SCHEDULE_SLOTS = ("09:00", "13:00", "16:30", "19:00", "20:30")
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


INTENT_ACTIONS: tuple[str, ...] = (
    "create_post",
    "caption_only",
    "publish_reel",
    "status",
    "slots",
    "move_slot",
    "post_now",
    "hold",
    "resume",
    "ask_gemini",
    "help",
    "unknown",
)

_INTENT_COMMON_PROPERTIES: dict[str, Any] = {
    "action": {
        "type": "string",
        "enum": list(INTENT_ACTIONS),
        "description": "Classified user intent action.",
    },
    "topic": {
        "type": "string",
        "description": "For create_post: clean topic to draft a new post about (preserve names/places/orgs; translate surrounding Hindi/Marathi command phrasing into clean English).",
    },
    "topic_or_url": {
        "type": "string",
        "description": "For caption_only: the topic or URL to write a caption for.",
    },
    "url": {
        "type": "string",
        "description": "For publish_reel: the Instagram Reel/post URL mentioned by the user.",
    },
    "note": {
        "type": "string",
        "description": "For publish_reel: optional editorial note or angle accompanying the Reel URL.",
    },
    "id": {
        "type": "string",
        "description": "For move_slot, post_now, hold, or resume: target item id ('p1', 'p2', 'story_mid', 'reel', 'story', or 'all'; empty string if unspecified).",
    },
    "time_hhmm": {
        "type": "string",
        "description": "For move_slot: target IST time in 24-hour HH:MM format (e.g. '19:30', '09:00', '20:30'); empty string if unspecified.",
    },
    "date": {
        "type": "string",
        "description": "Optional ISO date YYYY-MM-DD if user explicitly mentioned a date; otherwise empty string.",
    },
    "reply_language": {
        "type": "string",
        "description": "For ask_gemini: language to reply in ('English', 'Hindi', 'Marathi', or 'Hinglish'; default 'English').",
    },
}

INTENT_ROUTER_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": dict(_INTENT_COMMON_PROPERTIES),
    "required": ["action"],
}

VOICE_INTENT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "transcript": {
            "type": "string",
            "description": "Accurate verbatim transcript of the user's spoken audio (in the language spoken — Marathi, Hindi, Hinglish, or English).",
        },
        **_INTENT_COMMON_PROPERTIES,
    },
    "required": ["transcript", "action"],
}

_AUDIO_MIME_BY_EXT: dict[str, str] = {
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mp3",
    ".mpeg": "audio/mpeg",
    ".mp4": "audio/mp4",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}
_INLINE_AUDIO_LIMIT_BYTES = 18 * 1024 * 1024  # keep safely under 20 MB inline request cap


def _resolve_audio_mime_type(file_path: str, hinted_mime: str | None = None) -> str:
    ext = Path(file_path or "").suffix.lower()
    if ext in _AUDIO_MIME_BY_EXT:
        return _AUDIO_MIME_BY_EXT[ext]
    if hinted_mime and hinted_mime.lower().startswith("audio/"):
        low = hinted_mime.lower().split(";", 1)[0].strip()
        if low in ("audio/opus", "audio/x-ogg"):
            return "audio/ogg"
        if low == "audio/x-m4a":
            return "audio/mp4"
        return low
    return "audio/ogg"


def download_telegram_file(
    token: str,
    file_id: str,
    *,
    hinted_mime: str | None = None,
) -> tuple[bytes, str, str]:
    """Resolve a Telegram file_id via getFile and download the raw bytes.

    Returns (file_bytes, mime_type, remote_file_path).
    """
    if not token or not file_id:
        raise IngestError("voice_download", "Missing TELEGRAM_BOT_TOKEN or VOICE_FILE_ID.")

    try:
        meta_resp = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
            timeout=25,
        )
    except Exception as exc:
        raise IngestError("voice_download", f"Telegram getFile request failed: {exc}") from exc

    if not meta_resp.ok:
        raise IngestError(
            "voice_download",
            f"Telegram getFile HTTP {meta_resp.status_code}: {meta_resp.text[:260]}",
        )
    payload = meta_resp.json()
    if not payload.get("ok"):
        raise IngestError("voice_download", f"Telegram getFile API error: {payload}")

    file_path = str((payload.get("result") or {}).get("file_path") or "").strip()
    if not file_path:
        raise IngestError("voice_download", f"Telegram getFile did not return a file_path for file_id={file_id!r}.")

    try:
        dl_resp = requests.get(
            f"https://api.telegram.org/file/bot{token}/{file_path.lstrip('/')}",
            timeout=60,
        )
    except Exception as exc:
        raise IngestError("voice_download", f"Downloading Telegram audio file failed: {exc}") from exc

    if not dl_resp.ok or not dl_resp.content:
        raise IngestError(
            "voice_download",
            f"Telegram file download HTTP {dl_resp.status_code} ({len(dl_resp.content)} bytes).",
        )

    mime_type = _resolve_audio_mime_type(file_path, hinted_mime=hinted_mime)
    return dl_resp.content, mime_type, file_path


def _call_gemini_json(
    system_instruction: str,
    input_payload: str | list[dict[str, Any]],
    schema: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Call Gemini Interactions API with strict JSON schema output (text or multimodal input)."""
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return None, "no_api_key"

    from google import genai

    primary_model = (os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    models_to_try = list(
        dict.fromkeys([primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    )
    client = genai.Client(api_key=api_key)
    last_err = ""
    for chosen_model in models_to_try:
        try:
            interaction = client.interactions.create(
                model=chosen_model,
                system_instruction=system_instruction,
                input=input_payload,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
            raw_text = (interaction.output_text or "").strip()
            if not raw_text:
                continue
            cleaned = _strip_code_fences(raw_text)
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(cleaned[start : end + 1])
                if isinstance(parsed, dict):
                    return parsed, chosen_model
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            print(f"[telegram_ingest] Gemini JSON model {chosen_model} failed ({last_err})")
    return None, last_err or "gemini_failed"


def _build_intent_router_system_instruction(*, for_voice: bool = False) -> str:
    today_ist = dt.datetime.now(IST).date().isoformat()
    voice_block = (
        "\nVOICE TRANSCRIPTION REQUIREMENT:\n"
        "- Listen carefully to the user's audio (which may be in Marathi, Hindi, Hinglish, English, or mixed).\n"
        "- Set `transcript` to an accurate, natural verbatim transcription of what the user said.\n"
        "- Then classify the spoken request into the exact `action` below.\n"
        if for_voice
        else ""
    )
    return f"""You are the full Gemini AI brain & Natural Language Intent Router for the @{LOCKED_IG_USERNAME} (The Impact Story — India's CSR & social impact Instagram/Facebook page) Telegram remote-control bot.
Users communicate in English, Hindi (Devanagari or Hinglish), or Marathi (Devanagari or Romanized Marathi).{voice_block}

Today's date (IST): {today_ist}.
Standard scheduled item IDs in publish.json:
- `p1`: 09:00 morning feed post / carousel
- `p2`: 13:00 midday card
- `story_mid`: 16:30 afternoon interactive story (poll/quiz/tip/question/recap)
- `reel`: 19:00 evening Reel video
- `story`: 20:30 evening NEW REEL story

Classify the user's request into EXACTLY ONE `action` and extract relevant fields:
1. `create_post` -> user asks to create, make, draft, or prepare a new post (editorial image + full caption) on a topic.
   - Extract `topic` cleanly (remove Hindi/Marathi command wrappers like "par post banao" / "वर पोस्ट बनवा", preserving names/places/orgs in clean English).
2. `caption_only` -> user ONLY wants a caption written for a topic or URL (no image, no publishing).
   - Extract `topic_or_url`.
3. `publish_reel` -> user asks to repost/download/publish an Instagram Reel URL to @{LOCKED_IG_USERNAME}.
   - Extract `url` (exact Instagram URL if present) and optional `note`.
4. `status` -> user asks for today's status, progress, what has posted, or what's pending.
5. `slots` -> user asks to see today's schedule, slot timings, or lineup.
6. `move_slot` -> user asks to move, shift, or reschedule a scheduled item to a different IST time.
   - Extract `id` (`p1`, `p2`, `story_mid`, `reel`, `story`) and `time_hhmm` in 24-hour `HH:MM` IST format (convert AM/PM or Hindi/Marathi time phrases like "शाम 7:30" / "संध्याकाळी 8" -> "19:30" / "20:00"). Leave empty string if unspecified.
7. `post_now` -> user asks to publish/post an already-scheduled item from today's queue immediately / right now.
   - Extract `id` (`p1`, `p2`, `story_mid`, `reel`, `story`). Leave empty string if unspecified.
8. `hold` -> user asks to pause, stop, or hold today's auto-publishing (all or a specific item `id`).
9. `resume` -> user asks to resume, unpause, or restart today's auto-publishing (all or a specific item `id`).
10. `ask_gemini` -> user asks a general question, wants brainstorming, content ideas, Reel hooks, CSR campaign strategy, hashtag ideas, growth advice, or conversational help with @{LOCKED_IG_USERNAME}.
    - Set `reply_language` to the language the user asked in (e.g. "English", "Hindi", "Marathi", or "Hinglish"; default "English").
11. `help` -> user asks what commands/features this bot supports or how to control the bot.
12. `unknown` -> completely unintelligible or empty noise that cannot be understood.

STRICT RULES:
- Return ONLY valid JSON matching the schema.
- NEVER invent a URL, topic, item id, or time that is not implied by the user.
- If the user says "make a post on X" / "draft a post about X" / "X वर पोस्ट बनवा" / "X पर पोस्ट बनाओ", ALWAYS choose `create_post` (NEVER `post_now`).
- For brainstorming, strategy, content ideas, or open-ended questions (e.g. "give me 5 CSR Reel ideas for next week", "how do we grow saves?", "माझ्या पेजसाठी चांगल्या पोस्ट कल्पना सुचव"), choose `ask_gemini`."""


def _normalize_intent_dict(parsed: dict[str, Any]) -> dict[str, str]:
    action = str(parsed.get("action") or "unknown").strip().lower()
    if action not in INTENT_ACTIONS:
        action = "unknown"
    return {
        "action": action,
        "topic": str(parsed.get("topic") or "").strip(),
        "topic_or_url": str(parsed.get("topic_or_url") or "").strip(),
        "url": str(parsed.get("url") or "").strip(),
        "note": str(parsed.get("note") or "").strip(),
        "id": str(parsed.get("id") or "").strip().lower(),
        "time_hhmm": str(parsed.get("time_hhmm") or "").strip(),
        "date": str(parsed.get("date") or "").strip(),
        "reply_language": str(parsed.get("reply_language") or "English").strip() or "English",
    }


def classify_natural_language_intent(text: str) -> tuple[dict[str, str], str]:
    """Classify a plain-text message (English, Hindi, or Marathi) into a structured bot intent.

    Returns (normalized_intent_dict, model_used). Raises IngestError('intent_router', ...)
    if Gemini is unavailable or fails to return valid intent JSON.
    """
    cleaned_msg = (text or "").strip()
    if not cleaned_msg:
        return _normalize_intent_dict({"action": "unknown"}), "empty"

    parsed, model_or_err = _call_gemini_json(
        system_instruction=_build_intent_router_system_instruction(for_voice=False),
        input_payload=f"USER MESSAGE:\n{cleaned_msg}",
        schema=INTENT_ROUTER_JSON_SCHEMA,
    )
    if parsed is None:
        if model_or_err == "no_api_key":
            raise IngestError(
                "intent_router",
                "Missing GEMINI_API_KEY secret — cannot classify natural language requests (use slash commands like /help, /status, /post).",
            )
        raise IngestError(
            "intent_router",
            f"Gemini intent router could not classify your message ({model_or_err}). Try a slash command or run /help.",
        )

    return _normalize_intent_dict(parsed), model_or_err


def transcribe_and_classify_voice_audio(
    audio_bytes: bytes,
    mime_type: str,
) -> tuple[str, dict[str, str], str]:
    """Send Telegram audio directly to Gemini (multimodal audio input) to transcribe & classify intent.

    Supports Marathi, Hindi, Hinglish, and English natively.
    Returns (transcript, normalized_intent_dict, model_used).
    """
    if not audio_bytes:
        raise IngestError("voice_transcribe", "Downloaded Telegram audio file was empty.")

    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        raise IngestError(
            "voice_transcribe",
            "Missing GEMINI_API_KEY secret — cannot transcribe voice messages.",
        )

    prompt_part = {
        "type": "text",
        "text": (
            "Listen to this Telegram voice/audio message (may be in Marathi, Hindi, Hinglish, or English). "
            "Transcribe it accurately into `transcript` and classify the user's request into the structured JSON intent."
        ),
    }

    if len(audio_bytes) <= _INLINE_AUDIO_LIMIT_BYTES:
        audio_part: dict[str, Any] = {
            "type": "audio",
            "data": base64.b64encode(audio_bytes).decode("utf-8"),
            "mime_type": mime_type,
        }
        input_payload: list[dict[str, Any]] = [prompt_part, audio_part]
    else:
        # Use Gemini Files API for unusually large (>18 MB) audio recordings
        from google import genai

        ext = ".ogg" if "ogg" in mime_type else ".mp3"
        client = genai.Client(api_key=api_key)
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(audio_bytes)
            tmp_audio = Path(tf.name)
        try:
            uploaded = client.files.upload(file=str(tmp_audio))
            input_payload = [
                prompt_part,
                {"type": "audio", "uri": uploaded.uri, "mime_type": uploaded.mime_type or mime_type},
            ]
        finally:
            try:
                tmp_audio.unlink(missing_ok=True)
            except OSError:
                pass

    parsed, model_or_err = _call_gemini_json(
        system_instruction=_build_intent_router_system_instruction(for_voice=True),
        input_payload=input_payload,
        schema=VOICE_INTENT_JSON_SCHEMA,
    )
    if parsed is None:
        raise IngestError(
            "voice_transcribe",
            f"Gemini could not transcribe/understand the voice message ({model_or_err}).",
        )

    transcript = str(parsed.get("transcript") or "").strip()
    if not transcript:
        raise IngestError("voice_transcribe", "Gemini returned an empty transcript for this voice message.")

    return transcript, _normalize_intent_dict(parsed), model_or_err


def answer_with_gemini(question: str, *, reply_language: str = "English") -> tuple[str, str]:
    """Answer general questions, content brainstorming, or growth strategy chats directly via Gemini."""
    lang = (reply_language or "English").strip() or "English"
    system_instruction = f"""You are the warm, sharp AI creative strategist and editorial assistant for @{LOCKED_IG_USERNAME} (The Impact Story — India's warm CSR, ESG, NGO & good-news Instagram and Facebook page, in the spirit of The Better India).

GUIDELINES:
- Give practical, crisp, actionable, human-sounding answers tailored to Indian social impact, CSR, storytelling, Reels, carousels, and Instagram/Facebook growth.
- Reply cleanly in {lang} (if the user asked in English, reply in English; if they explicitly asked in Hindi or Marathi, reply naturally in that language; if unclear, reply in clean English).
- Keep formatting super clean and readable in Telegram (short paragraphs or bullet points, no bloated filler, no markdown tables).
- Never invent fake statistics or claim you published anything to Instagram."""

    raw_text, model_used = _call_gemini_text(system_instruction, question.strip())
    if not raw_text:
        raise IngestError(
            "ask_gemini",
            "Gemini assistant is temporarily unavailable (check GEMINI_API_KEY or retry shortly).",
        )
    return _strip_code_fences(raw_text), model_used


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


def _format_help_reply(*, intro: str | None = None) -> str:
    heading = intro or f"🤖 @{LOCKED_IG_USERNAME} Gemini AI Remote Controller"
    return (
        f"{heading}\n\n"
        "Use slash commands, send a voice note, or message me in plain English, Hindi, or Marathi — "
        "including content ideas, strategy questions, or brainstorming!\n\n"
        "Supported commands & actions:\n"
        "• impact | <reel_url> | <optional_note>\n"
        "  or plain <reel_url>\n"
        "  Download Reel, write full Gemini caption, publish to @theimpactstory, and reply with live IG URL + full caption.\n\n"
        "• /post <topic>\n"
        "  Generate a fresh branded post draft (image + full caption) and send here for review (NEVER auto-publishes).\n\n"
        "• /caption <url_or_topic>\n"
        "  Generate and reply with ONLY the full ready-to-post caption (no publishing).\n\n"
        "• /slots [YYYY-MM-DD]\n"
        "  Show today's scheduled slots (09:00, 13:00, 16:30, 19:00, 20:30 IST) and item IDs.\n\n"
        "• /move <id> <HH:MM>\n"
        "  Reschedule an unpublished item in today's publish.json (e.g. /move reel 19:30).\n\n"
        "• /postnow <id>\n"
        "  Publish a scheduled item from today's publish.json immediately (e.g. /postnow p1).\n\n"
        "• /hold [item]  &  /resume [item]\n"
        "  Pause or resume today's auto-publishing (default: all unpublished; optional: p1, p2, story_mid, reel, story).\n\n"
        "• /status [YYYY-MM-DD]\n"
        "  Show today's scheduled slots and their current status (planned / published / held / failed).\n\n"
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


def _normalize_time_hhmm(raw: str) -> str:
    """Validate and normalize an IST time string into 24-hour HH:MM format."""
    cleaned = (raw or "").strip().lower()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?:\s*(am|pm))?", cleaned)
    if not m:
        m_hr = re.fullmatch(r"(\d{1,2})\s*(am|pm)", cleaned)
        if not m_hr:
            raise IngestError("validation", f"Invalid time '{raw}'. Use 24-hour HH:MM IST format (e.g. 19:30).")
        hour = int(m_hr.group(1))
        minute = 0
        ampm = m_hr.group(2)
    else:
        hour = int(m.group(1))
        minute = int(m.group(2))
        ampm = m.group(3)

    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise IngestError("validation", f"Time out of range '{raw}'. Use 00:00–23:59 IST.")
    return f"{hour:02d}:{minute:02d}"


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
    """Build a Telegram-friendly status report for today's scheduled slots."""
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

    ordered_slots = sorted(by_slot.keys()) if by_slot else list(DEFAULT_SCHEDULE_SLOTS)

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
            cat = f" · {item['category']}" if item.get("category") else ""
            entry = f"{icon} {slot} IST · {item_id} ({itype}{cat}) — {norm_status}"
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


def _build_slots_report(target_date: dt.date) -> str:
    """Build a schedule/slots lineup view with quick /move and /postnow hints."""
    report = _build_schedule_status_report(target_date)
    return (
        f"{report}\n\n"
        "Quick controls:\n"
        "• Reschedule: /move <id> <HH:MM>  (e.g. /move reel 19:30)\n"
        "• Publish now: /postnow <id>  (e.g. /postnow p1)\n"
        "• Pause / Resume: /hold [id]  or  /resume [id]"
    )


def _move_schedule_slot(
    arg: str,
    *,
    dry_run: bool,
    git_push: bool,
) -> dict[str, Any]:
    """Reschedule an unpublished item in today's (or specified date's) publish.json to a new IST HH:MM."""
    target_date = dt.datetime.now(IST).date()
    tokens = [t.strip() for t in (arg or "").split() if t.strip()]
    filtered: list[str] = []
    for tok in tokens:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            try:
                target_date = dt.date.fromisoformat(tok)
                continue
            except ValueError as exc:
                raise IngestError("validation", f"Invalid date '{tok}'. Use YYYY-MM-DD.") from exc
        filtered.append(tok)

    if len(filtered) < 2:
        raise IngestError(
            "validation",
            "Missing item ID or new IST time. Usage: /move <id> <HH:MM> (e.g. /move reel 19:30).",
        )

    target_item = filtered[0].lower()
    raw_time = " ".join(filtered[1:])
    new_time = _normalize_time_hhmm(raw_time)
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

    matched: dict[str, Any] | None = None
    for item in doc.get("items", []):
        if str(item.get("id") or "").lower() == target_item or str(item.get("slot") or "").lower() == target_item:
            matched = item
            break

    if matched is None:
        available = ", ".join(str(it.get("id", "?")) for it in doc.get("items", []))
        raise IngestError(
            "validation",
            f"No item matching '{target_item}' in posts/{date_str}/publish.json (available: {available or 'none'}).",
        )

    if str(matched.get("status") or "").lower() == "published":
        raise IngestError(
            "validation",
            f"Item '{matched.get('id')}' is already published and cannot be rescheduled.",
        )

    old_slot = str(matched.get("slot") or "?")
    matched["slot"] = new_time
    matched["publish_at"] = new_time
    doc["items"] = sorted(doc.get("items", []), key=lambda it: str(it.get("slot") or "99:99"))

    if not dry_run:
        pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if git_push:
            git_commit_and_push([pub_file], f"Telegram /move {matched.get('id')} to {new_time} IST ({date_str})")

    return {
        "type": "schedule_move",
        "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
        "date": date_str,
        "item_id": matched.get("id"),
        "old_slot": old_slot,
        "new_slot": new_time,
        "dry_run": dry_run,
        "status": "ok",
    }


def _publish_scheduled_item_now(
    arg: str,
    *,
    dry_run: bool,
    git_push: bool,
) -> dict[str, Any]:
    """Publish a specific scheduled item from today's (or specified date's) publish.json immediately."""
    target_date, target_item = _parse_date_and_item_arg(arg)
    if not target_item or target_item == "all":
        raise IngestError(
            "validation",
            "Please specify which scheduled item ID to publish now (e.g. /postnow p1, /postnow p2, /postnow reel, /postnow story).",
        )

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

    matched: dict[str, Any] | None = None
    for item in doc.get("items", []):
        if str(item.get("id") or "").lower() == target_item or str(item.get("slot") or "").lower() == target_item:
            matched = item
            break

    if matched is None:
        available = ", ".join(str(it.get("id", "?")) for it in doc.get("items", []))
        raise IngestError(
            "validation",
            f"No item matching '{target_item}' in posts/{date_str}/publish.json (available: {available or 'none'}).",
        )

    item_id = str(matched.get("id"))
    if str(matched.get("status") or "").lower() == "published":
        permalinks = matched.get("permalinks") or {}
        return {
            "type": "post_now",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "date": date_str,
            "item_id": item_id,
            "already_published": True,
            "permalink": permalinks.get("instagram") or permalinks.get("facebook") or "",
            "permalinks": permalinks,
            "status": "published",
        }

    # Ensure held item is flipped to 'planned' when owner explicitly triggers /postnow
    if str(matched.get("status") or "").lower() != "planned" and not dry_run:
        matched["status"] = "planned"
        matched.pop("hold_reason", None)
        pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    try:
        run_publisher(
            target_date,
            dry_run=dry_run,
            force_item_id=item_id,
            ignore_clock=True,
        )
    except Exception as exc:
        raise IngestError("publish_now", f"Immediate publish failed for '{item_id}': {exc}") from exc

    if not dry_run and git_push:
        git_commit_and_push([pub_file], f"Telegram /postnow {item_id} ({date_str})")

    refreshed_doc = json.loads(pub_file.read_text(encoding="utf-8"))
    refreshed_item = next((it for it in refreshed_doc.get("items", []) if str(it.get("id")) == item_id), matched)
    permalinks = refreshed_item.get("permalinks") or {}
    return {
        "type": "post_now",
        "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
        "date": date_str,
        "item_id": item_id,
        "slot": refreshed_item.get("slot"),
        "media_type": refreshed_item.get("type"),
        "caption": str(refreshed_item.get("caption") or "").strip(),
        "already_published": False,
        "permalink": permalinks.get("instagram") or permalinks.get("facebook") or "",
        "permalinks": permalinks,
        "dry_run": dry_run,
        "status": "dry_run" if dry_run else str(refreshed_item.get("status") or "published"),
    }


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
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    if not arg:
        usage = (
            "⚠️ Please provide a Reel URL or topic after /caption.\n\n"
            "Examples:\n"
            "• /caption https://instagram.com/reel/...\n"
            "• /caption Tata Trusts solar microgrids in rural Odisha"
        )
        update_or_send_telegram_message(
            existing_ack_id,
            usage,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "caption", "status": "usage_hint", "update_id": update_id}

    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(
            ack_id,
            "⏳ Got it! Generating full ready-to-post caption...",
            chat_id=chat_id,
            token=token,
        )
    else:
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
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    if not topic:
        usage = (
            "⚠️ Please provide a topic for the post draft.\n\n"
            "Example:\n"
            "• /post Rural women solar entrepreneurs in Rajasthan"
        )
        update_or_send_telegram_message(
            existing_ack_id,
            usage,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "post_draft", "status": "usage_hint", "update_id": update_id}

    ack_msg = f"⏳ Got it! Generating a fresh post draft (image + full caption) on: {topic[:160]}..."
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, ack_msg, chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            ack_msg,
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
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    verb = "Holding" if action == "hold" else "Resuming"
    ack_msg = f"⏳ Got it! {verb} today's scheduled publish.json..."
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, ack_msg, chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            ack_msg,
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
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    ack_id = existing_ack_id
    if not ack_id:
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


def _handle_slots_command(
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    ack_id = existing_ack_id
    if not ack_id:
        ack_id = send_telegram_message_returning_id(
            "⏳ Loading today's @theimpactstory slots...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        target_date, _ = _parse_date_and_item_arg(arg)
        report = _build_slots_report(target_date)
        update_or_send_telegram_message(
            ack_id,
            report,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "slots",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "date": target_date.isoformat(),
            "status": "ok",
        }
    except Exception as exc:
        print(f"[telegram_ingest] /slots failed: {exc}")
        err_text = _format_error_reply(f"/slots {arg}".strip(), exc, action_label="Could not read scheduled slots")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "slots",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "status": "error",
            "error": str(exc),
        }


def _handle_move_command(
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, "⏳ Got it! Rescheduling slot in publish.json...", chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            "⏳ Got it! Rescheduling slot in publish.json...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        result = _move_schedule_slot(arg, dry_run=dry_run, git_push=git_push)
        result["update_id"] = update_id
        prefix = "🧪 [DRY-RUN] " if dry_run else ""
        msg = (
            f"{prefix}🕒 Moved `{result['item_id']}` on {result['date']}: "
            f"{result['old_slot']} IST → {result['new_slot']} IST\n\n"
            + _build_schedule_status_report(dt.date.fromisoformat(result["date"]))
        )
        update_or_send_telegram_message(
            ack_id,
            msg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return result
    except Exception as exc:
        print(f"[telegram_ingest] /move failed ({arg[:120]}): {exc}")
        err_text = _format_error_reply(f"/move {arg}".strip(), exc, action_label="Could not reschedule slot")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "schedule_move",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "status": "error",
            "error": str(exc),
        }


def _handle_postnow_command(
    arg: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    ack_msg = f"⏳ Got it! {'[DRY-RUN] ' if dry_run else ''}Publishing scheduled item '{arg or '?'}' now..."
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, ack_msg, chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            ack_msg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        result = _publish_scheduled_item_now(arg, dry_run=dry_run, git_push=git_push)
        result["update_id"] = update_id
        if result.get("already_published"):
            reply = f"ℹ️ Item `{result['item_id']}` ({result['date']}) is already published."
            if result.get("permalink"):
                reply += f"\nLive link: {result['permalink']}"
        elif dry_run:
            reply = f"🧪 [DRY-RUN] Verified `{result['item_id']}` ({result['date']}) is ready to publish immediately."
        else:
            lines = [f"✅ Published `{result['item_id']}` ({result['date']}) to @{LOCKED_IG_USERNAME}!"]
            permalinks = result.get("permalinks") or {}
            if permalinks.get("instagram"):
                lines.append(f"Instagram: {permalinks['instagram']}")
            if permalinks.get("facebook"):
                lines.append(f"Facebook: {permalinks['facebook']}")
            if result.get("caption"):
                lines.append("")
                lines.append("Caption:")
                lines.append(str(result["caption"]))
            reply = "\n".join(lines)
        update_or_send_telegram_message(
            ack_id,
            reply,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return result
    except Exception as exc:
        print(f"[telegram_ingest] /postnow failed ({arg[:120]}): {exc}")
        err_text = _format_error_reply(f"/postnow {arg}".strip(), exc, action_label="Could not publish scheduled item")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "post_now",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "status": "error",
            "error": str(exc),
        }


def _handle_reel_request(
    req: ParsedRequest,
    source_text: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None = None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    """Execute the full Reel download + Gemini caption + Composio publish flow with live progress."""
    mode_label = "[DRY-RUN] " if dry_run else ""
    ack_msg = (
        f"⏳ Got it! {mode_label}Processing Reel for @{LOCKED_IG_USERNAME} "
        "(downloading, writing full Gemini caption"
        + (")..." if dry_run else ", publishing)...")
    )
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, ack_msg, chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            ack_msg,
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
        print(f"[telegram_ingest] Error processing Reel ({source_text[:120]}): {exc}")
        if ack_id:
            edit_telegram_message(
                ack_id,
                f"❌ Reel processing failed at stage: {getattr(exc, 'stage', 'ingest')}",
                chat_id=chat_id,
                token=token,
            )
        send_telegram_message(
            _format_error_reply(source_text, exc),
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


def _handle_ask_gemini_command(
    question: str,
    *,
    reply_language: str = "English",
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    """Answer general questions, brainstorming, content ideas, or strategy chat directly via Gemini."""
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, "⏳ Thinking with Gemini...", chat_id=chat_id, token=token)
    else:
        ack_id = send_telegram_message_returning_id(
            "⏳ Thinking with Gemini...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )

    try:
        answer, model_used = answer_with_gemini(question, reply_language=reply_language)
        update_or_send_telegram_message(
            ack_id,
            answer,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "ask_gemini",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": question[:160],
            "model": model_used,
            "status": "ok",
        }
    except Exception as exc:
        print(f"[telegram_ingest] ask_gemini failed ({question[:120]}): {exc}")
        err_text = _format_error_reply(question, exc, action_label="Could not answer with Gemini")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "ask_gemini",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": question[:160],
            "status": "error",
            "error": str(exc),
        }


def _dispatch_intent(
    intent: dict[str, str],
    original_text: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    """Dispatch a normalized Gemini intent dictionary to the exact bot handler."""
    action = intent.get("action", "unknown")
    date_part = intent.get("date", "")
    item_id = intent.get("id", "")

    if action == "create_post":
        # STRICT SAFETY: always route to /post draft flow (NEVER auto-publish!)
        topic = intent.get("topic") or original_text
        return _handle_post_command(
            topic,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "caption_only":
        target_arg = intent.get("topic_or_url") or intent.get("topic") or original_text
        return _handle_caption_command(
            target_arg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "publish_reel":
        candidate_url = intent.get("url") or ""
        req = parse_telegram_message(candidate_url) if candidate_url else parse_telegram_message(original_text)
        if req is None:
            update_or_send_telegram_message(
                existing_ack_id,
                "⚠️ Please paste the Instagram Reel URL you want me to repost to "
                f"@{LOCKED_IG_USERNAME} (e.g. https://instagram.com/reel/...).",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return {"type": "reel", "status": "needs_url", "update_id": update_id}
        if intent.get("note") and not req.note:
            req = ParsedRequest(page_key=req.page_key, url=req.url, note=intent["note"])
        return _handle_reel_request(
            req,
            original_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "status":
        return _handle_status_command(
            date_part,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "slots":
        return _handle_slots_command(
            date_part,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "move_slot":
        time_hhmm = intent.get("time_hhmm", "")
        if not item_id or not time_hhmm:
            update_or_send_telegram_message(
                existing_ack_id,
                "⚠️ To reschedule a slot, please include both the item ID (`p1`, `p2`, `story_mid`, `reel`, or `story`) "
                "and the new IST time (HH:MM).\n\nExample: /move reel 19:30",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return {"type": "schedule_move", "status": "needs_details", "update_id": update_id}
        move_arg = " ".join(p for p in (date_part, item_id, time_hhmm) if p)
        return _handle_move_command(
            move_arg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "post_now":
        if not item_id or item_id == "all":
            update_or_send_telegram_message(
                existing_ack_id,
                "⚠️ Please specify which scheduled item you want to publish right now "
                "(`p1`, `p2`, `story_mid`, `reel`, or `story`).\n\nExample: /postnow p1",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return {"type": "post_now", "status": "needs_details", "update_id": update_id}
        postnow_arg = " ".join(p for p in (date_part, item_id) if p)
        return _handle_postnow_command(
            postnow_arg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action in ("hold", "resume"):
        hold_arg = " ".join(p for p in (date_part, item_id) if p)
        return _handle_hold_resume_command(
            action,
            hold_arg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    if action == "ask_gemini":
        return _handle_ask_gemini_command(
            original_text,
            reply_language=intent.get("reply_language", "English"),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    # help / unknown -> polite English reply listing supported actions
    intro = (
        f"👋 Here is what I can do for @{LOCKED_IG_USERNAME}:"
        if action == "help"
        else f"👋 I wasn't completely sure which action you wanted for @{LOCKED_IG_USERNAME}. Here is what I can help with:"
    )
    update_or_send_telegram_message(
        existing_ack_id,
        _format_help_reply(intro=intro),
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )
    return {
        "type": f"intent_{action}",
        "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
        "update_id": update_id,
        "status": "ok",
    }


def _handle_natural_language_message(
    text: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None,
) -> dict[str, Any] | None:
    """Classify a plain-text message (English, Hindi, or Marathi) via Gemini and route to the right handler."""
    ack_id = send_telegram_message_returning_id(
        "⏳ Got it! Understanding your request...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        intent, model_used = classify_natural_language_intent(text)
    except Exception as exc:
        print(f"[telegram_ingest] Intent router failed ({text[:120]}): {exc}")
        err_text = _format_error_reply(text, exc, action_label="Could not understand request")
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "intent_router",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": text[:160],
            "status": "error",
            "error": str(exc),
        }

    print(f"[telegram_ingest] Routed plain-text message via {model_used} -> action={intent.get('action')!r} intent={intent}")
    return _dispatch_intent(
        intent,
        text,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
        update_id=update_id,
        existing_ack_id=ack_id,
    )


def handle_voice_message(
    voice_file_id: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None = None,
    hinted_mime: str | None = None,
) -> dict[str, Any]:
    """Download a Telegram voice/audio file, transcribe & understand via Gemini multimodal, and execute the intent."""
    ack_id = send_telegram_message_returning_id(
        "⏳ Got it! Listening to your voice message...",
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    try:
        audio_bytes, mime_type, remote_path = download_telegram_file(
            token,
            voice_file_id,
            hinted_mime=hinted_mime,
        )
        print(
            f"[telegram_ingest] Downloaded Telegram audio ({len(audio_bytes)} bytes, {mime_type}, path={remote_path})"
        )
        transcript, intent, model_used = transcribe_and_classify_voice_audio(audio_bytes, mime_type)
    except Exception as exc:
        print(f"[telegram_ingest] Voice processing failed (file_id={voice_file_id!r}): {exc}")
        err_text = _format_error_reply(
            f"voice_file_id={voice_file_id}",
            exc,
            action_label="Could not process voice message",
        )
        update_or_send_telegram_message(
            ack_id,
            err_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "voice",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": voice_file_id,
            "status": "error",
            "error": str(exc),
        }

    # Reply briefly showing exactly what was heard (stays visible in chat!)
    heard_msg = f'🎙️ Heard: "{transcript}"'
    update_or_send_telegram_message(
        ack_id,
        heard_msg,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
    )

    print(
        f"[telegram_ingest] Routed voice message via {model_used} -> "
        f"action={intent.get('action')!r} transcript={transcript[:120]!r}"
    )

    record = _dispatch_intent(
        intent,
        transcript,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
        update_id=update_id,
        existing_ack_id=None,
    )
    record["transcript"] = transcript
    record["voice_file_id"] = voice_file_id
    return record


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

    # 1. Explicit slash commands FIRST (never invokes Gemini intent classifier)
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
        if cmd == "/slots":
            return _handle_slots_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                update_id=update_id,
            )
        if cmd == "/move":
            return _handle_move_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                dry_run=dry_run,
                git_push=git_push,
                update_id=update_id,
            )
        if cmd == "/postnow":
            return _handle_postnow_command(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                dry_run=dry_run,
                git_push=git_push,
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

    # 2. Direct Instagram Reel URLs SECOND (never invokes Gemini intent classifier)
    req = parse_telegram_message(stripped)
    if req is None:
        # 3. Plain text message (English, Hindi, or Marathi) -> Natural Language Gemini Intent Router
        return _handle_natural_language_message(
            stripped,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
        )

    return _handle_reel_request(
        req,
        stripped,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
        update_id=update_id,
    )


def run_polling(*, dry_run: bool = False, git_push: bool = False, max_items: int = 5) -> int:
    """Poll Telegram getUpdates, process authorized commands, voice notes & Reels, and persist state."""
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
        voice_obj = msg.get("voice") or msg.get("audio") or {}
        voice_file_id = str(voice_obj.get("file_id") or "").strip() if isinstance(voice_obj, dict) else ""
        voice_mime = str(voice_obj.get("mime_type") or "").strip() if isinstance(voice_obj, dict) else ""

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

        if voice_file_id and not text:
            record = handle_voice_message(
                voice_file_id,
                chat_id=allowed_chat_id,
                token=token,
                reply_to_message_id=int(msg_id) if msg_id is not None else None,
                dry_run=dry_run,
                git_push=git_push,
                update_id=uid,
                hinted_mime=voice_mime or None,
            )
        else:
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
        description="Interactive Telegram remote controller, Gemini AI assistant & Reel reposter for @theimpactstory"
    )
    parser.add_argument(
        "--message",
        default="",
        help="Optional direct message/command to process instead of polling getUpdates (e.g. '/status' or 'impact | https://... | note')",
    )
    parser.add_argument(
        "--voice-file-id",
        default="",
        help="Optional Telegram voice/audio file_id (defaults to VOICE_FILE_ID env var when set)",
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
    voice_file_id = (args.voice_file_id or os.getenv("VOICE_FILE_ID", "")).strip()

    if voice_file_id:
        record = handle_voice_message(
            voice_file_id,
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
            git_commit_and_push(paths, "Update manual Telegram voice bot metadata")
        if record and record.get("status") == "error":
            raise SystemExit(1)
        return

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
