"""Daily India-positive story research and scriptwriting via Gemini Interactions API.

Uses google-genai with live Indian CSR & good-news RSS briefings and strict Pydantic JSON
structured output, enforcing all @theimpactstory rules across 5 varied daily IST slots:
- 09:00 Morning Feed Post / 5-or-6-Slide Carousel (`feed_post`)
- 13:00 Midday Quick Card (`midday_card`)
- 16:30 Afternoon Interactive Story (`afternoon_story`)
- 19:00 Evening VO-first Reel (`reel`, 18-28s total, human story in first 1.5s)
- 20:30 Evening NEW REEL Story (rendered from tonight's Reel cover)

Never repeats the same category or caption voice across slots on the same day.
"""
from __future__ import annotations

import datetime as dt
import os
import time
from typing import Literal

from pydantic import BaseModel, Field

from automation.config import (
    VERIFIED_CSR_HANDLES,
    VOICE_POOL,
    SeriesStyle,
    SlotBlueprint,
    get_daily_matrix_for_date,
    get_series_for_date,
    get_slot_blueprint,
    get_voice_style_info,
)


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
        description="Optional short 2-3 word Indian documentary photo query (e.g. 'India solar farm', 'Indian students').",
    )


class FeedPostPlan(BaseModel):
    tag: str = Field(description="Short uppercase tag pill matching the 09:00 slot format.")
    headline: str = Field(description="<= 14 words. Human/impact-first hook! Wrap ONE key punchy phrase in *asterisks* for accent highlight.")
    body: str = Field(description="<= 42 words. Warm, factual, celebratory summary with concrete numbers.")
    person: str = Field(description="Company, foundation, NGO, person, or group featured.")
    place: str = Field(description="Village, city, state, or pan-India scope.")
    programme: str = Field(description="CSR initiative, scholarship, foundation programme, or impact milestone name.")
    facts: list[str] = Field(description="3-6 verified facts with exact numbers and dates from sources.")
    source_label: str = Field(description="Short citation for internal audit log only (NOT shown on post or caption).")
    source_urls: list[str] = Field(description="1-3 verified article/release URLs actually consulted.")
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
        description="3 concise 2-4 word Indian documentary photo queries matching the story (e.g. 'Indian students classroom', 'rural solar India')."
    )
    carousel_slides: list[CarouselSlidePlan] = Field(
        default_factory=list,
        description=(
            "Tue & Thu (5-slide carousels): EXACTLY 3 crisp middle slides (Cover + 3 middle + closing CTA = 5 slides). "
            "Sun (6-slide Top 5 CSR Wins): EXACTLY 5 individual CSR win slides (Cover + 5 wins = 6 slides, tagging 5 brands). "
            "Mon, Wed, Fri, Sat (single-image days): empty list []."
        ),
    )
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured corporate foundations/NGOs ONLY from the verified list or confirmed on their official website. On Sunday Top 5, include 5 brands.",
    )
    voice_style: str = Field(
        default="direct_storytelling",
        description="Assigned caption voice style key for 09:00 (direct_storytelling | surprising_number | relatable_question | short_punchy).",
    )
    caption: str = Field(
        description=(
            "Human-written Instagram/Facebook caption matching the assigned 09:00 caption voice style, "
            "naturally mentioning verified official @handle(s) when available, ending with a warm CTA "
            "and 6-8 CSR/impact hashtags starting with #TheImpactStory #CSRIndia. "
            "NEVER add 'Source:', 'Sources:', or 'Representative photo' lines."
        )
    )


class MiddayCardPlan(BaseModel):
    """13:00 IST Midday Card — completely distinct category, topic, and voice style from 09:00 and 19:00."""

    tag: str = Field(description="Short uppercase pill matching the 13:00 slot (e.g. QUICK ECO FACT, GRASSROOTS VOICE, UNSUNG HERO, SCHOLARSHIP ALERT).")
    headline: str = Field(description="<= 13 words. Punchy, human-first headline or memorable quote. Wrap ONE key phrase in *asterisks*.")
    body: str = Field(description="<= 38 words. Crisp, factual, instantly readable midday card copy.")
    person: str = Field(description="Changemaker, community, foundation, NGO, or subject featured.")
    place: str = Field(description="City, village, state, or pan-India scope.")
    programme: str = Field(description="Eco fact, quote context, scholarship, skill program, or story name.")
    facts: list[str] = Field(description="2-4 verified facts supporting the 13:00 card.")
    source_label: str = Field(description="Short citation for internal audit only.")
    source_urls: list[str] = Field(default_factory=list, description="1-2 verified URLs supporting the 13:00 card.")
    real_photo_url: str | None = Field(default=None, description="Optional direct real photo URL (no politicians/celebrities).")
    real_photo_credit: str | None = Field(default=None, description="Internal audit credit if real_photo_url provided.")
    pexels_photo_queries: list[str] = Field(
        description="3 concise 2-4 word Indian documentary photo queries (e.g. 'India forest', 'Indian farmer smiling')."
    )
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official @handle(s) if an organization is featured.",
    )
    voice_style: str = Field(
        default="short_punchy",
        description="Assigned caption voice style key for 13:00 (must differ from 09:00 and 19:00).",
    )
    caption: str = Field(
        description=(
            "Human-written caption strictly following the assigned 13:00 caption voice style, "
            "distinct in rhythm from 09:00 and 19:00, with 5-7 hashtags starting with #TheImpactStory #CSRIndia. "
            "NEVER add 'Source:', 'Sources:', or 'Representative photo' lines."
        )
    )


class InteractiveStoryPlan(BaseModel):
    """16:30 IST Afternoon Interactive Story — Poll, Quiz, This-or-That, Sustainability Tip, Question, or Weekly Recap."""

    tag: str = Field(description="Short uppercase badge (e.g. COMMUNITY POLL, IMPACT QUIZ, THIS OR THAT, GREEN TIP, ASK INDIA, WEEKLY RECAP).")
    headline: str = Field(description="<= 13 words. Engaging, warm question or title with ONE phrase wrapped in *asterisks*.")
    subtext: str = Field(
        default="",
        description="<= 22 words. Brief friendly context line (or empty string if the headline stands cleanly on its own).",
    )
    options: list[str] = Field(
        default_factory=list,
        description=(
            "Visual cards on the Story: 2 punchy choices for Poll / This-or-That, "
            "3 options for Quiz (keep concise), 3 actionable steps for Sustainability Tip / Weekly Recap, "
            "or 1 warm prompt line for Question Story."
        ),
    )
    cta_text: str = Field(
        default="Reply to this Story & tell us!",
        description="Short 3-7 word interactive nudge at the bottom of the card.",
    )
    pexels_photo_queries: list[str] = Field(
        default_factory=list,
        description="2 concise 2-3 word Indian documentary photo queries for a subtle Story header backdrop.",
    )


class ReelCounterPlan(BaseModel):
    value: str = Field(description="Short impact number (e.g. '₹2 Lakh', '43,720', '72.5%', '100%').")
    label: str = Field(description="Short 3-6 word label below the number.")


class ReelPhrasePlan(BaseModel):
    text: str = Field(description="Short on-screen caption chunk (4-8 words) matching the voiceover.")
    highlight_words: list[str] = Field(description="1-2 key words from text to highlight in accent colour.")


class ReelPlan(BaseModel):
    topic: str = Field(description="Fresh Indian social impact / CSR / grassroots / ESG Reel topic, COMPLETELY DIFFERENT from 09:00, 13:00, and 16:30.")
    tag_pill: str = Field(description="Short 1-3 word uppercase pill matching the 19:00 Reel format.")
    hook_lines: list[str] = Field(
        description=(
            "2 to 3 punchy lines for the opening 1.5-second hook card. "
            "CRITICAL: NEVER start with a company name, foundation name, or press-release intro! "
            "Lead with the HUMAN story, emotion, or jaw-dropping real-life moment."
        )
    )
    name_card_title: str = Field(description="Lower-third title (changemaker, village, programme, or NGO).")
    name_card_subtitle: str = Field(description="Lower-third subtitle (city/state, foundation/partner, or milestone).")
    voice_key: Literal["viraj", "ahmed", "ruhaan_soft", "monika_warm", "monika_upbeat"] = Field(
        description="Voice from the 5-voice pool chosen to match the story's emotion."
    )
    voice_reason: str = Field(description="Short reason why this voice matches the story.")
    music_mood: Literal["emotional", "uplifting", "proud", "calm", "celebration", "warm"] = Field(
        description="Mood for selecting a non-AI background music bed."
    )
    vo_script: str = Field(
        description=(
            "45-62 word natural Indian-English narration script (~16-24s voiceover so total Reel is 18-28s). "
            "CRITICAL: FIRST SENTENCE (first 1.5s) MUST BE THE HUMAN STORY HOOK — NEVER open with a company name or press-release intro! "
            "Introduce the supporting company/foundation/NGO only in the second half. "
            "Use punctuation only for pauses (NO bracket cues like [pause]). "
            "Spell out ALL numbers and years in English words for clean TTS (e.g. 'forty-three thousand', 'twenty twenty-six')."
        )
    )
    counters: list[ReelCounterPlan] = Field(description="2-3 verified number cards timed across the middle of the Reel.")
    caption_phrases: list[ReelPhrasePlan] = Field(
        description="6-8 sequential on-screen caption phrases covering the full voiceover script."
    )
    pexels_video_queries: list[str] = Field(
        description="6-8 concise 2-4 word Indian documentary video/photo queries matching each beat of the script."
    )
    facts: list[str] = Field(description="3-6 verified facts with exact figures and dates.")
    source_label: str = Field(description="Short source citation for internal audit log only (NOT displayed on post/caption).")
    source_urls: list[str] = Field(description="1-3 verified URLs supporting the Reel facts.")
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured foundations/NGOs ONLY from the verified list or confirmed on their official website.",
    )
    voice_style: str = Field(
        default="surprising_number",
        description="Assigned caption voice style key for 19:00 Reel (must differ from 09:00 and 13:00).",
    )
    caption: str = Field(
        description=(
            "Human-written Instagram/Facebook Reel caption strictly matching the assigned 19:00 caption voice style, "
            "naturally mentioning verified official @handle(s) when available, ending with a warm CTA "
            "and 6-8 CSR/impact hashtags starting with #TheImpactStory #CSRIndia. "
            "NEVER add 'Source:', 'Sources:', or 'Representative footage' lines."
        )
    )


class DailyKitPlan(BaseModel):
    feed_post: FeedPostPlan
    midday_card: MiddayCardPlan
    afternoon_story: InteractiveStoryPlan
    reel: ReelPlan
    engagement_accounts: list[str] = Field(
        description="10 relevant Indian CSR foundation, NGO, or impact Instagram accounts to engage with (featured orgs first)."
    )
    photo_wishlist: str = Field(
        description="One-line suggestion of a real photo/clip that would elevate tomorrow's kit if the owner has one."
    )


def _format_slot_matrix_instructions(target_date: dt.date) -> str:
    slots: tuple[SlotBlueprint, ...] = get_daily_matrix_for_date(target_date)
    lines: list[str] = []
    for bp in slots:
        voice_note = ""
        if bp.voice_style:
            vi = get_voice_style_info(bp.voice_style)
            voice_note = f" | Caption Voice: `{bp.voice_style}` ({vi['label']}) — {vi['guidance']}"
        slides_note = f" | Target Slides: {bp.target_slides}" if bp.media_type == "carousel" else ""
        lines.append(
            f"- {bp.slot} IST (`{bp.id}` · {bp.title} · category=`{bp.category}`{slides_note}): "
            f"{bp.pillar}{voice_note}"
        )
    return "\n".join(lines)


def _build_system_prompt(target_date: dt.date, style: SeriesStyle, recent_topics: list[str]) -> str:
    voices_desc = "\n".join(
        f"- `{k}` ({v['name']}, {v['style']}): {v['best_for']}"
        for k, v in VOICE_POOL.items()
    )
    handles_desc = ", ".join(f"{org}: {handle}" for org, handle in VERIFIED_CSR_HANDLES.items())
    exclusion_text = "\n".join(f"- {t}" for t in recent_topics[-40:]) if recent_topics else "- (none yet)"
    yesterday = target_date - dt.timedelta(days=1)
    min_pub = target_date - dt.timedelta(days=4)

    p1_bp = get_slot_blueprint(target_date, "p1")
    matrix_desc = _format_slot_matrix_instructions(target_date)

    if p1_bp.media_type == "carousel" and p1_bp.target_slides == 6:
        carousel_guidance = (
            "\n9. SUNDAY 6-SLIDE CAROUSEL REQUIREMENT (CRITICAL):\n"
            "   - `headline` & `body` become Slide 1 (the Cover Hook: 'Top 5 Indian CSR Wins This Week').\n"
            "   - Populate `carousel_slides` with **EXACTLY 5 slides** — one distinct verified Indian CSR/foundation/NGO win per slide (Slides 2..6 -> 6 slides total).\n"
            "   - Feature and tag **5 different verified brands/foundations** in `organization_handles` and naturally in the caption!\n"
            "   - Keep each slide punchy (headline <= 11 words with *highlight*, body <= 36 words, optional short `stat_pill`).\n"
        )
    elif p1_bp.media_type == "carousel":
        carousel_guidance = (
            f"\n9. {p1_bp.target_slides}-SLIDE CAROUSEL REQUIREMENT (CRITICAL): Today's 09:00 post is a {p1_bp.target_slides}-slide swipeable Carousel!\n"
            "   - `headline` & `body` become Slide 1 (the Cover Hook that makes people swipe).\n"
            "   - Populate `carousel_slides` with **EXACTLY 3 crisp middle slides** (e.g., 3 scholarships/benefits on Tuesday; Before -> Action -> After/Numbers on Thursday). "
            "A closing Save/Share CTA slide is added automatically (1 Cover + 3 Middle + 1 CTA = 5 slides total).\n"
            "   - Keep each slide punchy (headline <= 11 words with *highlight*, body <= 36 words, optional short `stat_pill`).\n"
        )
    else:
        carousel_guidance = "\n9. SINGLE-IMAGE 09:00 POST: Leave `carousel_slides` as an empty list `[]`.\n"

    return f"""You are the senior editorial producer for @theimpactstory — India's warm, human-curated CSR & Social Impact page (Instagram + Facebook, Mogli Media, India), written with the warmth and editorial variety of The Better India.

TARGET POSTING DATE: {target_date.isoformat()} ({target_date.strftime('%A')})
TODAY'S 5-SLOT MIX-AND-MATCH MATRIX (NEVER REPEAT A CATEGORY OR TOPIC ACROSS SLOTS):
{matrix_desc}

NON-NEGOTIABLE EDITORIAL RULES:
1. HUMAN-CURATED VARIETY & ZERO REPETITION:
   - The 09:00 Feed Post (`feed_post`), 13:00 Midday Card (`midday_card`), 16:30 Interactive Story (`afternoon_story`), and 19:00 Reel (`reel`) MUST cover 4 COMPLETELY DIFFERENT stories/categories matching today's slot matrix above.
   - Follow each slot's exact assigned `voice_style` so captions feel genuinely human-written, varied in rhythm, and never robotic or templated!
   - Tone is warm, inspiring, celebratory — like The Better India. Companies must see us as a trusted friend showcasing real human impact, NEVER a watchdog.
   - NEVER use: "exposed", "audit", "only X% spent", unspent CSR fund criticism, controversies, politics, religion-based angles, celebrity gossip, tragedy-led hooks, or unverified medical claims.
2. REEL HOOK & PACING RULE (CRITICAL):
   - NEVER start a Reel `hook_lines` or `vo_script` opening sentence with a company name, foundation name, or press-release intro (e.g., NEVER "Tata Trusts announced..." or "HDFC Bank launched...").
   - Lead with the HUMAN story, vivid real-life turning point, or surprising lived outcome in the first 1.5 seconds! Reveal the supporting company/foundation/NGO naturally after the viewer cares about the human story.
   - Keep `vo_script` crisp at 45-62 words so the finished Reel runs 18-28 seconds total (never bloated!).
3. FRESHNESS & ACCURACY:
   - Prioritize genuine news, launches, impact reports, or active CSR scholarship/skill windows between {min_pub.isoformat()} and {yesterday.isoformat()} (within 48-96 hours; for active scholarships/free skill programs, verified currently-open Indian programmes are great!).
   - Every name, number, place, and date MUST be verified from the briefings or well-established official programmes. NEVER invent stats, fake quotes, or guessed Instagram handles.
4. ACTUAL ORIGINAL PHOTOS FIRST + SHORT WIKIMEDIA-SAFE QUERIES:
   - Populate `real_photo_url` whenever a clean field photo is available (no ribbon-cutting/stage-cheque/politician photos).
   - Keep every `pexels_photo_queries` / `pexels_video_queries` item concise (2-4 words like "solar village India", "Indian students classroom", "rural women India") so Wikimedia Commons fallback always succeeds!
5. NO SOURCE OR REPRESENTATIVE LINES (owner rule):
   - NEVER include "Source:", "Sources:", "Photo:", "Credit:", "Representative photo", or "Representative footage" lines in any caption or slide (keep sources in `source_urls` / `source_label` metadata only).
6. VERIFIED @HANDLES FOR TAGGING & AMPLIFICATION:
   {handles_desc}
   (Never invent an @handle not listed here or directly confirmed on the org's official website.)
7. VOICE POOL (pick by story emotion for the 19:00 Reel):
{voices_desc}{carousel_guidance}
DO NOT REPEAT ANY TOPIC/PERSON/PROGRAMME COVERED IN THE LAST 60 DAYS:
{exclusion_text}
"""


def _fetch_live_csr_briefs(target_date: dt.date, style: SeriesStyle) -> str:
    """Fetch fresh, verified Indian CSR, sustainability, scholarship, and grassroots news via free RSS feeds.

    Works 100% free with zero API keys so Gemini Free Tier never hits Paid-only Google Search tool limits.
    """
    import html as html_lib
    import re
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests

    wd = target_date.weekday()
    queries_by_wd = {
        0: [  # Mon: CSR Spotlight | Quick Eco Fact | Human Transformation Reel
            '(CSR OR "corporate social responsibility" OR foundation) India (education OR health OR village OR women OR skill) when:7d',
            '(solar OR water OR forest OR "clean energy" OR biodiversity) India milestone OR village OR renewable when:10d',
        ],
        1: [  # Tue: CSR Scholarships Carousel | Grassroots Quote | Green & ESG Innovation Reel
            '("CSR scholarship" OR "foundation scholarship" OR fellowship OR grant) India students apply when:30d',
            '(ESG OR "clean tech" OR "waste to wealth" OR solar OR sustainability) India innovation OR startup OR foundation when:10d',
        ],
        2: [  # Wed: NGO Partner Story | CSR in Numbers Card | Quick Feel-Good Reel
            '(NGO OR "social enterprise" OR foundation) India (impact OR farmers OR students OR women OR village) when:7d',
            '(CSR OR philanthropy OR ESG) India (crore OR lakh OR percent OR report OR milestone) when:14d',
        ],
        3: [  # Thu: Before->After Carousel | Free Skill Program Card | Corporate CSR Spotlight Reel
            '(village OR lake OR school OR water OR farmers) India (transformed OR revived OR restored OR empowered) CSR OR NGO when:14d',
            '("free skill" OR "skill training" OR "vocational training" OR "digital literacy") India foundation OR CSR youth women when:21d',
        ],
        4: [  # Fri: CSR in Numbers Infographic | Unsung Hero Card | NGO Grassroots Collab Reel
            '("CSR spend" OR "CSR initiative" OR "impact report") India (crore OR lakh OR students OR families) when:10d',
            '(partnered OR collaboration OR grassroots) India NGO foundation community impact when:10d',
        ],
        5: [  # Sat: Green & ESG India Post | Scholarship Alert Card | Before->After Emotional Reel
            '(ESG OR sustainability OR "green CSR" OR solar OR "water positive" OR "zero waste") India corporate OR foundation when:10d',
            '(scholarship OR fellowship) India foundation students 2026 OR 2027 when:30d',
        ],
        6: [  # Sun: Top 5 CSR Wins Carousel | Feel-Good Sunday Card | Best-of-Week Highlight Reel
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
            if any(
                bad in low_t
                for bad in (
                    "scam", "fraud", "arrest", "murder", "bjp", "congress",
                    "election", "bigg boss", "bollywood", "rape", "killed", "died", "crash",
                )
            ):
                continue
            seen_titles.add(low_t)

            # For direct non-Google-News articles (e.g. The Better India), try extracting og:image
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
            if len(entries) >= 22:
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
    """Research tomorrow's varied 5-slot kit via live RSS briefings + Gemini Interactions API."""
    from google import genai  # imported lazily so offline/test runs work without API key

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    style = get_series_for_date(target_date)
    p1_bp = get_slot_blueprint(target_date, "p1")
    p2_bp = get_slot_blueprint(target_date, "p2")
    mid_story_bp = get_slot_blueprint(target_date, "story_mid")
    reel_bp = get_slot_blueprint(target_date, "reel")

    primary_model = (model or os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    fallback_models = [primary_model, "gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    models_to_try = list(dict.fromkeys(fallback_models))

    use_search_tool = os.getenv("GEMINI_USE_SEARCH_TOOL", "").strip().lower() in ("1", "true", "yes")
    live_briefs = _fetch_live_csr_briefs(target_date, style)
    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": 90_000, "retry_options": {"attempts": 2, "max_delay": 3.0}},
    )

    if p1_bp.media_type == "carousel" and p1_bp.target_slides == 6:
        p1_format_note = "with EXACTLY 5 `carousel_slides` (Cover + 5 brand wins = 6 slides total; tag 5 distinct brands!)"
    elif p1_bp.media_type == "carousel":
        p1_format_note = f"with EXACTLY 3 `carousel_slides` (Cover + 3 middle + closing CTA = {p1_bp.target_slides} slides total)"
    else:
        p1_format_note = "as a single high-impact hero card (`carousel_slides: []`)"

    user_prompt = (
        f"Using the LIVE VERIFIED INDIAN CSR & IMPACT NEWS BRIEFINGS below (fetched for {target_date.isoformat()}, {target_date.strftime('%A')}), "
        f"create a genuinely varied, human-curated 4-part editorial kit (plus the 20:30 NEW REEL Story built automatically from the Reel cover). "
        f"NEVER repeat the same category or story across any two slots today!\n\n"
        f"{live_briefs}\n\n"
        f"Produce:\n"
        f"1) `feed_post` (09:00 IST — {p1_bp.title}, voice_style=`{p1_bp.voice_style}`): {p1_bp.pillar} — {p1_format_note}.\n"
        f"2) `midday_card` (13:00 IST — {p2_bp.title}, voice_style=`{p2_bp.voice_style}`): {p2_bp.pillar}. MUST be a completely different story/category from 09:00 and 19:00.\n"
        f"3) `afternoon_story` (16:30 IST — {mid_story_bp.title}, story_kind=`{mid_story_bp.story_kind}`): {mid_story_bp.pillar}. Warm, thumb-stopping interactive Story card.\n"
        f"4) `reel` (19:00 IST — {reel_bp.title}, voice_style=`{reel_bp.voice_style}`): {reel_bp.pillar}. MUST be a completely different story/category from 09:00, 13:00, and 16:30.\n\n"
        f"CRITICAL RULES:\n"
        f"- Copy exact article URL(s) from the briefings into `source_urls` (and `ORIGINAL_PHOTO_URL` into `real_photo_url` whenever clean and available).\n"
        f"- Stick strictly to verified facts and numbers — NEVER invent fake numbers or unverified handles.\n"
        f"- Reel hook MUST lead with the human story in the first 1.5s — NEVER start `hook_lines` or `vo_script` with a company/foundation name or press-release intro! Keep `vo_script` 45-62 words (18-28s total Reel) with ALL numbers/years spelled out in words.\n"
        f"- Each captioned slot MUST strictly match its assigned `voice_style` ({p1_bp.voice_style} / {p2_bp.voice_style} / {reel_bp.voice_style}) so captions feel freshly human-written.\n"
        f"- Keep photo/video search queries concise (2-4 words) for reliable Wikimedia Commons fallback, and NEVER include 'Source:' or 'Representative photo' lines in captions."
    )

    last_err: Exception | None = None
    for chosen_model in models_to_try:
        call_t0 = time.monotonic()
        print(f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] API START gemini model={chosen_model} (timeout=90s)", flush=True)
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
                "timeout": 90.0,
            }
            if use_search_tool:
                kwargs["tools"] = [{"type": "google_search"}, {"type": "url_context"}]
            interaction = client.interactions.create(**kwargs)
            raw_json = interaction.output_text
            print(f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] API END gemini model={chosen_model} in {time.monotonic() - call_t0:.2f}s", flush=True)
            if not raw_json:
                raise RuntimeError(f"Gemini ({chosen_model}) returned empty output.")
            print(f"Researched daily kit successfully using model={chosen_model}", flush=True)
            return DailyKitPlan.model_validate_json(raw_json)
        except Exception as exc:
            print(f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] Model {chosen_model} failed in {time.monotonic() - call_t0:.2f}s ({type(exc).__name__}: {exc}); trying next fallback...", flush=True)
            last_err = exc

    raise RuntimeError(f"All Gemini models failed while researching daily kit: {last_err}") from last_err

