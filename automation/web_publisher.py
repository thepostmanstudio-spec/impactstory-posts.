"""Automated Website Publishing Engine for @theimpactstory (Native Web Journalism + IG-to-Web Section).

Runs automatically inside automation/build_daily_kit.py (and standalone via CLI):
  python -m automation.web_publisher --date 2026-12-30

Produces & maintains inside this repository (served live via GitHub Raw / jsDelivr CDN):
  - website/articles/<date>-<slug>.json  (original long-form web-native articles — NOT IG captions)
  - website/media/<date>/<slug>_hero.jpg (clean, un-texted raw hero photography for web reading)
  - website/feed.json                    (live JSON feed consumed by the @theimpactstory website)

Strict separation:
  1. `web_articles`: Full original editorial web articles (multi-section journalism, read time,
     key highlights, verified impact metrics, primary sources, clean un-texted photography).
  2. `instagram_converted`: Dedicated "From @theimpactstory Instagram" section converting daily IG
     carousels, posts, and 9:16 Reels cleanly into web-friendly cards (hashtags separated, clean prose,
     native web gallery/video URLs).
  3. Zero Better India attribution (`assert_no_competitor_attribution`) & strict `@theimpactstory`
     isolation (`assert_impact_story_only`).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from automation.config import POSTS_DIR, REPO_ROOT, raw_github_url
from automation.impact_story_rules import (
    SEGMENTS,
    assert_impact_story_only,
    assert_no_competitor_attribution,
    get_segment_spec,
    infer_segment_key,
    is_competitor_text,
    is_competitor_url,
)

WEBSITE_DIR = REPO_ROOT / "website"
WEB_ARTICLES_DIR = WEBSITE_DIR / "articles"
WEB_MEDIA_DIR = WEBSITE_DIR / "media"
WEB_FEED_PATH = WEBSITE_DIR / "feed.json"

LOCKED_CATEGORIES: tuple[str, ...] = (
    "CHANGEMAKERS",
    "PRO_PLANET",
    "CSR_IMPACT",
    "GROUND_REPORT",
    "EXPLAINER",
    "IMPACT_CRAFT",
)


def _slugify(text: str, max_len: int = 56) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (clean[:max_len].rstrip("-")) or "impact-story"


def _strip_markup(text: str) -> str:
    return " ".join((text or "").replace("*", "").split()).strip()


def _split_caption_and_hashtags(caption: str) -> tuple[str, list[str]]:
    """Convert an Instagram caption into clean web prose + structured tag list."""
    raw = (caption or "").strip()
    tags = [m.lstrip("#") for m in re.findall(r"#([A-Za-z0-9_]+)", raw)]
    # Remove trailing hashtag lines and inline #hashtags for clean web copy
    lines = []
    for ln in raw.splitlines():
        stripped = ln.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        cleaned = re.sub(r"\s*#[A-Za-z0-9_]+", "", stripped).strip()
        if cleaned:
            lines.append(cleaned)
    prose = "\n\n".join(lines).strip()
    # Deduplicate tags preserving order
    seen: set[str] = set()
    uniq_tags: list[str] = []
    for t in tags:
        low = t.lower()
        if low not in seen and not is_competitor_text(t):
            seen.add(low)
            uniq_tags.append(t)
    return prose, uniq_tags


def _save_clean_web_hero(src_photo: str | Path | None, date_str: str, slug: str) -> str:
    """Save a crisp 16:9 / 3:2 clean raw JPEG hero image under website/media/<date>/ and return its raw GitHub URL."""
    if not src_photo:
        return ""
    p = Path(src_photo)
    if not p.is_file():
        return ""
    dest_dir = WEB_MEDIA_DIR / date_str
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{slug}_hero.jpg"
    try:
        with Image.open(p) as im:
            rgb = im.convert("RGB")
            # Resize gently to max 1600px wide for fast web loading without losing sharpness
            if rgb.width > 1600:
                new_h = int(round(rgb.height * (1600.0 / rgb.width)))
                rgb = rgb.resize((1600, new_h), Image.Resampling.LANCZOS)
            rgb.save(dest, format="JPEG", quality=88, optimize=True)
        return raw_github_url(f"website/media/{date_str}/{dest.name}")
    except Exception:
        shutil.copy2(p, dest)
        return raw_github_url(f"website/media/{date_str}/{dest.name}")


def _estimate_read_minutes(sections: list[dict[str, str]], lead: str) -> int:
    words = len((lead or "").split()) + sum(len((s.get("body") or "").split()) for s in sections)
    return max(2, int(round(words / 180.0)) + 1)


def _generate_longform_with_gemini(
    *,
    topic_headline: str,
    city: str,
    state: str,
    category: str,
    person: str,
    supporter: str,
    facts: list[str],
    source_name: str,
    source_urls: list[str],
) -> dict[str, Any] | None:
    """Generate a rich, original web-native long-form editorial article via Gemini (Paid -> Free key fallback)."""
    from automation.gemini_client import has_any_gemini_key, run_with_gemini_keys

    if not has_any_gemini_key():
        return None
    try:
        from google import genai

        model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip()
        facts_blob = "\n".join(f"- {f}" for f in facts if f)
        prompt = (
            "You are the Senior Web Editor for The Impact Story (@theimpactstory), an Indian CSR, NGO, and "
            "grassroots community impact digital publication.\n"
            "Write a COMPLETELY ORIGINAL, WEB-NATIVE EDITORIAL ARTICLE (NOT an Instagram caption, NO hashtags, "
            "NO social-media emojis, NO 'link in bio', NEVER mention 'The Better India').\n"
            "Language: Clean, natural, authoritative English only — strictly no Hindi or Hinglish terms anywhere.\n"
            "Stick STRICTLY to the verified facts below — do NOT invent statistics, dates, or quotes.\n\n"
            f"Category: {category}\n"
            f"Location: {city}, {state}\n"
            f"Core Person / Community: {person}\n"
            f"Supporting Organization / NGO / CSR: {supporter}\n"
            f"Story Seed: {topic_headline}\n"
            f"Verified Facts:\n{facts_blob}\n"
            f"Primary Source: {source_name} ({', '.join(source_urls[:2])})\n\n"
            "Return STRICT JSON ONLY with this exact schema:\n"
            "{\n"
            '  "headline": "Crisp newspaper-grade web headline (10-16 words)",\n'
            '  "subheadline": "Compelling 1-sentence editorial dek summarizing why this matters",\n'
            '  "lead_paragraph": "Engaging 2-3 sentence opening paragraph anchored in person & place",\n'
            '  "key_highlights": ["Point 1 (<=25 words)", "Point 2 (<=25 words)", "Point 3 (<=25 words)", "Point 4 (<=25 words)"],\n'
            '  "sections": [\n'
            '    {"heading": "The Challenge on the Ground", "body": "2-3 crisp sentences"},\n'
            '    {"heading": "How the Initiative Works", "body": "2-3 crisp sentences"},\n'
            '    {"heading": "Verified Impact & Road Ahead", "body": "2-3 crisp sentences"}\n'
            "  ],\n"
            '  "impact_metrics": [{"value": "short stat", "label": "short label"}],\n'
            '  "tags": ["Tag1", "Tag2", "Tag3", "Tag4"]\n'
            "}"
        )

        def _invoke(api_key: str, _tier: str):
            client = genai.Client(api_key=api_key, http_options={"timeout": 45_000})
            return client.models.generate_content(model=model, contents=prompt)

        resp = run_with_gemini_keys(_invoke, context="web_publisher")
        raw = (getattr(resp, "text", "") or "").strip()
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        if not parsed.get("headline") or not parsed.get("sections"):
            return None
        return parsed
    except Exception:
        return None


def _build_deterministic_web_article(
    *,
    date_str: str,
    headline: str,
    body: str,
    city: str,
    state: str,
    category: str,
    person: str,
    supporter: str,
    programme: str,
    facts: list[str],
    source_name: str,
    source_urls: list[str],
    photo_credit: str,
    hero_image_url: str,
    featured: bool = False,
) -> dict[str, Any]:
    """Create a clean, structured web-native editorial article (Gemini-enriched when online, deterministic fallback otherwise)."""
    seg = get_segment_spec(category)
    clean_urls = [u for u in (source_urls or []) if u and not is_competitor_url(u)]
    clean_facts = [_strip_markup(f) for f in (facts or []) if _strip_markup(f) and not is_competitor_text(f)]
    clean_source = source_name if (source_name and not is_competitor_text(source_name)) else "Primary Organization Report"
    clean_credit = photo_credit if (photo_credit and not is_competitor_text(photo_credit)) else clean_source

    ai_doc = _generate_longform_with_gemini(
        topic_headline=_strip_markup(headline),
        city=city,
        state=state,
        category=seg.badge,
        person=person,
        supporter=supporter,
        facts=clean_facts or [_strip_markup(body)],
        source_name=clean_source,
        source_urls=clean_urls,
    )

    if ai_doc:
        web_headline = _strip_markup(str(ai_doc.get("headline") or headline))
        subheadline = _strip_markup(str(ai_doc.get("subheadline") or body))
        lead = _strip_markup(str(ai_doc.get("lead_paragraph") or body))
        highlights = [_strip_markup(str(x)) for x in (ai_doc.get("key_highlights") or []) if _strip_markup(str(x))][:4]
        sections = [
            {"heading": _strip_markup(str(s.get("heading") or "")), "body": _strip_markup(str(s.get("body") or ""))}
            for s in (ai_doc.get("sections") or [])
            if isinstance(s, dict) and s.get("body")
        ]
        metrics = [
            {"value": _strip_markup(str(x.get("value") or "")), "label": _strip_markup(str(x.get("label") or ""))}
            for x in (ai_doc.get("impact_metrics") or [])
            if isinstance(x, dict) and x.get("value")
        ][:3]
        tags = [_strip_markup(str(t)) for t in (ai_doc.get("tags") or []) if _strip_markup(str(t))][:6]
    else:
        web_headline = _strip_markup(headline)
        subheadline = _strip_markup(body)
        loc_str = f"{city}, {state}" if (city and state) else (city or state or "India")
        lead = (
            f"In {loc_str}, {person or 'local community leaders'} — supported by {supporter or 'partner organizations'} — "
            f"are demonstrating how focused grassroots execution creates measurable, lasting change. {_strip_markup(body)}"
        )
        highlights = clean_facts[:4] if clean_facts else [_strip_markup(body)]
        f1 = clean_facts[0] if len(clean_facts) > 0 else _strip_markup(body)
        f2 = clean_facts[1] if len(clean_facts) > 1 else f"Backed by {supporter or 'local partners'}, {programme or 'this initiative'} connects communities directly with practical resources."
        f3 = " ".join(clean_facts[2:4]) if len(clean_facts) > 2 else f"Verified primary records from {clean_source} highlight consistent on-ground progress across {loc_str}."
        sections = [
            {"heading": "The Reality on the Ground", "body": f1},
            {"heading": "How the Initiative Works", "body": f2},
            {"heading": "Verified Impact & Why It Matters", "body": f3},
        ]
        metrics = []
        tags = [x for x in (seg.badge.title(), city, state, supporter) if x][:5]

    slug = _slugify(web_headline)
    article_id = f"{date_str}-{slug}"
    article = {
        "id": article_id,
        "slug": slug,
        "type": "web_article",
        "published_date": date_str,
        "featured": featured,
        "category_key": seg.key,
        "category_label": seg.badge,
        "category_color": seg.badge_color,
        "cta": seg.cta,
        "headline": web_headline,
        "subheadline": subheadline,
        "city": city,
        "state": state,
        "location": f"{city}, {state}" if (city and state) else (city or state or "India"),
        "author": "Impact Story Editorial Desk",
        "read_time_minutes": _estimate_read_minutes(sections, lead),
        "hero_image": hero_image_url,
        "photo_credit": clean_credit,
        "lead_paragraph": lead,
        "key_highlights": highlights,
        "sections": sections,
        "impact_metrics": metrics,
        "primary_sources": [
            {"name": clean_source, "url": u} for u in clean_urls[:3]
        ] or [{"name": clean_source, "url": ""}],
        "tags": tags,
        "verified_independent_source": True,
    }

    # Strict brand & competitor safety gate
    text_dump = [
        article["headline"],
        article["subheadline"],
        article["lead_paragraph"],
        article["photo_credit"],
        *article["key_highlights"],
        *(s["body"] for s in article["sections"]),
        *(src["name"] for src in article["primary_sources"]),
    ]
    assert_impact_story_only("@theimpactstory", text_fields=text_dump)
    assert_no_competitor_attribution(texts=text_dump, urls=clean_urls)
    return article


def convert_instagram_kit_for_web(date_str: str) -> list[dict[str, Any]]:
    """Convert a day's posts/<date>/publish.json + batch.json into clean website-format items."""
    day_dir = POSTS_DIR / date_str
    pub_path = day_dir / "publish.json"
    batch_path = day_dir / "batch.json"
    if not pub_path.is_file():
        return []

    pub = json.loads(pub_path.read_text(encoding="utf-8"))
    batch = json.loads(batch_path.read_text(encoding="utf-8")) if batch_path.is_file() else {}
    posts_by_id = {p.get("id"): p for p in batch.get("posts", []) if isinstance(p, dict)}
    reel_meta = batch.get("reel_today") if isinstance(batch.get("reel_today"), dict) else {}

    converted: list[dict[str, Any]] = []
    for item in pub.get("items", []):
        slot_id = str(item.get("id") or "")
        item_type = str(item.get("type") or "")
        # Only convert feed posts, carousels, and Reels (skip ephemeral story promo cards)
        if item_type not in ("image", "carousel", "reel"):
            continue
        if item.get("status") == "hold":
            continue

        prose, tags = _split_caption_and_hashtags(str(item.get("caption") or ""))
        if is_competitor_text(prose):
            continue

        meta = reel_meta if item_type == "reel" else posts_by_id.get(slot_id, {})
        seg_key = str(
            item.get("segment")
            or meta.get("segment")
            or infer_segment_key(meta.get("tag"), item.get("category"), prose)
        )
        try:
            seg = get_segment_spec(seg_key)
        except Exception:
            seg = get_segment_spec("CHANGEMAKERS")

        city = str(item.get("city") or meta.get("city") or "").strip()
        state = str(item.get("state") or meta.get("state") or "").strip()
        headline = _strip_markup(str(meta.get("headline") or meta.get("hook") or (prose.splitlines()[0][:95] if prose else "")))
        if not headline or is_competitor_text(headline):
            continue
        summary_lines = [ln.strip() for ln in prose.split("\n\n") if ln.strip()]
        web_summary = summary_lines[0] if summary_lines else headline
        source_name = str(meta.get("source") or "").strip()
        if is_competitor_text(source_name):
            continue
        source_urls = [u for u in (meta.get("source_urls") or []) if u and not is_competitor_url(u)]
        photo_credit = str(meta.get("photo_credit") or source_name or "Verified Source").strip()
        if is_competitor_text(photo_credit):
            continue

        media_list = [u for u in (item.get("media") or []) if u and not is_competitor_url(u)]
        cover_url = str(item.get("cover") or (media_list[0] if media_list else ""))
        if not media_list or not cover_url or is_competitor_url(cover_url):
            continue

        entry = {
            "id": f"ig-{date_str}-{slot_id}",
            "date": date_str,
            "slot": str(item.get("slot") or ""),
            "format": item_type,  # "carousel" | "image" | "reel"
            "layout_id": str(item.get("layout_id") or meta.get("layout_id") or ""),
            "category_key": seg.key,
            "category_label": seg.badge,
            "category_color": seg.badge_color,
            "headline": headline,
            "web_summary": web_summary,
            "full_web_copy": prose,
            "city": city,
            "state": state,
            "location": f"{city}, {state}" if (city and state) else (city or state or "India"),
            "cover_image": cover_url,
            "web_gallery": media_list if item_type in ("carousel", "image") else [],
            "video_url": media_list[0] if (item_type == "reel" and media_list) else "",
            "source_name": source_name,
            "source_url": source_urls[0] if source_urls else "",
            "photo_credit": photo_credit,
            "tags": tags[:6],
            "instagram_handle": "@theimpactstory",
            "instagram_profile_url": "https://www.instagram.com/theimpactstory/",
        }
        assert_no_competitor_attribution(
            texts=[entry["headline"], entry["web_summary"], entry["full_web_copy"], entry["source_name"], entry["photo_credit"]],
            urls=[entry["source_url"], *entry["web_gallery"]],
        )
        converted.append(entry)

    return converted


def rebuild_website_feed(*, max_web_articles: int = 30, max_ig_items: int = 24) -> Path:
    """Assemble website/feed.json from all saved website/articles/*.json + recent converted IG kits."""
    WEBSITE_DIR.mkdir(parents=True, exist_ok=True)
    WEB_ARTICLES_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Load all web-native editorial articles (newest first, featured prioritized)
    web_articles: list[dict[str, Any]] = []
    for af in sorted(WEB_ARTICLES_DIR.glob("*.json"), reverse=True):
        try:
            art = json.loads(af.read_text(encoding="utf-8"))
        except Exception:
            continue
        assert_no_competitor_attribution(
            texts=[
                str(art.get("headline", "")),
                str(art.get("subheadline", "")),
                str(art.get("lead_paragraph", "")),
                str(art.get("photo_credit", "")),
            ],
            urls=[str(s.get("url", "")) for s in (art.get("primary_sources") or []) if isinstance(s, dict)],
        )
        web_articles.append(art)
    web_articles.sort(key=lambda a: (str(a.get("published_date", "")), bool(a.get("featured", False))), reverse=True)
    web_articles = web_articles[:max_web_articles]

    # 2. Convert recent daily Instagram kits (Editorial Style v2+ from 2026-12-30 onward)
    #    cleanly into the dedicated `instagram_converted` section
    min_ig_date = "2026-12-30"
    ig_items: list[dict[str, Any]] = []
    if POSTS_DIR.exists():
        day_folders = sorted(
            [
                p.name
                for p in POSTS_DIR.iterdir()
                if p.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", p.name) and p.name >= min_ig_date
            ],
            reverse=True,
        )
        for d_str in day_folders[:10]:
            ig_items.extend(convert_instagram_kit_for_web(d_str))
            if len(ig_items) >= max_ig_items:
                break
    ig_items = ig_items[:max_ig_items]

    # 3. Aggregate top verified impact metrics for the Dark Teal stats band
    metrics_strip: list[dict[str, str]] = []
    seen_vals: set[str] = set()
    for art in web_articles:
        for m in art.get("impact_metrics", []):
            val = str(m.get("value") or "").strip()
            lbl = str(m.get("label") or "").strip()
            if val and lbl and val.lower() not in seen_vals:
                seen_vals.add(val.lower())
                metrics_strip.append({"value": val, "label": lbl, "article_id": art["id"]})
            if len(metrics_strip) >= 4:
                break
        if len(metrics_strip) >= 4:
            break

    categories_meta = [
        {
            "key": k,
            "label": SEGMENTS[k].badge,
            "color": SEGMENTS[k].badge_color,
            "cta": SEGMENTS[k].cta,
        }
        for k in LOCKED_CATEGORIES
        if k in SEGMENTS
    ]

    feed = {
        "schema_version": "1.0.0",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "site": {
            "name": "The Impact Story",
            "handle": "@theimpactstory",
            "tagline": "Real people. Real impact. Real India.",
            "instagram_url": "https://www.instagram.com/theimpactstory/",
            "feed_url": raw_github_url("website/feed.json"),
            "palette": {
                "canvas": "#EEF2F8",
                "card": "#FFFFFF",
                "ink_heading": "#111827",
                "ink_body": "#14171F",
                "ink_muted": "#475569",
                "brand_teal": "#005B50",
                "brand_amber": "#D97706",
                "hairline": "#CBD5E1",
                "dark_stage": "#080A0F",
                "dark_teal": "#09282B",
                "dark_lime": "#A3E635",
            },
            "categories": categories_meta,
            "editorial_policy": "Independent primary-source Indian CSR, NGO, and grassroots impact journalism. Real verified photos only.",
        },
        "impact_metrics": metrics_strip,
        "web_articles": web_articles,
        "instagram_converted": ig_items,
    }

    WEB_FEED_PATH.write_text(json.dumps(feed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return WEB_FEED_PATH


def publish_website_for_date(
    date_str: str,
    *,
    raw_hero_photos: dict[str, str | Path | None] | None = None,
) -> Path:
    """Generate/update native web articles for `date_str` from batch.json + rebuild website/feed.json.

    Called automatically at the end of automation/build_daily_kit.py so every nightly build
    publishes straight to the website feed without manual steps.
    """
    day_dir = POSTS_DIR / date_str
    batch_path = day_dir / "batch.json"
    WEB_ARTICLES_DIR.mkdir(parents=True, exist_ok=True)
    raw_photos = raw_hero_photos or {}

    if batch_path.is_file():
        batch = json.loads(batch_path.read_text(encoding="utf-8"))
        for idx, post in enumerate(batch.get("posts", [])):
            if not isinstance(post, dict) or post.get("status") == "hold":
                continue
            slot_id = str(post.get("id") or f"p{idx + 1}")
            hl = _strip_markup(str(post.get("headline") or ""))
            if not hl or is_competitor_text(hl):
                continue
            slug = _slugify(hl)
            art_file = WEB_ARTICLES_DIR / f"{date_str}-{slug}.json"
            if art_file.exists():
                continue  # Don't overwrite an already-published handcrafted/AI article on re-runs
            seg_key = str(post.get("segment") or infer_segment_key(post.get("tag"), post.get("category"), hl))
            hero_url = _save_clean_web_hero(raw_photos.get(slot_id), date_str, slug)
            if not hero_url:
                # Fallback to clean media list only if raw photo wasn't passed
                media_urls = post.get("media") or []
                hero_url = str(media_urls[0]) if media_urls else ""

            article = _build_deterministic_web_article(
                date_str=date_str,
                headline=hl,
                body=str(post.get("body") or ""),
                city=str(post.get("city") or ""),
                state=str(post.get("state") or ""),
                category=seg_key,
                person=str(post.get("person") or ""),
                supporter=str(post.get("supporter") or ""),
                programme=str(post.get("programme") or ""),
                facts=list(post.get("facts") or []),
                source_name=str(post.get("source") or ""),
                source_urls=list(post.get("source_urls") or []),
                photo_credit=str(post.get("photo_credit") or post.get("source") or ""),
                hero_image_url=hero_url,
                featured=(idx == 0),
            )
            art_file.write_text(json.dumps(article, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    feed_path = rebuild_website_feed()

    # Optional webhook trigger if user later deploys a static site builder (Vercel/Netlify/Cloud Run)
    webhook_url = (os.getenv("WEBSITE_DEPLOY_WEBHOOK_URL") or "").strip()
    if webhook_url:
        try:
            req = urllib.request.Request(webhook_url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as exc:
            print(f"[web_publisher] Non-fatal webhook warning: {exc}", flush=True)

    return feed_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish native web articles and converted IG section into website/feed.json")
    parser.add_argument("--date", default="", help="Target YYYY-MM-DD kit date (optional; omit to rebuild feed index only)")
    args = parser.parse_args()
    if args.date:
        p = publish_website_for_date(args.date)
    else:
        p = rebuild_website_feed()
    data = json.loads(p.read_text(encoding="utf-8"))
    print(
        f"[web_publisher] Updated {p} -> {len(data['web_articles'])} web_articles, "
        f"{len(data['instagram_converted'])} instagram_converted, {len(data['impact_metrics'])} metrics."
    )


if __name__ == "__main__":
    main()
