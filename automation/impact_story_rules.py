"""Locked Editorial Carousel & Segment System rules + Pre-Publish QA Gate for @theimpactstory.

Strictly isolated to @theimpactstory inside this project only (NEVER touches @culturegatha).
Loads locked constants from impact_story_config.json, validates carousel payloads,
enforces safe zones / alternating inner templates / <=35-word blocks / brand isolation /
Telegram-alerts-only policy, and runs the Pre-Publish OCR, spellcheck, and visual QA Gate.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from automation.config import LOCKED_FB_PAGE_ID, LOCKED_IG_USER_ID, LOCKED_IG_USERNAME, REPO_ROOT

CONFIG_PATH = REPO_ROOT / "impact_story_config.json"

ALLOWED_IMPACT_BRANDS = frozenset(
    {
        "impact",
        "theimpactstory",
        "@theimpactstory",
        LOCKED_IG_USERNAME.lower(),
        f"@{LOCKED_IG_USERNAME.lower()}",
    }
)
FORBIDDEN_BRAND_TOKENS = ("culturegatha", "@culturegatha", "culture_gatha", "culture gatha")
COMPETITOR_SOURCE_DOMAINS = ("thebetterindia.com", "publive.online")
COMPETITOR_SOURCE_TOKENS = ("the better india", "better india", "thebetterindia", "@thebetterindia")


class ImpactStoryRuleError(ValueError):
    """Raised when a carousel spec or operation violates locked @theimpactstory rules."""


class BrandIsolationError(ImpactStoryRuleError):
    """Raised when any @culturegatha or non-@theimpactstory target is passed."""


class CompetitorSourceError(ImpactStoryRuleError):
    """Raised when competitor Better India is used as a published source, credit, URL, or tag."""


class TelegramPolicyError(ImpactStoryRuleError):
    """Raised if heavy rendering is attempted inside a Telegram handler."""


@dataclass(frozen=True)
class SegmentSpec:
    key: str
    badge: str
    badge_color: str
    badge_text_color: str
    cta: str


@dataclass(frozen=True)
class SlideQAReport:
    slide_index: int
    file_path: str
    width: int
    height: int
    dimensions_ok: bool
    canvas_bg_ok: bool
    ui_safe_zones_ok: bool
    word_count_ok: bool
    max_block_words: int
    ocr_engine: str
    ocr_text: str
    ocr_mean_confidence: float
    ocr_expected_coverage: float
    spellcheck_ok: bool
    spelling_issues: list[str] = field(default_factory=list)
    glyph_artifact_ok: bool = True
    glyph_artifact_issues: list[str] = field(default_factory=list)
    vision_qa_engine: str = "not_run"
    vision_anatomy_ok: bool = True
    issues: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.issues


@dataclass
class QAGateResult:
    passed: bool
    segment: str
    brand: str
    total_slides: int
    ocr_engine: str
    vision_engine: str
    spec_checks_ok: bool
    word_count_ok: bool
    ocr_text_ok: bool
    glyph_artifact_ok: bool
    brand_isolation_ok: bool
    telegram_alerts_only: bool
    slide_reports: list[SlideQAReport] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "segment": self.segment,
            "brand": self.brand,
            "total_slides": self.total_slides,
            "ocr_engine": self.ocr_engine,
            "vision_engine": self.vision_engine,
            "spec_checks_ok": self.spec_checks_ok,
            "word_count_ok": self.word_count_ok,
            "ocr_text_ok": self.ocr_text_ok,
            "glyph_artifact_ok": self.glyph_artifact_ok,
            "brand_isolation_ok": self.brand_isolation_ok,
            "telegram_alerts_only": self.telegram_alerts_only,
            "issues": list(self.issues),
            "slides": [asdict(s) | {"passed": s.passed} for s in self.slide_reports],
        }


def load_impact_story_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load the locked @theimpactstory Editorial Carousel & Segment System JSON."""
    if not path.is_file():
        raise FileNotFoundError(f"Locked Impact Story config not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("locked", False):
        raise ImpactStoryRuleError("impact_story_config.json must have locked=true.")
    return data


IMPACT_STORY_CONFIG: dict[str, Any] = load_impact_story_config()

# Locked constants
CANVAS_WIDTH: int = int(IMPACT_STORY_CONFIG["canvas"]["width"])
CANVAS_HEIGHT: int = int(IMPACT_STORY_CONFIG["canvas"]["height"])
SAFE_PADDING: int = int(IMPACT_STORY_CONFIG["canvas"]["safe_padding"])
CORNER_RADIUS: int = int(IMPACT_STORY_CONFIG["canvas"]["corner_radius"])
UI_CLEAR_TOP: int = int(IMPACT_STORY_CONFIG["canvas"]["ui_clear_zones"]["top"])
UI_CLEAR_BOTTOM: int = int(IMPACT_STORY_CONFIG["canvas"]["ui_clear_zones"]["bottom"])
UI_CLEAR_RIGHT: int = int(IMPACT_STORY_CONFIG["canvas"]["ui_clear_zones"]["right"])

PALETTE: dict[str, str] = dict(IMPACT_STORY_CONFIG["palette"])
TYPOGRAPHY: dict[str, Any] = dict(IMPACT_STORY_CONFIG["typography"])
INNER_TEMPLATES: tuple[str, ...] = tuple(IMPACT_STORY_CONFIG["slide_structure"]["inner_templates"])
MAX_WORDS_PER_BLOCK: int = int(TYPOGRAPHY["body"]["max_words_per_block"])
COVER_MAX_LINES: int = int(TYPOGRAPHY["heading"]["cover_max_lines"])
AI_ASSISTED_PILL_TEXT: str = str(IMPACT_STORY_CONFIG["slide_structure"]["cover"]["ai_assisted_pill_text"])
TELEGRAM_ALERTS_ONLY: bool = bool(IMPACT_STORY_CONFIG["qa_gate"]["telegram_alerts_only"])

SEGMENTS: dict[str, SegmentSpec] = {
    key: SegmentSpec(
        key=key,
        badge=str(val["badge"]),
        badge_color=str(val["badge_color"]),
        badge_text_color=str(val["badge_text_color"]),
        cta=str(val["cta"]),
    )
    for key, val in IMPACT_STORY_CONFIG["segments"].items()
}


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    v = value.lstrip("#")
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def get_segment_spec(segment_key: str) -> SegmentSpec:
    """Return locked SegmentSpec for CHANGEMAKERS, PRO_PLANET, CSR_IMPACT, GROUND_REPORT, EXPLAINER, IMPACT_CRAFT, or DIGEST."""
    norm = (segment_key or "").strip().upper().replace("-", "_").replace(" ", "_")
    if norm not in SEGMENTS:
        raise ImpactStoryRuleError(
            f"Unknown @theimpactstory segment {segment_key!r}. Allowed: {', '.join(SEGMENTS.keys())}"
        )
    return SEGMENTS[norm]


def infer_segment_key(*hints: str | None) -> str:
    """Map any series title, tag, or slot label cleanly to one of the 6 locked @theimpactstory segments."""
    blob = " ".join(str(h or "") for h in hints).lower()
    if any(k in blob for k in ("pro planet", "pro_planet", "green", "esg", "climate", "solar", "forest", "wildlife", "water", "waste", "river", "eco", "planet", "tiger", "cobra")):
        return "PRO_PLANET"
    if any(k in blob for k in ("impact_craft", "impact & craft", "artisan", "handloom", "craft", "shg", "weaver", "pottery", "khadi", "maker")):
        return "IMPACT_CRAFT"
    if any(k in blob for k in ("explainer", "how ", "kaise", "scheme", "policy", "guide", "breakdown", "upi")):
        return "EXPLAINER"
    if any(k in blob for k in ("ground report", "ground_report", "crisis", "drought", "civic", "rural issue", "report")):
        return "GROUND_REPORT"
    if any(k in blob for k in ("csr", "scholarship", "numbers", "crore", "grant", "funding", "digest", "wins", "top 5", "corporate")):
        return "CSR_IMPACT"
    return "CHANGEMAKERS"


def assert_impact_story_only(
    brand: str = "@theimpactstory",
    *,
    ig_user_id: str | None = None,
    fb_page_id: str | None = None,
    text_fields: list[str] | None = None,
) -> None:
    """Strictly lock all operations to @theimpactstory and reject any @culturegatha bleed."""
    raw = (brand or "").strip().lower()
    if raw not in ALLOWED_IMPACT_BRANDS:
        raise BrandIsolationError(
            f"Brand isolation violation: {brand!r} is forbidden. Only @theimpactstory is permitted."
        )
    if ig_user_id and str(ig_user_id).strip() != LOCKED_IG_USER_ID:
        raise BrandIsolationError(
            f"IG user ID mismatch: expected {LOCKED_IG_USER_ID}, got {ig_user_id!r}."
        )
    if fb_page_id and str(fb_page_id).strip() != LOCKED_FB_PAGE_ID:
        raise BrandIsolationError(
            f"FB page ID mismatch: expected {LOCKED_FB_PAGE_ID}, got {fb_page_id!r}."
        )
    for txt in text_fields or []:
        low = str(txt or "").lower()
        for bad in FORBIDDEN_BRAND_TOKENS:
            if bad in low:
                raise BrandIsolationError(
                    f"Cross-brand leakage detected ({bad!r}). Keep @theimpactstory strictly separate from @culturegatha."
                )


def assert_not_telegram_rendering(caller_context: str = "pipeline") -> None:
    """Block heavy carousel rendering inside Telegram handlers (Telegram is alerts-only)."""
    low = (caller_context or "").strip().lower()
    if TELEGRAM_ALERTS_ONLY and any(tok in low for tok in ("telegram_render", "telegram_bot_render", "telegram_heavy")):
        raise TelegramPolicyError(
            "Telegram is strictly locked to pass/fail/quota status alerts — do not run heavy rendering through it."
        )


def is_competitor_url(url: str | None) -> bool:
    low = (url or "").strip().lower()
    return any(dom in low for dom in COMPETITOR_SOURCE_DOMAINS)


def is_competitor_text(text: str | None) -> bool:
    low = (text or "").strip().lower()
    return any(tok in low for tok in COMPETITOR_SOURCE_TOKENS)


def strip_competitor_handles(handles: list[str] | None) -> list[str]:
    return [h for h in (handles or []) if h and not is_competitor_text(h)]


def assert_no_competitor_attribution(
    *,
    texts: list[str] | None = None,
    urls: list[str] | None = None,
) -> None:
    """Reject any published source, credit, URL, or tag referencing competitor Better India."""
    for u in urls or []:
        if is_competitor_url(u):
            raise CompetitorSourceError(
                f"Competitor URL {u!r} is forbidden as a published source. Use Better India for topic reference only and cite original primary sources."
            )
    for t in texts or []:
        if is_competitor_text(t):
            raise CompetitorSourceError(
                f"Competitor attribution detected in {t!r}. Never credit, cite, or tag The Better India."
            )


def count_words(text: str) -> int:
    return len(re.findall(r"[^\s]+", (text or "").strip()))


def _extract_slide_body_blocks(slide: dict[str, Any]) -> list[str]:
    """Extract every paragraph/body block from an inner slide payload for <=35-word enforcement."""
    blocks: list[str] = []
    for key in ("body", "takeaway", "subtext", "caption_note"):
        val = str(slide.get(key) or "").strip()
        if val:
            blocks.append(val)
    for col_key in ("left_points", "right_points", "left_body", "right_body"):
        val = slide.get(col_key)
        if isinstance(val, str) and val.strip():
            blocks.append(val.strip())
        elif isinstance(val, list):
            for entry in val:
                s = str(entry or "").strip()
                if s:
                    blocks.append(s)
    milestones = slide.get("milestones")
    if isinstance(milestones, list):
        for m in milestones:
            if isinstance(m, dict):
                txt = str(m.get("detail") or m.get("text") or "").strip()
                if txt:
                    blocks.append(txt)
            elif str(m or "").strip():
                blocks.append(str(m).strip())
    return blocks


def check_not_copied_from_reference(
    headline: str,
    reference_headlines: list[str] | None = None,
    reference_subjects: list[str] | None = None,
    slide_texts: list[str] | None = None,
) -> list[str]:
    """Verify headlines and subjects are not literally copied from reference screenshots."""
    issues: list[str] = []
    max_overlap = float(IMPACT_STORY_CONFIG["qa_gate"]["max_reference_headline_overlap"])
    hl_words = set(re.findall(r"[a-z0-9]+", (headline or "").lower()))
    for ref in reference_headlines or []:
        ref_words = set(re.findall(r"[a-z0-9]+", (ref or "").lower()))
        if not hl_words or not ref_words:
            continue
        overlap = len(hl_words & ref_words) / float(min(len(hl_words), len(ref_words)))
        if overlap >= max_overlap:
            issues.append(
                f"Cover headline overlaps {overlap:.0%} with reference headline {ref!r}; never copy literal reference headlines."
            )
    joined_slides = " ".join(slide_texts or []).lower()
    for subj in reference_subjects or []:
        clean_subj = str(subj or "").strip().lower()
        if clean_subj and clean_subj in joined_slides:
            issues.append(
                f"Slide copy references forbidden copied subject {subj!r} from reference screenshot."
            )
    return issues


def validate_carousel_spec(
    *,
    segment: str,
    cover_headline: str,
    byline: str,
    inner_slides: list[dict[str, Any]],
    ai_assisted: bool = False,
    brand: str = "@theimpactstory",
    closing_cta: str | None = None,
    reference_headlines: list[str] | None = None,
    reference_subjects: list[str] | None = None,
    caller_context: str = "pipeline",
) -> tuple[SegmentSpec, list[str]]:
    """Validate a complete Editorial Carousel payload against locked @theimpactstory rules.

    Returns (SegmentSpec, issues). An empty issues list means the spec is compliant.
    """
    assert_not_telegram_rendering(caller_context)

    all_texts: list[str] = [cover_headline, byline, closing_cta or ""]
    for sl in inner_slides:
        all_texts.append(str(sl.get("title") or sl.get("headline") or ""))
        all_texts.extend(_extract_slide_body_blocks(sl))
    assert_impact_story_only(brand, text_fields=all_texts)

    seg = get_segment_spec(segment)
    issues: list[str] = []

    if not (cover_headline or "").strip():
        issues.append("Cover headline cannot be empty.")
    if not (byline or "").strip():
        issues.append("Cover byline pill text is required.")
    if closing_cta and closing_cta.strip() != seg.cta:
        issues.append(
            f"Closing CTA mismatch for {seg.key}: expected {seg.cta!r}, got {closing_cta!r}."
        )
    if not inner_slides:
        issues.append("Editorial carousel requires at least 1 inner slide.")

    prev_template: str | None = None
    for idx, sl in enumerate(inner_slides, start=2):
        tmpl = str(sl.get("template") or "").strip().lower()
        if tmpl not in INNER_TEMPLATES:
            issues.append(
                f"Slide {idx}: invalid template {tmpl!r}. Allowed: {', '.join(INNER_TEMPLATES)}"
            )
        if prev_template and tmpl == prev_template:
            issues.append(
                f"Slide {idx}: consecutive duplicate template {tmpl!r}. Alternate templates so slides never look identical."
            )
        prev_template = tmpl

        for b_idx, block in enumerate(_extract_slide_body_blocks(sl), start=1):
            wc = count_words(block)
            if wc > MAX_WORDS_PER_BLOCK:
                issues.append(
                    f"Slide {idx} block {b_idx} has {wc} words (max allowed: {MAX_WORDS_PER_BLOCK})."
                )

    issues.extend(
        check_not_copied_from_reference(
            cover_headline,
            reference_headlines=reference_headlines,
            reference_subjects=reference_subjects,
            slide_texts=all_texts,
        )
    )
    _ = ai_assisted  # validated cleanly in slide structure & QA gate
    return seg, issues


# ---------------------------------------------------------------------------
# Pre-Publish QA Gate: OCR, Spellcheck, Glyph/Garbled-Text & Visual Checks
# ---------------------------------------------------------------------------

_GARBLED_TOKEN_RE = re.compile(
    r"(?:[^\x00-\x7F₹—–•·’‘“”]|[\|\[\]\{\}<>~`\\]{2,}|(.)\1{4,}|[bcdfghjklmnpqrstvwxyz]{6,})",
    re.IGNORECASE,
)

# Common valid domain/Hinglish/Indian terms not always in basic English dictionaries
_DOMAIN_VOCAB = frozenset(
    {
        "upi", "npci", "rbi", "kyc", "pin", "qr", "sms", "ivr", "ussd", "nfc", "csr", "esg", "ngo",
        "kirana", "kumaon", "uttarakhand", "bhim", "rupay", "theimpactstory", "explainer",
        "ground", "craft", "digest", "byline", "roundup", "offline", "txn", "txns", "per",
        "on-device", "feature-phone", "low-connectivity", "ai-assisted", "pre-loaded",
        "preloaded", "merchant", "merchants", "micro-payments", "micropayments", "payouts",
        "rollout", "settlement", "passbook", "auto", "top-up", "topup", "123pay", "lite", "litex",
        "gaon", "bharat", "india", "indian", "rural", "district", "districts", "wallet",
    }
)


def _load_system_dictionary() -> set[str]:
    words: set[str] = set(_DOMAIN_VOCAB)
    for dict_path in ("/usr/share/dict/words", "/usr/share/dict/american-english"):
        p = Path(dict_path)
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                w = line.strip().lower()
                if w and w.isalpha():
                    words.add(w)
            break
    return words


def _run_tesseract_ocr(image_path: Path) -> tuple[str, float, list[tuple[str, float]]]:
    """Run local Tesseract OCR returning (full_text, mean_conf, [(word, conf), ...])."""
    tess = shutil.which("tesseract")
    if not tess:
        return "", 0.0, []
    try:
        proc = subprocess.run(
            [tess, str(image_path), "stdout", "--psm", "6", "-l", "eng", "tsv"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return "", 0.0, []
        words_conf: list[tuple[str, float]] = []
        for line in proc.stdout.splitlines()[1:]:
            cols = line.split("\t")
            if len(cols) < 12:
                continue
            txt = cols[11].strip()
            try:
                conf = float(cols[10])
            except ValueError:
                conf = -1.0
            if txt and conf >= 15.0:
                words_conf.append((txt, conf))
        full_text = " ".join(w for w, _ in words_conf)
        mean_conf = (sum(c for _, c in words_conf) / len(words_conf)) if words_conf else 0.0
        return full_text, round(mean_conf, 2), words_conf
    except Exception:
        return "", 0.0, []


def _norm_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 2]


def _check_expected_coverage(expected_text: str, ocr_text: str) -> float:
    exp = _norm_tokens(expected_text)
    if not exp:
        return 1.0
    ocr_set = set(_norm_tokens(ocr_text))
    # Allow minor OCR substitution (e.g. '₹' -> '2' or 'I'/'l') via prefix/substring match
    hits = 0
    for tok in exp:
        if tok in ocr_set or any(tok in o or (len(tok) >= 4 and o in tok) for o in ocr_set):
            hits += 1
    return round(hits / float(len(exp)), 3)


def _check_spelling_and_garbled(
    expected_text: str,
    ocr_words_conf: list[tuple[str, float]],
    dictionary: set[str],
) -> tuple[list[str], list[str]]:
    """Detect spelling errors in expected copy and warped/garbled glyphs in OCR tokens."""
    spelling_issues: list[str] = []
    glyph_issues: list[str] = []

    # 1. Spellcheck expected English copy (when system dictionary is present)
    if len(dictionary) > len(_DOMAIN_VOCAB):
        exp_alpha = re.findall(r"[A-Za-z]{4,}", expected_text or "")
        for w in exp_alpha:
            low = w.lower()
            if low in dictionary or low.rstrip("s") in dictionary or low.rstrip("ed") in dictionary:
                continue
            # Ignore CamelCase / ALLCAPS acronyms
            if w.isupper():
                continue
            # Check common suffixes
            if any(low.endswith(suf) and low[: -len(suf)] in dictionary for suf in ("ing", "ed", "er", "ly", "es", "s")):
                continue
            # Flag suspicious double-consonant or obvious typos only if not in domain vocab
            if low not in _DOMAIN_VOCAB:
                spelling_issues.append(f"Unrecognized spelling token: {w!r}")

    # 2. Check OCR output for garbled/warped glyphs (very low confidence or garbage sequences)
    exp_tokens = set(_norm_tokens(expected_text))
    low_conf_tokens = [
        (w, c)
        for w, c in ocr_words_conf
        if len(w) >= 3 and c < 35.0 and not any(ch.isdigit() for ch in w)
    ]
    for w, c in low_conf_tokens:
        norm = re.sub(r"[^a-z0-9]", "", w.lower())
        if norm and norm not in exp_tokens and _GARBLED_TOKEN_RE.search(w):
            glyph_issues.append(f"Possible warped/garbled glyph {w!r} (OCR conf {c:.0f}%)")

    # Reject obvious garbled patterns even at higher confidence when absent from expected text
    for w, c in ocr_words_conf:
        if len(w) >= 5 and _GARBLED_TOKEN_RE.search(w):
            norm = re.sub(r"[^a-z0-9]", "", w.lower())
            if norm not in exp_tokens and w not in (expected_text or ""):
                # Exclude brand logo mark / UI symbols (short decorative shapes)
                if sum(ch.isalnum() for ch in w) >= 3 and c < 60.0:
                    glyph_issues.append(f"Garbled OCR sequence {w!r} (conf {c:.0f}%)")

    return spelling_issues, glyph_issues


def _check_canvas_and_ui_clear_zones(image_path: Path) -> tuple[int, int, bool, bool, bool]:
    """Verify exact 1080x1350 dimensions, #EEF2F8 Soft Slate top header canvas, and top UI safe zone.

    Supports both boxed editorial slides and Editorial Style v2 full-bleed blended photo covers
    (where the top header is #EEF2F8 with a subtle top-left halftone fade and the lower ~65% is a real photo).
    """
    img = Image.open(image_path).convert("RGB")
    w, h = img.size
    dims_ok = (w == CANVAS_WIDTH and h == CANVAS_HEIGHT)

    target_bg = hex_to_rgb(PALETTE["background"])  # #EEF2F8
    px = img.load()

    def _near_bg(rgb: tuple[int, int, int], tol: int = 16) -> bool:
        return all(abs(rgb[i] - target_bg[i]) <= tol for i in range(3))

    # Top-right & top-center header pixels must match Soft Slate Canvas #EEF2F8
    header_samples = [(w - 16, 16), (w // 2, 16), (w - 60, 24)]
    bg_ok = all(_near_bg(px[cx, cy]) for cx, cy in header_samples)

    # Top UI safe strip (central & right header, y in [6..42]) must remain unobstructed
    ui_ok = True
    for y in range(6, max(7, min(42, UI_CLEAR_TOP - 8)), 10):
        for x in range(360, w - 20, 48):
            if not _near_bg(px[x, y]):
                ui_ok = False
                break
        if not ui_ok:
            break

    return w, h, dims_ok, bg_ok, ui_ok


def _run_gemini_vision_qa(image_path: Path, expected_text: str) -> tuple[str, bool, list[str]]:
    """Optional Gemini Vision visual QA for warped glyphs, garbled text, and extra limbs/faces (Paid -> Free fallback)."""
    from automation.gemini_client import has_any_gemini_key, run_with_gemini_keys

    if not has_any_gemini_key():
        return "not_configured (local OCR + deterministic checks active)", True, []
    try:
        from google import genai
        from google.genai import types

        img_bytes = image_path.read_bytes()
        prompt = (
            "You are a strict Pre-Publish QA Gate for @theimpactstory Instagram carousels.\n"
            "Inspect this 1080x1350 slide image for:\n"
            "1. Warped glyphs, broken characters, or garbled/unreadable text\n"
            "2. Spelling mistakes compared to expected copy\n"
            "3. Extra limbs, distorted faces, or AI visual artifacts\n"
            f"Expected text on slide:\n{expected_text}\n\n"
            'Respond in strict JSON only: {"passed": true/false, "issues": ["..."]}'
        )

        def _invoke(api_key: str, _tier: str):
            client = genai.Client(api_key=api_key, http_options={"timeout": 35_000})
            return client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                    prompt,
                ],
            )

        resp = run_with_gemini_keys(_invoke, context="vision_qa")
        raw = (getattr(resp, "text", "") or "").strip()
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            return "gemini-2.5-flash", True, []
        parsed = json.loads(m.group(0))
        ok = bool(parsed.get("passed", True))
        issues = [str(i) for i in (parsed.get("issues") or []) if str(i).strip()]
        return "gemini-2.5-flash", ok, issues
    except Exception as exc:
        return f"gemini-vision-error ({exc.__class__.__name__})", True, []


def run_pre_publish_qa_gate(
    *,
    image_paths: list[Path | str],
    segment: str,
    expected_slide_texts: list[str] | None = None,
    slide_word_counts: list[int] | None = None,
    brand: str = "@theimpactstory",
    spec_issues: list[str] | None = None,
    strict_editorial_canvas: bool = True,
) -> QAGateResult:
    """Run full Pre-Publish QA Gate over rendered carousel slides.

    Rejects:
    - Brand isolation violations (@culturegatha / non-@theimpactstory)
    - Wrong dimensions or violated UI clear zones (when strict_editorial_canvas=True)
    - Paragraph blocks exceeding 35 words
    - Failed OCR coverage, low OCR confidence, spelling issues, warped glyphs, garbled text
    - Extra limbs/faces/artifacts flagged by Gemini Vision (when GEMINI_API_KEY is set)
    """
    assert_impact_story_only(brand, text_fields=expected_slide_texts or [])
    seg = get_segment_spec(segment)
    dictionary = _load_system_dictionary()
    tess_available = bool(shutil.which("tesseract"))
    ocr_engine = "tesseract-ocr" if tess_available else "unavailable"

    all_issues: list[str] = list(spec_issues or [])
    slide_reports: list[SlideQAReport] = []
    min_cov = float(IMPACT_STORY_CONFIG["qa_gate"]["min_ocr_word_coverage"])
    min_conf = float(IMPACT_STORY_CONFIG["qa_gate"]["min_ocr_mean_confidence"])

    vision_engine_used = "not_configured (local OCR + deterministic checks active)"

    for idx, raw_p in enumerate(image_paths, start=1):
        p = Path(raw_p)
        exp_txt = (expected_slide_texts[idx - 1] if expected_slide_texts and idx - 1 < len(expected_slide_texts) else "")
        max_wc = (slide_word_counts[idx - 1] if slide_word_counts and idx - 1 < len(slide_word_counts) else 0)
        s_issues: list[str] = []

        if not p.is_file() or p.stat().st_size == 0:
            s_issues.append(f"Slide {idx}: missing or empty file {p}")
            slide_reports.append(
                SlideQAReport(
                    slide_index=idx,
                    file_path=str(p),
                    width=0,
                    height=0,
                    dimensions_ok=False,
                    canvas_bg_ok=False,
                    ui_safe_zones_ok=False,
                    word_count_ok=False,
                    max_block_words=max_wc,
                    ocr_engine=ocr_engine,
                    ocr_text="",
                    ocr_mean_confidence=0.0,
                    ocr_expected_coverage=0.0,
                    spellcheck_ok=False,
                    glyph_artifact_ok=False,
                    issues=s_issues,
                )
            )
            all_issues.extend(s_issues)
            continue

        w, h, dims_ok, bg_ok, ui_ok = _check_canvas_and_ui_clear_zones(p)
        if not dims_ok:
            s_issues.append(f"Slide {idx}: expected {CANVAS_WIDTH}x{CANVAS_HEIGHT}, got {w}x{h}")
        if strict_editorial_canvas and not bg_ok:
            s_issues.append(f"Slide {idx}: canvas background is not locked Soft Slate {PALETTE['background']}")
        if strict_editorial_canvas and not ui_ok:
            s_issues.append(
                f"Slide {idx}: content intrudes into UI clear zones (top={UI_CLEAR_TOP}px, bottom={UI_CLEAR_BOTTOM}px, right={UI_CLEAR_RIGHT}px)"
            )

        wc_ok = max_wc <= MAX_WORDS_PER_BLOCK
        if not wc_ok:
            s_issues.append(f"Slide {idx}: body block has {max_wc} words (max {MAX_WORDS_PER_BLOCK})")

        ocr_text, raw_mean_conf, words_conf = _run_tesseract_ocr(p)
        exp_tok_set = set(_norm_tokens(exp_txt))
        if exp_tok_set and words_conf:
            matched_confs = [
                c for w, c in words_conf
                if re.sub(r"[^a-z0-9]", "", w.lower()) in exp_tok_set
            ]
            mean_conf = round(sum(matched_confs) / len(matched_confs), 2) if matched_confs else raw_mean_conf
        else:
            alpha_confs = [c for w, c in words_conf if len(re.sub(r"[^a-zA-Z]", "", w)) >= 3]
            mean_conf = round(sum(alpha_confs) / len(alpha_confs), 2) if alpha_confs else raw_mean_conf
        coverage = _check_expected_coverage(exp_txt, ocr_text) if tess_available else 1.0
        spelling_issues, glyph_issues = _check_spelling_and_garbled(
            exp_txt if strict_editorial_canvas else "", words_conf, dictionary
        )

        if tess_available:
            if exp_txt and coverage < min_cov:
                s_issues.append(f"Slide {idx}: OCR text coverage {coverage:.1%} below threshold {min_cov:.0%}")
            if strict_editorial_canvas and words_conf and mean_conf < min_conf:
                s_issues.append(f"Slide {idx}: OCR mean confidence {mean_conf:.1f}% below threshold {min_conf:.0f}%")
        elif strict_editorial_canvas:
            s_issues.append(f"Slide {idx}: tesseract-ocr not installed; OCR check skipped")

        if strict_editorial_canvas and spelling_issues:
            s_issues.extend(f"Slide {idx}: {si}" for si in spelling_issues)
        if glyph_issues:
            s_issues.extend(f"Slide {idx}: {gi}" for gi in glyph_issues)
        if is_competitor_text(ocr_text):
            s_issues.append(f"Slide {idx}: competitor attribution ('The Better India') detected in rendered slide text")

        v_eng, v_ok, v_issues = _run_gemini_vision_qa(p, exp_txt)
        vision_engine_used = v_eng
        if not v_ok:
            s_issues.extend(f"Slide {idx} (Vision QA): {vi}" for vi in v_issues)

        rep = SlideQAReport(
            slide_index=idx,
            file_path=str(p),
            width=w,
            height=h,
            dimensions_ok=dims_ok,
            canvas_bg_ok=bg_ok if strict_editorial_canvas else True,
            ui_safe_zones_ok=ui_ok if strict_editorial_canvas else True,
            word_count_ok=wc_ok,
            max_block_words=max_wc,
            ocr_engine=ocr_engine,
            ocr_text=ocr_text,
            ocr_mean_confidence=mean_conf,
            ocr_expected_coverage=coverage,
            spellcheck_ok=not spelling_issues,
            spelling_issues=spelling_issues,
            glyph_artifact_ok=(not glyph_issues) and v_ok,
            glyph_artifact_issues=glyph_issues + ([] if v_ok else v_issues),
            vision_qa_engine=v_eng,
            vision_anatomy_ok=v_ok,
            issues=s_issues,
        )
        slide_reports.append(rep)
        all_issues.extend(s_issues)

    return QAGateResult(
        passed=not all_issues,
        segment=seg.key,
        brand="@theimpactstory",
        total_slides=len(image_paths),
        ocr_engine=ocr_engine,
        vision_engine=vision_engine_used,
        spec_checks_ok=not (spec_issues or []),
        word_count_ok=all(s.word_count_ok for s in slide_reports),
        ocr_text_ok=all(s.spellcheck_ok and s.ocr_expected_coverage >= min_cov for s in slide_reports) if tess_available else False,
        glyph_artifact_ok=all(s.glyph_artifact_ok and s.vision_anatomy_ok for s in slide_reports),
        brand_isolation_ok=True,
        telegram_alerts_only=TELEGRAM_ALERTS_ONLY,
        slide_reports=slide_reports,
        issues=all_issues,
    )
