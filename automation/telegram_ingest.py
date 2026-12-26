"""Interactive Telegram remote controller & Reel reposting pipeline for @theimpactstory & @culturegatha.

Polls Telegram Bot API (`getUpdates`) using TELEGRAM_BOT_TOKEN, strictly accepting
messages only from TELEGRAM_CHAT_ID.

Supported explicit commands & message formats (parsed first without invoking intent routing):
    impact | https://instagram.com/reel/... | optional note   (default if no prefix)
    gatha  | https://instagram.com/reel/... | optional note   (routes to @culturegatha)
    https://instagram.com/reel/...                            (defaults to @theimpactstory)
    /post <topic>                  — generate a branded @theimpactstory post draft (image + full caption) for review
    /post gatha <topic>            — generate a Marathi heritage Reel script + caption draft for @culturegatha (NO auto-publish)
    /caption <url_or_topic>        — generate & reply with ONLY the full ready-to-post @theimpactstory caption
    /caption gatha <url_or_topic>  — generate & reply with ONLY the full ready-to-post Marathi @culturegatha caption
    /slots [YYYY-MM-DD]            — show scheduled slots & queue for both @theimpactstory and @culturegatha
    /move <id> <HH:MM>             — reschedule an unpublished item in today's @theimpactstory publish.json
    /postnow <id>                  — publish a scheduled item from today's @theimpactstory publish.json immediately
    /hold [item]                   — hold today's scheduled publish.json items (all unpublished or specific item)
    /resume [item]                 — resume held items in today's publish.json back to planned
    /status [YYYY-MM-DD]           — show status for both @theimpactstory and @culturegatha
    /help                          — list all supported commands clearly

Natural Language Intent Router:
    Plain text messages in English, Hindi, or Marathi are classified via Gemini structured JSON
    into create_post, caption_only, status, slots, move_slot, post_now, hold, resume, help, or unknown.

Usage:
    python3 -m automation.telegram_ingest --git-push
    python3 -m automation.telegram_ingest --message "impact | https://instagram.com/reel/ABC/ | Heartwarming story" --dry-run
    python3 -m automation.telegram_ingest --message "gatha | https://instagram.com/reel/ABC/ | मकर संक्रांतीची कथा" --dry-run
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
    BRANDS_DIR,
    IST,
    LOCKED_IG_COMPOSIO_ACCOUNT,
    LOCKED_IG_USER_ID,
    LOCKED_IG_USERNAME,
    POSTS_DIR,
    REPO_BRANCH,
    REPO_ROOT,
    blob_github_url,
    clean_caption,
    get_series_for_date,
    load_brand_config,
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
from automation.telegram_alerts import build_daily_reminder_message

MANUAL_DIR = POSTS_DIR / "manual"
STATE_FILE = MANUAL_DIR / "state.json"

DEFAULT_TELEGRAM_BOT_MODE = "notifications_only"


def _is_notifications_only_mode() -> bool:
    """Return True unless TELEGRAM_BOT_MODE is explicitly set to 'interactive' / 'full' / 'ai_router'."""
    mode = (os.getenv("TELEGRAM_BOT_MODE") or DEFAULT_TELEGRAM_BOT_MODE).strip().lower()
    return mode not in ("interactive", "full", "ai_router")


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
    composio_account_id_env: str = ""
    composio_account_id: str = ""
    brand_config_name: str = ""


_DEFAULT_CULTUREGATHA_BRAND: dict[str, Any] = {
    "handle": "@culturegatha",
    "alias": "gatha",
    "ig_user_id": "41012951211653476",
    "composio_account_id": "instagram_honey-wince",
    "composio_account_alias": "culturegatha",
    "composio_account_id_env": "COMPOSIO_IG_ACCOUNT_ID_CULTUREGATHA",
    "language": "mr",
    "language_description": "simple spoken Marathi",
    "audience": "Marathi speakers aged 18-45 in Maharashtra, Konkan, Goa, and abroad",
    "format": "vertical_reel",
    "canvas": "1080x1920",
    "title_safe_area": "1080x1350",
    "target_duration_sec": [45, 75],
    "cadence": "3 reels per week starting 2027-01-04",
    "tagline": "संस्कृतीचा अभिमान, परंपरेचा सन्मान !",
    "colors": {
        "saffron_red": "#EC4D25",
        "deep_maroon": "#692011",
        "temple_brown": "#893B17",
        "marigold": "#F9D142",
        "parchment": "#F5E4C6",
        "night_brown": "#331108",
    },
    "fonts": {
        "title": "Baloo 2 ExtraBold",
        "title_alt": "Yatra One",
        "body": "Mukta",
    },
    "series": [
        "सणामागची गोष्ट",
        "महाराष्ट्राची गूढकथा",
        "विसरलेला सुवर्णकाळ",
        "संतांच्या गाथा",
    ],
    "launch_queue_jan_2027": [
        "Rajmata Jijau: the mother behind Swarajya (before 12 January)",
        "Why tilgul is given on Makar Sankranti",
        "Why black clothes are worn on Sankranti",
        "A temple in Maharashtra with an unexplained feature",
        "A fort story that school books skip",
        "A saint story from your region",
    ],
    "style_rules": [
        "Address viewers warmly as 'मंडळी' in simple spoken Marathi",
        "Hook: open with the most surprising fact immediately (no slow generic intros)",
        "Ending: ask one specific question to drive comments, then end card with tagline",
        "Accuracy: frame miracle accounts as belief ('अशी श्रद्धा आहे')",
        "Rights: never use TV serial clips or uncredited third-party footage; label realistic AI visuals",
        "Avoid political or caste disputes",
    ],
}


def get_culturegatha_brand_config() -> dict[str, Any]:
    """Load brands/culturegatha.json with resilient defaults if unavailable."""
    try:
        loaded = load_brand_config("culturegatha")
        if isinstance(loaded, dict):
            merged = dict(_DEFAULT_CULTUREGATHA_BRAND)
            merged.update(loaded)
            return merged
    except Exception as exc:
        print(f"[telegram_ingest] Could not load brands/culturegatha.json ({exc}); using defaults.")
    return dict(_DEFAULT_CULTUREGATHA_BRAND)


def _build_culturegatha_target() -> PageTarget:
    cfg = get_culturegatha_brand_config()
    handle = str(cfg.get("handle") or "@culturegatha").strip()
    if not handle.startswith("@"):
        handle = f"@{handle}"
    username = handle.lstrip("@").lower()
    alias = str(cfg.get("alias") or "gatha").strip().lower()
    env_var = str(cfg.get("composio_account_id_env") or "COMPOSIO_IG_ACCOUNT_ID_CULTUREGATHA").strip()
    acct_id = str(cfg.get("composio_account_id") or "").strip()
    ig_uid = str(cfg.get("ig_user_id") or "").strip()
    return PageTarget(
        key=alias,
        ig_user_id=ig_uid,
        ig_username=username,
        handle=handle,
        composio_account_id_env=env_var,
        composio_account_id=acct_id,
        brand_config_name="culturegatha",
    )


_IMPACT_TARGET = PageTarget(
    key="impact",
    ig_user_id=LOCKED_IG_USER_ID,
    ig_username=LOCKED_IG_USERNAME,
    handle=f"@{LOCKED_IG_USERNAME}",
    composio_account_id=LOCKED_IG_COMPOSIO_ACCOUNT,
)
_GATHA_TARGET = _build_culturegatha_target()

# Multi-account page registry (@theimpactstory default + @culturegatha)
PAGE_REGISTRY: dict[str, PageTarget] = {
    "impact": _IMPACT_TARGET,
    "theimpactstory": _IMPACT_TARGET,
    "@theimpactstory": _IMPACT_TARGET,
    "gatha": _GATHA_TARGET,
    "culturegatha": _GATHA_TARGET,
    "@culturegatha": _GATHA_TARGET,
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

    Supports `impact | <url> | <note>` (default) and `gatha | <url> | <note>`.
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
    before_text = cleaned[: m.start()].strip()
    after_text = cleaned[m.end() :].strip()

    # Allow clean leading alias without pipe, e.g. `gatha https://instagram.com/reel/... note`
    before_tokens = before_text.split()
    if len(before_tokens) == 1:
        cand_key = before_tokens[0].strip(":-").lower()
        if cand_key in PAGE_REGISTRY:
            note = re.sub(r"\s+", " ", after_text).strip(" -:\n\t")
            return ParsedRequest(page_key=cand_key, url=url, note=note)

    # Any extra text outside the URL becomes the optional note (defaults to impact)
    leftover = (before_text + " " + after_text).strip()
    leftover = re.sub(r"\s+", " ", leftover).strip(" -:\n\t")
    return ParsedRequest(page_key="impact", url=url, note=leftover)


def extract_brand_prefix(arg: str, *, default_key: str = "impact") -> tuple[PageTarget, str]:
    """Extract an optional leading page alias (`gatha` or `impact`) from a command argument.

    Examples:
        "gatha Why tilgul is given on Makar Sankranti" -> (_GATHA_TARGET, "Why tilgul is given on Makar Sankranti")
        "gatha | https://instagram.com/reel/ABC/"      -> (_GATHA_TARGET, "https://instagram.com/reel/ABC/")
        "Rural solar microgrids in Odisha"             -> (_IMPACT_TARGET, "Rural solar microgrids in Odisha")
    """
    cleaned = (arg or "").strip()
    if not cleaned:
        return resolve_page_target(default_key), ""

    if "|" in cleaned:
        first, rest = cleaned.split("|", 1)
        cand = first.strip().lower()
        if cand in PAGE_REGISTRY:
            return PAGE_REGISTRY[cand], rest.strip()

    m = re.match(r"^([^\s|:]+)(?:[:|]?\s+(.*))?$", cleaned, re.DOTALL)
    if m:
        first_tok = m.group(1).strip().lower()
        remainder = (m.group(2) or "").strip()
        if first_tok in PAGE_REGISTRY:
            return PAGE_REGISTRY[first_tok], remainder

    return resolve_page_target(default_key), cleaned


def resolve_page_target(page_key: str) -> PageTarget:
    key = (page_key or "impact").strip().lower()
    target = PAGE_REGISTRY.get(key)
    if not target:
        unique_targets: dict[str, PageTarget] = {}
        for p in PAGE_REGISTRY.values():
            unique_targets[p.key] = p
        supported = ", ".join(f"{k} ({v.handle})" for k, v in sorted(unique_targets.items()))
        raise IngestError(
            "validation",
            f"Unknown page key '{page_key}'. Supported page keys: {supported}.",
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


def _tg_log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[telegram_ingest {ts}Z] {msg}", flush=True)


def _probe_video_streams(path: Path) -> dict[str, Any]:
    """Return basic codec/duration metadata via ffprobe (empty dict if ffprobe unavailable)."""
    if not shutil.which("ffprobe"):
        return {}
    t0 = time.monotonic()
    _tg_log(f"SHELL START ffprobe {path.name} (timeout=30s)")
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
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        _tg_log(f"SHELL END ffprobe {path.name} rc={proc.returncode} in {time.monotonic() - t0:.2f}s")
        if proc.returncode != 0:
            return {}
        return json.loads(proc.stdout)
    except Exception as exc:
        _tg_log(f"SHELL END ffprobe {path.name} error={type(exc).__name__} in {time.monotonic() - t0:.2f}s")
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
            "-nostdin",
            "-y",
            "-i",
            str(src),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(dst),
        ]
        t0 = time.monotonic()
        _tg_log(f"SHELL START ffmpeg remux {src.name} (timeout=90s)")
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        _tg_log(f"SHELL END ffmpeg remux rc={res.returncode} in {time.monotonic() - t0:.2f}s")
        if res.returncode == 0 and dst.exists() and dst.stat().st_size > 10_000:
            return

    # Transcode cleanly to Instagram-compatible H.264 + AAC MP4
    crf = "26" if size_mb > 48.0 else "22"
    cmd = [
        ffmpeg_bin,
        "-nostdin",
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
    t0 = time.monotonic()
    _tg_log(f"SHELL START ffmpeg transcode {src.name} crf={crf} (timeout=90s)")
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    _tg_log(f"SHELL END ffmpeg transcode rc={res.returncode} in {time.monotonic() - t0:.2f}s")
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
        t0 = time.monotonic()
        _tg_log(f"SHELL START yt-dlp download (timeout=180s)")
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
        _tg_log(f"SHELL END yt-dlp download rc={proc.returncode} in {time.monotonic() - t0:.2f}s")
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
    t0 = time.monotonic()
    _tg_log("SHELL START yt-dlp metadata (timeout=90s)")
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    _tg_log(f"SHELL END yt-dlp metadata rc={proc.returncode} in {time.monotonic() - t0:.2f}s")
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
    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": 60_000, "retry_options": {"attempts": 2, "max_delay": 3.0}},
    )
    for chosen_model in models_to_try:
        t0 = time.monotonic()
        _tg_log(f"API START gemini_text model={chosen_model} (timeout=60s)")
        try:
            interaction = client.interactions.create(
                model=chosen_model,
                system_instruction=system_instruction,
                input=user_prompt,
                timeout=60.0,
            )
            raw_text = (interaction.output_text or "").strip()
            _tg_log(f"API END gemini_text model={chosen_model} chars={len(raw_text)} in {time.monotonic() - t0:.2f}s")
            if raw_text:
                return raw_text, chosen_model
        except Exception as exc:
            _tg_log(f"API END gemini_text model={chosen_model} failed in {time.monotonic() - t0:.2f}s ({type(exc).__name__}: {exc})")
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
    "page": {
        "type": "string",
        "enum": ["impact", "gatha", ""],
        "description": "Target Instagram page alias: 'gatha' if user mentions Culture Gatha / @culturegatha / gatha / Marathi heritage page; otherwise 'impact' (default @theimpactstory).",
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
    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": 60_000, "retry_options": {"attempts": 2, "max_delay": 3.0}},
    )
    last_err = ""
    for chosen_model in models_to_try:
        t0 = time.monotonic()
        _tg_log(f"API START gemini_json model={chosen_model} (timeout=60s)")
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
                timeout=60.0,
            )
            raw_text = (interaction.output_text or "").strip()
            _tg_log(f"API END gemini_json model={chosen_model} chars={len(raw_text)} in {time.monotonic() - t0:.2f}s")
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
            _tg_log(f"API END gemini_json model={chosen_model} failed in {time.monotonic() - t0:.2f}s ({last_err})")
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
    return f"""You are the full Gemini AI brain & Natural Language Intent Router for a multi-account Instagram Telegram remote-control bot managing:
- `impact` (@{LOCKED_IG_USERNAME} — The Impact Story, DEFAULT): India's CSR & social impact Instagram/Facebook page (English).
- `gatha` (@culturegatha — Culture Gatha): Marathi heritage storytelling vertical Reels page (simple spoken Marathi, Maharashtra's festivals, saints, rituals, forts, history).

Users communicate in English, Hindi (Devanagari or Hinglish), or Marathi (Devanagari or Romanized Marathi).{voice_block}

Today's date (IST): {today_ist}.
Standard scheduled item IDs in @theimpactstory publish.json:
- `p1`: 09:00 morning feed post / carousel
- `p2`: 13:00 midday card
- `story_mid`: 16:30 afternoon interactive story (poll/quiz/tip/question/recap)
- `reel`: 19:00 evening Reel video
- `story`: 20:30 evening NEW REEL story

Set `page` to `"gatha"` ONLY if the user explicitly mentions `gatha`, `Culture Gatha`, `@culturegatha`, or `संस्कृती गाथा` / Marathi heritage page; otherwise set `page` to `"impact"` (default).

Classify the user's request into EXACTLY ONE `action` and extract relevant fields:
1. `create_post` -> user asks to create, make, draft, or prepare a new post/script on a topic.
   - Extract `topic` cleanly (remove command wrappers like "par post banao" / "वर पोस्ट बनवा" and page name prefix; keep Marathi/English subject intact).
2. `caption_only` -> user ONLY wants a caption written for a topic or URL (no image, no publishing).
   - Extract `topic_or_url`.
3. `publish_reel` -> user asks to repost/download/publish an Instagram Reel URL.
   - Extract `url` (exact Instagram URL if present) and optional `note`.
4. `status` -> user asks for today's status, progress, what has posted, or what's pending.
5. `slots` -> user asks to see today's schedule, slot timings, or lineup.
6. `move_slot` -> user asks to move, shift, or reschedule a scheduled item to a different IST time.
   - Extract `id` (`p1`, `p2`, `story_mid`, `reel`, `story`) and `time_hhmm` in 24-hour `HH:MM` IST format (convert AM/PM or Hindi/Marathi time phrases like "शाम 7:30" / "संध्याकाळी 8" -> "19:30" / "20:00"). Leave empty string if unspecified.
7. `post_now` -> user asks to publish/post an already-scheduled item from today's queue immediately / right now.
   - Extract `id` (`p1`, `p2`, `story_mid`, `reel`, `story`). Leave empty string if unspecified.
8. `hold` -> user asks to pause, stop, or hold today's auto-publishing (all or a specific item `id`).
9. `resume` -> user asks to resume, unpause, or restart today's auto-publishing (all or a specific item `id`).
10. `ask_gemini` -> user asks a general question, wants brainstorming, content ideas, Reel hooks, CSR campaign or Marathi heritage strategy, hashtag ideas, growth advice, or conversational help.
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
    raw_page = str(parsed.get("page") or "").strip().lower()
    page = PAGE_REGISTRY[raw_page].key if raw_page in PAGE_REGISTRY else "impact"
    return {
        "action": action,
        "page": page,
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
        client = genai.Client(api_key=api_key, http_options={"timeout": 60_000})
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


def _build_gatha_brand_prompt_block(brand: dict[str, Any]) -> str:
    """Format brands/culturegatha.json guidelines into a concise Gemini prompt block."""
    handle = brand.get("handle", "@culturegatha")
    audience = brand.get("audience", "Marathi speakers aged 18-45 in Maharashtra, Konkan, Goa, and abroad")
    dur = brand.get("target_duration_sec") or [45, 75]
    tagline = brand.get("tagline", "संस्कृतीचा अभिमान, परंपरेचा सन्मान !")
    series_list = brand.get("series") or []
    rules_list = brand.get("style_rules") or []
    series_str = ", ".join(str(s) for s in series_list)
    rules_str = "\n".join(f"   - {r}" for r in rules_list)
    return (
        f"BRAND PROFILE ({handle} — Culture Gatha):\n"
        f"- Language: Simple spoken Marathi (mr, Devanagari script)\n"
        f"- Audience: {audience}\n"
        f"- Format: {brand.get('format', 'vertical_reel')} ({brand.get('canvas', '1080x1920')}, "
        f"title safe area {brand.get('title_safe_area', '1080x1350')}, target duration {dur[0]}-{dur[-1]}s)\n"
        f"- Series pillars: {series_str}\n"
        f"- End-card tagline: \"{tagline}\"\n"
        f"- Mandatory style rules:\n{rules_str}"
    )


def answer_with_gemini(
    question: str,
    *,
    reply_language: str = "English",
    target: PageTarget | None = None,
) -> tuple[str, str]:
    """Answer general questions, content brainstorming, or growth strategy chats directly via Gemini."""
    lang = (reply_language or "English").strip() or "English"
    if target is not None and target.key == "gatha":
        brand = get_culturegatha_brand_config()
        brand_block = _build_gatha_brand_prompt_block(brand)
        system_instruction = f"""You are the warm, sharp AI creative strategist and Marathi heritage storytelling assistant for {target.handle} (Culture Gatha).

{brand_block}

GUIDELINES:
- Give practical, crisp, actionable, authentic answers tailored to Marathi heritage vertical Reels, Maharashtra's festivals, saints, rituals, forts, and forgotten history.
- Respect all Culture Gatha style rules (warm 'मंडळी' storyteller voice, surprising-fact hooks, belief framing 'अशी श्रद्धा आहे' for miracle accounts, one specific ending question, no political/caste disputes, strict rights hygiene).
- Reply cleanly in {lang} (prefer simple spoken Marathi if the user asked in Marathi, or clear English if asked in English).
- Keep formatting super clean and readable in Telegram (short paragraphs or bullet points, no markdown tables).
- Never invent fake historical facts or claim you published anything to Instagram."""
    else:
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


def _generate_gatha_reel_caption(
    *,
    note: str,
    video_meta: dict[str, Any],
    source_url: str,
    target: PageTarget,
) -> tuple[str, str]:
    """Generate a Marathi heritage Instagram Reel caption for @culturegatha using brands/culturegatha.json."""
    brand = get_culturegatha_brand_config()
    tagline = str(brand.get("tagline") or "संस्कृतीचा अभिमान, परंपरेचा सन्मान !").strip()
    brand_block = _build_gatha_brand_prompt_block(brand)

    title = str(video_meta.get("title") or "").strip()
    description = str(video_meta.get("description") or "").strip()[:1200]
    uploader = str(video_meta.get("uploader") or "").strip()

    system_instruction = f"""You are the Marathi heritage storyteller voice of {target.handle} (Culture Gatha).

{brand_block}

WRITE ONE READY-TO-POST MARATHI INSTAGRAM REEL CAPTION FOLLOWING THESE STRICT RULES:
1. LANGUAGE & TONE: Simple spoken Marathi (Devanagari). Warm, proud, respectful storyteller addressing viewers as 'मंडळी'. Zero political or caste disputes.
2. STRUCTURE:
   - Line 1 (HOOK): Open immediately with the most surprising fact (no slow generic intros like "आज आपण पाहणार आहोत..."), warmly addressing 'मंडळी'.
   - Body: 2 to 4 crisp, easy-to-read lines in simple spoken Marathi explaining the heritage story, ritual, festival, fort, or saint behind the Reel. Use the owner's note as the primary angle if provided.
   - Accuracy / Belief Framing: If any miracle, supernatural detail, or folklore is mentioned, ALWAYS frame it respectfully as belief (e.g., 'अशी श्रद्धा आहे' / 'अशी लोकश्रद्धा आहे'), never as proven fact.
   - Ending Question: Ask ONE specific question to drive comments (no generic "like share subscribe").
   - Tagline line: Include the brand tagline: {tagline}
   - Hashtags: 6 to 8 relevant Marathi & heritage hashtags on the last line, always starting with #CultureGatha #मराठीसंस्कृती #महाराष्ट्र.
3. FORBIDDEN LINES (CRITICAL OWNER RULE):
   - NEVER write "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", "Representative photo", or "Representative footage".
   - NEVER paste raw URLs into the caption.
   - Do NOT invent fake dates, statistics, or historical claims that aren't verified or present in context.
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
            "Write a short, warm, proud spoken-Marathi heritage Reel caption addressing 'मंडळी' without inventing specific unverified names or dates."
        )

    user_prompt = (
        f"Craft a fresh, original spoken-Marathi Instagram Reel caption for {target.handle} based on the context below. "
        "Rewrite completely in our warm 'मंडळी' heritage storyteller voice.\n\n"
        + "\n\n".join(context_parts)
    )

    raw_text, chosen_model = _call_gemini_text(system_instruction, user_prompt)
    if raw_text:
        cleaned = clean_caption(_strip_code_fences(raw_text).strip('"').strip())
        if cleaned:
            return cleaned[:2100], chosen_model

    lead = note or title or "महाराष्ट्राच्या या परंपरेमागची गोष्ट तुम्हाला माहिती आहे का?"
    fallback = clean_caption(
        f"🚩 मंडळी, {lead}\n\n"
        "आपल्या संस्कृतीतील अशा प्रत्येक परंपरेमागे एक खास अर्थ आणि पिढ्यान्‌पिढ्या चालत आलेली लोककथा असते — अशी श्रद्धा आहे.\n\n"
        "तुमच्या गावात किंवा भागात ही परंपरा कशी साजरी केली जाते? कमेंटमध्ये नक्की सांगा!\n\n"
        f"{tagline}\n\n"
        "#CultureGatha #मराठीसंस्कृती #महाराष्ट्र #MarathiHeritage #परंपरा #इतिहास #MaharashtraCulture"
    )
    return fallback[:2100], "fallback"


def generate_warm_caption(
    *,
    note: str,
    video_meta: dict[str, Any],
    source_url: str,
    target: PageTarget,
) -> tuple[str, str]:
    """Generate a Reel caption via Gemini API routed by target brand (@theimpactstory or @culturegatha).

    Returns (caption, model_used). Strictly strips any Source/Representative lines.
    """
    if target.key == "gatha":
        return _generate_gatha_reel_caption(
            note=note,
            video_meta=video_meta,
            source_url=source_url,
            target=target,
        )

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
    """Generate a ready-to-post caption for a given topic routed by brand (@theimpactstory or @culturegatha)."""
    clean_topic = (topic or "").strip()

    if target.key == "gatha":
        brand = get_culturegatha_brand_config()
        tagline = str(brand.get("tagline") or "संस्कृतीचा अभिमान, परंपरेचा सन्मान !").strip()
        brand_block = _build_gatha_brand_prompt_block(brand)

        system_instruction = f"""You are the Marathi heritage storyteller voice of {target.handle} (Culture Gatha).

{brand_block}

WRITE ONE READY-TO-POST MARATHI INSTAGRAM REEL CAPTION FOLLOWING THESE STRICT RULES:
1. LANGUAGE & TONE: Simple spoken Marathi (Devanagari). Warm, proud, respectful storyteller addressing viewers as 'मंडळी'. Avoid political or caste disputes completely.
2. STRUCTURE:
   - Line 1 (HOOK): Open IMMEDIATELY with the most surprising fact about the topic, addressing 'मंडळी' (no slow generic intros).
   - Body: 2 to 4 crisp, engaging short paragraphs in simple spoken Marathi explaining the heritage, ritual, festival, fort, or saint story.
   - Belief Framing (ACCURACY): Frame any miracle, supernatural, or mythological accounts respectfully as belief ('अशी श्रद्धा आहे' / 'अशी लोकश्रद्धा आहे').
   - Ending: Ask ONE specific question to drive comments.
   - Tagline: End with "{tagline}".
   - Hashtags: 6 to 8 relevant hashtags on the last line, always starting with #CultureGatha #मराठीसंस्कृती #महाराष्ट्र.
3. FORBIDDEN LINES:
   - NEVER write "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", "Representative photo", or "Representative footage".
   - NEVER paste raw URLs or invent fake historical statistics/dates.
4. OUTPUT ONLY THE FINAL READY-TO-POST MARATHI CAPTION TEXT (no markdown fences, no preamble, no quotes)."""

        user_prompt = (
            f"Write a fresh, complete, ready-to-post spoken-Marathi Instagram Reel caption for {target.handle} on this topic:\n\n"
            f"TOPIC: {clean_topic}"
        )

        raw_text, chosen_model = _call_gemini_text(system_instruction, user_prompt)
        if raw_text:
            cleaned = clean_caption(_strip_code_fences(raw_text).strip('"').strip())
            if cleaned:
                return cleaned[:2100], chosen_model

        fallback = clean_caption(
            f"🚩 मंडळी, {clean_topic} — यामागची रंजक गोष्ट तुम्हाला माहिती आहे का?\n\n"
            "महाराष्ट्राच्या समृद्ध परंपरेत अशा अनेक कथा दडलेल्या आहेत, ज्या आपल्या संस्कृतीची ओळख जपतात — अशी श्रद्धा आहे.\n\n"
            "तुम्ही या परंपरेबद्दल तुमच्या घरात कोणती गोष्ट ऐकली आहे? कमेंटमध्ये नक्की सांगा!\n\n"
            f"{tagline}\n\n"
            "#CultureGatha #मराठीसंस्कृती #महाराष्ट्र #MarathiHeritage #सणामागचीगोष्ट #परंपरा #MaharashtraCulture"
        )
        return fallback[:2100], "fallback"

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


def generate_gatha_script_draft(topic: str, target: PageTarget) -> tuple[dict[str, Any], str]:
    """Generate a structured Marathi vertical Reel script + ready-to-post caption using brands/culturegatha.json."""
    clean_topic = (topic or "").strip()
    brand = get_culturegatha_brand_config()
    tagline = str(brand.get("tagline") or "संस्कृतीचा अभिमान, परंपरेचा सन्मान !").strip()
    series_list = list(brand.get("series") or ["सणामागची गोष्ट", "महाराष्ट्राची गूढकथा", "विसरलेला सुवर्णकाळ", "संतांच्या गाथा"])
    dur = brand.get("target_duration_sec") or [45, 75]
    brand_block = _build_gatha_brand_prompt_block(brand)

    system_instruction = f"""You are the senior Marathi heritage Reel scriptwriter and creative producer for {target.handle} (Culture Gatha).

{brand_block}

Return ONLY valid JSON (no markdown fences, no extra commentary) with these exact keys:
{{
  "series": "Exact match from {json.dumps(series_list, ensure_ascii=False)}",
  "cover_title": "Short bold Marathi title (2-5 words, fits central 1080x1350 safe area)",
  "cover_subtitle": "One crisp Marathi subtitle line",
  "hook": "0-3 sec spoken opening line in simple Marathi starting IMMEDIATELY with the most surprising fact and addressing 'मंडळी' (NO slow generic intro)",
  "script_body": "Full spoken Marathi narration for a {dur[0]}-{dur[-1]} second vertical Reel in short, natural spoken chunks. Frame any miracle/supernatural/folklore accounts strictly as belief ('अशी श्रद्धा आहे' / 'अशी लोकश्रद्धा आहे').",
  "ending_question": "ONE specific, engaging question in simple Marathi to drive comments",
  "end_card": "{tagline}",
  "visual_notes": "Concise visual/footage cues (real ritual footage, temple architecture, old-manuscript textures; explicitly note to label realistic AI visuals and NEVER use TV serial clips or uncredited third-party footage)",
  "caption": "Complete ready-to-post spoken-Marathi Instagram Reel caption: surprising-fact hook addressing 'मंडळी', 2-4 crisp body lines with belief framing ('अशी श्रद्धा आहे' where applicable), ONE specific ending question, '{tagline}', and 6-8 hashtags starting with #CultureGatha #मराठीसंस्कृती #महाराष्ट्र."
}}

STRICT RULES:
- Simple spoken Marathi (Devanagari), warm & respectful storyteller addressing 'मंडळी'.
- Avoid political or caste disputes completely.
- Never invent fake historical dates or unverified claims as fact.
- NEVER include "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", or "Representative photo/footage" anywhere."""

    user_prompt = (
        f"Draft a complete {dur[0]}-{dur[-1]}s Marathi vertical Reel script and ready-to-post caption for {target.handle} "
        f"on this topic:\n\nTOPIC: {clean_topic}"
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
                print(f"[telegram_ingest] Could not parse /post gatha JSON from {chosen_model}: {exc}")

    if parsed:
        series = str(parsed.get("series") or series_list[0]).strip()
        cover_title = str(parsed.get("cover_title") or clean_topic).strip()
        cover_subtitle = str(parsed.get("cover_subtitle") or "").strip()
        hook = str(parsed.get("hook") or "").strip()
        script_body = str(parsed.get("script_body") or "").strip()
        ending_question = str(parsed.get("ending_question") or "").strip()
        end_card = str(parsed.get("end_card") or tagline).strip() or tagline
        visual_notes = str(parsed.get("visual_notes") or "").strip()
        caption = clean_caption(str(parsed.get("caption") or "").strip())
        if not caption:
            caption, _ = generate_topic_caption(clean_topic, target)
        if not hook:
            hook = f"मंडळी, {clean_topic} — यामागचं एक थक्क करणारं सत्य तुम्हाला माहिती आहे का?"
        if not script_body:
            script_body = (
                "आपल्या महाराष्ट्राच्या परंपरेत प्रत्येक गोष्टीमागे खास इतिहास आणि लोकसंस्कृती दडलेली आहे. "
                "अशी श्रद्धा आहे की या परंपरेतून समाज एकत्र येतो आणि आपला वारसा पुढच्या पिढीपर्यंत पोहोचतो."
            )
        if not ending_question:
            ending_question = "तुमच्या भागात किंवा घरात या परंपरेबद्दल कोणती खास गोष्ट सांगितली जाते? कमेंटमध्ये नक्की सांगा!"
        if not visual_notes:
            visual_notes = (
                "Real ritual/temple/heritage footage or old-manuscript textures with parchment border; "
                "label any realistic AI visuals clearly; never use TV serial clips or uncredited footage."
            )
        return (
            {
                "series": series,
                "cover_title": cover_title,
                "cover_subtitle": cover_subtitle,
                "hook": hook,
                "script_body": script_body,
                "ending_question": ending_question,
                "end_card": end_card,
                "visual_notes": visual_notes,
                "caption": caption[:2100],
            },
            chosen_model,
        )

    caption, cap_model = generate_topic_caption(clean_topic, target)
    return (
        {
            "series": series_list[0],
            "cover_title": clean_topic[:60],
            "cover_subtitle": "महाराष्ट्राच्या परंपरेमागची गोष्ट",
            "hook": f"मंडळी, {clean_topic} — यामागची एक आश्चर्यकारक गोष्ट तुम्हाला माहिती आहे का?",
            "script_body": (
                "महाराष्ट्राच्या सण, परंपरा आणि इतिहासात अशा अनेक कथा आहेत ज्या आपण लहानपणापासून ऐकतो, "
                "पण त्यामागचा खरा अर्थ फार कमी लोकांना माहिती असतो.\n\n"
                "अशी श्रद्धा आहे की या प्रथेमागे आपल्या पूर्वजांचा निसर्ग, ऋतू आणि समाजाशी असलेला खोल संबंध दडलेला आहे."
            ),
            "ending_question": "तुमच्या गावात किंवा घरात ही परंपरा कशी पाळली जाते? कमेंटमध्ये नक्की सांगा!",
            "end_card": tagline,
            "visual_notes": (
                "Parchment frame around licensed heritage/ritual visuals or clearly labelled AI artwork "
                "(1080x1920, title inside 1080x1350 safe area); never use TV serial clips."
            ),
            "caption": caption,
        },
        cap_model,
    )


def create_gatha_post_draft(
    topic: str,
    *,
    dry_run: bool = False,
    git_push: bool = False,
    source_update_id: int | None = None,
) -> dict[str, Any]:
    """Generate a Marathi vertical Reel script + caption draft for @culturegatha (NEVER auto-publishes)."""
    target = resolve_page_target("gatha")
    brand = get_culturegatha_brand_config()
    draft, model_used = generate_gatha_script_draft(topic, target)

    ts_name, out_dir = make_timestamp_folder()
    script_path = out_dir / "script.md"
    meta_path = out_dir / "meta.json"
    rel_script = f"posts/manual/{ts_name}/script.md"
    github_url = blob_github_url(rel_script)

    dur = brand.get("target_duration_sec") or [45, 75]
    script_md = "\n".join(
        [
            f"# {target.handle} Reel Script Draft — {topic}",
            "",
            f"- **Series:** {draft['series']}",
            f"- **Format:** {brand.get('format', 'vertical_reel')} ({brand.get('canvas', '1080x1920')}, title safe {brand.get('title_safe_area', '1080x1350')}, {dur[0]}–{dur[-1]}s)",
            f"- **Cover Title:** {draft['cover_title']}",
            f"- **Cover Subtitle:** {draft['cover_subtitle']}" if draft.get("cover_subtitle") else "",
            f"- **Model:** {model_used}",
            "",
            "## Hook (0–3s)",
            draft["hook"],
            "",
            "## Narration Script (Spoken Marathi)",
            draft["script_body"],
            "",
            "## Ending Question",
            draft["ending_question"],
            "",
            "## End Card",
            draft["end_card"],
            "",
            "## Visual & Rights Notes",
            draft["visual_notes"],
            "",
            "## Ready-to-Post Caption",
            draft["caption"],
            "",
        ]
    )
    script_path.write_text(script_md, encoding="utf-8")

    record: dict[str, Any] = {
        "type": "post_draft",
        "timestamp": ts_name,
        "received_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "update_id": source_update_id,
        "page_key": target.key,
        "target_handle": target.handle,
        "language": brand.get("language", "mr"),
        "format": brand.get("format", "vertical_reel"),
        "canvas": brand.get("canvas", "1080x1920"),
        "title_safe_area": brand.get("title_safe_area", "1080x1350"),
        "target_duration_sec": dur,
        "topic": topic,
        "series": draft["series"],
        "cover_title": draft["cover_title"],
        "cover_subtitle": draft.get("cover_subtitle", ""),
        "hook": draft["hook"],
        "script_body": draft["script_body"],
        "ending_question": draft["ending_question"],
        "end_card": draft["end_card"],
        "visual_notes": draft["visual_notes"],
        "caption": draft["caption"],
        "caption_model": model_used,
        "local_path": rel_script,
        "github_blob_url": github_url,
        "status": "draft",
        "published": False,
    }
    meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if git_push and not dry_run:
        git_commit_and_push(
            [script_path, meta_path],
            f"Add Telegram @culturegatha script draft {ts_name}",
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

    # 4. Publish directly to the resolved Instagram account via Composio Connect MCP
    consumer_key = os.getenv("COMPOSIO_CONSUMER_KEY", "").strip()
    if not consumer_key:
        raise IngestError("publish", "Missing COMPOSIO_CONSUMER_KEY secret — cannot publish to Instagram.")

    publisher_kwargs: dict[str, Any] = {}
    if target.composio_account_id_env:
        account_val = (
            os.getenv(target.composio_account_id_env, "").strip()
            or target.composio_account_id
        )
        if not account_val:
            raise IngestError(
                "publish",
                f"Missing {target.composio_account_id_env} secret — cannot publish to {target.handle}. "
                "Add it in GitHub Actions Secrets first.",
            )
        if account_val.isdigit():
            publisher_kwargs = {
                "ig_user_id": account_val,
                "ig_username": target.ig_username,
                "ig_account": target.composio_account_id or None,
            }
        else:
            publisher_kwargs = {
                "ig_user_id": target.ig_user_id or "me",
                "ig_username": target.ig_username,
                "ig_account": account_val,
            }

    try:
        publisher = ComposioPublisher(consumer_key, **publisher_kwargs)
        publisher.verify_ig_page_lock()
        record["target_ig_user_id"] = publisher.ig_user_id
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
        raise IngestError("instagram_publish", f"Composio/Instagram publish failed for {target.handle}: {exc}") from exc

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


def _format_gatha_post_draft_reply(record: dict[str, Any]) -> str:
    """Format the `/post gatha <topic>` Marathi Reel script + caption draft for Telegram review."""
    github_link = str(record.get("github_blob_url") or blob_github_url(record["local_path"]))
    dur = record.get("target_duration_sec") or [45, 75]
    subtitle_line = f"\nCover Subtitle: {record['cover_subtitle']}" if record.get("cover_subtitle") else ""
    return (
        f"🚩 Marathi Reel Script Draft Ready ({record['target_handle']} — NOT published)\n\n"
        f"Topic: {record.get('topic', '')}\n"
        f"Series: {record.get('series', '')}\n"
        f"Format: Vertical Reel ({record.get('canvas', '1080x1920')}, safe {record.get('title_safe_area', '1080x1350')}, {dur[0]}–{dur[-1]}s)\n"
        f"Cover Title: {record.get('cover_title', '')}{subtitle_line}\n"
        f"GitHub: {github_link}\n"
        f"Model: {record.get('caption_model', 'gemini')}\n\n"
        f"🎣 Hook (0–3s):\n{record.get('hook', '')}\n\n"
        f"🎙️ Spoken Marathi Script:\n{record.get('script_body', '')}\n\n"
        f"💬 Ending Question:\n{record.get('ending_question', '')}\n\n"
        f"🏷️ End Card: {record.get('end_card', '')}\n\n"
        f"🎬 Visual & Rights Notes:\n{record.get('visual_notes', '')}\n\n"
        f"Caption:\n{str(record.get('caption') or '').strip()}"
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
    heading = intro or f"🤖 @{LOCKED_IG_USERNAME} & @culturegatha Gemini AI Remote Controller"
    return (
        f"{heading}\n\n"
        "Use slash commands, send a voice note, or message me in plain English, Hindi, or Marathi — "
        "including content ideas, strategy questions, or brainstorming!\n\n"
        "Supported accounts:\n"
        f"• impact -> @{LOCKED_IG_USERNAME} (default)\n"
        "• gatha  -> @culturegatha (Marathi heritage Reels)\n\n"
        "Supported commands & actions:\n"
        "• impact | <reel_url> | <optional_note>  (or plain <reel_url>)\n"
        "  Download Reel, write Gemini caption, and publish to @theimpactstory.\n\n"
        "• gatha | <reel_url> | <optional_note>\n"
        "  Download Reel, write Marathi heritage Gemini caption, and publish to @culturegatha.\n\n"
        "• /post <topic>  |  /post gatha <topic>\n"
        "  Draft a branded @theimpactstory post (image + caption) or a @culturegatha Marathi Reel script + caption (NEVER auto-publishes).\n\n"
        "• /caption <url_or_topic>  |  /caption gatha <url_or_topic>\n"
        "  Generate and reply with ONLY the full ready-to-post caption (no publishing).\n\n"
        "• /slots [YYYY-MM-DD]\n"
        "  Show scheduled slots & upcoming queue for both @theimpactstory and @culturegatha.\n\n"
        "• /move <id> <HH:MM>\n"
        "  Reschedule an unpublished item in today's @theimpactstory publish.json (e.g. /move reel 19:30).\n\n"
        "• /postnow <id>\n"
        "  Publish a scheduled item from today's @theimpactstory publish.json immediately (e.g. /postnow p1).\n\n"
        "• /hold [item]  &  /resume [item]\n"
        "  Pause or resume today's @theimpactstory auto-publishing (default: all unpublished; optional: p1, p2, story_mid, reel, story).\n\n"
        "• /status [YYYY-MM-DD]\n"
        "  Show current status for both @theimpactstory and @culturegatha.\n\n"
        "• /ai <creative_request>  (or send any natural-language message / voice note)\n"
        "  Gemini Function Calling AI Router — automatically generates voiceovers, visuals, overlays (post/banner/PiP/jacket/story), subtitled Reels, and sends previews here (only publishes when you explicitly approve).\n\n"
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


def _parse_date_and_page_arg(arg: str) -> tuple[dt.date, str | None]:
    """Parse optional `[YYYY-MM-DD]` and optional page alias (`impact`/`gatha`) for /status and /slots."""
    target_date = dt.datetime.now(IST).date()
    page_filter: str | None = None
    tokens = [t.strip() for t in (arg or "").split() if t.strip()]
    for tok in tokens:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            try:
                target_date = dt.date.fromisoformat(tok)
                continue
            except ValueError as exc:
                raise IngestError("validation", f"Invalid date '{tok}'. Use YYYY-MM-DD.") from exc
        low = tok.lower()
        if low in PAGE_REGISTRY:
            page_filter = PAGE_REGISTRY[low].key
    return target_date, page_filter


def _load_manual_page_activity(page_key: str, target_date: dt.date) -> dict[str, Any]:
    """Summarize manual Reels & drafts recorded under posts/manual/*/meta.json for a given page_key."""
    date_compact = target_date.strftime("%Y%m%d")
    published_today = 0
    drafts_today = 0
    failed_today = 0
    total_published = 0
    total_drafts = 0
    latest_entry: dict[str, Any] | None = None

    if MANUAL_DIR.exists():
        for meta_file in sorted(MANUAL_DIR.glob("*/meta.json")):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            pkey = str(data.get("page_key") or "impact").strip().lower()
            if pkey != page_key:
                continue
            status = str(data.get("status") or "").strip().lower()
            ts = str(data.get("timestamp") or meta_file.parent.name)
            is_today = ts.startswith(date_compact)
            if status == "published":
                total_published += 1
                if is_today:
                    published_today += 1
            elif status == "draft":
                total_drafts += 1
                if is_today:
                    drafts_today += 1
            elif status in ("error", "publish_failed"):
                if is_today:
                    failed_today += 1
            latest_entry = data

    return {
        "published_today": published_today,
        "drafts_today": drafts_today,
        "failed_today": failed_today,
        "total_published": total_published,
        "total_drafts": total_drafts,
        "latest": latest_entry,
    }


def _build_impact_status_section(target_date: dt.date) -> str:
    """Build the @theimpactstory schedule status block for target_date."""
    now_ist = dt.datetime.now(IST)
    date_str = target_date.isoformat()
    pub_file = POSTS_DIR / date_str / "publish.json"

    header = f"📅 @{LOCKED_IG_USERNAME} (impact) — {date_str} ({now_ist.strftime('%H:%M IST')})"
    if not pub_file.exists():
        slot_lines = [f"• {slot} IST — not scheduled (no publish.json)" for slot in DEFAULT_SCHEDULE_SLOTS]
        return f"{header}\n" + "\n".join(slot_lines) + f"\nMissing file: posts/{date_str}/publish.json"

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

    lines: list[str] = [header]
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


def _build_culturegatha_status_section(target_date: dt.date, *, include_queue: bool = False) -> str:
    """Build the @culturegatha status & cadence/queue block for target_date."""
    brand = get_culturegatha_brand_config()
    handle = str(brand.get("handle") or "@culturegatha")
    alias = str(brand.get("alias") or "gatha")
    env_var = str(brand.get("composio_account_id_env") or "COMPOSIO_IG_ACCOUNT_ID_CULTUREGATHA")
    cadence = str(brand.get("cadence") or "3 reels per week starting 2027-01-04")
    dur = brand.get("target_duration_sec") or [45, 75]
    date_str = target_date.isoformat()

    acct_val = os.getenv(env_var, "").strip() or str(brand.get("composio_account_id") or "").strip()
    acct_status = (
        f"✅ configured ({acct_val})"
        if acct_val
        else f"⚠️ not set (add GitHub Secret {env_var})"
    )

    lines: list[str] = [f"🚩 {handle} ({alias}) — {date_str}"]

    # Support future scheduled publish.json under posts/culturegatha/<YYYY-MM-DD>/publish.json
    gatha_pub_file = POSTS_DIR / "culturegatha" / date_str / "publish.json"
    if gatha_pub_file.exists():
        try:
            doc = json.loads(gatha_pub_file.read_text(encoding="utf-8"))
            for item in doc.get("items") or []:
                norm_status = _normalize_slot_status(item)
                icon = _status_icon(norm_status)
                slot = str(item.get("slot") or "?")
                item_id = item.get("id", "?")
                itype = item.get("type", "reel")
                entry = f"{icon} {slot} IST · {item_id} ({itype}) — {norm_status}"
                ig_link = (item.get("permalinks") or {}).get("instagram")
                if norm_status == "published" and ig_link:
                    entry += f"\n   IG: {ig_link}"
                lines.append(entry)
        except Exception as exc:
            lines.append(f"⚠️ Could not parse posts/culturegatha/{date_str}/publish.json: {exc}")
    else:
        lines.append(f"• Account ({env_var}): {acct_status}")
        lines.append(f"• Cadence: {cadence} (vertical Reel, {dur[0]}–{dur[-1]}s)")

    activity = _load_manual_page_activity(alias, target_date)
    lines.append(
        f"• Activity ({date_str}): {activity['published_today']} published, "
        f"{activity['drafts_today']} draft(s)"
        + (f", {activity['failed_today']} failed" if activity["failed_today"] else "")
        + f" (all-time: {activity['total_published']} published, {activity['total_drafts']} draft(s))"
    )
    latest = activity.get("latest")
    if isinstance(latest, dict):
        latest_status = latest.get("status", "?")
        latest_ts = latest.get("timestamp", "?")
        latest_topic = str(latest.get("topic") or latest.get("note") or latest.get("source_url") or "")[:70]
        latest_link = latest.get("permalink") or latest.get("github_blob_url") or ""
        summary = f"• Latest: [{latest_status}] {latest_ts}"
        if latest_topic:
            summary += f" — {latest_topic}"
        lines.append(summary)
        if latest_link:
            lines.append(f"   Link: {latest_link}")

    if include_queue:
        queue = list(brand.get("launch_queue_jan_2027") or [])
        series = list(brand.get("series") or [])
        if series:
            lines.append("• Series: " + " · ".join(str(s) for s in series))
        if queue:
            lines.append("• Jan 2027 Launch Queue:")
            for idx, item_topic in enumerate(queue, start=1):
                lines.append(f"   {idx}. {item_topic}")

    return "\n".join(lines)


def _build_schedule_status_report(target_date: dt.date, *, page_filter: str | None = None) -> str:
    """Build a Telegram-friendly status report for both @theimpactstory and @culturegatha."""
    if page_filter == "impact":
        return _build_impact_status_section(target_date)
    if page_filter == "gatha":
        return _build_culturegatha_status_section(target_date, include_queue=False)
    impact_block = _build_impact_status_section(target_date)
    gatha_block = _build_culturegatha_status_section(target_date, include_queue=False)
    return f"{impact_block}\n\n{'─' * 24}\n\n{gatha_block}"


def _build_slots_report(target_date: dt.date, *, page_filter: str | None = None) -> str:
    """Build a schedule/slots lineup view for both @theimpactstory and @culturegatha with quick hints."""
    if page_filter == "impact":
        report = _build_impact_status_section(target_date)
    elif page_filter == "gatha":
        report = _build_culturegatha_status_section(target_date, include_queue=True)
    else:
        impact_block = _build_impact_status_section(target_date)
        gatha_block = _build_culturegatha_status_section(target_date, include_queue=True)
        report = f"{impact_block}\n\n{'─' * 24}\n\n{gatha_block}"
    return (
        f"{report}\n\n"
        "Quick controls:\n"
        "• Reschedule (@theimpactstory): /move <id> <HH:MM>  (e.g. /move reel 19:30)\n"
        "• Publish now (@theimpactstory): /postnow <id>  (e.g. /postnow p1)\n"
        "• Pause / Resume: /hold [id]  or  /resume [id]\n"
        "• Draft @culturegatha Reel: /post gatha <topic>  |  /caption gatha <topic_or_url>\n"
        "• Repost Reel: impact | <url> | <note>  or  gatha | <url> | <note>"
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
    default_page_key: str = "impact",
) -> dict[str, Any]:
    target, cleaned_arg = extract_brand_prefix(arg, default_key=default_page_key)
    if not cleaned_arg:
        usage = (
            "⚠️ Please provide a Reel URL or topic after /caption.\n\n"
            "Examples:\n"
            "• /caption https://instagram.com/reel/...\n"
            "• /caption Tata Trusts solar microgrids in rural Odisha\n"
            "• /caption gatha Why tilgul is given on Makar Sankranti\n"
            "• /caption gatha https://instagram.com/reel/..."
        )
        update_or_send_telegram_message(
            existing_ack_id,
            usage,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "caption",
            "page_key": target.key,
            "target_handle": target.handle,
            "status": "usage_hint",
            "update_id": update_id,
        }

    ack_text = (
        f"⏳ Got it! Generating Marathi heritage caption for {target.handle}..."
        if target.key == "gatha"
        else f"⏳ Got it! Generating full ready-to-post caption for {target.handle}..."
    )
    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(
            ack_id,
            ack_text,
            chat_id=chat_id,
            token=token,
        )
    else:
        ack_id = send_telegram_message_returning_id(
            ack_text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )

    try:
        m = IG_URL_RE.search(cleaned_arg)
        if m:
            url = normalize_instagram_url(m.group(0))
            note = re.sub(
                r"\s+",
                " ",
                (cleaned_arg[: m.start()] + " " + cleaned_arg[m.end() :]).strip(),
            ).strip(" -|:\n\t")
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
            caption, model_used = generate_topic_caption(cleaned_arg, target)
            source_ref = cleaned_arg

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
            "page_key": target.key,
            "target_handle": target.handle,
            "source_url": source_ref,
            "caption": caption,
            "caption_model": model_used,
            "status": "caption_ready",
            "published": False,
        }
    except Exception as exc:
        print(f"[telegram_ingest] /caption failed ({arg[:120]}): {exc}")
        err_text = _format_error_reply(
            f"/caption {arg}",
            exc,
            action_label=f"Could not generate caption for {target.handle}",
        )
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
            "page_key": target.key,
            "target_handle": target.handle,
            "source_url": cleaned_arg,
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
    default_page_key: str = "impact",
) -> dict[str, Any]:
    target, clean_topic = extract_brand_prefix(topic, default_key=default_page_key)
    if not clean_topic:
        usage = (
            "⚠️ Please provide a topic for the draft.\n\n"
            "Examples:\n"
            "• /post Rural women solar entrepreneurs in Rajasthan\n"
            "• /post gatha Why tilgul is given on Makar Sankranti"
        )
        update_or_send_telegram_message(
            existing_ack_id,
            usage,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "post_draft",
            "page_key": target.key,
            "target_handle": target.handle,
            "status": "usage_hint",
            "update_id": update_id,
        }

    ack_msg = (
        f"⏳ Got it! Generating Marathi Reel script + caption draft for {target.handle} on: {clean_topic[:160]}..."
        if target.key == "gatha"
        else f"⏳ Got it! Generating a fresh post draft (image + full caption) on: {clean_topic[:160]}..."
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
        if target.key == "gatha":
            record = create_gatha_post_draft(
                clean_topic,
                dry_run=dry_run,
                git_push=git_push,
                source_update_id=update_id,
            )
            update_or_send_telegram_message(
                ack_id,
                _format_gatha_post_draft_reply(record),
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return record

        record = create_post_draft(
            clean_topic,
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
            caption=f"📝 Draft post for {record['target_handle']} (NOT published) — {clean_topic[:200]}",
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
        err_text = _format_error_reply(
            f"/post {topic}",
            exc,
            action_label=f"Could not create draft for {target.handle}",
        )
        if ack_id:
            edit_telegram_message(
                ack_id,
                f"❌ Draft failed at stage: {getattr(exc, 'stage', 'draft')}",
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
            "page_key": target.key,
            "target_handle": target.handle,
            "topic": clean_topic,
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
        lines.append(_build_schedule_status_report(dt.date.fromisoformat(result["date"]), page_filter="impact"))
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
            "⏳ Checking @theimpactstory & @culturegatha status...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        target_date, page_filter = _parse_date_and_page_arg(arg)
        report = _build_schedule_status_report(target_date, page_filter=page_filter)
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
            "page_filter": page_filter or "all",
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
            "⏳ Loading @theimpactstory & @culturegatha slots...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        target_date, page_filter = _parse_date_and_page_arg(arg)
        report = _build_slots_report(target_date, page_filter=page_filter)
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
            "page_filter": page_filter or "all",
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
            + _build_schedule_status_report(dt.date.fromisoformat(result["date"]), page_filter="impact")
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
    preview_target = PAGE_REGISTRY.get((req.page_key or "impact").strip().lower())
    target_handle = preview_target.handle if preview_target else f"'{req.page_key}'"
    mode_label = "[DRY-RUN] " if dry_run else ""
    ack_msg = (
        f"⏳ Got it! {mode_label}Processing Reel for {target_handle} "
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
            _format_error_reply(source_text, exc, action_label=f"Could not repost Reel to {target_handle}"),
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
            "target_handle": target_handle,
            "status": "error",
            "error": str(exc),
        }


def _handle_ask_gemini_command(
    question: str,
    *,
    reply_language: str = "English",
    page_key: str = "impact",
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    update_id: int | None,
    existing_ack_id: int | None = None,
) -> dict[str, Any]:
    """Answer general questions, brainstorming, content ideas, or strategy chat directly via Gemini."""
    target = PAGE_REGISTRY.get((page_key or "impact").strip().lower(), _IMPACT_TARGET)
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
        answer, model_used = answer_with_gemini(question, reply_language=reply_language, target=target)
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
            "page_key": target.key,
            "target_handle": target.handle,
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
            "page_key": target.key,
            "target_handle": target.handle,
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
    page_key = intent.get("page") or "impact"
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
            default_page_key=page_key,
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
            default_page_key=page_key,
        )

    if action == "publish_reel":
        candidate_url = intent.get("url") or ""
        req = parse_telegram_message(candidate_url) if candidate_url else parse_telegram_message(original_text)
        if req is None:
            target_obj = PAGE_REGISTRY.get(page_key, _IMPACT_TARGET)
            update_or_send_telegram_message(
                existing_ack_id,
                f"⚠️ Please paste the Instagram Reel URL you want me to repost to {target_obj.handle} "
                f"(e.g. {target_obj.key} | https://instagram.com/reel/...).",
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
            )
            return {"type": "reel", "page_key": page_key, "status": "needs_url", "update_id": update_id}
        resolved_key = req.page_key if req.page_key != "impact" else page_key
        resolved_note = req.note or intent.get("note", "")
        req = ParsedRequest(page_key=resolved_key, url=req.url, note=resolved_note)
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
            page_key=page_key,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            update_id=update_id,
            existing_ack_id=existing_ack_id,
        )

    # help / unknown -> polite English reply listing supported actions
    intro = (
        f"👋 Here is what I can do for @{LOCKED_IG_USERNAME} & @culturegatha:"
        if action == "help"
        else f"👋 I wasn't completely sure which action you wanted for @{LOCKED_IG_USERNAME} / @culturegatha. Here is what I can help with:"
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
    if _is_notifications_only_mode():
        print("[telegram_ingest] Notifications-only mode: skipped voice message (zero Gemini API calls).")
        send_telegram_message(
            "ℹ️ Telegram bot is in Updates & Notifications Only mode — voice AI generation is disabled.\n\n"
            "Use /status or /upcoming to check scheduled posts and missing assets.",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "notifications_only",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "voice_file_id": voice_file_id,
            "status": "skipped",
        }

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


def _format_notifications_only_help() -> str:
    return (
        "🔔 Telegram Bot — Updates & Notifications Only Mode\n\n"
        "Gemini AI & image generation calls are DISABLED for @theimpactstory and @culturegatha.\n\n"
        "Automatic notifications active:\n"
        "• 📅 Daily morning reminder of upcoming scheduled posts (topic, date/time IST, missing assets check)\n"
        "• ✅ Publish confirmation with live Instagram link + caption summary\n"
        "• 🚨 Error alerts if a scheduled post fails or an image/video file is missing from posts/\n\n"
        "Available commands (zero AI calls):\n"
        "• /upcoming or /remind — upcoming scheduled posts + missing assets check\n"
        "• /status [YYYY-MM-DD] — today's schedule status\n"
        "• /slots [YYYY-MM-DD] — view scheduled slots\n"
        "• /hold [item] — pause today's scheduled posts\n"
        "• /resume [item] — resume held posts\n"
        "• /help — show this message"
    )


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

    # 0. Updates & Notifications Only mode: strictly zero Gemini / image generation calls
    parsed_cmd = parse_command(stripped)
    if _is_notifications_only_mode():
        if parsed_cmd is not None:
            cmd, arg = parsed_cmd
            if cmd in ("/start", "/help", "/ping"):
                send_telegram_message(
                    _format_notifications_only_help(),
                    chat_id=chat_id,
                    token=token,
                    reply_to_message_id=reply_to_message_id,
                )
                return None
            if cmd in ("/upcoming", "/remind"):
                title, lines, _ = build_daily_reminder_message(days=2)
                send_telegram_message(
                    f"{title}\n\n" + "\n".join(lines),
                    chat_id=chat_id,
                    token=token,
                    reply_to_message_id=reply_to_message_id,
                    disable_web_page_preview=True,
                )
                return {"type": "daily_reminder", "status": "ok", "update_id": update_id}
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

        print(f"[telegram_ingest] Notifications-only mode: skipped non-status message (update_id={update_id}).")
        send_telegram_message(
            "ℹ️ Telegram bot is in Updates & Notifications Only mode (Gemini AI & image generation disabled).\n\n"
            "Commands: /status, /upcoming, /slots, /hold, /resume, /help",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "notifications_only",
            "timestamp": dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S"),
            "update_id": update_id,
            "source_url": stripped[:120],
            "status": "skipped",
        }

    # 1. Explicit slash commands FIRST (never invokes Gemini intent classifier)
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
        if cmd in ("/upcoming", "/remind"):
            title, lines, _ = build_daily_reminder_message(days=2)
            send_telegram_message(
                f"{title}\n\n" + "\n".join(lines),
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                disable_web_page_preview=True,
            )
            return {"type": "daily_reminder", "status": "ok", "update_id": update_id}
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
                    "page_key": record.get("page_key"),
                    "target_handle": record.get("target_handle"),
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
        description="Interactive Telegram remote controller, Gemini AI assistant & multi-account Reel reposter (@theimpactstory & @culturegatha)"
    )
    parser.add_argument(
        "--message",
        default="",
        help="Optional direct message/command to process instead of polling getUpdates (e.g. '/status', 'impact | https://... | note', or 'gatha | https://... | note')",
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
