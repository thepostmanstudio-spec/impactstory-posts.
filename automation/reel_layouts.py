"""Standard 8-Layout Rotating & Asset-Aware 9:16 Reel Design System for @theimpactstory.

Implements all 8 user-approved Reel layouts as composable 1080x1920 RGBA studio layers +
viewport specifications so automation/reel_renderer.py can render any daily Reel cleanly:
  1. cinema_letterbox         (72% feathered dark cinema frame, accent header, gold captions)
  2. editorial_dual_split     (49% 50/50 split card on #EEF2F8, persistent anchor + live clip)
  3. fullbleed_native_docu    (100% full-bleed raw docu footage, word-highlighted captions)
  4. authority_stage          (44% landscape cinema stage on pitch dark, gold serif title, clean lower subs)
  5. dark_teal_motion_data    (deep teal studio canvas, floating rounded video card + animated 2.5D stat bars)
  6. editorial_v2_seamless_pip(brand-unified #EEF2F8 header fading into 72% video + floating rounded PiP)
  7. split_panel_pip          (top 58% live video + bottom 42% #EEF2F8 editorial panel + circular PiP)
  8. floating_cinema_pip      (blurred ambient backdrop + floating rounded cinema card + dual PiP + stat pill)
"""
from __future__ import annotations

import datetime as dt
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from automation.config import FONTS_DIR, HANDLE, logo_path
from automation.impact_story_rules import get_segment_spec, hex_to_rgb

W, H = 1080, 1920

BG_SLATE = (238, 242, 248)      # #EEF2F8
INK_DARK = (17, 24, 39)         # #111827
INK_MUTED = (71, 85, 105)       # #475569
TEAL = (0, 91, 80)              # #005B50
EMERALD = (15, 107, 80)         # #0F6B50
AMBER = (217, 119, 6)           # #D97706
WARM_GOLD = (245, 190, 72)      # #F5BE48
LIME_ACCENT = (163, 230, 53)    # #A3E635
BRIGHT_GREEN = (52, 211, 153)   # #34D399
HAIRLINE = (203, 213, 225)      # #CBD5E1
DOT_COLOR = (190, 204, 224)

SERIF_FONT_PATH = Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf")


@dataclass(frozen=True)
class ReelLayoutSpec:
    key: str
    display_name: str
    video_box: tuple[int, int, int, int]  # (x, y, width, height) for main moving footage
    video_radius: int = 0
    blur_backdrop: bool = False
    backdrop_rgb: tuple[int, int, int] = (8, 10, 14)
    uses_pip: bool = False
    ideal_aspect: str = "any"  # "portrait" | "landscape" | "square" | "any"


REEL_LAYOUTS: dict[str, ReelLayoutSpec] = {
    "cinema_letterbox": ReelLayoutSpec(
        key="cinema_letterbox",
        display_name="Editorial Cinema Letterbox",
        video_box=(0, 270, 1080, 1380),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=(8, 10, 14),
        uses_pip=False,
        ideal_aspect="portrait",
    ),
    "editorial_dual_split": ReelLayoutSpec(
        key="editorial_dual_split",
        display_name="Editorial 50/50 Dual-Split",
        video_box=(0, 520, 536, 940),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=BG_SLATE,
        uses_pip=True,
        ideal_aspect="portrait",
    ),
    "fullbleed_native_docu": ReelLayoutSpec(
        key="fullbleed_native_docu",
        display_name="Full-Bleed Native Docu",
        video_box=(0, 0, 1080, 1920),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=(0, 0, 0),
        uses_pip=False,
        ideal_aspect="portrait",
    ),
    "authority_stage": ReelLayoutSpec(
        key="authority_stage",
        display_name="Authority Dark Stage",
        video_box=(0, 580, 1080, 840),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=(8, 10, 15),
        uses_pip=False,
        ideal_aspect="landscape",
    ),
    "dark_teal_motion_data": ReelLayoutSpec(
        key="dark_teal_motion_data",
        display_name="Dark Teal Motion-Data Explainer",
        video_box=(100, 495, 880, 460),
        video_radius=30,
        blur_backdrop=False,
        backdrop_rgb=(4, 18, 20),
        uses_pip=False,
        ideal_aspect="landscape",
    ),
    "editorial_v2_seamless_pip": ReelLayoutSpec(
        key="editorial_v2_seamless_pip",
        display_name="Editorial Style v2 Seamless + PiP",
        video_box=(0, 530, 1080, 1390),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=BG_SLATE,
        uses_pip=True,
        ideal_aspect="any",
    ),
    "split_panel_pip": ReelLayoutSpec(
        key="split_panel_pip",
        display_name="60/40 Split Panel + Circular PiP",
        video_box=(0, 0, 1080, 1110),
        video_radius=0,
        blur_backdrop=False,
        backdrop_rgb=BG_SLATE,
        uses_pip=True,
        ideal_aspect="landscape",
    ),
    "floating_cinema_pip": ReelLayoutSpec(
        key="floating_cinema_pip",
        display_name="Floating Cinema Card + Dual PiP",
        video_box=(66, 425, 948, 880),
        video_radius=34,
        blur_backdrop=True,
        backdrop_rgb=(12, 12, 14),
        uses_pip=True,
        ideal_aspect="any",
    ),
}

ALL_REEL_LAYOUT_KEYS: tuple[str, ...] = tuple(REEL_LAYOUTS.keys())


def _probe_media_aspect(path: str | Path, is_photo: bool) -> float:
    """Return width/height aspect ratio for a photo or video shot (defaults to 1.33 on error)."""
    p = Path(path)
    if not p.exists():
        return 1.33
    try:
        if is_photo:
            with Image.open(p) as im:
                w, h = im.size
                return float(w) / max(1.0, float(h))
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0", str(p),
            ],
            stdin=subprocess.DEVNULL,
            timeout=10,
            text=True,
        ).strip()
        parts = [int(x) for x in out.split(",") if x.strip().isdigit()]
        if len(parts) >= 2 and parts[1] > 0:
            return float(parts[0]) / float(parts[1])
    except Exception:
        pass
    return 1.33


def select_reel_layout(
    *,
    shots: Sequence[Any],
    segment_key: str = "CHANGEMAKERS",
    category: str = "",
    has_counters: bool = False,
    recent_layouts: Sequence[str] | None = None,
    target_date: dt.date | None = None,
) -> tuple[str, str]:
    """Asset-aware + anti-repeat rotating selector across all 8 approved Reel layouts.

    Scores every layout based on:
    - Real media aspect ratios (protects landscape clips from awkward extreme vertical cropping)
    - Availability of distinct secondary visuals for PiP / dual-split layouts
    - Content segment & data/counter density (e.g. CSR/Explainer -> motion-data/authority stage)
    - Strict anti-repeat penalty against recent layouts so consecutive days rotate smoothly
    """
    recent = [str(x).strip() for x in (recent_layouts or []) if str(x).strip() in REEL_LAYOUTS]
    last_used = recent[0] if recent else ""
    recent_set = set(recent[:3])

    ratios = [_probe_media_aspect(getattr(s, "path", ""), bool(getattr(s, "is_photo", True))) for s in shots]
    avg_ar = sum(ratios) / len(ratios) if ratios else 1.33
    distinct_paths = len({str(getattr(s, "path", "")) for s in shots if getattr(s, "path", "")})
    has_multi_assets = distinct_paths >= 2

    seg = (segment_key or "CHANGEMAKERS").strip().upper()
    cat = (category or "").strip().lower()

    scores: dict[str, float] = {k: 10.0 for k in ALL_REEL_LAYOUT_KEYS}

    # 1. Media aspect ratio demand
    if avg_ar >= 1.30:
        # Landscape footage/photos -> prefer framed landscape/square/floating cards over extreme 9:16 zoom
        scores["authority_stage"] += 5.0
        scores["floating_cinema_pip"] += 6.0
        scores["split_panel_pip"] += 5.5
        scores["dark_teal_motion_data"] += 4.5
        scores["editorial_v2_seamless_pip"] += 3.5
        scores["fullbleed_native_docu"] -= 3.5
    elif avg_ar <= 0.85:
        # Tall portrait footage -> shine in full-bleed / letterbox / seamless vertical
        scores["fullbleed_native_docu"] += 6.5
        scores["cinema_letterbox"] += 6.0
        scores["editorial_v2_seamless_pip"] += 5.0
        scores["editorial_dual_split"] += 4.0
        scores["authority_stage"] -= 3.0
    else:
        # Near-square / 4:3 mixed -> versatile across floating, split, letterbox, seamless
        scores["floating_cinema_pip"] += 5.0
        scores["editorial_v2_seamless_pip"] += 5.0
        scores["cinema_letterbox"] += 4.5
        scores["split_panel_pip"] += 4.5
        scores["editorial_dual_split"] += 4.0

    # 2. Multi-asset PiP & split eligibility
    if has_multi_assets:
        scores["floating_cinema_pip"] += 2.5
        scores["editorial_v2_seamless_pip"] += 2.5
        scores["split_panel_pip"] += 2.0
        scores["editorial_dual_split"] += 2.0
    else:
        for k in ("editorial_dual_split", "floating_cinema_pip", "editorial_v2_seamless_pip", "split_panel_pip"):
            scores[k] -= 4.0

    # 3. Content & segment demand
    if seg in ("CSR_IMPACT", "EXPLAINER") or any(w in cat for w in ("number", "csr", "explainer", "scheme", "data")):
        scores["dark_teal_motion_data"] += 6.0
        scores["authority_stage"] += 4.5
        scores["floating_cinema_pip"] += 2.5
    elif seg == "PRO_PLANET" or any(w in cat for w in ("green", "esg", "climate", "eco", "planet")):
        scores["editorial_v2_seamless_pip"] += 4.5
        scores["fullbleed_native_docu"] += 3.5
        scores["cinema_letterbox"] += 3.5
    elif seg == "GROUND_REPORT":
        scores["cinema_letterbox"] += 5.0
        scores["authority_stage"] += 4.0
        scores["split_panel_pip"] += 3.5
    elif seg == "IMPACT_CRAFT":
        scores["editorial_dual_split"] += 5.0
        scores["editorial_v2_seamless_pip"] += 4.5
        scores["split_panel_pip"] += 3.5
    else:  # CHANGEMAKERS / community hero
        scores["floating_cinema_pip"] += 4.5
        scores["editorial_v2_seamless_pip"] += 4.0
        scores["split_panel_pip"] += 3.5
        scores["cinema_letterbox"] += 3.0

    if has_counters:
        scores["floating_cinema_pip"] += 3.5
        scores["dark_teal_motion_data"] += 3.0

    # 4. Deterministic daily rotation bonus + strict anti-repeat penalty
    day_ord = (target_date or dt.date.today()).toordinal()
    rot_idx = day_ord % len(ALL_REEL_LAYOUT_KEYS)
    scores[ALL_REEL_LAYOUT_KEYS[rot_idx]] += 2.8
    scores[ALL_REEL_LAYOUT_KEYS[(rot_idx + 1) % len(ALL_REEL_LAYOUT_KEYS)]] += 1.4

    if last_used:
        scores[last_used] -= 14.0  # never repeat yesterday's layout
    for r_key in recent_set:
        if r_key != last_used:
            scores[r_key] -= 6.5

    chosen = max(ALL_REEL_LAYOUT_KEYS, key=lambda k: (scores[k], -ALL_REEL_LAYOUT_KEYS.index(k)))
    reason = (
        f"Selected '{chosen}' ({REEL_LAYOUTS[chosen].display_name}) for segment={seg}, "
        f"avg_aspect={avg_ar:.2f}, assets={distinct_paths}, counters={has_counters}, avoided={recent[:3]}"
    )
    return chosen, reason


# ---------------------------------------------------------------------------
# Typography & Visual Primitives
# ---------------------------------------------------------------------------

def _font(role: str, size: int) -> ImageFont.FreeTypeFont:
    sz = max(12, int(size))
    if role == "serif" and SERIF_FONT_PATH.exists():
        return ImageFont.truetype(str(SERIF_FONT_PATH), sz)
    mapping = {
        "heading": ("PlusJakartaSans-Bold.ttf", "Poppins-Bold.ttf"),
        "semibold": ("Inter-SemiBold.ttf", "Poppins-Medium.ttf"),
        "body": ("Inter-Regular.ttf", "Poppins-Regular.ttf"),
        "segment": ("Anton-Regular.ttf", "PlusJakartaSans-Bold.ttf"),
    }
    for fname in mapping.get(role, ("PlusJakartaSans-Bold.ttf",)):
        p = FONTS_DIR / fname
        if p.exists():
            return ImageFont.truetype(str(p), sz)
    return ImageFont.load_default()


def _clean(text: str) -> str:
    return " ".join((text or "").replace("*", "").split()).strip()


def _wrap(text: str, fnt: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    words = _clean(text).split()
    lines, cur = [], ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if dummy.textlength(cand, font=fnt) <= max_w:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _wrap_balanced(text: str, fnt: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    base = _wrap(text, fnt, max_w)
    if len(base) <= 1:
        return base
    n = len(base)
    lo, hi, best = int(max_w * 0.55), max_w, base
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _wrap(text, fnt, mid)
        if len(cand) <= n:
            best = cand
            hi = mid - 10
        else:
            lo = mid + 10
    return best


def _build_logo(scale: float = 1.0, on_dark: bool = False) -> Image.Image:
    icon_file = logo_path("icon-color") if not on_dark else (logo_path("icon-color").parent / "theimpactstory_icon_white.png")
    if not icon_file.exists():
        icon_file = logo_path("icon-color")
    icon_h = int(64 * scale)
    if icon_file.exists():
        icon = Image.open(icon_file).convert("RGBA")
        if not on_dark:
            r, g, b, a = icon.split()
            rgb = ImageEnhance.Color(Image.merge("RGB", (r, g, b))).enhance(1.22)
            rgb = ImageEnhance.Contrast(rgb).enhance(1.12)
            icon = Image.merge("RGBA", (*rgb.split(), a))
        icon_w = int(icon.width * (icon_h / icon.height))
        icon = icon.resize((icon_w, icon_h), Image.Resampling.LANCZOS)
    else:
        icon_w = icon_h
        icon = Image.new("RGBA", (icon_w, icon_h), (0, 0, 0, 0))

    f_word = _font("heading", int(22 * scale))
    gap = int(12 * scale)
    lines = (
        [("THE", (255, 255, 255)), ("IMPACT", WARM_GOLD), ("STORY", (255, 255, 255))]
        if on_dark
        else [("THE", TEAL), ("IMPACT", AMBER), ("STORY", TEAL)]
    )
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    max_tw = max(dummy.textbbox((0, 0), t, font=f_word)[2] for t, _ in lines)
    line_step = int(22 * scale)
    text_h = line_step * 2 + int(22 * scale)
    total_h = max(icon_h, text_h) + int(8 * scale)
    total_w = icon_w + gap + max_tw + int(8 * scale)

    out = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    out.alpha_composite(icon, (0, (total_h - icon_h) // 2))
    d = ImageDraw.Draw(out)
    ty0 = (total_h - text_h) // 2 - int(2 * scale)
    for idx, (txt, col) in enumerate(lines):
        d.text((icon_w + gap, ty0 + idx * line_step), txt, font=f_word, fill=(*col, 255))
    return out


def _draw_halftone(canvas: Image.Image, corner: str = "top_left", radius: int = 340) -> None:
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    cx = 0 if "left" in corner else W
    cy = 0 if "top" in corner else H
    xr = range(10, radius, 18) if "left" in corner else range(W - radius, W - 8, 18)
    yr = range(10, radius, 18) if "top" in corner else range(H - radius, H - 8, 18)
    for y in yr:
        for x in xr:
            dist = math.hypot(x - cx, y - cy)
            if dist > radius:
                continue
            t = 1.0 - dist / radius
            r = max(1.0, 3.5 * (t ** 1.35))
            d.ellipse((x - r, y - r, x + r, y + r), fill=(*DOT_COLOR, int(150 * (t ** 1.3))))
    canvas.alpha_composite(ov)


def _draw_badge(
    canvas: Image.Image,
    label: str,
    x: int,
    y: int,
    bg_rgb: tuple[int, int, int],
    *,
    size: int = 58,
    pad_x: int = 24,
    pad_y: int = 12,
    radius: int = 16,
    center_x: bool = False,
) -> tuple[int, int, int, int]:
    f = _font("segment", size)
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    bb = dummy.textbbox((0, 0), label, font=f)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    bw, bh = tw + pad_x * 2, th + pad_y * 2
    x0 = (W - bw) // 2 if center_x else x
    y0 = y

    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 5, x0 + bw, y0 + bh + 5), radius=radius, fill=(0, 0, 0, 85))
    canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(8)))

    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((x0, y0, x0 + bw, y0 + bh), radius=radius, fill=(*bg_rgb, 250))
    d.text((x0 + pad_x - bb[0], y0 + pad_y - bb[1]), label, font=f, fill=(255, 255, 255, 255))
    return (x0, y0, x0 + bw, y0 + bh)


def _fit_inset_photo(path: Path | None, w: int, h: int, centering=(0.5, 0.30)) -> Image.Image | None:
    if not path or not path.exists():
        return None
    try:
        im = Image.open(path).convert("RGB")
        im = ImageOps.fit(im, (w, h), method=Image.Resampling.LANCZOS, centering=centering)
        im = ImageEnhance.Contrast(im).enhance(1.06)
        im = ImageEnhance.Sharpness(im).enhance(1.08)
        return im.convert("RGBA")
    except Exception:
        return None


def _punch_hole(canvas: Image.Image, box: tuple[int, int, int, int], radius: int = 0) -> None:
    """Clear alpha to 0 inside `box` (optionally rounded) so live moving footage shows cleanly underneath."""
    x, y, bw, bh = box
    alpha = canvas.getchannel("A")
    ad = ImageDraw.Draw(alpha)
    if radius > 0:
        ad.rounded_rectangle((x, y, x + bw, y + bh), radius=radius, fill=0)
    else:
        ad.rectangle((x, y, x + bw, y + bh), fill=0)
    canvas.putalpha(alpha)


def _add_vignette(canvas: Image.Image, y0: int, y1: int, rgb=(0, 0, 0), a_start=210, a_end=0) -> None:
    hh = max(1, y1 - y0)
    ov = Image.new("RGBA", (W, hh), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    for row in range(hh):
        t = row / float(hh)
        a = int(a_start + (a_end - a_start) * (t * t * (3 - 2 * t)))
        d.line([(0, row), (W, row)], fill=(*rgb, max(0, min(255, a))))
    canvas.alpha_composite(ov, (0, y0))


def _pick_pip_photo(shots: Sequence[Any], explicit_pip: str | Path | None = None) -> Path | None:
    if explicit_pip and Path(explicit_pip).exists():
        return Path(explicit_pip)
    # Prefer a distinct photo shot (not shot 0 if possible) for visual contrast in PiP/split
    photo_paths = [Path(s.path) for s in shots if getattr(s, "is_photo", False) and Path(s.path).exists()]
    if len(photo_paths) >= 2:
        for p in photo_paths[1:]:
            if p != photo_paths[0]:
                return p
    return photo_paths[0] if photo_paths else None


# ---------------------------------------------------------------------------
# Static Frame Builder for All 8 Layouts
# ---------------------------------------------------------------------------

def build_layout_static_frame(
    *,
    layout_key: str,
    segment_key: str,
    headline: str,
    location_label: str,
    source_label: str,
    shots: Sequence[Any],
    pip_photo_path: str | Path | None = None,
    pip_label: str = "",
    primary_metric_value: str = "",
    primary_metric_label: str = "",
) -> Image.Image:
    """Build the 1080x1920 RGBA static studio overlay with transparent video cutout for any of the 8 layouts."""
    layout = REEL_LAYOUTS.get(layout_key, REEL_LAYOUTS["floating_cinema_pip"])
    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)
    clean_hl = _clean(headline) or "Real Stories. Real India."
    loc_up = _clean(location_label).upper() or "INDIA"
    src_clean = _clean(source_label)
    pip_src = _pick_pip_photo(shots, pip_photo_path)

    # 1. CINEMA LETTERBOX
    if layout.key == "cinema_letterbox":
        c = Image.new("RGBA", (W, H), (8, 10, 14, 255))
        _punch_hole(c, layout.video_box, radius=0)
        _add_vignette(c, 260, 450, rgb=(8, 10, 14), a_start=255, a_end=0)
        _add_vignette(c, 1300, 1660, rgb=(8, 10, 14), a_start=0, a_end=255)
        d = ImageDraw.Draw(c)
        d.rounded_rectangle((64, 210, 74, 318), radius=4, fill=(*seg_bg, 255))
        f1, f2 = _font("heading", 38), _font("semibold", 24)
        d.text((94, 208), f"{seg.badge} OF INDIA", font=f1, fill=(255, 255, 255, 255))
        pre = f"{loc_up}   |   "
        d.text((94, 264), pre, font=f2, fill=(203, 213, 225, 255))
        d.text((94 + d.textlength(pre, font=f2), 264), HANDLE.upper(), font=f2, fill=(*WARM_GOLD, 255))
        logo = _build_logo(0.88, on_dark=True)
        c.alpha_composite(logo, (W - logo.width - 54, 110))
        if src_clean:
            d.rounded_rectangle((64, 1255, 72, 1296), radius=3, fill=(*WARM_GOLD, 255))
            d.text((88, 1260), f"SOURCE: {src_clean.upper()}", font=_font("semibold", 22), fill=(255, 255, 255, 235))
        return c

    # 2. EDITORIAL DUAL SPLIT
    if layout.key == "editorial_dual_split":
        c = Image.new("RGBA", (W, H), (*BG_SLATE, 255))
        _draw_halftone(c, "top_left", 320)
        _draw_halftone(c, "bottom_right", 320)
        logo = _build_logo(1.12, on_dark=False)
        c.alpha_composite(logo, ((W - logo.width) // 2, 122))
        d = ImageDraw.Draw(c)
        f_h = _font("heading", 54)
        hl_lines = _wrap_balanced(clean_hl, f_h, 920)[:2]
        hy = 246
        for ln in hl_lines:
            d.text(((W - d.textlength(ln, font=f_h)) / 2, hy), ln, font=f_h, fill=(*INK_DARK, 255))
            hy += 66
        _draw_badge(c, seg.badge, 0, hy + 16, seg_bg, size=44, pad_x=28, pad_y=10, radius=14, center_x=True)
        # Left half = transparent hole for moving video, Right half = persistent anchor hero photo
        _punch_hole(c, layout.video_box, radius=0)
        anchor = _fit_inset_photo(pip_src, 536, 940, centering=(0.5, 0.30))
        if anchor is not None:
            c.alpha_composite(anchor, (544, 520))
        if src_clean:
            f_s = _font("body", 22)
            st = f"{_clean(location_label)}  ·  Source: {src_clean}" if _clean(location_label) else f"Source: {src_clean}"
            d.text(((W - d.textlength(st, font=f_s)) / 2, 1745), st, font=f_s, fill=(*INK_MUTED, 255))
        return c

    # 3. FULL-BLEED NATIVE DOCU
    if layout.key == "fullbleed_native_docu":
        c = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        _add_vignette(c, 0, 340, rgb=(0, 0, 0), a_start=185, a_end=0)
        _add_vignette(c, 1180, H, rgb=(0, 0, 0), a_start=0, a_end=230)
        d = ImageDraw.Draw(c)
        f_loc = _font("heading", 27)
        d.text((60, 128), loc_up, font=f_loc, fill=(255, 255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0, 180))
        if src_clean:
            d.text((60, 166), f"Source: {src_clean}", font=_font("semibold", 22), fill=(226, 232, 240, 235), stroke_width=2, stroke_fill=(0, 0, 0, 170))
        logo = _build_logo(0.90, on_dark=True)
        c.alpha_composite(logo, (W - logo.width - 52, 112))
        _draw_badge(c, seg.badge, 0, 1235, seg_bg, size=38, pad_x=22, pad_y=8, radius=10, center_x=True)
        return c

    # 4. AUTHORITY DARK STAGE
    if layout.key == "authority_stage":
        c = Image.new("RGBA", (W, H), (8, 10, 15, 255))
        _punch_hole(c, layout.video_box, radius=0)
        d = ImageDraw.Draw(c)
        logo = _build_logo(0.92, on_dark=True)
        c.alpha_composite(logo, (W - logo.width - 56, 110))
        _draw_badge(c, seg.badge, 58, 118, seg_bg, size=42, pad_x=22, pad_y=10, radius=12)
        f_ser = _font("serif", 52)
        h_lines = _wrap_balanced(clean_hl, f_ser, 940)[:3]
        hy = 278 if len(h_lines) >= 3 else 312
        for ln in h_lines:
            d.text(((W - d.textlength(ln, font=f_ser)) / 2, hy), ln, font=f_ser, fill=(*WARM_GOLD, 255))
            hy += 68
        d.line([(360, 540), (W - 360, 540)], fill=(*WARM_GOLD, 160), width=2)
        if src_clean:
            f_s = _font("body", 22)
            st = f"{_clean(location_label)}  ·  Source: {src_clean}" if _clean(location_label) else f"Source: {src_clean}"
            d.text(((W - d.textlength(st, font=f_s)) / 2, 1705), st, font=f_s, fill=(148, 163, 184, 255))
        return c

    # 5. DARK TEAL MOTION-DATA EXPLAINER
    if layout.key == "dark_teal_motion_data":
        c = Image.new("RGBA", (W, H), (4, 18, 20, 255))
        rad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rd = ImageDraw.Draw(rad)
        for r in range(740, 0, -20):
            t = 1.0 - (r / 740.0)
            rd.ellipse((W // 2 - r, 860 - int(r * 1.15), W // 2 + r, 860 + int(r * 1.15)), fill=(14, 72, 74, int(170 * (t ** 1.4))))
        c.alpha_composite(rad.filter(ImageFilter.GaussianBlur(26)))
        _punch_hole(c, layout.video_box, radius=layout.video_radius)
        d = ImageDraw.Draw(c)
        vx, vy, vw, vh = layout.video_box
        d.rounded_rectangle((vx, vy, vx + vw, vy + vh), radius=layout.video_radius, outline=(163, 230, 53, 180), width=3)
        logo = _build_logo(0.86, on_dark=True)
        c.alpha_composite(logo, (W - logo.width - 56, 110))
        _draw_badge(c, seg.badge, 58, 118, seg_bg, size=40, pad_x=22, pad_y=9, radius=12)
        f_k = _font("semibold", 26)
        k_txt = f"{loc_up}  ·  {seg.badge}"
        d.text(((W - d.textlength(k_txt, font=f_k)) / 2, 260), k_txt, font=f_k, fill=(148, 197, 192, 255))
        metric_head = _clean(primary_metric_value) or clean_hl[:24].upper()
        f_big = _font("segment", 118)
        while f_big.size > 54 and d.textlength(metric_head, font=f_big) > 920:
            f_big = _font("segment", f_big.size - 8)
        d.text(((W - d.textlength(metric_head, font=f_big)) / 2, 305), metric_head, font=f_big, fill=(*LIME_ACCENT, 255))
        if src_clean:
            f_s = _font("body", 22)
            st = f"Source: {src_clean}"
            d.text(((W - d.textlength(st, font=f_s)) / 2, 1690), st, font=f_s, fill=(148, 197, 192, 220))
        return c

    # 6. EDITORIAL STYLE V2 SEAMLESS + PIP
    if layout.key == "editorial_v2_seamless_pip":
        c = Image.new("RGBA", (W, H), (*BG_SLATE, 255))
        _punch_hole(c, layout.video_box, radius=0)
        # Silky smoothstep fade from #EEF2F8 header into live moving video!
        _add_vignette(c, 530, 740, rgb=BG_SLATE, a_start=255, a_end=0)
        _add_vignette(c, 1340, H, rgb=(10, 15, 24), a_start=0, a_end=225)
        _draw_halftone(c, "top_left", 350)
        logo = _build_logo(1.16, on_dark=False)
        c.alpha_composite(logo, ((W - logo.width) // 2, 112))
        d = ImageDraw.Draw(c)
        f_h = _font("heading", 56)
        h_lines = _wrap_balanced(clean_hl, f_h, 924)[:2]
        hy = 238
        for ln in h_lines:
            d.text(((W - d.textlength(ln, font=f_h)) / 2, hy), ln, font=f_h, fill=(*INK_DARK, 255))
            hy += 68
        pill_txt = f"{_clean(location_label)}  ·  Impact Story Desk" if _clean(location_label) else "Impact Story Desk"
        f_p = _font("semibold", 23)
        pw = min(W - 100, int(d.textlength(pill_txt, font=f_p) + 66))
        px0, py0 = (W - pw) // 2, hy + 18
        d.rounded_rectangle((px0, py0, px0 + pw, py0 + 44), radius=22, fill=(255, 255, 255, 245), outline=(226, 232, 240, 255), width=2)
        d.ellipse((px0 + 18, py0 + 15, px0 + 32, py0 + 29), fill=(*seg_bg, 255))
        d.text((px0 + 44, py0 + 8), pill_txt, font=f_p, fill=(*INK_DARK, 255))

        # Floating PiP inset (mid-right, clear of IG buttons)
        pip_im = _fit_inset_photo(pip_src, 326, 240, centering=(0.5, 0.35))
        if pip_im is not None:
            px, py = W - 326 - 48, 725
            sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(sh).rounded_rectangle((px, py + 10, px + 326, py + 250), radius=24, fill=(0, 0, 0, 145))
            c.alpha_composite(sh.filter(ImageFilter.GaussianBlur(14)))
            pmask = Image.new("L", (326, 240), 0)
            ImageDraw.Draw(pmask).rounded_rectangle((0, 0, 326, 240), radius=24, fill=255)
            pip_im.putalpha(pmask)
            c.alpha_composite(pip_im, (px, py))
            d.rounded_rectangle((px, py, px + 326, py + 240), radius=24, outline=(255, 255, 255, 245), width=5)
            if pip_label:
                f_pl = _font("semibold", 18)
                plw = min(296, int(d.textlength(pip_label, font=f_pl) + 24))
                d.rounded_rectangle((px + 14, py + 198, px + 14 + plw, py + 228), radius=15, fill=(15, 23, 42, 215))
                d.text((px + 26, py + 202), pip_label, font=f_pl, fill=(255, 255, 255, 255))

        _draw_badge(c, seg.badge, 52, 1615, seg_bg, size=74, pad_x=28, pad_y=14, radius=18)
        if src_clean:
            f_s = _font("body", 20)
            st = f"Source: {src_clean}"
            sw = d.textlength(st, font=f_s)
            d.rounded_rectangle((52, 1735, 52 + sw + 30, 1771), radius=18, fill=(15, 23, 42, 200))
            d.text((67, 1742), st, font=f_s, fill=(226, 232, 240, 255))
        return c

    # 7. 60/40 SPLIT PANEL + CIRCULAR PIP
    if layout.key == "split_panel_pip":
        c = Image.new("RGBA", (W, H), (*BG_SLATE, 255))
        _punch_hole(c, layout.video_box, radius=0)
        split_y = layout.video_box[3]
        _add_vignette(c, 0, 260, rgb=(0, 0, 0), a_start=170, a_end=0)
        _add_vignette(c, split_y - 150, split_y, rgb=(0, 0, 0), a_start=0, a_end=115)
        _draw_halftone(c, "bottom_right", 340)
        d = ImageDraw.Draw(c)
        f_loc = _font("semibold", 23)
        lw = d.textlength(loc_up, font=f_loc)
        d.rounded_rectangle((56, 118, 56 + lw + 36, 164), radius=23, fill=(15, 23, 42, 200))
        d.text((74, 128), loc_up, font=f_loc, fill=(255, 255, 255, 255))
        logo = _build_logo(0.90, on_dark=True)
        c.alpha_composite(logo, (W - logo.width - 54, 108))
        d.rectangle((0, split_y - 4, W, split_y + 4), fill=(*seg_bg, 255))
        _draw_badge(c, seg.badge, 58, split_y - 54, seg_bg, size=62, pad_x=26, pad_y=12, radius=16)

        pip_im = _fit_inset_photo(pip_src, 236, 236, centering=(0.5, 0.25))
        if pip_im is not None:
            px, py = W - 236 - 64, split_y - 118
            sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(sh).ellipse((px, py + 10, px + 236, py + 246), fill=(0, 0, 0, 125))
            c.alpha_composite(sh.filter(ImageFilter.GaussianBlur(14)))
            cmask = Image.new("L", (236, 236), 0)
            ImageDraw.Draw(cmask).ellipse((0, 0, 236, 236), fill=255)
            pip_im.putalpha(cmask)
            c.alpha_composite(pip_im, (px, py))
            d.ellipse((px, py, px + 236, py + 236), outline=(255, 255, 255, 255), width=8)

        f_h = _font("heading", 48)
        h_lines = _wrap(clean_hl, f_h, 680)[:2]
        hy = split_y + 84
        for ln in h_lines:
            d.text((64, hy), ln, font=f_h, fill=(*INK_DARK, 255))
            hy += 60
        d.line([(64, hy + 18), (W - 64, hy + 18)], fill=(*HAIRLINE, 255), width=2)
        if src_clean:
            d.text((64, 1745), f"Source: {src_clean}  ·  {HANDLE}", font=_font("semibold", 23), fill=(*INK_MUTED, 255))
        return c

    # 8. FLOATING CINEMA CARD + DUAL PIP (Default versatile workhorse!)
    c = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # Subtle dark tint over blurred ambient backdrop everywhere outside the sharp cinema card
    tint = Image.new("RGBA", (W, H), (10, 12, 16, 175))
    _punch_hole(tint, layout.video_box, radius=layout.video_radius)
    c.alpha_composite(tint)

    vx, vy, vw, vh = layout.video_box
    d = ImageDraw.Draw(c)
    d.rounded_rectangle((vx, vy, vx + vw, vy + vh), radius=layout.video_radius, outline=(255, 255, 255, 95), width=3)

    logo = _build_logo(1.06, on_dark=True)
    c.alpha_composite(logo, ((W - logo.width) // 2, 108))

    f_h = _font("heading", 52)
    h_lines = _wrap_balanced(clean_hl, f_h, 920)[:2]
    hy = 232
    for ln in h_lines:
        lx = (W - d.textlength(ln, font=f_h)) / 2
        d.text((lx, hy), ln, font=f_h, fill=(255, 255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0, 180))
        hy += 64

    _draw_badge(c, seg.badge, vx + 28, vy + vh - 54, seg_bg, size=56, pad_x=24, pad_y=12, radius=16)

    pip_im = _fit_inset_photo(pip_src, 310, 212, centering=(0.5, 0.35))
    if pip_im is not None:
        px, py = vx + vw - 310 - 22, vy - 34
        sh2 = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(sh2).rounded_rectangle((px, py + 10, px + 310, py + 222), radius=24, fill=(0, 0, 0, 165))
        c.alpha_composite(sh2.filter(ImageFilter.GaussianBlur(14)))
        pm = Image.new("L", (310, 212), 0)
        ImageDraw.Draw(pm).rounded_rectangle((0, 0, 310, 212), radius=24, fill=255)
        pip_im.putalpha(pm)
        c.alpha_composite(pip_im, (px, py))
        d.rounded_rectangle((px, py, px + 310, py + 212), radius=24, outline=(*WARM_GOLD, 245), width=4)

    if src_clean:
        f_s = _font("body", 22)
        st = f"{_clean(location_label)}  ·  Source: {src_clean}" if _clean(location_label) else f"Source: {src_clean}"
        d.text(((W - d.textlength(st, font=f_s)) / 2, 1645), st, font=f_s, fill=(203, 213, 225, 230))
    return c


# ---------------------------------------------------------------------------
# Fast Per-Frame Kinetic Overlay (Subtitles + Animated Counters / Bars)
# ---------------------------------------------------------------------------

def _ease_out(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1.0 - (1.0 - x) ** 3


def _vis(t: float, a: float, b: float, fin: float = 0.22, fout: float = 0.16) -> float:
    if b <= a:
        return 0.0
    return _ease_out((t - a) / max(fin, 0.01)) * (1.0 - _ease_out(max(0.0, (t - (b - fout)) / max(fout, 0.01))))


def draw_layout_dynamic_overlay(
    frame: Image.Image,
    *,
    t: float,
    layout_key: str,
    segment_key: str,
    hook_lines: Sequence[str],
    hook_end: float,
    phrases: Sequence[Any],
    counters: Sequence[Any],
) -> None:
    """Draw timed kinetic captions, opening hook (when applicable), and live counters directly onto `frame`."""
    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)
    d = ImageDraw.Draw(frame)

    # 1. Animated stat counter badge (for floating_cinema_pip, dark_teal_motion_data, or top-right fallback)
    if layout_key == "dark_teal_motion_data":
        # Render smooth growing 2.5D stat bars in y=1030..1350
        p_bar = _ease_out(min(1.0, max(0.0, (t - 0.35) / 1.1)))
        bar_items = []
        for idx, ctr in enumerate(counters[:3]):
            bar_items.append((str(ctr.value), str(ctr.label)))
        if not bar_items:
            bar_items = [("100%", "Verified"), ("REAL", "On-Ground"), ("INDIA", "Impact")]
        elif len(bar_items) == 1:
            bar_items = [("INDIA", "Impact"), bar_items[0], ("VERIFIED", "Primary")]
        elif len(bar_items) == 2:
            bar_items = [bar_items[0], bar_items[1], ("VERIFIED", "Impact")]
        heights = [205, 295, 245]
        cols = [(20, 96, 94), LIME_ACCENT, (28, 132, 122)]
        base_y, bar_w, gap = 1350, 240, 46
        start_x = (W - (3 * bar_w + 2 * gap)) // 2
        for i, ((val, lbl), full_h, col) in enumerate(zip(bar_items, heights, cols)):
            bh = max(36, int(full_h * p_bar))
            bx, by = start_x + i * (bar_w + gap), base_y - bh
            d.rounded_rectangle((bx, by, bx + bar_w, base_y), radius=22, fill=(*col, 245))
            fv = _font("heading", 42)
            while fv.size > 26 and d.textlength(val, font=fv) > bar_w - 10:
                fv = _font("heading", fv.size - 4)
            d.text((bx + (bar_w - d.textlength(val, font=fv)) / 2, by - 54), val, font=fv, fill=(*LIME_ACCENT, 255) if i == 1 else (255, 255, 255, 255))
            fl = _font("semibold", 22)
            d.text((bx + (bar_w - d.textlength(lbl, font=fl)) / 2, base_y + 16), lbl[:18], font=fl, fill=(203, 224, 222, 255))

    elif layout_key == "floating_cinema_pip" and counters:
        # Persistent overlapping stat pill on bottom-right corner of floating cinema card (settles by 0.95s for clean covers)
        ctr = counters[0]
        p_c = _ease_out(min(1.0, max(0.0, (t - 0.15) / 0.80)))
        txt_val = str(ctr.value).strip()
        m = re.match(r"^([^\d]*)([\d,]+)(.*)$", txt_val)
        if m and t < 0.95:
            pre, num_raw, suf = m.groups()
            target_n = int(num_raw.replace(",", ""))
            cur_n = int(target_n * p_c)
            txt_val = f"{pre}{cur_n:,}{suf}" if "," in num_raw else f"{pre}{cur_n}{suf}"
        st_w, st_h = 290, 96
        st_x, st_y = 66 + 948 - st_w - 24, 425 + 880 - 56
        d.rounded_rectangle((st_x, st_y, st_x + st_w, st_y + st_h), radius=20, fill=(15, 23, 42, 242), outline=(*WARM_GOLD, 215), width=2)
        f_sv = _font("segment", 44)
        f_sl = _font("semibold", 18)
        d.text((st_x + 22, st_y + 8), txt_val, font=f_sv, fill=(*WARM_GOLD, 255))
        d.text((st_x + 22, st_y + 62), str(ctr.label)[:20].upper(), font=f_sl, fill=(226, 232, 240, 255))

    # 2. Active text line: either opening hook (t < hook_end) OR synced spoken phrase (t >= hook_end)
    active_text = ""
    hi_words: set[str] = set()
    alpha = 255

    if t < hook_end:
        # On layouts WITHOUT a persistent headline at top, show the punchy 2-line hook in the caption zone!
        if layout_key in ("cinema_letterbox", "fullbleed_native_docu"):
            active_text = " ".join(_clean(x) for x in hook_lines if _clean(x))
            alpha = int(255 * _vis(t, -0.5, hook_end, 0.22, 0.18))
            # Highlight numbers / key words automatically
            hi_words = {re.sub(r"[^\w%₹+]+", "", w).lower() for w in active_text.split() if any(ch.isdigit() for ch in w)}
        else:
            # Show the first hook subline or first beat calmly in caption zone without repeating full title
            if len(hook_lines) >= 2:
                active_text = _clean(hook_lines[1])
                alpha = int(255 * _vis(t, -0.5, hook_end, 0.22, 0.18))
    else:
        for ph in phrases:
            if ph.start <= t < ph.end:
                active_text = _clean(ph.text)
                hi_words = {re.sub(r"[^\w%₹+]+", "", w).lower() for w in (ph.highlight_words or [])}
                alpha = int(255 * _vis(t, ph.start, ph.end, 0.16, 0.12))
                break

    if not active_text or alpha <= 8:
        return

    # 3. Render active caption styled natively for the chosen layout!
    if layout_key == "split_panel_pip":
        # Clean white card inside the bottom #EEF2F8 panel (zero overlap on video!)
        cap_y = 1352
        d.rounded_rectangle((64, cap_y, W - 64, cap_y + 178), radius=24, fill=(255, 255, 255, int(245 * alpha / 255)), outline=(*HAIRLINE, alpha), width=2)
        d.rounded_rectangle((64, cap_y + 26, 74, cap_y + 152), radius=5, fill=(*seg_bg, alpha))
        f_c = _font("heading", 38)
        lines = _wrap(active_text, f_c, W - 210)[:3]
        ty = cap_y + max(24, (178 - len(lines) * 48) // 2)
        for li, ln in enumerate(lines):
            col = seg_bg if li == len(lines) - 1 and len(lines) > 1 else INK_DARK
            d.text((100, ty), ln, font=f_c, fill=(*col, alpha))
            ty += 48
        return

    if layout_key == "editorial_dual_split":
        # Clean crisp emerald-highlighted text in bottom #EEF2F8 band (no dark drop shadow!)
        f_c = _font("heading", 42)
        lines = _wrap_balanced(active_text, f_c, 920)[:3]
        y = 1520 + (3 - len(lines)) * 22
        for ln in lines:
            words = ln.split()
            tot_w = d.textlength(ln, font=f_c)
            x = (W - tot_w) / 2
            for w in words:
                clean_w = re.sub(r"[^\w%₹+]+", "", w).lower()
                col = seg_bg if clean_w in hi_words else INK_DARK
                d.text((x, y), w, font=f_c, fill=(*col, alpha))
                x += d.textlength(w + " ", font=f_c)
            y += 56
        return

    # Dark / Vignetted caption zones (cinema_letterbox, fullbleed_native_docu, authority_stage,
    # dark_teal_motion_data, editorial_v2_seamless_pip, floating_cinema_pip)
    zone_map = {
        "cinema_letterbox": (1380, 48, 62, WARM_GOLD, (255, 255, 255), True),
        "fullbleed_native_docu": (1325, 52, 68, BRIGHT_GREEN, (255, 255, 255), True),
        "authority_stage": (1495, 44, 60, WARM_GOLD, (255, 255, 255), False),
        "dark_teal_motion_data": (1475, 52, 66, LIME_ACCENT, (255, 255, 255), False),
        "editorial_v2_seamless_pip": (1435, 46, 60, WARM_GOLD, (255, 255, 255), True),
        "floating_cinema_pip": (1425, 48, 62, WARM_GOLD, (255, 255, 255), True),
    }
    y_start, f_size, l_step, hi_col, base_col, use_stroke = zone_map.get(
        layout_key, (1425, 48, 62, WARM_GOLD, (255, 255, 255), True)
    )
    f_c = _font("heading", f_size)
    lines = _wrap_balanced(active_text, f_c, 920)[:3]
    y = y_start
    for ln in lines:
        words = ln.split()
        x = (W - d.textlength(ln, font=f_c)) / 2
        for w in words:
            clean_w = re.sub(r"[^\w%₹+]+", "", w).lower()
            col = hi_col if clean_w in hi_words else base_col
            if use_stroke:
                d.text((x, y), w, font=f_c, fill=(*col, alpha), stroke_width=3, stroke_fill=(0, 0, 0, min(215, alpha)))
            else:
                d.text((x, y), w, font=f_c, fill=(*col, alpha))
            x += d.textlength(w + " ", font=f_c)
        y += l_step
