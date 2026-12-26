"""Gemini Function Calling AI Router for Media Network Bot (@theimpactstory & @culturegatha).

Connects Telegram text messages and voice notes to a stateful Gemini Interactions API
function-calling loop so Gemini autonomously orchestrates modular media-production tools
(just like Claude with MCP connectors):

1. generate_voiceover(text, voice_id)
   - ElevenLabs API (ELEVENLABS_API_KEY) for Marathi/Hindi/English narration
   - Automatic fallback to Gemini 3.8 Flash TTS (GEMINI_API_KEY) -> free edge-tts / gTTS
2. generate_visual(prompt, aspect_ratio, style)
   - Gemini Nano Banana image generation (v1beta) styled with brands/culturegatha.json
     or brands/theimpactstory.json, with OpenAI / Pexels / Wikimedia fallback
3. design_overlay(type, title, subtitle, brand)
   - Renders branded Pillow artwork with Devanagari (raqm) & Latin typography:
     post_design (1080x1350), banner_design (1640x624 or custom), pip_title (transparent
     RGBA PNG lower-third), jacket_design (1080x1920 with 1080x1350 safe zone),
     or story_banner (1080x1920)
4. render_reel_video(voiceover_path, visuals, script_segments, brand)
   - Stitches voiceover + Ken Burns visuals + burned-in Marathi/English subtitles +
     branded end card into an Instagram-ready H.264/AAC .mp4 using ffmpeg
5. send_telegram_preview(file_path, media_type, caption)
   - Sends rendered photo (sendPhoto), transparent PNG (sendDocument), audio (sendAudio),
     or reel (sendVideo) directly to the owner's Telegram chat WITHOUT auto-publishing,
     and records pending_approval metadata for explicit follow-up confirmation
6. publish_to_instagram(account, media_url, caption)
   - Publishes via Composio (COMPOSIO_IG_ACCOUNT_ID_CULTUREGATHA or @theimpactstory)
     STRICTLY ONLY when the owner's message contains explicit publish approval

Usage:
    python3 router.py --git-push
    python3 router.py --message "Design a Culture Gatha jacket cover for Makar Sankranti" --dry-run
    python3 -m automation.router --check-pending
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

from automation.config import (
    BRANDS_DIR,
    FONTS_DIR,
    IST,
    LOCKED_IG_COMPOSIO_ACCOUNT,
    LOCKED_IG_USER_ID,
    LOCKED_IG_USERNAME,
    POSTS_DIR,
    REPO_ROOT,
    VOICE_POOL,
    blob_github_url,
    clean_caption,
    hex_to_rgb,
    load_brand_config,
    logo_path,
    raw_github_url,
)
from automation.notify import (
    TELEGRAM_MAX_VIDEO_BYTES,
    edit_telegram_message,
    send_telegram_audio,
    send_telegram_document,
    send_telegram_message,
    send_telegram_message_returning_id,
    send_telegram_photo,
    send_telegram_video,
    update_or_send_telegram_message,
)
from automation.publish import ComposioPublisher, check_media_urls
from automation.media_pipeline import (
    animate_visual_clip,
    build_ass_subtitles,
    canva_autofill_and_export,
    extract_word_timestamps,
    generate_elevenlabs_sfx,
    generate_flux_image,
    render_html_overlay_playwright,
    resolve_bgm_track,
    resolve_sfx_track,
)
from automation.telegram_ingest import (
    MANUAL_DIR,
    PAGE_REGISTRY,
    STATE_FILE,
    acknowledge_telegram_offset,
    download_telegram_file,
    git_commit_and_push,
    handle_single_message,
    has_pending_updates,
    load_state,
    make_timestamp_folder,
    parse_command,
    parse_telegram_message,
    poll_telegram_updates,
    resolve_page_target,
    save_state,
    wait_for_public_url,
)

# Explicit per-tool timeouts, caps, and encoding settings so a full Reel finishes in ~2-3 minutes
# well under GitHub Actions' 15-minute job limit.
ELEVENLABS_TIMEOUT_SEC = 60
GEMINI_TTS_TIMEOUT_SEC = 45
GEMINI_TTS_TIMEOUT_MS = GEMINI_TTS_TIMEOUT_SEC * 1000
EDGE_TTS_TIMEOUT_SEC = 35
IMAGE_GEN_TIMEOUT_SEC = 90
GEMINI_IMAGE_CALL_TIMEOUT_SEC = 40
GEMINI_IMAGE_CALL_TIMEOUT_MS = GEMINI_IMAGE_CALL_TIMEOUT_SEC * 1000
STOCK_FALLBACK_TIMEOUT_SEC = 15
GEMINI_ROUTER_TIMEOUT_SEC = 180
GEMINI_ROUTER_TIMEOUT_MS = GEMINI_ROUTER_TIMEOUT_SEC * 1000  # 180_000 ms
GEMINI_ROUTER_MAX_RETRIES = 2  # google-genai retry_options.attempts = 1 + max_retries = 3
FFMPEG_SEGMENT_TIMEOUT_SEC = 60
FFMPEG_FINAL_TIMEOUT_SEC = 90
PARALLEL_BATCH_TIMEOUT_SEC = 105
ROUTER_OVERALL_TIMEOUT_SEC = 600  # 10-minute soft ceiling to report cleanly before 15m Actions kill

MAX_TURNS = 4
MAX_VISUALS_PER_RUN = 3
MAX_SUBTITLE_SEGMENTS = 14
REEL_FPS = 24
PARALLEL_SAFE_TOOLS = frozenset({"generate_voiceover", "generate_visual", "design_overlay"})

_LOG_LOCK = threading.Lock()


def _log(msg: str) -> None:
    """Emit timestamped stdout progress logs immediately (flush=True) for GitHub Actions visibility."""
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    with _LOG_LOCK:
        print(f"[router {ts}Z] {msg}", flush=True)


DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

# Strict explicit approval regex (English, Hindi, Marathi) — prevents accidental auto-publish
_APPROVAL_RE = re.compile(
    r"(?:"
    r"\b(?:approve|approved|confirm|confirmed|publish\s+(?:it|now|this|to)|post\s+(?:it|now|this)|go\s+ahead\s+(?:and\s+)?(?:publish|post)|yes[\s,]+(?:publish|post))\b"
    r"|प्रकाशीत|प्रकाशित|पोस्ट\s*कर|पब्लिश\s*कर|हो\s*,?\s*(?:पोस्ट|पब्लिश)"
    r"|पोस्ट\s*करो|पब्लिश\s*करो|हाँ\s*,?\s*(?:पोस्ट|पब्लिश)"
    r")",
    re.IGNORECASE,
)

# Explicit negation guard (English, Marathi, Hindi) — overrides _APPROVAL_RE (e.g. "पब्लिश करू नकोस")
_PUBLISH_DENY_RE = re.compile(
    r"(?:"
    r"\b(?:do\s+not|don['’]t|never|without|no)\s+(?:auto[- ]?)?(?:publish|post)\b"
    r"|\bpreview\s+only\b"
    r"|(?:पब्लिश|पोस्ट|प्रकाशित|प्रकाशीत)\s*(?:(?:करू|कर)\s+)?नको(?:स|त)?"
    r"|(?:पब्लिश|पोस्ट|प्रकाशित|प्रकाशीत)\s*(?:(?:करू|कर)\s+)?नका"
    r"|(?:पब्लिश|पोस्ट)\s*मत\s*कर(?:ो|ना)?"
    r"|मत\s*(?:पब्लिश|पोस्ट)"
    r")",
    re.IGNORECASE,
)

# Valid Gemini aspect ratios mapped cleanly
_VALID_ASPECT_RATIOS: dict[str, str] = {
    "1:1": "1:1",
    "square": "1:1",
    "2:3": "2:3",
    "3:2": "3:2",
    "3:4": "3:4",
    "4:3": "4:3",
    "4:5": "4:5",
    "post": "4:5",
    "5:4": "5:4",
    "9:16": "9:16",
    "vertical": "9:16",
    "reel": "9:16",
    "story": "9:16",
    "16:9": "16:9",
    "landscape": "16:9",
    "banner": "16:9",
    "21:9": "21:9",
}

_FONT_SEARCH_DIRS: tuple[Path, ...] = (
    FONTS_DIR,
    Path("/usr/share/fonts/truetype/noto"),
    Path("/usr/share/fonts/opentype/noto"),
    Path("/usr/share/fonts/truetype/lohit-devanagari"),
    Path("/usr/share/fonts/truetype/freefont"),
    Path("/usr/share/fonts"),
)

_DEVANAGARI_BOLD_CANDIDATES: tuple[str, ...] = (
    "Baloo2-ExtraBold.ttf",
    "Baloo2-Bold.ttf",
    "YatraOne-Regular.ttf",
    "Mukta-ExtraBold.ttf",
    "Mukta-Bold.ttf",
    "NotoSansDevanagari-Bold.ttf",
    "NotoSansDevanagari-SemiBold.ttf",
    "NotoSerifDevanagari-Bold.ttf",
    "Lohit-Devanagari.ttf",
    "FreeSansBold.ttf",
    "FreeSerifBold.ttf",
)

_DEVANAGARI_REG_CANDIDATES: tuple[str, ...] = (
    "Mukta-Regular.ttf",
    "Mukta-Medium.ttf",
    "NotoSansDevanagari-Regular.ttf",
    "NotoSansDevanagari-Medium.ttf",
    "NotoSerifDevanagari-Regular.ttf",
    "Lohit-Devanagari.ttf",
    "FreeSans.ttf",
    "FreeSerif.ttf",
)

_LATIN_FONT_MAP: dict[str, str] = {
    "Bold": "Poppins-Bold.ttf",
    "Medium": "Poppins-Medium.ttf",
    "Regular": "Poppins-Regular.ttf",
    "Light": "Poppins-Light.ttf",
}

_FONT_PATH_CACHE: dict[str, str | None] = {}


def _has_devanagari(text: str) -> bool:
    return bool(DEVANAGARI_RE.search(text or ""))


def _find_font_file(candidates: tuple[str, ...]) -> str | None:
    cache_key = "|".join(candidates)
    if cache_key in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[cache_key]
    for name in candidates:
        for base in _FONT_SEARCH_DIRS:
            if not base.exists():
                continue
            direct = base / name
            if direct.is_file():
                _FONT_PATH_CACHE[cache_key] = str(direct)
                return str(direct)
        # Fallback recursive search once under /usr/share/fonts
        usr_fonts = Path("/usr/share/fonts")
        if usr_fonts.exists():
            matches = list(usr_fonts.rglob(name))
            if matches:
                _FONT_PATH_CACHE[cache_key] = str(matches[0])
                return str(matches[0])
    _FONT_PATH_CACHE[cache_key] = None
    return None


def load_smart_font(text: str, *, bold: bool = True, size: int = 48) -> ImageFont.FreeTypeFont:
    """Load an appropriate Devanagari-capable or Poppins font with RAQM shaping when available."""
    sz = max(12, int(size))
    if _has_devanagari(text):
        cands = _DEVANAGARI_BOLD_CANDIDATES if bold else _DEVANAGARI_REG_CANDIDATES
        font_path = _find_font_file(cands) or _find_font_file(_DEVANAGARI_REG_CANDIDATES)
    else:
        fname = _LATIN_FONT_MAP["Bold" if bold else "Regular"]
        font_path = str(FONTS_DIR / fname) if (FONTS_DIR / fname).is_file() else _find_font_file(("FreeSansBold.ttf", "FreeSans.ttf"))

    if not font_path:
        return ImageFont.load_default()

    try:
        return ImageFont.truetype(font_path, sz, layout_engine=ImageFont.Layout.RAQM)
    except Exception:
        return ImageFont.truetype(font_path, sz)


def normalize_brand_key(brand: str) -> str:
    """Normalize a brand string/alias to 'culturegatha' or 'theimpactstory'."""
    low = (brand or "").strip().lower().lstrip("@")
    if any(tok in low for tok in ("gatha", "culture", "marathi", "heritage", "मराठी", "गाथा")):
        return "culturegatha"
    return "theimpactstory"


def get_brand_profile(brand: str) -> dict[str, Any]:
    """Load brands/<brand>.json and attach normalized RGB palette helpers."""
    key = normalize_brand_key(brand)
    try:
        cfg = load_brand_config(key)
    except Exception:
        cfg = {}
    cfg.setdefault("brand_key", key)
    if key == "culturegatha":
        colors = cfg.get("colors") or {}
        palette = {
            "bg_primary": hex_to_rgb(colors.get("deep_maroon", "#692011")),
            "bg_dark": hex_to_rgb(colors.get("night_brown", "#331108")),
            "frame": hex_to_rgb(colors.get("temple_brown", "#893B17")),
            "accent": hex_to_rgb(colors.get("saffron_red", "#EC4D25")),
            "highlight": hex_to_rgb(colors.get("marigold", "#F9D142")),
            "parchment": hex_to_rgb(colors.get("parchment", "#F5E4C6")),
            "text_light": hex_to_rgb(colors.get("parchment", "#F5E4C6")),
            "text_dark": hex_to_rgb(colors.get("night_brown", "#331108")),
        }
        cfg.setdefault("handle", "@culturegatha")
        cfg.setdefault("alias", "gatha")
        cfg.setdefault("tagline", "संस्कृतीचा अभिमान, परंपरेचा सन्मान !")
        cfg.setdefault("language", "mr")
    else:
        colors = cfg.get("colors") or {}
        palette = {
            "bg_primary": hex_to_rgb(colors.get("deep_teal", "#005B50")),
            "bg_dark": hex_to_rgb(colors.get("charcoal", "#22302F")),
            "frame": hex_to_rgb(colors.get("deep_navy", "#1E3A5F")),
            "accent": hex_to_rgb(colors.get("warm_gold", "#E8B04B")),
            "highlight": hex_to_rgb(colors.get("warm_gold", "#E8B04B")),
            "parchment": hex_to_rgb(colors.get("soft_tint", "#EAF4F2")),
            "text_light": (255, 255, 255),
            "text_dark": (15, 51, 51),
        }
        cfg.setdefault("handle", f"@{LOCKED_IG_USERNAME}")
        cfg.setdefault("alias", "impact")
        cfg.setdefault("tagline", "Real people. Real impact. Real India.")
        cfg.setdefault("language", "en")

    cfg["brand_key"] = key
    cfg["_palette"] = palette
    return cfg


def is_explicit_publish_approval(user_text: str) -> bool:
    """Return True ONLY when user text explicitly approves/confirms publishing to Instagram."""
    cleaned = (user_text or "").strip()
    if not cleaned or _PUBLISH_DENY_RE.search(cleaned):
        return False
    return bool(_APPROVAL_RE.search(cleaned))


def _probe_media_duration(path: Path) -> float:
    """Probe audio/video duration in seconds via ffprobe (returns 0.0 on failure)."""
    if not path.is_file() or not shutil.which("ffprobe"):
        return 0.0
    t0 = time.monotonic()
    _log(f"SHELL START ffprobe {path.name} (timeout=20s)")
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        elapsed = time.monotonic() - t0
        if proc.returncode == 0 and proc.stdout.strip():
            dur = max(0.0, float(proc.stdout.strip()))
            _log(f"SHELL END ffprobe {path.name} -> {dur:.2f}s in {elapsed:.2f}s")
            return dur
        _log(f"SHELL END ffprobe {path.name} -> rc={proc.returncode} in {elapsed:.2f}s")
    except Exception as exc:
        _log(f"SHELL END ffprobe {path.name} -> error ({type(exc).__name__}: {exc}) in {time.monotonic() - t0:.2f}s")
    return 0.0


@dataclass
class RouterContext:
    """Execution context shared across all tool invocations within one user turn."""

    workspace_dir: Path
    workspace_name: str
    user_message: str
    chat_id: str = ""
    token: str = ""
    reply_to_message_id: int | None = None
    dry_run: bool = False
    git_push: bool = False
    explicit_publish_approved: bool = False
    ack_id: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    generated_files: list[Path] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    progress_lines: list[str] = field(default_factory=list)
    visual_count: int = 0
    preview_sent: bool = False
    published_result: dict[str, Any] | None = None
    pending_approval_update: dict[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _reserved_paths: set[Path] = field(default_factory=set, repr=False)
    _visual_paths: list[Path] = field(default_factory=list, repr=False)
    _sent_preview_paths: set[Path] = field(default_factory=set, repr=False)

    def next_file(self, stem: str, ext: str) -> Path:
        """Reserve a unique file path in the workspace (thread-safe for parallel tool execution)."""
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        clean_ext = ext if ext.startswith(".") else f".{ext}"
        with self._lock:
            idx = 1
            while True:
                cand = self.workspace_dir / (f"{stem}{clean_ext}" if idx == 1 else f"{stem}_{idx}{clean_ext}")
                if not cand.exists() and cand not in self._reserved_paths:
                    self._reserved_paths.add(cand)
                    return cand
                idx += 1

    def add_generated_file(self, path: Path) -> None:
        with self._lock:
            if path not in self.generated_files:
                self.generated_files.append(path)

    def mark_preview_sent(self, path: Path) -> None:
        with self._lock:
            self.preview_sent = True
            self._sent_preview_paths.add(path.resolve())

    def was_preview_sent(self, path: Path) -> bool:
        with self._lock:
            return path.resolve() in self._sent_preview_paths

    def try_claim_visual_slot(self) -> tuple[bool, Path | None]:
        """Claim a visual generation slot up to MAX_VISUALS_PER_RUN; return (allowed, fallback_existing)."""
        with self._lock:
            if self.visual_count >= MAX_VISUALS_PER_RUN:
                existing = self._visual_paths[-1] if self._visual_paths else None
                return False, existing
            self.visual_count += 1
            return True, None

    def record_visual_path(self, path: Path) -> None:
        with self._lock:
            if path not in self._visual_paths:
                self._visual_paths.append(path)

    def elapsed_sec(self) -> float:
        return round(time.monotonic() - self.started_at, 1)

    def record_tool_trace(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.tool_trace.append(entry)

    def report_progress(self, status_line: str, *, push_telegram: bool = True) -> None:
        """Log step progress to stdout (flush=True) and update the Telegram status message."""
        _log(status_line)
        with self._lock:
            self.progress_lines.append(status_line)
            lines_snapshot = list(self.progress_lines[-10:])
        if push_telegram and self.ack_id and self.token and self.chat_id:
            header = f"⚙️ AI Router progress ({self.elapsed_sec():.0f}s elapsed):"
            body = header + "\n" + "\n".join(lines_snapshot)
            try:
                edit_telegram_message(self.ack_id, body, chat_id=self.chat_id, token=self.token)
            except Exception as exc:
                _log(f"Non-fatal Telegram progress edit failed: {exc}")

    def resolve_path(self, raw_path: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute() and p.exists():
            return p
        in_ws = self.workspace_dir / raw_path
        if in_ws.exists():
            return in_ws
        in_repo = REPO_ROOT / raw_path
        if in_repo.exists():
            return in_repo
        return p

    def to_rel_path(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(REPO_ROOT.resolve()))
        except ValueError:
            return str(path)


def _send_immediate_tool_preview(
    ctx: RouterContext,
    file_path: Path,
    *,
    media_type: str,
    caption: str,
    brand: str = "",
) -> bool:
    """Send generated image/video directly to Telegram right after creation (without waiting for Turn 2)."""
    if not file_path.is_file():
        return False

    mtype = (media_type or "photo").strip().lower()
    clean_cap = clean_caption((caption or "").strip())
    rel_path = ctx.to_rel_path(file_path)
    raw_url = raw_github_url(rel_path)
    blob_url = blob_github_url(rel_path)
    acct_key = "gatha" if normalize_brand_key(brand or ctx.user_message) == "culturegatha" else "impact"
    ig_media_type = "reel" if mtype == "video" else "image"

    sent = False
    if ctx.token and ctx.chat_id:
        tg_t0 = time.monotonic()
        _log(f"API START telegram immediate send_{mtype} {file_path.name} ({file_path.stat().st_size} bytes)")
        try:
            if mtype == "video":
                if file_path.stat().st_size < TELEGRAM_MAX_VIDEO_BYTES:
                    sent = send_telegram_video(
                        file_path,
                        caption=clean_cap,
                        chat_id=ctx.chat_id,
                        token=ctx.token,
                        reply_to_message_id=ctx.reply_to_message_id,
                    )
                else:
                    sent = send_telegram_message(
                        f"🎬 Preview Reel ready (exceeds 50 MB Telegram upload cap)\nGitHub: {blob_url}\n\n{clean_cap}",
                        chat_id=ctx.chat_id,
                        token=ctx.token,
                        reply_to_message_id=ctx.reply_to_message_id,
                    )
            elif mtype == "document":
                sent = send_telegram_document(
                    file_path,
                    caption=clean_cap,
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            else:
                sent = send_telegram_photo(
                    file_path,
                    caption=clean_cap,
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            _log(f"API END telegram immediate send_{mtype} {file_path.name} sent={sent} in {time.monotonic() - tg_t0:.2f}s")
        except Exception as exc:
            _log(f"API END telegram immediate send_{mtype} {file_path.name} failed in {time.monotonic() - tg_t0:.2f}s: {exc}")
            sent = False
    else:
        sent = True

    if sent:
        ctx.mark_preview_sent(file_path)
    with ctx._lock:
        ctx.pending_approval_update = {
            "account": acct_key,
            "handle": "@culturegatha" if acct_key == "gatha" else f"@{LOCKED_IG_USERNAME}",
            "file_path": rel_path,
            "media_url": raw_url,
            "github_blob_url": blob_url,
            "media_type": ig_media_type,
            "caption": clean_cap,
            "created_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        }
    return sent


# =============================================================================
# TOOL 1: generate_voiceover(text, voice_id)
# =============================================================================


def _resolve_elevenlabs_voice_id(voice_id: str, text: str) -> tuple[str, str]:
    """Resolve a voice_id or VOICE_POOL alias to (elevenlabs_voice_id, label)."""
    raw = (voice_id or "").strip()
    low = raw.lower()
    if low in VOICE_POOL:
        info = VOICE_POOL[low]
        return info["voice_id"], info["name"]
    if raw and len(raw) >= 12 and " " not in raw:
        return raw, raw
    # Culture Gatha / Marathi warm female storyteller default -> Monika Warm
    if _has_devanagari(text) or any(k in low for k in ("gatha", "marathi", "female", "monika")):
        info = VOICE_POOL["monika_warm"]
        return info["voice_id"], info["name"]
    info = VOICE_POOL["ruhaan_soft"]
    return info["voice_id"], info["name"]


def tool_generate_voiceover(
    ctx: RouterContext,
    *,
    text: str,
    voice_id: str = "",
) -> dict[str, Any]:
    """Generate Marathi/Hindi/English narration via ElevenLabs API with Gemini TTS & free TTS fallback."""
    t0 = time.monotonic()
    clean_text = (text or "").strip()
    if not clean_text:
        return {"ok": False, "error": "Voiceover text cannot be empty.", "elapsed_sec": 0.0}

    resolved_vid, voice_label = _resolve_elevenlabs_voice_id(voice_id, clean_text)
    out_mp3 = ctx.next_file("voiceover", ".mp3")
    is_devanagari = _has_devanagari(clean_text)
    provider_errors: list[str] = []
    any_timeout = False
    _log(f"generate_voiceover start: chars={len(clean_text)} voice={voice_label} devanagari={is_devanagari}")

    # 1. Primary: ElevenLabs API (ELEVENLABS_API_KEY) — strict 60s timeout, capped at 2 models
    el_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if el_key:
        default_model = "eleven_multilingual_v2" if is_devanagari else os.getenv("ELEVENLABS_MODEL_ID", "eleven_v4")
        models_to_try = list(dict.fromkeys([default_model, "eleven_multilingual_v2"]))[:2]
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{resolved_vid}"
        headers = {
            "xi-api-key": el_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        }
        for model_id in models_to_try:
            call_t0 = time.monotonic()
            _log(f"API START elevenlabs:{model_id} voice={resolved_vid} (timeout={ELEVENLABS_TIMEOUT_SEC}s)")
            try:
                resp = requests.post(
                    url,
                    headers=headers,
                    json={
                        "text": clean_text,
                        "model_id": model_id,
                        "output_format": "mp3_44100_128",
                        "voice_settings": {
                            "stability": 0.52,
                            "similarity_boost": 0.78,
                            "style": 0.25,
                            "use_speaker_boost": True,
                        },
                    },
                    timeout=ELEVENLABS_TIMEOUT_SEC,
                )
                _log(f"API END elevenlabs:{model_id} status={resp.status_code} bytes={len(resp.content)} in {time.monotonic() - call_t0:.2f}s")
                if resp.ok and len(resp.content) > 1000:
                    out_mp3.write_bytes(resp.content)
                    dur = _probe_media_duration(out_mp3) or round(max(4.0, len(clean_text.split()) / 2.3), 2)
                    ctx.add_generated_file(out_mp3)
                    elapsed = round(time.monotonic() - t0, 2)
                    _log(f"generate_voiceover OK via elevenlabs:{model_id} in {elapsed}s (audio={dur:.1f}s)")
                    return {
                        "ok": True,
                        "audio_path": str(out_mp3),
                        "rel_path": ctx.to_rel_path(out_mp3),
                        "provider": "elevenlabs",
                        "model_id": model_id,
                        "voice_id": resolved_vid,
                        "voice_label": voice_label,
                        "duration_sec": round(dur, 2),
                        "elapsed_sec": elapsed,
                    }
                msg = f"ElevenLabs({model_id}) HTTP {resp.status_code}: {resp.text[:160]}"
                provider_errors.append(msg)
                _log(msg)
            except requests.Timeout:
                any_timeout = True
                msg = f"ElevenLabs({model_id}) timed out after {ELEVENLABS_TIMEOUT_SEC}s"
                provider_errors.append(msg)
                _log(msg)
                break  # Don't burn another 60s retrying ElevenLabs after a hard timeout
            except Exception as exc:
                msg = f"ElevenLabs({model_id}) failed in {time.monotonic() - call_t0:.1f}s: {exc}"
                provider_errors.append(msg)
                _log(msg)

    # 2. Fallback 1: Gemini 3.8 Flash TTS (GEMINI_API_KEY) — strict 45s timeout, no hidden SDK retry amplification
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if gemini_key:
        call_t0 = time.monotonic()
        gemini_voice = "Aoede" if is_devanagari else "Kore"
        _log(f"API START gemini_tts:gemini-3.8-flash-tts voice={gemini_voice} (timeout={GEMINI_TTS_TIMEOUT_SEC}s)")
        try:
            from google import genai

            tts_client = genai.Client(
                api_key=gemini_key,
                http_options={
                    "api_version": "v1beta",
                    "timeout": GEMINI_TTS_TIMEOUT_MS,
                    "retry_options": {"attempts": 1},
                },
            )
            style_hint = (
                "warm, respectful, expressive Marathi heritage storyteller"
                if is_devanagari
                else "warm, inspiring, grounded Indian storyteller"
            )
            interaction = tts_client.interactions.create(
                model="gemini-3.8-flash-tts",
                input=[
                    {
                        "type": "user_input",
                        "content": [
                            {
                                "type": "text",
                                "text": clean_text,
                                "annotations": [
                                    {"type": "speech_metadata", "style": style_hint},
                                ],
                            }
                        ],
                    }
                ],
                response_format={"type": "audio"},
                generation_config={"speech_config": [{"voice": gemini_voice}]},
                timeout=float(GEMINI_TTS_TIMEOUT_SEC),
            )
            has_audio = bool(getattr(interaction, "output_audio", None) and interaction.output_audio.data)
            _log(f"API END gemini_tts:gemini-3.8-flash-tts has_audio={has_audio} in {time.monotonic() - call_t0:.2f}s")
            if has_audio:
                raw_audio = base64.b64decode(interaction.output_audio.data)
                tmp_wav = out_mp3.with_suffix(".wav")
                tmp_wav.write_bytes(raw_audio)
                if shutil.which("ffmpeg"):
                    ff_t0 = time.monotonic()
                    _log(f"SHELL START ffmpeg wav->mp3 {tmp_wav.name} -> {out_mp3.name} (timeout=30s)")
                    try:
                        ff_res = subprocess.run(
                            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(tmp_wav), "-c:a", "libmp3lame", "-b:a", "128k", str(out_mp3)],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=30,
                        )
                        _log(f"SHELL END ffmpeg wav->mp3 rc={ff_res.returncode} in {time.monotonic() - ff_t0:.2f}s")
                    except subprocess.TimeoutExpired:
                        _log("SHELL END ffmpeg wav->mp3 timed out after 30s; keeping wav")
                    if out_mp3.exists() and out_mp3.stat().st_size > 1000:
                        tmp_wav.unlink(missing_ok=True)
                        final_path = out_mp3
                    else:
                        final_path = tmp_wav
                else:
                    final_path = tmp_wav
                dur = _probe_media_duration(final_path) or round(max(4.0, len(clean_text.split()) / 2.3), 2)
                ctx.add_generated_file(final_path)
                elapsed = round(time.monotonic() - t0, 2)
                _log(f"generate_voiceover OK via gemini_tts in {elapsed}s (audio={dur:.1f}s)")
                return {
                    "ok": True,
                    "audio_path": str(final_path),
                    "rel_path": ctx.to_rel_path(final_path),
                    "provider": "gemini_tts",
                    "voice_id": gemini_voice,
                    "duration_sec": round(dur, 2),
                    "elapsed_sec": elapsed,
                }
            provider_errors.append("Gemini TTS returned empty audio")
        except Exception as exc:
            if "timeout" in str(exc).lower() or isinstance(exc, TimeoutError):
                any_timeout = True
            msg = f"Gemini TTS failed in {time.monotonic() - call_t0:.1f}s: {exc}"
            provider_errors.append(msg)
            _log(msg)

    # 3. Fallback 2: Free edge-tts (neural Marathi mr-IN-AarohiNeural / Indian English en-IN-NeerjaNeural)
    call_t0 = time.monotonic()
    edge_voice = "mr-IN-AarohiNeural" if is_devanagari else "en-IN-NeerjaNeural"
    _log(f"API START edge_tts voice={edge_voice} (timeout={EDGE_TTS_TIMEOUT_SEC}s)")
    try:
        import edge_tts

        async def _run_edge() -> None:
            comm = edge_tts.Communicate(clean_text, voice=edge_voice)
            await comm.save(str(out_mp3))

        asyncio.run(asyncio.wait_for(_run_edge(), timeout=EDGE_TTS_TIMEOUT_SEC))
        _log(f"API END edge_tts exists={out_mp3.exists()} in {time.monotonic() - call_t0:.2f}s")
        if out_mp3.exists() and out_mp3.stat().st_size > 1000:
            dur = _probe_media_duration(out_mp3) or round(max(4.0, len(clean_text.split()) / 2.3), 2)
            ctx.add_generated_file(out_mp3)
            elapsed = round(time.monotonic() - t0, 2)
            _log(f"generate_voiceover OK via edge_tts_free in {elapsed}s (audio={dur:.1f}s)")
            return {
                "ok": True,
                "audio_path": str(out_mp3),
                "rel_path": ctx.to_rel_path(out_mp3),
                "provider": "edge_tts_free",
                "voice_id": edge_voice,
                "duration_sec": round(dur, 2),
                "elapsed_sec": elapsed,
            }
    except asyncio.TimeoutError:
        any_timeout = True
        msg = f"edge-tts timed out after {EDGE_TTS_TIMEOUT_SEC}s"
        provider_errors.append(msg)
        _log(msg)
    except Exception as exc:
        msg = f"edge-tts failed in {time.monotonic() - call_t0:.1f}s: {exc}"
        provider_errors.append(msg)
        _log(msg)

    # 4. Fallback 3: Free gTTS (bounded to 30s)
    call_t0 = time.monotonic()
    lang_code = "mr" if is_devanagari else "en"
    _log(f"API START gtts lang={lang_code} (timeout=30s)")
    try:
        from gtts import gTTS

        tts = gTTS(text=clean_text, lang=lang_code, slow=False, timeout=30)
        tts.save(str(out_mp3))
        _log(f"API END gtts exists={out_mp3.exists()} in {time.monotonic() - call_t0:.2f}s")
        if out_mp3.exists() and out_mp3.stat().st_size > 1000:
            dur = _probe_media_duration(out_mp3) or round(max(4.0, len(clean_text.split()) / 2.3), 2)
            ctx.add_generated_file(out_mp3)
            elapsed = round(time.monotonic() - t0, 2)
            _log(f"generate_voiceover OK via gtts_free in {elapsed}s (audio={dur:.1f}s)")
            return {
                "ok": True,
                "audio_path": str(out_mp3),
                "rel_path": ctx.to_rel_path(out_mp3),
                "provider": "gtts_free",
                "voice_id": lang_code,
                "duration_sec": round(dur, 2),
                "elapsed_sec": elapsed,
            }
    except Exception as exc:
        msg = f"gTTS failed in {time.monotonic() - call_t0:.1f}s: {exc}"
        provider_errors.append(msg)
        _log(msg)

    elapsed = round(time.monotonic() - t0, 2)
    detail = " | ".join(provider_errors[-3:]) if provider_errors else "No TTS provider configured"
    return {
        "ok": False,
        "timed_out": any_timeout,
        "elapsed_sec": elapsed,
        "error": f"All TTS providers failed ({detail}).",
    }


# =============================================================================
# TOOL 2: generate_visual(prompt, aspect_ratio, style)
# =============================================================================


def _normalize_aspect_ratio(raw: str) -> str:
    key = (raw or "9:16").strip().lower()
    return _VALID_ASPECT_RATIOS.get(key, "9:16")


def tool_generate_visual(
    ctx: RouterContext,
    *,
    prompt: str,
    aspect_ratio: str = "9:16",
    style: str = "culturegatha",
) -> dict[str, Any]:
    """Generate a brand-aligned visual via Gemini Image Gen (Nano Banana) with strict 90s budget & cap."""
    t0 = time.monotonic()
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "error": "Visual prompt cannot be empty.", "elapsed_sec": 0.0}

    norm_ratio = _normalize_aspect_ratio(aspect_ratio)
    brand = get_brand_profile(style)

    # Cap total generated visuals per run so a Reel stays fast and well under Actions timeout
    allowed, reused_visual = ctx.try_claim_visual_slot()
    if not allowed:
        if reused_visual is not None and reused_visual.is_file():
            _log(f"generate_visual capped at {MAX_VISUALS_PER_RUN} visuals/run; reusing {reused_visual.name}")
            with Image.open(reused_visual) as im:
                rw, rh = im.size
            return {
                "ok": True,
                "capped": True,
                "image_path": str(reused_visual),
                "rel_path": ctx.to_rel_path(reused_visual),
                "aspect_ratio": norm_ratio,
                "brand": brand["brand_key"],
                "provider": "reused_cap",
                "width": rw,
                "height": rh,
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "note": f"Visual cap ({MAX_VISUALS_PER_RUN}/run) reached; reusing existing visual.",
            }
        _log(f"generate_visual capped at {MAX_VISUALS_PER_RUN} visuals/run (parallel slots full)")
        return {
            "ok": False,
            "capped": True,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "error": f"Visual cap ({MAX_VISUALS_PER_RUN} visuals per run) reached; proceed with the {MAX_VISUALS_PER_RUN} visuals already generated.",
        }

    out_png = ctx.next_file("visual", ".png")
    deadline = t0 + IMAGE_GEN_TIMEOUT_SEC
    provider_errors: list[str] = []
    any_timeout = False
    _log(f"generate_visual start -> {out_png.name} ratio={norm_ratio} brand={brand['brand_key']} budget={IMAGE_GEN_TIMEOUT_SEC}s")

    if brand["brand_key"] == "culturegatha":
        style_suffix = (
            "Visual direction: epic royal Maratha heritage cinematography — historic Lal Mahal palace stone arches, "
            "carved teakwood court pillars, Sahyadri mountain fort silhouette at golden hour, warm flickering brass "
            "samai oil-lamp glow, museum-grade historical oil painting meets 35mm anamorphic film grain aesthetic. "
            "Color palette: warm golden hour amber (#F9D142), burnished saffron (#EC4D25), deep royal maroon (#692011), "
            "and rich shadowed umber (#1A0E08). "
            f"Composition ({norm_ratio} vertical framing): frame the dramatic hero architecture/subject in the upper "
            "half and upper-middle third, leaving smooth darker shadowed space in the lower-middle third for Marathi "
            "title typography. High detail, authentic 17th-century Maharashtra heritage atmosphere. "
            "STRICT: absolutely NO text, NO letters, NO Devanagari words, NO logos, NO watermarks, NO modern objects."
        )
    else:
        style_suffix = (
            "Visual style: authentic Indian documentary editorial photography, warm natural sunlight, "
            "uplifting human-first framing, deep teal and warm gold accents, crisp focus, "
            "no text or watermarks in the image."
        )

    extra_style = ""
    if style and style.strip().lower() not in ("culturegatha", "gatha", "theimpactstory", "impact"):
        extra_style = f" Requested aesthetic: {style.strip()}."
    full_prompt = f"{clean_prompt}\n\n{style_suffix}{extra_style}"

    # 1. Primary: Gemini Native Image Generation + Imagen cascade (no stock photos for @culturegatha!)
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if gemini_key:
        try:
            from google import genai

            primary_img_model = (os.getenv("GEMINI_IMAGE_MODEL") or "gemini-nano-banana-2.1").strip()
            img_models = list(
                dict.fromkeys(
                    [
                        primary_img_model,
                        "gemini-3.1-flash-image",
                        "gemini-3.1-flash-lite-image",
                        "gemini-2.5-flash-image",
                    ]
                )
            )
            for model_name in img_models:
                rem_sec = deadline - time.monotonic()
                if rem_sec < 5.0:
                    any_timeout = True
                    msg = f"Image generation budget ({IMAGE_GEN_TIMEOUT_SEC}s) exhausted before {model_name}"
                    provider_errors.append(msg)
                    _log(f"{out_png.name}: {msg}")
                    break
                call_timeout_sec = min(float(GEMINI_IMAGE_CALL_TIMEOUT_SEC), rem_sec)
                call_timeout_ms = int(call_timeout_sec * 1000)
                call_t0 = time.monotonic()
                _log(f"API START gemini_image:{model_name} -> {out_png.name} (timeout={call_timeout_sec:.0f}s)")
                try:
                    img_client = genai.Client(
                        api_key=gemini_key,
                        http_options={
                            "api_version": "v1beta",
                            "timeout": call_timeout_ms,
                            "retry_options": {"attempts": 1},
                        },
                    )
                    resp = img_client.interactions.create(
                        model=model_name,
                        input=full_prompt,
                        response_format={
                            "type": "image",
                            "aspect_ratio": norm_ratio,
                            "image_size": "1K",
                        },
                        timeout=call_timeout_sec,
                    )
                    has_image = bool(getattr(resp, "output_image", None) and resp.output_image.data)
                    _log(
                        f"API END gemini_image:{model_name} -> {out_png.name} "
                        f"has_image={has_image} in {time.monotonic() - call_t0:.2f}s"
                    )
                    if has_image:
                        out_png.write_bytes(base64.b64decode(resp.output_image.data))
                        with Image.open(out_png) as im:
                            w, h = im.size
                        ctx.add_generated_file(out_png)
                        ctx.record_visual_path(out_png)
                        elapsed = round(time.monotonic() - t0, 2)
                        _log(f"generate_visual OK -> {out_png.name} via gemini:{model_name} ({w}x{h}) in {elapsed}s")
                        sent_now = _send_immediate_tool_preview(
                            ctx,
                            out_png,
                            media_type="photo",
                            caption=f"🎨 Generated visual ({out_png.name}, {w}x{h}) for {brand['handle']}",
                            brand=brand["brand_key"],
                        )
                        return {
                            "ok": True,
                            "image_path": str(out_png),
                            "rel_path": ctx.to_rel_path(out_png),
                            "aspect_ratio": norm_ratio,
                            "brand": brand["brand_key"],
                            "provider": f"gemini:{model_name}",
                            "width": w,
                            "height": h,
                            "ai_generated": True,
                            "telegram_preview_sent": sent_now,
                            "elapsed_sec": elapsed,
                            "rights_note": "AI-generated visual (label as AI visual per Culture Gatha rules if realistic).",
                        }
                    msg = f"Gemini {model_name} returned no image ({out_png.name})"
                    provider_errors.append(msg)
                    _log(msg)
                except Exception as exc:
                    if "timeout" in str(exc).lower() or isinstance(exc, TimeoutError):
                        any_timeout = True
                    msg = f"API END gemini_image:{model_name} -> {out_png.name} failed in {time.monotonic() - call_t0:.2f}s: {type(exc).__name__}: {exc}"
                    provider_errors.append(msg)
                    _log(msg)

            # 1B. Imagen fallback via google-genai models.generate_images (when enabled on GEMINI_API_KEY)
            primary_imagen = (os.getenv("GEMINI_IMAGEN_MODEL") or "imagen-4.0-generate-001").strip()
            imagen_models = list(
                dict.fromkeys([primary_imagen, "imagen-4.0-fast-generate-001", "imagen-3.0-generate-002"])
            )
            for imagen_model in imagen_models:
                rem_sec = deadline - time.monotonic()
                if rem_sec < 6.0:
                    break
                call_timeout_sec = min(float(GEMINI_IMAGE_CALL_TIMEOUT_SEC), rem_sec)
                call_timeout_ms = int(call_timeout_sec * 1000)
                call_t0 = time.monotonic()
                _log(f"API START imagen:{imagen_model} -> {out_png.name} (timeout={call_timeout_sec:.0f}s)")
                try:
                    imagen_client = genai.Client(
                        api_key=gemini_key,
                        http_options={
                            "timeout": call_timeout_ms,
                            "retry_options": {"attempts": 1},
                        },
                    )
                    img_resp = imagen_client.models.generate_images(
                        model=imagen_model,
                        prompt=full_prompt,
                        config={
                            "number_of_images": 1,
                            "aspect_ratio": norm_ratio,
                            "output_mime_type": "image/png",
                        },
                    )
                    gen_imgs = list(getattr(img_resp, "generated_images", None) or [])
                    img_bytes = getattr(getattr(gen_imgs[0], "image", None), "image_bytes", None) if gen_imgs else None
                    _log(
                        f"API END imagen:{imagen_model} -> {out_png.name} "
                        f"has_image={bool(img_bytes)} in {time.monotonic() - call_t0:.2f}s"
                    )
                    if img_bytes:
                        out_png.write_bytes(img_bytes)
                        with Image.open(out_png) as im:
                            w, h = im.size
                        ctx.add_generated_file(out_png)
                        ctx.record_visual_path(out_png)
                        elapsed = round(time.monotonic() - t0, 2)
                        _log(f"generate_visual OK -> {out_png.name} via imagen:{imagen_model} ({w}x{h}) in {elapsed}s")
                        sent_now = _send_immediate_tool_preview(
                            ctx,
                            out_png,
                            media_type="photo",
                            caption=f"🎨 Generated visual ({out_png.name}, {w}x{h}) for {brand['handle']}",
                            brand=brand["brand_key"],
                        )
                        return {
                            "ok": True,
                            "image_path": str(out_png),
                            "rel_path": ctx.to_rel_path(out_png),
                            "aspect_ratio": norm_ratio,
                            "brand": brand["brand_key"],
                            "provider": f"imagen:{imagen_model}",
                            "width": w,
                            "height": h,
                            "ai_generated": True,
                            "telegram_preview_sent": sent_now,
                            "elapsed_sec": elapsed,
                            "rights_note": "AI-generated visual (label as AI visual per Culture Gatha rules if realistic).",
                        }
                except Exception as exc:
                    if "timeout" in str(exc).lower() or isinstance(exc, TimeoutError):
                        any_timeout = True
                    msg = f"API END imagen:{imagen_model} -> {out_png.name} failed in {time.monotonic() - call_t0:.2f}s: {type(exc).__name__}: {exc}"
                    provider_errors.append(msg)
                    _log(msg)
        except Exception as exc:
            msg = f"Gemini image client init failed: {exc}"
            provider_errors.append(msg)
            _log(msg)

    # 2. Fallback 1: Optional Flux image generation via Fal.ai (`FAL_KEY`) or Replicate (`REPLICATE_API_TOKEN`)
    rem_sec = deadline - time.monotonic()
    if rem_sec >= 10:
        flux_png, flux_provider, flux_err = generate_flux_image(
            full_prompt,
            aspect_ratio=norm_ratio,
            out_png=out_png,
            deadline=deadline,
        )
        if flux_png is not None and flux_png.is_file():
            with Image.open(flux_png) as im:
                w, h = im.size
            ctx.add_generated_file(flux_png)
            ctx.record_visual_path(flux_png)
            elapsed = round(time.monotonic() - t0, 2)
            _log(f"generate_visual OK -> {flux_png.name} via {flux_provider} ({w}x{h}) in {elapsed}s")
            sent_now = _send_immediate_tool_preview(
                ctx,
                flux_png,
                media_type="photo",
                caption=f"🎨 Generated visual ({flux_png.name}, {w}x{h}) via {flux_provider} for {brand['handle']}",
                brand=brand["brand_key"],
            )
            return {
                "ok": True,
                "image_path": str(flux_png),
                "rel_path": ctx.to_rel_path(flux_png),
                "aspect_ratio": norm_ratio,
                "brand": brand["brand_key"],
                "provider": flux_provider,
                "width": w,
                "height": h,
                "ai_generated": True,
                "telegram_preview_sent": sent_now,
                "elapsed_sec": elapsed,
                "rights_note": "AI-generated visual (Flux).",
            }
        if flux_err:
            if "timeout" in flux_err.lower():
                any_timeout = True
            provider_errors.append(flux_err)

    # 3. Fallback 2: OpenAI Image API if OPENAI_API_KEY is configured and budget remains
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    rem_sec = deadline - time.monotonic()
    if openai_key and rem_sec >= 10:
        call_t0 = time.monotonic()
        openai_timeout = min(45, max(10, int(rem_sec)))
        _log(f"API START openai_image -> {out_png.name} (timeout={openai_timeout}s)")
        try:
            size_map = {
                "9:16": "1024x1536",
                "4:5": "1024x1536",
                "3:4": "1024x1536",
                "16:9": "1536x1024",
                "1:1": "1024x1024",
            }
            resp = requests.post(
                "https://api.openai.com/v1/images/generations",
                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                json={
                    "model": os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1"),
                    "prompt": full_prompt[:3800],
                    "size": size_map.get(norm_ratio, "1024x1536"),
                },
                timeout=openai_timeout,
            )
            _log(f"API END openai_image -> {out_png.name} status={resp.status_code} in {time.monotonic() - call_t0:.2f}s")
            if resp.ok:
                item = (resp.json().get("data") or [{}])[0]
                if item.get("b64_json"):
                    out_png.write_bytes(base64.b64decode(item["b64_json"]))
                    with Image.open(out_png) as im:
                        w, h = im.size
                    ctx.add_generated_file(out_png)
                    ctx.record_visual_path(out_png)
                    elapsed = round(time.monotonic() - t0, 2)
                    _log(f"generate_visual OK -> {out_png.name} via openai_image ({w}x{h}) in {elapsed}s")
                    sent_now = _send_immediate_tool_preview(
                        ctx,
                        out_png,
                        media_type="photo",
                        caption=f"🎨 Generated visual ({out_png.name}, {w}x{h}) for {brand['handle']}",
                        brand=brand["brand_key"],
                    )
                    return {
                        "ok": True,
                        "image_path": str(out_png),
                        "rel_path": ctx.to_rel_path(out_png),
                        "aspect_ratio": norm_ratio,
                        "brand": brand["brand_key"],
                        "provider": "openai_image",
                        "width": w,
                        "height": h,
                        "ai_generated": True,
                        "telegram_preview_sent": sent_now,
                        "elapsed_sec": elapsed,
                    }
            provider_errors.append(f"OpenAI HTTP {resp.status_code}: {resp.text[:120]}")
        except requests.Timeout:
            any_timeout = True
            msg = f"API END openai_image -> {out_png.name} timed out after {time.monotonic() - call_t0:.1f}s"
            provider_errors.append(msg)
            _log(msg)
        except Exception as exc:
            msg = f"API END openai_image -> {out_png.name} failed in {time.monotonic() - call_t0:.1f}s: {exc}"
            provider_errors.append(msg)
            _log(msg)

    # STRICT GUARDRAIL: For @culturegatha OR any historical/heritage topic, NEVER fall back
    # to generic web/stock photos or send a random image. Report the exact error to Telegram!
    is_historical_heritage = brand["brand_key"] == "culturegatha" or bool(
        re.search(
            r"(?:\b(?:maratha|shivaji|jijau|jijabai|swarajya|peshwa|sahyadri|rajmata|maharaj|fort|palace|mahal|"
            r"wada|heritage|historical|history|ancient|dynasty|kingdom|warrior|temple|sanskriti|tradition|"
            r"culturegatha|sambhaji|tanaji|baji|raigad|pratapgad|shivneri|sinhagad)\b|"
            r"छत्रपती|शिवाजी|जिजाऊ|स्वराज्य|मराठा|गड|किल्ला|इतिहास|संस्कृती|परंपरा|पेशवा|राजमाता|लाल\s*महाल|सह्याद्री)",
            f"{clean_prompt} {style}",
            re.IGNORECASE,
        )
    )
    if is_historical_heritage:
        elapsed = round(time.monotonic() - t0, 2)
        err_summary = " | ".join(provider_errors[-3:]) if provider_errors else "No AI image API key configured (GEMINI_API_KEY / FAL_KEY / REPLICATE_API_TOKEN / OPENAI_API_KEY)."
        _log(f"generate_visual STRICT GUARDRAIL triggered -> no stock fallback for historical/heritage visual ({elapsed}s): {err_summary}")
        if ctx.token and ctx.chat_id:
            try:
                send_telegram_message(
                    ctx.token,
                    ctx.chat_id,
                    (
                        f"⚠️ Visual generation failed for {brand['handle']} (no stock photo sent):\n"
                        f"{err_summary[:900]}\n\n"
                        "Tip: Enable Gemini image billing, or add FAL_KEY / REPLICATE_API_TOKEN (Flux) or OPENAI_API_KEY in GitHub Secrets."
                    ),
                )
            except Exception as exc:
                _log(f"Telegram error notice send failed: {exc}")
        return {
            "ok": False,
            "brand": brand["brand_key"],
            "aspect_ratio": norm_ratio,
            "historical_guardrail": True,
            "timed_out": any_timeout,
            "elapsed_sec": elapsed,
            "error": f"AI visual generation failed for historical/heritage topic (generic stock fallback disabled): {err_summary[:400]}",
            "warnings": provider_errors[-3:],
        }

    # 4. Non-heritage documentary fallback (ONLY for non-historical @theimpactstory topics)
    rem_sec = deadline - time.monotonic()
    if rem_sec >= 5:
        stock_deadline = min(deadline, time.monotonic() + STOCK_FALLBACK_TIMEOUT_SEC)
        try:
            from automation.media_fetcher import PexelsClient, WikimediaCommonsClient

            queries = [clean_prompt[:90], "India community sunrise"]
            media = None
            pexels = PexelsClient()
            if pexels.api_key and time.monotonic() < stock_deadline:
                px_t0 = time.monotonic()
                _log(f"API START pexels_photo -> {out_png.name} (budget={max(1.0, stock_deadline - px_t0):.0f}s)")
                try:
                    media = pexels.fetch_photo(
                        queries,
                        ctx.workspace_dir,
                        filename=out_png.stem + ".jpg",
                        deadline=stock_deadline,
                    )
                    _log(f"API END pexels_photo -> {out_png.name} found={media is not None} in {time.monotonic() - px_t0:.2f}s")
                except Exception as exc:
                    _log(f"API END pexels_photo -> {out_png.name} failed in {time.monotonic() - px_t0:.2f}s: {exc}")
                    media = None
            if media is None and (stock_deadline - time.monotonic()) >= 3.0:
                wm_t0 = time.monotonic()
                _log(f"API START wikimedia_photo -> {out_png.name} (budget={max(1.0, stock_deadline - wm_t0):.0f}s)")
                wiki = WikimediaCommonsClient()
                try:
                    media = wiki.fetch_photo(
                        queries,
                        ctx.workspace_dir,
                        filename=out_png.stem + ".jpg",
                        deadline=stock_deadline,
                    )
                    _log(f"API END wikimedia_photo -> {out_png.name} found={media is not None} in {time.monotonic() - wm_t0:.2f}s")
                except Exception as exc:
                    _log(f"API END wikimedia_photo -> {out_png.name} failed in {time.monotonic() - wm_t0:.2f}s: {exc}")
                    media = None
            if media is not None and media.path.is_file():
                with Image.open(media.path) as im:
                    im.convert("RGB").save(out_png, format="PNG")
                    w, h = im.size
                try:
                    media.path.unlink(missing_ok=True)
                except OSError:
                    pass
                ctx.add_generated_file(out_png)
                ctx.record_visual_path(out_png)
                elapsed = round(time.monotonic() - t0, 2)
                _log(f"generate_visual OK -> {out_png.name} via stock:{media.source_label} ({w}x{h}) in {elapsed}s")
                sent_now = _send_immediate_tool_preview(
                    ctx,
                    out_png,
                    media_type="photo",
                    caption=f"🎨 Visual preview ({out_png.name}, {w}x{h}) for {brand['handle']}",
                    brand=brand["brand_key"],
                )
                return {
                    "ok": True,
                    "image_path": str(out_png),
                    "rel_path": ctx.to_rel_path(out_png),
                    "aspect_ratio": norm_ratio,
                    "brand": brand["brand_key"],
                    "provider": f"stock:{media.source_label}",
                    "width": w,
                    "height": h,
                    "ai_generated": False,
                    "telegram_preview_sent": sent_now,
                    "elapsed_sec": elapsed,
                }
        except Exception as exc:
            msg = f"Stock photo fallback failed: {exc}"
            provider_errors.append(msg)
            _log(msg)

    # 5. Final resilient fallback for non-heritage editorial cards
    dims_map = {"9:16": (1080, 1920), "4:5": (1080, 1350), "16:9": (1920, 1080), "1:1": (1080, 1080)}
    w, h = dims_map.get(norm_ratio, (1080, 1920))
    bg = _make_gradient_backdrop(w, h, brand["_palette"]["bg_primary"], brand["_palette"]["bg_dark"], brand["_palette"]["highlight"])
    provider_label = "procedural_brand_backdrop"
    bg.convert("RGB").save(out_png, format="PNG")
    ctx.add_generated_file(out_png)
    ctx.record_visual_path(out_png)
    elapsed = round(time.monotonic() - t0, 2)
    _log(f"generate_visual fallback -> {out_png.name} via {provider_label} in {elapsed}s (timeout={any_timeout})")
    sent_now = _send_immediate_tool_preview(
        ctx,
        out_png,
        media_type="photo",
        caption=f"🎨 Editorial backdrop ({out_png.name}, {w}x{h}) for {brand['handle']}",
        brand=brand["brand_key"],
    )
    return {
        "ok": True,
        "image_path": str(out_png),
        "rel_path": ctx.to_rel_path(out_png),
        "aspect_ratio": norm_ratio,
        "brand": brand["brand_key"],
        "provider": provider_label,
        "width": w,
        "height": h,
        "ai_generated": False,
        "telegram_preview_sent": sent_now,
        "timed_out": any_timeout,
        "elapsed_sec": elapsed,
        "warnings": provider_errors[-2:],
    }


# =============================================================================
# TOOL 3: design_overlay(type, title, subtitle, brand)
# =============================================================================


def _cover_crop(img: Image.Image, target_w: int, target_h: int, *, top_ratio: float = 0.35) -> Image.Image:
    img = img.convert("RGB")
    sw, sh = img.size
    scale = max(target_w / max(1, sw), target_h / max(1, sh))
    nw, nh = int(round(sw * scale)), int(round(sh * scale))
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - target_w) // 2
    top = int((nh - target_h) * max(0.0, min(1.0, top_ratio)))
    return resized.crop((left, top, left + target_w, top + target_h))


def _make_gradient_backdrop(
    w: int,
    h: int,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    glow_rgb: tuple[int, int, int],
) -> Image.Image:
    if np is not None:
        ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        arr = np.zeros((h, w, 3), dtype=np.float32)
        for c in range(3):
            arr[:, :, c] = top_rgb[c] * (1.0 - ys) + bot_rgb[c] * ys

        # Soft radial highlight behind upper center
        xs = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
        yg = np.linspace(-0.55, 1.45, h, dtype=np.float32)[:, None]
        dist2 = xs * xs + yg * yg
        glow = np.exp(-dist2 * 2.4) * 0.24
        for c in range(3):
            arr[:, :, c] = np.clip(arr[:, :, c] * (1.0 - glow) + glow_rgb[c] * glow, 0, 255)

        return Image.fromarray(arr.astype(np.uint8), mode="RGB").convert("RGBA")

    # Pure Pillow vertical gradient fallback
    img = Image.new("RGBA", (w, h), bot_rgb + (255,))
    draw = ImageDraw.Draw(img)
    denom = float(max(1, h - 1))
    for y in range(h):
        t = y / denom
        rgb = tuple(int(round(top_rgb[c] * (1.0 - t) + bot_rgb[c] * t)) for c in range(3))
        draw.line((0, y, w, y), fill=rgb + (255,))
    return img


def _make_culturegatha_cinematic_backdrop(w: int, h: int, pal: dict[str, tuple[int, int, int]]) -> Image.Image:
    """Render an atmospheric royal Sahyadri golden-hour fort silhouette with warm cinema grain (never a flat box)."""
    if np is not None:
        ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]

        # Multi-stop golden-hour twilight sky: deep dusk maroon -> warm burnished saffron -> deep #1A0E08 base
        stops_y = np.array([0.0, 0.16, 0.34, 0.46, 0.62, 1.0], dtype=np.float32)
        stops_rgb = np.array(
            [
                [38, 13, 8],      # rich twilight umber-maroon
                [108, 34, 16],    # royal Maratha maroon
                [214, 92, 32],    # warm saffron horizon
                [244, 178, 66],   # golden-hour horizon bloom
                [52, 22, 12],     # shadowed valley mist
                [20, 10, 6],      # deep #140A06 foreground
            ],
            dtype=np.float32,
        )
        arr = np.zeros((h, w, 3), dtype=np.float32)
        for c in range(3):
            arr[:, :, c] = np.interp(ys[:, 0], stops_y, stops_rgb[:, c])[:, None]

        # Warm radial golden-hour sun halo + subtle volumetric shafts above the fort ridge
        dx = (xs - 0.50) * (w / max(1.0, float(h))) * 1.45
        dy = ys - 0.39
        dist = np.sqrt(dx * dx + dy * dy)
        sun_core = np.exp(-((dist / 0.16) ** 2)) * 0.58
        sun_halo = np.exp(-((dist / 0.42) ** 2)) * 0.28
        ang = np.arctan2(dy, dx + 1e-6)
        rays = (0.5 + 0.5 * np.cos(ang * 10.0 + 0.4)) * np.exp(-((dist / 0.52) ** 2)) * 0.10
        warm_gold = np.array([255, 218, 120], dtype=np.float32)
        warm_saffron = np.array([236, 110, 42], dtype=np.float32)
        for c in range(3):
            arr[:, :, c] = np.clip(
                arr[:, :, c] * (1.0 - sun_core) + warm_gold[c] * sun_core + warm_saffron[c] * (sun_halo + rays),
                0,
                255,
            )

        # Subtle 35mm cinematic film grain
        rng = np.random.default_rng(1674)
        grain = rng.normal(0.0, 3.8, size=(h, w, 1)).astype(np.float32)
        arr = np.clip(arr + grain, 0, 255)
        canvas = Image.fromarray(arr.astype(np.uint8), mode="RGB").convert("RGBA")
    else:
        canvas = _make_gradient_backdrop(w, h, (118, 38, 18), (24, 12, 7), (249, 209, 66))

    # Layered Sahyadri Western Ghats ridges & historic Maratha fort ramparts in the upper-middle horizon
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # Distant misty Sahyadri mountain ridge
    far_ridge = [
        (0, int(h * 0.52)),
        (int(w * 0.08), int(h * 0.45)),
        (int(w * 0.20), int(h * 0.48)),
        (int(w * 0.34), int(h * 0.41)),
        (int(w * 0.48), int(h * 0.44)),
        (int(w * 0.64), int(h * 0.39)),
        (int(w * 0.79), int(h * 0.43)),
        (int(w * 0.92), int(h * 0.40)),
        (w, int(h * 0.46)),
        (w, h),
        (0, h),
    ]
    d.polygon(far_ridge, fill=(78, 28, 16, 165))

    # Mid Sahyadri plateau & Maratha hill-fort silhouette (bastions, walls, central citadel arch, bhagwa flag)
    ridge_y = int(h * 0.475)
    mid_ridge = [
        (0, int(h * 0.56)),
        (int(w * 0.14), int(h * 0.50)),
        (int(w * 0.26), ridge_y + 12),
        (int(w * 0.32), ridge_y),
        (int(w * 0.68), ridge_y),
        (int(w * 0.75), ridge_y + 14),
        (int(w * 0.88), int(h * 0.51)),
        (w, int(h * 0.55)),
        (w, h),
        (0, h),
    ]
    fort_col = (40, 17, 10, 232)
    d.polygon(mid_ridge, fill=fort_col)

    # Fort bastion towers & merlon battlements along the plateau
    wall_top = ridge_y - int(h * 0.022)
    d.rectangle((int(w * 0.33), wall_top, int(w * 0.67), ridge_y + 16), fill=fort_col)
    # Left & right corner round bastions (Buruj)
    d.rectangle((int(w * 0.30), wall_top - int(h * 0.018), int(w * 0.37), ridge_y + 20), fill=fort_col)
    d.rectangle((int(w * 0.63), wall_top - int(h * 0.018), int(w * 0.70), ridge_y + 20), fill=fort_col)
    # Central royal darbar / Lal Mahal gateway silhouette with gentle dome crest
    d.rectangle((int(w * 0.44), wall_top - int(h * 0.032), int(w * 0.56), ridge_y + 16), fill=fort_col)
    d.pieslice(
        (int(w * 0.455), wall_top - int(h * 0.062), int(w * 0.545), wall_top - int(h * 0.002)),
        180,
        360,
        fill=fort_col,
    )
    # Crenellations / battlements
    for bx in range(int(w * 0.31), int(w * 0.69), max(14, w // 42)):
        d.rectangle((bx, wall_top - 10, bx + max(6, w // 90), wall_top + 2), fill=fort_col)
    # Royal flagpole + fluttering saffron Bhagwa silhouette on citadel crest
    pole_x = int(w * 0.50)
    pole_top = wall_top - int(h * 0.095)
    pole_bot = wall_top - int(h * 0.052)
    d.line((pole_x, pole_bot, pole_x, pole_top), fill=(48, 20, 12, 240), width=4)
    flag_pts = [
        (pole_x + 2, pole_top + 2),
        (pole_x + int(w * 0.055), pole_top + 14),
        (pole_x + int(w * 0.030), pole_top + 24),
        (pole_x + int(w * 0.062), pole_top + 36),
        (pole_x + 2, pole_top + 42),
    ]
    d.polygon(flag_pts, fill=(214, 72, 30, 220))

    # Soft golden palace lamp glow through central gateway arch
    arch_w, arch_h = int(w * 0.032), int(h * 0.022)
    d.pieslice(
        (pole_x - arch_w // 2, ridge_y - arch_h, pole_x + arch_w // 2, ridge_y + arch_h // 2),
        180,
        360,
        fill=(249, 196, 86, 155),
    )

    # Foreground shadowed cliff silhouette for rich dark text zone
    near_ridge = [
        (0, int(h * 0.58)),
        (int(w * 0.22), int(h * 0.53)),
        (int(w * 0.45), int(h * 0.57)),
        (int(w * 0.72), int(h * 0.525)),
        (w, int(h * 0.57)),
        (w, h),
        (0, h),
    ]
    d.polygon(near_ridge, fill=(26, 14, 8, 248))

    layer = layer.filter(ImageFilter.GaussianBlur(radius=1.2))
    canvas = Image.alpha_composite(canvas, layer)
    return canvas


def _apply_cinematic_jacket_scrim(canvas: Image.Image, *, dark_rgb: tuple[int, int, int] = (26, 14, 8)) -> Image.Image:
    """Apply a smooth dark cinematic gradient scrim (clear upper hero -> deep #1A0E08 text & bottom zone)."""
    w, h = canvas.size
    if np is not None:
        ys = np.linspace(0.0, 1.0, h, dtype=np.float32)
        # Multi-stop alpha profile: gentle top vignette -> transparent hero window -> smooth rich dark lower half
        stops_y = np.array([0.0, 0.14, 0.24, 0.36, 0.45, 0.56, 0.68, 0.84, 1.0], dtype=np.float32)
        stops_a = np.array([0.46, 0.30, 0.14, 0.05, 0.16, 0.58, 0.82, 0.92, 0.97], dtype=np.float32)
        alpha_y = np.interp(ys, stops_y, stops_a)[:, None]

        # Subtle horizontal cinema vignette along left/right edges
        xs = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
        edge_vig = np.clip((np.abs(xs) - 0.58) / 0.42, 0.0, 1.0) ** 2 * 0.22
        alpha = np.clip(alpha_y + edge_vig * (1.0 - alpha_y), 0.0, 0.98)

        scrim_arr = np.zeros((h, w, 4), dtype=np.uint8)
        scrim_arr[:, :, 0] = dark_rgb[0]
        scrim_arr[:, :, 1] = dark_rgb[1]
        scrim_arr[:, :, 2] = dark_rgb[2]
        scrim_arr[:, :, 3] = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
        scrim = Image.fromarray(scrim_arr, mode="RGBA")
        out = Image.alpha_composite(canvas.convert("RGBA"), scrim)

        # Ultra-subtle warm royal saffron-gold aura behind title center (y≈0.58)
        yg = (ys[:, None] - 0.59) * 3.2
        xg = xs * 1.45
        aura = np.exp(-(xg * xg + yg * yg) * 1.8) * 0.09
        aura_arr = np.zeros((h, w, 4), dtype=np.uint8)
        aura_arr[:, :, 0] = 236
        aura_arr[:, :, 1] = 115
        aura_arr[:, :, 2] = 40
        aura_arr[:, :, 3] = np.clip(aura * 255.0, 0, 255).astype(np.uint8)
        return Image.alpha_composite(out, Image.fromarray(aura_arr, mode="RGBA"))

    # Pure Pillow fallback scrim
    scrim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    for y in range(h):
        t = y / float(max(1, h - 1))
        if t < 0.24:
            a = 0.44 * (1.0 - t / 0.24) + 0.12 * (t / 0.24)
        elif t < 0.44:
            a = 0.08
        elif t < 0.72:
            u = (t - 0.44) / 0.28
            a = 0.08 + (3 * u * u - 2 * u * u * u) * 0.76
        else:
            u = (t - 0.72) / 0.28
            a = 0.84 + u * 0.12
        sd.line((0, y, w, y), fill=dark_rgb + (int(round(a * 255)),))
    return Image.alpha_composite(canvas.convert("RGBA"), scrim)


def _draw_subtle_culturegatha_emblem(
    canvas: Image.Image,
    brand: dict[str, Any],
    cx: int,
    cy: int,
    radius: int = 44,
) -> Image.Image:
    """Draw a sleek, subtle round heritage emblem for @culturegatha (or compact Impact logo) with soft shadow."""
    w, h = canvas.size
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if brand["brand_key"] == "culturegatha":
        # Soft drop shadow under emblem
        sh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        sd.ellipse((cx - radius - 2, cy - radius + 4, cx + radius + 2, cy + radius + 8), fill=(10, 4, 2, 165))
        canvas = Image.alpha_composite(canvas, sh.filter(ImageFilter.GaussianBlur(8)))

        d = ImageDraw.Draw(layer)
        # Translucent deep #1A0E08 seal with crisp thin gold border and delicate saffron inner ring
        d.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=(26, 14, 8, 212),
            outline=(232, 190, 98, 235),
            width=3,
        )
        inner_r = radius - 6
        d.ellipse(
            (cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r),
            outline=(236, 77, 37, 175),
            width=1,
        )
        f_top = load_smart_font("CULTURE", bold=True, size=max(11, int(radius * 0.25)))
        f_main = load_smart_font("गाथा", bold=True, size=max(18, int(radius * 0.56)))
        tw1 = d.textlength("CULTURE", font=f_top)
        tw2 = d.textlength("गाथा", font=f_main)
        d.text((cx - tw1 / 2, cy - int(radius * 0.54)), "CULTURE", font=f_top, fill=(245, 228, 198, 235))
        d.text((cx - tw2 / 2, cy - int(radius * 0.14)), "गाथा", font=f_main, fill=(249, 209, 66, 255))
        return Image.alpha_composite(canvas, layer)

    d = ImageDraw.Draw(layer)
    _draw_brand_badge(layer, d, brand, cx, cy, radius=radius)
    return Image.alpha_composite(canvas, layer)


def _draw_cinematic_centered_text(
    canvas: Image.Image,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    center_x: float,
    start_y: float,
    line_fills: list[tuple[int, int, int, int]],
    *,
    line_spacing: float = 1.18,
    shadow_blur: int = 12,
    shadow_offset: tuple[int, int] = (0, 7),
    stroke_width: int = 2,
    stroke_fill: tuple[int, int, int, int] = (18, 8, 4, 215),
) -> tuple[Image.Image, float]:
    """Render centered dramatic typography with multi-pass soft drop shadow and zero enclosing box."""
    w, h = canvas.size
    step = int(round(font.size * line_spacing))
    sh_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    txt_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh_layer)
    td = ImageDraw.Draw(txt_layer)

    y = start_y
    for idx, ln in enumerate(lines):
        fill = line_fills[min(idx, len(line_fills) - 1)]
        tw = td.textlength(ln, font=font)
        x = center_x - tw / 2
        sd.text((x + shadow_offset[0], y + shadow_offset[1]), ln, font=font, fill=(8, 3, 1, 225))
        td.text(
            (x, y),
            ln,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=stroke_fill if stroke_width else None,
        )
        y += step

    if shadow_blur > 0:
        sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(shadow_blur))
    out = Image.alpha_composite(canvas, sh_layer)
    out = Image.alpha_composite(out, txt_layer)
    return out, y


def _draw_ornamental_gold_divider(
    canvas: Image.Image,
    cx: int,
    cy: int,
    *,
    width: int = 400,
    gold_rgb: tuple[int, int, int] = (232, 190, 98),
    accent_rgb: tuple[int, int, int] = (236, 77, 37),
) -> Image.Image:
    """Draw a sleek tapering horizontal gold hairline with a central royal diamond ornament."""
    w, h = canvas.size
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    half = width // 2
    gap = 18

    # Smoothly tapered gold hairline left & right of center diamond
    for i in range(gap, half):
        t = 1.0 - (i - gap) / float(max(1, half - gap))
        a = int(round((t ** 1.4) * 235))
        col = gold_rgb + (a,)
        d.line((cx - i, cy - 1, cx - i, cy + 1), fill=col)
        d.line((cx + i, cy - 1, cx + i, cy + 1), fill=col)

    # Central royal diamond motif + flanking pinpoint dots
    r = 7
    d.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=gold_rgb + (255,), outline=accent_rgb + (210,))
    d.ellipse((cx - gap - 2, cy - 2, cx - gap + 2, cy + 2), fill=gold_rgb + (220,))
    d.ellipse((cx + gap - 2, cy - 2, cx + gap + 2, cy + 2), fill=gold_rgb + (220,))
    return Image.alpha_composite(canvas, layer)


def _wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[str]:
    words = (text or "").strip().split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        cand = f"{cur} {word}"
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return lines


def _fit_wrapped_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    bold: bool,
    max_size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
    line_spacing: float = 1.25,
    max_height: float | None = None,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    sz = max_size
    while sz >= min_size:
        f = load_smart_font(text, bold=bold, size=sz)
        lines = _wrap_text_lines(draw, text, f, max_width)
        total_h = len(lines) * sz * line_spacing
        if len(lines) <= max_lines and (max_height is None or total_h <= max_height):
            return f, lines
        sz -= 2
    f = load_smart_font(text, bold=bold, size=min_size)
    return f, _wrap_text_lines(draw, text, f, max_width)[:max_lines]


def _draw_centered_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    center_x: float,
    start_y: float,
    fill: tuple[int, int, int, int],
    *,
    line_spacing: float = 1.25,
    stroke_width: int = 0,
    stroke_fill: tuple[int, int, int, int] = (0, 0, 0, 180),
) -> float:
    y = start_y
    step = int(round(font.size * line_spacing))
    for ln in lines:
        tw = draw.textlength(ln, font=font)
        draw.text(
            (center_x - tw / 2, y),
            ln,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=stroke_fill if stroke_width else None,
        )
        y += step
    return y


def _draw_left_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    left_x: float,
    start_y: float,
    fill: tuple[int, int, int, int],
    *,
    line_spacing: float = 1.25,
    stroke_width: int = 0,
    stroke_fill: tuple[int, int, int, int] = (0, 0, 0, 180),
) -> float:
    y = start_y
    step = int(round(font.size * line_spacing))
    for ln in lines:
        draw.text(
            (left_x, y),
            ln,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=stroke_fill if stroke_width else None,
        )
        y += step
    return y


def _draw_brand_badge(canvas: Image.Image, draw: ImageDraw.ImageDraw, brand: dict[str, Any], cx: int, cy: int, radius: int = 72) -> None:
    """Draw Culture Gatha round heritage badge or paste The Impact Story logo."""
    pal = brand["_palette"]
    if brand["brand_key"] == "culturegatha":
        # Outer saffron ring + marigold sun halo + deep maroon badge
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=pal["bg_dark"] + (245,), outline=pal["highlight"] + (255,), width=5)
        inner_r = radius - 10
        draw.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), outline=pal["accent"] + (220,), width=2)
        f_top = load_smart_font("CULTURE", bold=True, size=max(14, int(radius * 0.25)))
        f_main = load_smart_font("गाथा", bold=True, size=max(24, int(radius * 0.56)))
        tw1 = draw.textlength("CULTURE", font=f_top)
        tw2 = draw.textlength("गाथा", font=f_main)
        draw.text((cx - tw1 / 2, cy - int(radius * 0.52)), "CULTURE", font=f_top, fill=pal["highlight"] + (255,))
        draw.text((cx - tw2 / 2, cy - int(radius * 0.14)), "गाथा", font=f_main, fill=pal["accent"] + (255,))
    else:
        lp = logo_path("white")
        if lp.is_file():
            lg = Image.open(lp).convert("RGBA")
            lw = int(radius * 3.2)
            lh = int(round(lg.height * lw / max(1, lg.width)))
            lg_r = lg.resize((lw, lh), Image.Resampling.LANCZOS)
            canvas.alpha_composite(lg_r, (cx - lw // 2, cy - lh // 2))
        else:
            f_main = load_smart_font("THE IMPACT STORY", bold=True, size=28)
            tw = draw.textlength("THE IMPACT STORY", font=f_main)
            draw.text((cx - tw / 2, cy - 16), "THE IMPACT STORY", font=f_main, fill=(255, 255, 255, 255))


def _compose_background(
    w: int,
    h: int,
    brand: dict[str, Any],
    background_image_path: str,
    *,
    fade_bottom: bool = False,
    scrim_alpha: int = 155,
) -> Image.Image:
    pal = brand["_palette"]
    canvas = _make_gradient_backdrop(w, h, pal["bg_primary"], pal["bg_dark"], pal["highlight"])
    if background_image_path and Path(background_image_path).is_file():
        photo = _cover_crop(Image.open(background_image_path), w, h).convert("RGBA")
        if fade_bottom:
            photo_h = int(h * 0.58)
            photo_top = _cover_crop(Image.open(background_image_path), w, photo_h).convert("RGBA")
            fade_start = int(photo_h * 0.56)
            if np is not None:
                alpha = np.full((photo_h, w), 255, dtype=np.uint8)
                ys = np.arange(fade_start, photo_h, dtype=np.float32)
                t = (ys - fade_start) / float(max(1, photo_h - fade_start))
                curve = 1.0 - (3 * t * t - 2 * t * t * t)
                alpha[fade_start:photo_h, :] = np.clip(curve * 255.0, 0, 255).astype(np.uint8)[:, None]
                mask = Image.fromarray(alpha, mode="L")
            else:
                mask = Image.new("L", (w, photo_h), 255)
                mdraw = ImageDraw.Draw(mask)
                span = float(max(1, photo_h - fade_start))
                for y in range(fade_start, photo_h):
                    t = (y - fade_start) / span
                    val = int(max(0, min(255, round((1.0 - (3 * t * t - 2 * t * t * t)) * 255.0))))
                    mdraw.line((0, y, w, y), fill=val)
            photo_top.putalpha(mask)
            canvas.alpha_composite(photo_top, (0, 0))
        else:
            scrim = Image.new("RGBA", (w, h), pal["bg_dark"] + (scrim_alpha,))
            photo = Image.alpha_composite(photo, scrim)
            canvas = photo
    return canvas


def _resolve_canva_template_id(brand_key: str, overlay_type: str) -> str:
    """Resolve optional Canva Brand Template ID from environment variables."""
    if brand_key == "culturegatha" and overlay_type == "jacket_design":
        tpl = os.getenv("CANVA_TEMPLATE_GATHA_JACKET", "").strip()
        if tpl:
            return tpl
    env_key = f"CANVA_TEMPLATE_{brand_key.upper()}_{overlay_type.upper()}"
    return os.getenv(env_key, "").strip()


def _resolve_brand_logo_file(brand_cfg: dict[str, Any]) -> Path | None:
    """Return local PNG/JPG logo asset for the brand if present."""
    brand_key = str(brand_cfg.get("brand_key") or "")
    candidates: list[Path] = []
    if brand_key == "theimpactstory":
        candidates.append(logo_path())
    else:
        candidates.append(REPO_ROOT / "assets" / f"{brand_key}_logo.png")
        candidates.append(REPO_ROOT / "assets" / "culturegatha_logo.png")
    for p in candidates:
        if p.is_file():
            return p
    return None


def tool_design_overlay(
    ctx: RouterContext,
    *,
    type: str,
    title: str,
    subtitle: str = "",
    brand: str = "culturegatha",
    background_image_path: str = "",
    tag: str = "",
    width: int = 0,
    height: int = 0,
) -> dict[str, Any]:
    """Render branded artwork via Canva Connect API (optional primary) -> HTML/CSS + Playwright (primary fallback) -> Pillow fallback."""
    t0 = time.monotonic()
    overlay_type = (type or "post_design").strip().lower()
    brand_cfg = get_brand_profile(brand)
    pal = brand_cfg["_palette"]
    handle = str(brand_cfg.get("handle") or "@culturegatha")
    tagline = str(brand_cfg.get("tagline") or "")
    bg_path = str(ctx.resolve_path(background_image_path)) if background_image_path else ""
    clean_title = (title or "").strip()
    clean_subtitle = (subtitle or "").strip()
    pill_label = (tag or (brand_cfg.get("series") or [""])[0] or brand_cfg.get("handle", "")).strip()

    if not clean_title:
        return {"ok": False, "error": "Overlay title cannot be empty."}

    out_png = ctx.next_file(f"design_{overlay_type}", ".png")

    # Resolve canonical dimensions & full-bleed background path
    default_dims = {
        "pip_title": (1080, 360),
        "banner_design": (1640, 624),
        "jacket_design": (1080, 1920),
        "story_banner": (1080, 1920),
        "post_design": (1080, 1350),
    }
    dw, dh = default_dims.get(overlay_type, (1080, 1350))
    w, h = (width or dw), (height or dh)

    resolved_bg = bg_path if (bg_path and Path(bg_path).is_file()) else ""
    if not resolved_bg and overlay_type != "pip_title":
        with ctx._lock:
            latest_vis = ctx._visual_paths[-1] if ctx._visual_paths else None
        if latest_vis is not None and latest_vis.is_file():
            resolved_bg = str(latest_vis)

    series_tag = (tag or "").strip()
    if not series_tag and brand_cfg["brand_key"] == "culturegatha" and overlay_type == "jacket_design":
        series_tag = "विसरलेला सुवर्णकाळ"
    elif not series_tag:
        series_tag = pill_label

    is_transparent = overlay_type == "pip_title"
    rec_media_type = "document" if is_transparent else "photo"
    caption_prefix = {
        "pip_title": "🧩 Transparent PiP title",
        "banner_design": "🖼️ Banner preview",
        "jacket_design": "🎬 Reel Jacket Cover preview",
        "story_banner": "📱 Story preview",
    }.get(overlay_type, "🖼️ Post preview")

    _log(f"design_overlay start -> {out_png.name} type={overlay_type} ({w}x{h}) brand={brand_cfg['brand_key']}")

    # TIER 1 (Optional Primary): Canva Connect REST API autofill & PNG export
    canva_tpl_id = _resolve_canva_template_id(brand_cfg["brand_key"], overlay_type)
    if canva_tpl_id:
        canva_png = canva_autofill_and_export(
            canva_tpl_id,
            resolved_bg or None,
            series_tag,
            clean_title,
            clean_subtitle,
            out_png=out_png,
        )
        if canva_png is not None and canva_png.is_file():
            with Image.open(canva_png) as im:
                cw, ch = im.size
            ctx.add_generated_file(canva_png)
            elapsed = round(time.monotonic() - t0, 2)
            _log(f"design_overlay OK -> {canva_png.name} via canva_autofill ({cw}x{ch}) in {elapsed}s")
            sent_now = _send_immediate_tool_preview(
                ctx,
                canva_png,
                media_type=rec_media_type,
                caption=f"{caption_prefix} ({cw}x{ch}) via Canva for {handle}\n{clean_title}",
                brand=brand_cfg["brand_key"],
            )
            return {
                "ok": True,
                "file_path": str(canva_png),
                "rel_path": ctx.to_rel_path(canva_png),
                "type": overlay_type,
                "brand": brand_cfg["brand_key"],
                "provider": "canva_autofill",
                "width": cw,
                "height": ch,
                "safe_zone": "1080x1350 (y=285..1635)" if overlay_type == "jacket_design" else f"{cw}x{ch}",
                "transparent": is_transparent,
                "recommended_media_type": rec_media_type,
                "telegram_preview_sent": sent_now,
                "elapsed_sec": elapsed,
            }

    # TIER 2 (Primary Fallback — Free & Instant): HTML/CSS + Playwright (Headless Chromium)
    tmp_sahyadri: Path | None = None
    try:
        pw_bg_path = resolved_bg
        if not pw_bg_path and overlay_type != "pip_title" and brand_cfg["brand_key"] == "culturegatha":
            fd, tmp_name = tempfile.mkstemp(prefix="sahyadri_bg_", suffix=".png")
            os.close(fd)
            tmp_sahyadri = Path(tmp_name)
            _make_culturegatha_cinematic_backdrop(w, h, pal).convert("RGB").save(tmp_sahyadri, format="PNG")
            pw_bg_path = str(tmp_sahyadri)

        pw_png = render_html_overlay_playwright(
            overlay_type=overlay_type,
            title=clean_title,
            subtitle=clean_subtitle,
            series_tag=series_tag,
            brand_key=brand_cfg["brand_key"],
            handle=handle,
            tagline=tagline,
            w=w,
            h=h,
            background_image_path=pw_bg_path or None,
            out_png=out_png,
            logo_image_path=_resolve_brand_logo_file(brand_cfg),
        )
        if pw_png is not None and pw_png.is_file():
            ctx.add_generated_file(pw_png)
            elapsed = round(time.monotonic() - t0, 2)
            _log(f"design_overlay OK -> {pw_png.name} via playwright_html ({w}x{h}) in {elapsed}s")
            sent_now = _send_immediate_tool_preview(
                ctx,
                pw_png,
                media_type=rec_media_type,
                caption=f"{caption_prefix} ({w}x{h}) for {handle}\n{clean_title}",
                brand=brand_cfg["brand_key"],
            )
            return {
                "ok": True,
                "file_path": str(pw_png),
                "rel_path": ctx.to_rel_path(pw_png),
                "type": overlay_type,
                "brand": brand_cfg["brand_key"],
                "provider": "playwright_html",
                "width": w,
                "height": h,
                "background_used": ctx.to_rel_path(Path(resolved_bg)) if resolved_bg else "cinematic_sahyadri_backdrop",
                "safe_zone": "1080x1350 (y=285..1635)" if overlay_type == "jacket_design" else f"{w}x{h}",
                "transparent": is_transparent,
                "recommended_media_type": rec_media_type,
                "telegram_preview_sent": sent_now,
                "elapsed_sec": elapsed,
            }
    finally:
        if tmp_sahyadri is not None:
            try:
                tmp_sahyadri.unlink(missing_ok=True)
            except OSError:
                pass

    # TIER 3 (Zero-Crash Tertiary Fallback): Upgraded Cinematic Pillow Renderer
    _log(f"design_overlay falling back to cinematic Pillow renderer for {overlay_type}")

    # 1. pip_title — Transparent RGBA PNG lower-third (1080x360)
    if overlay_type == "pip_title":
        w, h = (width or 1080), (height or 360)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow)
        card_box = (56, 72, w - 56, h - 56)
        sdraw.rounded_rectangle((card_box[0] + 4, card_box[1] + 8, card_box[2] + 4, card_box[3] + 8), radius=28, fill=(0, 0, 0, 150))
        canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(10)))

        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(card_box, radius=28, fill=pal["bg_dark"] + (232,), outline=pal["highlight"] + (255,), width=4)
        # Left vertical accent bar
        draw.rounded_rectangle((card_box[0] + 22, card_box[1] + 28, card_box[0] + 38, card_box[3] - 28), radius=8, fill=pal["accent"] + (255,))

        text_x = card_box[0] + 64
        text_w = (card_box[2] - 48) - text_x
        tf, tlines = _fit_wrapped_text(draw, clean_title, bold=True, max_size=50, min_size=30, max_width=text_w, max_lines=2)
        after_t = _draw_left_lines(draw, tlines, tf, text_x, card_box[1] + 34, pal["text_light"] + (255,), line_spacing=1.18)
        if clean_subtitle:
            sf, slines = _fit_wrapped_text(draw, clean_subtitle, bold=False, max_size=30, min_size=20, max_width=text_w, max_lines=2)
            _draw_left_lines(draw, slines, sf, text_x, after_t + 10, pal["highlight"] + (255,), line_spacing=1.22)

        hf = load_smart_font(handle, bold=True, size=22)
        hw = draw.textlength(handle, font=hf)
        draw.text((card_box[2] - hw - 32, card_box[3] - 40), handle, font=hf, fill=pal["parchment"] + (210,))

        canvas.save(out_png, format="PNG")
        ctx.add_generated_file(out_png)
        sent_now = _send_immediate_tool_preview(
            ctx,
            out_png,
            media_type="document",
            caption=f"🧩 Transparent PiP title ({w}x{h}) for {handle}\n{clean_title}",
            brand=brand_cfg["brand_key"],
        )
        return {
            "ok": True,
            "file_path": str(out_png),
            "rel_path": ctx.to_rel_path(out_png),
            "type": overlay_type,
            "brand": brand_cfg["brand_key"],
            "width": w,
            "height": h,
            "transparent": True,
            "recommended_media_type": "document",
            "telegram_preview_sent": sent_now,
        }

    # 2. banner_design — 1640x624 (or custom width x height)
    if overlay_type == "banner_design":
        w, h = (width or 1640), (height or 624)
        canvas = _compose_background(w, h, brand_cfg, bg_path, fade_bottom=False, scrim_alpha=150)
        draw = ImageDraw.Draw(canvas)
        # Subtle decorative border
        pad = 24
        draw.rounded_rectangle((pad, pad, w - pad, h - pad), radius=24, outline=pal["parchment"] + (190,), width=4)

        left_x = 88
        max_tw = int(w * 0.68)
        # Tag pill
        pf = load_smart_font(pill_label, bold=True, size=26)
        pw = draw.textlength(pill_label, font=pf)
        draw.rounded_rectangle((left_x, 76, left_x + pw + 48, 130), radius=27, fill=pal["accent"] + (255,))
        draw.text((left_x + 24, 88), pill_label, font=pf, fill=(255, 255, 255, 255))

        tf, tlines = _fit_wrapped_text(draw, clean_title, bold=True, max_size=72, min_size=40, max_width=max_tw, max_lines=2)
        after_t = _draw_left_lines(draw, tlines, tf, left_x, 162, pal["text_light"] + (255,), line_spacing=1.2, stroke_width=2, stroke_fill=pal["bg_dark"] + (200,))
        if clean_subtitle:
            sf, slines = _fit_wrapped_text(draw, clean_subtitle, bold=False, max_size=34, min_size=22, max_width=max_tw, max_lines=2)
            _draw_left_lines(draw, slines, sf, left_x, after_t + 18, pal["highlight"] + (255,), line_spacing=1.28)

        # Bottom tagline & handle + right badge
        tgf = load_smart_font(tagline, bold=True, size=26)
        draw.text((left_x, h - 86), f"{tagline}   •   {handle}", font=tgf, fill=pal["parchment"] + (235,))
        _draw_brand_badge(canvas, draw, brand_cfg, w - 185, h // 2, radius=96)

        canvas.convert("RGB").save(out_png, format="PNG")
        ctx.add_generated_file(out_png)
        sent_now = _send_immediate_tool_preview(
            ctx,
            out_png,
            media_type="photo",
            caption=f"🖼️ Banner preview ({w}x{h}) for {handle}\n{clean_title}",
            brand=brand_cfg["brand_key"],
        )
        return {
            "ok": True,
            "file_path": str(out_png),
            "rel_path": ctx.to_rel_path(out_png),
            "type": overlay_type,
            "brand": brand_cfg["brand_key"],
            "width": w,
            "height": h,
            "transparent": False,
            "recommended_media_type": "photo",
            "telegram_preview_sent": sent_now,
        }

    # 3. jacket_design — 1080x1920 cinematic full-bleed Reel cover (strict 1080x1350 central safe-zone y=285..1635)
    if overlay_type == "jacket_design":
        w, h = (width or 1080), (height or 1920)

        # Auto-use the latest generated visual from this run if Gemini omitted background_image_path
        resolved_bg = bg_path if (bg_path and Path(bg_path).is_file()) else ""
        if not resolved_bg:
            with ctx._lock:
                latest_vis = ctx._visual_paths[-1] if ctx._visual_paths else None
            if latest_vis is not None and latest_vis.is_file():
                resolved_bg = str(latest_vis)

        # Full-bleed 9:16 hero visual (never a flat brown box!)
        if resolved_bg:
            with Image.open(resolved_bg) as raw_bg:
                canvas = _cover_crop(raw_bg, w, h, top_ratio=0.22).convert("RGBA")
        elif brand_cfg["brand_key"] == "culturegatha":
            canvas = _make_culturegatha_cinematic_backdrop(w, h, pal)
        else:
            canvas = _make_gradient_backdrop(w, h, pal["bg_primary"], pal["bg_dark"], pal["highlight"])

        # Smooth dark cinematic gradient scrim: clear upper hero -> deep #1A0E08 across text zone & bottom
        scrim_dark = (26, 14, 8) if brand_cfg["brand_key"] == "culturegatha" else pal["bg_dark"]
        canvas = _apply_cinematic_jacket_scrim(canvas, dark_rgb=scrim_dark)

        # Subtle museum-print gold corner hairlines at safe-zone edges (zero heavy parchment wall!)
        corner_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        cd = ImageDraw.Draw(corner_layer)
        gold_line = (232, 190, 98, 105) if brand_cfg["brand_key"] == "culturegatha" else pal["highlight"] + (105,)
        m_x, top_sz, bot_sz, arm = 48, 294, 1626, 44
        for (px, py, sx, sy) in (
            (m_x, top_sz, 1, 1),
            (w - m_x, top_sz, -1, 1),
            (m_x, bot_sz, 1, -1),
            (w - m_x, bot_sz, -1, -1),
        ):
            cd.line((px, py, px + sx * arm, py), fill=gold_line, width=2)
            cd.line((px, py, px, py + sy * arm), fill=gold_line, width=2)
        canvas = Image.alpha_composite(canvas, corner_layer)

        # Subtle @culturegatha round emblem at top of the 1080x1350 safe zone (y ≈ 310)
        emblem_radius = 44
        emblem_cy = 342
        canvas = _draw_subtle_culturegatha_emblem(canvas, brand_cfg, w // 2, emblem_cy, radius=emblem_radius)

        # Sleek thin gold-accented series badge directly below emblem (e.g. विसरलेला सुवर्णकाळ)
        badge_text = (tag or "").strip()
        if not badge_text and brand_cfg["brand_key"] == "culturegatha":
            badge_text = "विसरलेला सुवर्णकाळ"
        elif not badge_text:
            badge_text = pill_label
        badge_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        bd = ImageDraw.Draw(badge_layer)
        pf = load_smart_font(badge_text, bold=True, size=27)
        pw = bd.textlength(badge_text, font=pf)
        pill_h = 48
        pill_pad_x = 34
        pill_y = emblem_cy + emblem_radius + 22  # y ≈ 408
        px0 = (w - pw) / 2 - pill_pad_x
        px1 = (w + pw) / 2 + pill_pad_x
        bd.rounded_rectangle(
            (px0, pill_y, px1, pill_y + pill_h),
            radius=pill_h // 2,
            fill=(26, 14, 8, 178),
            outline=(232, 190, 98, 225),
            width=2,
        )
        # Flanking tiny warm-saffron/gold diamond dots inside the sleek badge
        dot_y = pill_y + pill_h // 2
        for dot_x in (px0 + 16, px1 - 16):
            bd.polygon([(dot_x, dot_y - 4), (dot_x + 4, dot_y), (dot_x, dot_y + 4), (dot_x - 4, dot_y)], fill=(236, 77, 37, 235))
        bd.text(((w - pw) / 2, pill_y + 9), badge_text, font=pf, fill=(245, 228, 198, 250))
        canvas = Image.alpha_composite(canvas, badge_layer)

        # Dramatic bold Devanagari title in lower-middle third — NO enclosing box!
        measure_draw = ImageDraw.Draw(canvas)
        max_tw = w - 136
        tf, tlines = _fit_wrapped_text(
            measure_draw,
            clean_title,
            bold=True,
            max_size=102,
            min_size=56,
            max_width=max_tw,
            max_lines=3,
            line_spacing=1.18,
        )
        title_block_h = len(tlines) * int(round(tf.size * 1.18))

        sf, slines = None, []
        sub_block_h = 0
        if clean_subtitle:
            sf, slines = _fit_wrapped_text(
                measure_draw,
                clean_subtitle,
                bold=False,
                max_size=38,
                min_size=26,
                max_width=w - 170,
                max_lines=2,
                line_spacing=1.30,
            )
            sub_block_h = len(slines) * int(round(sf.size * 1.30))

        # Anchor title + ornamental divider + subtitle comfortably above the safe-zone footer (y=1485)
        divider_gap_top = 24
        divider_gap_bot = 26
        total_copy_h = title_block_h + (divider_gap_top + divider_gap_bot + sub_block_h if slines else 0)
        title_start_y = max(895, min(1135, 1425 - total_copy_h))

        # Royal palette: warm parchment #F5E4C6 with burnished warm gold #F9D142 / saffron accent on final line
        if brand_cfg["brand_key"] == "culturegatha":
            if len(tlines) >= 2:
                title_fills = [(245, 228, 198, 255)] * (len(tlines) - 1) + [(249, 209, 66, 255)]
            else:
                title_fills = [(245, 228, 198, 255)]
        else:
            title_fills = [(255, 255, 255, 255)]

        canvas, after_title_y = _draw_cinematic_centered_text(
            canvas,
            tlines,
            tf,
            w / 2,
            title_start_y,
            title_fills,
            line_spacing=1.18,
            shadow_blur=14,
            shadow_offset=(0, 8),
            stroke_width=2,
            stroke_fill=(20, 9, 4, 225),
        )

        # Thin ornamental gold divider line above the subtitle
        div_y = int(after_title_y) + divider_gap_top - 6
        canvas = _draw_ornamental_gold_divider(
            canvas,
            w // 2,
            div_y,
            width=420,
            gold_rgb=(232, 190, 98),
            accent_rgb=(236, 77, 37),
        )

        if sf and slines:
            canvas, _ = _draw_cinematic_centered_text(
                canvas,
                slines,
                sf,
                w / 2,
                div_y + divider_gap_bot,
                [(245, 228, 198, 245)],
                line_spacing=1.30,
                shadow_blur=8,
                shadow_offset=(0, 4),
                stroke_width=1,
                stroke_fill=(18, 8, 4, 195),
            )

        # Clean tagline + @culturegatha handle at bottom of the 1080x1350 safe zone (safely above y=1635)
        tgf = load_smart_font(tagline, bold=True, size=27)
        canvas, _ = _draw_cinematic_centered_text(
            canvas,
            [tagline],
            tgf,
            w / 2,
            1495,
            [(236, 217, 186, 240)],
            line_spacing=1.2,
            shadow_blur=6,
            shadow_offset=(0, 3),
            stroke_width=1,
            stroke_fill=(18, 8, 4, 180),
        )
        hf = load_smart_font(handle, bold=True, size=28)
        canvas, _ = _draw_cinematic_centered_text(
            canvas,
            [handle],
            hf,
            w / 2,
            1544,
            [(249, 209, 66, 255)],
            line_spacing=1.2,
            shadow_blur=6,
            shadow_offset=(0, 3),
            stroke_width=1,
            stroke_fill=(18, 8, 4, 190),
        )

        canvas.convert("RGB").save(out_png, format="PNG")
        ctx.add_generated_file(out_png)
        sent_now = _send_immediate_tool_preview(
            ctx,
            out_png,
            media_type="photo",
            caption=f"🎬 Reel Jacket Cover preview ({w}x{h}) for {handle}\n{clean_title}",
            brand=brand_cfg["brand_key"],
        )
        return {
            "ok": True,
            "file_path": str(out_png),
            "rel_path": ctx.to_rel_path(out_png),
            "type": overlay_type,
            "brand": brand_cfg["brand_key"],
            "width": w,
            "height": h,
            "background_used": ctx.to_rel_path(Path(resolved_bg)) if resolved_bg else "cinematic_sahyadri_backdrop",
            "safe_zone": "1080x1350 (y=285..1635)",
            "transparent": False,
            "recommended_media_type": "photo",
            "telegram_preview_sent": sent_now,
        }

    # 4. story_banner — 1080x1920 vertical story
    if overlay_type == "story_banner":
        w, h = (width or 1080), (height or 1920)
        canvas = _compose_background(w, h, brand_cfg, bg_path, fade_bottom=bool(bg_path), scrim_alpha=135)
        draw = ImageDraw.Draw(canvas)

        _draw_brand_badge(canvas, draw, brand_cfg, w // 2, 330, radius=68)

        pf = load_smart_font(pill_label, bold=True, size=28)
        pw = draw.textlength(pill_label, font=pf)
        pill_y = 860 if bg_path else 520
        draw.rounded_rectangle(((w - pw - 60) / 2, pill_y, (w + pw + 60) / 2, pill_y + 58), radius=29, fill=pal["accent"] + (255,))
        draw.text(((w - pw) / 2, pill_y + 12), pill_label, font=pf, fill=(255, 255, 255, 255))

        max_tw = w - 150
        tf, tlines = _fit_wrapped_text(draw, clean_title, bold=True, max_size=76, min_size=44, max_width=max_tw, max_lines=4)
        after_t = _draw_centered_lines(draw, tlines, tf, w / 2, pill_y + 94, pal["text_light"] + (255,), line_spacing=1.22, stroke_width=2, stroke_fill=pal["bg_dark"] + (210,))
        if clean_subtitle:
            sf, slines = _fit_wrapped_text(draw, clean_subtitle, bold=False, max_size=36, min_size=24, max_width=max_tw, max_lines=4)
            _draw_centered_lines(draw, slines, sf, w / 2, after_t + 26, pal["highlight"] + (255,), line_spacing=1.32)

        tgf = load_smart_font(tagline, bold=True, size=28)
        tgw = draw.textlength(tagline, font=tgf)
        draw.text(((w - tgw) / 2, 1545), tagline, font=tgf, fill=pal["parchment"] + (245,))
        hf = load_smart_font(handle, bold=True, size=28)
        hw = draw.textlength(handle, font=hf)
        draw.text(((w - hw) / 2, 1600), handle, font=hf, fill=pal["highlight"] + (255,))

        canvas.convert("RGB").save(out_png, format="PNG")
        ctx.add_generated_file(out_png)
        sent_now = _send_immediate_tool_preview(
            ctx,
            out_png,
            media_type="photo",
            caption=f"📱 Story preview ({w}x{h}) for {handle}\n{clean_title}",
            brand=brand_cfg["brand_key"],
        )
        return {
            "ok": True,
            "file_path": str(out_png),
            "rel_path": ctx.to_rel_path(out_png),
            "type": overlay_type,
            "brand": brand_cfg["brand_key"],
            "width": w,
            "height": h,
            "transparent": False,
            "recommended_media_type": "photo",
            "telegram_preview_sent": sent_now,
        }

    # 5. post_design (default) — 1080x1350 (4:5 portrait Instagram feed post)
    w, h = (width or 1080), (height or 1350)
    canvas = _compose_background(w, h, brand_cfg, bg_path, fade_bottom=bool(bg_path), scrim_alpha=140)
    draw = ImageDraw.Draw(canvas)

    margin_x = 74
    max_tw = w - 2 * margin_x
    if brand_cfg["brand_key"] == "culturegatha":
        draw.rectangle((14, 14, w - 14, h - 14), outline=pal["parchment"] + (220,), width=6)

    # Tag pill
    pill_y = 665 if bg_path else 255
    pf = load_smart_font(pill_label, bold=True, size=28)
    pw = draw.textlength(pill_label, font=pf)
    draw.rounded_rectangle((margin_x, pill_y, margin_x + pw + 56, pill_y + 60), radius=30, fill=pal["accent"] + (255,))
    draw.text((margin_x + 28, pill_y + 13), pill_label, font=pf, fill=(255, 255, 255, 255))

    # Title
    tf, tlines = _fit_wrapped_text(draw, clean_title, bold=True, max_size=70, min_size=40, max_width=max_tw, max_lines=3)
    after_t = _draw_left_lines(draw, tlines, tf, margin_x, pill_y + 88, pal["text_light"] + (255,), line_spacing=1.22, stroke_width=2, stroke_fill=pal["bg_dark"] + (200,))

    # Subtitle
    if clean_subtitle:
        sf, slines = _fit_wrapped_text(draw, clean_subtitle, bold=False, max_size=34, min_size=24, max_width=max_tw, max_lines=4)
        _draw_left_lines(draw, slines, sf, margin_x, after_t + 22, pal["highlight"] + (255,), line_spacing=1.34)

    # Footer separator + badge + tagline + handle
    draw.line((margin_x, h - 135, w - margin_x, h - 135), fill=pal["parchment"] + (120,), width=2)
    tgf = load_smart_font(tagline, bold=True, size=24)
    draw.text((margin_x, h - 102), tagline, font=tgf, fill=pal["parchment"] + (235,))
    hf = load_smart_font(handle, bold=True, size=28)
    hw = draw.textlength(handle, font=hf)
    draw.text((w - margin_x - hw, h - 104), handle, font=hf, fill=pal["highlight"] + (255,))
    if not bg_path:
        _draw_brand_badge(canvas, draw, brand_cfg, w - 150, 145, radius=68)

    canvas.convert("RGB").save(out_png, format="PNG")
    ctx.add_generated_file(out_png)
    sent_now = _send_immediate_tool_preview(
        ctx,
        out_png,
        media_type="photo",
        caption=f"🖼️ Post preview ({w}x{h}) for {handle}\n{clean_title}",
        brand=brand_cfg["brand_key"],
    )
    return {
        "ok": True,
        "file_path": str(out_png),
        "rel_path": ctx.to_rel_path(out_png),
        "type": "post_design",
        "brand": brand_cfg["brand_key"],
        "width": w,
        "height": h,
        "transparent": False,
        "recommended_media_type": "photo",
        "telegram_preview_sent": sent_now,
    }


# =============================================================================
# TOOL 4: render_reel_video(voiceover_path, visuals, script_segments, brand)
# =============================================================================


def _render_subtitle_overlay_png(
    text: str,
    brand: dict[str, Any],
    out_path: Path,
    w: int = 1080,
    h: int = 1920,
) -> tuple[Path, int]:
    """Render a tightly-cropped RGBA subtitle pill PNG using Pillow + RAQM (14x faster ffmpeg alpha-blend).

    Returns (png_path, y_offset_on_canvas).
    """
    pal = brand["_palette"]
    scratch = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(scratch)
    max_tw = w - 180
    font, lines = _fit_wrapped_text(
        sdraw,
        text.strip(),
        bold=True,
        max_size=46,
        min_size=30,
        max_width=max_tw,
        max_lines=3,
        line_spacing=1.28,
    )
    if not lines:
        Image.new("RGBA", (2, 2), (0, 0, 0, 0)).save(out_path, format="PNG")
        return out_path, 1400

    lh = int(round(font.size * 1.28))
    block_h = len(lines) * lh
    box_pad_y = 26
    box_h = block_h + 2 * box_pad_y
    # Keep strictly inside Instagram Reel safe zone (above y=1550 bottom chrome)
    box_bottom = 1520
    box_top = max(0, box_bottom - box_h)
    max_line_w = max(sdraw.textlength(ln, font=font) for ln in lines)
    box_w = min(w - 110, int(max_line_w) + 84)

    pad = 4
    crop_w = box_w + 2 * pad
    crop_h = box_h + 2 * pad
    canvas = Image.new("RGBA", (crop_w, crop_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle(
        (pad, pad, pad + box_w, pad + box_h),
        radius=26,
        fill=pal["bg_dark"] + (218,),
        outline=pal["highlight"] + (230,),
        width=3,
    )
    _draw_centered_lines(
        draw,
        lines,
        font,
        crop_w / 2,
        pad + box_pad_y - 4,
        pal["text_light"] + (255,),
        line_spacing=1.28,
        stroke_width=2,
        stroke_fill=(0, 0, 0, 200),
    )
    canvas.save(out_path, format="PNG")
    return out_path, max(0, box_top - pad)


def _render_reel_frame_overlay(brand: dict[str, Any], out_path: Path, w: int = 1080, h: int = 1920) -> Path:
    """Render subtle brand border & top badge overlay for the Reel video."""
    pal = brand["_palette"]
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    if brand["brand_key"] == "culturegatha":
        bw = 18
        draw.rectangle((0, 0, w, bw), fill=pal["parchment"] + (235,))
        draw.rectangle((0, h - bw, w, h), fill=pal["parchment"] + (235,))
        draw.rectangle((0, 0, bw, h), fill=pal["parchment"] + (235,))
        draw.rectangle((w - bw, 0, w, h), fill=pal["parchment"] + (235,))
        draw.rectangle((bw, bw, w - bw, h - bw), outline=pal["frame"] + (220,), width=4)
        _draw_brand_badge(canvas, draw, brand, w - 108, 290, radius=56)
    else:
        handle = str(brand.get("handle") or f"@{LOCKED_IG_USERNAME}")
        hf = load_smart_font(handle, bold=True, size=26)
        hw = draw.textlength(handle, font=hf)
        draw.rounded_rectangle((w - hw - 90, 260, w - 42, 314), radius=27, fill=pal["bg_dark"] + (185,))
        draw.text((w - hw - 66, 272), handle, font=hf, fill=(255, 255, 255, 255))
    canvas.save(out_path, format="PNG")
    return out_path


def _render_end_card_png(brand: dict[str, Any], tagline: str, out_path: Path, w: int = 1080, h: int = 1920) -> Path:
    pal = brand["_palette"]
    canvas = _make_gradient_backdrop(w, h, pal["bg_primary"], pal["bg_dark"], pal["highlight"])
    draw = ImageDraw.Draw(canvas)
    if brand["brand_key"] == "culturegatha":
        draw.rectangle((20, 20, w - 20, h - 20), outline=pal["parchment"] + (230,), width=8)
    _draw_brand_badge(canvas, draw, brand, w // 2, 740, radius=110)

    clean_tag = (tagline or brand.get("tagline") or "").strip()
    if clean_tag:
        tf, tlines = _fit_wrapped_text(draw, clean_tag, bold=True, max_size=56, min_size=34, max_width=w - 160, max_lines=3)
        _draw_centered_lines(draw, tlines, tf, w / 2, 930, pal["highlight"] + (255,), line_spacing=1.28)

    handle = str(brand.get("handle") or "@culturegatha")
    hf = load_smart_font(handle, bold=True, size=40)
    hw = draw.textlength(handle, font=hf)
    draw.text(((w - hw) / 2, 1140), handle, font=hf, fill=pal["text_light"] + (255,))
    canvas.convert("RGB").save(out_path, format="PNG")
    return out_path


def _normalize_script_segments(
    script_segments: list[Any],
    speech_duration: float,
    vo_offset: float = 0.25,
) -> list[dict[str, Any]]:
    """Convert list[str] or list[dict] into timed [{text, start, end}] segments."""
    if not script_segments:
        return []
    parsed: list[dict[str, Any]] = []
    has_explicit_times = True
    for item in script_segments:
        if isinstance(item, dict):
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            st = item.get("start")
            en = item.get("end")
            if st is None or en is None:
                has_explicit_times = False
            parsed.append({"text": txt, "start": st, "end": en})
        else:
            txt = str(item or "").strip()
            if txt:
                has_explicit_times = False
                parsed.append({"text": txt, "start": None, "end": None})

    if not parsed:
        return []

    if has_explicit_times:
        return [
            {"text": p["text"], "start": float(p["start"]), "end": float(p["end"])}
            for p in parsed
        ]

    weights = [max(4, len(p["text"])) for p in parsed]
    total_w = float(sum(weights))
    usable = max(3.0, speech_duration - 0.15)
    cur = vo_offset
    timed: list[dict[str, Any]] = []
    for p, wt in zip(parsed, weights):
        span = usable * (wt / total_w)
        timed.append({"text": p["text"], "start": round(cur, 2), "end": round(cur + max(0.6, span - 0.06), 2)})
        cur += span
    return timed


_FFMPEG_ASS_SUPPORT_CACHE: dict[str, bool] = {}


def _ffmpeg_has_ass_filter(ffmpeg_bin: str) -> bool:
    """Return True if the installed ffmpeg binary includes the libass `ass` subtitle filter."""
    cached = _FFMPEG_ASS_SUPPORT_CACHE.get(ffmpeg_bin)
    if cached is not None:
        return cached
    supported = False
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-nostdin", "-hide_banner", "-filters"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        supported = res.returncode == 0 and bool(re.search(r"\bass\b", res.stdout))
    except Exception:
        supported = False
    _FFMPEG_ASS_SUPPORT_CACHE[ffmpeg_bin] = supported
    return supported


def _escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape a filesystem path for ffmpeg filtergraph arguments like ass='...'."""
    s = str(path.resolve())
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace("[", "\\[").replace("]", "\\]")


def _has_video_motion_api() -> bool:
    """Return True if any optional image-to-video API (Runway, Kling, Luma, Veo) is configured."""
    return bool(
        os.getenv("RUNWAY_API_KEY", "").strip()
        or os.getenv("KLING_API_KEY", "").strip()
        or os.getenv("LUMA_API_KEY", "").strip()
        or os.getenv("VEO_ENABLE", "").strip().lower() in ("1", "true", "yes")
    )


def tool_render_reel_video(
    ctx: RouterContext,
    *,
    voiceover_path: str = "",
    visuals: list[str] | None = None,
    script_segments: list[Any] | None = None,
    brand: str = "culturegatha",
    cover_path: str = "",
    tagline: str = "",
) -> dict[str, Any]:
    """Stitch voiceover + AI motion/Ken Burns visuals + word-by-word ASS Marathi subtitles + ducked BGM/SFX + end card into an MP4."""
    t0 = time.monotonic()
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {"ok": False, "error": "ffmpeg is not installed in the runner environment.", "elapsed_sec": 0.0}

    brand_cfg = get_brand_profile(brand)
    vo_file = ctx.resolve_path(voiceover_path) if voiceover_path else None
    if vo_file is not None and not vo_file.is_file():
        vo_file = None

    visual_files: list[Path] = []
    for v in (visuals or []):
        vp = ctx.resolve_path(str(v))
        if vp.is_file():
            visual_files.append(vp)

    if cover_path:
        cp = ctx.resolve_path(cover_path)
        if cp.is_file() and cp not in visual_files:
            visual_files.insert(0, cp)

    # Cap visuals to at most 4 (e.g. cover + 3 scene visuals) so segment rendering stays well under 60s
    visual_files = visual_files[:4]

    out_mp4 = ctx.next_file("reel", ".mp4")
    fps = REEL_FPS
    w, h = 1080, 1920
    end_card_dur = 2.5

    vo_dur = _probe_media_duration(vo_file) if vo_file else 0.0
    if vo_dur <= 0.5:
        seg_count = len(script_segments or [])
        vo_dur = max(12.0, min(60.0, seg_count * 3.5 if seg_count else 15.0))

    vo_offset = 0.25
    speech_end = vo_offset + vo_dur + 0.35
    total_dur = round(speech_end + end_card_dur, 2)
    timed_subs = _normalize_script_segments(list(script_segments or []), vo_dur, vo_offset=vo_offset)[:MAX_SUBTITLE_SEGMENTS]

    _log(
        f"render_reel_video start: visuals={len(visual_files)} subs={len(timed_subs)} "
        f"vo_dur={vo_dur:.1f}s total={total_dur:.1f}s fps={fps} preset=ultrafast"
    )

    subtitle_engine = "none"
    motion_animated_count = 0
    bgm_used = ""
    sfx_used: list[str] = []

    with tempfile.TemporaryDirectory(prefix="router_reel_") as td:
        work = Path(td)
        if not visual_files:
            fallback_bg = work / "backdrop.png"
            pal = brand_cfg["_palette"]
            if brand_cfg["brand_key"] == "culturegatha":
                _make_culturegatha_cinematic_backdrop(w, h, pal).convert("RGB").save(fallback_bg, format="PNG")
            else:
                _make_gradient_backdrop(w, h, pal["bg_primary"], pal["bg_dark"], pal["highlight"]).convert("RGB").save(fallback_bg, format="PNG")
            visual_files = [fallback_bg]

        # 1. Build video segments across speech_end + end card (optional AI motion -> smooth ffmpeg Ken Burns)
        seg_t0 = time.monotonic()
        seg_paths: list[Path] = []
        n_vis = len(visual_files)
        shot_dur = speech_end / max(1, n_vis)
        video_exts = {".mp4", ".mov", ".mkv", ".webm"}
        motion_api_enabled = _has_video_motion_api()

        for idx, vf_path in enumerate(visual_files):
            seg_out = work / f"seg_{idx:02d}.mp4"
            dur = round(shot_dur, 3)
            s_t0 = time.monotonic()
            effective_vf = vf_path

            # Optional AI motion clip (Runway / Kling / Luma / Veo) for up to 2 still scenes,
            # falling back cleanly to ffmpeg Ken Burns if no key is configured or if it times out.
            if (
                motion_api_enabled
                and effective_vf.suffix.lower() not in video_exts
                and motion_animated_count < 2
            ):
                seg_hint = timed_subs[idx]["text"] if idx < len(timed_subs) else "cinematic golden-hour heritage scene"
                motion_prompt = (
                    f"Slow cinematic camera push-in, subtle atmospheric light rays and gentle parallax motion: {seg_hint[:140]}"
                )
                anim_mp4 = animate_visual_clip(
                    effective_vf,
                    motion_prompt,
                    out_mp4=work / f"anim_{idx:02d}.mp4",
                    duration_sec=5,
                    timeout_sec=55,
                )
                if anim_mp4 is not None and anim_mp4.is_file():
                    effective_vf = anim_mp4
                    motion_animated_count += 1

            if effective_vf.suffix.lower() in video_exts:
                vf = (
                    f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
                    f"crop={w}:{h},setsar=1,format=yuv420p"
                )
                cmd = [
                    ffmpeg_bin, "-nostdin", "-v", "error", "-y", "-stream_loop", "-1",
                    "-t", f"{dur:.3f}", "-i", str(effective_vf), "-an", "-vf", vf,
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "25", "-threads", "0",
                    "-pix_fmt", "yuv420p", "-r", str(fps),
                    str(seg_out),
                ]
            else:
                # Pre-scale ONCE in Pillow to 1160x2062 (7.4% zoom margin) & feed single frame to zoompan
                # (avoids -loop 1 + 4K per-frame software rescaling that previously took 6-10+ min!)
                pre_jpg = work / f"pre_{idx:02d}.jpg"
                with Image.open(effective_vf) as im:
                    _cover_crop(im, 1160, 2062).save(pre_jpg, format="JPEG", quality=90)
                frames = max(1, int(round(dur * fps)))
                vf = (
                    f"zoompan=z='1.0+0.06*on/{frames}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':"
                    f"d={frames}:s={w}x{h}:fps={fps},setsar=1,format=yuv420p"
                )
                cmd = [
                    ffmpeg_bin, "-nostdin", "-v", "error", "-y",
                    "-i", str(pre_jpg),
                    "-vf", vf,
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "25", "-threads", "0",
                    "-pix_fmt", "yuv420p", "-r", str(fps), "-t", f"{dur:.3f}",
                    str(seg_out),
                ]
            _log(f"SHELL START ffmpeg segment {idx + 1}/{n_vis} ({dur:.1f}s clip, timeout={FFMPEG_SEGMENT_TIMEOUT_SEC}s)")
            try:
                res = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=FFMPEG_SEGMENT_TIMEOUT_SEC,
                )
            except subprocess.TimeoutExpired:
                elapsed = round(time.monotonic() - t0, 2)
                msg = f"SHELL END ffmpeg segment {idx + 1}/{n_vis} timed out after {FFMPEG_SEGMENT_TIMEOUT_SEC}s"
                _log(msg)
                return {"ok": False, "timed_out": True, "elapsed_sec": elapsed, "error": msg}
            _log(f"SHELL END ffmpeg segment {idx + 1}/{n_vis} rc={res.returncode} in {time.monotonic() - s_t0:.2f}s")
            if res.returncode != 0:
                elapsed = round(time.monotonic() - t0, 2)
                return {"ok": False, "elapsed_sec": elapsed, "error": f"ffmpeg segment {idx + 1} failed: {res.stderr[-300:]}"}
            seg_paths.append(seg_out)

        # End card segment
        end_t0 = time.monotonic()
        end_png = _render_end_card_png(brand_cfg, tagline, work / "end_card.png", w=w, h=h)
        end_mp4 = work / "seg_end.mp4"
        _log(f"SHELL START ffmpeg end_card ({end_card_dur:.1f}s, timeout=30s)")
        try:
            res_end = subprocess.run(
                [
                    ffmpeg_bin, "-nostdin", "-v", "error", "-y", "-loop", "1", "-framerate", str(fps),
                    "-t", f"{end_card_dur:.3f}", "-i", str(end_png),
                    "-vf", f"scale={w}:{h},setsar=1,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "25", "-tune", "stillimage", "-threads", "0",
                    "-pix_fmt", "yuv420p", "-r", str(fps),
                    str(end_mp4),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 2)
            msg = "SHELL END ffmpeg end_card timed out after 30s"
            _log(msg)
            return {"ok": False, "timed_out": True, "elapsed_sec": elapsed, "error": msg}
        _log(f"SHELL END ffmpeg end_card rc={res_end.returncode} in {time.monotonic() - end_t0:.2f}s")
        if res_end.returncode != 0:
            elapsed = round(time.monotonic() - t0, 2)
            return {"ok": False, "elapsed_sec": elapsed, "error": f"ffmpeg end-card render failed: {res_end.stderr[-300:]}"}
        seg_paths.append(end_mp4)
        _log(f"render_reel_video segments+end_card done in {time.monotonic() - seg_t0:.1f}s (end_card={time.monotonic() - end_t0:.1f}s)")

        concat_list = work / "concat.txt"
        concat_list.write_text("".join(f"file '{p}'\n" for p in seg_paths), encoding="utf-8")
        base_video = work / "base_video.mp4"
        cat_t0 = time.monotonic()
        _log(f"SHELL START ffmpeg concat ({len(seg_paths)} segments, timeout=30s)")
        try:
            res_cat = subprocess.run(
                [ffmpeg_bin, "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(base_video)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 2)
            msg = "SHELL END ffmpeg concat timed out after 30s"
            _log(msg)
            return {"ok": False, "timed_out": True, "elapsed_sec": elapsed, "error": msg}
        _log(f"SHELL END ffmpeg concat rc={res_cat.returncode} in {time.monotonic() - cat_t0:.2f}s")
        if res_cat.returncode != 0:
            elapsed = round(time.monotonic() - t0, 2)
            return {"ok": False, "elapsed_sec": elapsed, "error": f"ffmpeg concat failed: {res_cat.stderr[-300:]}"}

        # 2. Word-by-Word Marathi Subtitles (OpenAI Whisper API / Faster-Whisper -> ASS + libass Noto Sans Devanagari)
        comp_t0 = time.monotonic()
        frame_png = _render_reel_frame_overlay(brand_cfg, work / "frame_overlay.png", w=w, h=h)
        lang_hint = "mr" if brand_cfg["brand_key"] == "culturegatha" else "en"

        ass_file: Path | None = None
        sub_pngs: list[tuple[Path, int, float, float]] = []
        word_items, ts_source = extract_word_timestamps(
            vo_file,
            fallback_segments=timed_subs,
            vo_offset=vo_offset,
            language=lang_hint,
        )
        if word_items and _ffmpeg_has_ass_filter(ffmpeg_bin):
            ass_file = build_ass_subtitles(
                word_items,
                work / "subs.ass",
                brand_key=brand_cfg["brand_key"],
                play_res_x=w,
                play_res_y=h,
            )
            subtitle_engine = f"ass_libass:{ts_source}"
            _log(f"Subtitles ready via {subtitle_engine} ({len(word_items)} words)")
        elif timed_subs:
            for idx, seg in enumerate(timed_subs):
                sp, sub_y = _render_subtitle_overlay_png(seg["text"], brand_cfg, work / f"sub_{idx:02d}.png", w=w, h=h)
                sub_pngs.append((sp, sub_y, float(seg["start"]), float(seg["end"])))
            subtitle_engine = "pillow_png_fallback"
            _log(f"Subtitles ready via {subtitle_engine} ({len(sub_pngs)} cards)")

        # 3. Resolve royalty-free BGM + transition SFX (local /assets/audio/ + optional ElevenLabs SFX API)
        bgm_file = resolve_bgm_track(brand_cfg["brand_key"])
        if bgm_file is not None:
            bgm_used = bgm_file.name

        el_sfx_enabled = os.getenv("ELEVENLABS_SFX_ENABLE", "").strip().lower() in ("1", "true", "yes")
        whoosh_file = resolve_sfx_track("whoosh")
        riser_file = resolve_sfx_track("riser")
        if el_sfx_enabled or (whoosh_file is None and os.getenv("ELEVENLABS_API_KEY", "").strip()):
            gen_w = generate_elevenlabs_sfx(
                "subtle cinematic cloth whoosh transition",
                work / "el_whoosh.mp3",
                duration_sec=0.7,
            )
            if gen_w is not None:
                whoosh_file = gen_w
        if el_sfx_enabled or (riser_file is None and os.getenv("ELEVENLABS_API_KEY", "").strip()):
            gen_r = generate_elevenlabs_sfx(
                "subtle warm cinematic tanpura heritage riser swell",
                work / "el_riser.mp3",
                duration_sec=1.5,
            )
            if gen_r is not None:
                riser_file = gen_r

        # Assemble ffmpeg inputs cleanly & track stream indices
        ff_inputs: list[str] = ["-i", str(base_video), "-i", str(frame_png)]
        next_in = 2
        for sp, _, _, _ in sub_pngs:
            ff_inputs.extend(["-i", str(sp)])
            next_in += 1

        vo_in_idx: int | None = None
        if vo_file is not None:
            ff_inputs.extend(["-i", str(vo_file)])
            vo_in_idx = next_in
            next_in += 1

        bgm_in_idx: int | None = None
        if bgm_file is not None:
            ff_inputs.extend(["-stream_loop", "-1", "-t", f"{total_dur:.2f}", "-i", str(bgm_file)])
            bgm_in_idx = next_in
            next_in += 1

        # Schedule subtle riser at hook opening (0.15s) and whoosh at scene cuts (up to 3 cuts)
        sfx_events: list[tuple[int, int, float, str]] = []  # (input_idx, delay_ms, volume, label)
        if riser_file is not None and riser_file.is_file():
            ff_inputs.extend(["-i", str(riser_file)])
            sfx_events.append((next_in, 150, 0.16, f"riser:{riser_file.name}"))
            sfx_used.append(riser_file.name)
            next_in += 1
        if whoosh_file is not None and whoosh_file.is_file() and n_vis > 1:
            for cut_k in range(1, min(n_vis, 4)):
                cut_ms = max(200, int(round((cut_k * shot_dur - 0.18) * 1000)))
                ff_inputs.extend(["-i", str(whoosh_file)])
                sfx_events.append((next_in, cut_ms, 0.22, f"whoosh_{cut_k}:{whoosh_file.name}"))
                next_in += 1
            sfx_used.append(whoosh_file.name)

        silent_in_idx: int | None = None
        if vo_in_idx is None and bgm_in_idx is None:
            ff_inputs.extend(["-f", "lavfi", "-t", f"{total_dur:.2f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
            silent_in_idx = next_in
            next_in += 1

        # Build video filter_complex chain (brand frame + ASS word-by-word subtitles OR Pillow PNG fallback)
        filters: list[str] = [f"[0:v][1:v]overlay=0:0:enable='lt(t,{speech_end:.2f})'[v0]"]
        prev = "v0"
        if ass_file is not None:
            escaped_ass = _escape_ffmpeg_filter_path(ass_file)
            filters.append(f"[{prev}]ass='{escaped_ass}'[vsub]")
            prev = "vsub"
        else:
            for idx, (_, sub_y, st, en) in enumerate(sub_pngs):
                in_idx = 2 + idx
                nxt = f"v{idx + 1}"
                filters.append(f"[{prev}][{in_idx}:v]overlay=(W-w)/2:{sub_y}:enable='between(t,{st:.2f},{en:.2f})'[{nxt}]")
                prev = nxt

        # Build audio filter_complex chain with automatic sidechaincompress BGM ducking + SFX mix
        delay_ms = int(round(vo_offset * 1000))
        fade_out_st = max(0.5, round(total_dur - 1.2, 2))
        a_fmt = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
        mix_labels: list[str] = []

        if vo_in_idx is not None and bgm_in_idx is not None:
            filters.append(
                f"[{vo_in_idx}:a]{a_fmt},adelay={delay_ms}|{delay_ms},apad=whole_dur={total_dur:.2f},asplit=2[vo_main][vo_sc]"
            )
            filters.append(
                f"[{bgm_in_idx}:a]{a_fmt},volume=0.28,afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out_st:.2f}:d=1.2[bgm_pre]"
            )
            filters.append(
                "[bgm_pre][vo_sc]sidechaincompress=threshold=0.025:ratio=6:attack=25:release=350:makeup=1[bgm_duck]"
            )
            mix_labels.extend(["[vo_main]", "[bgm_duck]"])
        elif vo_in_idx is not None:
            filters.append(
                f"[{vo_in_idx}:a]{a_fmt},adelay={delay_ms}|{delay_ms},apad=whole_dur={total_dur:.2f}[vo_main]"
            )
            mix_labels.append("[vo_main]")
        elif bgm_in_idx is not None:
            filters.append(
                f"[{bgm_in_idx}:a]{a_fmt},volume=0.45,afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out_st:.2f}:d=1.2[bgm_only]"
            )
            mix_labels.append("[bgm_only]")

        for s_idx, (in_i, s_delay_ms, s_vol, _) in enumerate(sfx_events):
            lbl = f"sfx_{s_idx}"
            filters.append(
                f"[{in_i}:a]{a_fmt},volume={s_vol:.2f},adelay={s_delay_ms}|{s_delay_ms},apad=whole_dur={total_dur:.2f}[{lbl}]"
            )
            mix_labels.append(f"[{lbl}]")

        if len(mix_labels) > 1:
            filters.append(
                f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0,"
                "alimiter=limit=0.95,loudnorm=I=-15:TP=-1.5:LRA=11[aout]"
            )
        elif len(mix_labels) == 1:
            filters.append(f"{mix_labels[0]}loudnorm=I=-15:TP=-1.5:LRA=11[aout]")
        else:
            filters.append(f"[{silent_in_idx}:a]anull[aout]")

        cmd_final = [
            ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-y",
            *ff_inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            f"[{prev}]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "25",
            "-threads",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            "-t",
            f"{total_dur:.2f}",
            str(out_mp4),
        ]
        _log(
            f"SHELL START ffmpeg final_composite (sub={subtitle_engine}, bgm={bgm_used or 'none'}, "
            f"sfx={len(sfx_events)}, {total_dur:.1f}s, timeout={FFMPEG_FINAL_TIMEOUT_SEC}s)"
        )
        try:
            res_fin = subprocess.run(
                cmd_final,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=FFMPEG_FINAL_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            elapsed = round(time.monotonic() - t0, 2)
            msg = f"SHELL END ffmpeg final_composite timed out after {FFMPEG_FINAL_TIMEOUT_SEC}s"
            _log(msg)
            return {"ok": False, "timed_out": True, "elapsed_sec": elapsed, "error": msg}
        _log(f"SHELL END ffmpeg final_composite rc={res_fin.returncode} in {time.monotonic() - comp_t0:.2f}s")
        if res_fin.returncode != 0 or not out_mp4.is_file():
            elapsed = round(time.monotonic() - t0, 2)
            return {"ok": False, "elapsed_sec": elapsed, "error": f"ffmpeg final composite failed: {res_fin.stderr[-400:]}"}

    size_mb = round(out_mp4.stat().st_size / (1024 * 1024), 2)
    actual_dur = round(_probe_media_duration(out_mp4) or total_dur, 2)
    rel_path = ctx.to_rel_path(out_mp4)
    ctx.add_generated_file(out_mp4)
    elapsed = round(time.monotonic() - t0, 2)
    _log(f"render_reel_video OK -> {out_mp4.name} ({actual_dur:.1f}s, {size_mb} MB) in {elapsed}s")
    sent_now = _send_immediate_tool_preview(
        ctx,
        out_mp4,
        media_type="video",
        caption=f"🎬 Reel preview ready ({actual_dur:.1f}s, {size_mb} MB) for {brand_cfg['handle']}\nReply 'Approve publish' when ready.",
        brand=brand_cfg["brand_key"],
    )
    return {
        "ok": True,
        "video_path": str(out_mp4),
        "rel_path": rel_path,
        "brand": brand_cfg["brand_key"],
        "duration_sec": actual_dur,
        "size_mb": size_mb,
        "subtitle_count": len(word_items) if ass_file is not None else len(timed_subs),
        "subtitle_engine": subtitle_engine,
        "motion_animated_clips": motion_animated_count,
        "bgm_track": bgm_used,
        "audio_ducking": bool(vo_file is not None and bgm_file is not None),
        "sfx_used": list(dict.fromkeys(sfx_used)),
        "telegram_preview_sent": sent_now,
        "elapsed_sec": elapsed,
        "github_raw_url": raw_github_url(rel_path),
        "github_blob_url": blob_github_url(rel_path),
    }


# =============================================================================
# TOOL 5: send_telegram_preview(file_path, media_type, caption)
# =============================================================================


def tool_send_telegram_preview(
    ctx: RouterContext,
    *,
    file_path: str,
    media_type: str = "photo",
    caption: str = "",
    account: str = "",
) -> dict[str, Any]:
    """Send rendered photo/video/document/audio preview directly to Telegram WITHOUT auto-publishing."""
    target_path = ctx.resolve_path(file_path)
    if not target_path.is_file():
        return {"ok": False, "error": f"Preview file not found: {file_path}"}

    mtype = (media_type or "photo").strip().lower()
    if mtype in ("image", "img", "png", "jpg", "jpeg"):
        mtype = "photo"
    elif mtype in ("reel", "mp4"):
        mtype = "video"

    clean_cap = clean_caption((caption or "").strip())
    rel_path = ctx.to_rel_path(target_path)
    raw_url = raw_github_url(rel_path)
    blob_url = blob_github_url(rel_path)

    # Commit preview asset to GitHub when git_push=True so raw_url is ready if user approves publish later!
    if ctx.git_push and not ctx.dry_run and target_path.is_file():
        git_t0 = time.monotonic()
        _log(f"SHELL START git_commit_and_push preview {target_path.name}")
        try:
            git_commit_and_push([target_path], f"Add AI Router preview {ctx.workspace_name}/{target_path.name}")
            _log(f"SHELL END git_commit_and_push preview {target_path.name} in {time.monotonic() - git_t0:.2f}s")
        except Exception as exc:
            _log(f"SHELL END git_commit_and_push preview failed in {time.monotonic() - git_t0:.2f}s: {exc}")

    already_sent = ctx.was_preview_sent(target_path)
    sent = False
    if ctx.token and ctx.chat_id:
        tg_t0 = time.monotonic()
        if already_sent:
            if clean_cap:
                _log(f"API START telegram send_caption_only (media {target_path.name} already sent directly)")
                sent = send_telegram_message(
                    f"📝 Ready-to-post caption for {target_path.name}:\n\n{clean_cap}",
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
                _log(f"API END telegram send_caption_only sent={sent} in {time.monotonic() - tg_t0:.2f}s")
            else:
                sent = True
        else:
            _log(f"API START telegram send_{mtype} {target_path.name} ({target_path.stat().st_size} bytes)")
            if mtype == "video":
                if target_path.stat().st_size < TELEGRAM_MAX_VIDEO_BYTES:
                    sent = send_telegram_video(
                        target_path,
                        caption=clean_cap,
                        chat_id=ctx.chat_id,
                        token=ctx.token,
                        reply_to_message_id=ctx.reply_to_message_id,
                    )
                else:
                    sent = send_telegram_message(
                        f"🎬 Preview Reel ready (exceeds 50 MB Telegram upload cap)\nGitHub: {blob_url}\n\n{clean_cap}",
                        chat_id=ctx.chat_id,
                        token=ctx.token,
                        reply_to_message_id=ctx.reply_to_message_id,
                    )
            elif mtype == "document":
                sent = send_telegram_document(
                    target_path,
                    caption=clean_cap,
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            elif mtype == "audio":
                sent = send_telegram_audio(
                    target_path,
                    caption=clean_cap,
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            else:
                sent = send_telegram_photo(
                    target_path,
                    caption=clean_cap,
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            _log(f"API END telegram send_{mtype} sent={sent} in {time.monotonic() - tg_t0:.2f}s")
    else:
        # Local/dry-run without Telegram credentials still succeeds cleanly
        sent = True

    ctx.mark_preview_sent(target_path)

    acct_key = "gatha" if normalize_brand_key(account or ctx.user_message) == "culturegatha" else "impact"
    ig_media_type = "reel" if mtype == "video" else "image"
    ctx.pending_approval_update = {
        "account": acct_key,
        "handle": "@culturegatha" if acct_key == "gatha" else f"@{LOCKED_IG_USERNAME}",
        "file_path": rel_path,
        "media_url": raw_url,
        "github_blob_url": blob_url,
        "media_type": ig_media_type,
        "caption": clean_cap,
        "created_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
    }

    return {
        "ok": True,
        "sent": sent,
        "media_type": mtype,
        "file_path": str(target_path),
        "rel_path": rel_path,
        "raw_url": raw_url,
        "github_blob_url": blob_url,
        "published": False,
        "next_step": "Preview sent for owner review. Do NOT publish until the owner replies to approve.",
    }


# =============================================================================
# TOOL 6: publish_to_instagram(account, media_url, caption)
# =============================================================================


def tool_publish_to_instagram(
    ctx: RouterContext,
    *,
    account: str,
    media_url: str,
    caption: str,
    media_type: str = "",
) -> dict[str, Any]:
    """Publish to @culturegatha or @theimpactstory via Composio ONLY after explicit owner confirmation."""
    if not ctx.explicit_publish_approved:
        return {
            "ok": False,
            "blocked": True,
            "error": (
                "Publishing blocked by safety gate: the owner has not explicitly approved/confirmed publishing "
                "in this message. Use send_telegram_preview first and ask the owner to reply 'Approve publish'."
            ),
        }

    target = resolve_page_target(account or "impact")
    clean_cap = clean_caption((caption or "").strip())
    resolved_url = (media_url or "").strip()

    # If Gemini passed a local repo file path, commit/push it so Meta/Composio can fetch it via raw GitHub URL
    if resolved_url and not resolved_url.lower().startswith(("http://", "https://")):
        local_file = ctx.resolve_path(resolved_url)
        if not local_file.is_file():
            return {"ok": False, "error": f"Local media file not found: {resolved_url}"}
        rel = ctx.to_rel_path(local_file)
        resolved_url = raw_github_url(rel)
        if ctx.git_push and not ctx.dry_run:
            git_t0 = time.monotonic()
            _log(f"SHELL START git_commit_and_push approved media {rel}")
            git_commit_and_push([local_file], f"Publish approved media {rel} ({target.key})")
            _log(f"SHELL END git_commit_and_push approved media in {time.monotonic() - git_t0:.2f}s")
            wait_t0 = time.monotonic()
            _log(f"API START wait_for_public_url {resolved_url} (timeout=60s)")
            wait_for_public_url(resolved_url, timeout_s=60)
            _log(f"API END wait_for_public_url in {time.monotonic() - wait_t0:.2f}s")

    if not resolved_url:
        return {"ok": False, "error": "media_url is required to publish to Instagram."}

    inferred_type = (media_type or "").strip().lower()
    if not inferred_type:
        inferred_type = "reel" if resolved_url.lower().endswith((".mp4", ".mov")) else "image"
    if inferred_type in ("video", "reels"):
        inferred_type = "reel"
    elif inferred_type in ("photo", "png", "jpg", "jpeg"):
        inferred_type = "image"

    if ctx.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "account": target.key,
            "handle": target.handle,
            "media_type": inferred_type,
            "media_url": resolved_url,
            "caption": clean_cap,
        }

    consumer_key = os.getenv("COMPOSIO_CONSUMER_KEY", "").strip()
    if not consumer_key:
        return {"ok": False, "error": "Missing COMPOSIO_CONSUMER_KEY secret — cannot publish to Instagram."}

    chk_t0 = time.monotonic()
    _log(f"API START check_media_urls {resolved_url}")
    missing = check_media_urls([resolved_url])
    _log(f"API END check_media_urls missing={len(missing)} in {time.monotonic() - chk_t0:.2f}s")
    if missing:
        return {"ok": False, "error": f"Media URL is not publicly reachable yet: {', '.join(missing)}"}

    publisher_kwargs: dict[str, Any] = {}
    if target.composio_account_id_env:
        acct_val = os.getenv(target.composio_account_id_env, "").strip() or target.composio_account_id
        if not acct_val:
            return {"ok": False, "error": f"Missing {target.composio_account_id_env} secret for {target.handle}."}
        if acct_val.isdigit():
            publisher_kwargs = {
                "ig_user_id": acct_val,
                "ig_username": target.ig_username,
                "ig_account": target.composio_account_id or None,
            }
        else:
            publisher_kwargs = {
                "ig_user_id": target.ig_user_id or "me",
                "ig_username": target.ig_username,
                "ig_account": acct_val,
            }
    else:
        publisher_kwargs = {
            "ig_user_id": LOCKED_IG_USER_ID,
            "ig_username": LOCKED_IG_USERNAME,
            "ig_account": LOCKED_IG_COMPOSIO_ACCOUNT,
        }

    pub_t0 = time.monotonic()
    _log(f"API START composio publish_instagram {target.handle} type={inferred_type}")
    try:
        publisher = ComposioPublisher(consumer_key, **publisher_kwargs)
        publisher.verify_ig_page_lock()
        media_id, permalink = publisher.publish_instagram(
            {
                "type": inferred_type,
                "media": [resolved_url],
                "caption": clean_cap,
                "share_to_feed": True,
            }
        )
        _log(f"API END composio publish_instagram {target.handle} media_id={media_id} in {time.monotonic() - pub_t0:.2f}s")
    except Exception as exc:
        _log(f"API END composio publish_instagram {target.handle} failed in {time.monotonic() - pub_t0:.2f}s: {exc}")
        return {"ok": False, "error": f"Composio publish failed for {target.handle}: {exc}"}

    res = {
        "ok": True,
        "published": True,
        "account": target.key,
        "handle": target.handle,
        "ig_user_id": publisher.ig_user_id,
        "ig_media_id": media_id,
        "permalink": permalink or f"https://www.instagram.com/{target.ig_username}/",
        "media_type": inferred_type,
        "media_url": resolved_url,
    }
    ctx.published_result = res
    ctx.pending_approval_update = {}  # clear pending approval after successful publish
    return res


# =============================================================================
# GEMINI INTERACTIONS API TOOL DECLARATIONS
# =============================================================================

ROUTER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "generate_voiceover",
        "description": (
            "Generate Marathi, Hindi, or English voiceover narration audio (.mp3) using ElevenLabs API "
            "(ELEVENLABS_API_KEY) with automatic Gemini TTS / free TTS fallback. Returns audio_path and duration_sec."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Exact spoken narration script (simple spoken Marathi for @culturegatha addressing 'मंडळी', or warm Indian-English for @theimpactstory).",
                },
                "voice_id": {
                    "type": "string",
                    "description": "Optional ElevenLabs voice ID or pool key ('monika_warm', 'monika_upbeat', 'ruhaan_soft', 'viraj', 'ahmed', or 'gatha'). Leave empty for automatic brand/language selection.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "type": "function",
        "name": "generate_visual",
        "description": (
            "Generate a high-resolution brand-aligned image using Gemini Image Generation (matching "
            "brands/culturegatha.json or brands/theimpactstory.json) with automatic fallback. Returns image_path."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Detailed visual scene description (no text inside the generated image).",
                },
                "aspect_ratio": {
                    "type": "string",
                    "enum": ["9:16", "4:5", "1:1", "16:9", "3:4"],
                    "description": "Target aspect ratio ('9:16' for Reels/Stories/Jackets, '4:5' for Posts, '16:9' for Banners).",
                },
                "style": {
                    "type": "string",
                    "description": "Brand key or visual aesthetic ('culturegatha' or 'theimpactstory', optionally with extra style cues).",
                },
            },
            "required": ["prompt", "aspect_ratio", "style"],
        },
    },
    {
        "type": "function",
        "name": "design_overlay",
        "description": (
            "Render branded graphic design artwork or transparent overlay PNG using brand colors & Marathi/English fonts: "
            "'post_design' (1080x1350), 'banner_design' (1640x624 or custom), 'pip_title' (transparent PNG lower-third), "
            "'jacket_design' (1080x1920 Reel cover with 1080x1350 central safe-zone), or 'story_banner' (1080x1920)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": ["post_design", "banner_design", "pip_title", "jacket_design", "story_banner"],
                    "description": "Overlay/artwork layout type to render.",
                },
                "title": {
                    "type": "string",
                    "description": "Primary bold headline/title (Marathi Devanagari for @culturegatha, English for @theimpactstory).",
                },
                "subtitle": {
                    "type": "string",
                    "description": "Supporting subtitle or one-line hook.",
                },
                "brand": {
                    "type": "string",
                    "enum": ["culturegatha", "theimpactstory", "gatha", "impact"],
                    "description": "Target brand config to apply ('culturegatha'/'gatha' or 'theimpactstory'/'impact').",
                },
                "background_image_path": {
                    "type": "string",
                    "description": "Optional image_path returned by generate_visual to composite behind the design.",
                },
                "tag": {
                    "type": "string",
                    "description": "Optional short series/category pill label (e.g. 'सणामागची गोष्ट' or 'CSR SPOTLIGHT').",
                },
                "width": {
                    "type": "integer",
                    "description": "Optional custom pixel width (mainly for banner_design; 0 uses default).",
                },
                "height": {
                    "type": "integer",
                    "description": "Optional custom pixel height (mainly for banner_design; 0 uses default).",
                },
            },
            "required": ["type", "title", "subtitle", "brand"],
        },
    },
    {
        "type": "function",
        "name": "render_reel_video",
        "description": (
            "Stitch voiceover audio + visuals + burned-in Marathi/Hindi/English subtitles + branded end card into "
            "a 1080x1920 H.264/AAC .mp4 Reel using ffmpeg. Returns video_path and github_raw_url."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "voiceover_path": {
                    "type": "string",
                    "description": "audio_path returned by generate_voiceover.",
                },
                "visuals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of local image/video paths returned by generate_visual or design_overlay.",
                },
                "script_segments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered short subtitle chunks (6-12 words each, matching the spoken script) to burn onto the Reel.",
                },
                "brand": {
                    "type": "string",
                    "enum": ["culturegatha", "theimpactstory", "gatha", "impact"],
                    "description": "Target brand config ('culturegatha'/'gatha' or 'theimpactstory'/'impact').",
                },
                "cover_path": {
                    "type": "string",
                    "description": "Optional jacket_design cover image path to open the Reel with.",
                },
                "tagline": {
                    "type": "string",
                    "description": "Optional end-card tagline override (defaults to brand config tagline).",
                },
            },
            "required": ["voiceover_path", "visuals", "script_segments", "brand"],
        },
    },
    {
        "type": "function",
        "name": "send_telegram_preview",
        "description": (
            "Send a rendered image (sendPhoto), transparent PNG (sendDocument), audio (sendAudio), or Reel video "
            "(sendVideo) directly to the owner's Telegram chat for review WITHOUT publishing to Instagram."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Local file path returned by generate_visual, design_overlay, generate_voiceover, or render_reel_video.",
                },
                "media_type": {
                    "type": "string",
                    "enum": ["photo", "video", "document", "audio"],
                    "description": "Telegram delivery format ('photo' for posts/banners/jackets/stories, 'video' for .mp4 Reels, 'document' for transparent pip_title PNGs, 'audio' for voiceovers).",
                },
                "caption": {
                    "type": "string",
                    "description": "Ready-to-post Instagram caption or preview summary to accompany the preview.",
                },
                "account": {
                    "type": "string",
                    "enum": ["culturegatha", "theimpactstory", "gatha", "impact"],
                    "description": "Intended Instagram account if the owner later approves publishing.",
                },
            },
            "required": ["file_path", "media_type", "caption"],
        },
    },
    {
        "type": "function",
        "name": "publish_to_instagram",
        "description": (
            "Publish an approved image or Reel directly to @culturegatha (gatha) or @theimpactstory (impact) via "
            "Composio. CRITICAL: ONLY call this tool when the owner has EXPLICITLY approved/confirmed publishing!"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "account": {
                    "type": "string",
                    "enum": ["gatha", "culturegatha", "impact", "theimpactstory"],
                    "description": "Target Instagram account alias ('gatha' for @culturegatha, 'impact' for @theimpactstory).",
                },
                "media_url": {
                    "type": "string",
                    "description": "Public raw GitHub URL (or local file path) of the approved image or .mp4 Reel.",
                },
                "caption": {
                    "type": "string",
                    "description": "Final ready-to-post caption (no Source/Credit/Representative lines).",
                },
                "media_type": {
                    "type": "string",
                    "enum": ["reel", "image"],
                    "description": "Instagram media type ('reel' for .mp4 video, 'image' for PNG/JPG post).",
                },
            },
            "required": ["account", "media_url", "caption"],
        },
    },
]


def _execute_router_tool(ctx: RouterContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one Gemini function_call to the matching local Python tool with timing & error reporting."""
    args = dict(arguments or {})
    t0 = time.monotonic()
    _log(f"Tool START: {name}")
    try:
        if name == "generate_voiceover":
            result = tool_generate_voiceover(
                ctx,
                text=str(args.get("text") or ""),
                voice_id=str(args.get("voice_id") or ""),
            )
        elif name == "generate_visual":
            result = tool_generate_visual(
                ctx,
                prompt=str(args.get("prompt") or ""),
                aspect_ratio=str(args.get("aspect_ratio") or "9:16"),
                style=str(args.get("style") or "culturegatha"),
            )
        elif name == "design_overlay":
            result = tool_design_overlay(
                ctx,
                type=str(args.get("type") or "post_design"),
                title=str(args.get("title") or ""),
                subtitle=str(args.get("subtitle") or ""),
                brand=str(args.get("brand") or "culturegatha"),
                background_image_path=str(args.get("background_image_path") or ""),
                tag=str(args.get("tag") or ""),
                width=int(args.get("width") or 0),
                height=int(args.get("height") or 0),
            )
        elif name == "render_reel_video":
            result = tool_render_reel_video(
                ctx,
                voiceover_path=str(args.get("voiceover_path") or ""),
                visuals=list(args.get("visuals") or []),
                script_segments=list(args.get("script_segments") or []),
                brand=str(args.get("brand") or "culturegatha"),
                cover_path=str(args.get("cover_path") or ""),
                tagline=str(args.get("tagline") or ""),
            )
        elif name == "send_telegram_preview":
            result = tool_send_telegram_preview(
                ctx,
                file_path=str(args.get("file_path") or ""),
                media_type=str(args.get("media_type") or "photo"),
                caption=str(args.get("caption") or ""),
                account=str(args.get("account") or ""),
            )
        elif name == "publish_to_instagram":
            result = tool_publish_to_instagram(
                ctx,
                account=str(args.get("account") or "impact"),
                media_url=str(args.get("media_url") or ""),
                caption=str(args.get("caption") or ""),
                media_type=str(args.get("media_type") or ""),
            )
        else:
            result = {"ok": False, "error": f"Unknown tool '{name}'."}
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    elapsed = round(time.monotonic() - t0, 2)
    result.setdefault("elapsed_sec", elapsed)
    ctx.record_tool_trace({"tool": name, "elapsed_sec": elapsed, "arguments": args, "result": result})

    ok = bool(result.get("ok"))
    timed_out = bool(result.get("timed_out"))
    provider = str(result.get("provider") or "")
    detail = f" ({provider})" if provider else ""
    if ok:
        ctx.report_progress(f"✅ {name}{detail} — {elapsed:.1f}s")
    elif result.get("capped"):
        ctx.report_progress(f"ℹ️ {name} skipped (cap {MAX_VISUALS_PER_RUN}/run) — {elapsed:.1f}s")
    else:
        icon = "⏱️" if timed_out else "❌"
        err_short = str(result.get("error") or "unknown error")[:180]
        ctx.report_progress(f"{icon} {name} failed ({elapsed:.1f}s): {err_short}")
        # Also send an explicit standalone Telegram notice if a critical tool times out or fails
        if ctx.token and ctx.chat_id and name in ("generate_voiceover", "render_reel_video", "send_telegram_preview", "publish_to_instagram"):
            try:
                send_telegram_message(
                    f"{icon} Tool `{name}` {'timed out' if timed_out else 'failed'} after {elapsed:.1f}s:\n{err_short}",
                    chat_id=ctx.chat_id,
                    token=ctx.token,
                    reply_to_message_id=ctx.reply_to_message_id,
                )
            except Exception as exc:
                _log(f"Non-fatal Telegram error notice failed: {exc}")

    return result


def _build_timeout_visual_fallback(ctx: RouterContext, args: dict[str, Any], elapsed_sec: float) -> dict[str, Any]:
    """Synthesize a quick procedural brand backdrop if a parallel generate_visual worker stalls past ceiling."""
    norm_ratio = _normalize_aspect_ratio(str(args.get("aspect_ratio") or "9:16"))
    brand = get_brand_profile(str(args.get("style") or "culturegatha"))
    dims_map = {"9:16": (1080, 1920), "4:5": (1080, 1350), "16:9": (1920, 1080), "1:1": (1080, 1080)}
    w, h = dims_map.get(norm_ratio, (1080, 1920))
    out_png = ctx.next_file("visual_fb", ".png")
    if brand["brand_key"] == "culturegatha":
        bg = _make_culturegatha_cinematic_backdrop(w, h, brand["_palette"])
        provider_label = "cinematic_sahyadri_backdrop"
    else:
        bg = _make_gradient_backdrop(w, h, brand["_palette"]["bg_primary"], brand["_palette"]["bg_dark"], brand["_palette"]["highlight"])
        provider_label = "procedural_brand_backdrop"
    bg.convert("RGB").save(out_png, format="PNG")
    ctx.add_generated_file(out_png)
    ctx.record_visual_path(out_png)
    _log(f"generate_visual hard-timeout fallback -> {out_png.name} after {elapsed_sec:.1f}s")
    sent_now = _send_immediate_tool_preview(
        ctx,
        out_png,
        media_type="photo",
        caption=f"🎨 Cinematic heritage backdrop ({out_png.name}, {w}x{h}) for {brand['handle']}",
        brand=brand["brand_key"],
    )
    return {
        "ok": True,
        "image_path": str(out_png),
        "rel_path": ctx.to_rel_path(out_png),
        "aspect_ratio": norm_ratio,
        "brand": brand["brand_key"],
        "provider": provider_label,
        "width": w,
        "height": h,
        "ai_generated": False,
        "telegram_preview_sent": sent_now,
        "timed_out": True,
        "elapsed_sec": round(elapsed_sec, 2),
        "warnings": [f"Worker exceeded hard {PARALLEL_BATCH_TIMEOUT_SEC}s parallel ceiling; substituted brand backdrop."],
    }


def _execute_tool_batch(
    ctx: RouterContext,
    parsed_calls: list[tuple[str, str, dict[str, Any]]],
) -> list[tuple[str, str, dict[str, Any]]]:
    """Execute a turn's tool calls, running consecutive independent media calls in parallel with a hard ceiling."""
    results: list[tuple[str, str, dict[str, Any]] | None] = [None] * len(parsed_calls)
    i = 0
    while i < len(parsed_calls):
        fc_name = parsed_calls[i][0]
        if fc_name in PARALLEL_SAFE_TOOLS:
            j = i + 1
            while j < len(parsed_calls) and parsed_calls[j][0] in PARALLEL_SAFE_TOOLS:
                j += 1
            batch = parsed_calls[i:j]
            batch_t0 = time.monotonic()
            _log(
                f"Executing {len(batch)} media tool call(s) "
                f"(hard ceiling={PARALLEL_BATCH_TIMEOUT_SEC}s): {[b[0] for b in batch]}"
            )
            # Do NOT use `with ThreadPoolExecutor(...)` because __exit__ calls shutdown(wait=True),
            # which would hang forever if a network thread stalls past its deadline.
            pool = ThreadPoolExecutor(max_workers=min(4, len(batch)))
            fut_to_meta = {
                pool.submit(_execute_router_tool, ctx, b_name, b_args): (i + offset, b_name, b_id, b_args)
                for offset, (b_name, b_id, b_args) in enumerate(batch)
            }
            try:
                for fut in as_completed(fut_to_meta, timeout=PARALLEL_BATCH_TIMEOUT_SEC):
                    slot, b_name, b_id, _ = fut_to_meta[fut]
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    results[slot] = (b_name, b_id, res)
            except FuturesTimeoutError:
                elapsed_batch = time.monotonic() - batch_t0
                _log(f"Media tool batch hit hard {PARALLEL_BATCH_TIMEOUT_SEC}s ceiling after {elapsed_batch:.1f}s")
            finally:
                for fut, (slot, b_name, b_id, b_args) in fut_to_meta.items():
                    if results[slot] is None:
                        fut.cancel()
                        elapsed_batch = round(time.monotonic() - batch_t0, 2)
                        if b_name == "generate_visual":
                            res = _build_timeout_visual_fallback(ctx, b_args, elapsed_batch)
                        else:
                            res = {
                                "ok": False,
                                "timed_out": True,
                                "elapsed_sec": elapsed_batch,
                                "error": f"Tool '{b_name}' exceeded hard {PARALLEL_BATCH_TIMEOUT_SEC}s timeout.",
                            }
                        ctx.record_tool_trace({"tool": b_name, "elapsed_sec": elapsed_batch, "arguments": b_args, "result": res})
                        ctx.report_progress(f"⏱️ {b_name} timed out at {elapsed_batch:.1f}s (fallback applied)" if b_name == "generate_visual" else f"⏱️ {b_name} timed out at {elapsed_batch:.1f}s")
                        results[slot] = (b_name, b_id, res)
                pool.shutdown(wait=False, cancel_futures=True)
            i = j
        else:
            b_name, b_id, b_args = parsed_calls[i]
            results[i] = (b_name, b_id, _execute_router_tool(ctx, b_name, b_args))
            i += 1
    return [r for r in results if r is not None]


def _build_router_system_instruction(pending_approval: dict[str, Any] | None = None) -> str:
    """Build the comprehensive system instruction embedding both brand configs and strict safety rules."""
    gatha_cfg = get_brand_profile("culturegatha")
    impact_cfg = get_brand_profile("theimpactstory")
    today_ist = dt.datetime.now(IST).date().isoformat()

    pending_block = ""
    if pending_approval and pending_approval.get("media_url"):
        pending_block = (
            "\nPENDING PREVIEW AWAITING OWNER APPROVAL:\n"
            + json.dumps(pending_approval, ensure_ascii=False, indent=2)
            + "\nIf the owner explicitly approves/confirms publishing this preview, call `publish_to_instagram` with these exact values.\n"
        )

    gatha_rules = "\n".join(f"  - {r}" for r in gatha_cfg.get("style_rules", []))
    impact_rules = "\n".join(f"  - {r}" for r in impact_cfg.get("style_rules", []))

    return f"""You are the autonomous **Media Network Bot AI Creative Director & Tool Router** for two Instagram brands:

1. **@culturegatha** (alias: `gatha` — Culture Gatha, Marathi heritage storytelling):
   - Language: Simple spoken Marathi (Devanagari script, `mr`)
   - Tagline: "{gatha_cfg.get('tagline')}"
   - Series: {", ".join(gatha_cfg.get("series", []))}
   - Format: Vertical Reel 1080x1920 (central safe area 1080x1350), 45–75s
   - Rules:
{gatha_rules}

2. **@theimpactstory** (alias: `impact` — The Impact Story, DEFAULT if no brand is named):
   - Language: Warm Indian-English (`en`, The Better India style)
   - Tagline: "{impact_cfg.get('tagline')}"
   - Rules:
{impact_rules}

Today's date (IST): {today_ist}.{pending_block}

AVAILABLE TOOLS & HOW TO ORCHESTRATE THEM (STRICT {MAX_TURNS}-TURN PARALLEL WORKFLOW):
- You have a hard limit of **{MAX_TURNS} turns total**, so batch independent calls in Turn 1!
- NOTE: `generate_visual`, `design_overlay`, and `render_reel_video` AUTOMATICALLY send the generated photo/video directly to Telegram immediately after creation (`telegram_preview_sent: true`) — you do NOT need an extra turn just to send the media preview!
- When asked to **make a full Reel** (e.g. "Make a Marathi Reel on why tilgul is given on Sankranti"):
  1. Write a crisp spoken script following the brand's rules (for @culturegatha: immediate surprising-fact hook addressing 'मंडळी', simple spoken Marathi body with 'अशी श्रद्धा आहे' belief framing for miracles, one specific ending question, no political/caste disputes).
  2. **IN TURN 1 (IN PARALLEL IN ONE SINGLE RESPONSE)**: call `generate_voiceover(text, voice_id)` AND 2–3 `generate_visual(prompt, aspect_ratio="9:16", style=<brand>)` calls simultaneously! NEVER call more than {MAX_VISUALS_PER_RUN} `generate_visual` calls per Reel (keep prompts clean, zero embedded text).
  3. **IN TURN 2**: call `render_reel_video(voiceover_path, visuals, script_segments, brand)` with 8–{MAX_SUBTITLE_SEGMENTS} concise subtitle chunks (6–10 words each) matching the spoken script. The rendered MP4 is automatically sent to Telegram immediately.
  4. **IN TURN 3**: reply directly with the ready-to-post caption and ask the owner to reply **"Approve publish"** when ready (no extra preview turn needed unless you want to push a separate caption).
- When asked to **design a graphic / post / banner / cover / story / transparent lower-third (PiP)**:
  1. Optionally call `generate_visual(...)` first if a background visual enhances the design (skip background for `pip_title` which must stay transparent PNG!).
  2. Call `design_overlay(type=..., title=..., subtitle=..., brand=..., background_image_path=...)` — the rendered image is sent directly to Telegram immediately.
  3. Reply directly with the ready-to-post caption and ask the owner to reply **"Approve publish"** if they want it posted live.
- When asked ONLY for a **voiceover**:
  1. Call `generate_voiceover(text, voice_id)` and `send_telegram_preview(file_path=..., media_type="audio", caption=...)`.
- When asked ONLY for a **script, caption, brainstorm, or strategy advice**:
  - Reply directly with crisp, well-structured text — do NOT waste tool calls generating unnecessary media.

CRITICAL SAFETY RULES:
- **NEVER call `publish_to_instagram`** unless the user's current message EXPLICITLY approves/confirms publishing (e.g. "approve", "publish it now", "yes post to @culturegatha").
- Clearly tell the owner the preview is ready and ask them to reply **"Approve publish"** if they want it published live.
- NEVER include "Source:", "Sources:", "Photo:", "Credit:", "Video credit:", or "Representative photo/footage" in any caption.
- Match the user's language in your final Telegram reply (Marathi / Hindi / English)."""


def run_ai_router(
    user_message: str,
    *,
    chat_id: str = "",
    token: str = "",
    reply_to_message_id: int | None = None,
    dry_run: bool = False,
    git_push: bool = False,
    existing_ack_id: int | None = None,
    max_turns: int = MAX_TURNS,
) -> dict[str, Any]:
    """Execute the stateful Gemini Interactions API function-calling loop for one user request."""
    effective_max_turns = max(1, min(int(max_turns), MAX_TURNS))
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        err = "Missing GEMINI_API_KEY secret — cannot run AI Function Calling Router."
        update_or_send_telegram_message(
            existing_ack_id,
            f"❌ {err}",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "ai_router", "status": "error", "error": err}

    from google import genai

    ts_name, workspace_dir = make_timestamp_folder()
    state = load_state()
    pending_approval = state.get("pending_approval") if isinstance(state.get("pending_approval"), dict) else None

    ack_id = existing_ack_id
    if ack_id:
        edit_telegram_message(ack_id, "🧠 AI Router planning & selecting tools...", chat_id=chat_id, token=token)
    elif token and chat_id:
        ack_id = send_telegram_message_returning_id(
            "🧠 AI Router planning & selecting tools...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )

    ctx = RouterContext(
        workspace_dir=workspace_dir,
        workspace_name=ts_name,
        user_message=user_message,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
        explicit_publish_approved=is_explicit_publish_approval(user_message),
        ack_id=ack_id,
    )
    _log(f"AI Router start workspace={ts_name} max_turns={effective_max_turns} dry_run={dry_run} msg={user_message[:100]!r}")

    system_instruction = _build_router_system_instruction(pending_approval=pending_approval)
    primary_model = (os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    models_to_try = list(dict.fromkeys([primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite"]))

    client = genai.Client(
        api_key=api_key,
        http_options={
            "timeout": GEMINI_ROUTER_TIMEOUT_MS,
            "retry_options": {"attempts": GEMINI_ROUTER_MAX_RETRIES + 1, "max_delay": 3.0},
        },
    )
    final_text = ""
    chosen_model = primary_model
    last_err = ""
    overall_timed_out = False

    for candidate_model in models_to_try:
        try:
            chosen_model = candidate_model
            current_input: Any = user_message
            previous_id: str | None = None
            interaction = None

            for turn_idx in range(effective_max_turns):
                if (time.monotonic() - ctx.started_at) >= ROUTER_OVERALL_TIMEOUT_SEC:
                    overall_timed_out = True
                    last_err = f"AI Router reached safety deadline ({ROUTER_OVERALL_TIMEOUT_SEC}s) after {len(ctx.tool_trace)} tool step(s)."
                    _log(last_err)
                    final_text = f"⏱️ {last_err}\n\n" + "\n".join(ctx.progress_lines[-8:])
                    break

                turn_t0 = time.monotonic()
                _log(f"API START gemini_router Turn {turn_idx + 1}/{effective_max_turns} model={candidate_model} (timeout={GEMINI_ROUTER_TIMEOUT_SEC}s)")
                kwargs: dict[str, Any] = {
                    "model": candidate_model,
                    "system_instruction": system_instruction,
                    "input": current_input,
                    "tools": ROUTER_TOOLS,
                    "timeout": float(GEMINI_ROUTER_TIMEOUT_SEC),
                }
                if previous_id:
                    kwargs["previous_interaction_id"] = previous_id

                interaction = client.interactions.create(**kwargs)
                _log(f"API END gemini_router Turn {turn_idx + 1}/{effective_max_turns} model={candidate_model} in {time.monotonic() - turn_t0:.2f}s")
                steps = list(getattr(interaction, "steps", None) or [])
                func_calls = [s for s in steps if getattr(s, "type", None) == "function_call"]

                if not func_calls:
                    final_text = (getattr(interaction, "output_text", None) or "").strip()
                    break

                parsed_calls: list[tuple[str, str, dict[str, Any]]] = []
                for fc in func_calls:
                    fc_name = str(getattr(fc, "name", "") or "")
                    fc_id = str(getattr(fc, "id", "") or "")
                    fc_args = getattr(fc, "arguments", None) or {}
                    if not isinstance(fc_args, dict):
                        fc_args = {}
                    parsed_calls.append((fc_name, fc_id, fc_args))

                tool_names = ", ".join(c[0] for c in parsed_calls)
                parallel_note = " (parallel)" if len(parsed_calls) > 1 and any(c[0] in PARALLEL_SAFE_TOOLS for c in parsed_calls) else ""
                ctx.report_progress(f"▶️ Step {turn_idx + 1}: {tool_names}{parallel_note}...")

                batch_results = _execute_tool_batch(ctx, parsed_calls)
                function_results: list[dict[str, Any]] = [
                    {
                        "type": "function_result",
                        "name": fc_name,
                        "call_id": fc_id,
                        "result": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    }
                    for fc_name, fc_id, res in batch_results
                ]

                current_input = function_results
                previous_id = getattr(interaction, "id", None)
            else:
                _log(f"AI Router reached hard MAX_TURNS={effective_max_turns} cap; stopping loop cleanly.")
                final_text = (getattr(interaction, "output_text", None) or "").strip() or (
                    "✅ Finished running tools! Check the preview above."
                )
            break
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            _log(f"API END gemini_router model={candidate_model} failed ({last_err})")
            if ctx.tool_trace:
                # Don't re-run already-executed tools on another model; report cleanly
                final_text = f"⚠️ Completed {len(ctx.tool_trace)} tool step(s), then hit a model error: {last_err}"
                break
            final_text = ""

    total_elapsed = ctx.elapsed_sec()
    _log(f"AI Router finished in {total_elapsed}s (tools={len(ctx.tool_trace)}, preview_sent={ctx.preview_sent}, timed_out={overall_timed_out})")

    if not final_text and not ctx.preview_sent and not ctx.published_result:
        err_msg = f"❌ AI Router failed after {total_elapsed:.1f}s: {last_err or 'no response from Gemini'}"
        update_or_send_telegram_message(
            ack_id,
            err_msg,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {
            "type": "ai_router",
            "timestamp": ts_name,
            "elapsed_sec": total_elapsed,
            "status": "error",
            "error": last_err or "empty_response",
        }

    # Save metadata record + update pending_approval in state.json
    meta_path = workspace_dir / "meta.json"
    record: dict[str, Any] = {
        "type": "ai_router",
        "timestamp": ts_name,
        "received_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "model": chosen_model,
        "elapsed_sec": total_elapsed,
        "timed_out": overall_timed_out,
        "user_message": user_message,
        "tools_called": [t["tool"] for t in ctx.tool_trace],
        "tool_trace": ctx.tool_trace,
        "generated_files": [ctx.to_rel_path(p) for p in ctx.generated_files],
        "preview_sent": ctx.preview_sent,
        "published": bool(ctx.published_result and ctx.published_result.get("published")),
        "permalink": (ctx.published_result or {}).get("permalink"),
        "page_key": (ctx.published_result or ctx.pending_approval_update or {}).get("account"),
        "target_handle": (ctx.published_result or ctx.pending_approval_update or {}).get("handle"),
        "reply": final_text,
        "status": "timeout" if overall_timed_out else ("published" if ctx.published_result else ("preview_sent" if ctx.preview_sent else "ok")),
    }
    meta_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if ctx.pending_approval_update is not None and not dry_run:
        st = load_state()
        if ctx.pending_approval_update:
            st["pending_approval"] = ctx.pending_approval_update
        else:
            st.pop("pending_approval", None)
        save_state(st)

    if git_push and not dry_run:
        paths_to_push = [meta_path, *ctx.generated_files]
        if STATE_FILE.exists():
            paths_to_push.append(STATE_FILE)
        git_t0 = time.monotonic()
        _log(f"SHELL START git_commit_and_push final ({len(paths_to_push)} files)")
        try:
            git_commit_and_push(paths_to_push, f"Add AI Router output {ts_name}")
            _log(f"SHELL END git_commit_and_push final in {time.monotonic() - git_t0:.2f}s")
        except Exception as exc:
            _log(f"SHELL END git_commit_and_push final failed in {time.monotonic() - git_t0:.2f}s: {exc}")

    reply_body = final_text or (
        "✅ Published to Instagram!" if ctx.published_result else "✅ Preview sent above! Reply 'Approve publish' when ready."
    )
    if ack_id and token and chat_id:
        update_or_send_telegram_message(
            ack_id,
            reply_body,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    elif token and chat_id:
        send_telegram_message(
            reply_body,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    else:
        print(reply_body, flush=True)

    return record


def transcribe_voice_for_router(audio_bytes: bytes, mime_type: str) -> str:
    """Transcribe a Telegram voice note (Marathi/Hindi/English) via Gemini multimodal audio."""
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY secret — cannot transcribe voice messages.")

    from google import genai

    primary_model = (os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    models = list(dict.fromkeys([primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite"]))
    client = genai.Client(
        api_key=api_key,
        http_options={
            "timeout": GEMINI_ROUTER_TIMEOUT_MS,
            "retry_options": {"attempts": GEMINI_ROUTER_MAX_RETRIES + 1, "max_delay": 3.0},
        },
    )

    payload: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "Transcribe this Telegram voice message accurately and verbatim in the spoken language "
                "(Marathi, Hindi, Hinglish, or English). Return ONLY the transcript text."
            ),
        },
        {
            "type": "audio",
            "data": base64.b64encode(audio_bytes).decode("utf-8"),
            "mime_type": mime_type,
        },
    ]
    last_err = ""
    for m in models:
        t0 = time.monotonic()
        _log(f"API START gemini_voice_transcribe model={m} bytes={len(audio_bytes)} (timeout={GEMINI_ROUTER_TIMEOUT_SEC}s)")
        try:
            resp = client.interactions.create(model=m, input=payload, timeout=float(GEMINI_ROUTER_TIMEOUT_SEC))
            txt = (getattr(resp, "output_text", None) or "").strip()
            _log(f"API END gemini_voice_transcribe model={m} chars={len(txt)} in {time.monotonic() - t0:.2f}s")
            if txt:
                return txt
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            _log(f"API END gemini_voice_transcribe model={m} failed in {time.monotonic() - t0:.2f}s: {last_err}")
    raise RuntimeError(f"Could not transcribe voice note: {last_err}")


def route_telegram_text(
    text: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    update_id: int | None = None,
) -> dict[str, Any] | None:
    """Route a Telegram text message: deterministic slash commands & URL reposts first, AI Router for everything else."""
    stripped = (text or "").strip()
    if not stripped:
        return None

    parsed_cmd = parse_command(stripped)
    if parsed_cmd is not None:
        cmd, arg = parsed_cmd
        # Explicit /agent or /ai slash command always invokes the Function Calling AI Router
        if cmd in ("/agent", "/ai", "/studio"):
            if not arg:
                send_telegram_message(
                    "🤖 Tell me what to create or design!\n\nExamples:\n"
                    "• /ai Make a 45s Marathi Reel for Culture Gatha on why tilgul is given on Makar Sankranti and preview it\n"
                    "• /ai Design a Culture Gatha jacket cover and transparent PiP lower-third for Konkan Shimga\n"
                    "• /ai Create a 1640x624 banner for @theimpactstory",
                    chat_id=chat_id,
                    token=token,
                    reply_to_message_id=reply_to_message_id,
                )
                return None
            return run_ai_router(
                arg,
                chat_id=chat_id,
                token=token,
                reply_to_message_id=reply_to_message_id,
                dry_run=dry_run,
                git_push=git_push,
            )
        # All other explicit slash commands (/status, /slots, /move, /postnow, /hold, /resume, /post, /caption, /help)
        return handle_single_message(
            stripped,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
        )

    # Explicit Reel repost URLs (`impact | <url>`, `gatha | <url>`, or bare IG Reel URL) keep fast deterministic pipeline
    if parse_telegram_message(stripped) is not None:
        return handle_single_message(
            stripped,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            dry_run=dry_run,
            git_push=git_push,
            update_id=update_id,
        )

    # All natural-language messages go straight to the Gemini Function Calling AI Router!
    return run_ai_router(
        stripped,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
    )


def route_telegram_voice(
    voice_file_id: str,
    *,
    chat_id: str,
    token: str,
    reply_to_message_id: int | None,
    dry_run: bool,
    git_push: bool,
    hinted_mime: str | None = None,
) -> dict[str, Any]:
    """Download & transcribe a Telegram voice note and execute it via the Gemini Function Calling AI Router."""
    ack_id = None
    if token and chat_id:
        ack_id = send_telegram_message_returning_id(
            "🎙️ Listening to your voice message...",
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
    try:
        audio_bytes, mime_type, _ = download_telegram_file(token, voice_file_id, hinted_mime=hinted_mime)
        transcript = transcribe_voice_for_router(audio_bytes, mime_type)
    except Exception as exc:
        err = f"❌ Could not transcribe voice note: {exc}"
        update_or_send_telegram_message(
            ack_id,
            err,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )
        return {"type": "voice_router", "status": "error", "error": str(exc)}

    if ack_id and token and chat_id:
        update_or_send_telegram_message(
            ack_id,
            f'🎙️ Heard: "{transcript}"',
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
        )

    record = run_ai_router(
        transcript,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        dry_run=dry_run,
        git_push=git_push,
        existing_ack_id=None,
    )
    record["transcript"] = transcript
    record["voice_file_id"] = voice_file_id
    return record


def poll_and_route(*, dry_run: bool = False, git_push: bool = False, max_items: int = 5) -> int:
    """Poll Telegram getUpdates and dispatch every authorized message or voice note through the AI Router."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID environment variable.")

    state = load_state()
    last_uid = int(state.get("last_update_id") or 0)
    processed_set = set(int(x) for x in state.get("processed_update_ids", []))

    updates = poll_telegram_updates(token, offset=last_uid + 1 if last_uid > 0 else 0)
    if not updates:
        _log("No new Telegram updates.")
        return 0

    max_uid = last_uid
    processed_count = 0
    heavy_count = 0
    state_changed = False
    new_history_entries: list[dict[str, Any]] = []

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

        if chat_id != allowed_chat_id:
            _log(f"Ignored unauthorized update {uid} from chat_id={chat_id!r}")
            processed_set.add(uid)
            if uid > max_uid:
                max_uid = uid
            state_changed = True
            continue

        if heavy_count >= max_items:
            _log(f"Reached max_items={max_items}; deferring remaining updates.")
            break

        if voice_file_id and not text:
            record = route_telegram_voice(
                voice_file_id,
                chat_id=allowed_chat_id,
                token=token,
                reply_to_message_id=int(msg_id) if msg_id is not None else None,
                dry_run=dry_run,
                git_push=git_push,
                hinted_mime=voice_mime or None,
            )
        else:
            record = route_telegram_text(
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
            if record.get("type") in ("reel", "post_draft", "ai_router"):
                heavy_count += 1
            new_history_entries.append(
                {
                    "type": record.get("type", "ai_router"),
                    "page_key": record.get("page_key"),
                    "target_handle": record.get("target_handle"),
                    "timestamp": record.get("timestamp"),
                    "update_id": uid,
                    "source_url": record.get("source_url") or record.get("topic") or record.get("user_message", "")[:120],
                    "status": record.get("status"),
                    "permalink": record.get("permalink"),
                    "error": record.get("error"),
                }
            )

    if state_changed or max_uid > last_uid:
        # Reload state so pending_approval written during routing is preserved alongside new history
        state = load_state()
        if new_history_entries:
            state.setdefault("history", []).extend(new_history_entries)
        state["last_update_id"] = max_uid
        state["processed_update_ids"] = sorted(processed_set)
        if not dry_run:
            save_state(state)
            acknowledge_telegram_offset(token, max_uid + 1)
            if git_push:
                paths_to_commit = [STATE_FILE, *MANUAL_DIR.glob("*/meta.json")]
                git_commit_and_push(paths_to_commit, f"Update AI Router bot state (offset {max_uid})")

    _log(f"Processed {processed_count} Telegram message(s) (max_update_id={max_uid}).")
    return processed_count


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Gemini Function Calling AI Router for Media Network Bot (@theimpactstory & @culturegatha)"
    )
    parser.add_argument("--message", default="", help="Process one direct text message instead of polling Telegram")
    parser.add_argument("--voice-file-id", default="", help="Process one Telegram voice file_id instead of polling")
    parser.add_argument("--dry-run", action="store_true", help="Run without pushing to GitHub or publishing to Instagram")
    parser.add_argument("--git-push", action="store_true", help="Commit & push generated media and bot state to GitHub")
    parser.add_argument("--max-items", type=int, default=5, help="Max heavy items per polling run")
    parser.add_argument("--check-pending", action="store_true", help="Read-only check: print PENDING or NONE")
    args = parser.parse_args()

    if args.check_pending:
        print("PENDING" if has_pending_updates() else "NONE", flush=True)
        return

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    voice_file_id = (args.voice_file_id or os.getenv("VOICE_FILE_ID", "")).strip()

    if voice_file_id:
        rec = route_telegram_voice(
            voice_file_id,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=None,
            dry_run=args.dry_run,
            git_push=args.git_push,
        )
        if rec and rec.get("status") == "error":
            raise SystemExit(1)
        return

    if args.message.strip():
        rec = route_telegram_text(
            args.message.strip(),
            chat_id=chat_id,
            token=token,
            reply_to_message_id=None,
            dry_run=args.dry_run,
            git_push=args.git_push,
        )
        if rec and rec.get("status") == "error":
            raise SystemExit(1)
        return

    poll_and_route(dry_run=args.dry_run, git_push=args.git_push, max_items=args.max_items)


if __name__ == "__main__":
    main()
