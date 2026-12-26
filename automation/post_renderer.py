"""Minimalist white-editorial Instagram/Facebook Poster & Carousel (1080x1350) and Story (1080x1920) renderer.

Strictly enforces @theimpactstory layout rules:
- Posters & Carousels: 1080x1350, plain WHITE (#FFFFFF) background with clean white margins
- Top: Plain headline (max 2 lines, black, bold, left-aligned; no colored pills or markup)
- Middle: One real, unfiltered photo (~60% of the canvas height = 810px)
- Bottom: 1-2 short lines of Hinglish context, followed by photo credit and source
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from automation.config import FONTS_DIR, HANDLE, SeriesStyle

POST_W, POST_H = 1080, 1350
STORY_W, STORY_H = 1080, 1920
MARGIN_X = 64

# Clean editorial monochrome palette on pure white canvas
WHITE_BG = (255, 255, 255)
BLACK_TEXT = (17, 17, 17)
BODY_TEXT = (38, 38, 38)
CREDIT_TEXT = (96, 96, 96)
MUTED_TEXT = (130, 130, 130)
RULE_COLOR = (226, 226, 226)
CARD_TINT = (247, 247, 247)


def load_font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS_DIR / f"Poppins-{weight}.ttf"), size)


def _strip_markup(text: str) -> str:
    return " ".join((text or "").replace("*", "").split()).strip()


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
) -> Path:
    """Render one 1080x1350 plain white editorial poster/carousel slide.

    Geometry (1080x1350):
    - White margins: 64px left/right, 52px top, 40px bottom
    - Top zone (y=52..204): Plain black bold left-aligned headline (max 2 lines)
    - Middle zone (y=222..1032): One real, unfiltered photo (952x810 = exact 60.0% of height)
    - Bottom zone (y=1054..1310): 1-2 short lines of context + Photo credit & Source
    """
    canvas = Image.new("RGB", (POST_W, POST_H), WHITE_BG)
    draw = ImageDraw.Draw(canvas)
    content_w = POST_W - 2 * MARGIN_X  # 952px

    # --- TOP: Plain headline (max 2 lines, black, bold, left-aligned) ---
    hl_font, hl_lines = fit_plain_text(
        draw,
        headline,
        weight="Bold",
        max_size=52,
        min_size=32,
        max_width=content_w,
        max_lines=2,
        max_height=144,
        line_height_mult=1.18,
    )
    hl_lh = int(round(hl_font.size * 1.18))
    hl_total_h = len(hl_lines) * hl_lh
    photo_y = 222
    # Anchor headline cleanly above the photo with generous top white margin
    hl_y = max(52, int(round(52 + (150 - hl_total_h) / 2)))
    _draw_plain_lines(draw, hl_lines, hl_font, MARGIN_X, hl_y, BLACK_TEXT, line_height_mult=1.18)

    # --- MIDDLE: One real, unfiltered photo (~60% of 1350px height = 810px) ---
    photo_h = 810
    photo_w = content_w
    photo = cover_crop(Image.open(photo_path), photo_w, photo_h, focus_x=focus_x, focus_y=focus_y)
    canvas.paste(photo, (MARGIN_X, photo_y))

    # --- BOTTOM: 1-2 short lines of context, followed by photo credit and source ---
    context_y = photo_y + photo_h + 26  # y = 1058
    ctx_font, ctx_lines = fit_plain_text(
        draw,
        body,
        weight="Regular",
        max_size=31,
        min_size=23,
        max_width=content_w,
        max_lines=2,
        max_height=92,
        line_height_mult=1.32,
    )
    after_ctx = _draw_plain_lines(draw, ctx_lines, ctx_font, MARGIN_X, context_y, BODY_TEXT, line_height_mult=1.32)

    # Attribution (Photo credit + Source)
    attr_text = _format_attribution(photo_credit, source_line)
    footer_right = f"{slide_label}  ·  {HANDLE}" if slide_label else HANDLE
    meta_font = load_font("Medium", 20)
    right_w = draw.textlength(footer_right, font=meta_font)

    attr_y = max(after_ctx + 18, 1188)
    if attr_text:
        attr_font, attr_lines = fit_plain_text(
            draw,
            attr_text,
            weight="Medium",
            max_size=22,
            min_size=17,
            max_width=content_w,
            max_lines=2,
            max_height=64,
            line_height_mult=1.28,
        )
        _draw_plain_lines(draw, attr_lines, attr_font, MARGIN_X, attr_y, CREDIT_TEXT, line_height_mult=1.28)

    # Minimal subtle handle / slide indicator in bottom-right white margin
    draw.text((POST_W - MARGIN_X - right_w, POST_H - 54), footer_right, font=meta_font, fill=MUTED_TEXT)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, format="PNG", optimize=True)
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
) -> Path:
    """Render a 1080x1350 plain white editorial photo poster."""
    _ = style, tag  # kept for backward-compatible signature
    return _render_white_editorial_frame(
        photo_path=photo_path,
        headline=headline,
        body=body,
        photo_credit=photo_credit,
        source_line=source_line,
        out_path=out_path,
        slide_label="",
        focus_x=focus_x,
        focus_y=focus_y,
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
) -> list[Path]:
    """Render a 1080x1350 plain white editorial Carousel (Cover + Content slides + optional closing slide).

    Every photo slide strictly follows the 1080x1350 white layout:
    - Top: plain bold black left-aligned headline (max 2 lines)
    - Middle: one real unfiltered photo (~60% height)
    - Bottom: 1-2 short lines of context + photo credit and source
    """
    _ = style, tag  # kept for backward-compatible signature
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    total_slides = len(slides) + (2 if include_cta_slide else 1)
    rendered_paths: list[Path] = []

    # --- SLIDE 1: Cover ---
    p1 = out_root / "p1_s1.png"
    _render_white_editorial_frame(
        photo_path=cover_photo_path,
        headline=cover_headline,
        body=cover_body,
        photo_credit=cover_photo_credit,
        source_line=cover_source_line,
        out_path=p1,
        slide_label=f"1/{total_slides}",
        focus_x=focus_x,
        focus_y=focus_y,
    )
    rendered_paths.append(p1)

    # --- SLIDES 2..N: Content Slides ---
    for idx, sl in enumerate(slides, start=2):
        sl_photo = sl.get("photo_path")
        chosen_photo = (
            Path(str(sl_photo))
            if sl_photo and Path(str(sl_photo)).exists()
            else Path(str(cover_photo_path))
        )
        sl_credit = str(sl.get("photo_credit") or cover_photo_credit or "").strip()
        sl_source = str(sl.get("source_label") or cover_source_line or "").strip()
        ps = out_root / f"p1_s{idx}.png"
        _render_white_editorial_frame(
            photo_path=chosen_photo,
            headline=str(sl.get("headline") or ""),
            body=str(sl.get("body") or ""),
            photo_credit=sl_credit,
            source_line=sl_source,
            out_path=ps,
            slide_label=f"{idx}/{total_slides}",
            focus_x=focus_x,
            focus_y=focus_y,
        )
        rendered_paths.append(ps)

    if not include_cta_slide:
        return rendered_paths

    # --- FINAL SLIDE: Minimalist Plain White Discussion / Save & Share Slide ---
    cl = Image.new("RGB", (POST_W, POST_H), WHITE_BG)
    dl = ImageDraw.Draw(cl)
    content_w = POST_W - 2 * MARGIN_X

    ch_font, ch_lines = fit_plain_text(
        dl,
        cta_headline,
        weight="Bold",
        max_size=56,
        min_size=36,
        max_width=content_w,
        max_lines=3,
        max_height=260,
        line_height_mult=1.2,
    )
    after_h = _draw_plain_lines(dl, ch_lines, ch_font, MARGIN_X, 240, BLACK_TEXT, line_height_mult=1.2)
    dl.rectangle((MARGIN_X, after_h + 36, MARGIN_X + 120, after_h + 42), fill=BLACK_TEXT)

    notes = [
        "1. Is story ko save karein aur apne doston ke saath share karein.",
        "2. Apne sheher ki koi real NGO ya CSR story comment mein batayein.",
        f"3. Rozana real Indian impact stories ke liye {HANDLE} follow karein.",
    ]
    nf = load_font("Regular", 30)
    cur_y = after_h + 90
    for note in notes:
        _, nlines = fit_plain_text(dl, note, "Regular", 30, 24, content_w - 48, 2, line_height_mult=1.35)
        box_h = max(92, len(nlines) * 44 + 34)
        dl.rounded_rectangle((MARGIN_X, cur_y, POST_W - MARGIN_X, cur_y + box_h), radius=16, fill=CARD_TINT, outline=RULE_COLOR, width=2)
        _draw_plain_lines(dl, nlines, nf, MARGIN_X + 26, cur_y + 22, BODY_TEXT, line_height_mult=1.35)
        cur_y += box_h + 24

    attr_text = _format_attribution(cover_photo_credit, cover_source_line)
    if attr_text:
        af, alines = fit_plain_text(dl, attr_text, "Medium", 21, 17, content_w, 2, line_height_mult=1.25)
        _draw_plain_lines(dl, alines, af, MARGIN_X, POST_H - 132, CREDIT_TEXT, line_height_mult=1.25)

    mf = load_font("Medium", 20)
    footer_right = f"{total_slides}/{total_slides}  ·  {HANDLE}"
    rw = dl.textlength(footer_right, font=mf)
    dl.text((POST_W - MARGIN_X - rw, POST_H - 54), footer_right, font=mf, fill=MUTED_TEXT)

    plast = out_root / f"p1_s{total_slides}.png"
    cl.save(plast, format="PNG", optimize=True)
    rendered_paths.append(plast)
    return rendered_paths


def render_story_card(
    preview_image_path: str | Path,
    style: SeriesStyle,
    out_path: str | Path,
    pill_label: str = "NEW REEL",
    cta_text: str = "Profile par tap karke poori story dekhein",
) -> Path:
    """Render a clean 1080x1920 plain white Story card framing the Reel cover or Feed post."""
    _ = style
    canvas = Image.new("RGB", (STORY_W, STORY_H), WHITE_BG)
    draw = ImageDraw.Draw(canvas)

    # Top minimal label (inside Instagram safe zone)
    lf = load_font("Bold", 32)
    label = _strip_markup(pill_label).upper()
    lw = draw.textlength(label, font=lf)
    draw.text(((STORY_W - lw) / 2, 260), label, font=lf, fill=BLACK_TEXT)

    # Unfiltered preview image framed cleanly with white margins & thin hairline border
    preview = Image.open(preview_image_path).convert("RGB")
    pw, ph = preview.size
    max_card_w, max_card_h = 740, 1140
    scale = min(max_card_w / pw, max_card_h / ph)
    cw, ch = int(round(pw * scale)), int(round(ph * scale))
    card = preview.resize((cw, ch), Image.Resampling.LANCZOS)

    card_x = (STORY_W - cw) // 2
    card_y = 330
    draw.rectangle((card_x - 2, card_y - 2, card_x + cw + 2, card_y + ch + 2), outline=RULE_COLOR, width=2)
    canvas.paste(card, (card_x, card_y))

    # Bottom Hinglish CTA + handle
    cf, clines = fit_plain_text(draw, cta_text, "Bold", 36, 26, STORY_W - 140, 2, line_height_mult=1.25)
    cur_y = card_y + ch + 52
    for ln in clines:
        w_px = draw.textlength(ln, font=cf)
        draw.text(((STORY_W - w_px) / 2, cur_y), ln, font=cf, fill=BLACK_TEXT)
        cur_y += int(round(cf.size * 1.25))

    hf = load_font("Medium", 26)
    hw = draw.textlength(HANDLE, font=hf)
    draw.text(((STORY_W - hw) / 2, cur_y + 24), HANDLE, font=hf, fill=MUTED_TEXT)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, format="PNG", optimize=True)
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
    """Render a clean 1080x1920 white editorial afternoon interactive Story (zero unrelated stock backdrop)."""
    _ = style, photo_path  # unrelated stock backdrops disabled
    canvas = Image.new("RGB", (STORY_W, STORY_H), WHITE_BG)
    draw = ImageDraw.Draw(canvas)

    inner_x = 84
    inner_w = STORY_W - 2 * inner_x

    # Top minimal uppercase tag
    tf = load_font("Bold", 26)
    tag_text = _strip_markup(tag or "COMMUNITY").upper()
    draw.text((inner_x, 310), tag_text, font=tf, fill=CREDIT_TEXT)
    draw.rectangle((inner_x, 356, inner_x + 96, 362), fill=BLACK_TEXT)

    # Plain bold black left-aligned headline
    hl_font, hl_lines = fit_plain_text(draw, headline, "Bold", 58, 38, inner_w, 4, max_height=300, line_height_mult=1.2)
    after_hl = _draw_plain_lines(draw, hl_lines, hl_font, inner_x, 396, BLACK_TEXT, line_height_mult=1.2)

    cur_y = after_hl + 28
    if _strip_markup(subtext):
        sf, slines = fit_plain_text(draw, subtext, "Regular", 32, 24, inner_w, 3, max_height=150, line_height_mult=1.35)
        cur_y = _draw_plain_lines(draw, slines, sf, inner_x, cur_y, BODY_TEXT, line_height_mult=1.35) + 36
    else:
        cur_y += 24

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

    for idx, opt in enumerate(clean_opts):
        if cur_y > 1440:
            break
        badge = prefixes[idx] if idx < len(prefixes) else str(idx + 1)
        of, olines = fit_plain_text(draw, opt, "Medium", 31, 23, inner_w - 130, 2, line_height_mult=1.25)
        box_h = max(100, len(olines) * int(round(of.size * 1.25)) + 44)
        draw.rounded_rectangle(
            (inner_x, cur_y, inner_x + inner_w, cur_y + box_h),
            radius=20,
            fill=CARD_TINT,
            outline=RULE_COLOR,
            width=2,
        )
        bf = load_font("Bold", 26)
        bw = 56
        bh = 56
        bx = inner_x + 24
        by = cur_y + (box_h - bh) // 2
        draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=14, fill=BLACK_TEXT)
        bb = draw.textbbox((0, 0), badge, font=bf)
        btw = draw.textlength(badge, font=bf)
        draw.text((bx + (bw - btw) / 2, by + (bh - (bb[3] - bb[1])) / 2 - bb[1]), badge, font=bf, fill=WHITE_BG)

        tx = bx + bw + 26
        total_th = len(olines) * int(round(of.size * 1.25))
        ty = cur_y + max(16, (box_h - total_th) // 2)
        _draw_plain_lines(draw, olines, of, tx, ty, BLACK_TEXT, line_height_mult=1.25)
        cur_y += box_h + 22

    if _strip_markup(cta_text):
        cf = load_font("Medium", 28)
        draw.text((inner_x, 1560), _strip_markup(cta_text), font=cf, fill=CREDIT_TEXT)

    hf = load_font("Medium", 26)
    draw.text((inner_x, 1620), HANDLE, font=hf, fill=MUTED_TEXT)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, format="PNG", optimize=True)
    return out
