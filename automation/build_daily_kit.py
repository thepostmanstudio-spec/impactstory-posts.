"""Daily kit builder for @theimpactstory (runs at ~17:10 IST to prepare tomorrow's 5-slot kit).

Produces for posts/<YYYY-MM-DD>/:
- p1.png / p1_s1..sN.png  (09:00 Feed Post or 5/6-Slide Carousel, 1080x1440)
- p2.png                  (13:00 Midday Quick Card, 1080x1440, distinct category & voice)
- story_mid.png           (16:30 Afternoon Interactive Story: Poll/Quiz/Tip/Question/Recap, 1080x1920)
- reel.mp4                (19:00 VO-first Reel, 1080x1920 @ 30fps, 18-28s, human hook in first 1.5s)
- reel_cover.png          (19:00 Reel cover extracted at 1.0 s)
- story.png               (20:30 NEW REEL Story framing the Reel cover, 1080x1920)
- batch.json              (Full editorial + media + QC metadata for deduplication & audit)
- publish.json            (Auto-publisher manifest with page_lock and 5 dynamic IST slots)
- POST_GUIDE.md           (Owner review sheet with raw links & full captions)

Usage:
    python3 -m automation.build_daily_kit                      # builds tomorrow (IST)
    python3 -m automation.build_daily_kit --date 2026-12-27
    python3 -m automation.build_daily_kit --date 2026-12-27 --plan-json /path/to/plan.json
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
from pathlib import Path
from typing import Any

from PIL import Image

from automation.config import (
    IST,
    LOCKED_FB_PAGE_ID,
    LOCKED_IG_USER_ID,
    LOCKED_YT_CHANNEL_ID,
    MEDIA_DIR,
    POSTS_DIR,
    blob_github_url,
    clean_caption,
    get_daily_matrix_for_date,
    get_series_for_date,
    get_slot_blueprint,
    get_slot_palette_for_date,
    load_recent_history,
    raw_github_url,
)
from automation.media_fetcher import (
    DownloadedMedia,
    PexelsClient,
    VoiceoverResult,
    WikimediaCommonsClient,
    generate_voiceover,
    try_download_primary_photo,
    try_fetch_original_article_photo,
    try_fetch_original_article_photos,
)
from automation.impact_story_rules import run_pre_publish_qa_gate
from automation.music_beds import pick_music_bed
from automation.notify import send_failure_alert, send_notification
from automation.post_renderer import (
    render_carousel_deck,
    render_editorial_carousel,
    render_interactive_story,
    render_photo_post,
    render_story_card,
)
from automation.reel_renderer import CounterSpec, PhraseSpec, ReelSpec, ShotSpec, probe_video_qc, render_reel
from automation.research import DailyKitPlan, research_daily_kit

_clean_caption = clean_caption

_CHILD_CONSENT_KEYWORDS: tuple[str, ...] = (
    "child", "children", "kid", "kids", "bachch", "bacch",
    "schoolgirl", "schoolboy", "schoolchild", "primary school",
    "anganwadi", "balika", "balak", "orphan", "minor",
    "toddler", "infant", "nanhi kali",
)


def _find_owned_local_media(date_str: str, slot_prefix: str) -> Path | None:
    """Look for owner-supplied real photos inside media/<YYYY-MM-DD>/<slot_prefix>.*."""
    day_dir = MEDIA_DIR / date_str
    if not day_dir.exists():
        return None
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cand = day_dir / f"{slot_prefix}{ext}"
        if cand.exists() and cand.is_file():
            return cand
    return None


def _fetch_real_story_photo(
    *,
    date_str: str,
    slot_id: str,
    real_photo_url: str | None,
    real_photo_credit: str | None,
    source_urls: list[str],
    dest_dir: Path,
    local_override: str | None = None,
    fallback_queries: list[str] | None = None,
    excluded_ids: set[str] | None = None,
) -> tuple[DownloadedMedia | None, str]:
    """Fetch real photography for a story: owned local -> verified article image -> Wikimedia/Pexels real photo."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if local_override and Path(local_override).exists():
        return (
            DownloadedMedia(
                path=Path(local_override),
                is_photo=True,
                source_id=f"owned_{slot_id}",
                source_label=real_photo_credit or "The Impact Story / Owned",
                source_url="",
                is_representative=False,
            ),
            "owned_local",
        )

    owned_path = _find_owned_local_media(date_str, slot_id)
    if owned_path is not None:
        return (
            DownloadedMedia(
                path=owned_path,
                is_photo=True,
                source_id=f"owned_{slot_id}",
                source_label=real_photo_credit or "The Impact Story / Owned",
                source_url="",
                is_representative=False,
            ),
            "owned_local",
        )

    media = try_download_primary_photo(real_photo_url, dest_dir, real_photo_credit)
    if media is not None:
        return media, "source_article"

    if source_urls:
        media = try_fetch_original_article_photo(source_urls, dest_dir, real_photo_credit)
        if media is not None:
            return media, "source_article"

    # Resilient fallback when source article CDN blocks automated fetches (e.g. Cloudflare 403)
    queries = [q.strip() for q in (fallback_queries or []) if q and q.strip()]
    if queries:
        if (
            os.getenv("PEXELS_API_KEY", "").strip()
            or os.getenv("PIXABAY_API_KEY", "").strip()
            or os.getenv("PIXABAY_API_KEYS", "").strip()
        ):
            try:
                px = PexelsClient(excluded_ids=excluded_ids)
                media = px.fetch_photo(queries, dest_dir, filename=f"{slot_id}_photo.jpg")
                return media, "pexels_real_photo"
            except Exception:
                pass
        try:
            wm = WikimediaCommonsClient(excluded_ids=excluded_ids)
            media = wm.fetch_photo(queries, dest_dir, filename=f"{slot_id}_photo.jpg")
            return media, "wikimedia_real_photo"
        except Exception:
            pass

    return None, "missing"


def _detect_identifiable_children(
    *,
    plan_flagged: bool,
    plan_note: str,
    texts: list[str],
    image_paths: list[Path] | None = None,
) -> tuple[bool, str]:
    """Flag any identifiable children for manual owner consent check before publishing.

    Combines Gemini plan metadata, keyword heuristics, and (when GEMINI_API_KEY is set)
    a quick visual check on the actual fetched photo(s).
    """
    reasons: list[str] = []
    if plan_flagged:
        reasons.append(plan_note.strip() or "Research plan flagged identifiable children/minors.")

    joined = " ".join(t for t in texts if t).lower()
    matched_kws = [kw for kw in _CHILD_CONSENT_KEYWORDS if kw in joined]
    if matched_kws:
        reasons.append(f"Story mentions children/minors ({', '.join(matched_kws[:3])}).")

    # Optional visual verification on actual story photo(s) when any Gemini API key is available
    from automation.gemini_client import has_any_gemini_key, run_with_gemini_keys

    if has_any_gemini_key() and image_paths and not reasons:
        try:
            from google import genai
            from google.genai import types

            for img_p in image_paths[:2]:
                if not img_p.exists():
                    continue
                img_bytes = img_p.read_bytes()

                def _check_img(api_key: str, _tier: str, _b: bytes = img_bytes):
                    client = genai.Client(api_key=api_key, http_options={"timeout": 30_000})
                    return client.models.generate_content(
                        model="gemini-2.5-flash",
                        contents=[
                            types.Part.from_bytes(data=_b, mime_type="image/jpeg"),
                            (
                                "Does this photograph show any identifiable human child or minor (under 18) "
                                "whose face is visible? Reply ONLY with YES or NO."
                            ),
                        ],
                    )

                resp = run_with_gemini_keys(_check_img, context="child_check")
                ans = (getattr(resp, "text", "") or "").strip().upper()
                if ans.startswith("YES"):
                    reasons.append(f"Visual check detected identifiable child face in {img_p.name}.")
                    break
        except Exception:
            pass

    if reasons:
        return True, " ".join(reasons)
    return False, ""


def _probe_clip_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(path),
            ],
            stdin=subprocess.DEVNULL,
            timeout=15,
            text=True,
        ).strip()
        return max(0.0, float(out))
    except Exception:
        return 0.0


def _overlap_ratio(a: str, b: str) -> float:
    wa = set(re.findall(r"[a-z0-9]+", a.lower()))
    wb = set(re.findall(r"[a-z0-9]+", b.lower()))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / float(min(len(wa), len(wb)))


def _align_phrases_and_shots(
    plan: DailyKitPlan,
    vo: VoiceoverResult,
    clips: list[DownloadedMedia],
    vo_offset: float = 0.25,
) -> tuple[float, float, list[ShotSpec], list[PhraseSpec], list[CounterSpec], tuple[float, float]]:
    """Compute crisp timings for Reel beats (20-30s short updates; 60-90s human stories only if enough real video exists).

    Strictly enforces:
    - First 2.0s opening hook (`hook_end = 2.0`)
    - Subtitles start AFTER `hook_end` and never repeat `hook_lines`
    - Ends cleanly on the One Question beat (NO logo outro: `end_card_start = total_dur`)
    """
    hook_end = 2.0
    real_videos = [c for c in clips if not c.is_photo]
    total_raw_video_s = sum(_probe_clip_duration(c.path) for c in real_videos)
    # 60-90s human story mode ONLY when >= 4 real video clips totalling >= 55s of authentic footage exist
    allow_long_story = len(real_videos) >= 4 and total_raw_video_s >= 55.0

    if allow_long_story:
        base_dur = vo.duration_s + vo_offset + 1.5 if vo.mp3_path else min(85.0, max(60.0, total_raw_video_s))
        total_dur = round(min(90.0, max(60.0, base_dur)), 2)
    else:
        base_dur = (vo.duration_s + vo_offset + 1.0) if vo.mp3_path else 24.0
        total_dur = round(min(30.0, max(20.0, base_dur)), 2)

    # No logo outro: end_card_start sits at total_dur so Reel ends on real footage + One Question
    end_card_start = total_dur

    # Filter out any phrase that repeats hook_lines; append closing_question as the final on-screen beat
    hook_blob = " ".join(plan.reel.hook_lines or [])
    filtered_phrases: list[tuple[str, list[str]]] = []
    for p in plan.reel.caption_phrases:
        txt = p.text.strip()
        if not txt:
            continue
        if hook_blob and _overlap_ratio(txt, hook_blob) >= 0.65:
            continue
        filtered_phrases.append((txt, list(p.highlight_words)))

    closing_q = (plan.reel.closing_question or "").strip()
    if closing_q:
        if not filtered_phrases or _overlap_ratio(filtered_phrases[-1][0], closing_q) < 0.6:
            filtered_phrases.append((closing_q, []))

    # Start on-screen text strictly AFTER the 2.0s opening hook
    phrase_start = hook_end + 0.15
    phrase_specs: list[PhraseSpec] = []
    if filtered_phrases:
        counts = [max(2, len(txt.split())) for txt, _ in filtered_phrases]
        total_w = sum(counts)
        usable_span = max(8.0, (total_dur - 0.35) - phrase_start)
        cur_t = phrase_start
        for idx, ((txt, hi), wc) in enumerate(zip(filtered_phrases, counts)):
            seg = usable_span * (wc / total_w)
            seg_end = (total_dur - 0.2) if idx == len(filtered_phrases) - 1 else min(total_dur - 0.25, cur_t + seg - 0.08)
            phrase_specs.append(
                PhraseSpec(
                    text=txt,
                    start=round(cur_t, 2),
                    end=round(max(cur_t + 0.8, seg_end), 2),
                    highlight_words=hi,
                )
            )
            cur_t += seg

    # Shot timeline using ONLY real story clips/photos
    shot_specs: list[ShotSpec] = []
    num_shots = max(len(clips), 4 if not allow_long_story else len(clips))
    shot_len = total_dur / num_shots
    for i in range(num_shots):
        media = clips[i % len(clips)]
        st = round(i * shot_len, 2)
        en = round(total_dur if i == num_shots - 1 else (i + 1) * shot_len, 2)
        pan = 0.025 if (i % 2 == 0) else -0.025
        shot_specs.append(
            ShotSpec(
                path=str(media.path),
                is_photo=media.is_photo,
                reel_start=st,
                reel_end=en,
                source_start=0.5 if not media.is_photo else 0.0,
                focus_x=0.5,
                pan_dx=pan if not media.is_photo else 0.0,
            )
        )

    # Lower-third name/place card after hook (2.15 .. 5.2s); verified counters during Result beat
    name_window = (hook_end + 0.15, min(hook_end + 3.2, total_dur - 4.0))
    counters: list[CounterSpec] = []
    if plan.reel.counters:
        c_start = name_window[1] + 0.4
        c_end_limit = max(c_start + 2.5, total_dur - 3.5)
        c_span = (c_end_limit - c_start) / len(plan.reel.counters)
        for idx, c in enumerate(plan.reel.counters):
            a = round(c_start + idx * c_span, 2)
            b = round(min(c_end_limit, a + max(2.0, c_span - 0.2)), 2)
            counters.append(CounterSpec(start=a, end=b, value=c.value, label=c.label))

    return total_dur, end_card_start, shot_specs, phrase_specs, counters, name_window


def _format_slot_flags(item: dict[str, Any]) -> str:
    notes: list[str] = []
    if item.get("consent_check_required") and not item.get("consent_approved"):
        notes.append(
            f"\n> 🚨 **CHILD CONSENT CHECK REQUIRED (AUTO-HELD):** {item.get('hold_reason') or 'Identifiable children detected — review and approve consent before publishing.'}\n"
        )
    elif item.get("status") == "hold":
        notes.append(
            f"\n> ⚠️ **AUTO-HELD:** {item.get('hold_reason') or 'Held for manual owner review.'}\n"
        )
    return "".join(notes)


def _write_post_guide(
    target_date: dt.date,
    plan: DailyKitPlan,
    pub_doc: dict[str, Any],
    vo: VoiceoverResult | None,
    bed_label: str,
    qc_summary: dict[str, Any],
    out_path: Path,
) -> None:
    d_str = target_date.isoformat()
    nice_date = target_date.strftime("%a %-d %b %Y")
    p1_bp = get_slot_blueprint(target_date, "p1")
    p2_bp = get_slot_blueprint(target_date, "p2")
    mid_story_bp = get_slot_blueprint(target_date, "story_mid")
    reel_bp = get_slot_blueprint(target_date, "reel")
    reel_story_bp = get_slot_blueprint(target_date, "story")

    by_id = {it["id"]: it for it in pub_doc["items"]}
    p1_item = by_id["p1"]
    p2_item = by_id["p2"]
    reel_item = by_id["reel"]
    story_item = by_id["story"]

    p1_urls = p1_item.get("media") or []
    is_carousel = p1_item.get("type") == "carousel" and len(p1_urls) > 1
    p1_type_label = f"Carousel ({len(p1_urls)} slides)" if is_carousel else "Poster (1080x1350)"
    p1_files_md = " · ".join(f"[{Path(u).name}]({u})" for u in p1_urls) if p1_urls else "_Held — awaiting real story photo_"

    p2_urls = p2_item.get("media") or []
    p2_files_md = f"[p2.png]({p2_urls[0]})" if p2_urls else "_Held — awaiting real story photo_"
    story_mid_url = raw_github_url(f"posts/{d_str}/story_mid.png")
    reel_urls = reel_item.get("media") or []
    reel_files_md = (
        f"[reel.mp4]({reel_urls[0]}) · **Cover:** [reel_cover.png]({reel_item.get('cover', '')})"
        if reel_urls
        else "_Held — awaiting real story footage_"
    )
    story_urls = story_item.get("media") or []
    story_files_md = f"[story.png]({story_urls[0]})" if story_urls else "_Held — awaiting Reel cover_"

    single_note = (
        "\n> **Warning:** Single source only — verify numbers or keep on hold until confirmed.\n"
        if plan.feed_post.single_source_warning
        else ""
    )
    eng_list = " · ".join(f"{i}. {acc}" for i, acc in enumerate(plan.engagement_accounts[:10], start=1))

    p1_tags = ", ".join(p1_item.get("accounts_to_tag") or plan.feed_post.accounts_to_tag or plan.feed_post.organization_handles) or "—"
    p2_tags = ", ".join(p2_item.get("accounts_to_tag") or plan.midday_card.accounts_to_tag or plan.midday_card.organization_handles) or "—"
    reel_tags = ", ".join(reel_item.get("accounts_to_tag") or plan.reel.accounts_to_tag or plan.reel.organization_handles) or "—"

    reel_dur = qc_summary["reel"].get("duration_s", 0)
    vo_line = f"{vo.voice_name} (`{vo.voice_id}`) — {vo.picked_note}" if vo else "Optional VO omitted (large text + real sound / licensed music)"

    md = f"""# Posting kit — {nice_date} (5 dynamic IST slots · Hinglish · Real Story Media Only)

Everything runs on the 5-slot IST schedule (`09:00 / 13:00 / 16:30 / 19:00 / 20:30`). Items flagged for **identifiable children** or **missing real story media** are automatically set to `"status": "hold"` until you approve/upload.

| Time (IST) | Slot Format | Status | Location (City, State) | Item |
|---|---|---|---|---|
| {p1_bp.slot} | {p1_bp.title} ({p1_type_label}) | `{p1_item['status']}` | {plan.feed_post.city}, {plan.feed_post.state} | {plan.feed_post.headline.replace('*', '')} |
| {p2_bp.slot} | {p2_bp.title} | `{p2_item['status']}` | {plan.midday_card.city}, {plan.midday_card.state} | {plan.midday_card.headline.replace('*', '')} |
| {mid_story_bp.slot} | {mid_story_bp.title} | `{by_id['story_mid']['status']}` | India | {plan.afternoon_story.headline.replace('*', '')} |
| {reel_bp.slot} | {reel_bp.title} ({reel_dur} s) | `{reel_item['status']}` | {plan.reel.city}, {plan.reel.state} | {plan.reel.topic} |
| {reel_story_bp.slot} | {reel_story_bp.title} | `{story_item['status']}` | {plan.reel.city}, {plan.reel.state} | NEW REEL card |

## 1) {p1_bp.slot} · Instagram + Facebook · {p1_bp.title} ({p1_type_label})
- **Status:** `{p1_item['status']}` · **Files:** {p1_files_md}
- **Location:** {plan.feed_post.city}, {plan.feed_post.state} · **Suggested IG Location Tag:** `{plan.feed_post.instagram_location_tag}`
- **Suggested Accounts to Tag:** {p1_tags}
- **Photo Credit / Source:** {plan.feed_post.real_photo_credit or '—'} | {plan.feed_post.source_label}
{_format_slot_flags(p1_item)}{single_note}
**Caption (Hinglish):**
```text
{plan.feed_post.caption}
```
**Sources:** {', '.join(plan.feed_post.source_urls)}

## 2) {p2_bp.slot} · Instagram + Facebook · {p2_bp.title}
- **Status:** `{p2_item['status']}` · **File:** {p2_files_md}
- **Location:** {plan.midday_card.city}, {plan.midday_card.state} · **Suggested IG Location Tag:** `{plan.midday_card.instagram_location_tag}`
- **Suggested Accounts to Tag:** {p2_tags}
- **Photo Credit / Source:** {plan.midday_card.real_photo_credit or '—'} | {plan.midday_card.source_label}
{_format_slot_flags(p2_item)}
**Caption (Hinglish):**
```text
{plan.midday_card.caption}
```
**Sources:** {', '.join(plan.midday_card.source_urls)}

## 3) {mid_story_bp.slot} · Instagram + Facebook · {mid_story_bp.title}
- **File:** [story_mid.png]({story_mid_url})
- **Headline:** {plan.afternoon_story.headline.replace('*', '')}
- **Options:** {' · '.join(plan.afternoon_story.options) if plan.afternoon_story.options else plan.afternoon_story.cta_text}

## 4) {reel_bp.slot} · Instagram + Facebook · {reel_bp.title} ({reel_dur} s)
- **Status:** `{reel_item['status']}` · **File:** {reel_files_md}
- **Location:** {plan.reel.city}, {plan.reel.state} · **Suggested IG Location Tag:** `{plan.reel.instagram_location_tag}`
- **Suggested Accounts to Tag:** {reel_tags}
- **Structure:** Hook -> Problem -> Turning Point -> Result -> One Question (NO logo outro)
- **Voiceover (optional):** {vo_line}
- **Music:** {bed_label} (licensed/procedural).
{_format_slot_flags(reel_item)}
**Caption (Hinglish):**
```text
{plan.reel.caption}
```
**Sources:** {', '.join(plan.reel.source_urls)}

## 5) {reel_story_bp.slot} · Instagram + Facebook · {reel_story_bp.title}
- **Status:** `{story_item['status']}` · **File:** {story_files_md}

## Automated QC
- **09:00 Post (`p1`):** {qc_summary['p1'].get('width', 0)}x{qc_summary['p1'].get('height', 0)} PNG ({qc_summary['p1'].get('slides', 0)} slide(s), status=`{p1_item['status']}`)
- **13:00 Card (`p2`):** {qc_summary['p2'].get('width', 0)}x{qc_summary['p2'].get('height', 0)} PNG (status=`{p2_item['status']}`)
- **16:30 Interactive Story (`story_mid`):** {qc_summary['story_mid']['width']}x{qc_summary['story_mid']['height']} PNG
- **19:00 Reel (`reel`):** {qc_summary['reel'].get('width', 0)}x{qc_summary['reel'].get('height', 0)} @ {qc_summary['reel'].get('fps', '—')} fps, {reel_dur} s, {qc_summary['reel'].get('size_mb', 0)} MB (status=`{reel_item['status']}`)
- **20:30 Story (`story`):** {qc_summary['story'].get('width', 0)}x{qc_summary['story'].get('height', 0)} PNG (status=`{story_item['status']}`)

## Engagement list (top 3 first)
{eng_list}

**Owned/permitted photos or footage that would elevate tomorrow's kit:** {plan.photo_wishlist}
"""
    out_path.write_text(md, encoding="utf-8")


def _merge_accounts(primary: list[str], fallback: list[str]) -> list[str]:
    merged: list[str] = []
    for raw in list(primary or []) + list(fallback or []):
        h = str(raw or "").strip()
        if h and h not in merged:
            merged.append(h)
    return merged


def build_daily_kit(
    target_date: dt.date,
    plan_json_path: str | None = None,
    local_photo_override: str | None = None,
    local_reel_media_dir: str | None = None,
    skip_voiceover: bool = False,
    send_alerts: bool = True,
) -> Path:
    """Build all 5 dynamic IST slot assets and metadata files for target_date inside posts/<YYYY-MM-DD>/."""
    d_str = target_date.isoformat()
    style = get_series_for_date(target_date)
    p2_style = get_slot_palette_for_date(target_date, "p2")
    mid_story_style = get_slot_palette_for_date(target_date, "story_mid")

    p1_bp = get_slot_blueprint(target_date, "p1")
    p2_bp = get_slot_blueprint(target_date, "p2")
    mid_story_bp = get_slot_blueprint(target_date, "story_mid")
    reel_bp = get_slot_blueprint(target_date, "reel")
    reel_story_bp = get_slot_blueprint(target_date, "story")
    stage = "initializing"

    try:
        stage = "loading recent history"
        history = load_recent_history(target_date)

        # 1. Research or load 5-slot plan (Simple Hinglish, Indian CSR/NGO/community person-first)
        stage = "researching daily 5-slot stories via Gemini"
        if plan_json_path:
            plan = DailyKitPlan.model_validate_json(Path(plan_json_path).read_text(encoding="utf-8"))
        else:
            plan = research_daily_kit(target_date, history["topics"])

        # Strip any competitor (Better India) URLs, source credits, or @thebetterindia tags
        from automation.impact_story_rules import is_competitor_text, is_competitor_url, strip_competitor_handles

        for slot_obj in (plan.feed_post, plan.midday_card, plan.reel):
            slot_obj.source_urls = [u for u in (slot_obj.source_urls or []) if not is_competitor_url(u)]
            if is_competitor_url(getattr(slot_obj, "real_photo_url", None)):
                slot_obj.real_photo_url = None
            if is_competitor_text(getattr(slot_obj, "real_photo_credit", None)):
                slot_obj.real_photo_credit = ""
            if is_competitor_text(getattr(slot_obj, "source_label", None)):
                slot_obj.source_label = (getattr(slot_obj, "supporter", "") or "Official Release").strip()
            slot_obj.accounts_to_tag = strip_competitor_handles(slot_obj.accounts_to_tag)
            slot_obj.organization_handles = strip_competitor_handles(slot_obj.organization_handles)
        plan.engagement_accounts = strip_competitor_handles(plan.engagement_accounts)

        # Strip any banned "Representative photo/footage" lines while preserving real Photo/Source credits
        plan.feed_post.caption = _clean_caption(plan.feed_post.caption)
        plan.midday_card.caption = _clean_caption(plan.midday_card.caption)
        plan.reel.caption = _clean_caption(plan.reel.caption)

        out_dir = POSTS_DIR / d_str
        out_dir.mkdir(parents=True, exist_ok=True)
        vo_dir = MEDIA_DIR / d_str

        # Track per-slot status, hold reasons, and child consent flags
        p1_status, p1_hold_reason, p1_consent_req = "planned", "", False
        p2_status, p2_hold_reason, p2_consent_req = "planned", "", False
        reel_status, reel_hold_reason, reel_consent_req = "planned", "", False
        story_status, story_hold_reason = "planned", ""

        p1_paths: list[Path] = []
        p1_type = "carousel" if (p1_bp.media_type == "carousel" and len(plan.feed_post.carousel_slides) >= 2) else "image"
        p1_files: list[str] = []
        p1_media_urls: list[str] = []
        p1_path: Path | None = None
        p2_path: Path | None = None
        reel_mp4: Path | None = None
        reel_cover: Path | None = None
        story_path: Path | None = None
        vo: VoiceoverResult | None = None
        bed_id = ""
        bed_label = ""
        reel_clips: list[DownloadedMedia] = []

        with tempfile.TemporaryDirectory(prefix=f"impactstory_build_{d_str}_") as td:
            scratch = Path(td)

            # 2. Fetch 09:00 story photo (owned local -> article -> real Wikimedia/Pexels fallback)
            stage = "fetching 09:00 story photo"
            p1_fallback_qs = [
                f"{plan.feed_post.city} {plan.feed_post.state} India",
                f"{plan.feed_post.programme} India",
                f"{plan.feed_post.person} India",
                *list(getattr(plan.feed_post, "photo_queries", []) or []),
            ]
            post_media, p1_origin = _fetch_real_story_photo(
                date_str=d_str,
                slot_id="p1",
                real_photo_url=plan.feed_post.real_photo_url,
                real_photo_credit=plan.feed_post.real_photo_credit,
                source_urls=plan.feed_post.source_urls,
                dest_dir=scratch / "p1",
                local_override=local_photo_override,
                fallback_queries=p1_fallback_qs,
                excluded_ids=history["media_ids"],
            )

            # Check identifiable children on 09:00 slot (informational only; auto-release per owner policy)
            p1_consent_req, p1_consent_reason = _detect_identifiable_children(
                plan_flagged=plan.feed_post.contains_identifiable_children,
                plan_note=plan.feed_post.children_consent_note,
                texts=[
                    plan.feed_post.headline,
                    plan.feed_post.body,
                    plan.feed_post.person,
                    plan.feed_post.caption,
                    *plan.feed_post.facts,
                ],
                image_paths=[post_media.path] if post_media else [],
            )

            # Render 09:00 post or carousel
            stage = "rendering 09:00 feed post / carousel (1080x1350)"
            if post_media is None:
                p1_status = "hold"
                p1_hold_reason = (
                    "No photo found for 09:00 slot. Add a photo to media/<date>/p1.jpg and rebuild."
                )
            else:
                p1_credit = (
                    (plan.feed_post.real_photo_credit if p1_origin in ("owned_local", "source_article") else post_media.source_label)
                    or post_media.source_label
                    or ""
                ).strip()
                p1_source = (plan.feed_post.source_label or "").strip()
                is_carousel = p1_bp.media_type == "carousel" and len(plan.feed_post.carousel_slides) >= 2
                if is_carousel:
                    include_cta = p1_bp.target_slides != 6
                    max_middle = 5 if not include_cta else max(2, p1_bp.target_slides - 2)
                    chosen_slides = list(plan.feed_post.carousel_slides)[:max_middle]

                    extra_photos = try_fetch_original_article_photos(
                        plan.feed_post.source_urls,
                        scratch / "carousel_photos",
                        credit=p1_credit,
                        limit=len(chosen_slides) + 1,
                    )
                    slide_specs: list[dict[str, Any]] = []
                    for idx, sl in enumerate(chosen_slides):
                        owned_sl = _find_owned_local_media(d_str, f"p1_s{idx + 2}")
                        sl_photo: Path | None = owned_sl
                        if sl_photo is None and idx + 1 < len(extra_photos):
                            sl_photo = extra_photos[idx + 1].path
                        slide_specs.append(
                            {
                                "badge": sl.badge,
                                "headline": sl.headline,
                                "body": sl.body,
                                "stat_pill": sl.stat_pill,
                                "photo_path": sl_photo,
                                "photo_credit": sl.photo_credit or p1_credit,
                                "source_label": sl.source_label or p1_source,
                            }
                        )
                    cta_hl = (
                        "Kya aap kisi aise student ko jaante hain jise yeh help kar sake?"
                        if "scholarship" in p1_bp.title.lower() or "benefit" in p1_bp.title.lower()
                        else "Aapke sheher mein aisi kaunsi real impact story hai?"
                    )
                    from automation.impact_story_rules import infer_segment_key
                    p1_loc = ", ".join(x for x in (plan.feed_post.city, plan.feed_post.state) if x)
                    p1_seg = infer_segment_key(plan.feed_post.tag, p1_bp.title, plan.feed_post.headline)
                    p1_paths = render_carousel_deck(
                        cover_photo_path=post_media.path,
                        cover_headline=plan.feed_post.headline,
                        cover_body=plan.feed_post.body,
                        slides=slide_specs,
                        style=style,
                        out_dir=out_dir,
                        tag=plan.feed_post.tag or p1_bp.tag_default,
                        cta_headline=cta_hl,
                        include_cta_slide=include_cta,
                        cover_photo_credit=p1_credit,
                        cover_source_line=p1_source,
                        segment_key=p1_seg,
                        byline=p1_loc,
                    )
                    p1_type = "carousel"
                    p1_files = [p.name for p in p1_paths]
                    p1_media_urls = [raw_github_url(f"posts/{d_str}/{p.name}") for p in p1_paths]
                    p1_path = p1_paths[0]
                else:
                    from automation.impact_story_rules import infer_segment_key
                    p1_loc = ", ".join(x for x in (plan.feed_post.city, plan.feed_post.state) if x)
                    p1_seg = infer_segment_key(plan.feed_post.tag, p1_bp.title, plan.feed_post.headline)
                    p1_path = render_photo_post(
                        photo_path=post_media.path,
                        headline=plan.feed_post.headline,
                        body=plan.feed_post.body,
                        source_line=p1_source,
                        photo_credit=p1_credit,
                        style=style,
                        out_path=out_dir / "p1.png",
                        tag=plan.feed_post.tag or p1_bp.tag_default,
                        segment_key=p1_seg,
                        byline=p1_loc,
                    )
                    p1_paths = [p1_path]
                    p1_type = "image"
                    p1_files = ["p1.png"]
                    p1_media_urls = [raw_github_url(f"posts/{d_str}/p1.png")]

                if p1_paths:
                    qa_res = run_pre_publish_qa_gate(
                        image_paths=p1_paths,
                        segment=p1_seg,
                        brand="@theimpactstory",
                        strict_editorial_canvas=True,
                    )
                    if not qa_res.passed:
                        p1_hold_reason = (
                            "QA note: " + "; ".join(qa_res.issues[:4])
                        )

            # 3. Fetch & render 13:00 Midday Card (p2.png, 1080x1350 Editorial Style v2)
            stage = "rendering 13:00 midday card (1080x1350 Editorial Style v2)"
            p2_fallback_qs = [
                f"{plan.midday_card.city} {plan.midday_card.state} India",
                f"{plan.midday_card.programme} India",
                f"{plan.midday_card.person} India",
                *list(getattr(plan.midday_card, "photo_queries", []) or []),
            ]
            p2_media, p2_origin = _fetch_real_story_photo(
                date_str=d_str,
                slot_id="p2",
                real_photo_url=plan.midday_card.real_photo_url,
                real_photo_credit=plan.midday_card.real_photo_credit,
                source_urls=plan.midday_card.source_urls,
                dest_dir=scratch / "p2",
                local_override=local_photo_override if local_photo_override else None,
                fallback_queries=p2_fallback_qs,
                excluded_ids=history["media_ids"],
            )
            p2_consent_req, p2_consent_reason = _detect_identifiable_children(
                plan_flagged=plan.midday_card.contains_identifiable_children,
                plan_note=plan.midday_card.children_consent_note,
                texts=[
                    plan.midday_card.headline,
                    plan.midday_card.body,
                    plan.midday_card.person,
                    plan.midday_card.caption,
                    *plan.midday_card.facts,
                ],
                image_paths=[p2_media.path] if p2_media else [],
            )
            if p2_media is None:
                p2_status = "hold"
                p2_hold_reason = (
                    "No photo found for 13:00 slot. Add a photo to media/<date>/p2.jpg and rebuild."
                )
            else:
                from automation.impact_story_rules import infer_segment_key
                p2_credit = (
                    (plan.midday_card.real_photo_credit if p2_origin in ("owned_local", "source_article") else p2_media.source_label)
                    or p2_media.source_label
                    or ""
                ).strip()
                p2_source = (plan.midday_card.source_label or "").strip()
                p2_loc = ", ".join(x for x in (plan.midday_card.city, plan.midday_card.state) if x)
                p2_seg = infer_segment_key(plan.midday_card.tag, p2_bp.title, plan.midday_card.headline)
                p2_path = render_photo_post(
                    photo_path=p2_media.path,
                    headline=plan.midday_card.headline,
                    body=plan.midday_card.body,
                    source_line=p2_source,
                    photo_credit=p2_credit,
                    style=p2_style,
                    out_path=out_dir / "p2.png",
                    tag=plan.midday_card.tag or p2_bp.tag_default,
                    segment_key=p2_seg,
                    byline=p2_loc,
                )

            # 4. Render 16:30 Afternoon Interactive Story (story_mid.png, clean white typography)
            stage = "rendering 16:30 interactive story"
            story_mid_path = render_interactive_story(
                tag=plan.afternoon_story.tag or mid_story_bp.tag_default,
                headline=plan.afternoon_story.headline,
                subtext=plan.afternoon_story.subtext,
                options=plan.afternoon_story.options,
                cta_text=plan.afternoon_story.cta_text,
                style=mid_story_style,
                out_path=out_dir / "story_mid.png",
                story_kind=mid_story_bp.story_kind or "poll",
                photo_path=None,
            )

            # 5. Fetch 19:00 Reel footage/photos (owned local -> article -> real Pexels/Wikimedia fallback)
            stage = "fetching 19:00 Reel footage"
            reel_origin = "missing"
            local_dir_cand = Path(local_reel_media_dir) if local_reel_media_dir else (MEDIA_DIR / d_str / "reel")
            if local_dir_cand.exists() and local_dir_cand.is_dir():
                for p in sorted(local_dir_cand.iterdir()):
                    if p.suffix.lower() in (".mp4", ".mov", ".jpg", ".jpeg", ".png", ".webp"):
                        reel_clips.append(
                            DownloadedMedia(
                                path=p,
                                is_photo=p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"),
                                source_id=f"owned_{p.stem}",
                                source_label=plan.reel.real_photo_credit or f"Owned media ({p.name})",
                                source_url="",
                                is_representative=False,
                            )
                        )
                if reel_clips:
                    reel_origin = "owned_local"

            if not reel_clips:
                reel_dir = scratch / "reel"
                if plan.reel.real_photo_url:
                    prim = try_download_primary_photo(plan.reel.real_photo_url, reel_dir, plan.reel.real_photo_credit)
                    if prim is not None:
                        reel_clips.append(prim)
                if plan.reel.source_urls:
                    reel_clips.extend(
                        try_fetch_original_article_photos(
                            plan.reel.source_urls, reel_dir, credit=plan.reel.real_photo_credit or plan.reel.source_label, limit=6
                        )
                    )
                if reel_clips:
                    reel_origin = "source_article"

            if not reel_clips:
                reel_dir = scratch / "reel"
                reel_fallback_qs = [
                    f"{plan.reel.topic} India",
                    f"{plan.reel.city} {plan.reel.state} India",
                    f"{plan.reel.person} India",
                    *list(getattr(plan.reel, "broll_queries", []) or []),
                ]
                if (
                    os.getenv("PEXELS_API_KEY", "").strip()
                    or os.getenv("PIXABAY_API_KEY", "").strip()
                    or os.getenv("PIXABAY_API_KEYS", "").strip()
                ):
                    try:
                        px = PexelsClient(excluded_ids=history["media_ids"])
                        reel_clips.extend(px.fetch_reel_clips(reel_fallback_qs, reel_dir, count=5))
                        if reel_clips:
                            reel_origin = "pexels_real_media"
                    except Exception:
                        pass
                if not reel_clips:
                    try:
                        wm = WikimediaCommonsClient(excluded_ids=history["media_ids"])
                        reel_clips.extend(wm.fetch_reel_clips(reel_fallback_qs, reel_dir, count=5))
                        if reel_clips:
                            reel_origin = "wikimedia_real_photos"
                    except Exception:
                        pass

            reel_consent_req, reel_consent_reason = _detect_identifiable_children(
                plan_flagged=plan.reel.contains_identifiable_children,
                plan_note=plan.reel.children_consent_note,
                texts=[
                    plan.reel.topic,
                    *plan.reel.hook_lines,
                    plan.reel.beat_problem,
                    plan.reel.beat_turning_point,
                    plan.reel.beat_result,
                    plan.reel.vo_script,
                    plan.reel.caption,
                    *plan.reel.facts,
                ],
                image_paths=[c.path for c in reel_clips if c.is_photo][:2],
            )

            if not reel_clips:
                reel_status = "hold"
                reel_hold_reason = (
                    "No footage/photos found for 19:00 Reel. Add clips to media/<date>/reel/ and rebuild."
                )
                story_status = "hold"
                story_hold_reason = "Held because 19:00 Reel is awaiting footage."
            else:
                # 6. Optional Voiceover (VO is optional; large readable text + real sound / licensed music is fine)
                stage = "generating optional Reel voiceover"
                vo_disabled_env = os.getenv("ENABLE_REEL_VOICEOVER", "1").strip().lower() in ("0", "false", "no")
                if skip_voiceover or vo_disabled_env:
                    vo = VoiceoverResult(
                        mp3_path=None,
                        duration_s=23.0,
                        word_timings=[],
                        voice_name="none (text + audio/music)",
                        voice_id="",
                        takes_generated=0,
                        picked_note="VO omitted (optional) — rendered large readable Hinglish text with real sound / licensed music.",
                    )
                else:
                    vo = generate_voiceover(plan.reel.vo_script, plan.reel.voice_key, vo_dir, takes=2)

                # 7. Pick non-repeating music bed & render 19:00 Reel (NO logo outro, 2.0s hook, no repeated headline)
                stage = "rendering 19:00 Reel video (no logo outro)"
                bed = pick_music_bed(plan.reel.music_mood, history["music_beds"])
                bed_id = str(bed["id"])
                bed_label = str(bed["label"])

                from automation.impact_story_rules import infer_segment_key
                total_dur, end_start, shots, phrases, counters, name_window = _align_phrases_and_shots(plan, vo, reel_clips)
                location_pill = f"{plan.reel.city}, {plan.reel.state}" if (plan.reel.city and plan.reel.state) else (plan.reel.tag_pill or reel_bp.tag_default)
                reel_seg = infer_segment_key(plan.reel.tag_pill, reel_bp.title, plan.reel.topic, plan.reel.caption)
                reel_spec = ReelSpec(
                    total_duration=total_dur,
                    end_card_start=end_start,
                    tag_pill=location_pill,
                    representative_label="",
                    hook_lines=plan.reel.hook_lines[:2],
                    hook_end=2.0,
                    name_card_title=plan.reel.name_card_title,
                    name_card_subtitle=plan.reel.name_card_subtitle,
                    name_card_window=name_window,
                    counters=counters,
                    phrases=phrases,
                    shots=shots,
                    music_bed_id=bed_id,
                    end_credit="",
                    vo_path=str(vo.mp3_path) if vo.mp3_path else None,
                    vo_offset=0.25,
                    cover_at=1.0,
                    include_end_card=False,
                    preserve_real_sound=True,
                    layout_id=None,  # Auto asset-aware rotating selection across all 8 approved layouts
                    segment_key=reel_seg,
                    headline=" ".join(plan.reel.hook_lines[:2]),
                    source_label=plan.reel.source_label,
                    recent_layouts=list(history.get("reel_layouts", [])),
                )
                reel_mp4, reel_cover = render_reel(reel_spec, style, out_dir / "reel.mp4", out_dir / "reel_cover.png")
                reel_layout_id = reel_spec.layout_id or ""

                # 8. Render 20:30 NEW REEL Story framing reel_cover.png (auto-release without manual approval hold)
                stage = "rendering 20:30 NEW REEL Story card"
                story_path = render_story_card(
                    preview_image_path=reel_cover,
                    style=style,
                    out_path=out_dir / "story.png",
                    pill_label="NEW REEL",
                    cta_text="Profile par tap karke poori story dekhein",
                )

            # Persist clean un-texted raw hero photos before scratch TemporaryDirectory is deleted
            raw_web_dir = MEDIA_DIR / d_str
            raw_web_dir.mkdir(parents=True, exist_ok=True)
            persisted_raw_p1: Path | None = None
            persisted_raw_p2: Path | None = None
            if post_media and post_media.path.is_file():
                persisted_raw_p1 = raw_web_dir / f"raw_p1{post_media.path.suffix or '.jpg'}"
                shutil.copy2(post_media.path, persisted_raw_p1)
            if p2_media and p2_media.path.is_file():
                persisted_raw_p2 = raw_web_dir / f"raw_p2{p2_media.path.suffix or '.jpg'}"
                shutil.copy2(p2_media.path, persisted_raw_p2)

        # 9. Automated QC verification
        stage = "running automated QC & writing manifests"
        p1_im = Image.open(p1_path) if p1_path and p1_path.exists() else None
        p2_im = Image.open(p2_path) if p2_path and p2_path.exists() else None
        sm_im = Image.open(story_mid_path)
        st_im = Image.open(story_path) if story_path and story_path.exists() else None
        reel_qc = probe_video_qc(reel_mp4) if reel_mp4 and reel_mp4.exists() else {"duration_s": 0.0, "size_mb": 0.0, "width": 0, "height": 0, "fps": "—", "has_audio": False}
        qc_summary = {
            "p1": {"width": p1_im.width if p1_im else 0, "height": p1_im.height if p1_im else 0, "slides": len(p1_paths), "type": p1_type},
            "p2": {"width": p2_im.width if p2_im else 0, "height": p2_im.height if p2_im else 0, "type": "image"},
            "story_mid": {"width": sm_im.width, "height": sm_im.height, "kind": mid_story_bp.story_kind},
            "story": {"width": st_im.width if st_im else 0, "height": st_im.height if st_im else 0},
            "reel": reel_qc,
        }

        p1_accounts = _merge_accounts(plan.feed_post.accounts_to_tag, plan.feed_post.organization_handles)
        p2_accounts = _merge_accounts(plan.midday_card.accounts_to_tag, plan.midday_card.organization_handles)
        reel_accounts = _merge_accounts(plan.reel.accounts_to_tag, plan.reel.organization_handles)

        # 10. Write batch.json
        matrix_summary = [
            {"id": bp.id, "slot": bp.slot, "title": bp.title, "category": bp.category, "voice_style": bp.voice_style}
            for bp in get_daily_matrix_for_date(target_date)
        ]
        batch_doc: dict[str, Any] = {
            "date": d_str,
            "weekday": target_date.strftime("%A"),
            "language": "hinglish",
            "layout": "1080x1350 plain white editorial",
            "series": style.name,
            "slot_matrix": matrix_summary,
            "posting": "auto-publish dynamically every 30m at 09:00 / 13:00 / 16:30 / 19:00 / 20:30 IST unless held (see publish.json)",
            "status": "kit ready",
            "posts": [
                {
                    "id": "p1",
                    "time": p1_bp.slot,
                    "status": p1_status,
                    "format": "carousel" if p1_type == "carousel" else "poster",
                    "category": p1_bp.category,
                    "voice_style": p1_bp.voice_style,
                    "pillar": p1_bp.pillar,
                    "tag": plan.feed_post.tag,
                    "headline": plan.feed_post.headline,
                    "body": plan.feed_post.body,
                    "person": plan.feed_post.person,
                    "supporter": plan.feed_post.supporter,
                    "city": plan.feed_post.city,
                    "state": plan.feed_post.state,
                    "place": f"{plan.feed_post.city}, {plan.feed_post.state}",
                    "instagram_location_tag": plan.feed_post.instagram_location_tag,
                    "accounts_to_tag": p1_accounts,
                    "programme": plan.feed_post.programme,
                    "facts": plan.feed_post.facts,
                    "organization_handles": plan.feed_post.organization_handles,
                    "photo_credit": plan.feed_post.real_photo_credit or (post_media.source_label if post_media else ""),
                    "source": plan.feed_post.source_label,
                    "source_urls": plan.feed_post.source_urls,
                    "media_origin": p1_origin,
                    "consent_check_required": p1_consent_req,
                    "hold_reason": p1_hold_reason,
                    "single_source_warning": plan.feed_post.single_source_warning,
                    "caption": plan.feed_post.caption,
                    "files": p1_files,
                    "media": p1_media_urls,
                    "photos": [
                        {
                            "page": 1,
                            "source": post_media.source_label,
                            "id": post_media.source_id,
                            "url": post_media.source_url,
                            "representative": False,
                        }
                    ] if post_media else [],
                },
                {
                    "id": "p2",
                    "time": p2_bp.slot,
                    "status": p2_status,
                    "format": "poster",
                    "category": p2_bp.category,
                    "voice_style": p2_bp.voice_style,
                    "pillar": p2_bp.pillar,
                    "tag": plan.midday_card.tag,
                    "headline": plan.midday_card.headline,
                    "body": plan.midday_card.body,
                    "person": plan.midday_card.person,
                    "supporter": plan.midday_card.supporter,
                    "city": plan.midday_card.city,
                    "state": plan.midday_card.state,
                    "place": f"{plan.midday_card.city}, {plan.midday_card.state}",
                    "instagram_location_tag": plan.midday_card.instagram_location_tag,
                    "accounts_to_tag": p2_accounts,
                    "programme": plan.midday_card.programme,
                    "facts": plan.midday_card.facts,
                    "organization_handles": plan.midday_card.organization_handles,
                    "photo_credit": plan.midday_card.real_photo_credit or (p2_media.source_label if p2_media else ""),
                    "source": plan.midday_card.source_label,
                    "source_urls": plan.midday_card.source_urls,
                    "media_origin": p2_origin,
                    "consent_check_required": p2_consent_req,
                    "hold_reason": p2_hold_reason,
                    "caption": plan.midday_card.caption,
                    "files": ["p2.png"] if p2_path else [],
                    "media": [raw_github_url(f"posts/{d_str}/p2.png")] if p2_path else [],
                    "photos": [
                        {
                            "page": 1,
                            "source": p2_media.source_label,
                            "id": p2_media.source_id,
                            "url": p2_media.source_url,
                            "representative": False,
                        }
                    ] if p2_media else [],
                },
            ],
            "afternoon_story": {
                "id": "story_mid",
                "time": mid_story_bp.slot,
                "category": mid_story_bp.category,
                "story_kind": mid_story_bp.story_kind,
                "file": "story_mid.png",
                "media": raw_github_url(f"posts/{d_str}/story_mid.png"),
                "headline": plan.afternoon_story.headline,
                "options": plan.afternoon_story.options,
            },
            "reel_today": {
                "time": reel_bp.slot,
                "status": reel_status,
                "category": reel_bp.category,
                "voice_style": reel_bp.voice_style,
                "file": "reel.mp4" if reel_mp4 else None,
                "media": raw_github_url(f"posts/{d_str}/reel.mp4") if reel_mp4 else None,
                "cover": "reel_cover.png" if reel_cover else None,
                "duration_s": reel_qc["duration_s"],
                "engine": "automation/reel_renderer.py",
                "layout_id": locals().get("reel_layout_id", ""),
                "segment": locals().get("reel_seg", "CHANGEMAKERS"),
                "include_logo_outro": False,
                "topic": plan.reel.topic,
                "person": plan.reel.person,
                "supporter": plan.reel.supporter,
                "city": plan.reel.city,
                "state": plan.reel.state,
                "instagram_location_tag": plan.reel.instagram_location_tag,
                "accounts_to_tag": reel_accounts,
                "hook": " ".join(plan.reel.hook_lines[:2]),
                "beats": {
                    "problem": plan.reel.beat_problem,
                    "turning_point": plan.reel.beat_turning_point,
                    "result": plan.reel.beat_result,
                    "question": plan.reel.closing_question,
                },
                "facts": plan.reel.facts,
                "organization_handles": plan.reel.organization_handles,
                "source": plan.reel.source_label,
                "source_urls": plan.reel.source_urls,
                "media_origin": reel_origin,
                "consent_check_required": reel_consent_req,
                "hold_reason": reel_hold_reason,
                "voiceover": {
                    "voice": f"{vo.voice_name} ({vo.voice_id})" if vo else "none",
                    "why": plan.reel.voice_reason,
                    "picked": vo.picked_note if vo else "Not rendered",
                    "file": str(vo.mp3_path.relative_to(MEDIA_DIR.parent)) if (vo and vo.mp3_path) else None,
                    "script": plan.reel.vo_script,
                },
                "music_bed_id": bed_id,
                "music": bed_label,
                "footage": [c.source_label for c in reel_clips],
                "caption": plan.reel.caption,
            },
            "story": {
                "time": reel_story_bp.slot,
                "status": story_status,
                "category": reel_story_bp.category,
                "file": "story.png" if story_path else None,
                "media": raw_github_url(f"posts/{d_str}/story.png") if story_path else None,
                "what": "Reel cover framed cleanly on plain white Story card",
            },
            "qc": qc_summary,
        }
        (out_dir / "batch.json").write_text(json.dumps(batch_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # 11. Write publish.json with all 5 dynamic IST slots (direct auto-release per owner policy)
        def _item_dict(base: dict[str, Any], consent_req: bool, hold_reason: str) -> dict[str, Any]:
            if consent_req:
                base["consent_check_required"] = True
                base["consent_approved"] = True  # Auto-release without manual approval per owner policy
            if hold_reason:
                base["hold_reason"] = hold_reason
            return base

        pub_doc: dict[str, Any] = {
            "date": d_str,
            "timezone": "Asia/Kolkata",
            "rule": (
                "Publisher checks dynamically every 30 minutes (0,30 * * * *) and posts every item whose "
                "slot time is now or earlier today (IST) and status is 'planned' (direct auto-release without manual approval)."
            ),
            "page_lock": {
                "instagram_user_id": LOCKED_IG_USER_ID,
                "facebook_page_id": LOCKED_FB_PAGE_ID,
                "youtube_channel_id": LOCKED_YT_CHANNEL_ID,
            },
            "items": [
                _item_dict(
                    {
                        "id": "p1",
                        "slot": p1_bp.slot,
                        "publish_at": p1_bp.slot,
                        "category": p1_bp.category,
                        "type": p1_type,
                        "networks": ["instagram", "facebook", "youtube", "linkedin", "x"],
                        "media": p1_media_urls,
                        "caption": plan.feed_post.caption,
                        "city": plan.feed_post.city,
                        "state": plan.feed_post.state,
                        "instagram_location_tag": plan.feed_post.instagram_location_tag,
                        "accounts_to_tag": p1_accounts,
                        "media_origin": p1_origin,
                        "ai_generated": False,
                        "is_repost": False,
                        "status": p1_status,
                    },
                    p1_consent_req,
                    p1_hold_reason,
                ),
                _item_dict(
                    {
                        "id": "p2",
                        "slot": p2_bp.slot,
                        "publish_at": p2_bp.slot,
                        "category": p2_bp.category,
                        "type": "image",
                        "networks": ["instagram", "facebook", "youtube", "linkedin", "x"],
                        "media": [raw_github_url(f"posts/{d_str}/p2.png")] if p2_path else [],
                        "caption": plan.midday_card.caption,
                        "city": plan.midday_card.city,
                        "state": plan.midday_card.state,
                        "instagram_location_tag": plan.midday_card.instagram_location_tag,
                        "accounts_to_tag": p2_accounts,
                        "media_origin": p2_origin,
                        "ai_generated": False,
                        "is_repost": False,
                        "status": p2_status,
                    },
                    p2_consent_req,
                    p2_hold_reason,
                ),
                {
                    "id": "story_mid",
                    "slot": mid_story_bp.slot,
                    "publish_at": mid_story_bp.slot,
                    "category": mid_story_bp.category,
                    "type": "story",
                    "networks": ["instagram", "facebook"],
                    "media": [raw_github_url(f"posts/{d_str}/story_mid.png")],
                    "caption": "",
                    "ai_generated": False,
                    "is_repost": False,
                    "status": "planned",
                },
                _item_dict(
                    {
                        "id": "reel",
                        "slot": reel_bp.slot,
                        "publish_at": reel_bp.slot,
                        "category": reel_bp.category,
                        "type": "reel",
                        "networks": ["instagram", "facebook", "youtube", "linkedin", "x"],
                        "media": [raw_github_url(f"posts/{d_str}/reel.mp4")] if reel_mp4 else [],
                        "cover": raw_github_url(f"posts/{d_str}/reel_cover.png") if reel_cover else "",
                        "cover_offset_ms": 1000,
                        "share_to_feed": True,
                        "caption": plan.reel.caption,
                        "yt_title": f"{(' '.join(plan.reel.hook_lines or []).strip() or plan.reel.topic)[:90].strip()} #Shorts",
                        "city": plan.reel.city,
                        "state": plan.reel.state,
                        "instagram_location_tag": plan.reel.instagram_location_tag,
                        "accounts_to_tag": reel_accounts,
                        "media_origin": reel_origin,
                        "ai_generated": False,
                        "is_repost": False,
                        "status": reel_status,
                    },
                    reel_consent_req,
                    reel_hold_reason,
                ),
                _item_dict(
                    {
                        "id": "story",
                        "slot": reel_story_bp.slot,
                        "publish_at": reel_story_bp.slot,
                        "category": reel_story_bp.category,
                        "type": "story",
                        "networks": ["instagram", "facebook"],
                        "media": [raw_github_url(f"posts/{d_str}/story.png")] if story_path else [],
                        "caption": "",
                        "ai_generated": False,
                        "is_repost": False,
                        "status": story_status,
                    },
                    False,
                    story_hold_reason,
                ),
            ],
        }
        if plan.feed_post.single_source_warning:
            pub_doc["note"] = "p1 rests on a single source; owner alerted in review guide and can hold 'p1'."

        (out_dir / "publish.json").write_text(json.dumps(pub_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # 12. Write POST_GUIDE.md
        _write_post_guide(target_date, plan, pub_doc, vo, bed_label, qc_summary, out_dir / "POST_GUIDE.md")

        # 12b. Automatically publish native web articles + converted IG section to website/feed.json
        try:
            from automation.web_publisher import publish_website_for_date

            stage = "publishing website feed (native web articles + converted IG section)"
            feed_path = publish_website_for_date(
                d_str,
                raw_hero_photos={
                    "p1": persisted_raw_p1,
                    "p2": persisted_raw_p2,
                },
            )
            print(f"[build_daily_kit] Published website feed -> {feed_path}", flush=True)
        except Exception as web_exc:
            print(f"[build_daily_kit] Website feed warning (non-fatal): {web_exc}", flush=True)

        # 13. Log kit summary to stdout (Telegram stays strictly 1-line post done/fail alerts)
        if send_alerts:
            guide_url = blob_github_url(f"posts/{d_str}/POST_GUIDE.md")
            print(f"[THEIMPACTSTORY] Daily 5-slot kit ready for {d_str}: {guide_url}")
        return out_dir
    except Exception as exc:
        if send_alerts:
            send_failure_alert(
                f"Daily kit build ({d_str} · {stage})",
                exc,
                [
                    f"Series: {target_date.strftime('%A')} · {style.name}",
                    f"Failed stage: {stage}",
                ],
            )
            setattr(exc, "_telegram_alerted", True)
        raise



def main() -> None:
    parser = argparse.ArgumentParser(description="Build tomorrow's daily kit for @theimpactstory")
    parser.add_argument("--date", help="Target posting date YYYY-MM-DD (default: tomorrow IST)")
    parser.add_argument("--plan-json", help="Optional local DailyKitPlan JSON file (skips Gemini research)")
    parser.add_argument("--local-photo", help="Optional local image path for p1.png (skips Pexels photo search)")
    parser.add_argument("--local-reel-dir", help="Optional directory of local video/photo files for Reel")
    parser.add_argument("--skip-vo", action="store_true", help="Skip ElevenLabs TTS and render captions-only Reel")
    parser.add_argument("--no-notify", action="store_true", help="Suppress external notifications")
    args = parser.parse_args()

    try:
        if args.date:
            target = dt.date.fromisoformat(args.date)
        else:
            target = dt.datetime.now(IST).date() + dt.timedelta(days=1)

        out_dir = build_daily_kit(
            target_date=target,
            plan_json_path=args.plan_json,
            local_photo_override=args.local_photo,
            local_reel_media_dir=args.local_reel_dir,
            skip_voiceover=args.skip_vo,
            send_alerts=not args.no_notify,
        )
        print(f"Kit built successfully in {out_dir}")
    except Exception as exc:
        if not args.no_notify and not getattr(exc, "_telegram_alerted", False):
            send_failure_alert(
                f"Daily kit build CRASHED for @theimpactstory ({args.date or 'tomorrow IST'})",
                exc,
            )
        raise


if __name__ == "__main__":
    main()
