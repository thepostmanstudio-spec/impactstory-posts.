"""Hourly auto-publisher for @theimpactstory (Instagram + Facebook Page).

Supports two publishing backends (auto-selected by environment):
1. Composio Connect MCP (COMPOSIO_CONSUMER_KEY) — recommended; uses your existing
   Instagram & Facebook connections in Composio with zero Meta Developer App setup.
2. Direct Meta Graph API (META_ACCESS_TOKEN) — optional fallback.

Strictly enforces README.md rules:
- PAGE LOCK: only publishes to IG user 30356690913932651 (@theimpactstory) and FB Page 1537359822783407.
- Verifies target IG username and FB Page ID before posting.
- Runs at HH:03 IST (09:03..21:03 IST), publishing items with status == 'planned' and slot <= now (IST).
- Never posts items with status 'hold' or 'published', and skips any item whose media URLs do not return 200.
- Partial-failure safe: tracks published networks individually so retries never double-post.

Usage:
    python3 -m automation.publish                    # today IST
    python3 -m automation.publish --check-auth       # verify live IG + FB page lock without posting
    python3 -m automation.publish --dry-run          # validate plan & media URLs without posting
    python3 -m automation.publish --date 2026-12-24
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

from automation.config import (
    IST,
    LOCKED_FB_COMPOSIO_ACCOUNT,
    LOCKED_FB_PAGE_ID,
    LOCKED_IG_COMPOSIO_ACCOUNT,
    LOCKED_IG_USER_ID,
    LOCKED_IG_USERNAME,
    LOCKED_LINKEDIN_COMPANY_SLUG,
    LOCKED_LINKEDIN_COMPOSIO_ACCOUNT,
    LOCKED_LINKEDIN_ORG_ID,
    LOCKED_X_COMPOSIO_ACCOUNT,
    LOCKED_X_HANDLE,
    LOCKED_X_USER_ID,
    LOCKED_YT_CATEGORY_ID,
    LOCKED_YT_CHANNEL_ID,
    LOCKED_YT_COMPOSIO_ACCOUNT,
    LOCKED_YT_HANDLE,
    POSTS_DIR,
)
from automation.impact_story_rules import run_pre_publish_qa_gate
from automation.notify import (
    send_consolidated_channel_report,
    send_failure_alert,
    send_notification,
    send_post_status_alert,
)
from automation.telegram_alerts import (
    check_item_local_assets,
    extract_item_topic,
    resolve_local_post_file,
    summarize_caption,
)

GRAPH_VERSION = os.getenv("META_GRAPH_VERSION", "v22.0")
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
COMPOSIO_MCP_URL = os.getenv("COMPOSIO_MCP_URL", "https://connect.composio.dev/mcp")


class MetaGraphError(RuntimeError):
    pass


_ALLOWED_IMPACT_IDENTIFIERS = frozenset(
    {
        "",
        "impact",
        "theimpactstory",
        "@theimpactstory",
        LOCKED_IG_USERNAME.lower(),
        f"@{LOCKED_IG_USERNAME.lower()}",
    }
)


def _assert_impactstory_identifier(value: Any, field_name: str, source_label: str) -> None:
    raw = str(value or "").strip()
    if not raw:
        return
    low = raw.lower()
    if low not in _ALLOWED_IMPACT_IDENTIFIERS:
        raise MetaGraphError(
            f"PAGE LOCK VIOLATION in {source_label}: {field_name}={raw!r} is forbidden. "
            f"This project is strictly locked to @{LOCKED_IG_USERNAME} only."
        )


def validate_impactstory_only_doc(doc: dict[str, Any], source_label: str = "publish.json") -> None:
    """Strictly verify that a publish.json manifest targets ONLY @theimpactstory (never @culturegatha)."""
    lock = doc.get("page_lock") or {}
    if (
        str(lock.get("instagram_user_id")) != LOCKED_IG_USER_ID
        or str(lock.get("facebook_page_id")) != LOCKED_FB_PAGE_ID
    ):
        raise MetaGraphError(
            f"PAGE LOCK MISMATCH in {source_label}: expected IG={LOCKED_IG_USER_ID}, "
            f"FB={LOCKED_FB_PAGE_ID}, got {lock}"
        )
    yt_lock_id = str(lock.get("youtube_channel_id") or "").strip()
    if yt_lock_id and yt_lock_id != LOCKED_YT_CHANNEL_ID:
        raise MetaGraphError(
            f"PAGE LOCK MISMATCH in {source_label}: expected YT={LOCKED_YT_CHANNEL_ID}, got {yt_lock_id!r}"
        )

    for key in ("handle", "account", "page_key", "brand", "ig_username"):
        _assert_impactstory_identifier(doc.get(key), key, source_label)

    for idx, item in enumerate(doc.get("items", [])):
        if not isinstance(item, dict):
            continue
        item_label = f"{source_label} item[{idx}] ({item.get('id', '?')})"
        for key in ("handle", "account", "page_key", "brand", "ig_username"):
            _assert_impactstory_identifier(item.get(key), key, item_label)
        item_ig_uid = str(item.get("instagram_user_id") or "").strip()
        if item_ig_uid and item_ig_uid != LOCKED_IG_USER_ID:
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION in {item_label}: instagram_user_id={item_ig_uid!r} "
                f"does not match locked @{LOCKED_IG_USERNAME} ({LOCKED_IG_USER_ID})."
            )
        item_yt_cid = str(item.get("youtube_channel_id") or "").strip()
        if item_yt_cid and item_yt_cid != LOCKED_YT_CHANNEL_ID:
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION in {item_label}: youtube_channel_id={item_yt_cid!r} "
                f"does not match locked {LOCKED_YT_HANDLE} ({LOCKED_YT_CHANNEL_ID})."
            )


def _sanitize_yt_text(text: str) -> str:
    """Remove characters rejected by YouTube Data API v3 (< and >) and clean spacing."""
    cleaned = (text or "").replace("<", "").replace(">", "")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def format_youtube_short_metadata(item: dict[str, Any]) -> tuple[str, str, list[str]]:
    """Build YouTube-native Shorts title (<=100 chars, #Shorts), description (<=4800B), and tags (<=450 chars)."""
    raw_caption = _sanitize_yt_text(str(item.get("caption") or ""))
    # Extract hashtags from caption before building clean body
    found_hashtags = re.findall(r"#([A-Za-z0-9_]+)", raw_caption)
    body_no_tags = re.sub(r"(?:^|\s)#[A-Za-z0-9_]+", "", raw_caption).strip()
    body_no_tags = re.sub(r"\n{3,}", "\n\n", body_no_tags)

    # 1. Title: prefer explicit yt_title, else first sentence/line of caption
    raw_title = _sanitize_yt_text(str(item.get("yt_title") or ""))
    if not raw_title:
        first_line = next((ln.strip() for ln in body_no_tags.splitlines() if ln.strip()), "")
        first_sentence = re.split(r"(?<=[.!?])\s+", first_line, maxsplit=1)[0].strip() if first_line else ""
        raw_title = first_sentence or first_line or "Real India Impact Story"
    raw_title = re.sub(r"\s*#shorts\b", "", raw_title, flags=re.IGNORECASE).strip(" -|—:;")
    suffix = " #Shorts"
    max_base = 100 - len(suffix)
    if len(raw_title) > max_base:
        raw_title = raw_title[: max_base - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"
    title = f"{raw_title}{suffix}"

    # 2. Description: YouTube-friendly story + follow CTA + top 3 hashtags (YouTube shows first 3 above title)
    city = str(item.get("city") or "").strip()
    state = str(item.get("state") or "").strip()
    loc_line = f"📍 {city}, {state}\n\n" if (city and state) else ""
    footer = (
        "\n\nReal people. Real impact. Real India.\n"
        f"Subscribe to {LOCKED_YT_HANDLE} for daily verified stories of India's changemakers, NGOs & CSR impact.\n\n"
        "#TheImpactStory #CSRIndia #Shorts"
    )
    description = _truncate_utf8(_sanitize_yt_text(f"{loc_line}{body_no_tags}{footer}"), 4800)

    # 3. Tags: YouTube caps combined tag string at 500 chars; keep clean & <=450 chars
    base_tags = [
        "The Impact Story",
        "CSR India",
        "India Changemakers",
        "Social Impact India",
        "Positive News India",
        "Shorts",
    ]
    extra_tags: list[str] = []
    for t in item.get("yt_tags") or []:
        if isinstance(t, str) and t.strip():
            extra_tags.append(t.strip())
    if city:
        extra_tags.append(city)
    if state and state != city:
        extra_tags.append(state)
    for ht in found_hashtags:
        if ht.lower() not in ("theimpactstory", "csrindia", "shorts"):
            extra_tags.append(ht)

    tags: list[str] = []
    seen_low: set[str] = set()
    total_chars = 0
    for tag in base_tags + extra_tags:
        clean_tag = _sanitize_yt_text(tag).lstrip("#").strip()
        if not clean_tag or clean_tag.lower() in seen_low:
            continue
        add_len = len(clean_tag) + (1 if tags else 0)
        if total_chars + add_len > 450:
            break
        tags.append(clean_tag)
        seen_low.add(clean_tag.lower())
        total_chars += add_len

    return title, description, tags


def format_youtube_community_text(item: dict[str, Any]) -> str:
    """Build YouTube Community post text (<=10,000 chars) adapted from the daily story."""
    raw_caption = _sanitize_yt_text(str(item.get("yt_community_text") or item.get("caption") or ""))
    # Replace IG-only wording if any
    raw_caption = re.sub(r"\blink in bio\b", "pinned details", raw_caption, flags=re.IGNORECASE)
    raw_caption = re.sub(r"\bDM us\b", "comment below", raw_caption, flags=re.IGNORECASE)
    if "#TheImpactStory" not in raw_caption:
        raw_caption = f"{raw_caption}\n\n#TheImpactStory #CSRIndia".strip()
    return raw_caption[:9900].strip()


def format_linkedin_post(item: dict[str, Any]) -> str:
    """Build crisp professional English CSR/ESG LinkedIn commentary (<=2,900 chars)."""
    explicit = str(item.get("linkedin_caption") or "").strip()
    if explicit:
        text = explicit
    else:
        raw_caption = str(item.get("caption") or "").strip()
        body_no_tags = re.sub(r"(?:^|\s)#[A-Za-z0-9_]+", "", raw_caption).strip()
        city = str(item.get("city") or "").strip()
        state = str(item.get("state") or "").strip()
        loc = f"{city}, {state}" if (city and state) else (city or state or "India")
        seg = str(item.get("segment") or item.get("category") or "CSR IMPACT").replace("_", " ").title()
        headline = str(item.get("yt_title") or "").replace("#Shorts", "").strip()
        header = f"{headline} — {loc}" if headline else f"{seg} Spotlight | {loc}"
        itype = str(item.get("type") or "")
        format_note = (
            "Swipe through the document slides below for the verified on-ground breakdown."
            if itype == "carousel"
            else ("Watch this short ground impact highlight below." if itype == "reel" else "Verified on-ground impact snapshot:")
        )
        text = (
            f"{header}\n\n"
            f"{format_note}\n\n"
            f"{body_no_tags}\n\n"
            "Real people. Real impact. Real India.\n"
            "Follow The Impact Story for daily verified CSR, ESG, and grassroots changemaker stories across India."
        )
    if "#TheImpactStory" not in text:
        text = f"{text}\n\n#TheImpactStory #CSRIndia #SocialImpact #ESGIndia"
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:2900]


def format_x_post(item: dict[str, Any]) -> str:
    """Build punchy <280-char X (Twitter) post with hook, verified number, city/state, and #TheImpactStory #CSRIndia."""
    explicit = str(item.get("x_caption") or "").strip()
    if explicit and len(explicit) <= 280:
        return explicit

    raw_caption = str(item.get("caption") or "").strip()
    body_no_tags = re.sub(r"(?:^|\s)#[A-Za-z0-9_]+", "", raw_caption).strip()
    city = str(item.get("city") or "").strip()
    state = str(item.get("state") or "").strip()
    loc = f"📍 {city}, {state}" if (city and state) else (f"📍 {city or state}" if (city or state) else "")
    tags_tail = "#TheImpactStory #CSRIndia"

    # Prefer explicit yt_title (without #Shorts) or first 1-2 crisp sentences of caption
    hook = str(item.get("yt_title") or "").replace("#Shorts", "").strip()
    if not hook:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", body_no_tags) if s.strip()]
        hook = sentences[0] if sentences else body_no_tags
        if len(sentences) > 1 and len(hook) < 90:
            cand = f"{hook} {sentences[1]}"
            if len(cand) <= 185:
                hook = cand

    parts = [hook]
    if loc and city.lower() not in hook.lower():
        parts.append(loc)
    suffix = f"\n\n{tags_tail}"
    body = "\n".join(p for p in parts if p).strip()
    max_body = 278 - len(suffix)
    if len(body) > max_body:
        body = body[: max_body - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"
    return f"{body}{suffix}"[:280]


def publish_linkedin_via_make(item: dict[str, Any], webhook_url: str) -> tuple[str, str]:
    """Send a verified @theimpactstory post payload to Make.com Custom Webhook for LinkedIn Company Page."""
    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype == "story":
        return "skipped", "story (not applicable on LinkedIn)"
    if not media:
        raise MetaGraphError(f"No media URLs provided for Make.com LinkedIn {itype} item {item.get('id')}.")

    commentary = format_linkedin_post(item)
    title = (
        str(item.get("yt_title") or "").replace("#Shorts", "").strip()
        or commentary.splitlines()[0].strip()
        or "The Impact Story"
    )[:100]
    make_type = "video" if itype == "reel" else "image"
    payload = {
        "brand": f"@{LOCKED_IG_USERNAME}",
        "company_slug": LOCKED_LINKEDIN_COMPANY_SLUG,
        "item_id": str(item.get("id") or ""),
        "slot": str(item.get("slot") or ""),
        "type": make_type,
        "original_type": itype,
        "title": title,
        "commentary": commentary,
        "media_url": media[0],
        "media_urls": media,
        "city": str(item.get("city") or ""),
        "state": str(item.get("state") or ""),
    }
    resp = requests.post(
        webhook_url,
        json=payload,
        headers={"User-Agent": "TheImpactStoryPublisher/1.0"},
        timeout=45,
    )
    if not resp.ok:
        raise MetaGraphError(f"Make.com LinkedIn webhook HTTP {resp.status_code}: {resp.text[:300]}")
    pid = f"make_{item.get('id', 'post')}_{int(time.time())}"
    try:
        j = resp.json()
        if isinstance(j, dict) and j.get("id"):
            pid = str(j["id"])
    except Exception:
        pass
    return pid, f"https://www.linkedin.com/company/{LOCKED_LINKEDIN_COMPANY_SLUG}/"


def publish_youtube_via_make(item: dict[str, Any], webhook_url: str) -> tuple[str, str]:
    """Send a verified @theimpactstory Reel payload to Make.com Custom Webhook for YouTube Shorts."""
    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype != "reel":
        return "skipped", f"{itype} (YouTube Shorts-only via Make.com)"
    if not media:
        raise MetaGraphError(f"No video URL provided for Make.com YouTube Short item {item.get('id')}.")

    title, description, tags = format_youtube_short_metadata(item)
    payload = {
        "brand": f"@{LOCKED_IG_USERNAME}",
        "channel_id": LOCKED_YT_CHANNEL_ID,
        "item_id": str(item.get("id") or ""),
        "slot": str(item.get("slot") or ""),
        "type": "short",
        "title": title,
        "description": description,
        "tags": tags,
        "tags_csv": ",".join(tags),
        "category_id": LOCKED_YT_CATEGORY_ID,
        "privacy_status": "public",
        "video_url": media[0],
        "cover_url": str(item.get("cover") or ""),
        "city": str(item.get("city") or ""),
        "state": str(item.get("state") or ""),
    }
    resp = requests.post(
        webhook_url,
        json=payload,
        headers={"User-Agent": "TheImpactStoryPublisher/1.0"},
        timeout=60,
    )
    if not resp.ok:
        raise MetaGraphError(f"Make.com YouTube webhook HTTP {resp.status_code}: {resp.text[:300]}")
    pid = f"make_yt_{item.get('id', 'reel')}_{int(time.time())}"
    link = f"https://www.youtube.com/{LOCKED_YT_HANDLE}/shorts"
    try:
        j = resp.json()
        if isinstance(j, dict) and j.get("id"):
            pid = str(j["id"])
            link = f"https://www.youtube.com/shorts/{pid}"
    except Exception:
        pass
    return pid, link


def publish_youtube_direct(
    item: dict[str, Any],
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
) -> tuple[str, str]:
    """Upload a YouTube Short directly via Google YouTube Data API v3 using dedicated user OAuth credentials."""
    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype != "reel":
        return "skipped", f"{itype} (YouTube Shorts-only via Data API v3)"
    if not media:
        raise MetaGraphError(f"No video URL provided for direct YouTube Short item {item.get('id')}.")

    tok_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not tok_resp.ok:
        raise MetaGraphError(f"Direct YouTube OAuth refresh failed HTTP {tok_resp.status_code}: {tok_resp.text[:300]}")
    access_token = str(tok_resp.json().get("access_token") or "")
    if not access_token:
        raise MetaGraphError("Direct YouTube OAuth refresh returned no access_token.")

    # Verify channel lock against LOCKED_YT_CHANNEL_ID (skip cleanly if token is youtube.upload-only scope)
    ch_resp = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "id,snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if ch_resp.ok:
        ch_items = ch_resp.json().get("items") or []
        if not any(str(c.get("id")) == LOCKED_YT_CHANNEL_ID for c in ch_items):
            found = [(c.get("id"), (c.get("snippet") or {}).get("title")) for c in ch_items]
            raise MetaGraphError(f"PAGE LOCK VIOLATION: expected YouTube {LOCKED_YT_CHANNEL_ID}, got {found}")
    elif ch_resp.status_code == 403 and "insufficient" in ch_resp.text.lower():
        print(
            "[YouTube] Direct OAuth token is scoped to youtube.upload only (no channels.list read scope); "
            "proceeding directly to videos.insert upload.",
            flush=True,
        )
    else:
        raise MetaGraphError(f"Direct YouTube channel check failed HTTP {ch_resp.status_code}: {ch_resp.text[:300]}")

    local_path_raw = str(item.get("local_video_path") or "").strip()
    local_path = Path(local_path_raw) if local_path_raw else None
    if local_path and local_path.is_file():
        video_bytes = local_path.read_bytes()
    else:
        vid_resp = requests.get(media[0], headers={"User-Agent": "TheImpactStoryPublisher/1.0"}, timeout=120)
        if not vid_resp.ok:
            raise MetaGraphError(f"Could not download Reel MP4 for YouTube upload: HTTP {vid_resp.status_code}")
        video_bytes = vid_resp.content

    title, description, tags = format_youtube_short_metadata(item)
    meta_body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": LOCKED_YT_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": False,
        },
    }
    init_resp = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(len(video_bytes)),
            "X-Upload-Content-Type": "video/mp4",
        },
        json=meta_body,
        timeout=30,
    )
    if not init_resp.ok:
        raise MetaGraphError(f"Direct YouTube resumable init failed HTTP {init_resp.status_code}: {init_resp.text[:300]}")
    upload_url = init_resp.headers.get("Location") or ""
    if not upload_url:
        raise MetaGraphError("Direct YouTube resumable init returned no Location header.")

    up_resp = requests.put(
        upload_url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "video/mp4",
            "Content-Length": str(len(video_bytes)),
        },
        data=video_bytes,
        timeout=240,
    )
    if not up_resp.ok:
        raise MetaGraphError(f"Direct YouTube video upload failed HTTP {up_resp.status_code}: {up_resp.text[:300]}")
    vid = str(up_resp.json().get("id") or "")
    if not vid:
        raise MetaGraphError(f"Direct YouTube upload returned no video id: {up_resp.text[:300]}")
    return vid, f"https://www.youtube.com/shorts/{vid}"


def publish_x_via_make(item: dict[str, Any], webhook_url: str) -> tuple[str, str]:
    """Send a verified @theimpactstory post payload to Make.com Custom Webhook for X (Buffer/Twitter)."""
    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype == "story":
        return "skipped", "story (not applicable on X)"

    text = format_x_post(item)
    primary_media = media[0] if media else ""
    payload: dict[str, Any] = {
        "brand": f"@{LOCKED_IG_USERNAME}",
        "x_handle": LOCKED_X_HANDLE,
        "item_id": str(item.get("id") or ""),
        "slot": str(item.get("slot") or ""),
        "type": "video" if itype == "reel" else ("image" if primary_media else "text"),
        "original_type": itype,
        "text": text,
        "city": str(item.get("city") or ""),
        "state": str(item.get("state") or ""),
    }
    if primary_media:
        payload["mediaUrl"] = primary_media
        payload["media_url"] = primary_media
        payload["media_urls"] = media[:4]
    resp = requests.post(
        webhook_url,
        json=payload,
        headers={"User-Agent": "TheImpactStoryPublisher/1.0"},
        timeout=45,
    )
    if not resp.ok:
        raise MetaGraphError(f"Make.com X webhook HTTP {resp.status_code}: {resp.text[:300]}")
    pid = f"make_x_{item.get('id', 'post')}_{int(time.time())}"
    link = f"https://x.com/{LOCKED_X_HANDLE.lstrip('@')}"
    try:
        j = resp.json()
        if isinstance(j, dict) and j.get("id"):
            pid = str(j["id"])
            link = f"https://x.com/{LOCKED_X_HANDLE.lstrip('@')}/status/{pid}"
    except Exception:
        pass
    return pid, link


def _buffer_graphql(api_key: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a GraphQL query/mutation against Buffer's API (https://api.buffer.com)."""
    payload: dict[str, Any] = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    resp = requests.post(
        "https://api.buffer.com",
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "TheImpactStoryPublisher/1.0",
        },
        timeout=45,
    )
    if not resp.ok:
        raise MetaGraphError(f"Buffer API HTTP {resp.status_code}: {resp.text[:350]}")
    body = resp.json()
    if body.get("errors"):
        raise MetaGraphError(f"Buffer GraphQL errors: {json.dumps(body['errors'])[:350]}")
    return body.get("data") or {}


def _buffer_upload_bytes(api_key: str, org_id: str, filename: str, raw_bytes: bytes) -> str:
    """Upload raw media bytes to Buffer's Tus upload service and return its asset ID."""
    import base64

    fn_b64 = base64.b64encode(filename.encode("utf-8")).decode("ascii")
    org_b64 = base64.b64encode(org_id.encode("utf-8")).decode("ascii")
    up_resp = requests.post(
        "https://uploads.buffer.com/uploads",
        data=raw_bytes,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Tus-Resumable": "1.0.0",
            "Content-Type": "application/offset+octet-stream",
            "Upload-Length": str(len(raw_bytes)),
            "Upload-Metadata": f"filename {fn_b64},organizationId {org_b64}",
            "User-Agent": "TheImpactStoryPublisher/1.0",
        },
        timeout=180,
    )
    if not up_resp.ok:
        raise MetaGraphError(f"Buffer media upload HTTP {up_resp.status_code}: {up_resp.text[:350]}")
    up_json = up_resp.json()
    asset_id = str(up_json.get("id") or "").strip()
    if not asset_id:
        raise MetaGraphError(f"Buffer media upload returned no asset id: {up_resp.text[:350]}")
    return asset_id


def _load_media_bytes(media_url: str) -> tuple[str, bytes]:
    """Load media bytes from local repo if available, else download from URL."""
    filename = Path(media_url.split("?")[0]).name or "media.png"
    marker = "/main/"
    if marker in media_url:
        rel_path = media_url.split(marker, 1)[1].split("?")[0]
        local_path = Path(__file__).resolve().parent.parent / rel_path
        if local_path.is_file():
            return filename, local_path.read_bytes()
    r = requests.get(media_url, headers={"User-Agent": "TheImpactStoryPublisher/1.0"}, timeout=120)
    if not r.ok:
        raise MetaGraphError(f"Failed to download media for Buffer ({media_url}): HTTP {r.status_code}")
    return filename, r.content


def _buffer_upload_asset(api_key: str, org_id: str, media_url: str) -> str:
    """Upload an image or video URL/local file to Buffer's Tus upload service and return its asset ID."""
    filename, raw_bytes = _load_media_bytes(media_url)
    return _buffer_upload_bytes(api_key, org_id, filename, raw_bytes)


def _buffer_get_org_id(api_key: str) -> str:
    org_data = _buffer_graphql(api_key, "query { account { organizations { id } } }")
    orgs = ((org_data.get("account") or {}).get("organizations") or [])
    if not orgs or not orgs[0].get("id"):
        raise MetaGraphError("Buffer account returned no organizationId for media upload.")
    return str(orgs[0]["id"])


def _buffer_create_post(api_key: str, channel_id: str, text: str, assets_input: list[dict[str, Any]]) -> str:
    """Execute Buffer createPost mutation (mode: shareNow) and return the Buffer post ID."""
    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess {
          post {
            id
            status
            text
          }
        }
        ... on MutationError {
          message
        }
      }
    }
    """
    variables = {
        "input": {
            "channelId": channel_id,
            "text": text,
            "schedulingType": "automatic",
            "mode": "shareNow",
            "assets": assets_input,
        }
    }
    data = _buffer_graphql(api_key, mutation, variables)
    result = data.get("createPost") or {}
    if result.get("message"):
        raise MetaGraphError(f"Buffer createPost error: {result['message']}")
    post = result.get("post") or {}
    pid = str(post.get("id") or "").strip()
    if not pid:
        raise MetaGraphError(f"Buffer createPost returned no post id: {json.dumps(result)[:350]}")
    return pid


def publish_x_via_buffer(item: dict[str, Any], api_key: str, channel_id: str) -> tuple[str, str]:
    """Publish a verified @theimpactstory post directly to X (@impactstoryin) via Buffer GraphQL API."""
    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype == "story":
        return "skipped", "story (not applicable on X)"

    text = format_x_post(item)
    target_media = media[:1] if itype == "reel" else media[:4]

    assets_input: list[dict[str, Any]] = []
    if target_media:
        org_id = _buffer_get_org_id(api_key)
        for murl in target_media:
            asset_id = _buffer_upload_asset(api_key, org_id, murl)
            if itype == "reel":
                assets_input.append({"video": {"id": asset_id}})
            else:
                assets_input.append({"image": {"id": asset_id}})

    pid = _buffer_create_post(api_key, channel_id, text, assets_input)
    link = f"https://x.com/{LOCKED_X_HANDLE.lstrip('@')}"
    return f"buffer_{pid}", link


def publish_linkedin_via_buffer(item: dict[str, Any], api_key: str, channel_id: str) -> tuple[str, str]:
    """Publish a verified @theimpactstory post directly to the LinkedIn Company Page via Buffer GraphQL API."""
    import io
    from PIL import Image

    itype = str(item.get("type") or "")
    media: list[str] = list(item.get("media") or [])
    if itype == "story":
        return "skipped", "story (not applicable on LinkedIn)"

    text = format_linkedin_post(item)
    assets_input: list[dict[str, Any]] = []
    if media:
        org_id = _buffer_get_org_id(api_key)
        if itype == "reel":
            asset_id = _buffer_upload_asset(api_key, org_id, media[0])
            assets_input.append({"video": {"id": asset_id}})
        elif itype == "carousel" and len(media) > 1:
            # Combine carousel slides into a single PDF document for maximum LinkedIn reach
            try:
                pil_imgs: list[Image.Image] = []
                for murl in media:
                    _, raw = _load_media_bytes(murl)
                    pil_imgs.append(Image.open(io.BytesIO(raw)).convert("RGB"))
                pdf_buf = io.BytesIO()
                pil_imgs[0].save(pdf_buf, format="PDF", save_all=True, append_images=pil_imgs[1:])
                doc_title = str(item.get("topic") or "The Impact Story").strip()[:100]
                asset_id = _buffer_upload_bytes(api_key, org_id, "theimpactstory_carousel.pdf", pdf_buf.getvalue())
                assets_input.append({"document": {"id": asset_id, "title": doc_title}})
            except Exception:
                for murl in media[:9]:
                    asset_id = _buffer_upload_asset(api_key, org_id, murl)
                    assets_input.append({"image": {"id": asset_id}})
        else:
            asset_id = _buffer_upload_asset(api_key, org_id, media[0])
            assets_input.append({"image": {"id": asset_id}})

    pid = _buffer_create_post(api_key, channel_id, text, assets_input)
    link = f"https://www.linkedin.com/company/{LOCKED_LINKEDIN_COMPANY_SLUG}/"
    return f"buffer_{pid}", link


class ComposioPublisher:
    """Publishes strictly to @theimpactstory (Instagram + FB Page + YouTube) via Composio Connect MCP."""

    def __init__(
        self,
        consumer_key: str,
        mcp_url: str = COMPOSIO_MCP_URL,
        *,
        ig_user_id: str | None = None,
        ig_username: str | None = None,
        ig_account: str | None = None,
        yt_channel_id: str | None = None,
        yt_account: str | None = None,
    ):
        if not consumer_key:
            raise MetaGraphError("Missing COMPOSIO_CONSUMER_KEY environment variable.")
        target_uid = LOCKED_IG_USER_ID if ig_user_id is None else ig_user_id.strip()
        target_user = (
            LOCKED_IG_USERNAME if ig_username is None else ig_username.strip().lstrip("@")
        ).lower()
        if target_user != LOCKED_IG_USERNAME.lower() or target_uid != LOCKED_IG_USER_ID:
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: refused to initialize ComposioPublisher for "
                f"@{target_user} (id={target_uid}). This project is strictly locked to "
                f"@{LOCKED_IG_USERNAME} (id={LOCKED_IG_USER_ID}) only."
            )
        resolved_account = (ig_account or "").strip() or LOCKED_IG_COMPOSIO_ACCOUNT
        if any(tok in resolved_account.lower() for tok in ("gatha", "culturegatha", "honey-wince")):
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: refused Composio account {resolved_account!r}. "
                f"This project is strictly locked to @{LOCKED_IG_USERNAME} only."
            )
        target_yt_cid = LOCKED_YT_CHANNEL_ID if yt_channel_id is None else yt_channel_id.strip()
        if target_yt_cid != LOCKED_YT_CHANNEL_ID:
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: refused YouTube channel {target_yt_cid!r}. "
                f"This project is strictly locked to {LOCKED_YT_HANDLE} ({LOCKED_YT_CHANNEL_ID}) only."
            )
        resolved_yt_account = (yt_account or "").strip() or LOCKED_YT_COMPOSIO_ACCOUNT
        if any(tok in resolved_yt_account.lower() for tok in ("gatha", "culturegatha")):
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: refused YouTube Composio account {resolved_yt_account!r}."
            )
        self.mcp_url = mcp_url
        self.ig_user_id = LOCKED_IG_USER_ID
        self.ig_username = LOCKED_IG_USERNAME.lower()
        self.ig_account = resolved_account
        self.fb_account = LOCKED_FB_COMPOSIO_ACCOUNT
        self.yt_channel_id = LOCKED_YT_CHANNEL_ID
        self.yt_account = resolved_yt_account
        self.li_account = LOCKED_LINKEDIN_COMPOSIO_ACCOUNT
        self.li_org_id = LOCKED_LINKEDIN_ORG_ID
        self.x_account = LOCKED_X_COMPOSIO_ACCOUNT
        self._active_toolkits_cache: dict[str, bool] | None = None
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {consumer_key}",
                "User-Agent": "TheImpactStoryPublisher/1.0",
            }
        )
        self._req_id = 0

    def get_active_toolkits(self) -> dict[str, bool]:
        """Return live Composio connection status for instagram, facebook, youtube, linkedin, twitter."""
        if self._active_toolkits_cache is not None:
            return dict(self._active_toolkits_cache)
        status = {"instagram": False, "facebook": False, "youtube": False, "linkedin": False, "twitter": False}
        try:
            res = self._mcp_call(
                "COMPOSIO_SEARCH_TOOLS",
                {
                    "queries": [
                        {"use_case": "instagram get user info"},
                        {"use_case": "facebook list managed pages"},
                        {"use_case": "youtube upload video"},
                        {"use_case": "linkedin create post"},
                        {"use_case": "twitter create post"},
                    ]
                },
                timeout_s=60,
            )
            for entry in (res.get("data") or {}).get("toolkit_connection_statuses") or []:
                tk = str(entry.get("toolkit") or "").lower()
                if tk in status:
                    status[tk] = bool(entry.get("has_active_connection"))
        except Exception as exc:
            print(f"[Composio] Warning: could not query toolkit statuses: {exc}")
        self._active_toolkits_cache = status
        return dict(status)

    def _mcp_call(self, tool_name: str, arguments: dict[str, Any], timeout_s: int = 120) -> dict[str, Any]:
        self._req_id += 1
        resp = self.session.post(
            self.mcp_url,
            json={
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            timeout=timeout_s,
        )
        if not resp.ok:
            raise MetaGraphError(
                f"Composio MCP HTTP {resp.status_code} calling {tool_name}: {resp.text[:300]}"
            )

        raw = resp.content.decode("utf-8", errors="replace")
        ct = resp.headers.get("Content-Type", "")
        envelope: dict[str, Any] = {}
        if "text/event-stream" in ct:
            for line in raw.split("\n"):
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    try:
                        envelope = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
        else:
            envelope = json.loads(raw)

        if "error" in envelope:
            raise MetaGraphError(f"Composio MCP error on {tool_name}: {envelope['error']}")

        result = envelope.get("result") or {}
        texts = [
            c.get("text", "")
            for c in result.get("content", [])
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        joined = "".join(texts).strip()
        if result.get("isError"):
            detail = joined or str(result)
            try:
                parsed_err = json.loads(joined)
                res_list = (parsed_err.get("data") or {}).get("results") or []
                if res_list and isinstance(res_list[0], dict):
                    first_err = res_list[0].get("error") or (res_list[0].get("response") or {}).get("error")
                    if first_err:
                        detail = str(first_err)
                elif parsed_err.get("error"):
                    detail = str(parsed_err["error"])
            except Exception:
                pass
            raise MetaGraphError(detail)
        if not joined:
            return {}
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return {"raw": joined}

    def _exec_tool(self, tool_slug: str, arguments: dict[str, Any], timeout_s: int = 180) -> dict[str, Any]:
        tool_entry: dict[str, Any] = {"tool_slug": tool_slug, "arguments": arguments}
        if self.ig_account and tool_slug.startswith("INSTAGRAM_"):
            tool_entry["account"] = self.ig_account
        elif self.fb_account and tool_slug.startswith("FACEBOOK_"):
            tool_entry["account"] = self.fb_account
        elif self.yt_account and tool_slug.startswith("YOUTUBE_"):
            tool_entry["account"] = self.yt_account
        elif self.li_account and tool_slug.startswith("LINKEDIN_"):
            tool_entry["account"] = self.li_account
        elif self.x_account and tool_slug.startswith("TWITTER_"):
            tool_entry["account"] = self.x_account
        payload = self._mcp_call(
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {
                "tools": [tool_entry],
                "sync_response_to_workbench": False,
            },
            timeout_s=timeout_s,
        )
        if not payload.get("successful", False):
            raise MetaGraphError(f"Composio {tool_slug} failed: {payload.get('error') or payload}")
        results = (payload.get("data") or {}).get("results") or []
        if not results:
            raise MetaGraphError(f"Composio {tool_slug} returned empty results: {payload}")
        resp = results[0].get("response") or {}
        if not resp.get("successful", False):
            raise MetaGraphError(
                f"Composio {tool_slug} execution error: {resp.get('error') or resp.get('data') or resp}"
            )
        return resp.get("data") or {}

    def _run_workbench(self, code: str, thought: str, step: str, timeout_s: int = 240) -> dict[str, Any]:
        """Run a short Python snippet in Composio Remote Workbench (used for file-uploadable YouTube tools)."""
        payload = self._mcp_call(
            "COMPOSIO_REMOTE_WORKBENCH",
            {
                "thought": thought,
                "current_step": step,
                "code_to_execute": code,
            },
            timeout_s=timeout_s,
        )
        if not payload.get("successful", False):
            raise MetaGraphError(f"Composio workbench failed ({step}): {payload.get('error') or payload}")
        data = payload.get("data") or {}
        stdout = str(data.get("stdout") or "")
        stderr = str(data.get("stderr") or "")
        wb_err = str(data.get("error") or "")
        for line in reversed(stdout.splitlines()):
            if line.startswith("JSON_RESULT:"):
                parsed = json.loads(line[len("JSON_RESULT:"):].strip())
                if not parsed.get("ok"):
                    raise MetaGraphError(f"Composio workbench error ({step}): {parsed.get('error') or parsed}")
                return parsed
        raise MetaGraphError(
            f"Composio workbench returned no JSON_RESULT ({step}): err={wb_err} stderr={stderr[:400]} stdout={stdout[-400:]}"
        )

    def verify_ig_page_lock(self) -> None:
        """Hard safety check: confirm Composio Instagram connection resolves to the expected IG account."""
        try:
            # Meta/Composio recommends 'me' for querying the authenticated Business/Creator account;
            # direct numeric ID lookups can fail with 400 Unsupported get request.
            ig_info = self._exec_tool(
                "INSTAGRAM_GET_USER_INFO",
                {"ig_user_id": "me", "fields": "id,username,name"},
            )
        except MetaGraphError:
            if not self.ig_user_id or self.ig_user_id == "me":
                raise
            ig_info = self._exec_tool(
                "INSTAGRAM_GET_USER_INFO",
                {"ig_user_id": self.ig_user_id, "fields": "id,username,name"},
            )
        resolved_id = str(ig_info.get("id") or "").strip()
        if self.ig_user_id and self.ig_user_id != "me":
            if resolved_id != self.ig_user_id:
                raise MetaGraphError(f"PAGE LOCK VIOLATION: expected IG id {self.ig_user_id}, got {ig_info}")
        else:
            if not resolved_id:
                raise MetaGraphError(
                    f"PAGE LOCK VIOLATION: could not resolve IG user id for @{self.ig_username}: {ig_info}"
                )
            self.ig_user_id = resolved_id
        username = str(ig_info.get("username", "")).strip().lower()
        if username != self.ig_username:
            raise MetaGraphError(f"PAGE LOCK VIOLATION: expected IG @{self.ig_username}, got @{username}")

    def verify_yt_channel_lock(self) -> bool:
        """Verify Composio YouTube account resolves to LOCKED_YT_CHANNEL_ID (tolerates read-only quotaExceeded)."""
        try:
            res = self._exec_tool("YOUTUBE_LIST_CHANNELS", {"mine": True, "part": "snippet"})
        except MetaGraphError as exc:
            msg = str(exc)
            if "quotaExceeded" in msg or "exceeded your" in msg.lower():
                print(
                    f"[YouTube] Read-only channel check skipped due to shared YouTube API quota "
                    f"(account hard-locked to {self.yt_account} / {self.yt_channel_id})."
                )
                return False
            raise
        items = res.get("items") or []
        if not items:
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: no YouTube channel found on account {self.yt_account!r} "
                f"(expected {self.yt_channel_id})."
            )
        matched = [ch for ch in items if str(ch.get("id")) == self.yt_channel_id]
        if not matched:
            found = [(ch.get("id"), (ch.get("snippet") or {}).get("title")) for ch in items]
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: expected YouTube channel {self.yt_channel_id} ({LOCKED_YT_HANDLE}), "
                f"got {found}"
            )
        return True

    def verify_page_lock(self) -> None:
        """Hard safety check: confirm Composio connections resolve to @theimpactstory and FB Page 1537359822783407."""
        self.verify_ig_page_lock()

        pages_resp = self._exec_tool("FACEBOOK_LIST_MANAGED_PAGES", {})
        pages = pages_resp.get("data") or []
        matched = [p for p in pages if str(p.get("id")) == LOCKED_FB_PAGE_ID]
        if not matched:
            found = [(p.get("id"), p.get("name")) for p in pages]
            raise MetaGraphError(
                f"PAGE LOCK VIOLATION: FB Page {LOCKED_FB_PAGE_ID} not found in managed pages: {found}"
            )

    def _fetch_ig_permalink(self, media_id: str, fallback: str = "") -> str:
        try:
            info = self._exec_tool(
                "INSTAGRAM_GET_IG_MEDIA",
                {"ig_media_id": str(media_id), "fields": "id,permalink"},
            )
            return str(info.get("permalink") or fallback)
        except Exception:
            return fallback

    def _require_resolved_ig_user_id(self) -> str:
        if not self.ig_user_id or self.ig_user_id == "me":
            self.verify_ig_page_lock()
        return self.ig_user_id

    def _ig_publish_container(self, creation_id: str, max_wait_s: int = 120) -> str:
        ig_uid = self._require_resolved_ig_user_id()
        pub = self._exec_tool(
            "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
            {
                "ig_user_id": ig_uid,
                "creation_id": str(creation_id),
                "max_wait_seconds": max_wait_s,
                "poll_interval_seconds": 5,
            },
            timeout_s=max_wait_s + 60,
        )
        mid = pub.get("id")
        if not mid:
            raise MetaGraphError(f"IG media_publish did not return an id: {pub}")
        return str(mid)

    def publish_instagram(self, item: dict[str, Any]) -> tuple[str, str]:
        ig_uid = self._require_resolved_ig_user_id()
        itype = item["type"]
        media: list[str] = item["media"]
        caption: str = item.get("caption", "")

        if itype == "image":
            c = self._exec_tool(
                "INSTAGRAM_POST_IG_USER_MEDIA",
                {
                    "ig_user_id": ig_uid,
                    "image_url": media[0],
                    "caption": caption,
                    "is_ai_generated": False,
                },
            )
            mid = self._ig_publish_container(c["id"], max_wait_s=90)
            return mid, self._fetch_ig_permalink(mid)

        if itype == "carousel":
            child_ids: list[str] = []
            for url in media:
                c = self._exec_tool(
                    "INSTAGRAM_POST_IG_USER_MEDIA",
                    {
                        "ig_user_id": ig_uid,
                        "image_url": url,
                        "is_carousel_item": True,
                        "is_ai_generated": False,
                    },
                )
                child_ids.append(str(c["id"]))
            parent = self._exec_tool(
                "INSTAGRAM_POST_IG_USER_MEDIA",
                {
                    "ig_user_id": ig_uid,
                    "media_type": "CAROUSEL",
                    "children": child_ids,
                    "caption": caption,
                    "is_ai_generated": False,
                },
            )
            mid = self._ig_publish_container(parent["id"], max_wait_s=120)
            return mid, self._fetch_ig_permalink(mid)

        if itype == "reel":
            args: dict[str, Any] = {
                "ig_user_id": ig_uid,
                "media_type": "REELS",
                "video_url": media[0],
                "caption": caption,
                "share_to_feed": bool(item.get("share_to_feed", True)),
                "is_ai_generated": False,
            }
            if item.get("cover"):
                args["cover_url"] = item["cover"]
            elif item.get("cover_offset_ms") is not None:
                args["thumb_offset"] = int(item["cover_offset_ms"])
            c = self._exec_tool("INSTAGRAM_POST_IG_USER_MEDIA", args, timeout_s=120)
            mid = self._ig_publish_container(c["id"], max_wait_s=240)
            return mid, self._fetch_ig_permalink(mid)

        if itype == "story":
            c = self._exec_tool(
                "INSTAGRAM_POST_IG_USER_MEDIA",
                {
                    "ig_user_id": ig_uid,
                    "media_type": "STORIES",
                    "image_url": media[0],
                },
            )
            mid = self._ig_publish_container(c["id"], max_wait_s=90)
            return mid, "story (no permalink)"

        raise MetaGraphError(f"Unsupported Instagram item type: {itype}")

    def publish_facebook(self, item: dict[str, Any]) -> tuple[str, str]:
        itype = item["type"]
        media: list[str] = item["media"]
        caption: str = item.get("caption", "")

        if itype == "image":
            res = self._exec_tool(
                "FACEBOOK_CREATE_PHOTO_POST",
                {
                    "page_id": LOCKED_FB_PAGE_ID,
                    "url": media[0],
                    "message": caption,
                    "published": True,
                },
            )
            pid = str(res.get("post_id") or res.get("id"))
            return pid, f"https://www.facebook.com/{pid}"

        if itype == "carousel":
            res = self._exec_tool(
                "FACEBOOK_CREATE_MULTI_PHOTO_POST",
                {
                    "page_id": LOCKED_FB_PAGE_ID,
                    "photo_urls": media,
                    "message": caption,
                },
                timeout_s=180,
            )
            pid = res.get("post_id") or res.get("id")
            if not pid:
                raise MetaGraphError(f"FB multi-photo post did not return a post id: {res}")
            pid = str(pid)
            return pid, f"https://www.facebook.com/{pid}"

        if itype == "reel":
            res = self._exec_tool(
                "FACEBOOK_PUBLISH_PAGE_REEL",
                {
                    "page_id": LOCKED_FB_PAGE_ID,
                    "file_url": media[0],
                    "description": caption,
                    "video_state": "PUBLISHED",
                    "is_ai_generated": False,
                },
                timeout_s=240,
            )
            vid = str(res.get("video_id") or res.get("id") or res.get("post_id"))
            return vid, f"https://www.facebook.com/reel/{vid}/"

        if itype == "story":
            up = self._exec_tool(
                "FACEBOOK_CREATE_PHOTO_POST",
                {"page_id": LOCKED_FB_PAGE_ID, "url": media[0], "published": False},
            )
            st = self._exec_tool(
                "FACEBOOK_PUBLISH_PAGE_PHOTO_STORY",
                {"page_id": LOCKED_FB_PAGE_ID, "photo_id": str(up["id"])},
            )
            sid = str(st.get("post_id") or st.get("id") or up["id"])
            return sid, "story (no permalink)"

        raise MetaGraphError(f"Unsupported Facebook item type: {itype}")

    def publish_youtube(self, item: dict[str, Any]) -> tuple[str, str]:
        """Publish YouTube Shorts (from reel.mp4) or YouTube Community Posts (from p1/p2 images) via Composio."""
        itype = str(item.get("type") or "")
        media: list[str] = list(item.get("media") or [])
        if not media:
            raise MetaGraphError(f"No media URLs provided for YouTube {itype} item {item.get('id')}.")

        if itype == "reel":
            title, description, tags = format_youtube_short_metadata(item)
            cfg = {
                "video_url": media[0],
                "title": title,
                "description": description,
                "tags": tags,
                "category_id": LOCKED_YT_CATEGORY_ID,
                "account": self.yt_account,
            }
            code = (
                "import json, urllib.request\n"
                f"cfg = {json.dumps(cfg, ensure_ascii=False)}\n"
                "local_path = '/tmp/impactstory_short.mp4'\n"
                "req = urllib.request.Request(cfg['video_url'], headers={'User-Agent': 'TheImpactStoryPublisher/1.0'})\n"
                "with urllib.request.urlopen(req, timeout=120) as r, open(local_path, 'wb') as f:\n"
                "    f.write(r.read())\n"
                "up, up_err = upload_local_file(local_path)\n"
                "if up_err or not (up or {}).get('s3key'):\n"
                "    print('JSON_RESULT:' + json.dumps({'ok': False, 'error': f'upload_local_file failed: {up_err or up}'}))\n"
                "else:\n"
                "    args = {\n"
                "        'title': cfg['title'],\n"
                "        'description': cfg['description'],\n"
                "        'tags': cfg['tags'],\n"
                "        'categoryId': cfg['category_id'],\n"
                "        'privacyStatus': 'public',\n"
                "        'videoFile': {'name': 'short.mp4', 'mimetype': 'video/mp4', 's3key': up['s3key']},\n"
                "    }\n"
                "    res, err = run_composio_tool('YOUTUBE_MULTIPART_UPLOAD_VIDEO', args, account=cfg['account'])\n"
                "    if err:\n"
                "        print('JSON_RESULT:' + json.dumps({'ok': False, 'error': str(err)}))\n"
                "    else:\n"
                "        d = (res or {}).get('data') or res or {}\n"
                "        vid = d.get('id') or d.get('video_id') or (d.get('response_data') or {}).get('id') or ''\n"
                "        if not vid:\n"
                "            print('JSON_RESULT:' + json.dumps({'ok': False, 'error': f'No video id in response: {str(res)[:400]}'}))\n"
                "        else:\n"
                "            print('JSON_RESULT:' + json.dumps({'ok': True, 'id': str(vid)}))\n"
            )
            try:
                out = self._run_workbench(
                    code,
                    thought="Download Reel MP4 and publish YouTube Short via YOUTUBE_MULTIPART_UPLOAD_VIDEO",
                    step="youtube_upload_short",
                    timeout_s=240,
                )
            except MetaGraphError as yt_exc:
                msg = str(yt_exc)
                if (
                    "RESOURCE_EXHAUSTED" in msg
                    or "Quota exceeded" in msg
                    or "quotaExceeded" in msg
                    or '"code": 429' in msg
                ):
                    print(
                        "[YouTube] Composio shared project daily upload quota exhausted (429). "
                        "Marked 'retry_after_quota_reset' — will automatically retry once after "
                        "YouTube's 00:00 PT (13:30 IST) daily quota refresh."
                    )
                    return (
                        "retry_after_quota_reset",
                        "queued: retry once after YouTube quota refresh (13:30 IST / 00:00 PT)",
                    )
                raise
            vid = str(out["id"])
            self._maybe_add_yt_to_playlist(vid, item)
            return vid, f"https://www.youtube.com/shorts/{vid}"

        if itype in ("image", "carousel"):
            # Google's public YouTube Data API v3 does not expose Community image posts
            # (YOUTUBE_UPLOAD_POST_IMAGE returns HTTP 404 Method not found). Keep YouTube strictly for Shorts (reels).
            return "skipped", "image/carousel (YouTube Shorts-only via Data API v3)"

        if itype == "story":
            return "skipped", "story (not applicable on YouTube)"

        raise MetaGraphError(f"Unsupported YouTube item type: {itype}")

    def _maybe_add_yt_to_playlist(self, video_id: str, item: dict[str, Any]) -> None:
        """Best-effort add uploaded YouTube Short to the matching category playlist (never fails publish)."""
        seg = str(item.get("segment") or item.get("category") or "").upper()
        keyword_map = {
            "CHANGEMAKERS": "changemakers",
            "PRO_PLANET": "pro planet",
            "CSR_IMPACT": "csr impact",
            "GROUND_REPORT": "ground",
            "EXPLAINER": "explainer",
            "IMPACT_CRAFT": "craft",
        }
        target_kw = next((kw for k, kw in keyword_map.items() if k in seg), "changemakers")
        try:
            pl_res = self._exec_tool("YOUTUBE_LIST_USER_PLAYLISTS", {"part": "snippet", "maxResults": 25})
            for pl in pl_res.get("items") or []:
                title = str((pl.get("snippet") or {}).get("title") or "").lower()
                pl_id = str(pl.get("id") or "").strip()
                if pl_id and target_kw in title:
                    self._exec_tool("YOUTUBE_ADD_VIDEO_TO_PLAYLIST", {"playlistId": pl_id, "videoId": video_id})
                    print(f"[YouTube] Added Short {video_id} to playlist '{title}' ({pl_id}).")
                    return
        except Exception as exc:
            print(f"[YouTube] Playlist attach skipped (non-fatal): {exc}")

    def _resolve_linkedin_author(self) -> str:
        """Strictly resolve LinkedIn Company Page organization URN (personal profile posting is disabled)."""
        if not self.li_org_id:
            raise MetaGraphError(
                "PAGE LOCK: LOCKED_LINKEDIN_ORG_ID is not set. "
                "Personal LinkedIn profile posting is disabled; configure Company Page org ID first."
            )
        return f"urn:li:organization:{self.li_org_id}"

    def publish_linkedin(self, item: dict[str, Any]) -> tuple[str, str]:
        """Publish strictly to LinkedIn Company Page (PDF Document Carousel for p1, single image for p2, native video for reel)."""
        itype = str(item.get("type") or "")
        media: list[str] = list(item.get("media") or [])
        if itype == "story":
            return "skipped", "story (not applicable on LinkedIn)"
        if not media:
            raise MetaGraphError(f"No media URLs provided for LinkedIn {itype} item {item.get('id')}.")

        commentary = format_linkedin_post(item)
        author_urn = self._resolve_linkedin_author()

        if itype == "reel":
            up = self._exec_tool("LINKEDIN_UPLOAD_VIDEO", {"video_url": media[0]}, timeout_s=240)
            video_urn = str(
                up.get("video_urn")
                or up.get("asset")
                or up.get("id")
                or (up.get("data") or {}).get("video_urn")
                or ""
            ).strip()
            if not video_urn:
                raise MetaGraphError(f"LinkedIn video upload did not return a video_urn: {up}")
            res = self._exec_tool(
                "LINKEDIN_CREATE_LINKED_IN_POST",
                {
                    "author": author_urn,
                    "commentary": commentary,
                    "content": {
                        "media": {
                            "id": video_urn,
                            "title": str(item.get("yt_title") or "The Impact Story").replace("#Shorts", "").strip()[:100],
                        }
                    },
                    "visibility": "PUBLIC",
                    "lifecycleState": "PUBLISHED",
                },
                timeout_s=180,
            )
            pid = str(res.get("id") or res.get("post_urn") or res.get("urn") or video_urn)
            return pid, f"https://www.linkedin.com/feed/update/{pid}/"

        if itype == "carousel":
            # Auto-combine p1_s1..sN.png into a single PDF document carousel inside workbench for max LinkedIn reach
            cfg = {
                "image_urls": media[:10],
                "author": author_urn,
                "commentary": commentary,
                "account": self.li_account or None,
            }
            code = (
                "import json, urllib.request\n"
                "from PIL import Image\n"
                f"cfg = {json.dumps(cfg, ensure_ascii=False)}\n"
                "imgs = []\n"
                "for idx, url in enumerate(cfg['image_urls']):\n"
                "    p = f'/tmp/li_slide_{idx+1}.png'\n"
                "    req = urllib.request.Request(url, headers={'User-Agent': 'TheImpactStoryPublisher/1.0'})\n"
                "    with urllib.request.urlopen(req, timeout=60) as r, open(p, 'wb') as f:\n"
                "        f.write(r.read())\n"
                "    imgs.append(Image.open(p).convert('RGB'))\n"
                "pdf_path = '/tmp/impactstory_carousel.pdf'\n"
                "imgs[0].save(pdf_path, 'PDF', save_all=True, append_images=imgs[1:], resolution=150.0)\n"
                "up, up_err = upload_local_file(pdf_path)\n"
                "kw = {'account': cfg['account']} if cfg.get('account') else {}\n"
                "doc_urn = ''\n"
                "if not up_err and (up or {}).get('s3key'):\n"
                "    dres, derr = run_composio_tool('LINKEDIN_UPLOAD_DOCUMENT', {'file': {'name': 'theimpactstory_carousel.pdf', 'mimetype': 'application/pdf', 's3key': up['s3key']}}, **kw)\n"
                "    if not derr:\n"
                "        dd = (dres or {}).get('data') or dres or {}\n"
                "        doc_urn = str(dd.get('document') or dd.get('document_urn') or dd.get('id') or '').strip()\n"
                "post_args = {'author': cfg['author'], 'commentary': cfg['commentary'], 'visibility': 'PUBLIC', 'lifecycleState': 'PUBLISHED'}\n"
                "if doc_urn:\n"
                "    post_args['content'] = {'media': {'id': doc_urn, 'title': 'The Impact Story Carousel'}}\n"
                "else:\n"
                "    post_args['images'] = cfg['image_urls']\n"
                "pres, perr = run_composio_tool('LINKEDIN_CREATE_LINKED_IN_POST', post_args, **kw)\n"
                "if perr and doc_urn:\n"
                "    # Fallback cleanly to native multi-image post if document content field is rejected\n"
                "    post_args.pop('content', None)\n"
                "    post_args['images'] = cfg['image_urls']\n"
                "    pres, perr = run_composio_tool('LINKEDIN_CREATE_LINKED_IN_POST', post_args, **kw)\n"
                "if perr:\n"
                "    print('JSON_RESULT:' + json.dumps({'ok': False, 'error': str(perr)}))\n"
                "else:\n"
                "    pd = (pres or {}).get('data') or pres or {}\n"
                "    pid = str(pd.get('id') or pd.get('post_id') or pd.get('urn') or 'published')\n"
                "    print('JSON_RESULT:' + json.dumps({'ok': True, 'id': pid}))\n"
            )
            out = self._run_workbench(
                code,
                thought="Combine carousel slides into PDF and publish LinkedIn Document Carousel",
                step="linkedin_publish_carousel",
                timeout_s=240,
            )
            pid = str(out["id"])
            return pid, f"https://www.linkedin.com/feed/update/{pid}/"

        if itype == "image":
            res = self._exec_tool(
                "LINKEDIN_CREATE_LINKED_IN_POST",
                {
                    "author": author_urn,
                    "commentary": commentary,
                    "images": [media[0]],
                    "visibility": "PUBLIC",
                    "lifecycleState": "PUBLISHED",
                },
                timeout_s=180,
            )
            pid = str(res.get("id") or res.get("post_id") or res.get("urn") or "published")
            return pid, f"https://www.linkedin.com/feed/update/{pid}/"

        raise MetaGraphError(f"Unsupported LinkedIn item type: {itype}")

    def publish_x(self, item: dict[str, Any]) -> tuple[str, str]:
        """Publish to X / Twitter (up to 4 images for carousel/image, native vertical video for reel)."""
        itype = str(item.get("type") or "")
        media: list[str] = list(item.get("media") or [])
        if itype == "story":
            return "skipped", "story (not applicable on X)"
        if not media:
            raise MetaGraphError(f"No media URLs provided for X {itype} item {item.get('id')}.")

        x_text = format_x_post(item)
        cfg = {
            "itype": itype,
            "media_urls": media[:4] if itype in ("image", "carousel") else media[:1],
            "text": x_text,
            "account": self.x_account or None,
        }
        code = (
            "import base64, json, mimetypes, os, time, urllib.request\n"
            f"cfg = {json.dumps(cfg, ensure_ascii=False)}\n"
            "kw = {'account': cfg['account']} if cfg.get('account') else {}\n"
            "media_ids = []\n"
            "err_msg = ''\n"
            "if cfg['itype'] in ('image', 'carousel'):\n"
            "    for idx, url in enumerate(cfg['media_urls']):\n"
            "        ext = os.path.splitext(url.split('?')[0])[1].lower() or '.png'\n"
            "        fname = f'x_img_{idx+1}{ext}'\n"
            "        lp = f'/tmp/{fname}'\n"
            "        req = urllib.request.Request(url, headers={'User-Agent': 'TheImpactStoryPublisher/1.0'})\n"
            "        with urllib.request.urlopen(req, timeout=60) as r, open(lp, 'wb') as f:\n"
            "            f.write(r.read())\n"
            "        up, uerr = upload_local_file(lp)\n"
            "        if uerr or not (up or {}).get('s3key'):\n"
            "            err_msg = f'upload_local_file[{idx}] failed: {uerr or up}'\n"
            "            break\n"
            "        mime = mimetypes.guess_type(fname)[0] or 'image/png'\n"
            "        mres, merr = run_composio_tool('TWITTER_UPLOAD_MEDIA', {'media': {'name': fname, 'mimetype': mime, 's3key': up['s3key']}, 'media_category': 'tweet_image', 'media_type': mime}, **kw)\n"
            "        if merr:\n"
            "            err_msg = f'TWITTER_UPLOAD_MEDIA[{idx}] failed: {merr}'\n"
            "            break\n"
            "        md = (mres or {}).get('data') or mres or {}\n"
            "        mid = str(md.get('id') or md.get('media_id_string') or md.get('media_id') or (md.get('data') or {}).get('id') or '').strip()\n"
            "        if not mid:\n"
            "            err_msg = f'No media_id returned[{idx}]: {str(mres)[:300]}'\n"
            "            break\n"
            "        media_ids.append(mid)\n"
            "elif cfg['itype'] == 'reel':\n"
            "    lp = '/tmp/x_reel.mp4'\n"
            "    req = urllib.request.Request(cfg['media_urls'][0], headers={'User-Agent': 'TheImpactStoryPublisher/1.0'})\n"
            "    with urllib.request.urlopen(req, timeout=120) as r, open(lp, 'wb') as f:\n"
            "        f.write(r.read())\n"
            "    raw_bytes = open(lp, 'rb').read()\n"
            "    ires, ierr = run_composio_tool('TWITTER_INITIALIZE_MEDIA_UPLOAD', {'media_type': 'video/mp4', 'media_category': 'tweet_video', 'total_bytes': len(raw_bytes)}, **kw)\n"
            "    if ierr:\n"
            "        err_msg = f'TWITTER_INITIALIZE_MEDIA_UPLOAD failed: {ierr}'\n"
            "    else:\n"
            "        id_obj = (ires or {}).get('data') or ires or {}\n"
            "        mid = str(id_obj.get('id') or id_obj.get('media_id_string') or (id_obj.get('data') or {}).get('id') or '').strip()\n"
            "        chunk_size = 2 * 1024 * 1024\n"
            "        for seg_idx, off in enumerate(range(0, len(raw_bytes), chunk_size)):\n"
            "            b64 = base64.b64encode(raw_bytes[off:off+chunk_size]).decode('ascii')\n"
            "            _, aerr = run_composio_tool('TWITTER_APPEND_MEDIA_UPLOAD', {'id': mid, 'media': b64, 'segment_index': seg_idx}, **kw)\n"
            "            if aerr:\n"
            "                err_msg = f'TWITTER_APPEND_MEDIA_UPLOAD[{seg_idx}] failed: {aerr}'\n"
            "                break\n"
            "        if not err_msg:\n"
            "            _, ferr = proxy_execute('POST', f'/2/media/upload/{mid}/finalize', 'twitter')\n"
            "            if ferr:\n"
            "                err_msg = f'X finalize failed: {ferr}'\n"
            "            else:\n"
            "                for _ in range(15):\n"
            "                    sres, _ = run_composio_tool('TWITTER_GET_MEDIA_UPLOAD_STATUS', {'media_id': mid}, **kw)\n"
            "                    st = str((((sres or {}).get('data') or {}).get('processing_info') or {}).get('state') or '').lower()\n"
            "                    if st in ('', 'succeeded'):\n"
            "                        break\n"
            "                    if st == 'failed':\n"
            "                        err_msg = f'X video processing failed: {sres}'\n"
            "                        break\n"
            "                    time.sleep(3)\n"
            "                if not err_msg:\n"
            "                    media_ids.append(mid)\n"
            "if err_msg:\n"
            "    print('JSON_RESULT:' + json.dumps({'ok': False, 'error': err_msg}))\n"
            "else:\n"
            "    pargs = {'text': cfg['text']}\n"
            "    if media_ids:\n"
            "        pargs['media_media_ids'] = media_ids\n"
            "    pres, perr = run_composio_tool('TWITTER_CREATION_OF_A_POST', pargs, **kw)\n"
            "    if perr:\n"
            "        print('JSON_RESULT:' + json.dumps({'ok': False, 'error': str(perr)}))\n"
            "    else:\n"
            "        pd = (pres or {}).get('data') or pres or {}\n"
            "        tid = str(pd.get('id') or (pd.get('data') or {}).get('id') or '').strip()\n"
            "        if not tid:\n"
            "            print('JSON_RESULT:' + json.dumps({'ok': False, 'error': f'No tweet id returned: {str(pres)[:350]}'}))\n"
            "        else:\n"
            "            print('JSON_RESULT:' + json.dumps({'ok': True, 'id': tid}))\n"
        )
        try:
            out = self._run_workbench(
                code,
                thought="Upload media and publish X post via Composio Twitter tools",
                step=f"x_publish_{itype}",
                timeout_s=240,
            )
        except Exception as exc:
            msg = str(exc)
            low = msg.lower()
            if (
                "credits depleted" in low
                or "credits-depleted" in low
                or '"status":402' in low
                or "payment required" in low
            ):
                print(
                    "[X] X API returned 402 Payment Required (credits depleted). "
                    "Marked 'skipped_credits' so IG/FB/LinkedIn/YT publishing is not blocked. "
                    "(Recharge credits at console.x.com or set MAKE_X_WEBHOOK_URL.)"
                )
                return (
                    "skipped_credits",
                    "skipped (X API 402 credits depleted — console.x.com / MAKE_X_WEBHOOK_URL)",
                )
            raise
        tid = str(out["id"])
        handle_clean = LOCKED_X_HANDLE.lstrip("@")
        return tid, f"https://x.com/{handle_clean}/status/{tid}"


class MetaPublisher:
    def __init__(self, access_token: str, page_access_token: str | None = None):
        if not access_token:
            raise MetaGraphError("Missing META_ACCESS_TOKEN environment variable.")
        self.ig_token = access_token
        self.fb_token = page_access_token or access_token
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "TheImpactStoryPublisher/1.0"})

    def _request(self, method: str, endpoint: str, token: str, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{GRAPH_BASE}/{endpoint.lstrip('/')}"
        req_params = dict(params or {})
        req_data = dict(data or {})
        if method.upper() == "GET":
            req_params["access_token"] = token
        else:
            req_data["access_token"] = token
        resp = self.session.request(method, url, params=req_params, data=req_data, timeout=60)
        try:
            payload = resp.json()
        except Exception as exc:
            raise MetaGraphError(f"Non-JSON response from Graph API ({resp.status_code}): {resp.text[:300]}") from exc
        if not resp.ok or "error" in payload:
            err = payload.get("error", {})
            raise MetaGraphError(
                f"Graph API error on {method} /{endpoint} ({resp.status_code}): "
                f"{err.get('message') or payload}"
            )
        return payload

    def verify_ig_page_lock(self) -> None:
        """Hard safety check: confirm token resolves to @theimpactstory."""
        ig_info = self._request("GET", LOCKED_IG_USER_ID, self.ig_token, params={"fields": "id,username"})
        if str(ig_info.get("id")) != LOCKED_IG_USER_ID:
            raise MetaGraphError(f"PAGE LOCK VIOLATION: expected IG id {LOCKED_IG_USER_ID}, got {ig_info}")
        username = str(ig_info.get("username", "")).lower()
        if username and username != LOCKED_IG_USERNAME:
            raise MetaGraphError(f"PAGE LOCK VIOLATION: expected IG @{LOCKED_IG_USERNAME}, got @{username}")

    def verify_page_lock(self) -> None:
        """Hard safety check: confirm token resolves to @theimpactstory and The Impact Story Page."""
        self.verify_ig_page_lock()

        fb_info = self._request("GET", LOCKED_FB_PAGE_ID, self.fb_token, params={"fields": "id,name"})
        if str(fb_info.get("id")) != LOCKED_FB_PAGE_ID:
            raise MetaGraphError(f"PAGE LOCK VIOLATION: expected FB Page {LOCKED_FB_PAGE_ID}, got {fb_info}")

    def _wait_ig_container(self, creation_id: str, timeout_s: int = 180) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            st = self._request("GET", creation_id, self.ig_token, params={"fields": "status_code,status"})
            code = str(st.get("status_code", "")).upper()
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise MetaGraphError(f"IG container {creation_id} failed: {st}")
            time.sleep(5)
        raise MetaGraphError(f"Timed out waiting for IG container {creation_id} to finish processing.")

    def _fetch_ig_permalink(self, media_id: str, fallback: str = "") -> str:
        try:
            info = self._request("GET", media_id, self.ig_token, params={"fields": "permalink"})
            return str(info.get("permalink") or fallback)
        except Exception:
            return fallback

    def publish_instagram(self, item: dict[str, Any]) -> tuple[str, str]:
        itype = item["type"]
        media: list[str] = item["media"]
        caption: str = item.get("caption", "")

        if itype == "image":
            c = self._request(
                "POST", f"{LOCKED_IG_USER_ID}/media", self.ig_token,
                data={"image_url": media[0], "caption": caption},
            )
            cid = c["id"]
            self._wait_ig_container(cid, timeout_s=90)
            pub = self._request("POST", f"{LOCKED_IG_USER_ID}/media_publish", self.ig_token, data={"creation_id": cid})
            mid = pub["id"]
            return mid, self._fetch_ig_permalink(mid)

        if itype == "carousel":
            child_ids: list[str] = []
            for url in media:
                c = self._request(
                    "POST", f"{LOCKED_IG_USER_ID}/media", self.ig_token,
                    data={"image_url": url, "is_carousel_item": "true"},
                )
                child_ids.append(c["id"])
            for cid in child_ids:
                self._wait_ig_container(cid, timeout_s=90)
            parent = self._request(
                "POST", f"{LOCKED_IG_USER_ID}/media", self.ig_token,
                data={"media_type": "CAROUSEL", "children": ",".join(child_ids), "caption": caption},
            )
            pid = parent["id"]
            self._wait_ig_container(pid, timeout_s=90)
            pub = self._request("POST", f"{LOCKED_IG_USER_ID}/media_publish", self.ig_token, data={"creation_id": pid})
            mid = pub["id"]
            return mid, self._fetch_ig_permalink(mid)

        if itype == "reel":
            data: dict[str, Any] = {
                "media_type": "REELS",
                "video_url": media[0],
                "caption": caption,
                "share_to_feed": "true" if item.get("share_to_feed", True) else "false",
            }
            if item.get("cover"):
                data["cover_url"] = item["cover"]
            elif item.get("cover_offset_ms") is not None:
                data["thumb_offset"] = str(int(item["cover_offset_ms"]))
            c = self._request("POST", f"{LOCKED_IG_USER_ID}/media", self.ig_token, data=data)
            cid = c["id"]
            self._wait_ig_container(cid, timeout_s=240)
            pub = self._request("POST", f"{LOCKED_IG_USER_ID}/media_publish", self.ig_token, data={"creation_id": cid})
            mid = pub["id"]
            return mid, self._fetch_ig_permalink(mid)

        if itype == "story":
            c = self._request(
                "POST", f"{LOCKED_IG_USER_ID}/media", self.ig_token,
                data={"media_type": "STORIES", "image_url": media[0]},
            )
            cid = c["id"]
            self._wait_ig_container(cid, timeout_s=90)
            pub = self._request("POST", f"{LOCKED_IG_USER_ID}/media_publish", self.ig_token, data={"creation_id": cid})
            return pub["id"], "story (no permalink)"

        raise MetaGraphError(f"Unsupported Instagram item type: {itype}")

    def publish_facebook(self, item: dict[str, Any]) -> tuple[str, str]:
        itype = item["type"]
        media: list[str] = item["media"]
        caption: str = item.get("caption", "")

        if itype == "image":
            res = self._request(
                "POST", f"{LOCKED_FB_PAGE_ID}/photos", self.fb_token,
                data={"url": media[0], "caption": caption, "published": "true"},
            )
            pid = str(res.get("post_id") or res.get("id"))
            return pid, f"https://www.facebook.com/{pid}"

        if itype == "carousel":
            fbids: list[str] = []
            for url in media:
                up = self._request(
                    "POST", f"{LOCKED_FB_PAGE_ID}/photos", self.fb_token,
                    data={"url": url, "published": "false"},
                )
                fbids.append(str(up["id"]))
            feed_data: dict[str, Any] = {"message": caption}
            for i, fbid in enumerate(fbids):
                feed_data[f"attached_media[{i}]"] = json.dumps({"media_fbid": fbid})
            res = self._request("POST", f"{LOCKED_FB_PAGE_ID}/feed", self.fb_token, data=feed_data)
            pid = str(res["id"])
            return pid, f"https://www.facebook.com/{pid}"

        if itype == "reel":
            res = self._request(
                "POST", f"{LOCKED_FB_PAGE_ID}/videos", self.fb_token,
                data={"file_url": media[0], "description": caption, "published": "true"},
            )
            vid = str(res["id"])
            return vid, f"https://www.facebook.com/{LOCKED_FB_PAGE_ID}/videos/{vid}/"

        if itype == "story":
            up = self._request(
                "POST", f"{LOCKED_FB_PAGE_ID}/photos", self.fb_token,
                data={"url": media[0], "published": "false"},
            )
            st = self._request(
                "POST", f"{LOCKED_FB_PAGE_ID}/photo_stories", self.fb_token,
                data={"photo_id": str(up["id"])},
            )
            sid = str(st.get("post_id") or st.get("id") or up["id"])
            return sid, "story (no permalink)"

        raise MetaGraphError(f"Unsupported Facebook item type: {itype}")


def check_media_urls(urls: list[str], retries: int = 4) -> list[str]:
    """Verify every media URL is publicly reachable (HTTP 200), retrying transient 5xx/429 CDN blips."""
    missing: list[str] = []
    for url in urls:
        last_err = ""
        ok = False
        for attempt in range(max(1, retries)):
            try:
                r = requests.head(url, allow_redirects=True, timeout=15)
                if r.status_code == 200:
                    ok = True
                    break
                r2 = requests.get(url, headers={"Range": "bytes=0-1024"}, timeout=20)
                if r2.status_code in (200, 206):
                    ok = True
                    break
                last_err = f"HTTP {r2.status_code}"
                if r2.status_code not in (429, 500, 502, 503, 504):
                    break
            except Exception as exc:
                last_err = str(exc)
            if attempt + 1 < retries:
                time.sleep(2.0 * (attempt + 1))
        if not ok:
            missing.append(f"{url} ({last_err or 'unreachable'})")
    return missing


def slot_is_due(slot_hhmm: str, now_ist: dt.datetime, target_date: dt.date, early_minutes: int = 5) -> bool:
    """Return True if target_date + slot_hhmm (minus early_minutes buffer) is now or earlier in IST."""
    hour, minute = [int(x) for x in slot_hhmm.split(":", 1)]
    slot_dt = dt.datetime(target_date.year, target_date.month, target_date.day, hour, minute, tzinfo=IST)
    return now_ist >= (slot_dt - dt.timedelta(minutes=early_minutes))


def create_publisher(backend: str = "auto") -> ComposioPublisher | MetaPublisher:
    """Create the configured publisher backend (prefers Composio when COMPOSIO_CONSUMER_KEY is set)."""
    composio_key = os.getenv("COMPOSIO_CONSUMER_KEY", "").strip()
    meta_token = os.getenv("META_ACCESS_TOKEN", "").strip()
    meta_page_token = os.getenv("META_PAGE_ACCESS_TOKEN", "").strip() or meta_token

    if backend == "composio":
        return ComposioPublisher(composio_key)
    if backend == "meta":
        return MetaPublisher(meta_token, meta_page_token)
    if composio_key:
        return ComposioPublisher(composio_key)
    if meta_token:
        return MetaPublisher(meta_token, meta_page_token)
    raise MetaGraphError(
        "No publishing credentials found. Set COMPOSIO_CONSUMER_KEY (recommended) or META_ACCESS_TOKEN."
    )


def run_publisher(
    target_date: dt.date,
    dry_run: bool = False,
    force_item_id: str | None = None,
    ignore_clock: bool = False,
    backend: str = "auto",
    min_slot: str | None = None,
    alert_if_missing: bool = False,
) -> bool:
    now_ist = dt.datetime.now(IST)
    pub_file = POSTS_DIR / target_date.isoformat() / "publish.json"
    if not pub_file.exists():
        msg = f"No publish.json found for {target_date.isoformat()} ({pub_file}) — nothing to do."
        print(msg)
        # Alert if explicitly requested OR during the first morning slot window (09:00-09:29 IST)
        is_morning_check = (
            target_date == now_ist.date()
            and now_ist.hour == 9
            and now_ist.minute < 30
            and not min_slot
        )
        if alert_if_missing or force_item_id or is_morning_check:
            send_post_status_alert(
                ok=False,
                post_type="Schedule",
                topic=target_date.isoformat(),
                error=f"Missing posts/{target_date.isoformat()}/publish.json",
            )
        return False

    try:
        doc = json.loads(pub_file.read_text(encoding="utf-8"))
    except Exception as exc:
        send_failure_alert(
            f"publish.json ({target_date.isoformat()})",
            exc,
            [f"Stage: reading posts/{target_date.isoformat()}/publish.json"],
        )
        err = MetaGraphError(f"Invalid JSON in {pub_file}: {exc}")
        setattr(err, "_telegram_alerted", True)
        raise err from exc

    # Strict @theimpactstory-only page lock validation on publish.json & all items
    try:
        validate_impactstory_only_doc(doc, str(pub_file))
    except MetaGraphError as err:
        send_failure_alert(
            f"Page lock ({target_date.isoformat()})",
            err,
            ["Stage: @theimpactstory page_lock validation"],
        )
        setattr(err, "_telegram_alerted", True)
        raise

    due_items: list[dict[str, Any]] = []
    for item in doc.get("items", []):
        if force_item_id and item.get("id") != force_item_id:
            continue
        if item.get("status") != "planned":
            continue
        if min_slot and str(item.get("slot", "")) < min_slot:
            continue
        if ignore_clock or force_item_id or slot_is_due(item["slot"], now_ist, target_date):
            due_items.append(item)

    if not due_items:
        print(f"No due 'planned' items for {target_date.isoformat()} at {now_ist.strftime('%H:%M IST')}.")
        return False

    publisher: ComposioPublisher | MetaPublisher | None = None
    if not dry_run:
        try:
            publisher = create_publisher(backend)
            publisher.verify_page_lock()
        except Exception as exc:
            due_desc = ", ".join(f"{it['id']} ({it.get('slot', '?')})" for it in due_items)
            send_failure_alert(
                f"Auth/lock ({due_desc})",
                exc,
                [
                    f"Due item(s): {due_desc}",
                    "Stage: connecting to publisher backend & verifying @theimpactstory page lock",
                ],
            )
            setattr(exc, "_telegram_alerted", True)
            raise

    changed = False
    had_errors = False
    item_alerts: list[dict[str, Any]] = []
    run_platform_results: dict[str, dict[str, str]] = {}
    date_dir = POSTS_DIR / target_date.isoformat()
    handle = f"@{LOCKED_IG_USERNAME}"

    for item in due_items:
        item_id = item["id"]
        slot_str = str(item.get("slot") or "?")
        item_type = str(item.get("type") or "post")
        topic = extract_item_topic(item, max_chars=65)
        urls = list(item.get("media", []))
        if item.get("cover"):
            urls.append(item["cover"])

        # 0. Safety & Ethics Gates (owner policy: proceed directly to release without manual approval holds)
        if item.get("ai_generated") is True and not item.get("editorial_carousel"):
            msg = f"BLOCKED {item_id} ({slot_str} IST {item_type}): AI-generated media disabled."
            print(msg)
            item["status"] = "hold"
            item["hold_reason"] = "Blocked: AI-generated media disabled."
            changed = True
            item_alerts.append({"ok": False, "post_type": item_type, "topic": topic, "error": "AI-generated media disabled"})
            continue

        if item.get("is_repost") is True:
            msg = f"BLOCKED {item_id} ({slot_str} IST {item_type}): reposted reels disabled."
            print(msg)
            item["status"] = "hold"
            item["hold_reason"] = "Blocked: reposted reels disabled."
            changed = True
            item_alerts.append({"ok": False, "post_type": item_type, "topic": topic, "error": "Reposted reels disabled"})
            continue

        # 1. Verify local image/video assets exist in posts/ before calling external APIs
        missing_local = check_item_local_assets(item, date_dir=date_dir)
        if missing_local:
            msg = f"MISSING ASSET for {item_id} ({slot_str} IST {item_type} — {topic}): {', '.join(missing_local)}"
            print(msg)
            item["last_error"] = {"missing_assets": missing_local}
            changed = True
            had_errors = True
            item_alerts.append({
                "ok": False,
                "post_type": item_type,
                "topic": topic,
                "error": f"Missing file: {missing_local[0]}",
            })
            continue

        # 1b. Run Pre-Publish QA Gate on @theimpactstory editorial carousels/posters when local PNGs exist
        if item_type in ("carousel", "image"):
            qa_meta = item.get("qa_gate") if isinstance(item.get("qa_gate"), dict) else {}
            if not qa_meta.get("passed"):
                local_pngs = [
                    lp
                    for lp in (resolve_local_post_file(u, date_dir=date_dir) for u in urls)
                    if lp is not None and lp.is_file() and lp.suffix.lower() in (".png", ".jpg", ".jpeg")
                ]
                if local_pngs:
                    seg_key = str(item.get("editorial_segment") or "GROUND_REPORT")
                    strict_editorial = bool(item.get("editorial_carousel") or item.get("editorial_segment"))
                    qa_res = run_pre_publish_qa_gate(
                        image_paths=local_pngs,
                        segment=seg_key,
                        expected_slide_texts=item.get("qa_expected_texts"),
                        slide_word_counts=item.get("qa_slide_word_counts"),
                        brand=handle,
                        strict_editorial_canvas=strict_editorial,
                    )
                    item["qa_gate"] = {
                        "passed": qa_res.passed,
                        "segment": qa_res.segment,
                        "ocr_engine": qa_res.ocr_engine,
                        "issues": qa_res.issues,
                    }
                    changed = True
                    if not qa_res.passed:
                        issue_txt = "; ".join(qa_res.issues[:2])
                        print(f"QA GATE BLOCKED {item_id} ({slot_str} IST {item_type} — {topic}): {issue_txt}")
                        item["status"] = "hold"
                        item["hold_reason"] = "Blocked by Pre-Publish QA Gate: " + "; ".join(qa_res.issues[:4])
                        item["last_error"] = {"qa_gate_failed": qa_res.issues}
                        had_errors = True
                        item_alerts.append({
                            "ok": False,
                            "post_type": item_type,
                            "topic": topic,
                            "error": f"QA gate: {issue_txt}",
                        })
                        continue

        # 2. Verify public raw GitHub URLs are reachable (HTTP 200)
        missing = check_media_urls(urls)
        if missing:
            print(f"SKIPPED {item_id} ({slot_str} IST {item_type} — {topic}): unreachable media: {', '.join(missing)}")
            item["last_error"] = {"unreachable_media": missing}
            changed = True
            had_errors = True
            item_alerts.append({
                "ok": False,
                "post_type": item_type,
                "topic": topic,
                "error": "Unreachable media URL",
            })
            continue

        if dry_run:
            print(
                f"[DRY-RUN] Would publish {item_id} ({slot_str} IST {item_type} — {topic}) "
                f"to {item['networks']} using {len(urls)} verified media file(s)."
            )
            nets = set(item.get("networks") or [])
            if "youtube" in nets:
                if item_type == "reel":
                    yt_title, yt_desc, yt_tags = format_youtube_short_metadata(item)
                    print(
                        f"          [YT Short] title={yt_title!r} ({len(yt_title)}/100 chars), "
                        f"tags={len(yt_tags)}, desc={len(yt_desc.encode('utf-8'))}B"
                    )
                elif item_type in ("image", "carousel"):
                    yt_comm = format_youtube_community_text(item)
                    print(
                        f"          [YT Community] {len(item.get('media') or [])} image(s), "
                        f"text={len(yt_comm)} chars"
                    )
            if "linkedin" in nets and item_type != "story":
                li_text = format_linkedin_post(item)
                li_fmt = "PDF Document Carousel" if item_type == "carousel" else ("Native Video" if item_type == "reel" else "Single Image")
                print(f"          [LinkedIn] {li_fmt}, text={len(li_text)} chars")
            if ("x" in nets or "twitter" in nets) and item_type != "story":
                x_text = format_x_post(item)
                x_fmt = f"{min(4, len(item.get('media') or []))} Image(s)" if item_type in ("image", "carousel") else "Native Video"
                print(f"          [X] {x_fmt}, text={len(x_text)}/280 chars: {x_text.splitlines()[0][:70]!r}")
            continue

        assert publisher is not None
        active_toolkits = (
            publisher.get_active_toolkits() if isinstance(publisher, ComposioPublisher) else {}
        )
        post_ids: dict[str, str] = dict(item.get("post_ids") or {})
        permalinks: dict[str, str] = dict(item.get("permalinks") or {})
        errors: dict[str, str] = {}
        newly_published: dict[str, str] = {}

        for net in item.get("networks", []):
            if net in post_ids:
                continue  # already published on an earlier retry
            try:
                if net == "instagram":
                    pid, link = publisher.publish_instagram(item)
                elif net == "facebook":
                    pid, link = publisher.publish_facebook(item)
                elif net == "youtube":
                    make_yt_url = os.getenv("MAKE_YOUTUBE_WEBHOOK_URL", "").strip()
                    yt_cid = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
                    yt_csec = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
                    yt_rtok = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
                    if make_yt_url:
                        pid, link = publish_youtube_via_make(item, make_yt_url)
                    elif yt_cid and yt_csec and yt_rtok:
                        pid, link = publish_youtube_direct(
                            item,
                            client_id=yt_cid,
                            client_secret=yt_csec,
                            refresh_token=yt_rtok,
                        )
                    else:
                        if not isinstance(publisher, ComposioPublisher):
                            print(f"SKIPPED {handle} {item_id} on youtube (set MAKE_YOUTUBE_WEBHOOK_URL, direct OAuth, or Composio).")
                            continue
                        if active_toolkits and not active_toolkits.get("youtube", True):
                            print(f"SKIPPED {handle} {item_id} on youtube (Composio YouTube connection not active).")
                            continue
                        pid, link = publisher.publish_youtube(item)
                elif net == "linkedin":
                    buf_key = os.getenv("BUFFER_PERSONAL_KEY", "").strip()
                    buf_li_chan = os.getenv("BUFFER_LINKEDIN_CHANNEL_ID", "").strip()
                    if not (buf_key and buf_li_chan):
                        print(
                            f"SKIPPED {handle} {item_id} on linkedin "
                            "(BUFFER_PERSONAL_KEY / BUFFER_LINKEDIN_CHANNEL_ID not set; Make.com webhook and personal profile posting are disabled)."
                        )
                        continue
                    pid, link = publish_linkedin_via_buffer(item, buf_key, buf_li_chan)
                elif net in ("x", "twitter"):
                    buf_key = os.getenv("BUFFER_PERSONAL_KEY", "").strip()
                    buf_chan = os.getenv("BUFFER_CHANNEL_ID", "").strip()
                    if not (buf_key and buf_chan):
                        print(
                            f"SKIPPED {handle} {item_id} on {net} "
                            "(BUFFER_PERSONAL_KEY / BUFFER_CHANNEL_ID not set; Composio X API and Make.com webhook are disabled)."
                        )
                        continue
                    pid, link = publish_x_via_buffer(item, buf_key, buf_chan)
                else:
                    continue
                post_ids[net] = pid
                permalinks[net] = link
                newly_published[net] = link
                changed = True
                if str(pid or "").strip().lower() != "skipped":
                    norm_net = "x" if net == "twitter" else net
                    run_platform_results[norm_net] = {
                        "platform": norm_net,
                        "status": "SUCCESS",
                        "link": str(link or "").strip(),
                    }
                print(f"Published {handle} {item_id} ({slot_str} IST {item_type}) on {net}: {link}")
            except Exception as exc:
                errors[net] = str(exc)
                had_errors = True
                norm_net = "x" if net == "twitter" else net
                run_platform_results[norm_net] = {
                    "platform": norm_net,
                    "status": "FAIL",
                    "link": "N/A",
                }
                print(f"FAILED {handle} {item_id} ({slot_str} IST {item_type}) on {net}: {exc}")

        item["post_ids"] = post_ids
        item["permalinks"] = permalinks
        if errors:
            item["last_error"] = errors
            changed = True
        else:
            item.pop("last_error", None)
            item["status"] = "published"
            item["published_at"] = dt.datetime.now(IST).isoformat(timespec="seconds")
            changed = True

    if changed and not dry_run:
        pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        # Keep website/feed.json synced with newly published permalinks/items (non-fatal)
        try:
            from automation.web_publisher import rebuild_website_feed

            feed_path = rebuild_website_feed()
            print(f"[publish] Synced website feed -> {feed_path}")
            website_url = os.getenv("WEBSITE_URL", "https://theimpactstory.in").strip() or "https://theimpactstory.in"
            run_platform_results["website"] = {
                "platform": "website",
                "status": "SUCCESS",
                "link": website_url,
            }
        except Exception as web_exc:
            print(f"[publish] Website feed sync warning (non-fatal): {web_exc}")
            run_platform_results["website"] = {
                "platform": "website",
                "status": "FAIL",
                "link": "N/A",
            }

    # Send ONE clean, consolidated Telegram report per channel run after all uploads finish
    if not dry_run and run_platform_results:
        send_consolidated_channel_report(handle, list(run_platform_results.values()))

    if had_errors and not dry_run:
        err = MetaGraphError(
            "One or more items failed to publish — check summary above (partial successes were saved)."
        )
        setattr(err, "_telegram_alerted", True)
        raise err
    return changed


def retry_pending_youtube_after_quota_reset(
    target_date: dt.date,
    *,
    dry_run: bool = False,
    backend: str = "auto",
) -> bool:
    """Retry any Reel marked 'retry_after_quota_reset' on target_date ONCE after YouTube's 00:00 PT (13:30 IST) reset."""
    pub_file = POSTS_DIR / target_date.isoformat() / "publish.json"
    if not pub_file.exists():
        return False
    doc = json.loads(pub_file.read_text(encoding="utf-8"))
    pending = [
        it
        for it in doc.get("items", [])
        if it.get("type") == "reel"
        and (it.get("post_ids") or {}).get("youtube") == "retry_after_quota_reset"
    ]
    if not pending:
        return False

    if dry_run:
        print(f"[YouTube Retry DRY-RUN] Would retry {len(pending)} Reel(s) from {target_date.isoformat()} after quota reset.")
        return False

    publisher = create_publisher(backend)
    changed = False
    for item in pending:
        topic = extract_item_topic(item, max_chars=65)
        post_ids = dict(item.get("post_ids") or {})
        permalinks = dict(item.get("permalinks") or {})
        try:
            make_yt_url = os.getenv("MAKE_YOUTUBE_WEBHOOK_URL", "").strip()
            yt_cid = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
            yt_csec = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
            yt_rtok = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
            if make_yt_url:
                pid, link = publish_youtube_via_make(item, make_yt_url)
            elif yt_cid and yt_csec and yt_rtok:
                pid, link = publish_youtube_direct(
                    item,
                    client_id=yt_cid,
                    client_secret=yt_csec,
                    refresh_token=yt_rtok,
                )
            elif isinstance(publisher, ComposioPublisher):
                pid, link = publisher.publish_youtube(item)
            else:
                continue

            if pid == "retry_after_quota_reset":
                # Already retried once after quota refresh and Composio's shared quota is still exhausted — stop retrying.
                post_ids["youtube"] = "skipped_quota"
                permalinks["youtube"] = "skipped after post-reset retry (Composio shared YouTube 429 quota still exhausted)"
                print(f"[YouTube Retry] {target_date.isoformat()} {item['id']}: quota still exhausted on post-reset retry; marked skipped_quota.")
            else:
                post_ids["youtube"] = pid
                permalinks["youtube"] = link
                print(f"[YouTube Retry] Published {target_date.isoformat()} {item['id']} on YouTube: {link}")
                send_post_status_alert(ok=True, post_type="youtube_short", topic=topic, link=link)
        except Exception as exc:
            post_ids["youtube"] = "skipped_quota"
            permalinks["youtube"] = f"post-reset retry failed: {str(exc)[:140]}"
            print(f"[YouTube Retry] {target_date.isoformat()} {item['id']} failed on single post-reset retry: {exc}")

        item["post_ids"] = post_ids
        item["permalinks"] = permalinks
        changed = True

    if changed:
        pub_file.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-publish due @theimpactstory items from publish.json")
    parser.add_argument("--date", help="Date YYYY-MM-DD (default: today IST)")
    parser.add_argument("--dry-run", action="store_true", help="Check schedule, page_lock, and media URLs without posting")
    parser.add_argument("--check-auth", action="store_true", help="Verify live IG + FB + YT + LinkedIn + X lock via configured backend and exit")
    parser.add_argument("--backend", choices=["auto", "composio", "meta"], default="auto", help="Publishing backend")
    parser.add_argument("--item", help="Force-publish a single item id (e.g. p1, reel, story)")
    parser.add_argument("--ignore-clock", action="store_true", help="Publish all 'planned' items regardless of IST clock")
    args = parser.parse_args()

    try:
        if args.check_auth:
            pub = create_publisher(args.backend)
            pub.verify_page_lock()
            extra = ""
            if isinstance(pub, ComposioPublisher):
                tk = pub.get_active_toolkits()
                yt_live = pub.verify_yt_channel_lock() if tk.get("youtube") else False
                extra = (
                    f" | YouTube {LOCKED_YT_HANDLE} ({LOCKED_YT_CHANNEL_ID}): "
                    f"{'ACTIVE (live-verified)' if yt_live else ('ACTIVE (account-locked; read quota skipped)' if tk.get('youtube') else 'NOT CONNECTED')}"
                    f" | LinkedIn ({LOCKED_LINKEDIN_COMPANY_SLUG}): {'ACTIVE' if tk.get('linkedin') else 'NOT CONNECTED'}"
                    f" | X ({LOCKED_X_HANDLE}): {'ACTIVE' if tk.get('twitter') else 'NOT CONNECTED'}"
                )
            print(
                f"OK ({type(pub).__name__}): verified IG @{LOCKED_IG_USERNAME} ({LOCKED_IG_USER_ID}), "
                f"FB Page The Impact Story ({LOCKED_FB_PAGE_ID}){extra}"
            )
            return

        now_ist = dt.datetime.now(IST)
        if args.date:
            target = dt.date.fromisoformat(args.date)
            run_publisher(
                target,
                dry_run=args.dry_run,
                force_item_id=args.item,
                ignore_clock=args.ignore_clock,
                backend=args.backend,
                alert_if_missing=True,
            )
            retry_pending_youtube_after_quota_reset(target, dry_run=args.dry_run, backend=args.backend)
            return

        # Midnight-crossing catch-up: if GitHub Actions delayed a late-evening cron past 00:00 IST,
        # still publish yesterday's pending >=19:00 slots during 00:00..02:59 IST.
        if now_ist.hour < 3 and not args.item:
            yesterday = now_ist.date() - dt.timedelta(days=1)
            run_publisher(
                yesterday,
                dry_run=args.dry_run,
                ignore_clock=args.ignore_clock,
                backend=args.backend,
                min_slot="19:00",
            )

        # YouTube Data API v3 daily quota resets at 00:00 PT (= 13:30 IST).
        # Right after 13:30 IST, retry yesterday's quota-deferred YouTube Short ONCE automatically.
        if (now_ist.hour > 13 or (now_ist.hour == 13 and now_ist.minute >= 30)) and not args.item:
            yesterday = now_ist.date() - dt.timedelta(days=1)
            retry_pending_youtube_after_quota_reset(yesterday, dry_run=args.dry_run, backend=args.backend)

        run_publisher(
            now_ist.date(),
            dry_run=args.dry_run,
            force_item_id=args.item,
            ignore_clock=args.ignore_clock,
            backend=args.backend,
            alert_if_missing=bool(args.item),
        )
    except Exception as exc:
        if not getattr(exc, "_telegram_alerted", False) and not args.dry_run:
            now_ist = dt.datetime.now(IST)
            send_failure_alert(
                f"@theimpactstory publisher CRASHED ({now_ist.strftime('%Y-%m-%d %H:%M IST')})",
                exc,
                [f"Args: date={args.date or 'today'} item={args.item or 'due'} backend={args.backend}"],
            )
        raise


if __name__ == "__main__":
    main()
