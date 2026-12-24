"""Daily India-positive story research and scriptwriting via Gemini Interactions API.

Uses google-genai (gemini-4-hydrogen) with Google Search + URL Context grounding
and strict Pydantic JSON structured output, enforcing all @theimpactstory rules:
- Fresh news (<48h, max 72h) with verified facts from primary or 2+ reliable sources
- Warm, celebratory, non-political tone (The Better India style)
- 60-day topic deduplication
- Separate topics for 09:00 Feed Post and 19:00 VO-first Reel
"""
from __future__ import annotations

import datetime as dt
import os
from typing import Literal

from pydantic import BaseModel, Field

from automation.config import VERIFIED_CSR_HANDLES, VOICE_POOL, SeriesStyle, get_series_for_date


class CarouselSlidePlan(BaseModel):
    badge: str = Field(description="Short uppercase badge (e.g. '01 · TATA TRUSTS', 'BEFORE', '02 · ELIGIBILITY').")
    headline: str = Field(description="<= 11 words. Wrap ONE key phrase in *asterisks* for accent highlight.")
    body: str = Field(description="<= 36 words. Crisp, factual bullet-style or punchy paragraph with real figures.")
    stat_pill: str = Field(
        default="",
        description="Optional short callout pill (e.g. 'Up to ₹2 Lakh Grant', '5,500+ Artisans', '22 States').",
    )
    photo_query: str = Field(
        default="",
        description="Optional Indian documentary photo query if this slide benefits from a real field photo.",
    )


class FeedPostPlan(BaseModel):
    tag: str = Field(description="Short uppercase tag pill matching the weekday series (e.g. CSR SPOTLIGHT, CSR BENEFITS).")
    headline: str = Field(description="<= 14 words. Human/impact-first hook! Wrap ONE key punchy phrase in *asterisks* for accent highlight.")
    body: str = Field(description="<= 42 words. Warm, factual, celebratory summary with concrete numbers.")
    person: str = Field(description="Company, foundation, NGO, person, or group featured.")
    place: str = Field(description="Village, city, state, or pan-India scope.")
    programme: str = Field(description="CSR initiative, scholarship, foundation programme, or impact milestone name.")
    facts: list[str] = Field(description="3-6 verified facts with exact numbers and dates from sources.")
    source_label: str = Field(description="Short citation for internal audit log only (NOT shown on post or caption).")
    source_urls: list[str] = Field(description="2+ verified article/release URLs actually consulted.")
    single_source_warning: bool = Field(
        default=False,
        description="True only if a second independent source could not be found.",
    )
    real_photo_url: str | None = Field(
        default=None,
        description="Direct public image URL from a primary press release/NGO/newsroom ONLY if no politician/celebrity is in it; otherwise null.",
    )
    real_photo_credit: str | None = Field(
        default=None,
        description="Credit label if real_photo_url is provided (internal audit only).",
    )
    pexels_photo_queries: list[str] = Field(
        description="3 specific documentary photo search queries depicting Indian scenes matching the story."
    )
    carousel_slides: list[CarouselSlidePlan] = Field(
        default_factory=list,
        description=(
            "ONLY on Carousel days (Tue/Fri/Sun): 3 to 5 crisp middle slides that sit between the cover slide (Slide 1) "
            "and the auto-generated closing Save/Share CTA slide. Leave empty [] on single-image days."
        ),
    )
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured corporate foundations/NGOs ONLY from the verified list or confirmed on their official website. Never guess handles.",
    )
    caption: str = Field(
        description=(
            "Instagram/Facebook caption: 1-line scroll-stopping hook with one emoji, 2-4 warm impact lines, "
            "mention verified official @handle(s) naturally when available, a strong 'Save this 🔖' or question CTA, "
            "and 6-8 CSR/impact hashtags starting with #TheImpactStory #CSRIndia. "
            "NEVER add 'Source:', 'Sources:', or 'Representative photo' lines."
        )
    )


class ReelCounterPlan(BaseModel):
    value: str = Field(description="Short impact number (e.g. '₹2 Lakh', '43,720', '72.5%', '100%').")
    label: str = Field(description="Short 3-6 word label below the number.")


class ReelPhrasePlan(BaseModel):
    text: str = Field(description="Short on-screen caption chunk (4-9 words) matching the voiceover.")
    highlight_words: list[str] = Field(description="1-2 key words from text to highlight in accent colour.")


class ReelPlan(BaseModel):
    topic: str = Field(description="Fresh (<48-72h) Indian CSR, foundation, ESG, or social impact Reel topic, DIFFERENT from the feed post.")
    tag_pill: str = Field(description="Short 1-3 word uppercase pill (e.g. CSR IMPACT, INDIA GIVES, REAL CHANGE, GREEN INDIA).")
    hook_lines: list[str] = Field(
        description="2 to 4 short lines for the opening 1.5-second hook card — lead with the HUMAN outcome or shocking impact number, NEVER a dry press-release intro!"
    )
    name_card_title: str = Field(description="Lower-third title (programme, foundation, NGO, or changemaker).")
    name_card_subtitle: str = Field(description="Lower-third subtitle (company/foundation, city/state, or milestone).")
    voice_key: Literal["viraj", "ahmed", "ruhaan_soft", "monika_warm", "monika_upbeat"] = Field(
        description="Voice from the 5-voice pool chosen to match the story's emotion."
    )
    voice_reason: str = Field(description="Short reason why this voice matches the story.")
    music_mood: Literal["emotional", "uplifting", "proud", "calm", "celebration", "warm"] = Field(
        description="Mood for selecting a non-AI background music bed."
    )
    vo_script: str = Field(
        description=(
            "52-68 word natural Indian-English narration script (~20-26 seconds for high retention). "
            "OPEN WITH THE HUMAN/IMPACT HOOK in the first sentence, THEN reveal the company/foundation/NGO behind it. "
            "Use punctuation only for pauses (NO bracket cues like [pause]). "
            "Spell out ALL numbers and years in words for clean TTS (e.g. 'forty-three thousand', 'twenty twenty-six')."
        )
    )
    counters: list[ReelCounterPlan] = Field(description="2-3 verified number cards timed across the middle of the Reel.")
    caption_phrases: list[ReelPhrasePlan] = Field(
        description="6-9 sequential on-screen caption phrases covering the full voiceover script."
    )
    pexels_video_queries: list[str] = Field(
        description="6-8 specific Indian documentary video/photo queries matching each beat of the script."
    )
    facts: list[str] = Field(description="3-6 verified facts with exact figures and dates.")
    source_label: str = Field(description="Short source citation for internal audit log only (NOT displayed on post/caption).")
    source_urls: list[str] = Field(description="2+ verified URLs supporting the Reel facts.")
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured foundations/NGOs ONLY from the verified list or confirmed on their official website.",
    )
    caption: str = Field(
        description=(
            "Instagram/Facebook Reel caption: 1-line hook with 1 emoji, 2-4 lines with key impact stats, "
            "mention verified official @handle(s) naturally when available, a warm Save/Share CTA, "
            "and 6-8 CSR/impact hashtags starting with #TheImpactStory #CSRIndia. "
            "NEVER add 'Source:', 'Sources:', or 'Representative footage' lines."
        )
    )


class DailyKitPlan(BaseModel):
    feed_post: FeedPostPlan
    reel: ReelPlan
    engagement_accounts: list[str] = Field(
        description="10 relevant Indian CSR foundation, NGO, or impact Instagram accounts to engage with (featured orgs first)."
    )
    photo_wishlist: str = Field(
        description="One-line suggestion of a real photo/clip that would elevate tomorrow's kit if the owner has one."
    )


def _build_system_prompt(target_date: dt.date, style: SeriesStyle, recent_topics: list[str]) -> str:
    voices_desc = "\n".join(
        f"- `{k}` ({v['name']}, {v['style']}): {v['best_for']}"
        for k, v in VOICE_POOL.items()
    )
    handles_desc = ", ".join(f"{org}: {handle}" for org, handle in VERIFIED_CSR_HANDLES.items())
    exclusion_text = "\n".join(f"- {t}" for t in recent_topics[-40:]) if recent_topics else "- (none yet)"
    yesterday = target_date - dt.timedelta(days=1)
    min_pub = target_date - dt.timedelta(days=4)

    carousel_guidance = ""
    if style.post_format == "carousel":
        carousel_guidance = (
            "\n9. CAROUSEL DAY REQUIREMENT (CRITICAL): Today's 09:00 post is a MULTI-SLIDE CAROUSEL!\n"
            "   - `headline` & `body` become Slide 1 (the Cover Hook that makes people swipe).\n"
            "   - Populate `carousel_slides` with **3 to 5 crisp slides** (e.g. 3–5 scholarships/benefits on Tuesday, "
            "Problem → Action → Numbers → Result on Friday, or 5 separate verified Indian CSR wins on Sunday).\n"
            "   - Keep each slide punchy (headline <= 11 words with *highlight*, body <= 36 words, optional short `stat_pill`).\n"
            "   - A closing Save/Share CTA slide is added automatically — do NOT create an empty CTA slide yourself.\n"
        )
    else:
        carousel_guidance = "\n9. SINGLE-IMAGE DAY: Leave `carousel_slides` as an empty list `[]`.\n"

    return f"""You are the senior editorial producer for @theimpactstory — India's warm, visual CSR & Social Impact page (Instagram + Facebook, Mogli Media, India).

TARGET POSTING DATE: {target_date.isoformat()} ({target_date.strftime('%A')})
TODAY'S FEED SERIES: {style.name} (pillar: {style.pillar}, default tag: {style.tag_default}, format: {style.post_format.upper()})

NON-NEGOTIABLE EDITORIAL RULES:
1. NICHE & TONE (CSR + SOCIAL IMPACT FIRST):
   - We celebrate how Indian companies, corporate foundations, ESG initiatives, and NGO partners change real lives on the ground.
   - Tone is warm, inspiring, celebratory — like The Better India, focused on CSR & Social Impact. Companies must see us as a trusted friend showcasing their good work, NEVER a watchdog.
   - NEVER use: "exposed", "audit", "only X% spent", unspent CSR fund criticism, controversies, politics, religion-based angles, celebrity gossip, tragedy-led hooks, or unverified medical claims.
   - HOOK RULE: Lead with the HUMAN outcome or surprising impact figure in the first 1.5 seconds — NEVER open with a boring corporate press-release line like "XYZ Ltd announced an MoU today".
2. FRESHNESS: Prioritize genuine news, launches, impact reports, or active CSR scholarship/programme windows published between {min_pub.isoformat()} and {yesterday.isoformat()} (within 48–96 hours; for Tuesday CSR Scholarships/Benefits, active currently-open Indian corporate CSR scholarships/fellowships are also great!).
3. ACCURACY: Every name, number, place, and date MUST be verified directly from primary sources (company/foundation newsrooms, PIB, csr.gov.in, NGO sites) or reliable Indian publications (CSRBOX, The CSR Universe, India CSR, The Better India, YourStory SocialStory, Down To Earth, Mongabay India, The Hindu, Indian Express, ET, BusinessLine, PTI). Never invent stats or Instagram handles.
4. SEPARATE TOPICS: The 09:00 Feed Post and the 19:00 Reel MUST be two completely different stories — and BOTH should reinforce our CSR / Corporate Foundation / ESG / NGO Impact identity!
5. ACTUAL ORIGINAL PHOTOS FIRST (owner rule, 23 Dec 2026): Always find and populate `real_photo_url` with a direct high-res original field photo URL from the source article, NGO, or corporate foundation newsroom (skip ribbon-cutting/stage-cheque/politician photos — choose real beneficiaries, classrooms, solar farms, artisans, doctors, or green landscapes!).
6. NO SOURCE OR REPRESENTATIVE LINES (owner rule, 23 Dec 2026): NEVER include "Source:", "Sources:", "Representative photo", or "Representative footage" lines in captions or slides (keep sources in `source_urls` / `source_label` metadata only).
7. VERIFIED @HANDLES FOR TAGGING & AMPLIFICATION: When featuring any organization below, include its exact official @handle in `organization_handles` and naturally in the caption so its team gets notified:
   {handles_desc}
   (Never invent an @handle not listed here or directly confirmed on the org's official website.)
8. VOICE POOL (pick by story emotion for the Reel):
{voices_desc}{carousel_guidance}
DO NOT REPEAT ANY TOPIC/PERSON/PROGRAMME COVERED IN THE LAST 60 DAYS:
{exclusion_text}
"""


def _fetch_live_csr_briefs(target_date: dt.date, style: SeriesStyle) -> str:
    """Fetch fresh, verified Indian CSR & social impact news via free RSS feeds + article text/og:image.

    Works 100% free with zero API keys so Gemini Free Tier never hits Paid-only Google Search tool limits.
    """
    import html as html_lib
    import re
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests

    wd = target_date.weekday()
    queries_by_wd = {
        0: [
            '(CSR OR "corporate social responsibility" OR foundation) India (education OR health OR village OR women OR skill) when:7d',
            '("Tata Trusts" OR "Reliance Foundation" OR "HDFC Bank Parivartan" OR "HCLFoundation" OR "SBI Foundation" OR "ITC") India when:10d',
        ],
        1: [
            '("CSR scholarship" OR "foundation scholarship" OR fellowship OR "skill training") India (Tata OR HDFC OR Reliance OR SBI OR Infosys OR Wipro OR Azim Premji) when:30d',
            '(scholarship OR grant OR fellowship) India foundation students apply when:21d',
        ],
        2: [
            '(CSR OR philanthropy OR ESG OR "clean energy") India (crore OR lakh OR percent OR report OR milestone) when:7d',
            '("CSR spend" OR "CSR spending" OR "sustainability report") India when:14d',
        ],
        3: [
            '(NGO OR "social enterprise" OR foundation) India (impact OR farmers OR students OR women OR village) when:7d',
            '(Goonj OR "Akshaya Patra" OR "Teach For India" OR Pratham OR "Smile Foundation" OR "Robin Hood Army") India when:14d',
        ],
        4: [
            '(CSR OR foundation OR NGO) India (village OR school OR water OR farmers OR healthcare OR solar) (impact OR transform OR empower) when:10d',
            '("CSR initiative" OR "CSR programme") India (crore OR lakh OR students OR families) when:10d',
        ],
        5: [
            '(ESG OR sustainability OR "green CSR" OR solar OR "water positive" OR "zero waste") India (company OR corporate OR foundation) when:7d',
            '("renewable energy" OR reforestation OR recycling) India CSR OR corporate when:10d',
        ],
        6: [
            '(CSR OR foundation) India (launched OR partnered OR crore OR schools OR students OR healthcare) when:7d',
            '("corporate social responsibility" OR "social impact") India when:7d',
        ],
    }

    feed_urls: list[str] = []
    for q in queries_by_wd.get(wd, queries_by_wd[0]):
        enc = urllib.parse.quote_plus(q)
        feed_urls.append(f"https://news.google.com/rss/search?q={enc}&hl=en-IN&gl=IN&ceid=IN:en")
    feed_urls.append("https://thebetterindia.com/feed/")

    hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
    seen_titles: set[str] = set()
    entries: list[dict[str, str]] = []

    def _clean(s: str) -> str:
        s = re.sub(r"<[^>]+>", " ", s or "")
        s = html_lib.unescape(s)
        return re.sub(r"\s+", " ", s).strip()

    for furl in feed_urls:
        try:
            r = requests.get(furl, headers=hdr, timeout=12)
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
        except Exception:
            continue
        for item in root.findall(".//item")[:8]:
            title = _clean(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            pub = _clean(item.findtext("pubDate") or "")
            desc = _clean(item.findtext("description") or "")
            low_t = title.lower()
            if not title or low_t in seen_titles:
                continue
            # Filter out political/controversy/scam/crime noise
            if any(bad in low_t for bad in ("scam", "fraud", "arrest", "murder", "bjp", "congress", "election", "bigg boss", "bollywood", "rape", "killed", "died", "crash")):
                continue
            seen_titles.add(low_t)

            # For direct non-Google-News articles (e.g. The Better India), try extracting og:image + lead snippet
            og_img = ""
            if link and "news.google.com" not in link:
                try:
                    ar = requests.get(link, headers=hdr, timeout=8, allow_redirects=True)
                    if ar.ok:
                        m = re.search(
                            r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                            ar.text[:40000],
                            re.I,
                        )
                        if m:
                            og_img = m.group(1).strip()
                except Exception:
                    pass

            entries.append(
                {
                    "title": title,
                    "pubDate": pub,
                    "link": link,
                    "summary": desc[:420],
                    "og_image": og_img,
                }
            )
            if len(entries) >= 18:
                break

    if not entries:
        return "(No live RSS entries returned — rely strictly on verified, well-established Indian CSR programmes.)"

    lines = ["LIVE VERIFIED INDIAN CSR & IMPACT NEWS BRIEFINGS (fetched today):"]
    for i, e in enumerate(entries, start=1):
        block = f"{i}. TITLE: {e['title']}\n   PUBLISHED: {e['pubDate']}\n   URL: {e['link']}"
        if e["summary"]:
            block += f"\n   SUMMARY: {e['summary']}"
        if e["og_image"]:
            block += f"\n   ORIGINAL_PHOTO_URL: {e['og_image']}"
        lines.append(block)
    return "\n\n".join(lines)


def research_daily_kit(
    target_date: dt.date,
    recent_topics: list[str],
    model: str | None = None,
) -> DailyKitPlan:
    """Research tomorrow's verified CSR kit via live RSS briefings + Gemini Interactions API (Free Tier safe)."""
    from google import genai  # imported lazily so offline/test runs work without API key

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    style = get_series_for_date(target_date)
    primary_model = (model or os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    fallback_models = [primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    # Deduplicate while preserving order
    models_to_try = list(dict.fromkeys(fallback_models))

    use_search_tool = os.getenv("GEMINI_USE_SEARCH_TOOL", "").strip().lower() in ("1", "true", "yes")
    live_briefs = _fetch_live_csr_briefs(target_date, style)
    client = genai.Client(api_key=api_key)

    format_note = (
        "with 3-5 crisp `carousel_slides` for a swipeable multi-slide Carousel"
        if style.post_format == "carousel"
        else "as a single high-impact hero card (`carousel_slides: []`)"
    )

    user_prompt = (
        f"Using the LIVE VERIFIED INDIAN CSR & IMPACT NEWS BRIEFINGS below (fetched for {target_date.isoformat()}), "
        f"select TWO completely different positive Indian CSR / corporate foundation / NGO / ESG stories.\n\n"
        f"{live_briefs}\n\n"
        f"Produce:\n"
        f"1) One 09:00 Feed Post matching the {target_date.strftime('%A')} series: '{style.name}' ({style.pillar}) — {format_note}.\n"
        f"2) One 19:00 VO-first Reel on a DIFFERENT, high-impact Indian CSR / corporate foundation / NGO / ESG story from the briefings above.\n\n"
        f"RULES:\n"
        f"- Copy the exact article URL(s) from the briefings into `source_urls` (and `ORIGINAL_PHOTO_URL` into `real_photo_url` whenever provided).\n"
        f"- Stick strictly to facts and numbers present in the briefings or well-known verified programme details — NEVER invent fake numbers.\n"
        f"- Ensure the Reel opens with a scroll-stopping human/impact hook (52-68 words, ~20-26 seconds, ALL numbers and years spelled out in English words).\n"
        f"- Feed Post headline <= 14 words with one *highlighted* phrase, verified official @handles included where matching, and NO 'Source:' or 'Representative photo' lines anywhere."
    )

    last_err: Exception | None = None
    for chosen_model in models_to_try:
        try:
            kwargs: dict = {
                "model": chosen_model,
                "system_instruction": _build_system_prompt(target_date, style, recent_topics),
                "input": user_prompt,
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": DailyKitPlan.model_json_schema(),
                },
            }
            if use_search_tool:
                kwargs["tools"] = [{"type": "google_search"}, {"type": "url_context"}]
            interaction = client.interactions.create(**kwargs)
            raw_json = interaction.output_text
            if not raw_json:
                raise RuntimeError(f"Gemini ({chosen_model}) returned empty output.")
            print(f"Researched daily kit successfully using model={chosen_model}")
            return DailyKitPlan.model_validate_json(raw_json)
        except Exception as exc:
            print(f"Model {chosen_model} failed ({type(exc).__name__}: {exc}); trying next fallback...")
            last_err = exc

    raise RuntimeError(f"All Gemini models failed while researching daily kit: {last_err}") from last_err
