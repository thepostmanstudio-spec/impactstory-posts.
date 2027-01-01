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
    badge: str = Field(default="", description="Optional short internal label (not stamped over the white poster header).")
    headline: str = Field(description="Clean, natural English headline only (NO Hindi/Hinglish), <= 10 words (max 2 lines on 1080x1350). NO asterisks or markup.")
    body: str = Field(description="1-2 short lines of clean, natural English context only (NO Hindi/Hinglish, <= 22 words) with verified facts/numbers.")
    stat_pill: str = Field(default="", description="Optional short verified figure for metadata/caption only.")
    photo_credit: str = Field(default="", description="Real photo credit for this slide (e.g. 'NGO Name / Courtesy', 'PIB India', 'Wikimedia Commons'). NEVER credit The Better India.")
    source_label: str = Field(default="", description="Verified independent primary source name (e.g. 'PIB India', 'DD News', 'The Hindu', 'Mongabay-India', 'Agastya Foundation'). NEVER cite The Better India.")
    photo_query: str = Field(
        default="",
        description="Deprecated — unrelated stock photos are disabled; leave empty.",
    )


class FeedPostPlan(BaseModel):
    tag: str = Field(description="Short category label for internal metadata (e.g. CSR SPOTLIGHT, NGO PARTNER).")
    headline: str = Field(
        description=(
            "Clean, natural English headline only (NO Hindi/Hinglish, <= 10 words, max 2 lines on 1080x1350 white poster). "
            "Person/community first, with exact City or number when natural. NO *asterisks*."
        )
    )
    body: str = Field(
        description="1-2 short lines of clean, natural English context only (NO Hindi/Hinglish, <= 22 words) naming the real person/community, City & State, and supporting company/NGO."
    )
    person: str = Field(description="Real person, family, or specific Indian community at the center of the story.")
    supporter: str = Field(default="", description="Supporting Indian company, CSR foundation, or NGO backing the person/community.")
    city: str = Field(description="Exact Indian City, Town, or District where the story happened (e.g. 'Pune', 'Udaipur').")
    state: str = Field(description="Exact Indian State or UT (e.g. 'Maharashtra', 'Rajasthan').")
    place: str = Field(description="Combined 'City, State' string (e.g. 'Pune, Maharashtra').")
    instagram_location_tag: str = Field(description="Suggested Instagram Location Tag (e.g. 'Pune, Maharashtra').")
    programme: str = Field(description="CSR initiative, NGO project, scholarship, or community programme name.")
    facts: list[str] = Field(description="3-6 verified facts with exact numbers and dates checked against reliable independent primary sources.")
    source_label: str = Field(description="Independent primary source name displayed at the bottom of the poster/carousel (e.g. 'PIB India', 'DD News', 'The Hindu', 'Mongabay-India', or NGO official site). NEVER 'The Better India'.")
    source_urls: list[str] = Field(description="1-3 verified independent primary/news URLs (NEVER thebetterindia.com).")
    single_source_warning: bool = Field(
        default=False,
        description="True if only a single source was found or numbers need extra owner verification.",
    )
    real_photo_url: str | None = Field(
        default=None,
        description="Direct public URL of a REAL photo of this actual story (from the verified source/NGO/press release; NO AI, NO unrelated stock, NO politicians).",
    )
    real_photo_credit: str | None = Field(
        default=None,
        description="Exact photo credit displayed at the bottom of the poster (e.g. 'Photo: NGO Name / Courtesy' or publication name).",
    )
    contains_identifiable_children: bool = Field(
        default=False,
        description="Set True whenever the story or its real photo/footage shows or is likely to show identifiable children/minors (triggers manual owner consent hold).",
    )
    children_consent_note: str = Field(
        default="",
        description="If contains_identifiable_children is True, briefly explain why manual consent check is required.",
    )
    pexels_photo_queries: list[str] = Field(
        default_factory=list,
        description="Deprecated — unrelated stock photos are disabled; leave empty.",
    )
    carousel_slides: list[CarouselSlidePlan] = Field(
        default_factory=list,
        description=(
            "Tue & Thu (5-slide carousels): EXACTLY 3 crisp middle slides (Cover + 3 middle + closing slide = 5 slides). "
            "Sun (6-slide Top 5 CSR Wins): EXACTLY 5 individual CSR win slides (Cover + 5 wins = 6 slides). "
            "Mon, Wed, Fri, Sat (single-image days): empty list []."
        ),
    )
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured corporate foundations/NGOs ONLY from the verified list or confirmed official site.",
    )
    accounts_to_tag: list[str] = Field(
        default_factory=list,
        description="Suggested relevant Instagram @accounts to tag (featured CSR foundation, NGO, local partner, or community handle).",
    )
    voice_style: str = Field(
        default="direct_storytelling",
        description="Assigned caption voice style key for 09:00 (direct_storytelling | surprising_number | relatable_question | short_punchy).",
    )
    caption: str = Field(
        description=(
            "Clean, natural English Instagram/Facebook caption ONLY (NO Hindi or Hinglish) matching the assigned 09:00 voice style, "
            "built around the real person/community (company/NGO as supporter), explicitly including exact City & State, "
            "naturally mentioning verified @handle(s), ending with ONE simple English question and 6-8 hashtags starting with #TheImpactStory #CSRIndia."
        )
    )


class MiddayCardPlan(BaseModel):
    """13:00 IST Midday Card — distinct Indian CSR/NGO/community story in clean, natural English."""

    tag: str = Field(description="Short category label for internal metadata.")
    headline: str = Field(description="Clean, natural English headline only (NO Hindi/Hinglish, <= 10 words, max 2 lines on 1080x1350 white poster). NO *asterisks*.")
    body: str = Field(description="1-2 short lines of clean, natural English context only (NO Hindi/Hinglish, <= 22 words) with person/community, City & State, and supporter.")
    person: str = Field(description="Real person or community at the center of the story.")
    supporter: str = Field(default="", description="Supporting Indian company, CSR foundation, or NGO.")
    city: str = Field(description="Exact Indian City, Town, or District.")
    state: str = Field(description="Exact Indian State or UT.")
    place: str = Field(description="Combined 'City, State' string.")
    instagram_location_tag: str = Field(description="Suggested Instagram Location Tag (e.g. 'Jaipur, Rajasthan').")
    programme: str = Field(description="CSR initiative, NGO effort, scholarship, or skill programme name.")
    facts: list[str] = Field(description="2-4 verified facts supporting the 13:00 card.")
    source_label: str = Field(description="Reliable source name displayed at the bottom of the poster.")
    source_urls: list[str] = Field(default_factory=list, description="1-2 verified URLs supporting the 13:00 card.")
    real_photo_url: str | None = Field(default=None, description="Direct URL of a REAL photo of this actual story (no AI, no stock, no politicians).")
    real_photo_credit: str | None = Field(default=None, description="Photo credit displayed at the bottom of the poster.")
    contains_identifiable_children: bool = Field(
        default=False,
        description="Set True if the story or photo shows/likely shows identifiable children/minors.",
    )
    children_consent_note: str = Field(default="", description="Reason if manual consent check is required.")
    pexels_photo_queries: list[str] = Field(
        default_factory=list,
        description="Deprecated — unrelated stock photos are disabled; leave empty.",
    )
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official @handle(s) if an organization is featured.",
    )
    accounts_to_tag: list[str] = Field(
        default_factory=list,
        description="Suggested relevant Instagram @accounts to tag.",
    )
    voice_style: str = Field(
        default="short_punchy",
        description="Assigned caption voice style key for 13:00 (must differ from 09:00 and 19:00).",
    )
    caption: str = Field(
        description=(
            "Clean, natural English caption ONLY (NO Hindi or Hinglish) matching the assigned 13:00 voice style, explicitly mentioning City & State "
            "and real person/community + CSR/NGO supporter, ending with one simple English question and 5-7 hashtags starting with #TheImpactStory #CSRIndia."
        )
    )


class InteractiveStoryPlan(BaseModel):
    """16:30 IST Afternoon Interactive Story — clean, natural English CSR/NGO/community engagement card."""

    tag: str = Field(description="Short uppercase badge (e.g. COMMUNITY POLL, IMPACT QUIZ, THIS OR THAT, GREEN TIP, ASK INDIA, WEEKLY RECAP).")
    headline: str = Field(description="<= 12 words in clean, natural English only (NO Hindi/Hinglish). Warm question or prompt on Indian CSR, NGOs, or local community impact.")
    subtext: str = Field(
        default="",
        description="<= 20 words in clean, natural English only (NO Hindi/Hinglish). Brief context line (or empty string).",
    )
    options: list[str] = Field(
        default_factory=list,
        description=(
            "Short clean English choices/steps (NO Hindi/Hinglish): 2 choices for Poll / This-or-That, 3 for Quiz/Tip/Recap, "
            "or 1 warm prompt line for Question Story."
        ),
    )
    cta_text: str = Field(
        default="Share your answer in the replies!",
        description="Short 3-7 word clean English interactive nudge at the bottom (NO Hindi/Hinglish).",
    )
    pexels_photo_queries: list[str] = Field(
        default_factory=list,
        description="Deprecated — unrelated stock photos are disabled; leave empty.",
    )


class ReelCounterPlan(BaseModel):
    value: str = Field(description="Short verified impact number in English (e.g. '₹2 Lakh', '400+ Families', '15 Villages').")
    label: str = Field(description="Short 2-5 word clean English label below the number (NO Hindi/Hinglish).")


class ReelPhrasePlan(BaseModel):
    text: str = Field(description="Short, punchy clean English on-screen text (3-6 words MAX, NO Hindi/Hinglish). NEVER repeat the opening hook headline.")
    highlight_words: list[str] = Field(description="1-2 key words from text to highlight.")


class ReelPlan(BaseModel):
    topic: str = Field(description="Fresh Indian CSR/NGO/community impact Reel story built around a real person/community, COMPLETELY DIFFERENT from 09:00, 13:00, and 16:30.")
    tag_pill: str = Field(description="Short 1-3 word uppercase label (e.g. REAL IMPACT, CSR STORY, NGO PARTNER).")
    person: str = Field(default="", description="Real person or community at the center of the Reel.")
    supporter: str = Field(default="", description="Supporting Indian company, CSR foundation, or NGO.")
    city: str = Field(description="Exact Indian City, Town, or District.")
    state: str = Field(description="Exact Indian State or UT.")
    instagram_location_tag: str = Field(description="Suggested Instagram Location Tag (e.g. 'Kochi, Kerala').")
    hook_lines: list[str] = Field(
        description=(
            "1 to 2 ultra-short clean English lines ONLY (NO Hindi/Hinglish) for the FIRST 2 SECONDS (0.0-2.0s). "
            "MUST be an emotional or surprising line using a real PERSON, PLACE (City/State), or NUMBER. "
            "NEVER start with a company press release intro."
        )
    )
    beat_problem: str = Field(default="", description="Problem beat (1-2 short clean English sentences, NO Hindi/Hinglish): real struggle faced by the person/community.")
    beat_turning_point: str = Field(default="", description="Turning Point beat (1-2 short clean English sentences, NO Hindi/Hinglish): how the person/community + CSR/NGO supporter acted.")
    beat_result: str = Field(default="", description="Result beat (1-2 short clean English sentences, NO Hindi/Hinglish): verified real-world impact with exact numbers.")
    closing_question: str = Field(
        default="What community initiative does your city need most?",
        description="ONE short clean English question to end the Reel cleanly (NO Hindi/Hinglish, NO logo outro).",
    )
    name_card_title: str = Field(description="Lower-third title (real person, community, or programme).")
    name_card_subtitle: str = Field(description="Lower-third subtitle ('City, State · Supporting NGO/CSR Partner').")
    voice_key: Literal["viraj", "ahmed", "ruhaan_soft", "monika_warm", "monika_upbeat"] = Field(
        description="Optional ElevenLabs voice matching the story's emotion."
    )
    voice_reason: str = Field(description="Short reason why this voice matches the story.")
    music_mood: Literal["emotional", "uplifting", "proud", "calm", "celebration", "warm"] = Field(
        description="Mood for selecting licensed/procedural background music."
    )
    vo_script: str = Field(
        description=(
            "50-68 word clean, natural English narration script ONLY (NO Hindi or Hinglish; 20-30s total short update; VO is optional). "
            "STRICT 5-BEAT STRUCTURE: "
            "1) Hook (first 2s — emotional/surprising line with person, place, or number), "
            "2) Problem, 3) Turning Point (introducing company/NGO as supporter), "
            "4) Result (verified numbers), 5) One Question. "
            "Use punctuation only for pauses (NO bracket cues like [pause])."
        )
    )
    counters: list[ReelCounterPlan] = Field(description="1-2 verified number callouts timed during the Result beat.")
    caption_phrases: list[ReelPhrasePlan] = Field(
        description=(
            "4-6 short sequential clean English on-screen text lines (3-6 words each, NO Hindi/Hinglish!) covering ONLY "
            "Problem -> Turning Point -> Result -> One Question (after 2.0s). "
            "CRITICAL: NEVER repeat hook_lines in caption_phrases!"
        )
    )
    pexels_video_queries: list[str] = Field(
        default_factory=list,
        description="Deprecated — unrelated stock clips are disabled; leave empty.",
    )
    real_photo_url: str | None = Field(
        default=None,
        description="Optional direct URL of a real photo of this actual story.",
    )
    real_photo_credit: str | None = Field(
        default=None,
        description="Photo/footage credit for internal audit and caption.",
    )
    contains_identifiable_children: bool = Field(
        default=False,
        description="Set True if the Reel story or footage shows/likely shows identifiable children/minors (triggers manual owner consent hold).",
    )
    children_consent_note: str = Field(default="", description="Reason if manual consent check is required.")
    facts: list[str] = Field(description="3-6 verified facts with exact figures and dates from reliable independent primary sources.")
    source_label: str = Field(description="Independent primary source name (e.g. 'PIB India', 'DD News', 'Times of India', 'Mongabay-India', or NGO official site). NEVER 'The Better India'.")
    source_urls: list[str] = Field(description="1-3 verified independent URLs supporting the Reel facts (NEVER thebetterindia.com).")
    organization_handles: list[str] = Field(
        default_factory=list,
        description="Verified official Instagram @handles of featured foundations/NGOs.",
    )
    accounts_to_tag: list[str] = Field(
        default_factory=list,
        description="Suggested relevant Instagram @accounts to tag (featured CSR foundation, NGO, local partners; NEVER @thebetterindia).",
    )
    voice_style: str = Field(
        default="surprising_number",
        description="Assigned caption voice style key for 19:00 Reel (must differ from 09:00 and 13:00).",
    )
    caption: str = Field(
        description=(
            "Clean, natural English Instagram/Facebook Reel caption ONLY (NO Hindi or Hinglish) matching the assigned 19:00 voice style, "
            "including exact City & State, real person/community + CSR/NGO supporter, verified @handle(s), "
            "ending with ONE simple English question and 6-8 hashtags starting with #TheImpactStory #CSRIndia."
        )
    )


class DailyKitPlan(BaseModel):
    feed_post: FeedPostPlan
    midday_card: MiddayCardPlan
    afternoon_story: InteractiveStoryPlan
    reel: ReelPlan
    engagement_accounts: list[str] = Field(
        description="10 relevant Indian CSR foundation, NGO, or local impact Instagram accounts to engage with (featured orgs first; NEVER @thebetterindia)."
    )
    photo_wishlist: str = Field(
        description="One-line note of what owned/permitted real photo or field footage would elevate tomorrow's kit."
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
            "\n8. SUNDAY 6-SLIDE CAROUSEL (1080x1350 EDITORIAL LAYOUT):\n"
            "   - `headline` (<= 10 words, clean English only, NO asterisks) & `body` (1-2 short clean English lines, <= 22 words) become Slide 1.\n"
            "   - Populate `carousel_slides` with EXACTLY 5 slides — one verified Indian CSR/NGO/community impact win per slide, each naming a real person/community + City & State + `photo_credit` + `source_label`.\n"
            "   - Include relevant accounts to tag in `accounts_to_tag` and verified handles in `organization_handles`.\n"
        )
    elif p1_bp.media_type == "carousel":
        carousel_guidance = (
            f"\n8. {p1_bp.target_slides}-SLIDE CAROUSEL (1080x1350 EDITORIAL LAYOUT):\n"
            "   - `headline` (<= 10 words, clean English only, NO asterisks) & `body` (1-2 short clean English lines, <= 22 words) become Slide 1.\n"
            "   - Populate `carousel_slides` with EXACTLY 3 crisp middle slides (plain English headline <= 10 words, 1-2 short clean English lines <= 22 words, `photo_credit`, `source_label`).\n"
        )
    else:
        carousel_guidance = "\n8. SINGLE-IMAGE 09:00 POST (1080x1350 PLAIN WHITE EDITORIAL LAYOUT): Leave `carousel_slides` as `[]`.\n"

    return f"""You are the senior editorial producer for @theimpactstory (Instagram + Facebook + YouTube + LinkedIn + X, India).

TARGET POSTING DATE: {target_date.isoformat()} ({target_date.strftime('%A')})
TODAY'S 5-SLOT SCHEDULE (KEEP EXACTLY THESE 5 SLOTS — ZERO CATEGORY OR TOPIC REPEATS):
{matrix_desc}

STRICT NON-NEGOTIABLE RULES FOR @theimpactstory:
1. LANGUAGE & FOCUS (STRICTLY CLEAN, NATURAL ENGLISH ONLY — NO HINDI OR HINGLISH):
   - Write ALL creatives (on-image headlines, poster context lines, carousel slides, story cards, reel covers/subtitles, VO scripts) and ALL captions/posts **strictly in clean, natural English only**. Do NOT use Hindi or Hinglish anywhere (e.g. "400 women in a Pune village doubled their income..." — never Roman Hindi like "gaon mein", "mahilaon ne", "kya aapne", etc.). Easy to read, warm, zero stiff corporate jargon.
   - Focus **EXCLUSIVELY** on Indian CSR, NGO, and real community impact stories built around a **real person or specific community**, with the company/NGO framed clearly as the **supporter**.
   - NEVER cover politics, controversies, crime, celebrity gossip, or non-impact generic fluff.
2. COMPETITOR EXCLUSION (MANDATORY — ZERO BETTER INDIA SOURCING):
   - **The Better India (`thebetterindia.com`, `@thebetterindia`) is a direct competitor.**
   - NEVER cite "The Better India" in `source_label`, NEVER include `thebetterindia.com` or `publive.online` in `source_urls` or `real_photo_url`, NEVER credit "The Better India" in `real_photo_credit`, and NEVER tag `@thebetterindia`.
   - Always cite original primary sources: NGO/Foundation official websites, PIB India, DD News, Mongabay-India, Down To Earth, The Hindu, Times of India, Indian Express, Deccan Herald, IndiaCSR, etc.
3. LOCAL SIGNALS (MANDATORY ON EVERY STORY):
   - Always fill exact `city`, `state`, `place` ("City, State"), `instagram_location_tag` (e.g. "Indore, Madhya Pradesh"), and `accounts_to_tag` (relevant CSR foundation, NGO, or local partner Instagram accounts).
   - Mention the exact City and State naturally inside the story copy and caption!
4. ACCURACY & MEDIA ETHICS:
   - Verify EVERY fact, number, person, and date against the independent primary source URLs in the briefings. NEVER invent statistics, names, or guessed handles.
   - Populate `source_label` (independent primary publication/org name) and `real_photo_credit` (exact original photo owner/credit) so they print cleanly at the bottom of Posters & Carousels.
   - Prefer real photos of the actual story (`real_photo_url` from non-competitor NGO/press/news sources when clean and free of politicians/stage PR).
5. REELS (20-30s SHORT UPDATES; 60-90s HUMAN STORIES ONLY IF ENOUGH REAL FOOTAGE EXISTS):
   - Open in the **first 2 seconds** (`hook_lines`) with an emotional or surprising clean English line using a **real person, place (City/State), or verified number** (NO Hindi or Hinglish).
   - Follow the strict 5-beat structure: **Hook -> Problem -> Turning Point -> Result -> One Question**.
   - Keep `vo_script` 50-68 words in clean, natural English only (20-30s short update; voiceover is optional).
   - Keep `caption_phrases` ultra-short (**3-6 words each**, clean English only) for large readable on-screen text covering ONLY `Problem -> Turning Point -> Result -> One Question`. **NEVER repeat `hook_lines` in `caption_phrases`!**
   - NO logo outro (end directly on the One Question).
6. POSTERS & CAROUSELS COPY LIMITS (1080x1350):
   - Headline: clean, natural English only (NO Hindi/Hinglish), **max 2 lines (<= 10 words)**, NO `*asterisks*` or markdown.
   - Bottom context (`body`): **1-2 short lines (<= 22 words)** in clean, natural English only (NO Hindi/Hinglish).
   - Always provide concise `real_photo_credit` and independent `source_label` for the bottom attribution line.
7. FRESHNESS & VERIFIED @HANDLES:
   - Prefer genuine Indian CSR/NGO/community stories from {min_pub.isoformat()} to {yesterday.isoformat()} (or verified currently-open Indian CSR scholarships/skill programmes).
   - Verified official handles: {handles_desc}
8. VOICE POOL (optional Reel VO):
{voices_desc}{carousel_guidance}
DO NOT REPEAT ANY TOPIC/PERSON/PROGRAMME COVERED IN THE LAST 60 DAYS:
{exclusion_text}
"""


def _fetch_live_csr_briefs(target_date: dt.date, style: SeriesStyle) -> str:
    """Fetch fresh, verified Indian CSR, sustainability, scholarship, and grassroots news via independent RSS feeds.

    Competitor rule: NEVER ingests or passes The Better India (thebetterindia.com) as a source.
    Optionally peeks at Better India headlines strictly as an internal reference radar and resolves
    each lead to independent primary/news sources via `-site:thebetterindia.com` search.
    """
    import html as html_lib
    import re
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests

    from automation.impact_story_rules import is_competitor_text, is_competitor_url

    wd = target_date.weekday()
    queries_by_wd = {
        0: [  # Mon: CSR Spotlight | Quick Eco Fact | Human Transformation Reel
            '(CSR OR "corporate social responsibility" OR foundation) India (education OR health OR village OR women OR skill) -site:thebetterindia.com when:7d',
            '(solar OR water OR forest OR "clean energy" OR biodiversity) India milestone OR village OR renewable -site:thebetterindia.com when:10d',
        ],
        1: [  # Tue: CSR Scholarships Carousel | Grassroots Quote | Green & ESG Innovation Reel
            '("CSR scholarship" OR "foundation scholarship" OR fellowship OR grant) India students apply -site:thebetterindia.com when:30d',
            '(ESG OR "clean tech" OR "waste to wealth" OR solar OR sustainability) India innovation OR startup OR foundation -site:thebetterindia.com when:10d',
        ],
        2: [  # Wed: NGO Partner Story | CSR in Numbers Card | Quick Feel-Good Reel
            '(NGO OR "social enterprise" OR foundation) India (impact OR farmers OR students OR women OR village) -site:thebetterindia.com when:7d',
            '(CSR OR philanthropy OR ESG) India (crore OR lakh OR percent OR report OR milestone) -site:thebetterindia.com when:14d',
        ],
        3: [  # Thu: Before->After Carousel | Free Skill Program Card | Corporate CSR Spotlight Reel
            '(village OR lake OR school OR water OR farmers) India (transformed OR revived OR restored OR empowered) CSR OR NGO -site:thebetterindia.com when:14d',
            '("free skill" OR "skill training" OR "vocational training" OR "digital literacy") India foundation OR CSR youth women -site:thebetterindia.com when:21d',
        ],
        4: [  # Fri: CSR in Numbers Infographic | Unsung Hero Card | NGO Grassroots Collab Reel
            '("CSR spend" OR "CSR initiative" OR "impact report") India (crore OR lakh OR students OR families) -site:thebetterindia.com when:10d',
            '(partnered OR collaboration OR grassroots) India NGO foundation community impact -site:thebetterindia.com when:10d',
        ],
        5: [  # Sat: Green & ESG India Post | Scholarship Alert Card | Before->After Emotional Reel
            '(ESG OR sustainability OR "green CSR" OR solar OR "water positive" OR "zero waste") India corporate OR foundation -site:thebetterindia.com when:10d',
            '(scholarship OR fellowship) India foundation students 2026 OR 2027 -site:thebetterindia.com when:30d',
        ],
        6: [  # Sun: Top 5 CSR Wins Carousel | Feel-Good Sunday Card | Best-of-Week Highlight Reel
            '(CSR OR foundation) India (launched OR partnered OR crore OR schools OR students OR healthcare) -site:thebetterindia.com when:7d',
            '("corporate social responsibility" OR "social impact") India -site:thebetterindia.com when:7d',
        ],
    }

    feed_urls: list[str] = []
    for q in queries_by_wd.get(wd, queries_by_wd[0]):
        enc = urllib.parse.quote_plus(q)
        feed_urls.append(f"https://news.google.com/rss/search?q={enc}&hl=en-IN&gl=IN&ceid=IN:en")

    # Independent, high-credibility Indian primary & editorial RSS feeds (ZERO Better India)
    feed_urls.extend(
        [
            "https://india.mongabay.com/feed/",
            "https://indiacsr.in/feed/",
            "https://www.downtoearth.org.in/rss",
            "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
        ]
    )

    hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
    seen_titles: set[str] = set()
    entries: list[dict[str, str]] = []

    def _clean(s: str) -> str:
        s = re.sub(r"<[^>]+>", " ", s or "")
        s = html_lib.unescape(s)
        return re.sub(r"\s+", " ", s).strip()

    # Optional Reference-Only Radar: peek at trending impact topics on Better India strictly to extract
    # entity keywords and track down ORIGINAL non-competitor sources (-site:thebetterindia.com).
    # Better India URLs, copy, and photos are NEVER added to `entries`.
    try:
        ref_resp = requests.get("https://thebetterindia.com/feed/", headers=hdr, timeout=8)
        if ref_resp.ok:
            ref_root = ET.fromstring(ref_resp.content)
            for ref_item in ref_root.findall(".//item")[:4]:
                ref_title = _clean(ref_item.findtext("title") or "")
                # Pull capitalized proper nouns / topic keywords for original-source lookup
                kw_tokens = [
                    w for w in re.findall(r"\b[A-Z][a-zA-Z0-9]{2,}\b", ref_title)
                    if w.lower() not in {"how", "why", "this", "that", "from", "with", "into", "meet", "india", "indian"}
                ][:5]
                if len(kw_tokens) >= 2:
                    lead_q = " ".join(kw_tokens) + " India -site:thebetterindia.com"
                    enc_lead = urllib.parse.quote_plus(lead_q)
                    feed_urls.append(f"https://news.google.com/rss/search?q={enc_lead}&hl=en-IN&gl=IN&ceid=IN:en")
    except Exception:
        pass

    for furl in feed_urls:
        try:
            r = requests.get(furl, headers=hdr, timeout=12)
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
        except Exception:
            continue
        for item in root.findall(".//item")[:6]:
            title = _clean(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            pub = _clean(item.findtext("pubDate") or "")
            desc = _clean(item.findtext("description") or "")
            source_el = _clean(item.findtext("source") or "")
            low_t = title.lower()
            if not title or low_t in seen_titles:
                continue
            # Hard competitor filter: NEVER include The Better India as a source
            if is_competitor_url(link) or is_competitor_text(title) or is_competitor_text(source_el) or is_competitor_text(desc):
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

            # For direct non-Google-News independent articles (Mongabay, IndiaCSR, Down To Earth, PIB), extract og:image
            og_img = ""
            if link and "news.google.com" not in link and not is_competitor_url(link):
                try:
                    ar = requests.get(link, headers=hdr, timeout=8, allow_redirects=True)
                    if ar.ok and not is_competitor_url(ar.url):
                        m = re.search(
                            r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                            ar.text[:40000],
                            re.I,
                        )
                        if m and not is_competitor_url(m.group(1)):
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
            if len(entries) >= 24:
                break

    if not entries:
        return "(No live RSS entries returned — rely strictly on verified, independent Indian CSR/NGO primary programmes.)"

    lines = ["LIVE VERIFIED INDEPENDENT INDIAN CSR & IMPACT NEWS BRIEFINGS (ZERO competitor Better India links):"]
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
    """Research tomorrow's varied 5-slot kit via live RSS briefings + Gemini Interactions API (Paid -> Free key fallback)."""
    from google import genai  # imported lazily so offline/test runs work without API key
    from automation.gemini_client import (
        get_gemini_key_chain,
        is_gemini_credit_or_quota_error,
        mark_paid_key_exhausted,
    )

    key_chain = get_gemini_key_chain()
    if not key_chain:
        raise RuntimeError(
            "Missing Gemini API key: set GEMINI_API_KEY (billed) and/or GEMINI_API_KEY_FREE (free fallback)."
        )

    style = get_series_for_date(target_date)
    p1_bp = get_slot_blueprint(target_date, "p1")
    p2_bp = get_slot_blueprint(target_date, "p2")
    mid_story_bp = get_slot_blueprint(target_date, "story_mid")
    reel_bp = get_slot_blueprint(target_date, "reel")

    primary_model = (model or os.getenv("GEMINI_MODEL") or "gemini-helium").strip() or "gemini-helium"
    fallback_models = [
        primary_model,
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    models_to_try = list(dict.fromkeys(fallback_models))

    use_search_tool = os.getenv("GEMINI_USE_SEARCH_TOOL", "").strip().lower() in ("1", "true", "yes")
    live_briefs = _fetch_live_csr_briefs(target_date, style)

    if p1_bp.media_type == "carousel" and p1_bp.target_slides == 6:
        p1_format_note = "with EXACTLY 5 `carousel_slides` (Cover + 5 brand wins = 6 slides total; tag 5 distinct brands!)"
    elif p1_bp.media_type == "carousel":
        p1_format_note = f"with EXACTLY 3 `carousel_slides` (Cover + 3 middle + closing CTA = {p1_bp.target_slides} slides total)"
    else:
        p1_format_note = "as a single high-impact hero card (`carousel_slides: []`)"

    user_prompt = (
        f"Using the LIVE VERIFIED INDIAN CSR & IMPACT NEWS BRIEFINGS below (fetched for {target_date.isoformat()}, {target_date.strftime('%A')}), "
        f"create a 4-part clean, natural English editorial kit (plus the 20:30 NEW REEL Story built from the Reel cover). "
        f"NEVER repeat the same category or story across any two slots today!\n\n"
        f"{live_briefs}\n\n"
        f"Produce:\n"
        f"1) `feed_post` (09:00 IST — {p1_bp.title}, voice_style=`{p1_bp.voice_style}`): {p1_bp.pillar} — {p1_format_note}.\n"
        f"2) `midday_card` (13:00 IST — {p2_bp.title}, voice_style=`{p2_bp.voice_style}`): {p2_bp.pillar}. Distinct story/category from 09:00 and 19:00.\n"
        f"3) `afternoon_story` (16:30 IST — {mid_story_bp.title}, story_kind=`{mid_story_bp.story_kind}`): {mid_story_bp.pillar}. Clean, natural English interactive Story card.\n"
        f"4) `reel` (19:00 IST — {reel_bp.title}, voice_style=`{reel_bp.voice_style}`): {reel_bp.pillar}. Distinct story/category from 09:00, 13:00, and 16:30.\n\n"
        f"CRITICAL RULES:\n"
        f"- Write ALL copy (headlines, poster context, carousel slides, captions, stories, Reel hook/script/subtitles/phrases) strictly in clean, natural English ONLY — do NOT use Hindi or Hinglish anywhere.\n"
        f"- Anchor EVERY story around a real person or community in India (with company/NGO as supporter), and ALWAYS fill exact `city`, `state`, `instagram_location_tag`, and `accounts_to_tag`.\n"
        f"- Copy exact article URL(s) from the briefings into `source_urls`, `ORIGINAL_PHOTO_URL` into `real_photo_url`, and concise `real_photo_credit` + `source_label` for the poster footer. Leave stock query lists empty.\n"
        f"- Set `contains_identifiable_children=true` on any slot whose story or photo/footage shows or is likely to show identifiable children/minors.\n"
        f"- Poster/Carousel headlines MUST be plain black text (<= 10 words, max 2 lines, NO asterisks) and bottom context MUST be 1-2 short lines (<= 22 words).\n"
        f"- Reel MUST open in first 2s (`hook_lines`) with an emotional/surprising line using a person, place, or number, follow Hook -> Problem -> Turning Point -> Result -> One Question (50-68 words for 20-30s), keep `caption_phrases` short (3-6 words) and NEVER repeat `hook_lines` in `caption_phrases`."
    )

    last_err: Exception | None = None
    system_instruction = _build_system_prompt(target_date, style, recent_topics)
    schema = DailyKitPlan.model_json_schema()

    for key_idx, (tier, api_key) in enumerate(key_chain):
        client = genai.Client(
            api_key=api_key,
            http_options={"timeout": 90_000, "retry_options": {"attempts": 2, "max_delay": 3.0}},
        )
        has_next_key = key_idx + 1 < len(key_chain)
        for chosen_model in models_to_try:
            call_t0 = time.monotonic()
            print(
                f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] "
                f"API START gemini key={tier} model={chosen_model} (timeout=90s)",
                flush=True,
            )
            try:
                kwargs: dict = {
                    "model": chosen_model,
                    "system_instruction": system_instruction,
                    "input": user_prompt,
                    "response_format": {
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                    "timeout": 90.0,
                }
                if use_search_tool:
                    kwargs["tools"] = [{"type": "google_search"}, {"type": "url_context"}]
                interaction = client.interactions.create(**kwargs)
                raw_json = interaction.output_text
                print(
                    f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] "
                    f"API END gemini key={tier} model={chosen_model} in {time.monotonic() - call_t0:.2f}s",
                    flush=True,
                )
                if not raw_json:
                    raise RuntimeError(f"Gemini ({tier}/{chosen_model}) returned empty output.")
                print(f"Researched daily kit successfully using key={tier} model={chosen_model}", flush=True)
                return DailyKitPlan.model_validate_json(raw_json)
            except Exception as exc:
                print(
                    f"[research {dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%SZ')}] "
                    f"key={tier} model={chosen_model} failed in {time.monotonic() - call_t0:.2f}s "
                    f"({type(exc).__name__}: {exc}); trying next...",
                    flush=True,
                )
                last_err = exc
                if tier == "paid" and is_gemini_credit_or_quota_error(exc):
                    mark_paid_key_exhausted(str(exc))
                    if has_next_key:
                        break  # Immediately switch to GEMINI_API_KEY_FREE without wasting more 402 calls

    raise RuntimeError(f"All Gemini models failed while researching daily kit: {last_err}") from last_err

