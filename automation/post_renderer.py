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


def _draw_footer(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    style: SeriesStyle,
    right_label: str = HANDLE,
    pill_right: bool = False,
) -> None:
    """Draw the standard bottom footer: horizontal brand logo left + handle or SWIPE pill right."""
    headline_rgb = hex_to_rgb(style.headline_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)

    lg = Image.open(logo_path(style.logo_variant)).convert("RGBA")
    target_lw = 240
    target_lh = int(round(lg.height * target_lw / lg.width))
    lg_resized = lg.resize((target_lw, target_lh), Image.Resampling.LANCZOS)
    logo_y = POST_H - 52 - target_lh
    canvas.alpha_composite(lg_resized, (MARGIN_X, logo_y))

    if pill_right:
        f = load_font("Bold", 26)
        tw = draw.textlength(right_label, font=f)
        ph = 54
        pw = tw + 48
        px = POST_W - MARGIN_X - pw
        py = logo_y + (target_lh - ph) / 2
        draw.rounded_rectangle((px, py, px + pw, py + ph), radius=ph / 2, fill=pill_rgb + (255,))
        tb = draw.textbbox((0, 0), right_label, font=f)
        th = tb[3] - tb[1]
        draw.text((px + 24, py + (ph - th) / 2 - tb[1]), right_label, font=f, fill=pill_text_rgb + (255,))
    else:
        handle_font = load_font("Medium", 28)
        hw = draw.textlength(right_label, font=handle_font)
        hb = draw.textbbox((0, 0), right_label, font=handle_font)
        hh = hb[3] - hb[1]
        draw.text(
            (POST_W - MARGIN_X - hw, logo_y + (target_lh - hh) / 2 - hb[1]),
            right_label,
            font=handle_font,
            fill=headline_rgb + (255,),
        )


def _tint_rgb(rgb: tuple[int, int, int], delta: int) -> tuple[int, int, int]:
    return (
        max(0, min(255, rgb[0] + delta)),
        max(0, min(255, rgb[1] + delta)),
        max(0, min(255, rgb[2] + delta)),
    )


def _draw_slide_counter(
    draw: ImageDraw.ImageDraw,
    slide_num: int,
    total_slides: int,
    style: SeriesStyle,
    on_photo: bool = False,
) -> None:
    label = f"{slide_num} / {total_slides}"
    f = load_font("Bold", 26)
    tw = draw.textlength(label, font=f)
    ph = 50
    pw = tw + 40
    px = POST_W - MARGIN_X - pw
    py = 56
    if on_photo:
        bg = (15, 22, 24, 215)
        fg = (255, 255, 255, 255)
    else:
        panel_rgb = hex_to_rgb(style.panel_hex)
        is_light_panel = (panel_rgb[0] * 0.299 + panel_rgb[1] * 0.587 + panel_rgb[2] * 0.114) > 155
        bg = _tint_rgb(panel_rgb, -24 if is_light_panel else 22) + (255,)
        fg = hex_to_rgb(style.headline_hex) + (255,)
    draw.rounded_rectangle((px, py, px + pw, py + ph), radius=ph / 2, fill=bg)
    tb = draw.textbbox((0, 0), label, font=f)
    th = tb[3] - tb[1]
    draw.text((px + 20, py + (ph - th) / 2 - tb[1]), label, font=f, fill=fg)


def render_carousel_deck(
    cover_photo_path: str | Path,
    cover_headline: str,
    cover_body: str,
    slides: list[dict[str, str | Path | None]],
    style: SeriesStyle,
    out_dir: str | Path,
    tag: str | None = None,
    cta_headline: str = "Save this for *later* & share the impact",
    focus_x: float = 0.5,
    focus_y: float = 0.35,
    include_cta_slide: bool = True,
) -> list[Path]:
    """Render a complete 1080x1440 portrait Carousel (Cover + Content slides + optional Save/Share CTA).

    Each item in `slides` is a dict with keys:
      badge (str), headline (str), body (str), stat_pill (str, optional), photo_path (Path|str|None, optional)
    """
    panel_rgb = hex_to_rgb(style.panel_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)
    headline_rgb = hex_to_rgb(style.headline_hex)
    highlight_rgb = hex_to_rgb(style.highlight_hex)
    body_rgb = hex_to_rgb(style.body_hex)
    is_light_panel = (panel_rgb[0] * 0.299 + panel_rgb[1] * 0.587 + panel_rgb[2] * 0.114) > 155
    card_bg = _tint_rgb(panel_rgb, -18 if is_light_panel else 16) + (255,)
    bar_bg = _tint_rgb(panel_rgb, -32 if is_light_panel else 28) + (255,)

    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    total_slides = len(slides) + (2 if include_cta_slide else 1)
    rendered_paths: list[Path] = []
    text_w = POST_W - 2 * MARGIN_X

    # --- SLIDE 1: Cover Hook ---
    c1 = Image.new("RGBA", (POST_W, POST_H), panel_rgb + (255,))
    photo_h = 800
    fade_start = 500
    photo = cover_crop(Image.open(cover_photo_path), POST_W, photo_h, focus_x=focus_x, focus_y=focus_y).convert("RGBA")
    alpha = np.full((photo_h, POST_W), 255, dtype=np.uint8)
    ys = np.arange(fade_start, photo_h, dtype=np.float32)
    t = (ys - fade_start) / float(photo_h - fade_start)
    fade_curve = 1.0 - (3 * t * t - 2 * t * t * t)
    alpha[fade_start:photo_h, :] = np.clip(fade_curve * 255.0, 0, 255).astype(np.uint8)[:, None]
    photo.putalpha(Image.fromarray(alpha, mode="L"))
    c1.alpha_composite(photo, (0, 0))

    d1 = ImageDraw.Draw(c1, "RGBA")
    _draw_slide_counter(d1, 1, total_slides, style, on_photo=True)

    tag_text = (tag or style.tag_default).strip().upper()
    pill_font = load_font("Bold", 28)
    tw = d1.textlength(tag_text, font=pill_font)
    pill_h = 64
    pill_pad_x = 34
    pill_y = 724
    d1.rounded_rectangle((MARGIN_X, pill_y, MARGIN_X + tw + 2 * pill_pad_x, pill_y + pill_h), radius=pill_h // 2, fill=pill_rgb + (255,))
    tb = d1.textbbox((0, 0), tag_text, font=pill_font)
    d1.text((MARGIN_X + pill_pad_x, pill_y + (pill_h - (tb[3] - tb[1])) / 2 - tb[1]), tag_text, font=pill_font, fill=pill_text_rgb + (255,))

    hl_y = pill_y + pill_h + 26
    hl_font, hl_lines = fit_text(d1, cover_headline, "Bold", 64, 44, text_w, 3, max_height=230, line_height_mult=1.18)
    after_hl = _draw_token_lines(d1, hl_lines, hl_font, MARGIN_X, hl_y, headline_rgb, highlight_rgb, 1.18)

    body_y = after_hl + 22
    avail_h = max(110, (POST_H - 145) - body_y)
    bf, bl = fit_text(d1, cover_body, "Regular", 32, 24, text_w, 4, max_height=avail_h, line_height_mult=1.35)
    _draw_token_lines(d1, bl, bf, MARGIN_X, body_y, body_rgb, highlight_rgb, 1.35)

    _draw_footer(c1, d1, style, right_label="SWIPE  >>", pill_right=True)
    p1 = out_root / "p1_s1.png"
    c1.convert("RGB").save(p1, format="PNG", optimize=True)
    rendered_paths.append(p1)

    # --- SLIDES 2..N: Content Cards ---
    for idx, sl in enumerate(slides, start=2):
        cs = Image.new("RGBA", (POST_W, POST_H), panel_rgb + (255,))
        ds = ImageDraw.Draw(cs, "RGBA")
        _draw_slide_counter(ds, idx, total_slides, style, on_photo=False)

        badge_text = str(sl.get("badge") or f"{idx - 1:02d}").strip().upper()
        bf_pill = load_font("Bold", 26)
        btw = ds.textlength(badge_text, font=bf_pill)
        bph = 58
        bpx = 30
        bpy = 52
        ds.rounded_rectangle((MARGIN_X, bpy, MARGIN_X + btw + 2 * bpx, bpy + bph), radius=bph // 2, fill=pill_rgb + (255,))
        btb = ds.textbbox((0, 0), badge_text, font=bf_pill)
        ds.text((MARGIN_X + bpx, bpy + (bph - (btb[3] - btb[1])) / 2 - btb[1]), badge_text, font=bf_pill, fill=pill_text_rgb + (255,))

        sl_photo = sl.get("photo_path")
        has_photo = bool(sl_photo and Path(str(sl_photo)).exists())
        cur_y = 160
        if has_photo:
            box_w = POST_W - 2 * MARGIN_X
            box_h = 460
            im_p = cover_crop(Image.open(str(sl_photo)), box_w, box_h, focus_x=0.5, focus_y=0.35).convert("RGBA")
            mask = Image.new("L", (box_w, box_h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, box_w, box_h), radius=30, fill=255)
            rounded_p = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
            rounded_p.paste(im_p, (0, 0), mask)
            ds.rounded_rectangle(
                (MARGIN_X - 4, cur_y - 4, MARGIN_X + box_w + 4, cur_y + box_h + 4),
                radius=34,
                fill=pill_rgb + (255,),
            )
            cs.alpha_composite(rounded_p, (MARGIN_X, cur_y))
            ds = ImageDraw.Draw(cs, "RGBA")
            cur_y += box_h + 44
        else:
            card_top = 180
            card_bot = POST_H - 180
            ds.rounded_rectangle(
                (MARGIN_X, card_top, POST_W - MARGIN_X, card_bot),
                radius=36,
                fill=card_bg,
                outline=pill_rgb + (200,),
                width=3,
            )
            cur_y = card_top + 78

        inner_x = MARGIN_X if has_photo else MARGIN_X + 56
        inner_w = text_w if has_photo else text_w - 112

        sh_font, sh_lines = fit_text(
            ds,
            str(sl.get("headline", "")),
            "Bold",
            60 if not has_photo else 54,
            38,
            inner_w,
            3,
            max_height=240,
            line_height_mult=1.2,
        )
        after_sh = _draw_token_lines(ds, sh_lines, sh_font, inner_x, cur_y, headline_rgb, highlight_rgb, 1.2)

        div_y = after_sh + 26
        ds.rounded_rectangle((inner_x, div_y, inner_x + 120, div_y + 7), radius=4, fill=pill_rgb + (255,))

        stat_pill = str(sl.get("stat_pill") or "").strip()
        sb_y = div_y + 38
        reserve_bottom = 280 if stat_pill else 185
        avail_sb = max(140, (POST_H - reserve_bottom) - sb_y)
        sb_font, sb_lines = fit_text(
            ds,
            str(sl.get("body", "")),
            "Regular",
            36 if not has_photo else 32,
            24,
            inner_w,
            6,
            max_height=avail_sb,
            line_height_mult=1.42,
        )
        after_sb = _draw_token_lines(ds, sb_lines, sb_font, inner_x, sb_y, body_rgb, highlight_rgb, 1.42)

        if stat_pill:
            sp_font = load_font("Bold", 30)
            stw = ds.textlength(stat_pill, font=sp_font)
            sph = 68
            spw = min(inner_w, stw + 64)
            spy = min(POST_H - 245, after_sb + 44)
            ds.rounded_rectangle((inner_x, spy, inner_x + spw, spy + sph), radius=sph // 2, fill=pill_rgb + (255,))
            stb = ds.textbbox((0, 0), stat_pill, font=sp_font)
            ds.text(
                (inner_x + 32, spy + (sph - (stb[3] - stb[1])) / 2 - stb[1]),
                stat_pill,
                font=sp_font,
                fill=pill_text_rgb + (255,),
            )

        is_final_slide = (not include_cta_slide) and (idx == total_slides)
        _draw_footer(
            cs,
            ds,
            style,
            right_label="SAVE & SHARE" if is_final_slide else "SWIPE  >>",
            pill_right=True,
        )
        ps = out_root / f"p1_s{idx}.png"
        cs.convert("RGB").save(ps, format="PNG", optimize=True)
        rendered_paths.append(ps)

    if not include_cta_slide:
        return rendered_paths

    # --- FINAL SLIDE: Save & Share CTA ---
    cl = Image.new("RGBA", (POST_W, POST_H), panel_rgb + (255,))
    dl = ImageDraw.Draw(cl, "RGBA")
    _draw_slide_counter(dl, total_slides, total_slides, style, on_photo=False)

    dl.rounded_rectangle(
        (MARGIN_X, 165, POST_W - MARGIN_X, POST_H - 185),
        radius=40,
        fill=card_bg,
        outline=pill_rgb + (210,),
        width=4,
    )

    cta_pill = "SAVE & SHARE"
    cpf = load_font("Bold", 28)
    ctw = dl.textlength(cta_pill, font=cpf)
    cph = 64
    cpw = ctw + 68
    cpx = (POST_W - cpw) / 2
    cpy = 240
    dl.rounded_rectangle((cpx, cpy, cpx + cpw, cpy + cph), radius=cph // 2, fill=pill_rgb + (255,))
    ctb = dl.textbbox((0, 0), cta_pill, font=cpf)
    dl.text((cpx + 34, cpy + (cph - (ctb[3] - ctb[1])) / 2 - ctb[1]), cta_pill, font=cpf, fill=pill_text_rgb + (255,))

    ch_font, ch_lines = fit_text(dl, cta_headline, "Bold", 62, 42, text_w - 120, 3, max_height=240, line_height_mult=1.2)
    cur_cy = cpy + cph + 56
    space_w = dl.textlength(" ", font=ch_font)
    lh = int(round(ch_font.size * 1.2))
    for line in ch_lines:
        lw_px = sum(_word_width(dl, w, ch_font) for w in line) + space_w * max(0, len(line) - 1)
        cx = (POST_W - lw_px) / 2
        for word in line:
            for txt, is_hi in word:
                dl.text((cx, cur_cy), txt, font=ch_font, fill=highlight_rgb if is_hi else headline_rgb)
                cx += dl.textlength(txt, font=ch_font)
            cx += space_w
        cur_cy += lh

    actions = [
        "1.  Save this post so you never miss it",
        "2.  Share it with friends, students or your CSR team",
        "3.  Follow @theimpactstory for daily India CSR impact",
    ]
    af = load_font("Medium", 29)
    ay = cur_cy + 56
    for act in actions:
        bh = 86
        dl.rounded_rectangle((MARGIN_X + 52, ay, POST_W - MARGIN_X - 52, ay + bh), radius=24, fill=bar_bg)
        ab = dl.textbbox((0, 0), act, font=af)
        dl.text((MARGIN_X + 86, ay + (bh - (ab[3] - ab[1])) / 2 - ab[1]), act, font=af, fill=body_rgb + (255,))
        ay += bh + 22

    ef = load_font("Medium", 25)
    email_note = "Feature your CSR work: theimpactstory.in@gmail.com"
    ew = dl.textlength(email_note, font=ef)
    dl.text(((POST_W - ew) / 2, POST_H - 255), email_note, font=ef, fill=hex_to_rgb(style.credit_hex) + (255,))

    _draw_footer(cl, dl, style, right_label=HANDLE, pill_right=False)
    plast = out_root / f"p1_s{total_slides}.png"
    cl.convert("RGB").save(plast, format="PNG", optimize=True)
    rendered_paths.append(plast)

    return rendered_paths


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
    """Render a 1080x1920 afternoon interactive Story (Poll, Quiz, This-or-That, Tip, Question, Recap)."""
    panel_rgb = hex_to_rgb(style.panel_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)
    headline_rgb = hex_to_rgb(style.headline_hex)
    highlight_rgb = hex_to_rgb(style.highlight_hex)
    body_rgb = hex_to_rgb(style.body_hex)
    is_light_panel = (panel_rgb[0] * 0.299 + panel_rgb[1] * 0.587 + panel_rgb[2] * 0.114) > 155
    card_bg = _tint_rgb(panel_rgb, -18 if is_light_panel else 18) + (255,)
    opt_bg = _tint_rgb(panel_rgb, -32 if is_light_panel else 30) + (255,)

    canvas = Image.new("RGBA", (STORY_W, STORY_H), panel_rgb + (255,))

    # Optional subtle real documentary photo banner at top with smooth alpha fade into panel
    has_photo = bool(photo_path and Path(str(photo_path)).exists())
    if has_photo:
        photo_h = 620
        fade_start = 260
        ph = cover_crop(Image.open(str(photo_path)), STORY_W, photo_h, focus_x=0.5, focus_y=0.35).convert("RGBA")
        alpha = np.full((photo_h, STORY_W), 215, dtype=np.uint8)
        ys = np.arange(fade_start, photo_h, dtype=np.float32)
        t = (ys - fade_start) / float(photo_h - fade_start)
        fade_curve = (1.0 - (3 * t * t - 2 * t * t * t)) * 215.0
        alpha[fade_start:photo_h, :] = np.clip(fade_curve, 0, 255).astype(np.uint8)[:, None]
        ph.putalpha(Image.fromarray(alpha, mode="L"))
        canvas.alpha_composite(ph, (0, 0))

    draw = ImageDraw.Draw(canvas, "RGBA")

    # Main centered glass/solid card sitting inside Instagram safe zone (y=250..1620)
    card_left = 76
    card_right = STORY_W - 76
    card_top = 340 if has_photo else 290
    card_bottom = 1610
    draw.rounded_rectangle(
        (card_left, card_top, card_right, card_bottom),
        radius=44,
        fill=card_bg,
        outline=pill_rgb + (210,),
        width=4,
    )

    inner_x = card_left + 56
    inner_w = (card_right - card_left) - 112

    # Tag pill at top of card
    tag_text = (tag or "INTERACTIVE").strip().upper()
    pill_font = load_font("Bold", 32)
    tw = draw.textlength(tag_text, font=pill_font)
    pill_h = 70
    pill_w = min(inner_w, tw + 72)
    pill_x = inner_x
    pill_y = card_top + 56
    draw.rounded_rectangle((pill_x, pill_y, pill_x + pill_w, pill_y + pill_h), radius=pill_h / 2, fill=pill_rgb + (255,))
    tb = draw.textbbox((0, 0), tag_text, font=pill_font)
    draw.text(
        (pill_x + 36, pill_y + (pill_h - (tb[3] - tb[1])) / 2 - tb[1]),
        tag_text,
        font=pill_font,
        fill=pill_text_rgb + (255,),
    )

    # Headline / prompt
    hl_y = pill_y + pill_h + 40
    hl_font, hl_lines = fit_text(
        draw,
        headline,
        "Bold",
        62,
        40,
        inner_w,
        4,
        max_height=310,
        line_height_mult=1.18,
    )
    after_hl = _draw_token_lines(draw, hl_lines, hl_font, inner_x, hl_y, headline_rgb, highlight_rgb, 1.18)

    # Optional supporting subtext
    cur_y = after_hl + 24
    if subtext.strip():
        sub_font, sub_lines = fit_text(
            draw,
            subtext.strip(),
            "Regular",
            32,
            24,
            inner_w,
            3,
            max_height=145,
            line_height_mult=1.35,
        )
        cur_y = _draw_token_lines(draw, sub_lines, sub_font, inner_x, cur_y, body_rgb, highlight_rgb, 1.35) + 28
    else:
        cur_y += 16

    # Visual option boxes / steps / question reply box
    clean_opts = [str(o).strip() for o in (options or []) if str(o).strip()][:4]
    if story_kind == "question" and not clean_opts:
        clean_opts = ["Reply to this Story with your nomination or thought"]

    if clean_opts:
        kind_prefixes = {
            "poll": ["A", "B", "C", "D"],
            "this_or_that": ["THIS", "THAT", "3", "4"],
            "quiz": ["A", "B", "C", "D"],
            "tip": ["01", "02", "03", "04"],
            "recap": ["01", "02", "03", "04"],
            "question": ["💬"],
        }
        prefixes = kind_prefixes.get(story_kind, ["•", "•", "•", "•"])
        avail_opt_h = max(160, (card_bottom - 145) - cur_y)
        gap = 24
        box_h = min(132, max(88, int((avail_opt_h - gap * max(0, len(clean_opts) - 1)) / len(clean_opts))))
        for idx, opt in enumerate(clean_opts):
            if cur_y + box_h > card_bottom - 120:
                break
            draw.rounded_rectangle(
                (inner_x, cur_y, inner_x + inner_w, cur_y + box_h),
                radius=28,
                fill=opt_bg,
                outline=pill_rgb + (165,),
                width=2,
            )
            badge = prefixes[idx] if idx < len(prefixes) else str(idx + 1)
            bf = load_font("Bold", 26 if len(badge) <= 2 else 22)
            bw = max(58, int(draw.textlength(badge, font=bf)) + 28)
            bh = 52
            bx = inner_x + 22
            by = cur_y + (box_h - bh) / 2
            draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=bh / 2, fill=pill_rgb + (255,))
            bb = draw.textbbox((0, 0), badge, font=bf)
            btw_px = draw.textlength(badge, font=bf)
            draw.text(
                (bx + (bw - btw_px) / 2, by + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
                badge,
                font=bf,
                fill=pill_text_rgb + (255,),
            )

            tx = bx + bw + 24
            tw_avail = (inner_x + inner_w) - tx - 24
            of, olines = fit_text(draw, opt, "Medium", 31, 23, tw_avail, 2, max_height=box_h - 20, line_height_mult=1.22)
            total_th = len(olines) * int(round(of.size * 1.22))
            ty = cur_y + max(12, (box_h - total_th) / 2)
            _draw_token_lines(draw, olines, of, tx, ty, headline_rgb, highlight_rgb, 1.22)
            cur_y += box_h + gap

    # Bottom CTA strip inside card
    if cta_text.strip():
        cf = load_font("Bold", 28)
        cw_px = draw.textlength(cta_text.strip(), font=cf)
        draw.text(
            ((STORY_W - cw_px) / 2, card_bottom - 88),
            cta_text.strip(),
            font=cf,
            fill=highlight_rgb + (255,),
        )

    # Bottom brand logo + handle footer in Story safe zone
    lg = Image.open(logo_path(style.logo_variant)).convert("RGBA")
    lw = 280
    lh = int(round(lg.height * lw / lg.width))
    lg_r = lg.resize((lw, lh), Image.Resampling.LANCZOS)
    canvas.alpha_composite(lg_r, ((STORY_W - lw) // 2, 1668))

    hf = load_font("Medium", 28)
    hw = draw.textlength(HANDLE, font=hf)
    draw.text(((STORY_W - hw) / 2, 1668 + lh + 18), HANDLE, font=hf, fill=headline_rgb + (255,))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out


