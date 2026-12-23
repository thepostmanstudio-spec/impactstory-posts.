"""Photo-backed Instagram/Facebook Feed Post (1080x1440) and Story (1080x1920) renderer.

Matches the exact visual language of posts/2026-12-04/p1.png and story.png:
- Real photo top half with smooth linear alpha fade into the series panel colour (zero banding)
- Series-coloured tag pill overlapping the fade transition
- Bold Poppins headline with inline *highlight* markup
- Clean body copy + source & representative photo credit line
- Brand horizontal logo bottom-left + @theimpactstory bottom-right
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from automation.config import FONTS_DIR, HANDLE, SeriesStyle, hex_to_rgb, logo_path

POST_W, POST_H = 1080, 1440
STORY_W, STORY_H = 1080, 1920
MARGIN_X = 72


def load_font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS_DIR / f"Poppins-{weight}.ttf"), size)


def parse_highlight_tokens(text: str) -> list[list[tuple[str, bool]]]:
    """Parse 'hello *world*!' into word token lists with highlight booleans."""
    words: list[list[tuple[str, bool]]] = []
    hi = False
    for raw in text.split():
        word: list[tuple[str, bool]] = []
        parts = raw.split("*")
        for i, part in enumerate(parts):
            if i > 0:
                hi = not hi
            if part:
                word.append((part, hi))
        if word:
            words.append(word)
    return words


def _word_width(draw: ImageDraw.ImageDraw, word: list[tuple[str, bool]], font: ImageFont.FreeTypeFont) -> float:
    return sum(draw.textlength(t, font=font) for t, _ in word)


def wrap_tokens(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
) -> list[list[list[tuple[str, bool]]]]:
    lines: list[list[list[tuple[str, bool]]]] = []
    cur: list[list[tuple[str, bool]]] = []
    cur_w = 0.0
    space_w = draw.textlength(" ", font=font)
    for word in parse_highlight_tokens(text):
        ww = _word_width(draw, word, font)
        if cur and cur_w + space_w + ww > max_width:
            lines.append(cur)
            cur = [word]
            cur_w = ww
        else:
            cur_w = cur_w + (space_w if cur else 0.0) + ww
            cur.append(word)
    if cur:
        lines.append(cur)
    return lines


def fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    weight: str,
    max_size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
    max_height: float | None = None,
    line_height_mult: float = 1.18,
) -> tuple[ImageFont.FreeTypeFont, list[list[list[tuple[str, bool]]]]]:
    size = max_size
    while size >= min_size:
        f = load_font(weight, size)
        lines = wrap_tokens(draw, text, f, max_width)
        total_h = len(lines) * size * line_height_mult
        if len(lines) <= max_lines and (max_height is None or total_h <= max_height):
            return f, lines
        size -= 2
    f = load_font(weight, min_size)
    return f, wrap_tokens(draw, text, f, max_width)[:max_lines]


def cover_crop(img: Image.Image, target_w: int, target_h: int, focus_x: float = 0.5, focus_y: float = 0.35) -> Image.Image:
    """Scale and crop an image to completely cover target_w x target_h without distortion."""
    img = img.convert("RGB")
    src_w, src_h = img.size
    scale = max(target_w / src_w, target_h / src_h)
    new_w, new_h = int(round(src_w * scale)), int(round(src_h * scale))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = int(round((new_w - target_w) * min(max(focus_x, 0.0), 1.0)))
    top = int(round((new_h - target_h) * min(max(focus_y, 0.0), 1.0)))
    return resized.crop((left, top, left + target_w, top + target_h))


def _draw_token_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[list[list[tuple[str, bool]]]],
    font: ImageFont.FreeTypeFont,
    x: float,
    y: float,
    normal_rgb: tuple[int, int, int],
    highlight_rgb: tuple[int, int, int],
    line_height_mult: float = 1.18,
) -> float:
    space_w = draw.textlength(" ", font=font)
    lh = int(round(font.size * line_height_mult))
    cur_y = y
    for line in lines:
        cur_x = x
        for word in line:
            for txt, is_hi in word:
                draw.text((cur_x, cur_y), txt, font=font, fill=highlight_rgb if is_hi else normal_rgb)
                cur_x += draw.textlength(txt, font=font)
            cur_x += space_w
        cur_y += lh
    return cur_y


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
) -> Path:
    """Render a 1080x1440 portrait photo post with smooth baked gradient fade."""
    panel_rgb = hex_to_rgb(style.panel_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)
    headline_rgb = hex_to_rgb(style.headline_hex)
    highlight_rgb = hex_to_rgb(style.highlight_hex)
    body_rgb = hex_to_rgb(style.body_hex)
    credit_rgb = hex_to_rgb(style.credit_hex)

    canvas = Image.new("RGBA", (POST_W, POST_H), panel_rgb + (255,))

    # Top photo region (0..820) with smooth non-banded alpha fade from y=540..820
    photo_h = 820
    fade_start = 520
    photo = cover_crop(Image.open(photo_path), POST_W, photo_h, focus_x=focus_x, focus_y=focus_y).convert("RGBA")

    alpha = np.full((photo_h, POST_W), 255, dtype=np.uint8)
    ys = np.arange(fade_start, photo_h, dtype=np.float32)
    t = (ys - fade_start) / float(photo_h - fade_start)
    # Smoothstep fade avoids visible transition seam
    fade_curve = 1.0 - (3 * t * t - 2 * t * t * t)
    alpha[fade_start:photo_h, :] = np.clip(fade_curve * 255.0, 0, 255).astype(np.uint8)[:, None]
    photo.putalpha(Image.fromarray(alpha, mode="L"))
    canvas.alpha_composite(photo, (0, 0))

    draw = ImageDraw.Draw(canvas)
    text_w = POST_W - 2 * MARGIN_X

    # Tag pill overlapping the bottom of the fade
    tag_text = (tag or style.tag_default).strip().upper()
    pill_font = load_font("Bold", 28)
    tw = draw.textlength(tag_text, font=pill_font)
    pill_h = 64
    pill_pad_x = 34
    pill_x = MARGIN_X
    pill_y = 746
    draw.rounded_rectangle(
        (pill_x, pill_y, pill_x + tw + 2 * pill_pad_x, pill_y + pill_h),
        radius=pill_h // 2,
        fill=pill_rgb + (255,),
    )
    bbox = draw.textbbox((0, 0), tag_text, font=pill_font)
    th = bbox[3] - bbox[1]
    draw.text(
        (pill_x + pill_pad_x, pill_y + (pill_h - th) / 2 - bbox[1]),
        tag_text,
        font=pill_font,
        fill=pill_text_rgb + (255,),
    )

    # Headline (bold, white + series highlight color)
    hl_y = pill_y + pill_h + 26
    hl_font, hl_lines = fit_text(
        draw,
        headline,
        weight="Bold",
        max_size=64,
        min_size=44,
        max_width=text_w,
        max_lines=3,
        max_height=230,
        line_height_mult=1.18,
    )
    after_hl = _draw_token_lines(draw, hl_lines, hl_font, MARGIN_X, hl_y, headline_rgb, highlight_rgb, 1.18)

    # Body paragraph
    body_y = after_hl + 22
    footer_top = POST_H - 135
    credit_reserve = 56 if source_line.strip() else 12
    avail_body_h = max(120, footer_top - credit_reserve - body_y)
    body_font, body_lines = fit_text(
        draw,
        body,
        weight="Regular",
        max_size=32,
        min_size=24,
        max_width=text_w,
        max_lines=5,
        max_height=avail_body_h,
        line_height_mult=1.38,
    )
    after_body = _draw_token_lines(draw, body_lines, body_font, MARGIN_X, body_y, body_rgb, highlight_rgb, 1.38)

    # Optional attribution line (omitted by default per owner rule, 23 Dec 2026)
    if source_line.strip():
        credit_y = max(after_body + 16, footer_top - 48)
        credit_font, credit_lines = fit_text(
            draw,
            source_line,
            weight="Light",
            max_size=21,
            min_size=18,
            max_width=text_w,
            max_lines=2,
            line_height_mult=1.25,
        )
        _draw_token_lines(draw, credit_lines, credit_font, MARGIN_X, credit_y, credit_rgb, credit_rgb, 1.25)

    # Footer: brand horizontal logo left, @theimpactstory right
    lg = Image.open(logo_path(style.logo_variant)).convert("RGBA")
    target_lw = 250
    target_lh = int(round(lg.height * target_lw / lg.width))
    lg_resized = lg.resize((target_lw, target_lh), Image.Resampling.LANCZOS)
    logo_y = POST_H - 52 - target_lh
    canvas.alpha_composite(lg_resized, (MARGIN_X, logo_y))

    handle_font = load_font("Medium", 28)
    hw = draw.textlength(HANDLE, font=handle_font)
    hb = draw.textbbox((0, 0), HANDLE, font=handle_font)
    hh = hb[3] - hb[1]
    handle_color = headline_rgb
    draw.text(
        (POST_W - MARGIN_X - hw, logo_y + (target_lh - hh) / 2 - hb[1]),
        HANDLE,
        font=handle_font,
        fill=handle_color + (255,),
    )

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


def render_story_card(
    preview_image_path: str | Path,
    style: SeriesStyle,
    out_path: str | Path,
    pill_label: str = "NEW REEL",
    cta_text: str = "Tap our profile to watch",
) -> Path:
    """Render a 1080x1920 Story card framing the Reel cover or Feed post."""
    panel_rgb = hex_to_rgb(style.panel_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)
    headline_rgb = hex_to_rgb(style.headline_hex)

    canvas = Image.new("RGBA", (STORY_W, STORY_H), panel_rgb + (255,))
    draw = ImageDraw.Draw(canvas)

    # Top pill ("NEW REEL" or "NEW POST")
    pill_font = load_font("Bold", 42)
    tag_text = pill_label.strip().upper()
    tw = draw.textlength(tag_text, font=pill_font)
    pill_h = 84
    pill_w = tw + 88
    pill_x = (STORY_W - pill_w) / 2
    pill_y = 266
    draw.rounded_rectangle(
        (pill_x, pill_y, pill_x + pill_w, pill_y + pill_h),
        radius=pill_h / 2,
        fill=pill_rgb + (255,),
    )
    tb = draw.textbbox((0, 0), tag_text, font=pill_font)
    draw.text(
        (pill_x + (pill_w - tw) / 2, pill_y + (pill_h - (tb[3] - tb[1])) / 2 - tb[1]),
        tag_text,
        font=pill_font,
        fill=pill_text_rgb + (255,),
    )

    # Framed preview card (rounded corners + accent border)
    preview = Image.open(preview_image_path).convert("RGBA")
    pw, ph = preview.size
    max_card_w, max_card_h = 620, 1080
    scale = min(max_card_w / pw, max_card_h / ph)
    cw, ch = int(round(pw * scale)), int(round(ph * scale))
    card = preview.resize((cw, ch), Image.Resampling.LANCZOS)

    radius = 34
    mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, cw, ch), radius=radius, fill=255)
    rounded_card = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    rounded_card.paste(card, (0, 0), mask)

    card_x = (STORY_W - cw) // 2
    card_y = pill_y + pill_h + 44

    # Soft shadow behind card
    shadow = Image.new("RGBA", (STORY_W, STORY_H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (card_x - 8, card_y + 10, card_x + cw + 8, card_y + ch + 16),
        radius=radius + 8,
        fill=(0, 0, 0, 95),
    )
    canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(18)))
    draw = ImageDraw.Draw(canvas)

    # Accent border
    border = 10
    draw.rounded_rectangle(
        (card_x - border, card_y - border, card_x + cw + border, card_y + ch + border),
        radius=radius + border,
        fill=pill_rgb + (255,),
    )
    canvas.alpha_composite(rounded_card, (card_x, card_y))

    # CTA line
    cta_font = load_font("Bold", 48)
    cta_w = draw.textlength(cta_text, font=cta_font)
    cta_y = card_y + ch + 52
    draw.text(((STORY_W - cta_w) / 2, cta_y), cta_text, font=cta_font, fill=headline_rgb + (255,))

    # Centered horizontal logo below CTA
    lg = Image.open(logo_path(style.logo_variant)).convert("RGBA")
    lw = 300
    lh = int(round(lg.height * lw / lg.width))
    lg_r = lg.resize((lw, lh), Image.Resampling.LANCZOS)
    canvas.alpha_composite(lg_r, ((STORY_W - lw) // 2, cta_y + 84))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out
