"""Modular high-retention media production helpers for @culturegatha & @theimpactstory.

Provides cleanly isolated, timeout-bounded helpers consumed by `automation/router.py`:
1. `canva_autofill_and_export(...)` — Optional Canva Connect REST API brand-template autofill & PNG export.
2. `render_html_overlay_playwright(...)` — Free, instant HTML/CSS + Playwright (Headless Chromium) renderer
   with Google Fonts (`Tiro Devanagari Marathi`, `Noto Sans Devanagari`, `Yatra One`), full-bleed visuals,
   dark cinematic gradient scrims, gold dividers, and exact 1080x1920 / 1080x1350 safe-zone placement.
3. `generate_flux_image(...)` — Optional Flux image generation via Fal.ai (`FAL_KEY`) or Replicate
   (`REPLICATE_API_TOKEN`) within the caller's hard 90s deadline.
4. `animate_visual_clip(...)` — Optional AI image-to-video motion via Kling (`KLING_API_KEY`),
   Runway (`RUNWAY_API_KEY`), Luma (`LUMA_API_KEY`), or Veo (`VEO_ENABLE=1`), falling back cleanly
   to None so ffmpeg Ken Burns takes over seamlessly.
5. `extract_word_timestamps(...)` & `build_ass_subtitles(...)` — OpenAI Whisper API / local Faster-Whisper
   word-level timestamps + ASS karaoke subtitles using `Noto Sans Devanagari` (HarfBuzz/libass conjunct-safe).
6. `resolve_bgm_track(...)`, `resolve_sfx_track(...)`, `generate_elevenlabs_sfx(...)` — Local royalty-free
   BGM/SFX from `assets/audio/` plus optional ElevenLabs Sound Effects API generation.
"""
from __future__ import annotations

import base64
import datetime as dt
import html
import io
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from automation.config import REPO_ROOT

AUDIO_ASSETS_DIR = REPO_ROOT / "assets" / "audio"
BGM_DIR = AUDIO_ASSETS_DIR / "bgm"
SFX_DIR = AUDIO_ASSETS_DIR / "sfx"

ELEVENLABS_SFX_TIMEOUT_SEC = 30
CANVA_API_BASE = "https://api.canva.com/rest/v1"
CANVA_TOTAL_TIMEOUT_SEC = 85
PLAYWRIGHT_RENDER_TIMEOUT_MS = 30_000
VIDEO_API_TIMEOUT_SEC = 75
WHISPER_TIMEOUT_SEC = 45

_LOG_LOCK = threading.Lock()


def _plog(msg: str) -> None:
    """Emit timestamped stdout logs immediately (flush=True) for GitHub Actions visibility."""
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    with _LOG_LOCK:
        print(f"[pipeline {ts}Z] {msg}", flush=True)


# =============================================================================
# 1. CANVA CONNECT REST API (OPTIONAL PRIMARY FOR DESIGN OVERLAYS)
# =============================================================================


def _refresh_canva_access_token() -> str:
    """Refresh Canva OAuth2 access token using CANVA_REFRESH_TOKEN + client credentials."""
    refresh_token = os.getenv("CANVA_REFRESH_TOKEN", "").strip()
    client_id = os.getenv("CANVA_CLIENT_ID", "").strip()
    client_secret = os.getenv("CANVA_CLIENT_SECRET", "").strip()
    if not (refresh_token and client_id and client_secret):
        return ""

    t0 = time.monotonic()
    _plog("API START canva oauth_refresh (timeout=20s)")
    try:
        resp = requests.post(
            f"{CANVA_API_BASE}/oauth/token",
            auth=(client_id, client_secret),
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        _plog(f"API END canva oauth_refresh status={resp.status_code} in {time.monotonic() - t0:.2f}s")
        if resp.ok:
            tok = str(resp.json().get("access_token") or "").strip()
            if tok:
                os.environ["CANVA_ACCESS_TOKEN"] = tok
                return tok
    except Exception as exc:
        _plog(f"API END canva oauth_refresh failed in {time.monotonic() - t0:.2f}s: {exc}")
    return ""


def _canva_request(
    method: str,
    path: str,
    *,
    token: str,
    timeout: float = 20.0,
    **kwargs: Any,
) -> tuple[requests.Response, str]:
    """Perform one Canva Connect REST call, refreshing once on HTTP 401 if refresh creds exist."""
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Authorization"] = f"Bearer {token}"
    url = f"{CANVA_API_BASE}/{path.lstrip('/')}"
    resp = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
    if resp.status_code == 401:
        new_tok = _refresh_canva_access_token()
        if new_tok:
            headers["Authorization"] = f"Bearer {new_tok}"
            resp = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
            return resp, new_tok
    return resp, token


def _poll_canva_job(
    path: str,
    *,
    token: str,
    deadline: float,
    label: str,
) -> tuple[dict[str, Any] | None, str]:
    """Poll an async Canva Connect job endpoint until success, failure, or deadline."""
    while time.monotonic() < deadline:
        rem = max(3.0, min(15.0, deadline - time.monotonic()))
        resp, token = _canva_request("GET", path, token=token, timeout=rem)
        if not resp.ok:
            _plog(f"Canva poll {label} HTTP {resp.status_code}: {resp.text[:160]}")
            return None, token
        data = resp.json()
        job = data.get("job") if isinstance(data.get("job"), dict) else data
        status = str(job.get("status") or "").lower()
        if status in ("success", "completed"):
            return job, token
        if status in ("failed", "error"):
            _plog(f"Canva poll {label} failed: {job.get('error')}")
            return None, token
        time.sleep(min(2.0, max(0.2, deadline - time.monotonic())))
    _plog(f"Canva poll {label} timed out")
    return None, token


def canva_autofill_and_export(
    template_id: str,
    image_path: str | Path | None,
    series_tag: str,
    title: str,
    subtitle: str,
    out_png: Path | None = None,
) -> Path | None:
    """Autofill a Canva Brand Template via Canva Connect REST API and export as PNG.

    Reads `CANVA_ACCESS_TOKEN` (and refreshes via `CANVA_REFRESH_TOKEN`, `CANVA_CLIENT_ID`,
    `CANVA_CLIENT_SECRET` if needed). Returns `out_png` on success, or `None` to fall back cleanly.
    """
    tpl_id = (template_id or os.getenv("CANVA_TEMPLATE_GATHA_JACKET", "")).strip()
    token = os.getenv("CANVA_ACCESS_TOKEN", "").strip()
    if not token:
        token = _refresh_canva_access_token()
    if not tpl_id or not token:
        return None
    if out_png is None:
        fd, tmp_name = tempfile.mkstemp(prefix="canva_export_", suffix=".png")
        os.close(fd)
        out_png = Path(tmp_name)

    t0 = time.monotonic()
    deadline = t0 + CANVA_TOTAL_TIMEOUT_SEC
    _plog(f"API START canva_autofill_and_export template={tpl_id} -> {out_png.name} (budget={CANVA_TOTAL_TIMEOUT_SEC}s)")

    try:
        # 1. Inspect brand template dataset to discover exact autofill field names
        ds_resp, token = _canva_request(
            "GET",
            f"brand-templates/{tpl_id}/dataset",
            token=token,
            timeout=min(20.0, max(5.0, deadline - time.monotonic())),
        )
        if not ds_resp.ok:
            _plog(f"API END canva dataset HTTP {ds_resp.status_code}: {ds_resp.text[:180]}")
            return None
        dataset = ds_resp.json().get("dataset") or {}
        if not isinstance(dataset, dict) or not dataset:
            _plog("API END canva dataset empty (template has no autofill fields)")
            return None

        # 2. Upload background image asset if provided and template has an image field
        img_asset_id = ""
        has_img_field = any(str((v or {}).get("type", "")).lower() == "image" for v in dataset.values())
        img_p = Path(image_path) if image_path else None
        if has_img_field and img_p and img_p.is_file() and (deadline - time.monotonic()) >= 15.0:
            up_t0 = time.monotonic()
            name_b64 = base64.b64encode(img_p.name.encode("utf-8")).decode("ascii")
            _plog(f"API START canva asset_upload {img_p.name}")
            up_resp, token = _canva_request(
                "POST",
                "asset-uploads",
                token=token,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Asset-Upload-Metadata": f'{{"name_base64":"{name_b64}"}}',
                },
                data=img_p.read_bytes(),
                timeout=min(30.0, max(5.0, deadline - time.monotonic())),
            )
            if up_resp.ok:
                up_job = up_resp.json().get("job") or {}
                up_id = str(up_job.get("id") or "")
                if up_id:
                    done_up, token = _poll_canva_job(
                        f"asset-uploads/{up_id}",
                        token=token,
                        deadline=min(deadline, time.monotonic() + 30.0),
                        label="asset_upload",
                    )
                    if done_up:
                        img_asset_id = str(((done_up.get("asset") or {}).get("id")) or "")
            _plog(f"API END canva asset_upload asset_id={bool(img_asset_id)} in {time.monotonic() - up_t0:.2f}s")

        # 3. Map dataset keys intelligently to title, subtitle, series_tag, and image
        autofill_data: dict[str, Any] = {}
        for field_name, meta in dataset.items():
            ftype = str((meta or {}).get("type") or "").lower()
            low = field_name.lower()
            if ftype == "image" and img_asset_id:
                autofill_data[field_name] = {"type": "image", "asset_id": img_asset_id}
            elif ftype == "text":
                if any(k in low for k in ("series", "tag", "badge", "pill", "kicker", "label")):
                    if series_tag:
                        autofill_data[field_name] = {"type": "text", "text": series_tag}
                elif any(k in low for k in ("sub", "desc", "body", "deck", "caption")):
                    if subtitle:
                        autofill_data[field_name] = {"type": "text", "text": subtitle}
                elif any(k in low for k in ("title", "head", "main", "hook")):
                    if title:
                        autofill_data[field_name] = {"type": "text", "text": title}

        if not autofill_data:
            _plog("API END canva autofill skipped (no matching dataset fields)")
            return None

        af_t0 = time.monotonic()
        _plog(f"API START canva autofill fields={list(autofill_data.keys())}")
        af_resp, token = _canva_request(
            "POST",
            "autofills",
            token=token,
            json={"brand_template_id": tpl_id, "title": title[:80], "data": autofill_data},
            timeout=min(25.0, max(5.0, deadline - time.monotonic())),
        )
        if not af_resp.ok:
            _plog(f"API END canva autofill HTTP {af_resp.status_code}: {af_resp.text[:180]}")
            return None
        af_id = str(((af_resp.json().get("job") or {}).get("id")) or "")
        done_af, token = _poll_canva_job(f"autofills/{af_id}", token=token, deadline=deadline, label="autofill")
        design_id = str((((done_af or {}).get("result") or {}).get("design") or {}).get("id") or "")
        _plog(f"API END canva autofill design_id={bool(design_id)} in {time.monotonic() - af_t0:.2f}s")
        if not design_id or (deadline - time.monotonic()) < 8.0:
            return None

        # 4. Export autofilled design as PNG
        ex_t0 = time.monotonic()
        _plog(f"API START canva export design={design_id}")
        ex_resp, token = _canva_request(
            "POST",
            "exports",
            token=token,
            json={"design_id": design_id, "format": {"type": "png"}},
            timeout=min(25.0, max(5.0, deadline - time.monotonic())),
        )
        if not ex_resp.ok:
            _plog(f"API END canva export HTTP {ex_resp.status_code}: {ex_resp.text[:180]}")
            return None
        ex_id = str(((ex_resp.json().get("job") or {}).get("id")) or "")
        done_ex, token = _poll_canva_job(f"exports/{ex_id}", token=token, deadline=deadline, label="export")
        urls = list((done_ex or {}).get("urls") or [])
        if not urls:
            _plog("API END canva export returned no download URL")
            return None

        dl_resp = requests.get(str(urls[0]), timeout=min(25.0, max(5.0, deadline - time.monotonic())))
        if dl_resp.ok and len(dl_resp.content) > 5_000:
            out_png.parent.mkdir(parents=True, exist_ok=True)
            out_png.write_bytes(dl_resp.content)
            _plog(f"API END canva_autofill_and_export OK -> {out_png.name} in {time.monotonic() - t0:.2f}s")
            return out_png
        _plog(f"API END canva export download failed HTTP {dl_resp.status_code}")
    except Exception as exc:
        _plog(f"API END canva_autofill_and_export error in {time.monotonic() - t0:.2f}s: {type(exc).__name__}: {exc}")
    return None


# =============================================================================
# 2. HTML/CSS + PLAYWRIGHT (HEADLESS CHROMIUM) RENDERER
# =============================================================================


def _image_to_data_uri(path: Path | None) -> str:
    if not path or not path.is_file():
        return ""
    ext = path.suffix.lower()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _build_overlay_html(
    *,
    overlay_type: str,
    title: str,
    subtitle: str,
    series_tag: str,
    brand_key: str,
    handle: str,
    tagline: str,
    w: int,
    h: int,
    bg_data_uri: str,
    logo_data_uri: str = "",
) -> str:
    """Build cinematic HTML/CSS markup for Playwright Chromium rendering."""
    is_gatha = brand_key == "culturegatha"
    esc_title = html.escape(title)
    esc_sub = html.escape(subtitle)
    esc_tag = html.escape(series_tag)
    esc_handle = html.escape(handle)
    esc_tagline = html.escape(tagline)

    # Split multi-word titles gracefully into primary + royal gold accent line for jacket_design
    title_words = title.strip().split()
    if is_gatha and len(title_words) >= 3:
        split_at = max(1, len(title_words) - 1) if len(title_words) <= 3 else (len(title_words) + 1) // 2
        t_line1 = html.escape(" ".join(title_words[:split_at]))
        t_line2 = html.escape(" ".join(title_words[split_at:]))
        jacket_title_html = f'<span class="title-main">{t_line1}</span><span class="title-accent">{t_line2}</span>'
    else:
        jacket_title_html = f'<span class="title-main">{esc_title}</span>'

    fonts_link = (
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link href="https://fonts.googleapis.com/css2?'
        "family=Tiro+Devanagari+Marathi:ital@0;1&"
        "family=Noto+Sans+Devanagari:wght@500;700;800;900&"
        "family=Yatra+One&"
        "family=Poppins:wght@500;700;800&"
        'display=swap" rel="stylesheet">'
    )

    bg_css = (
        f'background-image: url("{bg_data_uri}"); background-size: cover; background-position: center 22%;'
        if bg_data_uri
        else (
            "background: radial-gradient(circle at 50% 38%, rgba(249,209,66,0.34), rgba(236,77,37,0.18) 36%, transparent 62%), "
            "linear-gradient(180deg, #321008 0%, #692011 32%, #291108 66%, #140905 100%);"
            if is_gatha
            else "background: radial-gradient(circle at 50% 28%, rgba(232,176,75,0.22), transparent 55%), "
            "linear-gradient(180deg, #005B50 0%, #0F3333 55%, #121E1D 100%);"
        )
    )

    primary_font = (
        "'Tiro Devanagari Marathi', 'Yatra One', 'Noto Sans Devanagari', 'Lohit Devanagari', serif"
        if is_gatha
        else "'Poppins', 'Noto Sans Devanagari', sans-serif"
    )
    sans_font = "'Noto Sans Devanagari', 'Poppins', 'Lohit Devanagari', sans-serif"

    if overlay_type == "pip_title":
        accent = "#EC4D25" if is_gatha else "#E8B04B"
        border = "#E8BE62" if is_gatha else "#E8B04B"
        bg_card = "rgba(26, 14, 8, 0.90)" if is_gatha else "rgba(15, 51, 51, 0.92)"
        return f"""<!DOCTYPE html>
<html lang="mr"><head><meta charset="utf-8">{fonts_link}
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: {w}px; height: {h}px; background: transparent; overflow: hidden; font-family: {sans_font}; }}
  .wrap {{ width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; padding: 36px 52px; }}
  .card {{
    position: relative; width: 100%; min-height: 220px; border-radius: 28px;
    background: {bg_card}; border: 3px solid {border};
    box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
    padding: 32px 44px 30px 58px; display: flex; flex-direction: column; justify-content: center;
  }}
  .bar {{ position: absolute; left: 24px; top: 28px; bottom: 28px; width: 12px; border-radius: 8px; background: linear-gradient(180deg, #F9D142, {accent}); }}
  .title {{ font-family: {primary_font}; font-size: 52px; font-weight: 800; color: #F5E4C6; line-height: 1.22; text-shadow: 0 4px 12px rgba(0,0,0,0.65); }}
  .sub {{ margin-top: 10px; font-size: 30px; font-weight: 600; color: #F9D142; line-height: 1.3; }}
  .handle {{ position: absolute; right: 32px; bottom: 18px; font-size: 22px; font-weight: 700; color: rgba(245, 228, 198, 0.85); letter-spacing: 0.4px; }}
</style></head><body>
<div class="wrap"><div class="card"><div class="bar"></div>
  <div class="title">{esc_title}</div>
  {f'<div class="sub">{esc_sub}</div>' if esc_sub else ''}
  <div class="handle">{esc_handle}</div>
</div></div></body></html>"""

    emblem_html = (
        '<div class="emblem"><div class="emblem-inner"><span class="em-top">CULTURE</span><span class="em-main">गाथा</span></div></div>'
        if is_gatha
        else (
            f'<img class="impact-logo" src="{logo_data_uri}" alt="logo">'
            if logo_data_uri
            else '<div class="impact-wordmark">THE IMPACT STORY</div>'
        )
    )

    if overlay_type == "jacket_design":
        # Exact 1080x1920 full-bleed cinematic heritage poster with strict 1080x1350 central safe zone (y=285..1635)
        return f"""<!DOCTYPE html>
<html lang="mr"><head><meta charset="utf-8">{fonts_link}
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: {w}px; height: {h}px; overflow: hidden; font-family: {sans_font}; background: #140905; }}
  .canvas {{ position: relative; width: {w}px; height: {h}px; {bg_css} }}
  /* Smooth dark cinematic gradient scrim: transparent hero window -> deep #1A0E08 text zone & bottom */
  .scrim {{
    position: absolute; inset: 0;
    background:
      radial-gradient(ellipse 68% 26% at 50% 60%, rgba(236, 77, 37, 0.13), transparent 72%),
      radial-gradient(ellipse 96% 96% at 50% 45%, transparent 56%, rgba(14, 6, 3, 0.46) 100%),
      linear-gradient(180deg,
        rgba(20, 9, 5, 0.56) 0%,
        rgba(20, 9, 5, 0.24) 17%,
        rgba(20, 9, 5, 0.04) 32%,
        rgba(26, 14, 8, 0.12) 45%,
        rgba(26, 14, 8, 0.68) 57%,
        rgba(26, 14, 8, 0.88) 70%,
        rgba(18, 9, 5, 0.96) 86%,
        rgba(14, 7, 4, 0.99) 100%
      );
  }}
  /* Subtle museum-print gold corner brackets inside 1080x1350 safe zone (y=285..1635) */
  .corner {{ position: absolute; width: 46px; height: 46px; border-color: rgba(232, 190, 98, 0.52); border-style: solid; border-width: 0; }}
  .c-tl {{ top: 294px; left: 48px; border-top-width: 2px; border-left-width: 2px; }}
  .c-tr {{ top: 294px; right: 48px; border-top-width: 2px; border-right-width: 2px; }}
  .c-bl {{ top: 1580px; left: 48px; border-bottom-width: 2px; border-left-width: 2px; }}
  .c-br {{ top: 1580px; right: 48px; border-bottom-width: 2px; border-right-width: 2px; }}

  /* Top safe-zone header (emblem centered near y≈310 + sleek thin gold series badge) */
  .top-meta {{
    position: absolute; top: 300px; left: 0; right: 0;
    display: flex; flex-direction: column; align-items: center; gap: 18px;
  }}
  .emblem {{
    width: 88px; height: 88px; border-radius: 50%;
    background: rgba(26, 14, 8, 0.84); border: 2.5px solid rgba(232, 190, 98, 0.92);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.58);
    display: flex; align-items: center; justify-content: center;
  }}
  .emblem-inner {{
    width: 74px; height: 74px; border-radius: 50%; border: 1px solid rgba(236, 77, 37, 0.72);
    display: flex; flex-direction: column; align-items: center; justify-content: center; line-height: 1.05;
  }}
  .em-top {{ font-family: 'Poppins', sans-serif; font-size: 10.5px; font-weight: 700; letter-spacing: 1.4px; color: #F5E4C6; }}
  .em-main {{ font-family: 'Noto Sans Devanagari', sans-serif; font-size: 23px; font-weight: 800; color: #F9D142; margin-top: 1px; }}
  .impact-logo {{ height: 64px; filter: drop-shadow(0 6px 18px rgba(0,0,0,0.65)); }}
  .impact-wordmark {{ font-family: 'Poppins', sans-serif; font-size: 24px; font-weight: 800; letter-spacing: 3px; color: #FFFFFF; text-shadow: 0 4px 16px rgba(0,0,0,0.7); }}

  .series-badge {{
    display: inline-flex; align-items: center; gap: 14px;
    padding: 8px 28px; border-radius: 999px;
    background: rgba(26, 14, 8, 0.74); border: 1.8px solid rgba(232, 190, 98, 0.88);
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
    font-family: {sans_font}; font-size: 27px; font-weight: 700; color: #F5E4C6; letter-spacing: 0.5px;
  }}
  .series-badge .diamond {{ width: 8px; height: 8px; background: #EC4D25; transform: rotate(45deg); display: inline-block; box-shadow: 0 0 8px rgba(236,77,37,0.75); }}

  /* Dramatic lower-middle title + ornamental gold divider + subtitle (NO enclosing box!) */
  .copy-zone {{
    position: absolute; left: 68px; right: 68px; bottom: 472px;
    display: flex; flex-direction: column; align-items: center; text-align: center;
  }}
  .title-wrap {{
    font-family: {primary_font}; font-size: 94px; font-weight: 800; line-height: 1.16;
    display: flex; flex-direction: column; align-items: center; gap: 4px;
    text-shadow: 0 4px 8px rgba(10, 4, 2, 0.92), 0 12px 32px rgba(0, 0, 0, 0.88);
  }}
  .title-main {{ color: #F5E4C6; }}
  .title-accent {{ color: #F9D142; text-shadow: 0 4px 10px rgba(10, 4, 2, 0.92), 0 0 28px rgba(236, 77, 37, 0.38); }}

  .gold-divider {{
    margin: 26px 0 24px; width: 440px; height: 18px;
    display: flex; align-items: center; justify-content: center; gap: 14px;
  }}
  .gold-divider .line-l {{ flex: 1; height: 2px; background: linear-gradient(90deg, transparent, rgba(232, 190, 98, 0.95)); }}
  .gold-divider .line-r {{ flex: 1; height: 2px; background: linear-gradient(270deg, transparent, rgba(232, 190, 98, 0.95)); }}
  .gold-divider .gem {{ width: 11px; height: 11px; background: #F9D142; border: 1.5px solid #EC4D25; transform: rotate(45deg); box-shadow: 0 0 10px rgba(249, 209, 66, 0.65); }}

  .subtitle {{
    max-width: 900px; font-family: {sans_font}; font-size: 37px; font-weight: 600;
    color: rgba(245, 228, 198, 0.96); line-height: 1.36;
    text-shadow: 0 3px 14px rgba(0, 0, 0, 0.85);
  }}

  /* Clean safe-zone footer (above y=1635) */
  .footer {{
    position: absolute; top: 1492px; left: 0; right: 0;
    display: flex; flex-direction: column; align-items: center; gap: 8px; text-align: center;
  }}
  .tagline {{ font-family: {sans_font}; font-size: 27px; font-weight: 600; color: rgba(236, 217, 186, 0.92); text-shadow: 0 2px 10px rgba(0,0,0,0.85); }}
  .handle {{ font-family: 'Poppins', {sans_font}; font-size: 28px; font-weight: 700; color: #F9D142; letter-spacing: 0.6px; text-shadow: 0 2px 10px rgba(0,0,0,0.85); }}
</style></head><body>
<div class="canvas">
  <div class="scrim"></div>
  <div class="corner c-tl"></div><div class="corner c-tr"></div>
  <div class="corner c-bl"></div><div class="corner c-br"></div>
  <div class="top-meta">
    {emblem_html}
    <div class="series-badge"><span class="diamond"></span><span>{esc_tag}</span><span class="diamond"></span></div>
  </div>
  <div class="copy-zone">
    <div class="title-wrap">{jacket_title_html}</div>
    <div class="gold-divider"><span class="line-l"></span><span class="gem"></span><span class="line-r"></span></div>
    {f'<div class="subtitle">{esc_sub}</div>' if esc_sub else ''}
  </div>
  <div class="footer">
    <div class="tagline">{esc_tagline}</div>
    <div class="handle">{esc_handle}</div>
  </div>
</div></body></html>"""

    if overlay_type == "banner_design":
        return f"""<!DOCTYPE html>
<html lang="mr"><head><meta charset="utf-8">{fonts_link}
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: {w}px; height: {h}px; overflow: hidden; font-family: {sans_font}; }}
  .canvas {{ position: relative; width: {w}px; height: {h}px; {bg_css} }}
  .scrim {{
    position: absolute; inset: 0;
    background: linear-gradient(90deg, rgba(20, 9, 5, 0.92) 0%, rgba(26, 14, 8, 0.78) 54%, rgba(26, 14, 8, 0.30) 100%);
  }}
  .frame {{ position: absolute; inset: 22px; border: 2px solid rgba(232, 190, 98, 0.55); border-radius: 22px; }}
  .content {{
    position: absolute; left: 82px; top: 64px; bottom: 56px; width: 66%;
    display: flex; flex-direction: column; justify-content: space-between;
  }}
  .pill {{
    display: inline-flex; align-items: center; gap: 10px; width: fit-content;
    padding: 8px 24px; border-radius: 999px; background: rgba(236, 77, 37, 0.92);
    font-size: 24px; font-weight: 700; color: #FFFFFF;
  }}
  .title {{ font-family: {primary_font}; font-size: 68px; font-weight: 800; color: #F5E4C6; line-height: 1.15; text-shadow: 0 6px 20px rgba(0,0,0,0.8); }}
  .sub {{ margin-top: 12px; font-size: 30px; font-weight: 600; color: #F9D142; line-height: 1.3; }}
  .foot {{ font-size: 24px; font-weight: 600; color: rgba(245, 228, 198, 0.9); }}
  .right {{ position: absolute; right: 110px; top: 50%; transform: translateY(-50%); }}
  .emblem {{ width: 156px; height: 156px; border-radius: 50%; background: rgba(26,14,8,0.86); border: 3px solid #E8BE62; display: flex; align-items: center; justify-content: center; box-shadow: 0 12px 30px rgba(0,0,0,0.6); }}
  .emblem-inner {{ width: 136px; height: 136px; border-radius: 50%; border: 1.5px solid #EC4D25; display: flex; flex-direction: column; align-items: center; justify-content: center; }}
  .em-top {{ font-family: 'Poppins', sans-serif; font-size: 18px; font-weight: 700; letter-spacing: 2px; color: #F5E4C6; }}
  .em-main {{ font-size: 42px; font-weight: 800; color: #F9D142; }}
  .impact-logo {{ height: 84px; }}
</style></head><body>
<div class="canvas"><div class="scrim"></div><div class="frame"></div>
  <div class="content">
    <div class="pill">{esc_tag}</div>
    <div><div class="title">{esc_title}</div>{f'<div class="sub">{esc_sub}</div>' if esc_sub else ''}</div>
    <div class="foot">{esc_tagline} &nbsp;•&nbsp; {esc_handle}</div>
  </div>
  <div class="right">{emblem_html}</div>
</div></body></html>"""

    # post_design (1080x1350) & story_banner (1080x1920)
    is_story = overlay_type == "story_banner"
    pad_top = 290 if is_story else 64
    pad_bot = 290 if is_story else 68
    title_sz = 78 if is_story else 72
    return f"""<!DOCTYPE html>
<html lang="mr"><head><meta charset="utf-8">{fonts_link}
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: {w}px; height: {h}px; overflow: hidden; font-family: {sans_font}; }}
  .canvas {{ position: relative; width: {w}px; height: {h}px; {bg_css} }}
  .scrim {{
    position: absolute; inset: 0;
    background: linear-gradient(180deg,
      rgba(20, 9, 5, 0.45) 0%,
      rgba(20, 9, 5, 0.08) 30%,
      rgba(26, 14, 8, 0.72) 56%,
      rgba(18, 9, 5, 0.96) 86%,
      rgba(14, 7, 4, 0.99) 100%
    );
  }}
  .inner {{
    position: absolute; inset: 0; padding: {pad_top}px 74px {pad_bot}px;
    display: flex; flex-direction: column; justify-content: space-between;
    {'align-items: center; text-align: center;' if is_story else 'align-items: flex-start; text-align: left;'}
  }}
  .emblem {{ width: 84px; height: 84px; border-radius: 50%; background: rgba(26,14,8,0.84); border: 2.5px solid #E8BE62; display: flex; align-items: center; justify-content: center; }}
  .emblem-inner {{ width: 70px; height: 70px; border-radius: 50%; border: 1px solid #EC4D25; display: flex; flex-direction: column; align-items: center; justify-content: center; }}
  .em-top {{ font-family: 'Poppins', sans-serif; font-size: 10px; font-weight: 700; color: #F5E4C6; }}
  .em-main {{ font-size: 22px; font-weight: 800; color: #F9D142; }}
  .impact-logo {{ height: 56px; }}
  .body {{ width: 100%; display: flex; flex-direction: column; {'align-items: center;' if is_story else 'align-items: flex-start;'} gap: 18px; }}
  .pill {{
    padding: 8px 26px; border-radius: 999px;
    background: rgba(26, 14, 8, 0.78); border: 1.8px solid #E8BE62;
    font-size: 26px; font-weight: 700; color: #F9D142;
  }}
  .title {{ font-family: {primary_font}; font-size: {title_sz}px; font-weight: 800; color: #F5E4C6; line-height: 1.18; text-shadow: 0 6px 24px rgba(0,0,0,0.88); }}
  .sub {{ font-size: 34px; font-weight: 600; color: #F9D142; line-height: 1.34; text-shadow: 0 3px 12px rgba(0,0,0,0.8); }}
  .foot {{
    width: 100%; padding-top: 22px; border-top: 1.5px solid rgba(232, 190, 98, 0.42);
    display: flex; justify-content: {'center' if is_story else 'space-between'}; align-items: center;
    {'flex-direction: column; gap: 8px;' if is_story else ''}
  }}
  .tagline {{ font-size: 25px; font-weight: 600; color: rgba(245, 228, 198, 0.92); }}
  .handle {{ font-family: 'Poppins', {sans_font}; font-size: 27px; font-weight: 700; color: #F9D142; }}
</style></head><body>
<div class="canvas"><div class="scrim"></div>
  <div class="inner">
    {emblem_html}
    <div class="body">
      <div class="pill">{esc_tag}</div>
      <div class="title">{esc_title}</div>
      {f'<div class="sub">{esc_sub}</div>' if esc_sub else ''}
    </div>
    <div class="foot">
      <div class="tagline">{esc_tagline}</div>
      <div class="handle">{esc_handle}</div>
    </div>
  </div>
</div></body></html>"""


def render_html_overlay_playwright(
    *,
    overlay_type: str,
    title: str,
    subtitle: str,
    series_tag: str,
    brand_key: str,
    handle: str,
    tagline: str,
    w: int,
    h: int,
    background_image_path: str | Path | None,
    out_png: Path,
    logo_image_path: Path | None = None,
) -> Path | None:
    """Render an overlay/cover via HTML/CSS + Playwright Headless Chromium with Google Fonts.

    Returns `out_png` on success, or `None` if Playwright/Chromium is unavailable or fails.
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None

    bg_path = Path(background_image_path) if background_image_path else None
    if brand_key == "culturegatha" and overlay_type != "pip_title" and (bg_path is None or not bg_path.is_file()):
        _plog(
            f"render_html_overlay_playwright REFUSED for @culturegatha {overlay_type}: "
            "no real background image available (cartoon/silhouette backdrop fallback disabled)"
        )
        return None

    t0 = time.monotonic()
    _plog(f"SHELL START playwright render {overlay_type} ({w}x{h}) -> {out_png.name} (timeout=30s)")
    html_str = _build_overlay_html(
        overlay_type=overlay_type,
        title=title,
        subtitle=subtitle,
        series_tag=series_tag,
        brand_key=brand_key,
        handle=handle,
        tagline=tagline,
        w=w,
        h=h,
        bg_data_uri=_image_to_data_uri(bg_path),
        logo_data_uri=_image_to_data_uri(logo_image_path),
    )

    try:
        out_png.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
            )
            try:
                page = browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=1)
                page.set_default_timeout(PLAYWRIGHT_RENDER_TIMEOUT_MS)
                try:
                    page.set_content(html_str, wait_until="networkidle", timeout=8_000)
                except Exception:
                    # Offline or slow font CDN: proceed with loaded local Noto/Devanagari fonts cleanly
                    page.set_content(html_str, wait_until="load", timeout=10_000)
                try:
                    page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
                except Exception:
                    pass
                page.screenshot(
                    path=str(out_png),
                    type="png",
                    omit_background=(overlay_type == "pip_title"),
                    timeout=15_000,
                )
            finally:
                browser.close()
        if out_png.is_file() and out_png.stat().st_size > 2_000:
            _plog(f"SHELL END playwright render {overlay_type} OK in {time.monotonic() - t0:.2f}s")
            return out_png
    except Exception as exc:
        _plog(f"SHELL END playwright render {overlay_type} failed in {time.monotonic() - t0:.2f}s: {type(exc).__name__}: {exc}")
    return None


# =============================================================================
# 3. OPTIONAL FLUX IMAGE GENERATION (FAL.AI / REPLICATE)
# =============================================================================


def generate_flux_image(
    prompt: str,
    *,
    aspect_ratio: str,
    out_png: Path,
    deadline: float,
) -> tuple[Path | None, str, str]:
    """Generate a cinematic image using Flux via Fal.ai (`FAL_KEY`) or Replicate (`REPLICATE_API_TOKEN`).

    Returns `(saved_png_or_None, provider_name, error_message)`.
    """
    # 3A. Fal.ai Flux
    fal_key = os.getenv("FAL_KEY", "").strip()
    rem = deadline - time.monotonic()
    if fal_key and rem >= 10.0:
        fal_model = (os.getenv("FAL_FLUX_MODEL") or "fal-ai/flux/dev").strip()
        size_map = {
            "9:16": "portrait_16_9",
            "4:5": "portrait_4_3",
            "3:4": "portrait_4_3",
            "16:9": "landscape_16_9",
            "1:1": "square_hd",
        }
        t0 = time.monotonic()
        timeout_s = min(65.0, max(10.0, rem))
        _plog(f"API START fal_flux:{fal_model} -> {out_png.name} (timeout={timeout_s:.0f}s)")
        try:
            resp = requests.post(
                f"https://fal.run/{fal_model}",
                headers={"Authorization": f"Key {fal_key}", "Content-Type": "application/json"},
                json={
                    "prompt": prompt[:3800],
                    "image_size": size_map.get(aspect_ratio, "portrait_16_9"),
                    "num_images": 1,
                    "output_format": "png",
                },
                timeout=timeout_s,
            )
            _plog(f"API END fal_flux:{fal_model} status={resp.status_code} in {time.monotonic() - t0:.2f}s")
            if resp.ok:
                images = resp.json().get("images") or []
                img_url = str((images[0] or {}).get("url") or "") if images else ""
                if img_url:
                    dl_rem = max(5.0, min(25.0, deadline - time.monotonic()))
                    dl = requests.get(img_url, timeout=dl_rem)
                    if dl.ok and len(dl.content) > 5_000:
                        with Image.open(io.BytesIO(dl.content)) as im:
                            im.convert("RGB").save(out_png, format="PNG")
                        return out_png, f"fal:{fal_model}", ""
            err = f"Fal Flux HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            err = f"Fal Flux failed in {time.monotonic() - t0:.1f}s: {type(exc).__name__}: {exc}"
            _plog(err)
    else:
        err = ""

    # 3B. Replicate Flux
    rep_key = os.getenv("REPLICATE_API_TOKEN", "").strip()
    rem = deadline - time.monotonic()
    if rep_key and rem >= 10.0:
        rep_model = (os.getenv("REPLICATE_FLUX_MODEL") or "black-forest-labs/flux-schnell").strip()
        t0 = time.monotonic()
        wait_sec = min(55, max(10, int(rem - 5)))
        _plog(f"API START replicate_flux:{rep_model} -> {out_png.name} (timeout={wait_sec}s)")
        try:
            resp = requests.post(
                f"https://api.replicate.com/v1/models/{rep_model}/predictions",
                headers={
                    "Authorization": f"Bearer {rep_key}",
                    "Content-Type": "application/json",
                    "Prefer": f"wait={wait_sec}",
                },
                json={
                    "input": {
                        "prompt": prompt[:3800],
                        "aspect_ratio": aspect_ratio if aspect_ratio in ("9:16", "4:5", "3:4", "16:9", "1:1") else "9:16",
                        "output_format": "png",
                    }
                },
                timeout=min(70.0, max(12.0, rem)),
            )
            _plog(f"API END replicate_flux:{rep_model} status={resp.status_code} in {time.monotonic() - t0:.2f}s")
            if resp.ok:
                pred = resp.json()
                get_url = str((pred.get("urls") or {}).get("get") or "")
                while str(pred.get("status") or "") in ("starting", "processing") and get_url and time.monotonic() < deadline - 4:
                    time.sleep(2.0)
                    poll_r = requests.get(get_url, headers={"Authorization": f"Bearer {rep_key}"}, timeout=15)
                    if not poll_r.ok:
                        break
                    pred = poll_r.json()
                output = pred.get("output")
                img_url = str(output[0] if isinstance(output, list) and output else (output or ""))
                if img_url.startswith(("http://", "https://")):
                    dl_rem = max(5.0, min(25.0, deadline - time.monotonic()))
                    dl = requests.get(img_url, timeout=dl_rem)
                    if dl.ok and len(dl.content) > 5_000:
                        with Image.open(io.BytesIO(dl.content)) as im:
                            im.convert("RGB").save(out_png, format="PNG")
                        return out_png, f"replicate:{rep_model}", ""
            err = f"Replicate Flux HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            err = f"Replicate Flux failed in {time.monotonic() - t0:.1f}s: {type(exc).__name__}: {exc}"
            _plog(err)

    return None, "", err


# =============================================================================
# 4. OPTIONAL AI MOTION / VIDEO CLIPS (KLING / RUNWAY / LUMA / VEO)
# =============================================================================


def animate_visual_clip(
    image_path: str | Path,
    prompt: str,
    *,
    out_mp4: Path | None = None,
    duration_sec: int = 5,
    timeout_sec: int = VIDEO_API_TIMEOUT_SEC,
) -> Path | None:
    """Optionally animate a still image via Runway / Kling / Luma / Veo image-to-video APIs.

    Returns a local `.mp4` path if an API key is configured and succeeds within `timeout_sec`,
    or `None` so the caller falls back seamlessly to smooth `ffmpeg` Ken Burns zoompan motion.
    """
    src = Path(image_path)
    if not src.is_file():
        return None
    dest = out_mp4 or src.with_suffix(".motion.mp4")
    deadline = time.monotonic() + max(15, int(timeout_sec))
    data_uri = _image_to_data_uri(src)

    # 4A. Runway Gen-3 / Gen-4 Image-to-Video (RUNWAY_API_KEY)
    runway_key = os.getenv("RUNWAY_API_KEY", "").strip()
    if runway_key and (deadline - time.monotonic()) >= 15.0:
        t0 = time.monotonic()
        _plog(f"API START runway image_to_video {src.name} (budget={deadline - t0:.0f}s)")
        try:
            hdrs = {
                "Authorization": f"Bearer {runway_key}",
                "Content-Type": "application/json",
                "X-Runway-Version": os.getenv("RUNWAY_API_VERSION", "2024-11-06"),
            }
            resp = requests.post(
                "https://api.dev.runwayml.com/v1/image_to_video",
                headers=hdrs,
                json={
                    "model": os.getenv("RUNWAY_MODEL", "gen4_turbo"),
                    "promptImage": data_uri,
                    "promptText": (prompt or "Subtle cinematic slow camera push-in, gentle atmospheric motion")[:900],
                    "ratio": "720:1280",
                    "duration": 5 if duration_sec <= 5 else 10,
                },
                timeout=25,
            )
            if resp.ok:
                task_id = str(resp.json().get("id") or "")
                while task_id and time.monotonic() < deadline - 5:
                    time.sleep(3.0)
                    pr = requests.get(f"https://api.dev.runwayml.com/v1/tasks/{task_id}", headers=hdrs, timeout=15)
                    if not pr.ok:
                        break
                    pj = pr.json()
                    st = str(pj.get("status") or "").upper()
                    if st == "SUCCEEDED":
                        outs = pj.get("output") or []
                        vid_url = str(outs[0] if isinstance(outs, list) and outs else "")
                        if vid_url:
                            dl = requests.get(vid_url, timeout=min(25.0, max(5.0, deadline - time.monotonic())))
                            if dl.ok and len(dl.content) > 20_000:
                                dest.write_bytes(dl.content)
                                _plog(f"API END runway image_to_video OK -> {dest.name} in {time.monotonic() - t0:.2f}s")
                                return dest
                        break
                    if st in ("FAILED", "CANCELLED"):
                        break
            _plog(f"API END runway image_to_video did not produce clip in {time.monotonic() - t0:.2f}s (status={resp.status_code})")
        except Exception as exc:
            _plog(f"API END runway image_to_video failed in {time.monotonic() - t0:.2f}s: {exc}")

    # 4B. Kling Image-to-Video (KLING_API_KEY)
    kling_key = os.getenv("KLING_API_KEY", "").strip()
    if kling_key and (deadline - time.monotonic()) >= 15.0:
        t0 = time.monotonic()
        kling_base = (os.getenv("KLING_API_BASE") or "https://api.klingai.com").rstrip("/")
        _plog(f"API START kling image2video {src.name} (budget={deadline - t0:.0f}s)")
        try:
            hdrs = {"Authorization": f"Bearer {kling_key}", "Content-Type": "application/json"}
            img_b64 = base64.b64encode(src.read_bytes()).decode("ascii")
            resp = requests.post(
                f"{kling_base}/v1/videos/image2video",
                headers=hdrs,
                json={
                    "model_name": os.getenv("KLING_MODEL", "kling-v1-6"),
                    "image": img_b64,
                    "prompt": (prompt or "Subtle cinematic slow push-in, atmospheric depth")[:900],
                    "duration": "5",
                    "mode": "std",
                },
                timeout=25,
            )
            if resp.ok:
                task_id = str(((resp.json().get("data") or {}).get("task_id")) or "")
                while task_id and time.monotonic() < deadline - 5:
                    time.sleep(3.0)
                    pr = requests.get(f"{kling_base}/v1/videos/image2video/{task_id}", headers=hdrs, timeout=15)
                    if not pr.ok:
                        break
                    pdata = pr.json().get("data") or {}
                    st = str(pdata.get("task_status") or "").lower()
                    if st == "succeed":
                        vids = ((pdata.get("task_result") or {}).get("videos")) or []
                        vid_url = str((vids[0] or {}).get("url") or "") if vids else ""
                        if vid_url:
                            dl = requests.get(vid_url, timeout=min(25.0, max(5.0, deadline - time.monotonic())))
                            if dl.ok and len(dl.content) > 20_000:
                                dest.write_bytes(dl.content)
                                _plog(f"API END kling image2video OK -> {dest.name} in {time.monotonic() - t0:.2f}s")
                                return dest
                        break
                    if st == "failed":
                        break
            _plog(f"API END kling image2video did not produce clip in {time.monotonic() - t0:.2f}s (status={resp.status_code})")
        except Exception as exc:
            _plog(f"API END kling image2video failed in {time.monotonic() - t0:.2f}s: {exc}")

    # 4C. Luma Dream Machine (LUMA_API_KEY)
    luma_key = os.getenv("LUMA_API_KEY", "").strip()
    if luma_key and (deadline - time.monotonic()) >= 15.0:
        t0 = time.monotonic()
        _plog(f"API START luma generations {src.name} (budget={deadline - t0:.0f}s)")
        try:
            hdrs = {"Authorization": f"Bearer {luma_key}", "Content-Type": "application/json"}
            resp = requests.post(
                "https://api.lumalabs.ai/dream-machine/v1/generations",
                headers=hdrs,
                json={
                    "model": os.getenv("LUMA_MODEL", "ray-2"),
                    "prompt": (prompt or "Subtle cinematic slow push-in, heritage golden hour motion")[:900],
                    "aspect_ratio": "9:16",
                    "keyframes": {"frame0": {"type": "image", "url": data_uri}},
                },
                timeout=25,
            )
            if resp.ok:
                gen_id = str(resp.json().get("id") or "")
                while gen_id and time.monotonic() < deadline - 5:
                    time.sleep(3.0)
                    pr = requests.get(f"https://api.lumalabs.ai/dream-machine/v1/generations/{gen_id}", headers=hdrs, timeout=15)
                    if not pr.ok:
                        break
                    pj = pr.json()
                    st = str(pj.get("state") or "").lower()
                    if st == "completed":
                        vid_url = str(((pj.get("assets") or {}).get("video")) or "")
                        if vid_url:
                            dl = requests.get(vid_url, timeout=min(25.0, max(5.0, deadline - time.monotonic())))
                            if dl.ok and len(dl.content) > 20_000:
                                dest.write_bytes(dl.content)
                                _plog(f"API END luma generations OK -> {dest.name} in {time.monotonic() - t0:.2f}s")
                                return dest
                        break
                    if st == "failed":
                        break
            _plog(f"API END luma generations did not produce clip in {time.monotonic() - t0:.2f}s (status={resp.status_code})")
        except Exception as exc:
            _plog(f"API END luma generations failed in {time.monotonic() - t0:.2f}s: {exc}")

    # 4D. Optional Google Veo (explicit opt-in via VEO_ENABLE=1 + GEMINI_API_KEY)
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if os.getenv("VEO_ENABLE", "").strip().lower() in ("1", "true", "yes") and gemini_key and (deadline - time.monotonic()) >= 20.0:
        t0 = time.monotonic()
        veo_model = (os.getenv("VEO_MODEL") or "veo-3.0-fast-generate-001").strip()
        _plog(f"API START veo:{veo_model} {src.name} (budget={deadline - t0:.0f}s)")
        try:
            from google import genai

            client = genai.Client(api_key=gemini_key, http_options={"timeout": 45_000, "retry_options": {"attempts": 1}})
            op = client.models.generate_videos(
                model=veo_model,
                prompt=(prompt or "Subtle cinematic slow push-in, golden hour atmospheric light")[:900],
                image={"image_bytes": src.read_bytes(), "mime_type": "image/png"},
                config={"aspect_ratio": "9:16", "duration_seconds": 5},
            )
            while not getattr(op, "done", False) and time.monotonic() < deadline - 5:
                time.sleep(3.0)
                op = client.operations.get(op)
            vids = list(getattr(getattr(op, "response", None), "generated_videos", None) or [])
            if vids:
                vid_obj = vids[0].video
                raw_bytes = getattr(vid_obj, "video_bytes", None)
                if raw_bytes:
                    dest.write_bytes(raw_bytes)
                    _plog(f"API END veo:{veo_model} OK -> {dest.name} in {time.monotonic() - t0:.2f}s")
                    return dest
            _plog(f"API END veo:{veo_model} did not return video bytes in {time.monotonic() - t0:.2f}s")
        except Exception as exc:
            _plog(f"API END veo:{veo_model} failed in {time.monotonic() - t0:.2f}s: {exc}")

    return None


# =============================================================================
# 5. WORD-LEVEL TIMESTAMPS (WHISPER / FASTER-WHISPER) & ASS SUBTITLES
# =============================================================================


def extract_word_timestamps(
    audio_path: Path | None,
    *,
    fallback_segments: list[dict[str, Any]],
    vo_offset: float = 0.25,
    language: str = "mr",
) -> tuple[list[dict[str, Any]], str]:
    """Extract word-level timestamps (`[{word, start, end}]`) via Whisper API, Faster-Whisper, or proportional fallback.

    Returns `(words, provider_used)`.
    """
    # 5A. Primary: OpenAI Whisper API (fast & accurate when OPENAI_API_KEY is configured)
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if openai_key and audio_path and audio_path.is_file():
        t0 = time.monotonic()
        _plog(f"API START openai_whisper word_timestamps {audio_path.name} (timeout={WHISPER_TIMEOUT_SEC}s)")
        try:
            with audio_path.open("rb") as fh:
                resp = requests.post(
                    "https://api.openai.com/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {openai_key}"},
                    files={"file": (audio_path.name, fh, "audio/mpeg")},
                    data={
                        "model": "whisper-1",
                        "language": language[:2],
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": "word",
                    },
                    timeout=WHISPER_TIMEOUT_SEC,
                )
            _plog(f"API END openai_whisper status={resp.status_code} in {time.monotonic() - t0:.2f}s")
            if resp.ok:
                raw_words = resp.json().get("words") or []
                words: list[dict[str, Any]] = []
                for w in raw_words:
                    tok = str(w.get("word") or "").strip()
                    if not tok:
                        continue
                    st = round(float(w.get("start") or 0.0) + vo_offset, 2)
                    en = round(max(st + 0.12, float(w.get("end") or st + 0.25) + vo_offset), 2)
                    words.append({"word": tok, "start": st, "end": en})
                if words:
                    return words, "openai_whisper"
        except Exception as exc:
            _plog(f"API END openai_whisper failed in {time.monotonic() - t0:.2f}s: {exc}")

    # 5B. Secondary: Local Faster-Whisper (CPU int8) if installed
    if audio_path and audio_path.is_file():
        try:
            from faster_whisper import WhisperModel

            t0 = time.monotonic()
            model_name = (os.getenv("FASTER_WHISPER_MODEL") or "small").strip()
            _plog(f"SHELL START faster_whisper model={model_name} file={audio_path.name}")
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            segs, _ = model.transcribe(
                str(audio_path),
                language=language[:2] if language else None,
                word_timestamps=True,
                vad_filter=True,
            )
            words = []
            for seg in segs:
                for w in getattr(seg, "words", None) or []:
                    tok = str(getattr(w, "word", "") or "").strip()
                    if not tok:
                        continue
                    st = round(float(getattr(w, "start", 0.0)) + vo_offset, 2)
                    en = round(max(st + 0.12, float(getattr(w, "end", st + 0.25)) + vo_offset), 2)
                    words.append({"word": tok, "start": st, "end": en})
            _plog(f"SHELL END faster_whisper words={len(words)} in {time.monotonic() - t0:.2f}s")
            if words:
                return words, f"faster_whisper:{model_name}"
        except ImportError:
            pass
        except Exception as exc:
            _plog(f"faster_whisper failed (using proportional word timing fallback): {exc}")

    # 5C. Zero-failure proportional word-timing fallback from script_segments
    words = []
    for seg in fallback_segments:
        txt = str(seg.get("text") or "").strip()
        toks = txt.split()
        if not toks:
            continue
        seg_st = float(seg.get("start") or vo_offset)
        seg_en = max(seg_st + 0.4, float(seg.get("end") or seg_st + 2.0))
        weights = [max(2, len(t)) for t in toks]
        total_w = float(sum(weights) or 1)
        cur = seg_st
        for tok, wt in zip(toks, weights):
            span = (seg_en - seg_st) * (wt / total_w)
            words.append({"word": tok, "start": round(cur, 2), "end": round(cur + max(0.10, span), 2)})
            cur += span
    return words, "script_proportional"


def _ass_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        cs = 0
        s += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def build_ass_subtitles(
    words: list[dict[str, Any]],
    out_ass: Path,
    *,
    brand_key: str = "culturegatha",
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    max_words_per_chunk: int = 4,
    max_chars_per_chunk: int = 34,
) -> Path:
    """Write an ASS (Advanced SubStation Alpha) subtitle file with word-by-word pop-up highlighting.

    Uses `Noto Sans Devanagari` (shaped natively via HarfBuzz in `libass` so Marathi conjuncts / जोडाक्षरे
    never break) with `#F5E4C6` base text and `#F9D142` yellow / `#EC4D25` saffron active-word highlight.
    """
    # ASS colors use &HBBGGRR format!
    # #F5E4C6 (parchment) -> &HC6E4F5
    # #F9D142 (yellow/marigold) -> &H42D1F9
    # #EC4D25 (saffron-red) -> &H254DEC
    # #140905 (deep dark outline) -> &H050914
    base_bgr = "&H00C6E4F5" if brand_key == "culturegatha" else "&H00FFFFFF"
    hi_bgr = "&H0042D1F9"  # vivid warm yellow highlight
    accent_bgr = "&H00254DEC" if brand_key == "culturegatha" else "&H004BB0E8"
    outline_bgr = "&H00050914"
    back_bgr = "&H88080E1A"  # translucent dark shadow

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_res_x}
PlayResY: {play_res_y}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans Devanagari,64,{base_bgr},{hi_bgr},{outline_bgr},{back_bgr},-1,0,0,0,100,100,0,0,1,5,2,2,84,84,395,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    # Group words into crisp 3-4 word display chunks without ever splitting inside a Devanagari word
    chunks: list[list[dict[str, Any]]] = []
    cur_chunk: list[dict[str, Any]] = []
    cur_chars = 0
    for w in words:
        tok = str(w.get("word") or "").strip()
        if not tok:
            continue
        gap = (float(w["start"]) - float(cur_chunk[-1]["end"])) if cur_chunk else 0.0
        if cur_chunk and (
            len(cur_chunk) >= max_words_per_chunk
            or (cur_chars + len(tok) + 1) > max_chars_per_chunk
            or gap > 0.65
        ):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_chars = 0
        cur_chunk.append(w)
        cur_chars += len(tok) + 1
        if tok.endswith(("।", ".", "?", "!")):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_chars = 0
    if cur_chunk:
        chunks.append(cur_chunk)

    events: list[str] = []
    for chunk in chunks:
        # Emit one crisp Dialogue event per active word in the chunk for guaranteed pop-up highlight
        for active_idx, active_w in enumerate(chunk):
            st = float(active_w["start"])
            en = float(active_w["end"])
            if active_idx + 1 < len(chunk):
                next_st = float(chunk[active_idx + 1]["start"])
                en = max(en, next_st)
            if en <= st:
                en = st + 0.14
            parts: list[str] = []
            for j, item in enumerate(chunk):
                safe = _escape_ass(str(item["word"]))
                if j == active_idx:
                    # Active word pops in bright yellow (#F9D142) with subtle saffron (#EC4D25) border & 108% scale
                    hi_inline = f"&H{hi_bgr[-6:]}&"
                    acc_inline = f"&H{accent_bgr[-6:]}&"
                    parts.append(f"{{\\c{hi_inline}\\3c{acc_inline}\\fscx108\\fscy108}}{safe}{{\\r}}")
                else:
                    parts.append(safe)
            events.append(f"Dialogue: 0,{_ass_time(st)},{_ass_time(en)},Default,,0,0,0,,{' '.join(parts)}")

    out_ass.parent.mkdir(parents=True, exist_ok=True)
    out_ass.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    _plog(f"ASS subtitles written -> {out_ass.name} ({len(chunks)} chunks, {len(events)} word events)")
    return out_ass


# =============================================================================
# 6. BGM, SFX & ELEVENLABS SOUND EFFECTS API
# =============================================================================


def resolve_bgm_track(brand_key: str) -> Path | None:
    """Return the best matching royalty-free BGM file from `assets/audio/bgm/`."""
    if not BGM_DIR.is_dir():
        return None
    exts = {".mp3", ".wav", ".m4a", ".ogg"}
    files = sorted(p for p in BGM_DIR.iterdir() if p.is_file() and p.suffix.lower() in exts)
    if not files:
        return None
    prefixes = ("heritage", "gatha", "marathi", "tanpura") if brand_key == "culturegatha" else ("impact", "uplifting", "csr")
    for p in files:
        if any(tok in p.stem.lower() for tok in prefixes):
            return p
    return files[0]


def resolve_sfx_track(kind: str = "whoosh") -> Path | None:
    """Return a local transition SFX file (`whoosh` or `riser`) from `assets/audio/sfx/`."""
    if not SFX_DIR.is_dir():
        return None
    low = (kind or "whoosh").strip().lower()
    exts = {".mp3", ".wav", ".m4a", ".ogg"}
    files = sorted(p for p in SFX_DIR.iterdir() if p.is_file() and p.suffix.lower() in exts)
    for p in files:
        if low in p.stem.lower():
            return p
    return files[0] if files else None


def generate_elevenlabs_sfx(
    prompt: str,
    out_mp3: Path,
    *,
    duration_sec: float = 1.5,
) -> Path | None:
    """Optionally generate a custom transition SFX via ElevenLabs Sound Effects API (hard 30s timeout)."""
    el_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not el_key or not prompt.strip():
        return None
    t0 = time.monotonic()
    _plog(f"API START elevenlabs_sfx '{prompt[:50]}' (timeout={ELEVENLABS_SFX_TIMEOUT_SEC}s)")
    try:
        resp = requests.post(
            "https://api.elevenlabs.io/v1/sound-generation",
            headers={
                "xi-api-key": el_key,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            },
            json={
                "text": prompt.strip(),
                "duration_seconds": max(0.5, min(5.0, float(duration_sec))),
                "prompt_influence": 0.4,
            },
            timeout=ELEVENLABS_SFX_TIMEOUT_SEC,
        )
        _plog(f"API END elevenlabs_sfx status={resp.status_code} bytes={len(resp.content)} in {time.monotonic() - t0:.2f}s")
        if resp.ok and len(resp.content) > 1_000:
            out_mp3.parent.mkdir(parents=True, exist_ok=True)
            out_mp3.write_bytes(resp.content)
            return out_mp3
    except Exception as exc:
        _plog(f"API END elevenlabs_sfx failed in {time.monotonic() - t0:.2f}s: {exc}")
    return None
