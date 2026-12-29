"""Minimalist white-editorial Instagram/Facebook Poster & Carousel (1080x1350) and Story (1080x1920) renderer.

Strictly enforces @theimpactstory layout rules:
- Posters & Carousels: 1080x1350, plain WHITE (#FFFFFF) background with clean white margins
- Top: Plain headline (max 2 lines, black, bold, left-aligned; no colored pills or markup)
- Middle: One real, unfiltered photo (~60% of the canvas height = 810px)
- Bottom: 1-2 short lines of Hinglish context, followed by photo credit and source
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from automation.config import FONTS_DIR, HANDLE, SeriesStyle, logo_path

POST_W, POST_H = 1080, 1350
STORY_W, STORY_H = 1080, 1920
MARGIN_X = 64

# Clean editorial monochrome palette + Editorial Style v2 Soft Slate & Brand tokens
WHITE_BG = (255, 255, 255)
BLACK_TEXT = (17, 17, 17)
GREEN_HIGHLIGHT = (15, 107, 80)  # #0F6B50
BODY_TEXT = (38, 38, 38)
CREDIT_TEXT = (96, 96, 96)
MUTED_TEXT = (130, 130, 130)
RULE_COLOR = (226, 226, 226)
CARD_TINT = (247, 247, 247)

# Editorial Style v2 locked tokens
V2_BG_SLATE = (238, 242, 248)     # #EEF2F8
V2_INK_DARK = (17, 24, 39)        # #111827
V2_INK_MUTED = (71, 85, 105)      # #475569
V2_BRAND_TEAL = (0, 91, 80)       # #005B50
V2_BRAND_AMBER = (217, 119, 6)    # #D97706 (high-contrast amber on light canvas)
V2_HAIRLINE = (203, 213, 225)     # #CBD5E1
V2_DOT_COLOR = (190, 204, 224)    # Subtle slate halftone matrix


def load_font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS_DIR / f"Poppins-{weight}.ttf"), size)


def _strip_markup(text: str) -> str:
    return " ".join((text or "").replace("*", "").split()).strip()


def _tokenize_highlight(text: str) -> list[tuple[str, bool]]:
    """Split text into (word, is_highlighted) tuples using *phrase* inline markers."""
    tokens: list[tuple[str, bool]] = []
    parts = (text or "").split("*")
    for idx, part in enumerate(parts):
        is_hi = (idx % 2 == 1) and (idx < len(parts) - 1)
        for word in part.split():
            if word:
                tokens.append((word, is_hi))
    return tokens


def _wrap_tokens(
    draw: ImageDraw.ImageDraw,
    tokens: list[tuple[str, bool]],
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[list[tuple[str, bool]]]:
    if not tokens:
        return []
    lines: list[list[tuple[str, bool]]] = []
    cur: list[tuple[str, bool]] = []
    for tok in tokens:
        cand_words = [w for w, _ in cur] + [tok[0]]
        cand = " ".join(cand_words)
        if cur and draw.textlength(cand, font=font) > max_width:
            lines.append(cur)
            cur = [tok]
        else:
            cur.append(tok)
    if cur:
        lines.append(cur)
    return lines


def _fit_highlight_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    weight: str,
    max_size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
    max_height: float | None = None,
    line_height_mult: float = 1.2,
) -> tuple[ImageFont.FreeTypeFont, list[list[tuple[str, bool]]]]:
    tokens = _tokenize_highlight(text)
    if not tokens:
        return load_font(weight, min_size), []
    size = max_size
    while size >= min_size:
        f = load_font(weight, size)
        lines = _wrap_tokens(draw, tokens, f, max_width)
        total_h = len(lines) * size * line_height_mult
        if len(lines) <= max_lines and (max_height is None or total_h <= max_height):
            return f, lines
        size -= 2
    f = load_font(weight, min_size)
    lines = _wrap_tokens(draw, tokens, f, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last_line = list(lines[-1])
        while last_line:
            cand = " ".join(w for w, _ in last_line).rstrip(" ,;:-") + "…"
            if draw.textlength(cand, font=f) <= max_width:
                break
            last_line.pop()
        if last_line:
            w, hi = last_line[-1]
            last_line[-1] = (w.rstrip(" ,;:-") + "…", hi)
            lines[-1] = last_line
        else:
            lines[-1] = [("…", False)]
    return f, lines


def _draw_highlight_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[list[tuple[str, bool]]],
    font: ImageFont.FreeTypeFont,
    x: float,
    y: float,
    base_rgb: tuple[int, int, int],
    highlight_rgb: tuple[int, int, int],
    line_height_mult: float = 1.2,
) -> float:
    lh = int(round(font.size * line_height_mult))
    cur_y = y
    for line_tokens in lines:
        # Group consecutive tokens with the same highlight flag to preserve native kerning
        segments: list[tuple[str, bool]] = []
        for idx, (word, is_hi) in enumerate(line_tokens):
            piece = word if idx == 0 else f" {word}"
            if segments and segments[-1][1] == is_hi:
                segments[-1] = (segments[-1][0] + piece, is_hi)
            else:
                segments.append((piece, is_hi))
        drawn = ""
        for seg_text, is_hi in segments:
            seg_x = x + draw.textlength(drawn, font=font)
            draw.text((seg_x, cur_y), seg_text, font=font, fill=highlight_rgb if is_hi else base_rgb)
            drawn += seg_text
        cur_y += lh
    return cur_y


def _paste_small_logo(
    canvas: Image.Image,
    *,
    right_x: int,
    bottom_y: int,
    target_h: int = 34,
) -> tuple[int, int, int, int] | None:
    """Paste the small horizontal color logo cleanly on a white canvas (bottom-right aligned)."""
    lp = logo_path("color")
    if not lp.exists():
        return None
    logo = Image.open(lp).convert("RGBA")
    bbox = logo.getbbox()
    if bbox:
        logo = logo.crop(bbox)
    lw, lh = logo.size
    if lw <= 0 or lh <= 0:
        return None
    scale = target_h / lh
    new_w = max(1, int(round(lw * scale)))
    new_h = max(1, int(round(lh * scale)))
    resized = logo.resize((new_w, new_h), Image.Resampling.LANCZOS)
    x = right_x - new_w
    y = bottom_y - new_h
    canvas.paste(resized, (x, y), resized)
    return (x, y, new_w, new_h)


def wrap_plain(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[str]:
    words = _strip_markup(text).split()
    if not words:
        return []
    lines: list[str] = []
    cur: list[str] = []
    for w in words:
        cand = " ".join(cur + [w])
        if cur and draw.textlength(cand, font=font) > max_width:
            lines.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(" ".join(cur))
    return lines


def fit_plain_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    weight: str,
    max_size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
    max_height: float | None = None,
    line_height_mult: float = 1.2,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    clean = _strip_markup(text)
    if not clean:
        return load_font(weight, min_size), []
    size = max_size
    while size >= min_size:
        f = load_font(weight, size)
        lines = wrap_plain(draw, clean, f, max_width)
        total_h = len(lines) * size * line_height_mult
        if len(lines) <= max_lines and (max_height is None or total_h <= max_height):
            return f, lines
        size -= 2
    f = load_font(weight, min_size)
    lines = wrap_plain(draw, clean, f, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textlength(last + "…", font=f) > max_width:
            parts = last.rsplit(" ", 1)
            if len(parts) == 1:
                last = last[:-1]
            else:
                last = parts[0]
        lines[-1] = (last.rstrip(" ,;:-") + "…") if last else "…"
    return f, lines


def _draw_plain_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.FreeTypeFont,
    x: float,
    y: float,
    rgb: tuple[int, int, int],
    line_height_mult: float = 1.2,
) -> float:
    lh = int(round(font.size * line_height_mult))
    cur_y = y
    for line in lines:
        draw.text((x, cur_y), line, font=font, fill=rgb)
        cur_y += lh
    return cur_y


def cover_crop(img: Image.Image, target_w: int, target_h: int, focus_x: float = 0.5, focus_y: float = 0.35) -> Image.Image:
    """Scale and crop an image to completely cover target_w x target_h with zero filters/tints."""
    img = img.convert("RGB")
    src_w, src_h = img.size
    scale = max(target_w / src_w, target_h / src_h)
    new_w, new_h = int(round(src_w * scale)), int(round(src_h * scale))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = int(round((new_w - target_w) * min(max(focus_x, 0.0), 1.0)))
    top = int(round((new_h - target_h) * min(max(focus_y, 0.0), 1.0)))
    return resized.crop((left, top, left + target_w, top + target_h))


def _format_attribution(photo_credit: str, source_line: str) -> str:
    """Format clean 'Photo: ... | Source: ...' attribution for the poster bottom."""
    pc = _strip_markup(photo_credit)
    src = _strip_markup(source_line)

    # Avoid double prefixes if caller already passed 'Photo: ...' or 'Source: ...'
    if pc.lower().startswith("photo credit:"):
        pc = pc[13:].strip()
    elif pc.lower().startswith("photo:"):
        pc = pc[6:].strip()
    if src.lower().startswith("source:"):
        src = src[7:].strip()

    # If source_line already bundles both Photo & Source, use it directly
    if src and ("photo:" in src.lower() and "source:" in src.lower()):
        return src

    parts: list[str] = []
    if pc:
        parts.append(f"Photo: {pc}")
    if src:
        parts.append(f"Source: {src}")
    return "  |  ".join(parts)


def _render_white_editorial_frame(
    *,
    photo_path: str | Path,
    headline: str,
    body: str,
    photo_credit: str,
    source_line: str,
    out_path: str | Path,
    slide_label: str = "",
    focus_x: float = 0.5,
    focus_y: float = 0.35,
    highlight_rgb: tuple[int, int, int] = GREEN_HIGHLIGHT,
) -> Path:
    """Render one 1080x1350 plain white editorial poster/carousel slide.

    Geometry (1080x1350):
    - White margins: 64px left/right, 56px top, 44px bottom
    - Top zone (y=56..196): Bold left-aligned headline (max 2 lines; optional *phrase* in #0F6B50)
    - Breathing space between headline and photo (~56-68px clean white gap)
    - Middle zone (y=244..1038): One real, unfiltered photo (952x794 = ~59% of height)
    - Bottom zone (y=1064..1306): 1-2 short lines of context + Photo credit & Source + small brand logo
    """
    canvas = Image.new("RGB", (POST_W, POST_H), WHITE_BG)
    draw = ImageDraw.Draw(canvas)
    content_w = POST_W - 2 * MARGIN_X  # 952px

    # --- TOP: Plain headline (max 2 lines, black bold left-aligned; optional *phrase* green highlight) ---
    hl_font, hl_lines = _fit_highlight_text(
        draw,
        headline,
        weight="Bold",
        max_size=52,
        min_size=32,
        max_width=content_w,
        max_lines=2,
        max_height=140,
        line_height_mult=1.18,
    )
    hl_lh = int(round(hl_font.size * 1.18))
    hl_total_h = len(hl_lines) * hl_lh
    # Anchor headline cleanly near top with generous whitespace before the photo
    hl_y = 56 if len(hl_lines) >= 2 else 88
    photo_y = max(244, hl_y + hl_total_h + 62)
    _draw_highlight_lines(
        draw,
        hl_lines,
        hl_font,
        MARGIN_X,
        hl_y,
        BLACK_TEXT,
        highlight_rgb,
        line_height_mult=1.18,
    )

    # --- MIDDLE: One real, unfiltered photo (~60% of 1350px height) ---
    photo_h = 794
    photo_w = content_w
    photo = cover_crop(Image.open(photo_path), photo_w, photo_h, focus_x=focus_x, focus_y=focus_y)
    canvas.paste(photo, (MARGIN_X, photo_y))

    # --- BOTTOM: 1-2 short lines of context, followed by photo credit and source ---
    context_y = photo_y + photo_h + 26
    ctx_font, ctx_lines = fit_plain_text(
        draw,
        body,
        weight="Regular",
        max_size=30,
        min_size=22,
        max_width=content_w,
        max_lines=2,
        max_height=92,
        line_height_mult=1.32,
    )
    after_ctx = _draw_plain_lines(draw, ctx_lines, ctx_font, MARGIN_X, context_y, BODY_TEXT, line_height_mult=1.32)

    # Attribution (Photo credit + Source)
    attr_text = _format_attribution(photo_credit, source_line)
    attr_y = max(after_ctx + 16, 1180)
    if attr_text:
        attr_font, attr_lines = fit_plain_text(
            draw,
            attr_text,
            weight="Medium",
            max_size=21,
            min_size=17,
            max_width=content_w,
            max_lines=2,
            max_height=60,
            line_height_mult=1.28,
        )
        _draw_plain_lines(draw, attr_lines, attr_font, MARGIN_X, attr_y, CREDIT_TEXT, line_height_mult=1.28)

    # Small brand logo in bottom-right white margin (plus optional subtle slide counter on left)
    logo_box = _paste_small_logo(canvas, right_x=POST_W - MARGIN_X, bottom_y=POST_H - 42, target_h=34)
    meta_font = load_font("Medium", 20)
    if slide_label:
        sl_y = (logo_box[1] + (logo_box[3] - 20) // 2) if logo_box else (POST_H - 56)
        draw.text((MARGIN_X, sl_y), slide_label, font=meta_font, fill=MUTED_TEXT)
    elif logo_box is None:
        right_w = draw.textlength(HANDLE, font=meta_font)
        draw.text((POST_W - MARGIN_X - right_w, POST_H - 54), HANDLE, font=meta_font, fill=MUTED_TEXT)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, format="PNG", optimize=True)
    return out


# =============================================================================
# Editorial Style v2 Helpers (Prominent Stacked Logo + Photo-Fade + Segment Banner)
# =============================================================================


def _v2_font(role: str, size: int) -> ImageFont.FreeTypeFont:
    """Load Editorial Style v2 typography: Plus Jakarta Sans Bold, Inter, and Anton display."""
    mapping = {
        "heading": ("PlusJakartaSans-Bold.ttf", "Poppins-Bold.ttf"),
        "semibold": ("Inter-SemiBold.ttf", "Poppins-Medium.ttf"),
        "body": ("Inter-Regular.ttf", "Poppins-Regular.ttf"),
        "segment": ("Anton-Regular.ttf", "PlusJakartaSans-Bold.ttf"),
    }
    for fname in mapping.get(role, ("Inter-Regular.ttf",)):
        p = FONTS_DIR / fname
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return load_font("Bold", size)


def _draw_v2_halftone_corner(
    canvas: Image.Image,
    corner: str = "top_left",
    radius_px: int = 340,
) -> None:
    """Subtle editorial halftone dot fade in a corner (RGBA canvas)."""
    w, h = canvas.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    step = 18
    cx = 0 if "left" in corner else w
    cy = 0 if "top" in corner else h
    x_range = range(10, radius_px, step) if "left" in corner else range(w - radius_px, w - 8, step)
    y_range = range(10, radius_px, step) if "top" in corner else range(h - radius_px, h - 8, step)
    for y in y_range:
        for x in x_range:
            dist = math.hypot(x - cx, y - cy)
            if dist > radius_px:
                continue
            t = 1.0 - (dist / radius_px)
            r = max(1.1, 3.6 * (t ** 1.35))
            alpha = int(155 * (t ** 1.3))
            d.ellipse((x - r, y - r, x + r, y + r), fill=(*V2_DOT_COLOR, alpha))
    canvas.alpha_composite(overlay)


def build_upgraded_logo_lockup(scale: float = 1.0) -> Image.Image:
    """Build prominent, high-visibility stacked THE / IMPACT / STORY lockup with ripple-sun icon."""
    icon_file = logo_path("icon-color")
    icon_h = int(68 * scale)
    if icon_file.exists():
        icon = Image.open(icon_file).convert("RGBA")
        r, g, b, a = icon.split()
        rgb = Image.merge("RGB", (r, g, b))
        rgb = ImageEnhance.Color(rgb).enhance(1.22)
        rgb = ImageEnhance.Contrast(rgb).enhance(1.12)
        rgb = ImageEnhance.Brightness(rgb).enhance(0.95)
        icon = Image.merge("RGBA", (*rgb.split(), a))
        icon_w = int(icon.width * (icon_h / icon.height))
        icon = icon.resize((icon_w, icon_h), Image.Resampling.LANCZOS)
    else:
        icon_w = icon_h
        icon = Image.new("RGBA", (icon_w, icon_h), (0, 0, 0, 0))

    f_word = _v2_font("heading", int(23 * scale))
    gap = int(12 * scale)
    lines = [
        ("THE", V2_BRAND_TEAL),
        ("IMPACT", V2_BRAND_AMBER),
        ("STORY", V2_BRAND_TEAL),
    ]
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    max_tw = 0
    last_lh = int(22 * scale)
    for txt, _ in lines:
        bbox = dummy.textbbox((0, 0), txt, font=f_word)
        max_tw = max(max_tw, bbox[2] - bbox[0])
        last_lh = bbox[3] - bbox[1]

    line_step = int(23 * scale)
    text_block_h = line_step * 2 + last_lh
    total_h = max(icon_h, text_block_h) + int(10 * scale)
    total_w = icon_w + gap + max_tw + int(8 * scale)

    lockup = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    lockup.alpha_composite(icon, (0, (total_h - icon_h) // 2))

    d = ImageDraw.Draw(lockup)
    ty_start = (total_h - text_block_h) // 2 - int(3 * scale)
    tx = icon_w + gap
    for idx, (txt, col) in enumerate(lines):
        d.text((tx, ty_start + idx * line_step), txt, font=f_word, fill=(*col, 255))
    return lockup


def _v2_wrap_lines(text: str, fnt: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    words = _strip_markup(text).split()
    lines: list[str] = []
    cur = ""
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


def _v2_wrap_balanced_lines(text: str, fnt: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    """Wrap headline evenly across minimum lines to prevent lonely single-word orphan lines."""
    base = _v2_wrap_lines(text, fnt, max_w)
    if len(base) <= 1:
        return base
    n_lines = len(base)
    lo, hi = int(max_w * 0.55), max_w
    best = base
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _v2_wrap_lines(text, fnt, mid)
        if len(cand) <= n_lines:
            best = cand
            hi = mid - 10
        else:
            lo = mid + 10
    return best


def _paste_v2_blended_photo(
    canvas: Image.Image,
    photo_path: str | Path,
    photo_top_y: int,
    fade_end_y: int,
    crop_centering: tuple[float, float] = (0.5, 0.35),
    bottom_vignette_alpha: int = 165,
) -> None:
    """Paste full-bleed real photo from photo_top_y..H with silky smoothstep fade into #EEF2F8."""
    w, h = canvas.size
    target_h = max(1, h - photo_top_y)
    im = Image.open(photo_path).convert("RGB")
    im = ImageOps.fit(im, (w, target_h), method=Image.Resampling.LANCZOS, centering=crop_centering)
    im = ImageEnhance.Contrast(im).enhance(1.06)
    im = ImageEnhance.Sharpness(im).enhance(1.08)
    photo_rgba = im.convert("RGBA")

    fade_h = max(1, fade_end_y - photo_top_y)
    mask = Image.new("L", (w, target_h), 255)
    md = ImageDraw.Draw(mask)
    for row in range(min(fade_h, target_h)):
        t = row / float(fade_h)
        s = t * t * (3.0 - 2.0 * t)
        md.line([(0, row), (w, row)], fill=int(255 * s))
    photo_rgba.putalpha(mask)
    canvas.alpha_composite(photo_rgba, (0, photo_top_y))

    if bottom_vignette_alpha > 0:
        vig_h = 240
        vig = Image.new("RGBA", (w, vig_h), (0, 0, 0, 0))
        vd = ImageDraw.Draw(vig)
        for row in range(vig_h):
            t = row / float(vig_h)
            a = int(bottom_vignette_alpha * (t ** 1.65))
            vd.line([(0, row), (w, row)], fill=(10, 15, 24, a))
        canvas.alpha_composite(vig, (0, h - vig_h))


def _draw_v2_byline_pill(
    canvas: Image.Image,
    text: str,
    center_y: int,
    accent_rgb: tuple[int, int, int],
) -> None:
    w, h = canvas.size
    f_pill = _v2_font("semibold", 22)
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    clean = _strip_markup(text) or "Impact Story Desk"
    tw = dummy.textlength(clean, font=f_pill)
    dot_r = 7
    pad_x, pad_y = 20, 10
    pill_w = min(w - 96, int(pad_x * 2 + dot_r * 2 + 12 + tw))
    pill_h = int(22 + pad_y * 2)
    x0 = (w - pill_w) // 2
    y0 = center_y - pill_h // 2

    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((x0, y0 + 4, x0 + pill_w, y0 + pill_h + 4), radius=pill_h // 2, fill=(15, 23, 42, 34))
    shadow = shadow.filter(ImageFilter.GaussianBlur(6))
    canvas.alpha_composite(shadow)

    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle(
        (x0, y0, x0 + pill_w, y0 + pill_h),
        radius=pill_h // 2,
        fill=(255, 255, 255, 245),
        outline=(226, 232, 240, 255),
        width=2,
    )
    dot_cx = x0 + pad_x + dot_r
    dot_cy = y0 + pill_h // 2
    d.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), fill=(*accent_rgb, 255))
    d.text((dot_cx + dot_r + 12, y0 + pad_y - 3), clean, font=f_pill, fill=(*V2_INK_DARK, 255))


def _draw_v2_segment_banner(canvas: Image.Image, label: str, bg_rgb: tuple[int, int, int]) -> None:
    """Chunky bottom-left Anton uppercase Segment Banner clear of Instagram UI controls."""
    w, h = canvas.size
    size = 84
    max_banner_w = 860
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    while size > 52:
        f_seg = _v2_font("segment", size)
        bbox = dummy.textbbox((0, 0), label, font=f_seg)
        if (bbox[2] - bbox[0]) + 60 <= max_banner_w:
            break
        size -= 4
    f_seg = _v2_font("segment", size)
    bbox = dummy.textbbox((0, 0), label, font=f_seg)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

    pad_x, pad_y = 30, 18
    x0, y0 = 48, 1136
    banner_w, banner_h = tw + pad_x * 2, th + pad_y * 2

    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((x0, y0 + 6, x0 + banner_w, y0 + banner_h + 6), radius=20, fill=(0, 0, 0, 95))
    shadow = shadow.filter(ImageFilter.GaussianBlur(10))
    canvas.alpha_composite(shadow)

    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((x0, y0, x0 + banner_w, y0 + banner_h), radius=20, fill=(*bg_rgb, 250))
    d.text((x0 + pad_x - bbox[0], y0 + pad_y - bbox[1]), label, font=f_seg, fill=(255, 255, 255, 255))


def _draw_v2_source_pill(canvas: Image.Image, text: str, y_center: int = 1298) -> None:
    clean = _strip_markup(text)
    if not clean:
        return
    w = canvas.size[0]
    f_src = _v2_font("body", 19)
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tw = dummy.textlength(clean, font=f_src)
    pad_x, pad_y = 18, 7
    pw = min(w - 80, int(tw + pad_x * 2))
    ph = int(20 + pad_y * 2)
    x0 = (w - pw) // 2
    y0 = y_center - ph // 2
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((x0, y0, x0 + pw, y0 + ph), radius=ph // 2, fill=(15, 23, 42, 195))
    d.text((x0 + pad_x, y0 + pad_y - 2), clean, font=f_src, fill=(236, 242, 248, 255))


def _draw_v2_inner_ticker(
    canvas: Image.Image,
    segment_label: str,
    segment_bg: tuple[int, int, int],
    short_title: str,
) -> None:
    """Cohesive bottom-center mini segment pill + dark story title pill on carousel inner slides."""
    w = canvas.size[0]
    d = ImageDraw.Draw(canvas)

    f_tag = _v2_font("heading", 20)
    tb = d.textbbox((0, 0), segment_label, font=f_tag)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    tx0 = (w - (tw + 30)) // 2
    ty0 = 1196
    d.rounded_rectangle((tx0, ty0, tx0 + tw + 30, ty0 + th + 14), radius=10, fill=(*segment_bg, 240))
    d.text((tx0 + 15 - tb[0], ty0 + 7 - tb[1]), segment_label, font=f_tag, fill=(255, 255, 255, 255))

    clean_title = _strip_markup(short_title)
    if len(clean_title) > 58:
        clean_title = clean_title[:55].rsplit(" ", 1)[0] + "…"
    if clean_title:
        f_title = _v2_font("semibold", 22)
        ttb = d.textbbox((0, 0), clean_title, font=f_title)
        stw, sth = ttb[2] - ttb[0], ttb[3] - ttb[1]
        px0 = (w - (stw + 40)) // 2
        py0 = ty0 + th + 24
        d.rounded_rectangle((px0, py0, px0 + stw + 40, py0 + sth + 18), radius=22, fill=(17, 24, 39, 240))
        d.text((px0 + 20 - ttb[0], py0 + 9 - ttb[1]), clean_title, font=f_title, fill=(255, 255, 255, 255))


def render_editorial_v2_cover(
    *,
    photo_path: str | Path,
    headline: str,
    byline: str,
    segment_key: str,
    source_credit: str,
    out_path: str | Path,
    crop_centering: tuple[float, float] = (0.5, 0.35),
) -> Path:
    """Render Editorial Style v2 1080x1350 Single Post or Carousel Slide 1 Cover."""
    from automation.impact_story_rules import get_segment_spec, hex_to_rgb

    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)

    canvas = Image.new("RGBA", (POST_W, POST_H), (*V2_BG_SLATE, 255))

    clean_hl = _strip_markup(headline)
    f_head = _v2_font("heading", 60)
    lines = _v2_wrap_balanced_lines(clean_hl, f_head, max_w=924)
    if len(lines) > 3:
        f_head = _v2_font("heading", 52)
        lines = _v2_wrap_balanced_lines(clean_hl, f_head, max_w=940)[:3]

    logo = build_upgraded_logo_lockup(scale=1.08)
    logo_y = 54
    head_y = logo_y + logo.height + 24
    line_step = int(f_head.size * 1.18)
    head_bottom = head_y + len(lines) * line_step
    byline_cy = head_bottom + 34

    photo_top_y = byline_cy - 10
    fade_end_y = photo_top_y + 185

    _paste_v2_blended_photo(
        canvas,
        photo_path=photo_path,
        photo_top_y=photo_top_y,
        fade_end_y=fade_end_y,
        crop_centering=crop_centering,
        bottom_vignette_alpha=170,
    )
    _draw_v2_halftone_corner(canvas, corner="top_left", radius_px=330)
    canvas.alpha_composite(logo, ((POST_W - logo.width) // 2, logo_y))

    d = ImageDraw.Draw(canvas)
    for i, ln in enumerate(lines):
        lw = d.textlength(ln, font=f_head)
        d.text(((POST_W - lw) / 2, head_y + i * line_step), ln, font=f_head, fill=(*V2_INK_DARK, 255))

    _draw_v2_byline_pill(canvas, byline or "Impact Story Desk", center_y=byline_cy, accent_rgb=seg_bg)
    _draw_v2_segment_banner(canvas, seg.badge, seg_bg)
    _draw_v2_source_pill(canvas, source_credit, y_center=1298)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_editorial_v2_photo_slide(
    *,
    paragraphs: Sequence[str],
    photo_path: str | Path,
    segment_key: str,
    short_title: str,
    out_path: str | Path,
    crop_centering: tuple[float, float] = (0.5, 0.35),
) -> Path:
    """Minimalistic Editorial Style v2 inner carousel slide: crisp copy fading into real photo."""
    from automation.impact_story_rules import get_segment_spec, hex_to_rgb

    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)

    canvas = Image.new("RGBA", (POST_W, POST_H), (*V2_BG_SLATE, 255))
    f_body = _v2_font("heading", 37)
    max_w = 904
    clean_paras = [_strip_markup(p) for p in paragraphs if _strip_markup(p)][:2]
    wrapped_blocks = [_v2_wrap_lines(p, f_body, max_w) for p in clean_paras]
    line_step = 50
    para_gap = 36

    text_y = 104
    cur_y = text_y
    for block in wrapped_blocks:
        cur_y += len(block) * line_step + para_gap
    text_bottom = cur_y - para_gap

    photo_top_y = max(430, min(580, text_bottom + 14))
    fade_end_y = photo_top_y + 145

    _paste_v2_blended_photo(
        canvas,
        photo_path=photo_path,
        photo_top_y=photo_top_y,
        fade_end_y=fade_end_y,
        crop_centering=crop_centering,
        bottom_vignette_alpha=175,
    )

    d = ImageDraw.Draw(canvas)
    y = text_y
    for block in wrapped_blocks:
        for ln in block:
            d.text((82, y), ln, font=f_body, fill=(*V2_INK_DARK, 255))
            y += line_step
        y += para_gap

    _draw_v2_inner_ticker(canvas, seg.badge, seg_bg, short_title)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_editorial_v2_divider_slide(
    *,
    points: Sequence[str],
    segment_key: str,
    short_title: str,
    out_path: str | Path,
) -> Path:
    """Minimalistic Editorial Style v2 structured breakdown slide with thin hairline dividers."""
    from automation.impact_story_rules import get_segment_spec, hex_to_rgb

    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)

    canvas = Image.new("RGBA", (POST_W, POST_H), (*V2_BG_SLATE, 255))
    _draw_v2_halftone_corner(canvas, corner="bottom_right", radius_px=360)

    clean_pts = [_strip_markup(p) for p in points if _strip_markup(p)][:4]
    f_body = _v2_font("heading", 34)
    max_w = 900
    line_step = 48
    blocks = [_v2_wrap_lines(p, f_body, max_w) for p in clean_pts]
    divider_pad = 38
    total_h = sum(len(b) * line_step for b in blocks) + max(0, len(blocks) - 1) * (divider_pad * 2)
    available_top, available_bottom = 96, 1140
    y = available_top + max(0, (available_bottom - available_top - total_h) // 2)

    d = ImageDraw.Draw(canvas)
    for idx, block in enumerate(blocks):
        for ln in block:
            d.text((90, y), ln, font=f_body, fill=(*V2_INK_DARK, 255))
            y += line_step
        if idx < len(blocks) - 1:
            div_y = y + divider_pad
            d.line([(90, div_y), (POST_W - 90, div_y)], fill=(*V2_HAIRLINE, 255), width=2)
            y += divider_pad * 2

    _draw_v2_inner_ticker(canvas, seg.badge, seg_bg, short_title)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_editorial_v2_cta_slide(
    *,
    segment_key: str,
    headline: str,
    subline: str,
    cta_text: str,
    source_line: str,
    out_path: str | Path,
) -> Path:
    """Minimalistic Editorial Style v2 closing CTA slide with upgraded prominent logo lockup."""
    from automation.impact_story_rules import get_segment_spec, hex_to_rgb

    seg = get_segment_spec(segment_key)
    seg_bg = hex_to_rgb(seg.badge_color)

    canvas = Image.new("RGBA", (POST_W, POST_H), (*V2_BG_SLATE, 255))
    _draw_v2_halftone_corner(canvas, corner="top_left", radius_px=320)
    _draw_v2_halftone_corner(canvas, corner="bottom_right", radius_px=340)

    logo = build_upgraded_logo_lockup(scale=1.35)
    canvas.alpha_composite(logo, ((POST_W - logo.width) // 2, 160))

    d = ImageDraw.Draw(canvas)
    d.line([(360, 290), (POST_W - 360, 290)], fill=(*V2_HAIRLINE, 255), width=2)

    f_seg = _v2_font("segment", 40)
    sb = d.textbbox((0, 0), seg.badge, font=f_seg)
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    sx0 = (POST_W - (sw + 44)) // 2
    sy0 = 345
    d.rounded_rectangle((sx0, sy0, sx0 + sw + 44, sy0 + sh + 24), radius=14, fill=(*seg_bg, 255))
    d.text((sx0 + 22 - sb[0], sy0 + 12 - sb[1]), seg.badge, font=f_seg, fill=(255, 255, 255, 255))

    f_head = _v2_font("heading", 52)
    h_lines = _v2_wrap_balanced_lines(headline, f_head, max_w=880)[:3]
    hy = 468
    for ln in h_lines:
        lw = d.textlength(ln, font=f_head)
        d.text(((POST_W - lw) / 2, hy), ln, font=f_head, fill=(*V2_INK_DARK, 255))
        hy += 66

    f_sub = _v2_font("body", 30)
    s_lines = _v2_wrap_lines(subline, f_sub, max_w=820)[:3]
    sy = hy + 26
    for ln in s_lines:
        lw = d.textlength(ln, font=f_sub)
        d.text(((POST_W - lw) / 2, sy), ln, font=f_sub, fill=(*V2_INK_MUTED, 255))
        sy += 44

    clean_cta = _strip_markup(cta_text or "Save & Share This Story")
    f_cta = _v2_font("heading", 28)
    cb = d.textbbox((0, 0), clean_cta, font=f_cta)
    cw, ch = cb[2] - cb[0], cb[3] - cb[1]
    cx0 = (POST_W - (cw + 64)) // 2
    cy0 = sy + 52
    d.rounded_rectangle((cx0, cy0, cx0 + cw + 64, cy0 + ch + 38), radius=34, fill=(*seg_bg, 255))
    d.text((cx0 + 32 - cb[0], cy0 + 19 - cb[1]), clean_cta, font=f_cta, fill=(255, 255, 255, 255))

    f_foot = _v2_font("semibold", 23)
    src_part = f"   ·   {_strip_markup(source_line)}" if _strip_markup(source_line) else ""
    foot_txt = f"Follow {HANDLE}{src_part}"
    fw = d.textlength(foot_txt, font=f_foot)
    d.text(((POST_W - fw) / 2, 1215), foot_txt, font=f_foot, fill=(*V2_INK_MUTED, 255))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_photo_post(
    photo_path: str | Path,
    headline: str,
    body: str,
    source_line: str,
    style: SeriesStyle,
    out_path: str | Path,
    tag: str | None = None,
    focus_x: float = 0.5,
    focus_y: float = 0.35,
    photo_credit: str = "",
    segment_key: str | None = None,
    byline: str = "",
) -> Path:
    """Render a 1080x1350 Editorial Style v2 single photo post."""
    from automation.impact_story_rules import infer_segment_key

    _ = body  # kept for backward-compatible signature; headline + location/source carry visual punch
    seg_key = segment_key or infer_segment_key(tag, getattr(style, "name", ""), headline)
    attr = _format_attribution(photo_credit, source_line).replace(" | ", "  ·  ")
    byline_text = f"{_strip_markup(byline)}  ·  Impact Story Desk" if _strip_markup(byline) else "Impact Story Desk"
    return render_editorial_v2_cover(
        photo_path=photo_path,
        headline=headline,
        byline=byline_text,
        segment_key=seg_key,
        source_credit=attr,
        out_path=out_path,
        crop_centering=(focus_x, focus_y),
    )


def render_carousel_deck(
    cover_photo_path: str | Path,
    cover_headline: str,
    cover_body: str,
    slides: list[dict[str, str | Path | None]],
    style: SeriesStyle,
    out_dir: str | Path,
    tag: str | None = None,
    cta_headline: str = "Aap is pehal ke baare mein kya sochte hain?",
    focus_x: float = 0.5,
    focus_y: float = 0.35,
    include_cta_slide: bool = True,
    cover_photo_credit: str = "",
    cover_source_line: str = "",
    segment_key: str | None = None,
    byline: str = "",
) -> list[Path]:
    """Render a 1080x1350 Editorial Style v2 Carousel (Cover + Minimalist Inner Slides + CTA)."""
    from automation.impact_story_rules import infer_segment_key

    _ = cover_body
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    seg_key = segment_key or infer_segment_key(tag, getattr(style, "name", ""), cover_headline)
    total_slides = len(slides) + (2 if include_cta_slide else 1)
    rendered_paths: list[Path] = []
    short_title = _strip_markup(cover_headline)
    attr = _format_attribution(cover_photo_credit, cover_source_line).replace(" | ", "  ·  ")
    byline_text = f"{_strip_markup(byline)}  ·  Impact Story Desk" if _strip_markup(byline) else "Impact Story Desk"

    # --- SLIDE 1: Full-Bleed Editorial Style v2 Cover ---
    p1 = out_root / "p1_s1.png"
    render_editorial_v2_cover(
        photo_path=cover_photo_path,
        headline=cover_headline,
        byline=byline_text,
        segment_key=seg_key,
        source_credit=attr,
        out_path=p1,
        crop_centering=(focus_x, focus_y),
    )
    rendered_paths.append(p1)

    # --- SLIDES 2..N: Minimalistic Photo-Fade & Hairline-Divider Slides ---
    for idx, sl in enumerate(slides, start=2):
        ps = out_root / f"p1_s{idx}.png"
        pts = sl.get("points")
        if isinstance(pts, (list, tuple)) and pts:
            render_editorial_v2_divider_slide(
                points=[str(x) for x in pts],
                segment_key=seg_key,
                short_title=short_title,
                out_path=ps,
            )
            rendered_paths.append(ps)
            continue

        sl_photo = sl.get("photo_path")
        has_distinct_photo = bool(sl_photo and Path(str(sl_photo)).exists())
        hl_txt = _strip_markup(str(sl.get("headline") or ""))
        body_txt = _strip_markup(str(sl.get("body") or ""))
        paras = [p for p in (hl_txt, body_txt) if p]

        # Make the last inner slide a minimalist hairline-divider breakdown when no distinct photo exists
        if (not has_distinct_photo) and idx == len(slides) + 1 and len(paras) >= 2:
            render_editorial_v2_divider_slide(
                points=paras,
                segment_key=seg_key,
                short_title=short_title,
                out_path=ps,
            )
        else:
            chosen_photo = Path(str(sl_photo)) if has_distinct_photo else Path(str(cover_photo_path))
            render_editorial_v2_photo_slide(
                paragraphs=paras or [short_title],
                photo_path=chosen_photo,
                segment_key=seg_key,
                short_title=short_title,
                out_path=ps,
                crop_centering=(focus_x, focus_y),
            )
        rendered_paths.append(ps)

    if not include_cta_slide:
        return rendered_paths

    # --- FINAL SLIDE: Minimalistic Closing CTA with Upgraded Logo Lockup ---
    plast = out_root / f"p1_s{total_slides}.png"
    src_foot = f"Source: {_strip_markup(cover_source_line)}" if _strip_markup(cover_source_line) else ""
    render_editorial_v2_cta_slide(
        segment_key=seg_key,
        headline=cta_headline,
        subline="Apne district ya NGO ki aisi hi grassroots story comments mein zaroor batayein.",
        cta_text="Save & Share This Story",
        source_line=src_foot,
        out_path=plast,
    )
    rendered_paths.append(plast)
    return rendered_paths


def render_story_card(
    preview_image_path: str | Path,
    style: SeriesStyle,
    out_path: str | Path,
    pill_label: str = "NEW REEL",
    cta_text: str = "Profile par tap karke poori story dekhein",
) -> Path:
    """Render a 1080x1920 Editorial Style v2 Story card with upgraded prominent logo."""
    _ = style
    canvas = Image.new("RGBA", (STORY_W, STORY_H), (*V2_BG_SLATE, 255))
    _draw_v2_halftone_corner(canvas, corner="top_left", radius_px=340)
    _draw_v2_halftone_corner(canvas, corner="bottom_right", radius_px=340)

    # Prominent upgraded THE IMPACT STORY lockup at top
    logo = build_upgraded_logo_lockup(scale=1.18)
    canvas.alpha_composite(logo, ((STORY_W - logo.width) // 2, 165))

    draw = ImageDraw.Draw(canvas)
    # Bold Anton pill label
    lf = _v2_font("segment", 38)
    label = _strip_markup(pill_label).upper()
    lb = draw.textbbox((0, 0), label, font=lf)
    lw, lh = lb[2] - lb[0], lb[3] - lb[1]
    px0 = (STORY_W - (lw + 44)) // 2
    py0 = 285
    draw.rounded_rectangle((px0, py0, px0 + lw + 44, py0 + lh + 22), radius=14, fill=(*V2_BRAND_TEAL, 255))
    draw.text((px0 + 22 - lb[0], py0 + 11 - lb[1]), label, font=lf, fill=(255, 255, 255, 255))

    # Crisp preview frame
    preview = Image.open(preview_image_path).convert("RGB")
    pw, ph = preview.size
    max_card_w, max_card_h = 740, 1120
    scale = min(max_card_w / pw, max_card_h / ph)
    cw, ch = int(round(pw * scale)), int(round(ph * scale))
    card = preview.resize((cw, ch), Image.Resampling.LANCZOS).convert("RGBA")

    card_x = (STORY_W - cw) // 2
    card_y = 375
    draw.rounded_rectangle(
        (card_x - 4, card_y - 4, card_x + cw + 4, card_y + ch + 4),
        radius=20,
        outline=(*V2_HAIRLINE, 255),
        width=4,
    )
    canvas.alpha_composite(card, (card_x, card_y))

    # Bottom Hinglish CTA + handle in Plus Jakarta Sans Bold
    cf = _v2_font("heading", 36)
    clines = _v2_wrap_balanced_lines(cta_text, cf, max_w=STORY_W - 140)[:2]
    cur_y = card_y + ch + 52
    for ln in clines:
        w_px = draw.textlength(ln, font=cf)
        draw.text(((STORY_W - w_px) / 2, cur_y), ln, font=cf, fill=(*V2_INK_DARK, 255))
        cur_y += 48

    hf = _v2_font("semibold", 26)
    hw = draw.textlength(HANDLE, font=hf)
    draw.text(((STORY_W - hw) / 2, cur_y + 22), HANDLE, font=hf, fill=(*V2_INK_MUTED, 255))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_interactive_story(
    *,
    tag: str,
    headline: str,
    subtext: str,
    options: list[str],
    cta_text: str,
    style: SeriesStyle,
    out_path: str | Path,
    story_kind: str = "poll",
    photo_path: str | Path | None = None,
) -> Path:
    """Render a 1080x1920 Editorial Style v2 afternoon interactive Story with prominent logo."""
    _ = style, photo_path
    canvas = Image.new("RGBA", (STORY_W, STORY_H), (*V2_BG_SLATE, 255))
    _draw_v2_halftone_corner(canvas, corner="top_left", radius_px=340)
    _draw_v2_halftone_corner(canvas, corner="bottom_right", radius_px=360)

    logo = build_upgraded_logo_lockup(scale=1.18)
    canvas.alpha_composite(logo, ((STORY_W - logo.width) // 2, 165))

    draw = ImageDraw.Draw(canvas)
    inner_x = 84
    inner_w = STORY_W - 2 * inner_x

    # Segment/tag pill
    tf = _v2_font("segment", 34)
    tag_text = _strip_markup(tag or "COMMUNITY").upper()
    tb = draw.textbbox((0, 0), tag_text, font=tf)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    draw.rounded_rectangle((inner_x, 305, inner_x + tw + 36, 305 + th + 20), radius=12, fill=(*V2_BRAND_TEAL, 255))
    draw.text((inner_x + 18 - tb[0], 305 + 10 - tb[1]), tag_text, font=tf, fill=(255, 255, 255, 255))

    # Bold Plus Jakarta Sans headline
    hl_font = _v2_font("heading", 56)
    hl_lines = _v2_wrap_lines(headline, hl_font, inner_w)[:4]
    cur_y = 398
    for ln in hl_lines:
        draw.text((inner_x, cur_y), ln, font=hl_font, fill=(*V2_INK_DARK, 255))
        cur_y += 68

    cur_y += 18
    if _strip_markup(subtext):
        sf = _v2_font("body", 31)
        for ln in _v2_wrap_lines(subtext, sf, inner_w)[:3]:
            draw.text((inner_x, cur_y), ln, font=sf, fill=(*V2_INK_MUTED, 255))
            cur_y += 44
        cur_y += 30
    else:
        cur_y += 22

    clean_opts = [_strip_markup(str(o)) for o in (options or []) if _strip_markup(str(o))][:4]
    if story_kind == "question" and not clean_opts:
        clean_opts = ["Reply karke apni story ya naam batayein"]

    kind_prefixes = {
        "poll": ["A", "B", "C", "D"],
        "this_or_that": ["1", "2", "3", "4"],
        "quiz": ["A", "B", "C", "D"],
        "tip": ["01", "02", "03", "04"],
        "recap": ["01", "02", "03", "04"],
        "question": ["?"],
    }
    prefixes = kind_prefixes.get(story_kind, ["•", "•", "•", "•"])

    of = _v2_font("semibold", 30)
    bf = _v2_font("heading", 26)
    for idx, opt in enumerate(clean_opts):
        if cur_y > 1460:
            break
        badge = prefixes[idx] if idx < len(prefixes) else str(idx + 1)
        olines = _v2_wrap_lines(opt, of, inner_w - 140)[:2]
        box_h = max(106, len(olines) * 40 + 46)
        draw.rounded_rectangle(
            (inner_x, cur_y, inner_x + inner_w, cur_y + box_h),
            radius=22,
            fill=(255, 255, 255, 245),
            outline=(*V2_HAIRLINE, 255),
            width=2,
        )
        bw, bh = 58, 58
        bx = inner_x + 24
        by = cur_y + (box_h - bh) // 2
        draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=14, fill=(*V2_BRAND_TEAL, 255))
        bb = draw.textbbox((0, 0), badge, font=bf)
        btw = draw.textlength(badge, font=bf)
        draw.text((bx + (bw - btw) / 2, by + (bh - (bb[3] - bb[1])) / 2 - bb[1]), badge, font=bf, fill=(255, 255, 255, 255))

        tx = bx + bw + 26
        total_th = len(olines) * 40
        ty = cur_y + max(16, (box_h - total_th) // 2)
        for ln in olines:
            draw.text((tx, ty), ln, font=of, fill=(*V2_INK_DARK, 255))
            ty += 40
        cur_y += box_h + 24

    if _strip_markup(cta_text):
        cf = _v2_font("semibold", 28)
        draw.text((inner_x, 1580), _strip_markup(cta_text), font=cf, fill=(*V2_INK_MUTED, 255))

    hf = _v2_font("semibold", 26)
    draw.text((inner_x, 1640), HANDLE, font=hf, fill=(*V2_BRAND_TEAL, 255))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


# =============================================================================
# @theimpactstory Locked Editorial Carousel & Segment System (4:5 · 1080x1350)
# =============================================================================

def _load_editorial_font(role: str, size: int) -> ImageFont.FreeTypeFont:
    """Load Plus Jakarta Sans (700) for headings/badges and Inter (400/600) for body/UI."""
    candidates = {
        "heading": ["PlusJakartaSans-Bold.ttf", "Poppins-Bold.ttf"],
        "badge": ["PlusJakartaSans-Bold.ttf", "Poppins-Bold.ttf"],
        "body": ["Inter-Regular.ttf", "Poppins-Regular.ttf"],
        "semibold": ["Inter-SemiBold.ttf", "Poppins-Medium.ttf"],
    }.get(role, ["Inter-Regular.ttf", "Poppins-Regular.ttf"])
    for fname in candidates:
        p = FONTS_DIR / fname
        if p.is_file():
            return ImageFont.truetype(str(p), size)
    return load_font("Regular", size)


def _measure_tracked_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    tracking_em: float = 0.08,
) -> float:
    if not text:
        return 0.0
    extra = font.size * tracking_em
    total = 0.0
    for idx, ch in enumerate(text):
        total += draw.textlength(ch, font=font)
        if idx < len(text) - 1:
            total += extra
    return total


def _draw_tracked_text(
    draw: ImageDraw.ImageDraw,
    pos: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
    tracking_em: float = 0.08,
) -> float:
    x, y = pos
    extra = font.size * tracking_em
    cur_x = x
    for idx, ch in enumerate(text):
        draw.text((cur_x, y), ch, font=font, fill=fill)
        cur_x += draw.textlength(ch, font=font)
        if idx < len(text) - 1:
            cur_x += extra
    return cur_x


def _fit_editorial_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    role: str,
    max_size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
    line_height_mult: float,
    max_height: float | None = None,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    clean = _strip_markup(text)
    if not clean:
        return _load_editorial_font(role, min_size), []
    size = max_size
    while size >= min_size:
        f = _load_editorial_font(role, size)
        lines = wrap_plain(draw, clean, f, max_width)
        total_h = len(lines) * size * line_height_mult
        fits_width = all(draw.textlength(ln, font=f) <= max_width for ln in lines)
        if fits_width and len(lines) <= max_lines and (max_height is None or total_h <= max_height):
            return f, lines
        size -= 2
    f = _load_editorial_font(role, min_size)
    lines = wrap_plain(draw, clean, f, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textlength(last + "…", font=f) > max_width:
            parts = last.rsplit(" ", 1)
            last = last[:-1] if len(parts) == 1 else parts[0]
        lines[-1] = (last.rstrip(" ,;:-") + "…") if last else "…"
    return f, lines


def _paste_brand_mark_left(
    canvas: Image.Image,
    *,
    left_x: int,
    top_y: int,
    target_h: int = 34,
) -> tuple[int, int, int, int] | None:
    lp = logo_path("color")
    if not lp.is_file():
        return None
    logo = Image.open(lp).convert("RGBA")
    bbox = logo.getbbox()
    if bbox:
        logo = logo.crop(bbox)
    lw, lh = logo.size
    if lw <= 0 or lh <= 0:
        return None
    scale = target_h / lh
    nw, nh = max(1, int(round(lw * scale))), max(1, int(round(lh * scale)))
    resized = logo.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas.paste(resized, (left_x, top_y), resized)
    return (left_x, top_y, nw, nh)


def _rounded_image(img: Image.Image, width: int, height: int, radius: int) -> Image.Image:
    cropped = cover_crop(img, width, height, focus_x=0.5, focus_y=0.45).convert("RGBA")
    mask = Image.new("L", (width, height), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(cropped, (0, 0), mask)
    return out


def _draw_segment_badge(
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    label: str,
    bg_rgb: tuple[int, int, int],
    text_rgb: tuple[int, int, int],
    font_size: int = 24,
    pad_x: int = 22,
    pad_y: int = 12,
    radius: int = 14,
) -> tuple[int, int, int, int]:
    """Draw uppercase Plus Jakarta Sans 700 segment badge with 0.08em letter-spacing."""
    bf = _load_editorial_font("badge", font_size)
    upper = label.strip().upper()
    tw = _measure_tracked_text(draw, upper, bf, tracking_em=0.08)
    bb = draw.textbbox((0, 0), upper, font=bf)
    th = bb[3] - bb[1]
    bw = int(round(tw + pad_x * 2))
    bh = int(round(th + pad_y * 2))
    draw.rounded_rectangle((x, y, x + bw, y + bh), radius=radius, fill=bg_rgb)
    tx = x + pad_x
    ty = y + (bh - th) / 2 - bb[1]
    _draw_tracked_text(draw, (tx, ty), upper, bf, text_rgb, tracking_em=0.08)
    return (x, y, bw, bh)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    text: str,
    bg_rgb: tuple[int, int, int],
    border_rgb: tuple[int, int, int],
    text_rgb: tuple[int, int, int],
    font_role: str = "semibold",
    font_size: int = 22,
    pad_x: int = 20,
    pad_y: int = 10,
) -> tuple[int, int, int, int]:
    f = _load_editorial_font(font_role, font_size)
    tw = draw.textlength(text, font=f)
    bb = draw.textbbox((0, 0), text, font=f)
    th = bb[3] - bb[1]
    pw = int(round(tw + pad_x * 2))
    ph = int(round(th + pad_y * 2))
    draw.rounded_rectangle((x, y, x + pw, y + ph), radius=ph // 2, fill=bg_rgb, outline=border_rgb, width=2)
    draw.text((x + pad_x, y + (ph - th) / 2 - bb[1]), text, font=f, fill=text_rgb)
    return (x, y, pw, ph)


def _draw_default_editorial_hero(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    primary_rgb: tuple[int, int, int],
    ink_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    divider_rgb: tuple[int, int, int],
) -> None:
    """Clean, high-contrast vector composite hero card when no raster hero image is supplied."""
    draw.rounded_rectangle((x, y, x + w, y + h), radius=radius, fill=(255, 255, 255), outline=divider_rgb, width=2)
    # Soft geometric accent panels inside the hero card (pure geometric shapes, zero text artifacts)
    pad = 36
    ix, iy = x + pad, y + pad
    iw, ih = w - pad * 2, h - pad * 2
    draw.rounded_rectangle((ix, iy, ix + iw, iy + ih), radius=20, fill=(244, 247, 252))

    # Minimalist illustrated motif: two phone/terminal cards exchanging offline pulse arcs
    card_w, card_h = 220, 300
    cy = iy + (ih - card_h) // 2
    left_cx = ix + 78
    right_cx = ix + iw - 78 - card_w

    # Left device (customer phone)
    draw.rounded_rectangle((left_cx, cy, left_cx + card_w, cy + card_h), radius=28, fill=ink_rgb)
    draw.rounded_rectangle((left_cx + 16, cy + 28, left_cx + card_w - 16, cy + card_h - 28), radius=18, fill=(255, 255, 255))
    draw.rounded_rectangle((left_cx + 38, cy + 68, left_cx + card_w - 38, cy + 126), radius=12, fill=primary_rgb)
    draw.rounded_rectangle((left_cx + 38, cy + 150, left_cx + card_w - 64, cy + 170), radius=8, fill=divider_rgb)
    draw.rounded_rectangle((left_cx + 38, cy + 186, left_cx + card_w - 92, cy + 206), radius=8, fill=divider_rgb)
    draw.ellipse((left_cx + 38, cy + 224, left_cx + 76, cy + 262), fill=accent_rgb)

    # Center offline wave rings
    mid_x = ix + iw // 2
    mid_y = iy + ih // 2
    for r, col in ((96, divider_rgb), (66, primary_rgb), (36, accent_rgb)):
        draw.ellipse((mid_x - r, mid_y - r, mid_x + r, mid_y + r), outline=col, width=5)
    draw.ellipse((mid_x - 14, mid_y - 14, mid_x + 14, mid_y + 14), fill=primary_rgb)

    # Right device (kirana merchant terminal)
    draw.rounded_rectangle((right_cx, cy, right_cx + card_w, cy + card_h), radius=28, fill=primary_rgb)
    draw.rounded_rectangle((right_cx + 16, cy + 28, right_cx + card_w - 16, cy + card_h - 28), radius=18, fill=(255, 255, 255))
    # Stylized geometric QR grid (crisp squares, zero garbled text)
    q_size = 24
    qx0, qy0 = right_cx + 46, cy + 62
    pattern = [
        (0, 0), (1, 0), (2, 0), (4, 0),
        (0, 1), (2, 1), (3, 1), (4, 1),
        (0, 2), (1, 2), (2, 2), (4, 2),
        (1, 3), (3, 3), (4, 3),
        (0, 4), (2, 4), (3, 4),
    ]
    for gx, gy in pattern:
        px0 = qx0 + gx * (q_size + 4)
        py0 = qy0 + gy * (q_size + 4)
        draw.rounded_rectangle((px0, py0, px0 + q_size, py0 + q_size), radius=4, fill=ink_rgb)
    draw.rounded_rectangle((right_cx + 46, cy + 224, right_cx + card_w - 46, cy + 252), radius=10, fill=accent_rgb)


def render_editorial_carousel(
    *,
    segment: str,
    cover_headline: str,
    byline: str,
    inner_slides: list[dict[str, object]],
    out_dir: str | Path,
    cover_visual_path: str | Path | None = None,
    ai_assisted: bool = False,
    closing_subtext: str = "Follow @theimpactstory for verified Indian explainers and community impact.",
    brand: str = "@theimpactstory",
    caller_context: str = "pipeline",
    filename_prefix: str = "slide",
) -> dict[str, object]:
    """Render a locked 4:5 (1080x1350) @theimpactstory Editorial Carousel & Segment System deck.

    Strictly enforces:
    - Soft Slate Canvas #EEF2F8, 72px safe padding, 28px corner radius
    - UI clear zones: top >= 64px, bottom >= 120px, right >= 64px
    - Plus Jakarta Sans 700 headings (~62px cover, lh 1.15, max 4 lines)
    - Inter 400 body (~32px, lh 1.4, max 35 words per paragraph block)
    - Segment Badge: Plus Jakarta Sans 700 uppercase 24px (0.08em tracking)
    - Strictly alternating inner templates: context_hook, stat_callout, two_column_comparison, timeline_marker
    - Segment-specific closing CTA on final slide
    - Brand isolation (@theimpactstory only; rejects @culturegatha)
    """
    from automation.impact_story_rules import (
        AI_ASSISTED_PILL_TEXT,
        CANVAS_HEIGHT,
        CANVAS_WIDTH,
        CORNER_RADIUS,
        COVER_MAX_LINES,
        PALETTE,
        SAFE_PADDING,
        UI_CLEAR_BOTTOM,
        UI_CLEAR_TOP,
        count_words,
        hex_to_rgb,
        validate_carousel_spec,
    )

    seg, spec_issues = validate_carousel_spec(
        segment=segment,
        cover_headline=cover_headline,
        byline=byline,
        inner_slides=inner_slides,  # type: ignore[arg-type]
        ai_assisted=ai_assisted,
        brand=brand,
        caller_context=caller_context,
    )
    if spec_issues:
        raise ValueError("Editorial carousel spec failed validation: " + " | ".join(spec_issues))

    bg_rgb = hex_to_rgb(PALETTE["background"])         # #EEF2F8
    primary_rgb = hex_to_rgb(PALETTE["primary"])       # #3B28CC
    ink_rgb = hex_to_rgb(PALETTE["secondary_ink"])     # #14171F
    accent_rgb = hex_to_rgb(PALETTE["accent"])         # #E06D1B
    divider_rgb = hex_to_rgb(PALETTE["hairline_divider"])  # #D0D7E6
    badge_txt_rgb = hex_to_rgb(PALETTE["badge_text"])  # #FFFFFF
    badge_bg_rgb = hex_to_rgb(seg.badge_color)
    card_rgb = hex_to_rgb(PALETTE["card_surface"])     # #FFFFFF
    muted_rgb = hex_to_rgb(PALETTE["muted_ink"])       # #4A5264

    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    pad = SAFE_PADDING  # 72px (satisfies left=72, right=72>=64, top=72>=64)
    content_w = CANVAS_WIDTH - 2 * pad  # 936px
    bottom_limit = CANVAS_HEIGHT - UI_CLEAR_BOTTOM  # 1230px (strict bottom UI clear zone 120px)
    total_slides = len(inner_slides) + 2

    rendered_paths: list[Path] = []
    expected_texts: list[str] = []
    slide_max_words: list[int] = []

    def _new_slide() -> tuple[Image.Image, ImageDraw.ImageDraw]:
        img = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), bg_rgb)
        return img, ImageDraw.Draw(img)

    def _draw_inner_header(
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        slide_num: int,
    ) -> int:
        # Compact segment badge top-left + slide counter top-right, strictly at y >= 72
        top_y = max(pad, UI_CLEAR_TOP + 8)
        _, _, _, bh = _draw_segment_badge(
            draw,
            x=pad,
            y=top_y,
            label=seg.badge,
            bg_rgb=badge_bg_rgb,
            text_rgb=badge_txt_rgb,
            font_size=24,
            pad_x=20,
            pad_y=10,
            radius=14,
        )
        counter = f"{slide_num:02d} / {total_slides:02d}"
        cf = _load_editorial_font("semibold", 24)
        cw = draw.textlength(counter, font=cf)
        cbb = draw.textbbox((0, 0), counter, font=cf)
        ch = cbb[3] - cbb[1]
        draw.text((CANVAS_WIDTH - pad - cw, top_y + (bh - ch) / 2 - cbb[1]), counter, font=cf, fill=muted_rgb)
        div_y = top_y + bh + 22
        draw.line((pad, div_y, CANVAS_WIDTH - pad, div_y), fill=divider_rgb, width=2)
        return div_y + 28

    def _draw_inner_footer(canvas: Image.Image, draw: ImageDraw.ImageDraw, slide_num: int) -> None:
        # Footer stays strictly above bottom_limit (1230px)
        footer_top = bottom_limit - 54
        draw.line((pad, footer_top, CANVAS_WIDTH - pad, footer_top), fill=divider_rgb, width=2)
        logo_y = footer_top + 16
        _paste_brand_mark_left(canvas, left_x=pad, top_y=logo_y, target_h=30)
        # Subtle slide progress dots on right
        dot_r = 5
        dot_gap = 18
        total_dots_w = total_slides * (dot_r * 2) + (total_slides - 1) * (dot_gap - dot_r * 2)
        start_x = CANVAS_WIDTH - pad - total_dots_w
        cy = logo_y + 15
        for i in range(1, total_slides + 1):
            cx = start_x + (i - 1) * dot_gap + dot_r
            fill = badge_bg_rgb if i == slide_num else divider_rgb
            draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=fill)

    # =========================================================================
    # SLIDE 1: COVER
    # =========================================================================
    c1, d1 = _new_slide()
    top_y = max(pad, UI_CLEAR_TOP + 8)
    _paste_brand_mark_left(c1, left_x=pad, top_y=top_y + 4, target_h=34)

    # Small byline pill top-right
    byline_clean = _strip_markup(byline)
    bf = _load_editorial_font("semibold", 22)
    byline_w = int(round(d1.textlength(byline_clean, font=bf) + 40))
    _draw_pill(
        d1,
        x=CANVAS_WIDTH - pad - byline_w,
        y=top_y,
        text=byline_clean,
        bg_rgb=card_rgb,
        border_rgb=divider_rgb,
        text_rgb=ink_rgb,
        font_role="semibold",
        font_size=22,
        pad_x=20,
        pad_y=10,
    )

    div1_y = top_y + 62
    d1.line((pad, div1_y, CANVAS_WIDTH - pad, div1_y), fill=divider_rgb, width=2)

    # Bold cover headline (Plus Jakarta Sans 700, ~62px, lh 1.15, max 4 lines)
    hl_font, hl_lines = _fit_editorial_text(
        d1,
        cover_headline,
        role="heading",
        max_size=62,
        min_size=46,
        max_width=content_w,
        max_lines=COVER_MAX_LINES,
        line_height_mult=1.15,
        max_height=310,
    )
    hl_y = div1_y + 26
    after_hl = _draw_plain_lines(d1, hl_lines, hl_font, pad, hl_y, ink_rgb, line_height_mult=1.15)

    # Reserve bottom bar (above bottom_limit=1230): segment badge bottom-left + subtle bottom-center AI pill
    footer_bar_h = 56
    footer_bar_y = bottom_limit - footer_bar_h  # y = 1174..1230 (120px clear bottom)

    # Hero visual container (28px corner radius)
    hero_y = int(after_hl + 28)
    hero_h = max(320, footer_bar_y - hero_y - 28)
    if cover_visual_path and Path(cover_visual_path).is_file():
        hero_img = _rounded_image(Image.open(cover_visual_path), content_w, hero_h, CORNER_RADIUS)
        c1.paste(hero_img, (pad, hero_y), hero_img)
        d1.rounded_rectangle(
            (pad, hero_y, pad + content_w, hero_y + hero_h),
            radius=CORNER_RADIUS,
            outline=divider_rgb,
            width=2,
        )
    else:
        _draw_default_editorial_hero(
            c1,
            d1,
            x=pad,
            y=hero_y,
            w=content_w,
            h=hero_h,
            radius=CORNER_RADIUS,
            primary_rgb=primary_rgb,
            ink_rgb=ink_rgb,
            accent_rgb=accent_rgb,
            divider_rgb=divider_rgb,
        )

    # Bottom-left Segment Badge
    bx, by, bw, bh = _draw_segment_badge(
        d1,
        x=pad,
        y=footer_bar_y,
        label=seg.badge,
        bg_rgb=badge_bg_rgb,
        text_rgb=badge_txt_rgb,
        font_size=24,
        pad_x=22,
        pad_y=12,
        radius=14,
    )

    cover_exp_bits = [byline_clean, cover_headline, seg.badge]
    # Subtle bottom-center "Visuals: AI-Assisted" pill (ONLY when ai_assisted=True)
    if ai_assisted:
        ai_font = _load_editorial_font("body", 20)
        ai_w = int(round(d1.textlength(AI_ASSISTED_PILL_TEXT, font=ai_font) + 32))
        ai_x = max(bx + bw + 18, (CANVAS_WIDTH - ai_w) // 2)
        ai_y = footer_bar_y + max(0, (bh - 38) // 2)
        _draw_pill(
            d1,
            x=ai_x,
            y=ai_y,
            text=AI_ASSISTED_PILL_TEXT,
            bg_rgb=(227, 233, 243),
            border_rgb=divider_rgb,
            text_rgb=muted_rgb,
            font_role="body",
            font_size=20,
            pad_x=16,
            pad_y=8,
        )
        cover_exp_bits.append(AI_ASSISTED_PILL_TEXT)

    # Subtle slide index bottom-right
    c_str = f"01 / {total_slides:02d}"
    cf = _load_editorial_font("semibold", 22)
    cw = d1.textlength(c_str, font=cf)
    cbb = d1.textbbox((0, 0), c_str, font=cf)
    d1.text(
        (CANVAS_WIDTH - pad - cw, footer_bar_y + (bh - (cbb[3] - cbb[1])) / 2 - cbb[1]),
        c_str,
        font=cf,
        fill=muted_rgb,
    )

    p_cover = out_root / f"{filename_prefix}_01_cover.png"
    c1.save(p_cover, format="PNG", optimize=True)
    rendered_paths.append(p_cover)
    expected_texts.append(" ".join(cover_exp_bits))
    slide_max_words.append(count_words(cover_headline))

    # =========================================================================
    # INNER SLIDES (2..N-1): Alternating Editorial Templates
    # =========================================================================
    for idx, sl in enumerate(inner_slides, start=2):
        tmpl = str(sl.get("template") or "").strip().lower()
        cv, dr = _new_slide()
        cur_y = _draw_inner_header(cv, dr, idx)
        exp_parts: list[str] = [seg.badge]
        block_wcs: list[int] = []

        if tmpl == "context_hook":
            kicker = str(sl.get("kicker") or "THE CONTEXT").strip().upper()
            kf = _load_editorial_font("badge", 22)
            _draw_tracked_text(dr, (pad, cur_y), kicker, kf, accent_rgb, tracking_em=0.08)
            exp_parts.append(kicker)
            cur_y += 42

            title = str(sl.get("title") or sl.get("headline") or "").strip()
            tf, tlines = _fit_editorial_text(dr, title, "heading", 50, 38, content_w, 3, 1.18, max_height=195)
            cur_y = int(_draw_plain_lines(dr, tlines, tf, pad, cur_y, ink_rgb, line_height_mult=1.18)) + 26
            exp_parts.append(title)

            dr.line((pad, cur_y, CANVAS_WIDTH - pad, cur_y), fill=divider_rgb, width=2)
            cur_y += 30

            # Primary context card (28px radius)
            body = str(sl.get("body") or "").strip()
            block_wcs.append(count_words(body))
            exp_parts.append(body)
            bf, blines = _fit_editorial_text(dr, body, "body", 32, 26, content_w - 84, 6, 1.4, max_height=310)
            card_h = max(210, int(len(blines) * bf.size * 1.4) + 76)
            dr.rounded_rectangle(
                (pad, cur_y, pad + content_w, cur_y + card_h),
                radius=CORNER_RADIUS,
                fill=card_rgb,
                outline=divider_rgb,
                width=2,
            )
            # Crisp Signal Amber vertical accent bar inside card
            dr.rounded_rectangle((pad + 28, cur_y + 34, pad + 36, cur_y + card_h - 34), radius=4, fill=accent_rgb)
            _draw_plain_lines(dr, blines, bf, pad + 60, cur_y + 36, ink_rgb, line_height_mult=1.4)
            cur_y += card_h + 28

            takeaway = str(sl.get("takeaway") or "").strip()
            if takeaway:
                block_wcs.append(count_words(takeaway))
                exp_parts.append(takeaway)
                dr.line((pad, cur_y, CANVAS_WIDTH - pad, cur_y), fill=divider_rgb, width=2)
                cur_y += 28
                tk_label = str(sl.get("takeaway_label") or "WHY IT MATTERS").strip().upper()
                _draw_tracked_text(dr, (pad, cur_y), tk_label, _load_editorial_font("badge", 20), primary_rgb, 0.08)
                exp_parts.append(tk_label)
                cur_y += 36
                tf2, t2lines = _fit_editorial_text(dr, takeaway, "body", 30, 24, content_w, 4, 1.4, max_height=190)
                _draw_plain_lines(dr, t2lines, tf2, pad, cur_y, muted_rgb, line_height_mult=1.4)

        elif tmpl == "stat_callout":
            kicker = str(sl.get("kicker") or "KEY NUMBERS").strip().upper()
            _draw_tracked_text(dr, (pad, cur_y), kicker, _load_editorial_font("badge", 22), accent_rgb, 0.08)
            exp_parts.append(kicker)
            cur_y += 42

            title = str(sl.get("title") or sl.get("headline") or "").strip()
            tf, tlines = _fit_editorial_text(dr, title, "heading", 46, 36, content_w, 2, 1.18, max_height=135)
            cur_y = int(_draw_plain_lines(dr, tlines, tf, pad, cur_y, ink_rgb, line_height_mult=1.18)) + 28
            exp_parts.append(title)

            # High-contrast Indigo Authority metric card (28px radius)
            metrics = sl.get("metrics")
            if not isinstance(metrics, list) or not metrics:
                metrics = [
                    {
                        "value": str(sl.get("stat_value") or "₹500"),
                        "label": str(sl.get("stat_label") or "Per-transaction cap"),
                    }
                ]
            stat_card_h = 340
            dr.rounded_rectangle(
                (pad, cur_y, pad + content_w, cur_y + stat_card_h),
                radius=CORNER_RADIUS,
                fill=primary_rgb,
            )
            num_m = min(2, len(metrics))
            col_w = content_w // num_m
            # Use a consistent metric font size across columns so paired stats align cleanly
            inner_mw = col_w - 84
            shared_val_size = 70
            for m in metrics[:2]:
                m_val = str(m.get("value") or "").strip()
                vf_test, _ = _fit_editorial_text(dr, m_val, "heading", 70, 34, inner_mw, 1, 1.1)
                shared_val_size = min(shared_val_size, vf_test.size)
            vf = _load_editorial_font("heading", shared_val_size)

            for m_idx, m in enumerate(metrics[:2]):
                m_val = str(m.get("value") or "").strip()
                m_lbl = str(m.get("label") or "").strip()
                m_sub = str(m.get("sublabel") or "").strip()
                exp_parts.extend([m_val, m_lbl, m_sub])
                mx = pad + m_idx * col_w
                if m_idx == 1:
                    dr.line((mx, cur_y + 44, mx, cur_y + stat_card_h - 44), fill=(116, 102, 224), width=2)
                inner_mx = mx + 42
                vy = cur_y + 62
                dr.text((inner_mx, vy), m_val, font=vf, fill=badge_txt_rgb)
                # Accent underline bar
                dr.rounded_rectangle((inner_mx, vy + vf.size + 18, inner_mx + 72, vy + vf.size + 26), radius=4, fill=accent_rgb)
                lf, llines = _fit_editorial_text(dr, m_lbl, "semibold", 28, 22, inner_mw, 2, 1.3)
                after_l = _draw_plain_lines(dr, llines, lf, inner_mx, vy + vf.size + 44, badge_txt_rgb, line_height_mult=1.3)
                if m_sub:
                    sf, slines = _fit_editorial_text(dr, m_sub, "body", 22, 18, inner_mw, 2, 1.35)
                    _draw_plain_lines(dr, slines, sf, inner_mx, after_l + 8, (214, 220, 248), line_height_mult=1.35)

            cur_y += stat_card_h + 32
            dr.line((pad, cur_y, CANVAS_WIDTH - pad, cur_y), fill=divider_rgb, width=2)
            cur_y += 30

            # Concise takeaway card (<=35 words)
            takeaway = str(sl.get("takeaway") or sl.get("body") or "").strip()
            block_wcs.append(count_words(takeaway))
            exp_parts.append(takeaway)
            tk_f, tk_lines = _fit_editorial_text(dr, takeaway, "body", 32, 26, content_w - 72, 5, 1.4, max_height=250)
            tk_h = max(180, int(len(tk_lines) * tk_f.size * 1.4) + 68)
            dr.rounded_rectangle(
                (pad, cur_y, pad + content_w, cur_y + tk_h),
                radius=CORNER_RADIUS,
                fill=card_rgb,
                outline=divider_rgb,
                width=2,
            )
            _draw_plain_lines(dr, tk_lines, tk_f, pad + 36, cur_y + 34, ink_rgb, line_height_mult=1.4)

        elif tmpl == "two_column_comparison":
            kicker = str(sl.get("kicker") or "HOW THEY COMPARE").strip().upper()
            _draw_tracked_text(dr, (pad, cur_y), kicker, _load_editorial_font("badge", 22), accent_rgb, 0.08)
            exp_parts.append(kicker)
            cur_y += 40

            title = str(sl.get("title") or sl.get("headline") or "").strip()
            tf, tlines = _fit_editorial_text(dr, title, "heading", 46, 36, content_w, 2, 1.18, max_height=135)
            cur_y = int(_draw_plain_lines(dr, tlines, tf, pad, cur_y, ink_rgb, line_height_mult=1.18)) + 26
            exp_parts.append(title)

            # Side-by-side comparison card split by crisp #D0D7E6 hairline divider
            left_title = str(sl.get("left_title") or "Option A").strip()
            right_title = str(sl.get("right_title") or "Option B").strip()
            left_pts = [str(p).strip() for p in (sl.get("left_points") or []) if str(p).strip()]
            right_pts = [str(p).strip() for p in (sl.get("right_points") or []) if str(p).strip()]
            exp_parts.extend([left_title, right_title, *left_pts, *right_pts])
            block_wcs.extend(count_words(p) for p in left_pts + right_pts)

            col_pad = 32
            col_w = (content_w // 2) - col_pad * 2
            # Pre-measure both columns so card height fits tightly without awkward bottom void
            col_layouts = []
            max_col_end = 0
            for ctitle, cpts, hdr_bg in (
                (left_title, left_pts, ink_rgb),
                (right_title, right_pts, primary_rgb),
            ):
                hf, hlines = _fit_editorial_text(dr, ctitle.upper(), "badge", 23, 19, col_w - 24, 2, 1.2)
                pill_h = max(54, int(len(hlines) * hf.size * 1.2) + 22)
                py_rel = 36 + pill_h + 28
                pt_layouts = []
                for pt in cpts[:4]:
                    pf, plines = _fit_editorial_text(dr, pt, "body", 29, 23, col_w, 4, 1.4)
                    pt_h = int(len(plines) * pf.size * 1.4)
                    pt_layouts.append((pf, plines, py_rel))
                    py_rel += pt_h + 34
                max_col_end = max(max_col_end, py_rel + 12)
                col_layouts.append((hf, hlines, pill_h, hdr_bg, pt_layouts))

            comp_max_h = max(440, bottom_limit - 185 - cur_y)
            comp_h = min(comp_max_h, max(440, max_col_end))
            dr.rounded_rectangle(
                (pad, cur_y, pad + content_w, cur_y + comp_h),
                radius=CORNER_RADIUS,
                fill=card_rgb,
                outline=divider_rgb,
                width=2,
            )
            mid_x = pad + content_w // 2
            dr.line((mid_x, cur_y + 28, mid_x, cur_y + comp_h - 28), fill=divider_rgb, width=2)

            for col_i, (hf, hlines, pill_h, hdr_bg, pt_layouts) in enumerate(col_layouts):
                cx = pad + col_pad if col_i == 0 else mid_x + col_pad
                cy = cur_y + 36
                dr.rounded_rectangle((cx, cy, cx + col_w, cy + pill_h), radius=14, fill=hdr_bg)
                _draw_plain_lines(dr, hlines, hf, cx + 18, cy + 12, badge_txt_rgb, line_height_mult=1.2)
                for p_idx, (pf, plines, py_rel) in enumerate(pt_layouts):
                    abs_py = cur_y + py_rel
                    if p_idx > 0:
                        dr.line((cx, abs_py - 16, cx + col_w, abs_py - 16), fill=divider_rgb, width=2)
                    _draw_plain_lines(dr, plines, pf, cx, abs_py, ink_rgb, line_height_mult=1.4)

            takeaway = str(sl.get("takeaway") or "").strip()
            if takeaway:
                block_wcs.append(count_words(takeaway))
                exp_parts.append(takeaway)
                ty = cur_y + comp_h + 28
                dr.line((pad, ty - 10, CANVAS_WIDTH - pad, ty - 10), fill=divider_rgb, width=2)
                tf2, t2lines = _fit_editorial_text(dr, takeaway, "semibold", 28, 22, content_w, 2, 1.35)
                _draw_plain_lines(dr, t2lines, tf2, pad, ty + 14, muted_rgb, line_height_mult=1.35)

        elif tmpl == "timeline_marker":
            kicker = str(sl.get("kicker") or "HOW IT ROLLED OUT").strip().upper()
            _draw_tracked_text(dr, (pad, cur_y), kicker, _load_editorial_font("badge", 22), accent_rgb, 0.08)
            exp_parts.append(kicker)
            cur_y += 40

            title = str(sl.get("title") or sl.get("headline") or "").strip()
            tf, tlines = _fit_editorial_text(dr, title, "heading", 46, 36, content_w, 2, 1.18, max_height=135)
            cur_y = int(_draw_plain_lines(dr, tlines, tf, pad, cur_y, ink_rgb, line_height_mult=1.18)) + 26
            exp_parts.append(title)

            milestones = sl.get("milestones") or []
            tl_bottom = bottom_limit - 82
            tl_h = max(560, tl_bottom - cur_y)
            dr.rounded_rectangle(
                (pad, cur_y, pad + content_w, cur_y + tl_h),
                radius=CORNER_RADIUS,
                fill=card_rgb,
                outline=divider_rgb,
                width=2,
            )

            items = list(milestones)[:4]
            row_h = (tl_h - 48) // max(1, len(items))
            spine_x = pad + 56
            if len(items) > 1:
                y_first = cur_y + 24 + row_h // 2
                y_last = cur_y + 24 + (len(items) - 1) * row_h + row_h // 2
                dr.line((spine_x, y_first, spine_x, y_last), fill=divider_rgb, width=4)

            for m_i, m in enumerate(items):
                ry = cur_y + 24 + m_i * row_h
                if m_i > 0:
                    dr.line((pad + 96, ry, pad + content_w - 36, ry), fill=divider_rgb, width=2)
                marker_y = ry + row_h // 2
                dot_col = primary_rgb if m_i % 2 == 0 else accent_rgb
                dr.ellipse((spine_x - 13, marker_y - 13, spine_x + 13, marker_y + 13), fill=dot_col)
                dr.ellipse((spine_x - 5, marker_y - 5, spine_x + 5, marker_y + 5), fill=card_rgb)

                date_lbl = str(m.get("date") or m.get("year") or "").strip()
                heading_lbl = str(m.get("title") or "").strip()
                detail = str(m.get("detail") or m.get("text") or "").strip()
                exp_parts.extend([date_lbl, heading_lbl, detail])
                block_wcs.append(count_words(detail))

                tx = pad + 102
                tw = content_w - 138
                top_line = f"{date_lbl}  —  {heading_lbl}" if date_lbl and heading_lbl else (date_lbl or heading_lbl)
                mf_top = _load_editorial_font("heading", 27)
                dr.text((tx, ry + 22), top_line, font=mf_top, fill=dot_col)
                df, dlines = _fit_editorial_text(dr, detail, "body", 27, 22, tw, 3, 1.35, max_height=row_h - 68)
                _draw_plain_lines(dr, dlines, df, tx, ry + 60, ink_rgb, line_height_mult=1.35)

        _draw_inner_footer(cv, dr, idx)
        p_in = out_root / f"{filename_prefix}_{idx:02d}_{tmpl}.png"
        cv.save(p_in, format="PNG", optimize=True)
        rendered_paths.append(p_in)
        expected_texts.append(" ".join(p for p in exp_parts if p))
        slide_max_words.append(max(block_wcs) if block_wcs else 0)

    # =========================================================================
    # FINAL SLIDE: SEGMENT-SPECIFIC CLOSING CTA + @theimpactstory MARK
    # =========================================================================
    cf_img, cf_draw = _new_slide()
    top_y = max(pad, UI_CLEAR_TOP + 8)
    counter_end = f"{total_slides:02d} / {total_slides:02d}"
    ct_f = _load_editorial_font("semibold", 24)
    ct_w = cf_draw.textlength(counter_end, font=ct_f)
    cf_draw.text((CANVAS_WIDTH - pad - ct_w, top_y + 8), counter_end, font=ct_f, fill=muted_rgb)
    cf_draw.line((pad, top_y + 52, CANVAS_WIDTH - pad, top_y + 52), fill=divider_rgb, width=2)

    # Main CTA editorial card (28px corner radius, generously centered above bottom clear zone)
    card_top = 210
    card_bottom = bottom_limit - 80
    cf_draw.rounded_rectangle(
        (pad, card_top, pad + content_w, card_bottom),
        radius=CORNER_RADIUS,
        fill=card_rgb,
        outline=divider_rgb,
        width=2,
    )
    # Top accent bar inside CTA card
    cf_draw.rounded_rectangle(
        (pad + 56, card_top + 56, pad + 160, card_top + 64),
        radius=4,
        fill=badge_bg_rgb,
    )
    _, _, _, sbh = _draw_segment_badge(
        cf_draw,
        x=pad + 56,
        y=card_top + 92,
        label=seg.badge,
        bg_rgb=badge_bg_rgb,
        text_rgb=badge_txt_rgb,
        font_size=24,
        pad_x=22,
        pad_y=12,
        radius=14,
    )

    cta_font, cta_lines = _fit_editorial_text(
        cf_draw,
        seg.cta,
        role="heading",
        max_size=58,
        min_size=42,
        max_width=content_w - 112,
        max_lines=4,
        line_height_mult=1.18,
        max_height=310,
    )
    after_cta = _draw_plain_lines(
        cf_draw,
        cta_lines,
        cta_font,
        pad + 56,
        card_top + 92 + sbh + 44,
        ink_rgb,
        line_height_mult=1.18,
    )

    div_cta_y = int(after_cta + 42)
    cf_draw.line((pad + 56, div_cta_y, pad + content_w - 56, div_cta_y), fill=divider_rgb, width=2)

    sub_clean = _strip_markup(closing_subtext)
    sf, slines = _fit_editorial_text(
        cf_draw,
        sub_clean,
        role="body",
        max_size=30,
        min_size=24,
        max_width=content_w - 112,
        max_lines=3,
        line_height_mult=1.4,
        max_height=150,
    )
    _draw_plain_lines(cf_draw, slines, sf, pad + 56, div_cta_y + 34, muted_rgb, line_height_mult=1.4)

    # @theimpactstory brand mark cleanly anchored inside bottom of CTA card
    _paste_brand_mark_left(cf_img, left_x=pad + 56, top_y=card_bottom - 94, target_h=40)
    hf = _load_editorial_font("semibold", 24)
    hw = cf_draw.textlength(HANDLE, font=hf)
    cf_draw.text((pad + content_w - 56 - hw, card_bottom - 86), HANDLE, font=hf, fill=primary_rgb)

    p_final = out_root / f"{filename_prefix}_{total_slides:02d}_cta.png"
    cf_img.save(p_final, format="PNG", optimize=True)
    rendered_paths.append(p_final)
    expected_texts.append(" ".join([seg.badge, seg.cta, sub_clean, HANDLE]))
    slide_max_words.append(max(count_words(seg.cta), count_words(sub_clean)))

    return {
        "segment": seg.key,
        "badge": seg.badge,
        "cta": seg.cta,
        "paths": rendered_paths,
        "expected_texts": expected_texts,
        "slide_max_words": slide_max_words,
    }

