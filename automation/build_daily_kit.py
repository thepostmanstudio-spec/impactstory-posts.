"""Daily kit builder for @theimpactstory (runs at ~17:10 IST to prepare tomorrow's posts).

Produces for posts/<YYYY-MM-DD>/:
- p1.png          (09:00 Feed Post, 1080x1440 portrait, series-coloured)
- reel.mp4        (19:00 VO-first Reel, 1080x1920 @ 30fps, -15 LUFS)
- reel_cover.png  (19:00 Reel cover extracted at 1.0 s)
- story.png       (21:00 Story framing the Reel cover, 1080x1920)
- batch.json      (Full editorial + media + QC metadata for deduplication & audit)
- publish.json    (Auto-publisher manifest with page_lock and hourly slots)
- POST_GUIDE.md   (Owner review sheet with raw links & captions)

Usage:
    python3 -m automation.build_daily_kit                      # builds tomorrow (IST)
    python3 -m automation.build_daily_kit --date 2026-12-24
    python3 -m automation.build_daily_kit --date 2026-12-24 --plan-json /path/to/plan.json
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
    get_series_for_date,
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
from automation.post_renderer import render_carousel_deck, render_photo_post, render_story_card
from automation.reel_renderer import CounterSpec, PhraseSpec, ReelSpec, ShotSpec, probe_video_qc, render_reel
from automation.research import DailyKitPlan, research_daily_kit

_clean_caption = clean_caption


def _align_phrases_and_shots(
    plan: DailyKitPlan,
    vo: VoiceoverResult,
    clips: list[DownloadedMedia],
    vo_offset: float = 0.3,
) -> tuple[float, float, list[ShotSpec], list[PhraseSpec], list[CounterSpec], tuple[float, float]]:
    """Compute crisp timings for shots, captions, counters, and name card aligned to VO."""
    speech_dur = max(18.0, min(27.2, vo.duration_s))
    end_card_start = round(vo_offset + speech_dur + 0.45, 2)
    total_dur = round(min(30.0, max(22.0, end_card_start + 2.2)), 2)
    end_card_start = round(total_dur - 2.2, 2)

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

    # Shot timeline: cut every ~2.2-3.8 seconds across total_dur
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

    # Hook card: 0.0 .. 2.3s; Name card: 2.5 .. 5.6s; Counters spread from 6.0 .. end_card_start - 2.8s
    name_window = (2.5, min(5.6, end_card_start - 3.5))
    counters: list[CounterSpec] = []
    if plan.reel.counters:
        c_start = name_window[1] + 0.4
        c_end_limit = max(c_start + 3.0, end_card_start - 2.6)
        c_span = (c_end_limit - c_start) / len(plan.reel.counters)
        for idx, c in enumerate(plan.reel.counters):
            a = round(c_start + idx * c_span, 2)
            b = round(min(c_end_limit, a + max(2.4, c_span - 0.25)), 2)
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
    p1_item = pub_doc["items"][0]
    p1_urls = p1_item.get("media", [raw_github_url(f"posts/{d_str}/p1.png")])
    is_carousel = p1_item.get("type") == "carousel" and len(p1_urls) > 1
    p1_type_label = f"Carousel ({len(p1_urls)} slides)" if is_carousel else "Post (1 image)"
    p1_files_md = " · ".join(f"[{Path(u).name}]({u})" for u in p1_urls)
    reel_url = raw_github_url(f"posts/{d_str}/reel.mp4")
    cover_url = raw_github_url(f"posts/{d_str}/reel_cover.png")
    story_url = raw_github_url(f"posts/{d_str}/story.png")

    single_note = (
        "\n**Warning:** Single source only — reply or run the `Hold Item` workflow if you want to skip 09:00.\n"
        if plan.feed_post.single_source_warning
        else ""
    )
    eng_list = " · ".join(f"{i}. {acc}" for i, acc in enumerate(plan.engagement_accounts[:10], start=1))

    md = f"""# Posting kit — {nice_date} (auto-publishes unless held)

Everything goes live automatically on Instagram **@theimpactstory** and Facebook Page **The Impact Story** via GitHub Actions (`HH:03` IST). To stop any item before its slot, run the **Hold / Resume Post** workflow in GitHub Actions or set `"status": "hold"` in `posts/{d_str}/publish.json`.

| Time (IST) | Type | Item |
|---|---|---|
| 09:00 | {p1_type_label} | {plan.feed_post.headline.replace('*', '')} |
| 19:00 | Reel ({qc_summary['reel']['duration_s']} s) | {plan.reel.topic} |
| 21:00 | Story | NEW REEL card |

## 1) 09:00 · Instagram + Facebook · {p1_type_label} — {plan.feed_post.tag}
**Files:** {p1_files_md}
{single_note}
**Caption:**
```text
{plan.feed_post.caption}
```
**Sources:** {', '.join(plan.feed_post.source_urls)}
**Settings:** AI label **OFF** (real photo).

## 2) 19:00 · Instagram + Facebook · Reel ({qc_summary['reel']['duration_s']} s)
**File:** [reel.mp4]({reel_url}) · **Cover:** [reel_cover.png]({cover_url})
**Voiceover:** {vo.voice_name} (`{vo.voice_id}`) — {vo.picked_note}
**Music:** {bed_label} (non-AI, sidechain-ducked). Add music in app: **NO**.

**Caption:**
```text
{plan.reel.caption}
```
**Sources:** {', '.join(plan.reel.source_urls)}
**Settings:** AI label **OFF** (real footage). Share to feed: **ON**.

## 3) 21:00 · Instagram + Facebook · Story
**File:** [story.png]({story_url}) — Reel cover framed on series colour with `NEW REEL` pill.

## Automated QC
- **Post:** {qc_summary['p1']['width']}x{qc_summary['p1']['height']} PNG ({qc_summary['p1'].get('slides', 1)} slide(s))
- **Reel:** {qc_summary['reel']['width']}x{qc_summary['reel']['height']} @ {qc_summary['reel']['fps']} fps, {qc_summary['reel']['duration_s']} s, {qc_summary['reel']['size_mb']} MB, audio={qc_summary['reel']['has_audio']}
- **Story:** {qc_summary['story']['width']}x{qc_summary['story']['height']} PNG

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
    """Build all assets and metadata files for target_date inside posts/<YYYY-MM-DD>/."""
    d_str = target_date.isoformat()
    style = get_series_for_date(target_date)
    stage = "initializing"

    try:
        stage = "loading recent history"
        history = load_recent_history(target_date)

        # 1. Research or load plan
        stage = "researching daily stories via Gemini"
        if plan_json_path:
            plan = DailyKitPlan.model_validate_json(Path(plan_json_path).read_text(encoding="utf-8"))
        else:
            plan = research_daily_kit(target_date, history["topics"])

        # Sanitize captions per owner rule (23 Dec 2026: no Source/Representative lines)
        plan.feed_post.caption = _clean_caption(plan.feed_post.caption)
        plan.reel.caption = _clean_caption(plan.reel.caption)

        out_dir = POSTS_DIR / d_str
        out_dir.mkdir(parents=True, exist_ok=True)
        vo_dir = MEDIA_DIR / d_str

        with tempfile.TemporaryDirectory(prefix=f"impactstory_build_{d_str}_") as td:
            scratch = Path(td)
            pexels = PexelsClient(excluded_ids=history["media_ids"])
            wikimedia = WikimediaCommonsClient(excluded_ids=history["media_ids"])

            # 2. Fetch actual original photo first (real_photo_url -> article og:image -> Pexels if key -> Wikimedia Commons)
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
                post_media = try_download_primary_photo(
                    plan.feed_post.real_photo_url, scratch, plan.feed_post.real_photo_credit
                )
                if post_media is None:
                    post_media = try_fetch_original_article_photo(
                        plan.feed_post.source_urls, scratch, plan.feed_post.real_photo_credit
                    )
                if post_media is None and pexels.api_key:
                    try:
                        post_media = pexels.fetch_photo(plan.feed_post.pexels_photo_queries, scratch)
                    except Exception:
                        post_media = None
                if post_media is None:
                    post_media = wikimedia.fetch_photo(plan.feed_post.pexels_photo_queries, scratch)

            # Owner rule (23 Dec 2026): never render Source or Representative lines on post images/slides
            stage = "rendering 09:00 feed post / carousel"
            is_carousel = style.post_format == "carousel" and len(plan.feed_post.carousel_slides) >= 2
            if is_carousel:
                # Fetch extra authentic photos from source articles for middle slides if available
                extra_photos = try_fetch_original_article_photos(
                    plan.feed_post.source_urls,
                    scratch / "carousel_photos",
                    credit=plan.feed_post.real_photo_credit or "",
                    limit=len(plan.feed_post.carousel_slides),
                )
                slide_specs: list[dict[str, Any]] = []
                for idx, sl in enumerate(plan.feed_post.carousel_slides):
                    sl_photo: Path | None = None
                    if idx + 1 < len(extra_photos):
                        sl_photo = extra_photos[idx + 1].path
                    elif sl.photo_query and not local_photo_override:
                        try:
                            wm_list = wikimedia.fetch_photos([sl.photo_query], scratch / "carousel_wm", count=1, prefix=f"sl{idx}")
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
                    if "scholarship" in style.name.lower() or "benefit" in style.name.lower()
                    else "Which CSR story *inspired* you most?"
                )
                p1_paths = render_carousel_deck(
                    cover_photo_path=post_media.path,
                    cover_headline=plan.feed_post.headline,
                    cover_body=plan.feed_post.body,
                    slides=slide_specs,
                    style=style,
                    out_dir=out_dir,
                    tag=plan.feed_post.tag,
                    cta_headline=cta_hl,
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
                    tag=plan.feed_post.tag,
                )
                p1_paths = [p1_path]
                p1_type = "image"
                p1_files = ["p1.png"]
                p1_media_urls = [raw_github_url(f"posts/{d_str}/p1.png")]

            # 3. Fetch real original photos / clips for 19:00 Reel (works with zero Pexels key!)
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
                    reel_clips.extend(
                        wikimedia.fetch_photos(plan.reel.pexels_video_queries, reel_dir, count=remaining, prefix="wm_reel")
                    )
                if not reel_clips:
                    raise RuntimeError("Failed to fetch any original or Wikimedia photos/clips for Reel.")

            # 4. Generate VO (ElevenLabs eleven_v4, 2 takes) or fallback
            stage = "generating ElevenLabs voiceover"
            if skip_voiceover:
                vo = VoiceoverResult(
                    mp3_path=None,
                    duration_s=23.5,
                    word_timings=[],
                    voice_name=plan.reel.voice_key,
                    voice_id="",
                    takes_generated=0,
                    picked_note="Skipped VO by CLI flag (captions-only with music bed).",
                )
            else:
                vo = generate_voiceover(plan.reel.vo_script, plan.reel.voice_key, vo_dir, takes=2)

            # 5. Pick non-repeating music bed (7-day window) & render Reel
            stage = "rendering 19:00 Reel video"
            bed = pick_music_bed(plan.reel.music_mood, history["music_beds"])
            bed_id = str(bed["id"])
            bed_label = str(bed["label"])

            total_dur, end_start, shots, phrases, counters, name_window = _align_phrases_and_shots(plan, vo, reel_clips)
            reel_spec = ReelSpec(
                total_duration=total_dur,
                end_card_start=end_start,
                tag_pill=plan.reel.tag_pill,
                representative_label="",
                hook_lines=plan.reel.hook_lines,
                hook_end=2.3,
                name_card_title=plan.reel.name_card_title,
                name_card_subtitle=plan.reel.name_card_subtitle,
                name_card_window=name_window,
                counters=counters,
                phrases=phrases,
                shots=shots,
                music_bed_id=bed_id,
                end_credit="",
                vo_path=str(vo.mp3_path) if vo.mp3_path else None,
                vo_offset=0.3,
                cover_at=1.0,
            )
            reel_mp4, reel_cover = render_reel(reel_spec, style, out_dir / "reel.mp4", out_dir / "reel_cover.png")

            # 6. Render 20:00 Story framing reel_cover.png
            stage = "rendering 20:00 Story card"
            story_path = render_story_card(
                preview_image_path=reel_cover,
                style=style,
                out_path=out_dir / "story.png",
                pill_label="NEW REEL",
                cta_text="Tap our profile to watch",
            )

        # 7. Automated QC verification
        stage = "running automated QC & writing manifests"
        p1_im = Image.open(p1_path)
        st_im = Image.open(story_path)
        reel_qc = probe_video_qc(reel_mp4)
        qc_summary = {
            "p1": {"width": p1_im.width, "height": p1_im.height, "slides": len(p1_paths), "type": p1_type},
            "story": {"width": st_im.width, "height": st_im.height},
            "reel": reel_qc,
        }

        # 8. Write batch.json (preserves compatibility with 60d/30d/7d history deduplication)
        batch_doc: dict[str, Any] = {
            "date": d_str,
            "weekday": target_date.strftime("%A"),
            "series": f"{style.name} ({style.panel_hex} / {style.pill_hex})",
            "posting": "auto-publish at 09:03 / 19:03 / 20:03 IST unless held (see publish.json)",
            "status": "kit ready",
            "posts": [
                {
                    "id": "p1",
                    "time": "09:00",
                    "format": "carousel" if p1_type == "carousel" else "hero",
                    "pillar": style.pillar,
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
                }
            ],
            "reel_today": {
                "time": "19:00",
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
                "time": "20:00",
                "file": "story.png",
                "media": raw_github_url(f"posts/{d_str}/story.png"),
                "what": "Reel cover framed on series colour with NEW REEL pill",
            },
            "qc": qc_summary,
        }
        (out_dir / "batch.json").write_text(json.dumps(batch_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # 9. Write publish.json (exact schema consumed by automation/publish.py)
        pub_doc: dict[str, Any] = {
            "date": d_str,
            "timezone": "Asia/Kolkata",
            "rule": (
                "Publisher runs at HH:03 IST and posts every item whose slot time is now or earlier today "
                "and whose status is 'planned'. 'hold' = do not post. All slots are on the hour."
            ),
            "page_lock": {
                "instagram_user_id": LOCKED_IG_USER_ID,
                "facebook_page_id": LOCKED_FB_PAGE_ID,
            },
            "items": [
                {
                    "id": "p1",
                    "slot": "09:00",
                    "publish_at": "09:03",
                    "type": p1_type,
                    "networks": ["instagram", "facebook"],
                    "media": p1_media_urls,
                    "caption": plan.feed_post.caption,
                    "ai_generated": False,
                    "status": "planned",
                },
                {
                    "id": "reel",
                    "slot": "19:00",
                    "publish_at": "19:03",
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
                    "slot": "20:00",
                    "publish_at": "20:03",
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

        # 10. Write POST_GUIDE.md
        _write_post_guide(target_date, plan, pub_doc, vo, bed_label, qc_summary, out_dir / "POST_GUIDE.md")

        # 11. Notify owner for review before 08:30 IST
        if send_alerts:
            guide_url = blob_github_url(f"posts/{d_str}/POST_GUIDE.md")
            p1_fmt = f"Carousel ({len(p1_paths)} slides)" if p1_type == "carousel" else "Post"
            story_slot = pub_doc["items"][2]["slot"]
            lines = [
                f"Series: {target_date.strftime('%A')} · {style.name}",
                f"09:00 {p1_fmt} ({plan.feed_post.tag}): {plan.feed_post.headline.replace('*', '')}",
                f"19:00 Reel ({reel_qc['duration_s']} s, {vo.voice_name}): {plan.reel.topic}",
                f"{story_slot} Story: NEW REEL card",
            ]
            if plan.feed_post.single_source_warning:
                lines.append("⚠️ Single-source warning on 09:00 post — review before 08:30 IST.")
            lines.append(f"Review guide: {guide_url}")
            lines.append("Auto-publishes on schedule unless held via 'Hold or Resume Post' workflow.")
            send_notification(
                f"Daily kit ready for @theimpactstory ({d_str}) — review by 08:30 IST",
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
