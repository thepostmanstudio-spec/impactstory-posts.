"""Brand configuration, weekday series rules, voice pool, page lock, and history helpers."""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
BRANDS_DIR = REPO_ROOT / "brands"
FONTS_DIR = REPO_ROOT / "engine" / "fonts"
LOGOS_DIR = REPO_ROOT / "assets" / "logos"
POSTS_DIR = REPO_ROOT / "posts"
MEDIA_DIR = REPO_ROOT / "media"

IST = ZoneInfo("Asia/Kolkata")
HANDLE = "@theimpactstory"
REPO_SLUG = os.getenv("GITHUB_REPOSITORY", "thepostmanstudio-spec/impactstory-posts.")
REPO_BRANCH = os.getenv("IMPACTSTORY_BRANCH", "main")

# Hard page lock from README.md (owner rule: NEVER publish to any other page/account)
LOCKED_IG_USER_ID = "30356690913932651"
LOCKED_FB_PAGE_ID = "1537359822783407"
LOCKED_YT_CHANNEL_ID = "UCp-V4j8HiY2Tos6LEvotAgw"
LOCKED_YT_HANDLE = "@theimpactstory"
LOCKED_YT_CATEGORY_ID = "22"
LOCKED_LINKEDIN_COMPANY_SLUG = "theimpactstory"
LOCKED_LINKEDIN_ORG_ID = os.getenv("LOCKED_LINKEDIN_ORG_ID", "").strip()
LOCKED_X_HANDLE = os.getenv("LOCKED_X_HANDLE", "@impactstoryin").strip() or "@impactstoryin"
LOCKED_X_USER_ID = os.getenv("LOCKED_X_USER_ID", "2138251563416326144").strip() or "2138251563416326144"
LOCKED_IG_USERNAME = "theimpactstory"
LOCKED_FB_PAGE_NAME = "The Impact Story"
LOCKED_IG_COMPOSIO_ACCOUNT = (
    os.getenv("COMPOSIO_IG_ACCOUNT_ID_IMPACT", "theimpactstory").strip()
    or "theimpactstory"
)
LOCKED_FB_COMPOSIO_ACCOUNT = (
    os.getenv("COMPOSIO_FB_ACCOUNT_ID_IMPACT", "facebook_seege-cork").strip()
    or "facebook_seege-cork"
)
LOCKED_YT_COMPOSIO_ACCOUNT = (
    os.getenv("COMPOSIO_YT_ACCOUNT_ID_IMPACT", "youtube_built-nam").strip()
    or "youtube_built-nam"
)
LOCKED_LINKEDIN_COMPOSIO_ACCOUNT = (
    os.getenv("COMPOSIO_LINKEDIN_ACCOUNT_ID_IMPACT", "linkedin_ich-peen").strip()
    or "linkedin_ich-peen"
)
LOCKED_X_COMPOSIO_ACCOUNT = (
    os.getenv("COMPOSIO_X_ACCOUNT_ID_IMPACT", "twitter_awner-ebb").strip()
    or "twitter_awner-ebb"
)


@dataclass(frozen=True)
class SeriesStyle:
    name: str
    tag_default: str
    pillar: str
    panel_hex: str
    pill_hex: str
    pill_text_hex: str
    headline_hex: str
    highlight_hex: str
    body_hex: str
    credit_hex: str
    logo_variant: str  # "white" | "on-gold" | "mono-teal"
    post_format: str = "single"  # "single" | "carousel"


# 4 human-curated caption voice & hook styles rotated across slots (clean, natural English only; person/community first)
CAPTION_VOICE_STYLES: dict[str, dict[str, str]] = {
    "direct_storytelling": {
        "label": "Direct English Storytelling",
        "guidance": (
            "Write strictly in clean, natural English only (NO Hindi or Hinglish). Open right inside a real person or "
            "community's moment in their exact City & State, with the supporting company/NGO introduced as partner. "
            "2 to 3 crisp short paragraphs, ending with one simple question."
        ),
    },
    "surprising_number": {
        "label": "Surprising Number Hook (English)",
        "guidance": (
            "Write strictly in clean, natural English only (NO Hindi or Hinglish). Lead line 1 with ONE striking, verified number tied to a real person, "
            "community, and City & State, then show how the NGO/CSR partner supported them on the ground. "
            "End with one relatable question."
        ),
    },
    "relatable_question": {
        "label": "Relatable Question Hook (English)",
        "guidance": (
            "Write strictly in clean, natural English only (NO Hindi or Hinglish). Open with a genuine question any Indian reader relates to, "
            "then introduce the real person/community (with exact City & State) solving it alongside their CSR/NGO partner. "
            "Close by inviting readers to reply or tag someone."
        ),
    },
    "short_punchy": {
        "label": "Short Crisp Punchy (English)",
        "guidance": (
            "Ultra-tight, easy-to-read clean English only (NO Hindi or Hinglish) — 2 to 3 short lines, zero fluff, zero corporate jargon. "
            "Lead with the real person/community + City & State, mention the CSR/NGO supporter cleanly, "
            "and end with one simple question."
        ),
    },
}


@dataclass(frozen=True)
class SlotBlueprint:
    """Blueprint for one scheduled IST slot in the 5-slot daily mix-and-match matrix."""

    id: str  # "p1" | "p2" | "story_mid" | "reel" | "story"
    slot: str  # "09:00" | "13:00" | "16:30" | "19:00" | "20:30"
    title: str  # Human-readable slot format title
    category: str  # Unique category key per day (never repeated across slots on the same day)
    media_type: str  # "image" | "carousel" | "story" | "reel"
    tag_default: str  # Short uppercase badge/pill default
    pillar: str  # Editorial direction for this specific slot
    voice_style: str = ""  # Key in CAPTION_VOICE_STYLES (for captioned feed/reel slots)
    target_slides: int = 1  # Total slides for carousels (5 on Tue/Thu, 6 on Sun)
    story_kind: str = ""  # "poll" | "quiz" | "this_or_that" | "tip" | "question" | "recap" | "reel_promo"


# 7-day 09:00 primary visual series palette (kept backward compatible for get_series_for_date)
SERIES_BY_WEEKDAY: dict[int, SeriesStyle] = {
    0: SeriesStyle(  # Monday — 09:00 CSR Spotlight
        name="CSR Spotlight",
        tag_default="CSR SPOTLIGHT",
        pillar="Indian corporate CSR flagship programme told through human/beneficiary impact",
        panel_hex="#1E3A5F",
        pill_hex="#7CC4FA",
        pill_text_hex="#0C2440",
        headline_hex="#FFFFFF",
        highlight_hex="#7CC4FA",
        body_hex="#E6F0FA",
        credit_hex="#B8D2EC",
        logo_variant="white",
        post_format="single",
    ),
    1: SeriesStyle(  # Tuesday — 09:00 5-Slide CSR Scholarships Carousel
        name="CSR Scholarships Carousel",
        tag_default="CSR SCHOLARSHIPS",
        pillar="Indian corporate CSR scholarships, fellowships, or public education grants students can apply for",
        panel_hex="#005B50",
        pill_hex="#E8B04B",
        pill_text_hex="#0F3333",
        headline_hex="#FFFFFF",
        highlight_hex="#E8B04B",
        body_hex="#EAF4F2",
        credit_hex="#BFE0D8",
        logo_variant="white",
        post_format="carousel",
    ),
    2: SeriesStyle(  # Wednesday — 09:00 NGO Partner Story
        name="NGO Partner Story",
        tag_default="NGO PARTNER",
        pillar="Indian NGO, foundation partner, or grassroots changemaker driving community transformation",
        panel_hex="#6B1E2E",
        pill_hex="#E8B04B",
        pill_text_hex="#3D0F18",
        headline_hex="#FFFFFF",
        highlight_hex="#E8B04B",
        body_hex="#FAEAEE",
        credit_hex="#E2BFC7",
        logo_variant="white",
        post_format="single",
    ),
    3: SeriesStyle(  # Thursday — 09:00 5-Slide Before→After Carousel
        name="Before→After Transformation",
        tag_default="BEFORE → AFTER",
        pillar="Before-and-after village, school, water, healthcare, or livelihood transformation powered by Indian CSR or NGOs",
        panel_hex="#005B50",
        pill_hex="#E8B04B",
        pill_text_hex="#0F3333",
        headline_hex="#FFFFFF",
        highlight_hex="#E8B04B",
        body_hex="#EAF4F2",
        credit_hex="#BFE0D8",
        logo_variant="white",
        post_format="carousel",
    ),
    4: SeriesStyle(  # Friday — 09:00 CSR in Numbers Infographic
        name="CSR in Numbers Infographic",
        tag_default="CSR IN NUMBERS",
        pillar="Indian CSR, philanthropy, ESG, renewable energy, and social impact data milestone",
        panel_hex="#22302F",
        pill_hex="#F28C28",
        pill_text_hex="#3A1C02",
        headline_hex="#FFFFFF",
        highlight_hex="#F28C28",
        body_hex="#E6EFEF",
        credit_hex="#B8C9C8",
        logo_variant="white",
        post_format="single",
    ),
    5: SeriesStyle(  # Saturday — 09:00 Green & ESG India Post
        name="Green & ESG India",
        tag_default="GREEN & ESG",
        pillar="Indian corporate sustainability, clean energy, water positivity, zero waste, and green CSR initiatives",
        panel_hex="#1E3A5F",
        pill_hex="#7CC4FA",
        pill_text_hex="#0C2440",
        headline_hex="#FFFFFF",
        highlight_hex="#7CC4FA",
        body_hex="#E6F0FA",
        credit_hex="#B8D2EC",
        logo_variant="white",
        post_format="single",
    ),
    6: SeriesStyle(  # Sunday — 09:00 6-Slide Top 5 CSR Wins Carousel (tags 5 brands!)
        name="Top 5 CSR Wins Carousel",
        tag_default="TOP 5 CSR WINS",
        pillar="Weekly roundup of 5 inspiring Indian corporate CSR, foundation, and NGO impact wins from this week (tag 5 brands)",
        panel_hex="#E8B04B",
        pill_hex="#005B50",
        pill_text_hex="#FFFFFF",
        headline_hex="#063F39",
        highlight_hex="#FFFFFF",
        body_hex="#103B36",
        credit_hex="#2D524C",
        logo_variant="on-gold",
        post_format="carousel",
    ),
}


# Per-slot mix-and-match matrix across 5 dynamic IST slots (never repeating a category on the same day)
DAILY_SLOT_MATRIX: dict[int, tuple[SlotBlueprint, ...]] = {
    0: (  # Monday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="CSR Spotlight",
            category="csr_spotlight",
            media_type="image",
            tag_default="CSR SPOTLIGHT",
            pillar="Indian corporate CSR flagship programme told through real human/beneficiary impact",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Quick Eco Fact",
            category="eco_fact",
            media_type="image",
            tag_default="QUICK ECO FACT",
            pillar="One crisp, verified Indian green energy, water conservation, biodiversity, or climate-action fact people love sharing",
            voice_style="short_punchy",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Poll Story",
            category="interactive_poll",
            media_type="story",
            tag_default="COMMUNITY POLL",
            pillar="Warm 2-option poll asking followers about an everyday sustainability, education, or kindness habit in India",
            story_kind="poll",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Human Transformation Reel",
            category="human_transformation",
            media_type="reel",
            tag_default="REAL CHANGE",
            pillar="Heartwarming individual or village life-transformation story in India — lead with the person's moment, NOT a company name",
            voice_style="surprising_number",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    1: (  # Tuesday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="5-Slide CSR Scholarships Carousel",
            category="csr_scholarships",
            media_type="carousel",
            tag_default="CSR SCHOLARSHIPS",
            pillar="5-slide save-worthy guide to active Indian corporate CSR scholarships, fellowships, or student grants people can apply for",
            voice_style="relatable_question",
            target_slides=5,
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Grassroots Quote",
            category="grassroots_quote",
            media_type="image",
            tag_default="GRASSROOTS VOICE",
            pillar="Inspiring, authentic quote or lived wisdom from an Indian rural changemaker, teacher, farmer, or NGO founder",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Quiz Story",
            category="interactive_quiz",
            media_type="story",
            tag_default="IMPACT QUIZ",
            pillar="Fun 3-option multiple-choice trivia quiz celebrating a real Indian sustainability, literacy, or social-impact milestone",
            story_kind="quiz",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Green & ESG Innovation Reel",
            category="green_esg_innovation",
            media_type="reel",
            tag_default="GREEN INDIA",
            pillar="Breakthrough Indian clean-tech, solar, waste-to-wealth, or circular-economy innovation changing real lives on the ground",
            voice_style="short_punchy",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    2: (  # Wednesday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="NGO Partner Story",
            category="ngo_partner",
            media_type="image",
            tag_default="NGO PARTNER",
            pillar="Deep human-interest spotlight on a credible Indian NGO or foundation partner solving a real community problem",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="CSR in Numbers Card",
            category="csr_numbers",
            media_type="image",
            tag_default="CSR IN NUMBERS",
            pillar="One verified, eye-opening Indian CSR or philanthropy data point turned into an instant-read stat card",
            voice_style="surprising_number",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="This-or-That Story",
            category="interactive_this_or_that",
            media_type="story",
            tag_default="THIS OR THAT",
            pillar="Playful 2-choice This-or-That story around eco-living, volunteering, or supporting local Indian artisans",
            story_kind="this_or_that",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Community Impact Reel",
            category="feel_good_quick",
            media_type="reel",
            tag_default="REAL IMPACT",
            pillar="20-30s Indian NGO or CSR community impact story built around a real person/community in a specific City & State (company/NGO as supporter)",
            voice_style="relatable_question",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    3: (  # Thursday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="5-Slide Before→After Carousel",
            category="before_after_transformation",
            media_type="carousel",
            tag_default="BEFORE → AFTER",
            pillar="5-slide visual journey (Before -> Action -> Numbers -> Today) of an Indian village, lake, school, or livelihood transformed",
            voice_style="surprising_number",
            target_slides=5,
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Free Skill Program Card",
            category="free_skill_program",
            media_type="image",
            tag_default="FREE SKILL PROGRAM",
            pillar="Verified free vocational, digital, coding, or livelihood skill programme offered by an Indian foundation or CSR arm",
            voice_style="relatable_question",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Sustainability Tip Story",
            category="sustainability_tip",
            media_type="story",
            tag_default="GREEN TIP",
            pillar="One practical, zero-preachy Indian household sustainability habit broken into 3 easy steps",
            story_kind="tip",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Corporate CSR Spotlight Reel",
            category="corporate_csr_spotlight",
            media_type="reel",
            tag_default="CSR IMPACT",
            pillar="Flagship Indian corporate CSR initiative told human-first — open with the beneficiary outcome before naming the company",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    4: (  # Friday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="CSR in Numbers Infographic",
            category="csr_numbers_infographic",
            media_type="image",
            tag_default="CSR IN NUMBERS",
            pillar="High-impact verified Indian CSR, ESG, healthcare, or rural-impact milestone visualised around standout figures",
            voice_style="surprising_number",
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Unsung Hero Card",
            category="unsung_hero",
            media_type="image",
            tag_default="UNSUNG HERO",
            pillar="Warm portrait of an everyday Indian changemaker — teacher, nurse, farmer, innovator, or volunteer quietly transforming lives",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Poll Story",
            category="interactive_poll",
            media_type="story",
            tag_default="FRIDAY POLL",
            pillar="Engaging 2-option community poll asking which social-impact theme or cause followers want featured next week",
            story_kind="poll",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="NGO Grassroots Collab Reel",
            category="ngo_grassroots_collab",
            media_type="reel",
            tag_default="NGO COLLAB",
            pillar="Powerful corporate-NGO or community partnership story in India showing what happens when grassroots teams get backed",
            voice_style="short_punchy",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    5: (  # Saturday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="Green & ESG India Post",
            category="green_esg_india",
            media_type="image",
            tag_default="GREEN & ESG",
            pillar="Indian corporate sustainability, solar, water positivity, reforestation, or zero-waste initiative delivering measurable climate impact",
            voice_style="relatable_question",
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Scholarship Alert Card",
            category="scholarship_alert",
            media_type="image",
            tag_default="SCHOLARSHIP ALERT",
            pillar="Actionable, verified Indian foundation/CSR scholarship or fellowship alert with clear eligibility and benefit details",
            voice_style="short_punchy",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Question Story",
            category="interactive_question",
            media_type="story",
            tag_default="ASK INDIA",
            pillar="Open-ended warm question box inviting followers to nominate a local hero, NGO, or inspiring community story from their city",
            story_kind="question",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Before→After Emotional Reel",
            category="before_after_emotional",
            media_type="reel",
            tag_default="TRANSFORMATION",
            pillar="Deeply human before-and-after transformation Reel — start inside the struggle or turning point and build to the joyful outcome",
            voice_style="direct_storytelling",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
    6: (  # Sunday
        SlotBlueprint(
            id="p1",
            slot="09:00",
            title="6-Slide Top 5 CSR Wins Carousel",
            category="top5_csr_wins",
            media_type="carousel",
            tag_default="TOP 5 CSR WINS",
            pillar="6-slide Sunday roundup (Cover + 5 individual CSR win slides) celebrating 5 verified Indian corporate/NGO impact wins and tagging 5 brands",
            voice_style="short_punchy",
            target_slides=6,
        ),
        SlotBlueprint(
            id="p2",
            slot="13:00",
            title="Community Impact Card",
            category="feel_good_sunday",
            media_type="image",
            tag_default="COMMUNITY IMPACT",
            pillar="Warm Sunday Indian CSR, NGO, or real community impact story built around a real person/community in a specific City & State (company/NGO as supporter)",
            voice_style="relatable_question",
        ),
        SlotBlueprint(
            id="story_mid",
            slot="16:30",
            title="Weekly Recap Story",
            category="weekly_recap",
            media_type="story",
            tag_default="WEEKLY RECAP",
            pillar="Crisp 3-bullet Sunday recap highlighting the week's brightest Indian impact milestones and inviting followers to save their favourite",
            story_kind="recap",
        ),
        SlotBlueprint(
            id="reel",
            slot="19:00",
            title="Best-of-Week Highlight Reel",
            category="best_of_week_highlight",
            media_type="reel",
            tag_default="WEEK IN IMPACT",
            pillar="Celebratory Sunday highlight Reel showcasing an unforgettable verified Indian impact win from the week — human hook first",
            voice_style="surprising_number",
        ),
        SlotBlueprint(
            id="story",
            slot="20:30",
            title="NEW REEL Story",
            category="reel_promo",
            media_type="story",
            tag_default="NEW REEL",
            pillar="Promo story framing tonight's 19:00 Reel cover",
            story_kind="reel_promo",
        ),
    ),
}

# Verified official Instagram handles of Indian CSR foundations & NGOs (checked directly from org websites)
VERIFIED_CSR_HANDLES: dict[str, str] = {
    "Tata Trusts": "@tata_trusts",
    "Reliance Foundation": "@reliancefoundation",
    "SBI Foundation": "@sbifoundation",
    "Adani Foundation": "@foundation.adani",
    "Wipro Foundation": "@wipro.foundation",
    "Tech Mahindra Foundation": "@tech_mahindra_foundation",
    "Project Nanhi Kali": "@nanhikali",
    "Mahindra Group": "@mahindrarise",
    "The Hans Foundation": "@thehansfoundation",
    "Dr. Reddy's Foundation": "@drf_india",
    "HDFC Bank": "@hdfcbank",
    "HCLTech": "@hcltech",
    "ITC Limited": "@itc_limited",
    "JSW Group": "@jsw.group",
    "Godrej Enterprises Group": "@godrejenterprisesgroup",
    "Bajaj Finance": "@bajajfinance",
    "Asian Paints": "@asianpaints",
    "Marico": "@maricolimited",
    "Hero MotoCorp": "@heromotocorp",
    "Narayana Health": "@narayanahealthindia",
    "Goonj": "@goonj",
    "Teach For India": "@teachforindia",
    "GiveIndia": "@give_india",
    "HelpAge India": "@helpageindia",
    "Robin Hood Army": "@rha_india",
    "Feeding India": "@feedingindia",
    "Magic Bus India": "@magic.bus",
    "Bhumi": "@bhumiorg",
    "SankalpTaru Foundation": "@sankalptaru_foundation",
    "Paani Foundation": "@paanifoundation",
    "Katha India": "@kathaindia",
    "Uday Foundation": "@udayfoundation",
    "SEWA Bharat": "@sewa.bharat",
    "SELCO Foundation": "@selcoofficial",
    "Ketto": "@kettoindia",
    "UNICEF India": "@unicefindia",
    "TERI India": "@teriindia",
}

# Owner's 5-voice pool (README.md, 2 Dec 2026)
VOICE_POOL: dict[str, dict[str, str]] = {
    "viraj": {
        "name": "Viraj",
        "voice_id": "CN3wrf4wja2qO5yPhs0E",
        "style": "male, dramatic, expressive",
        "best_for": "emotional unsung-hero / struggle-to-success stories, rescues, sacrifice",
    },
    "ahmed": {
        "name": "Ahmed",
        "voice_id": "k7nOSUCadIEwB6fdJmbw",
        "style": "male, mature, confident, professional",
        "best_for": "Company Doing Good / CSR, awards and national honours, government achievements, big-scale impact",
    },
    "ruhaan_soft": {
        "name": "Ruhaan - Soft",
        "voice_id": "as3rPQuJO7zbm6EL5msD",
        "style": "male, warm, gentle, explainer",
        "best_for": "India in Numbers, how-to / public-service tips, calm education stories",
    },
    "monika_warm": {
        "name": "Monika Sogam",
        "voice_id": "2zRM7PkgwBPiau2jvVXc",
        "style": "female, pleasant, warm",
        "best_for": "women-led change, children, health, community and grassroots changemaker human-interest stories",
    },
    "monika_upbeat": {
        "name": "Monika Sogam - Fun & Expressive",
        "voice_id": "UYoWPkHjaRgjWccloxC5",
        "style": "female, young, upbeat",
        "best_for": "young achievers, innovation, sports wins, celebrations, Sunday Good News This Week",
    },
}


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    v = value.lstrip("#")
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def get_series_for_date(target_date: dt.date) -> SeriesStyle:
    return SERIES_BY_WEEKDAY[target_date.weekday()]


def get_daily_matrix_for_date(target_date: dt.date) -> tuple[SlotBlueprint, ...]:
    """Return the 5 dynamic IST slot blueprints for target_date (zero category repeats on same day)."""
    return DAILY_SLOT_MATRIX[target_date.weekday()]


def get_slot_blueprint(target_date: dt.date, slot_id: str) -> SlotBlueprint:
    """Return a specific SlotBlueprint ('p1', 'p2', 'story_mid', 'reel', 'story') for target_date."""
    for bp in DAILY_SLOT_MATRIX[target_date.weekday()]:
        if bp.id == slot_id:
            return bp
    raise KeyError(f"Unknown slot_id '{slot_id}' for {target_date.isoformat()}")


def get_slot_palette_for_date(target_date: dt.date, slot_id: str) -> SeriesStyle:
    """Return a visually varied brand palette for a given slot so midday/afternoon cards contrast with 09:00."""
    wd = target_date.weekday()
    primary = SERIES_BY_WEEKDAY[wd]
    if slot_id in ("p1", "reel", "story"):
        return primary
    offset = 2 if slot_id == "p2" else 4
    for step in range(offset, offset + 7):
        cand = SERIES_BY_WEEKDAY[(wd + step) % 7]
        if cand.panel_hex != primary.panel_hex:
            return cand
    return primary


def get_voice_style_info(voice_style: str) -> dict[str, str]:
    """Return label + editorial guidance for a caption voice/hook style key."""
    return CAPTION_VOICE_STYLES.get(voice_style, CAPTION_VOICE_STYLES["direct_storytelling"])


def raw_github_url(rel_path: str) -> str:
    rel_clean = rel_path.lstrip("/")
    return f"https://raw.githubusercontent.com/{REPO_SLUG}/{REPO_BRANCH}/{rel_clean}"


def blob_github_url(rel_path: str) -> str:
    rel_clean = rel_path.lstrip("/")
    return f"https://github.com/{REPO_SLUG}/blob/{REPO_BRANCH}/{rel_clean}"


def logo_path(variant: str) -> Path:
    mapping = {
        "white": LOGOS_DIR / "theimpactstory_horizontal_white.png",
        "on-gold": LOGOS_DIR / "theimpactstory_horizontal_on-gold.png",
        "mono-teal": LOGOS_DIR / "theimpactstory_horizontal_mono-teal.png",
        "mono-white": LOGOS_DIR / "theimpactstory_horizontal_mono-white.png",
        "color": LOGOS_DIR / "theimpactstory_horizontal_color.png",
        "icon-color": LOGOS_DIR / "theimpactstory_icon_color.png",
    }
    return mapping.get(variant, mapping["white"])


def load_brand_config(brand_name: str) -> dict[str, Any]:
    """Load a brand configuration JSON file from brands/<brand_name>.json."""
    clean_name = re.sub(r"[^A-Za-z0-9_-]", "", (brand_name or "").strip().lower())
    if not clean_name:
        raise ValueError("Brand config name cannot be empty.")
    cfg_path = BRANDS_DIR / f"{clean_name}.json"
    if not cfg_path.exists():
        raise FileNotFoundError(f"Brand config not found: {cfg_path}")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def clean_caption(caption: str) -> str:
    """Strip banned 'Representative photo/footage' lines while keeping genuine Photo/Source credits."""
    cleaned: list[str] = []
    for line in caption.splitlines():
        low = line.strip().lower()
        if (
            low.startswith("representative photo")
            or low.startswith("representative footage")
            or low.startswith("representative visual")
            or low.startswith("representative image")
            or "representative photo" in low
            or "representative footage" in low
        ):
            continue
        cleaned.append(line)
    text = "\n".join(cleaned)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def load_recent_history(target_date: dt.date) -> dict[str, Any]:
    """Scan posts/*/batch.json for topic dedup (60d), media dedup (30d), music dedup (7d), and Reel layout rotation (10d)."""
    recent_topics: list[str] = []
    recent_media_ids: set[str] = set()
    recent_music_beds: list[str] = []
    recent_reel_layouts: list[tuple[dt.date, str]] = []

    if not POSTS_DIR.exists():
        return {"topics": [], "media_ids": set(), "music_beds": [], "reel_layouts": []}

    for batch_file in sorted(glob.glob(str(POSTS_DIR / "20*" / "batch.json"))):
        folder = Path(batch_file).parent.name
        try:
            d = dt.date.fromisoformat(folder)
        except ValueError:
            continue
        age_days = (target_date - d).days
        if age_days < 0 or age_days > 60:
            continue

        try:
            data = json.loads(Path(batch_file).read_text(encoding="utf-8"))
        except Exception:
            continue

        for post in data.get("posts", []):
            if not isinstance(post, dict):
                continue
            summary_bits = [
                str(post.get("headline", "")),
                str(post.get("person", "")),
                str(post.get("place", "")),
                str(post.get("programme", "")),
            ]
            label = " | ".join(b for b in summary_bits if b).strip()
            if label:
                recent_topics.append(f"{folder}: {label}")
            if age_days <= 30:
                for ph in post.get("photos", []):
                    for m in re.findall(r"\b(\d{5,9})\b", json.dumps(ph)):
                        recent_media_ids.add(m)

        reel = data.get("reel_today")
        if isinstance(reel, dict):
            if reel.get("topic"):
                recent_topics.append(f"{folder} (Reel): {reel['topic']}")
            if age_days <= 30:
                for item in reel.get("footage", []):
                    for m in re.findall(r"\b(\d{5,9})\b", str(item)):
                        recent_media_ids.add(m)
            if age_days <= 7:
                bed_name = str(reel.get("music_bed_id") or reel.get("music") or "").lower()
                if bed_name:
                    recent_music_beds.append(bed_name)
            if 1 <= age_days <= 10:
                lid = str(reel.get("layout_id") or "").strip()
                if lid:
                    recent_reel_layouts.append((d, lid))
        elif isinstance(reel, str) and reel.strip():
            recent_topics.append(f"{folder} (Reel): {reel.strip()}")

    recent_reel_layouts.sort(key=lambda pair: pair[0], reverse=True)
    return {
        "topics": recent_topics,
        "media_ids": recent_media_ids,
        "music_beds": recent_music_beds,
        "reel_layouts": [lid for _, lid in recent_reel_layouts],
    }
