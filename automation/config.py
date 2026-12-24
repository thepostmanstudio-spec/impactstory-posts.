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
LOCKED_IG_USERNAME = "theimpactstory"
LOCKED_FB_PAGE_NAME = "The Impact Story"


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


# CSR-first 7-day content calendar (upgraded 23 Dec 2026 per competitor analysis & growth plan)
# Tue, Fri, Sun automatically build high-save 5-7 slide Carousels; Mon, Wed, Thu, Sat build single hero cards.
SERIES_BY_WEEKDAY: dict[int, SeriesStyle] = {
    0: SeriesStyle(  # Monday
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
    1: SeriesStyle(  # Tuesday — Save-bait Carousel
        name="CSR Scholarships & Benefits",
        tag_default="CSR BENEFITS",
        pillar="Indian corporate CSR scholarships, fellowships, free skill training, or public benefits people can apply for",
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
    2: SeriesStyle(  # Wednesday
        name="CSR in Numbers",
        tag_default="CSR IN NUMBERS",
        pillar="Indian CSR, philanthropy, ESG, renewable energy, and social impact data milestones",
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
    3: SeriesStyle(  # Thursday
        name="NGO & Grassroots Partner",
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
    4: SeriesStyle(  # Friday — Transformation Carousel
        name="Impact Transformation",
        tag_default="REAL IMPACT",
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
    5: SeriesStyle(  # Saturday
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
    6: SeriesStyle(  # Sunday — Weekly Roundup Carousel (tags 5 brands!)
        name="Top 5 CSR Wins This Week",
        tag_default="CSR WEEKLY TOP 5",
        pillar="Weekly roundup of 5 inspiring Indian corporate CSR, foundation, and NGO impact wins from this week",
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
    }
    return mapping.get(variant, mapping["white"])


def clean_caption(caption: str) -> str:
    """Strip Source/Sources/Representative photo/footage lines per owner rule (23 Dec 2026)."""
    cleaned: list[str] = []
    for line in caption.splitlines():
        low = line.strip().lower()
        if (
            low.startswith("source:")
            or low.startswith("sources:")
            or low.startswith("source & photo:")
            or low.startswith("photo:")
            or low.startswith("photo credit:")
            or low.startswith("video credit:")
            or low.startswith("credit:")
            or low.startswith("representative photo")
            or low.startswith("representative footage")
            or low.startswith("representative visual")
            or low.startswith("representative image")
        ):
            continue
        cleaned.append(line)
    text = "\n".join(cleaned)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def load_recent_history(target_date: dt.date) -> dict[str, Any]:
    """Scan posts/*/batch.json for topic dedup (60d), media dedup (30d), and music dedup (7d)."""
    recent_topics: list[str] = []
    recent_media_ids: set[str] = set()
    recent_music_beds: list[str] = []

    if not POSTS_DIR.exists():
        return {"topics": [], "media_ids": set(), "music_beds": []}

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
        elif isinstance(reel, str) and reel.strip():
            recent_topics.append(f"{folder} (Reel): {reel.strip()}")

    return {
        "topics": recent_topics,
        "media_ids": recent_media_ids,
        "music_beds": recent_music_beds,
    }
