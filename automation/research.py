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

from automation.config import VOICE_POOL, SeriesStyle, get_series_for_date


class FeedPostPlan(BaseModel):
    tag: str = Field(description="Short uppercase tag pill matching the weekday series (e.g. MONDAY HERO).")
    headline: str = Field(description="<= 14 words. Wrap ONE key punchy phrase in *asterisks* for accent highlight.")
    body: str = Field(description="<= 42 words. Warm, factual, celebratory summary with concrete numbers.")
    person: str = Field(description="Person, group, or organisation featured.")
    place: str = Field(description="Village, city, and state in India.")
    programme: str = Field(description="Initiative, programme, or achievement name.")
    facts: list[str] = Field(description="3-6 verified facts with exact numbers and dates from sources.")
    source_label: str = Field(description="Short citation for image credit, e.g. 'The Better India & PTI (22 Dec 2026)'.")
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
        description="Credit label if real_photo_url is provided (e.g. 'Photo: PIB').",
    )
    pexels_photo_queries: list[str] = Field(
        description="3 specific documentary Pexels photo search queries depicting Indian scenes matching the story."
    )
    caption: str = Field(
        description=(
            "Instagram/Facebook caption: 1-line hook with one emoji, 2-4 warm story lines, "
            "a question or 'Save this 🔖' CTA, and 6-8 hashtags starting with #TheImpactStory. "
            "NEVER add 'Source:', 'Sources:', or 'Representative photo' lines."
        )
    )


class ReelCounterPlan(BaseModel):
    value: str = Field(description="Short impact number (e.g. '127th', '43,720', '72.5', '100%').")
    label: str = Field(description="Short 3-6 word label below the number.")


class ReelPhrasePlan(BaseModel):
    text: str = Field(description="Short on-screen caption chunk (4-9 words) matching the voiceover.")
    highlight_words: list[str] = Field(description="1-2 key words from text to highlight in accent colour.")


class ReelPlan(BaseModel):
    topic: str = Field(description="Fresh (<48h) trending India-positive Reel topic, DIFFERENT from the feed post.")
    tag_pill: str = Field(description="Short 1-3 word uppercase pill (e.g. BIG NEWS, GOOD NEWS, INDIA RISING).")
    hook_lines: list[str] = Field(
        description="2 to 4 short lines for the opening hook card (first line = biggest number or punchiest 2-4 words)."
    )
    name_card_title: str = Field(description="Lower-third title (person, report, organisation, or place).")
    name_card_subtitle: str = Field(description="Lower-third subtitle (date, city/state, or official milestone).")
    voice_key: Literal["viraj", "ahmed", "ruhaan_soft", "monika_warm", "monika_upbeat"] = Field(
        description="Voice from the 5-voice pool chosen to match the story's emotion."
    )
    voice_reason: str = Field(description="Short reason why this voice matches the story.")
    music_mood: Literal["emotional", "uplifting", "proud", "calm", "celebration", "warm"] = Field(
        description="Mood for selecting a non-AI background music bed."
    )
    vo_script: str = Field(
        description=(
            "55-72 word natural Indian-English narration script (~22-27 seconds). "
            "Use punctuation only for pauses (NO bracket cues like [pause]). "
            "Spell out ALL numbers and years in words for clean TTS (e.g. 'forty-three thousand', 'twenty twenty-six')."
        )
    )
    counters: list[ReelCounterPlan] = Field(description="2-3 verified number cards timed across the middle of the Reel.")
    caption_phrases: list[ReelPhrasePlan] = Field(
        description="6-9 sequential on-screen caption phrases covering the full voiceover script."
    )
    pexels_video_queries: list[str] = Field(
        description="6-8 specific Indian documentary Pexels video/photo queries matching each beat of the script."
    )
    facts: list[str] = Field(description="3-6 verified facts with exact figures and dates.")
    source_label: str = Field(description="Short source citation for internal audit log only (NOT displayed on post/caption).")
    source_urls: list[str] = Field(description="2+ verified URLs supporting the Reel facts.")
    caption: str = Field(
        description=(
            "Instagram/Facebook Reel caption: 1-line hook with 1 emoji, 2-4 lines with key stats, "
            "warm share CTA, and 6-8 hashtags starting with #TheImpactStory. "
            "NEVER add 'Source:', 'Sources:', or 'Representative footage' lines."
        )
    )


class DailyKitPlan(BaseModel):
    feed_post: FeedPostPlan
    reel: ReelPlan
    engagement_accounts: list[str] = Field(
        description="10 relevant Indian Instagram accounts/publications to engage with (top 3 most relevant first)."
    )
    photo_wishlist: str = Field(
        description="One-line suggestion of a real photo/clip that would elevate tomorrow's kit if the owner has one."
    )


def _build_system_prompt(target_date: dt.date, style: SeriesStyle, recent_topics: list[str]) -> str:
    voices_desc = "\n".join(
        f"- `{k}` ({v['name']}, {v['style']}): {v['best_for']}"
        for k, v in VOICE_POOL.items()
    )
    exclusion_text = "\n".join(f"- {t}" for t in recent_topics[-40:]) if recent_topics else "- (none yet)"
    yesterday = target_date - dt.timedelta(days=1)
    min_pub = target_date - dt.timedelta(days=3)

    return f"""You are the senior editorial producer for @theimpactstory (Instagram + Facebook, Mogli Media, India).

TARGET POSTING DATE: {target_date.isoformat()} ({target_date.strftime('%A')})
TODAY'S FEED SERIES: {style.name} (pillar: {style.pillar}, default tag: {style.tag_default})

NON-NEGOTIABLE EDITORIAL RULES:
1. TONE: Warm, inspiring, celebratory — like The Better India. Companies must see us as a friend showcasing their good work, never a watchdog.
   - NEVER use: "proof", "exposed", "audit", "only X% spent", unspent CSR funds, controversies, politics, religion-based angles, tragedy-led hooks, or unverified medical claims.
   - Say "social good" or "good work" in headlines rather than "CSR".
2. FRESHNESS: Both stories MUST be genuine news published between {min_pub.isoformat()} and {yesterday.isoformat()} (within the last 48-72 hours). Check publication dates before selecting! Do NOT pick old evergreen stories unless a brand-new milestone happened in the last 48 hours.
3. ACCURACY: Every name, number, place, and date MUST be verified directly from primary sources (PIB, ministry/state releases, company/NGO newsrooms, csr.gov.in) or at least TWO independent reliable Indian publications (The Hindu, Indian Express, PTI, Deccan Herald, The Better India, YourStory SocialStory, Down To Earth, India CSR, Mongabay India, ET, BusinessLine, Lokmat, TOI). Never invent quotes, stats, or Instagram handles.
4. SEPARATE TOPICS: The 09:00 Feed Post and the 19:00 Reel MUST be two completely different stories.
5. ACTUAL ORIGINAL PHOTOS FIRST (owner rule, 23 Dec 2026): Always find and populate `real_photo_url` with a direct high-res original photo URL from the source article, NGO, company newsroom, or official release (skipping only photos with identifiable politicians/ministers).
6. NO SOURCE OR REPRESENTATIVE LINES (owner rule, 23 Dec 2026): NEVER include "Source:", "Sources:", "Representative photo", or "Representative footage" lines in captions (keep sources in `source_urls` / `source_label` metadata only).
7. VISUAL QUERIES: All Pexels fallback queries must depict authentic Indian people/scenes (include "india" or "indian" where natural; avoid generic western offices/cities).
8. VOICE POOL (pick by story emotion for the Reel):
{voices_desc}

DO NOT REPEAT ANY TOPIC/PERSON/PROGRAMME COVERED IN THE LAST 60 DAYS:
{exclusion_text}
"""


def research_daily_kit(
    target_date: dt.date,
    recent_topics: list[str],
    model: str | None = None,
) -> DailyKitPlan:
    """Use Gemini Interactions API with Google Search + URL Context to produce tomorrow's verified kit."""
    from google import genai  # imported lazily so offline/test runs work without API key

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    style = get_series_for_date(target_date)
    chosen_model = model or os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
    client = genai.Client(api_key=api_key)

    user_prompt = (
        f"Research India-positive news published in the last 48 hours before {target_date.isoformat()} "
        f"using Google Search and verify details on the source pages.\n\n"
        f"Produce:\n"
        f"1) One 09:00 Feed Post matching the {target_date.strftime('%A')} series: '{style.name}' ({style.pillar}).\n"
        f"2) One 19:00 VO-first Reel on a DIFFERENT, high-impact, trending India-positive story from the last 48 hours.\n\n"
        f"Ensure the Reel VO script is 55-72 words with all numbers spelled out in English words, "
        f"the Feed Post headline is <= 14 words with one *highlighted* phrase, and every figure matches the sources you read."
    )

    interaction = client.interactions.create(
        model=chosen_model,
        system_instruction=_build_system_prompt(target_date, style, recent_topics),
        input=user_prompt,
        tools=[
            {"type": "google_search"},
            {"type": "url_context"},
        ],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": DailyKitPlan.model_json_schema(),
        },
    )

    raw_json = interaction.output_text
    if not raw_json:
        raise RuntimeError("Gemini returned empty output while researching daily kit.")
    return DailyKitPlan.model_validate_json(raw_json)
