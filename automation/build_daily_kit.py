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
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

from automation.config import (
    IST,
    LOCKED_FB_PAGE_ID,
    LOCKED_IG_USER_ID,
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
from automation.music_beds import pick_music_bed
from automation.notify import send_failure_alert, send_notification
from automation.post_renderer import (
    render_carousel_deck,
    render_interactive_story,
    render_photo_post,
    render_story_card,
)
from automation.reel_renderer import CounterSpec, PhraseSpec, ReelSpec, ShotSpec, probe_video_qc, render_reel
from automation.research import DailyKitPlan, research_daily_kit

_clean_caption = clean_caption

# Safe short-keyword fallback queries for Wikimedia Commons if topic-specific search returns zero hits
_SAFE_WIKIMEDIA_SHORT_KEYWORDS: tuple[str, ...] = (
    "India solar",
    "India village",
    "India students",
    "India women",
    "India agriculture",
    "India nature",
)


def _fetch_photo_with_wikimedia_fallback(
    *,
    real_photo_url: str | None,
    real_photo_credit: str | None,
    source_urls: list[str],
    queries: list[str],
    pexels: PexelsClient,
    wikimedia: WikimediaCommonsClient,
    dest_dir: Path,
    filename: str = "photo.jpg",
    fallback_media: DownloadedMedia | None = None,
) -> DownloadedMedia:
    """Fetch a real photo via original URL -> article og:image -> Pexels -> Wikimedia short-keyword fallback."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    media = try_download_primary_photo(real_photo_url, dest_dir, real_photo_credit)
    if media is None and source_urls:
        media = try_fetch_original_article_photo(source_urls, dest_dir, real_photo_credit)
    if media is None and pexels.api_key:
        try:
            media = pexels.fetch_photo(queries, dest_dir, filename=filename)
        except Exception:
            media = None
    if media is None:
        # Try topic queries first, then guaranteed short-keyword Wikimedia fallback queries
        try:
            media = wikimedia.fetch_photo(queries, dest_dir, filename=filename)
        except Exception:
            media = None
    if media is None:
        try:
            media = wikimedia.fetch_photo(list(_SAFE_WIKIMEDIA_SHORT_KEYWORDS), dest_dir, filename=filename)
        except Exception:
            media = None
    if media is None and fallback_media is not None:
        return fallback_media
    if media is None:
        raise RuntimeError(f"Could not fetch a real photo even after Wikimedia short-keyword fallback for {queries}")
    return media


def _align_phrases_and_shots(
    plan: DailyKitPlan,
    vo: VoiceoverResult,
    clips: list[DownloadedMedia],
    vo_offset: float = 0.25,
) -> tuple[float, float, list[ShotSpec], list[PhraseSpec], list[CounterSpec], tuple[float, float]]:
    """Compute crisp timings for shots, captions, counters, and name card aligned to VO (18-28s total)."""
    # Keep total Reel tightly paced at 18.0 .. 28.0 seconds (human-first hook in first 1.5s)
    speech_dur = max(15.2, min(25.1, vo.duration_s))
    end_card_start = round(vo_offset + speech_dur + 0.35, 2)
    total_dur = round(min(28.0, max(18.0, end_card_start + 2.0)), 2)
    end_card_start = round(total_dur - 2.0, 2)

    # Phrase timings: distribute proportionally by word count across [vo_offset, end_card_start - 0.15]
    raw_phrases = plan.reel.caption_phrases
    phrase_specs: list[PhraseSpec] = []
    if raw_phrases:
        counts = [max(1, len(p.text.split())) for p in raw_phrases]
        total_w = sum(counts)
        usable_span = max(8.0, (end_card_start - 0.2) - vo_offset)
        cur_t = vo_offset
        for ph, wc in zip(raw_phrases, counts):
            seg = usable_span * (wc / total_w)
            phrase_specs.append(
                PhraseSpec(
                    text=ph.text.strip(),
                    start=round(cur_t, 2),
                    end=round(min(end_card_start - 0.1, cur_t + seg - 0.08), 2),
                    highlight_words=list(ph.highlight_words),
                )
            )
            cur_t += seg

    # Shot timeline: cut briskly every ~2.2-3.5 seconds across total_dur
    shot_specs: list[ShotSpec] = []
    num_shots = max(len(clips), 6)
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

    # Hook card: 0.0 .. 1.8s (human story in first 1.5s!); Name card: 2.0 .. 5.0s; Counters spread cleanly after
    name_window = (2.0, min(5.0, end_card_start - 3.2))
    counters: list[CounterSpec] = []
    if plan.reel.counters:
        c_start = name_window[1] + 0.35
        c_end_limit = max(c_start + 2.8, end_card_start - 2.2)
        c_span = (c_end_limit - c_start) / len(plan.reel.counters)
        for idx, c in enumerate(plan.reel.counters):
            a = round(c_start + idx * c_span, 2)
            b = round(min(c_end_limit, a + max(2.2, c_span - 0.2)), 2)
            counters.append(CounterSpec(start=a, end=b, value=c.value, label=c.label))

    return total_dur, end_card_start, shot_specs, phrase_specs, counters, name_window


def _write_post_guide(
    target_date: dt.date,
    plan: DailyKitPlan,
    pub_doc: dict[str, Any],
    vo: VoiceoverResult,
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
    p1_urls = p1_item.get("media", [raw_github_url(f"posts/{d_str}/p1.png")])
    is_carousel = p1_item.get("type") == "carousel" and len(p1_urls) > 1
    p1_type_label = f"Carousel ({len(p1_urls)} slides)" if is_carousel else "Post (1 image)"
    p1_files_md = " · ".join(f"[{Path(u).name}]({u})" for u in p1_urls)

    p2_url = raw_github_url(f"posts/{d_str}/p2.png")
    story_mid_url = raw_github_url(f"posts/{d_str}/story_mid.png")
    reel_url = raw_github_url(f"posts/{d_str}/reel.mp4")
    cover_url = raw_github_url(f"posts/{d_str}/reel_cover.png")
    story_url = raw_github_url(f"posts/{d_str}/story.png")

    single_note = (
        "\n**Warning:** Single source only — reply `/hold p1` on Telegram or run the `Hold Item` workflow if you want to skip 09:00.\n"
        if plan.feed_post.single_source_warning
        else ""
    )
    eng_list = " · ".join(f"{i}. {acc}" for i, acc in enumerate(plan.engagement_accounts[:10], start=1))

    md = f"""# Posting kit — {nice_date} (5 dynamic IST slots · auto-publishes unless held)

Everything goes live automatically on Instagram **@theimpactstory** and Facebook Page **The Impact Story** via GitHub Actions (checking dynamically every 30 minutes against `publish.json` slot times). To stop any item before its slot, send `/hold` on Telegram or set `"status": "hold"` in `posts/{d_str}/publish.json`.

| Time (IST) | Slot Format | Category | Item |
|---|---|---|---|
| {p1_bp.slot} | {p1_bp.title} ({p1_type_label}) | `{p1_bp.category}` | {plan.feed_post.headline.replace('*', '')} |
| {p2_bp.slot} | {p2_bp.title} | `{p2_bp.category}` | {plan.midday_card.headline.replace('*', '')} |
| {mid_story_bp.slot} | {mid_story_bp.title} | `{mid_story_bp.category}` | {plan.afternoon_story.headline.replace('*', '')} |
| {reel_bp.slot} | {reel_bp.title} ({qc_summary['reel']['duration_s']} s) | `{reel_bp.category}` | {plan.reel.topic} |
| {reel_story_bp.slot} | {reel_story_bp.title} | `{reel_story_bp.category}` | NEW REEL card |

## 1) {p1_bp.slot} · Instagram + Facebook · {p1_bp.title} ({p1_type_label}) — {plan.feed_post.tag}
**Voice style:** `{p1_bp.voice_style}` · **Files:** {p1_files_md}
{single_note}
**Caption:**
```text
{plan.feed_post.caption}
```
**Sources:** {', '.join(plan.feed_post.source_urls)}
**Settings:** AI label **OFF** (real photo).

## 2) {p2_bp.slot} · Instagram + Facebook · {p2_bp.title} — {plan.midday_card.tag}
**Voice style:** `{p2_bp.voice_style}` · **File:** [p2.png]({p2_url})

**Caption:**
```text
{plan.midday_card.caption}
```
**Sources:** {', '.join(plan.midday_card.source_urls)}
**Settings:** AI label **OFF** (real photo).

## 3) {mid_story_bp.slot} · Instagram + Facebook · {mid_story_bp.title} — {plan.afternoon_story.tag}
**File:** [story_mid.png]({story_mid_url})
**Headline:** {plan.afternoon_story.headline.replace('*', '')}
**Options:** {' · '.join(plan.afternoon_story.options) if plan.afternoon_story.options else plan.afternoon_story.cta_text}

## 4) {reel_bp.slot} · Instagram + Facebook · {reel_bp.title} ({qc_summary['reel']['duration_s']} s)
**Voice style:** `{reel_bp.voice_style}` · **File:** [reel.mp4]({reel_url}) · **Cover:** [reel_cover.png]({cover_url})
**Voiceover:** {vo.voice_name} (`{vo.voice_id}`) — {vo.picked_note}
**Music:** {bed_label} (non-AI, sidechain-ducked). Add music in app: **NO**.

**Caption:**
```text
{plan.reel.caption}
```
**Sources:** {', '.join(plan.reel.source_urls)}
**Settings:** AI label **OFF** (real footage). Share to feed: **ON**.

## 5) {reel_story_bp.slot} · Instagram + Facebook · {reel_story_bp.title}
**File:** [story.png]({story_url}) — Reel cover framed on series colour with `NEW REEL` pill.

## Automated QC
- **09:00 Post (`p1`):** {qc_summary['p1']['width']}x{qc_summary['p1']['height']} PNG ({qc_summary['p1'].get('slides', 1)} slide(s))
- **13:00 Card (`p2`):** {qc_summary['p2']['width']}x{qc_summary['p2']['height']} PNG
- **16:30 Interactive Story (`story_mid`):** {qc_summary['story_mid']['width']}x{qc_summary['story_mid']['height']} PNG
- **19:00 Reel (`reel`):** {qc_summary['reel']['width']}x{qc_summary['reel']['height']} @ {qc_summary['reel']['fps']} fps, {qc_summary['reel']['duration_s']} s, {qc_summary['reel']['size_mb']} MB, audio={qc_summary['reel']['has_audio']}
- **20:30 Story (`story`):** {qc_summary['story']['width']}x{qc_summary['story']['height']} PNG

## Engagement list (top 3 first)
{eng_list}

**Photos/clips that would make this better:** {plan.photo_wishlist}
"""
    out_path.write_text(md, encoding="utf-8")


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

        # 1. Research or load 5-slot plan
        stage = "researching daily 5-slot stories via Gemini"
        if plan_json_path:
            plan = DailyKitPlan.model_validate_json(Path(plan_json_path).read_text(encoding="utf-8"))
        else:
            plan = research_daily_kit(target_date, history["topics"])

        # Sanitize all captions per owner rule (no Source/Representative lines)
        plan.feed_post.caption = _clean_caption(plan.feed_post.caption)
        plan.midday_card.caption = _clean_caption(plan.midday_card.caption)
        plan.reel.caption = _clean_caption(plan.reel.caption)

        out_dir = POSTS_DIR / d_str
        out_dir.mkdir(parents=True, exist_ok=True)
        vo_dir = MEDIA_DIR / d_str

        with tempfile.TemporaryDirectory(prefix=f"impactstory_build_{d_str}_") as td:
            scratch = Path(td)
            pexels = PexelsClient(excluded_ids=history["media_ids"])
            wikimedia = WikimediaCommonsClient(excluded_ids=history["media_ids"])

            # 2. Fetch 09:00 photo (original -> article og:image -> Pexels -> Wikimedia short-keyword fallback)
            stage = "fetching 09:00 feed post photo"
            if local_photo_override:
                post_media = DownloadedMedia(
                    path=Path(local_photo_override),
                    is_photo=True,
                    source_id="original_local",
                    source_label="Original photo",
                    source_url="",
                    is_representative=False,
                )
            else:
                post_media = _fetch_photo_with_wikimedia_fallback(
                    real_photo_url=plan.feed_post.real_photo_url,
                    real_photo_credit=plan.feed_post.real_photo_credit,
                    source_urls=plan.feed_post.source_urls,
                    queries=plan.feed_post.pexels_photo_queries,
                    pexels=pexels,
                    wikimedia=wikimedia,
                    dest_dir=scratch / "p1",
                    filename="p1_photo.jpg",
                )

            # Render 09:00 post or 5/6-slide carousel
            stage = "rendering 09:00 feed post / carousel"
            is_carousel = p1_bp.media_type == "carousel" and len(plan.feed_post.carousel_slides) >= 2
            if is_carousel:
                # 6-slide Sunday Top 5 = Cover + 5 wins (include_cta_slide=False)
                # 5-slide Tue/Thu = Cover + 3 middle + CTA (include_cta_slide=True)
                include_cta = p1_bp.target_slides != 6
                max_middle = 5 if not include_cta else max(2, p1_bp.target_slides - 2)
                chosen_slides = list(plan.feed_post.carousel_slides)[:max_middle]

                extra_photos = try_fetch_original_article_photos(
                    plan.feed_post.source_urls,
                    scratch / "carousel_photos",
                    credit=plan.feed_post.real_photo_credit or "",
                    limit=len(chosen_slides),
                )
                slide_specs: list[dict[str, Any]] = []
                for idx, sl in enumerate(chosen_slides):
                    sl_photo: Path | None = None
                    if idx + 1 < len(extra_photos):
                        sl_photo = extra_photos[idx + 1].path
                    elif sl.photo_query and not local_photo_override:
                        try:
                            wm_list = wikimedia.fetch_photos(
                                [sl.photo_query],
                                scratch / "carousel_wm",
                                count=1,
                                prefix=f"sl{idx}",
                            )
                            if wm_list:
                                sl_photo = wm_list[0].path
                        except Exception:
                            sl_photo = None
                    slide_specs.append(
                        {
                            "badge": sl.badge,
                            "headline": sl.headline,
                            "body": sl.body,
                            "stat_pill": sl.stat_pill,
                            "photo_path": sl_photo,
                        }
                    )
                cta_hl = (
                    "Know someone who *needs* this opportunity?"
                    if "scholarship" in p1_bp.title.lower() or "benefit" in p1_bp.title.lower()
                    else "Which CSR story *inspired* you most?"
                )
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
                )
                p1_type = "carousel"
                p1_files = [p.name for p in p1_paths]
                p1_media_urls = [raw_github_url(f"posts/{d_str}/{p.name}") for p in p1_paths]
                p1_path = p1_paths[0]
            else:
                p1_path = render_photo_post(
                    photo_path=post_media.path,
                    headline=plan.feed_post.headline,
                    body=plan.feed_post.body,
                    source_line="",
                    style=style,
                    out_path=out_dir / "p1.png",
                    tag=plan.feed_post.tag or p1_bp.tag_default,
                )
                p1_paths = [p1_path]
                p1_type = "image"
                p1_files = ["p1.png"]
                p1_media_urls = [raw_github_url(f"posts/{d_str}/p1.png")]

            # 3. Fetch & render 13:00 Midday Quick Card (p2.png, contrasting palette + Wikimedia fallback)
            stage = "rendering 13:00 midday card"
            if local_photo_override:
                p2_media = post_media
            else:
                p2_media = _fetch_photo_with_wikimedia_fallback(
                    real_photo_url=plan.midday_card.real_photo_url,
                    real_photo_credit=plan.midday_card.real_photo_credit,
                    source_urls=plan.midday_card.source_urls,
                    queries=plan.midday_card.pexels_photo_queries,
                    pexels=pexels,
                    wikimedia=wikimedia,
                    dest_dir=scratch / "p2",
                    filename="p2_photo.jpg",
                    fallback_media=post_media,
                )
            p2_path = render_photo_post(
                photo_path=p2_media.path,
                headline=plan.midday_card.headline,
                body=plan.midday_card.body,
                source_line="",
                style=p2_style,
                out_path=out_dir / "p2.png",
                tag=plan.midday_card.tag or p2_bp.tag_default,
            )

            # 4. Render 16:30 Afternoon Interactive Story (story_mid.png)
            stage = "rendering 16:30 interactive story"
            mid_story_photo: Path | None = None
            if not local_photo_override and plan.afternoon_story.pexels_photo_queries:
                try:
                    ms_media = _fetch_photo_with_wikimedia_fallback(
                        real_photo_url=None,
                        real_photo_credit=None,
                        source_urls=[],
                        queries=plan.afternoon_story.pexels_photo_queries,
                        pexels=pexels,
                        wikimedia=wikimedia,
                        dest_dir=scratch / "story_mid",
                        filename="story_mid_photo.jpg",
                        fallback_media=None,
                    )
                    mid_story_photo = ms_media.path
                except Exception:
                    mid_story_photo = None
            elif local_photo_override:
                mid_story_photo = Path(local_photo_override)

            story_mid_path = render_interactive_story(
                tag=plan.afternoon_story.tag or mid_story_bp.tag_default,
                headline=plan.afternoon_story.headline,
                subtext=plan.afternoon_story.subtext,
                options=plan.afternoon_story.options,
                cta_text=plan.afternoon_story.cta_text,
                style=mid_story_style,
                out_path=out_dir / "story_mid.png",
                story_kind=mid_story_bp.story_kind or "poll",
                photo_path=mid_story_photo,
            )

            # 5. Fetch real original photos / clips for 19:00 Reel (with Wikimedia short-keyword fallback!)
            stage = "fetching 19:00 Reel footage"
            if local_reel_media_dir:
                reel_clips: list[DownloadedMedia] = []
                for p in sorted(Path(local_reel_media_dir).iterdir()):
                    if p.suffix.lower() in (".mp4", ".mov", ".jpg", ".jpeg", ".png"):
                        reel_clips.append(
                            DownloadedMedia(
                                path=p,
                                is_photo=p.suffix.lower() in (".jpg", ".jpeg", ".png"),
                                source_id=p.stem,
                                source_label=p.name,
                                source_url="",
                                is_representative=False,
                            )
                        )
                if not reel_clips:
                    raise RuntimeError(f"No media found in {local_reel_media_dir}")
            else:
                reel_dir = scratch / "reel"
                reel_clips = try_fetch_original_article_photos(
                    plan.reel.source_urls, reel_dir, credit=plan.reel.source_label, limit=4
                )
                remaining = max(0, 6 - len(reel_clips))
                if remaining > 0 and pexels.api_key:
                    try:
                        reel_clips.extend(
                            pexels.fetch_reel_clips(plan.reel.pexels_video_queries, reel_dir, count=remaining)
                        )
                    except Exception:
                        pass
                remaining = max(0, 6 - len(reel_clips))
                if remaining > 0:
                    try:
                        reel_clips.extend(
                            wikimedia.fetch_photos(
                                plan.reel.pexels_video_queries,
                                reel_dir,
                                count=remaining,
                                prefix="wm_reel",
                            )
                        )
                    except Exception:
                        pass
                remaining = max(0, 6 - len(reel_clips))
                if remaining > 0:
                    try:
                        reel_clips.extend(
                            wikimedia.fetch_photos(
                                list(_SAFE_WIKIMEDIA_SHORT_KEYWORDS),
                                reel_dir,
                                count=remaining,
                                prefix="wm_safe",
                            )
                        )
                    except Exception:
                        pass
                if not reel_clips:
                    # Last-resort safety net: reuse already-downloaded real kit photos so build never crashes
                    reel_clips = [post_media, p2_media]

            # 6. Generate VO (ElevenLabs eleven_v4, 2 takes) or fallback
            stage = "generating ElevenLabs voiceover"
            if skip_voiceover:
                vo = VoiceoverResult(
                    mp3_path=None,
                    duration_s=21.0,
                    word_timings=[],
                    voice_name=plan.reel.voice_key,
                    voice_id="",
                    takes_generated=0,
                    picked_note="Skipped VO by CLI flag (captions-only with music bed).",
                )
            else:
                vo = generate_voiceover(plan.reel.vo_script, plan.reel.voice_key, vo_dir, takes=2)

            # 7. Pick non-repeating music bed (7-day window) & render 19:00 Reel (18-28s)
            stage = "rendering 19:00 Reel video"
            bed = pick_music_bed(plan.reel.music_mood, history["music_beds"])
            bed_id = str(bed["id"])
            bed_label = str(bed["label"])

            total_dur, end_start, shots, phrases, counters, name_window = _align_phrases_and_shots(plan, vo, reel_clips)
            reel_spec = ReelSpec(
                total_duration=total_dur,
                end_card_start=end_start,
                tag_pill=plan.reel.tag_pill or reel_bp.tag_default,
                representative_label="",
                hook_lines=plan.reel.hook_lines,
                hook_end=1.8,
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
            )
            reel_mp4, reel_cover = render_reel(reel_spec, style, out_dir / "reel.mp4", out_dir / "reel_cover.png")

            # 8. Render 20:30 NEW REEL Story framing reel_cover.png
            stage = "rendering 20:30 NEW REEL Story card"
            story_path = render_story_card(
                preview_image_path=reel_cover,
                style=style,
                out_path=out_dir / "story.png",
                pill_label="NEW REEL",
                cta_text="Tap our profile to watch",
            )

        # 9. Automated QC verification
        stage = "running automated QC & writing manifests"
        p1_im = Image.open(p1_path)
        p2_im = Image.open(p2_path)
        sm_im = Image.open(story_mid_path)
        st_im = Image.open(story_path)
        reel_qc = probe_video_qc(reel_mp4)
        qc_summary = {
            "p1": {"width": p1_im.width, "height": p1_im.height, "slides": len(p1_paths), "type": p1_type},
            "p2": {"width": p2_im.width, "height": p2_im.height, "type": "image"},
            "story_mid": {"width": sm_im.width, "height": sm_im.height, "kind": mid_story_bp.story_kind},
            "story": {"width": st_im.width, "height": st_im.height},
            "reel": reel_qc,
        }

        # 10. Write batch.json (preserves 60d/30d/7d deduplication across both 09:00 and 13:00 posts + Reel)
        matrix_summary = [
            {"id": bp.id, "slot": bp.slot, "title": bp.title, "category": bp.category, "voice_style": bp.voice_style}
            for bp in get_daily_matrix_for_date(target_date)
        ]
        batch_doc: dict[str, Any] = {
            "date": d_str,
            "weekday": target_date.strftime("%A"),
            "series": f"{style.name} ({style.panel_hex} / {style.pill_hex})",
            "slot_matrix": matrix_summary,
            "posting": "auto-publish dynamically every 30m at 09:00 / 13:00 / 16:30 / 19:00 / 20:30 IST unless held (see publish.json)",
            "status": "kit ready",
            "posts": [
                {
                    "id": "p1",
                    "time": p1_bp.slot,
                    "format": "carousel" if p1_type == "carousel" else "hero",
                    "category": p1_bp.category,
                    "voice_style": p1_bp.voice_style,
                    "pillar": p1_bp.pillar,
                    "tag": plan.feed_post.tag,
                    "headline": plan.feed_post.headline,
                    "body": plan.feed_post.body,
                    "person": plan.feed_post.person,
                    "place": plan.feed_post.place,
                    "programme": plan.feed_post.programme,
                    "facts": plan.feed_post.facts,
                    "organization_handles": plan.feed_post.organization_handles,
                    "source": plan.feed_post.source_label,
                    "source_urls": plan.feed_post.source_urls,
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
                            "representative": post_media.is_representative,
                        }
                    ],
                },
                {
                    "id": "p2",
                    "time": p2_bp.slot,
                    "format": "card",
                    "category": p2_bp.category,
                    "voice_style": p2_bp.voice_style,
                    "pillar": p2_bp.pillar,
                    "tag": plan.midday_card.tag,
                    "headline": plan.midday_card.headline,
                    "body": plan.midday_card.body,
                    "person": plan.midday_card.person,
                    "place": plan.midday_card.place,
                    "programme": plan.midday_card.programme,
                    "facts": plan.midday_card.facts,
                    "organization_handles": plan.midday_card.organization_handles,
                    "source": plan.midday_card.source_label,
                    "source_urls": plan.midday_card.source_urls,
                    "caption": plan.midday_card.caption,
                    "files": ["p2.png"],
                    "media": [raw_github_url(f"posts/{d_str}/p2.png")],
                    "photos": [
                        {
                            "page": 1,
                            "source": p2_media.source_label,
                            "id": p2_media.source_id,
                            "url": p2_media.source_url,
                            "representative": p2_media.is_representative,
                        }
                    ],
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
                "category": reel_bp.category,
                "voice_style": reel_bp.voice_style,
                "file": "reel.mp4",
                "media": raw_github_url(f"posts/{d_str}/reel.mp4"),
                "cover": "reel_cover.png",
                "duration_s": reel_qc["duration_s"],
                "engine": "automation/reel_renderer.py",
                "topic": plan.reel.topic,
                "hook": " ".join(plan.reel.hook_lines[:2]),
                "facts": plan.reel.facts,
                "organization_handles": plan.reel.organization_handles,
                "source_urls": plan.reel.source_urls,
                "voiceover": {
                    "voice": f"{vo.voice_name} ({vo.voice_id})",
                    "why": plan.reel.voice_reason,
                    "picked": vo.picked_note,
                    "file": str(vo.mp3_path.relative_to(MEDIA_DIR.parent)) if vo.mp3_path else None,
                    "script": plan.reel.vo_script,
                },
                "music_bed_id": bed_id,
                "music": bed_label,
                "footage": [c.source_label for c in reel_clips],
                "caption": plan.reel.caption,
            },
            "story": {
                "time": reel_story_bp.slot,
                "category": reel_story_bp.category,
                "file": "story.png",
                "media": raw_github_url(f"posts/{d_str}/story.png"),
                "what": "Reel cover framed on series colour with NEW REEL pill",
            },
            "qc": qc_summary,
        }
        (out_dir / "batch.json").write_text(json.dumps(batch_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # 11. Write publish.json with all 5 dynamic IST slots (consumed by automation/publish.py every 30m)
        pub_doc: dict[str, Any] = {
            "date": d_str,
            "timezone": "Asia/Kolkata",
            "rule": (
                "Publisher checks dynamically every 30 minutes (0,30 * * * *) and posts every item whose "
                "slot time is now or earlier today (IST) and whose status is 'planned'. 'hold' = do not post."
            ),
            "page_lock": {
                "instagram_user_id": LOCKED_IG_USER_ID,
                "facebook_page_id": LOCKED_FB_PAGE_ID,
            },
            "items": [
                {
                    "id": "p1",
                    "slot": p1_bp.slot,
                    "publish_at": p1_bp.slot,
                    "category": p1_bp.category,
                    "type": p1_type,
                    "networks": ["instagram", "facebook"],
                    "media": p1_media_urls,
                    "caption": plan.feed_post.caption,
                    "ai_generated": False,
                    "status": "planned",
                },
                {
                    "id": "p2",
                    "slot": p2_bp.slot,
                    "publish_at": p2_bp.slot,
                    "category": p2_bp.category,
                    "type": "image",
                    "networks": ["instagram", "facebook"],
                    "media": [raw_github_url(f"posts/{d_str}/p2.png")],
                    "caption": plan.midday_card.caption,
                    "ai_generated": False,
                    "status": "planned",
                },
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
                    "status": "planned",
                },
                {
                    "id": "reel",
                    "slot": reel_bp.slot,
                    "publish_at": reel_bp.slot,
                    "category": reel_bp.category,
                    "type": "reel",
                    "networks": ["instagram", "facebook"],
                    "media": [raw_github_url(f"posts/{d_str}/reel.mp4")],
                    "cover": raw_github_url(f"posts/{d_str}/reel_cover.png"),
                    "cover_offset_ms": 1000,
                    "share_to_feed": True,
                    "caption": plan.reel.caption,
                    "ai_generated": False,
                    "status": "planned",
                },
                {
                    "id": "story",
                    "slot": reel_story_bp.slot,
                    "publish_at": reel_story_bp.slot,
                    "category": reel_story_bp.category,
                    "type": "story",
                    "networks": ["instagram", "facebook"],
                    "media": [raw_github_url(f"posts/{d_str}/story.png")],
                    "caption": "",
                    "ai_generated": False,
                    "status": "planned",
                },
            ],
        }
        if plan.feed_post.single_source_warning:
            pub_doc["note"] = "p1 rests on a single source; owner alerted in review guide and can hold 'p1'."

        (out_dir / "publish.json").write_text(json.dumps(pub_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # 12. Write POST_GUIDE.md
        _write_post_guide(target_date, plan, pub_doc, vo, bed_label, qc_summary, out_dir / "POST_GUIDE.md")

        # 13. Notify owner for review before 08:30 IST
        if send_alerts:
            guide_url = blob_github_url(f"posts/{d_str}/POST_GUIDE.md")
            p1_fmt = f"Carousel ({len(p1_paths)} slides)" if p1_type == "carousel" else "Post"
            lines = [
                f"Day: {target_date.strftime('%A')} · 5 varied slots (zero category repeats)",
                f"{p1_bp.slot} {p1_bp.title} ({p1_fmt}): {plan.feed_post.headline.replace('*', '')}",
                f"{p2_bp.slot} {p2_bp.title}: {plan.midday_card.headline.replace('*', '')}",
                f"{mid_story_bp.slot} {mid_story_bp.title}: {plan.afternoon_story.headline.replace('*', '')}",
                f"{reel_bp.slot} {reel_bp.title} ({reel_qc['duration_s']} s, {vo.voice_name}): {plan.reel.topic}",
                f"{reel_story_bp.slot} {reel_story_bp.title}: NEW REEL card",
            ]
            if plan.feed_post.single_source_warning:
                lines.append("⚠️ Single-source warning on 09:00 post — review before 08:30 IST.")
            lines.append(f"Review guide: {guide_url}")
            lines.append("Auto-publishes on schedule unless held via Telegram /hold or GitHub Actions.")
            send_notification(
                f"Daily 5-slot kit ready for @theimpactstory ({d_str}) — review by 08:30 IST",
                lines,
                level="success",
            )
        return out_dir
    except Exception as exc:
        if send_alerts:
            send_failure_alert(
                f"Daily kit build FAILED for @theimpactstory ({d_str})",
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
