"""Data-driven VO-first Instagram/Facebook Reel renderer (1080x1920, 30 fps, H.264 + AAC).

Generalizes engine/reel1204.py to render any daily Reel from structured JSON data:
- Respects Instagram UI safe zones (nothing essential in top 250px or bottom 400px)
- Uses the weekday SeriesStyle colors (with automatic high-contrast fallback for bright gold panel)
- Supports both Pexels HD video clips and real photos (smooth Ken Burns push-in)
- Timed Hook card (frame 0), Lower-third name/source card, Animated number counters,
  Word-pop caption cards with accent keywords, and Animated end card
- Mixes VO + sidechain-ducked procedural music bed normalized to -15 LUFS (or music-only fallback)
- Extracts reel_cover.png at 1.0 s
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from automation.config import FONTS_DIR, HANDLE, SeriesStyle, hex_to_rgb, logo_path
from automation.music_beds import render_music_bed

W, H, FPS = 1080, 1920, 30
ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p", "-r", str(FPS)]


@dataclass
class ShotSpec:
    path: str
    is_photo: bool
    reel_start: float
    reel_end: float
    source_start: float = 0.0
    focus_x: float = 0.5
    pan_dx: float = 0.0


@dataclass
class PhraseSpec:
    text: str
    start: float
    end: float
    highlight_words: list[str] = field(default_factory=list)


@dataclass
class CounterSpec:
    start: float
    end: float
    value: str
    label: str


@dataclass
class ReelSpec:
    total_duration: float
    end_card_start: float
    tag_pill: str
    representative_label: str  # "" to hide when using real source visuals
    hook_lines: list[str]      # 1..2 short lines shown in first 2.0s (never repeated in subtitles)
    hook_end: float
    name_card_title: str
    name_card_subtitle: str
    name_card_window: tuple[float, float]
    counters: list[CounterSpec]
    phrases: list[PhraseSpec]
    shots: list[ShotSpec]
    music_bed_id: str
    end_credit: str
    vo_path: str | None = None
    vo_offset: float = 0.25
    cover_at: float = 1.0
    include_end_card: bool = False  # Owner rule: REMOVE the logo outro
    preserve_real_sound: bool = True  # Keep real footage audio when VO is omitted
    layout_id: str | None = None  # None/"auto" -> asset-aware rotating selection across all 8 approved layouts
    segment_key: str = "CHANGEMAKERS"
    headline: str = ""
    source_label: str = ""
    pip_photo_path: str | None = None
    pip_label: str = ""
    recent_layouts: list[str] = field(default_factory=list)


def _run(cmd: list[str], *, timeout: int = 90) -> None:
    import datetime as _dt
    import time as _time

    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%H:%M:%S")
    label = cmd[0] if cmd else "cmd"
    t0 = _time.monotonic()
    print(f"[reel_renderer {ts}Z] SHELL START {label} (timeout={timeout}s)", flush=True)
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=timeout, check=True)
    ts_end = _dt.datetime.now(_dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[reel_renderer {ts_end}Z] SHELL END {label} rc={res.returncode} in {_time.monotonic() - t0:.2f}s", flush=True)


def _font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS_DIR / f"Poppins-{weight}.ttf"), max(12, size))


def _ease(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1.0 - (1.0 - x) ** 3


def _vis(t: float, a: float, b: float, fin: float = 0.3, fout: float = 0.25) -> float:
    if b <= a:
        return 0.0
    return _ease((t - a) / max(fin, 0.01)) * (1.0 - _ease(max(0.0, (t - (b - fout)) / max(fout, 0.01))))


def _palette_for_reel(style: SeriesStyle) -> dict[str, Any]:
    """Ensure dark translucent overlay cards even on Sunday's Warm Gold series."""
    panel_rgb = hex_to_rgb(style.panel_hex)
    pill_rgb = hex_to_rgb(style.pill_hex)
    pill_text_rgb = hex_to_rgb(style.pill_text_hex)
    highlight_rgb = hex_to_rgb(style.highlight_hex)

    # Check luminance; if panel is bright (e.g. Sunday Warm Gold), use Deep Teal for video overlay boxes
    lum = 0.299 * panel_rgb[0] + 0.587 * panel_rgb[1] + 0.114 * panel_rgb[2]
    if lum > 155:
        overlay_rgb = (0, 91, 80)
        accent_rgb = (232, 176, 75)
        pill_fg = (15, 51, 51)
        end_bg = panel_rgb
        end_text = (6, 63, 57)
        end_accent = (255, 255, 255)
        end_pill_bg = (0, 91, 80)
        end_pill_fg = (255, 255, 255)
        end_logo = "on-gold"
    else:
        overlay_rgb = panel_rgb
        accent_rgb = pill_rgb
        pill_fg = pill_text_rgb
        end_bg = panel_rgb
        end_text = (255, 255, 255)
        end_accent = highlight_rgb
        end_pill_bg = pill_rgb
        end_pill_fg = pill_text_rgb
        end_logo = "white"

    return {
        "overlay_rgb": overlay_rgb,
        "accent_rgb": accent_rgb,
        "pill_fg": pill_fg,
        "end_bg": end_bg,
        "end_text": end_text,
        "end_accent": end_accent,
        "end_pill_bg": end_pill_bg,
        "end_pill_fg": end_pill_fg,
        "end_logo": end_logo,
    }


def _shadow_text(layer: Image.Image, draws: list[tuple[float, float, str, ImageFont.FreeTypeFont, tuple[int, int, int, int]]], blur: int = 8) -> Image.Image:
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    d = ImageDraw.Draw(layer)
    for x, y, t, f, c in draws:
        sd.text((x + 3, y + 5), t, font=f, fill=(0, 0, 0, min(190, c[3])))
    for x, y, t, f, c in draws:
        d.text((x, y), t, font=f, fill=c, stroke_width=3, stroke_fill=(0, 24, 20, min(160, c[3])))
    return Image.alpha_composite(sh.filter(ImageFilter.GaussianBlur(blur)), layer)


def _has_audio_stream(path: str | Path) -> bool:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
            ],
            stdin=subprocess.DEVNULL,
            timeout=15,
            text=True,
        )
        return "audio" in out.lower()
    except Exception:
        return False


def _render_shots(
    shots: list[ShotSpec],
    workdir: Path,
    end_start: float,
    preserve_audio: bool = False,
    target_w: int = W,
    target_h: int = H,
) -> tuple[Path, Path, bool]:
    # Ensure even dimensions for H.264 yuv420p
    tw = target_w - (target_w % 2)
    th = target_h - (target_h % 2)
    seg_dir = workdir / "seg"
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_files: list[Path] = []
    any_real_audio = preserve_audio and any((not s.is_photo) and _has_audio_stream(s.path) for s in shots)

    for i, s in enumerate(shots):
        dur = max(0.4, s.reel_end - s.reel_start)
        out = seg_dir / f"s{i:02d}.mp4"
        if s.is_photo:
            frames = max(1, int(round(dur * FPS)))
            sw, sh = tw * 2, th * 2
            vf = (
                f"scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},"
                f"zoompan=z='1.03+0.05*on/{frames}':x='(iw-iw/zoom)*{s.focus_x:.2f}':y='(ih-ih/zoom)*0.22':"
                f"d=1:s={tw}x{th}:fps={FPS},setsar=1,format=yuv420p"
            )
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-y", "-loop", "1", "-framerate", str(FPS),
                "-t", f"{dur:.3f}", "-i", s.path,
            ]
            if any_real_audio:
                cmd += [
                    "-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-map", "0:v:0", "-map", "1:a:0", "-vf", vf, *ENC, "-c:a", "aac", "-b:a", "128k",
                    "-shortest", "-t", f"{dur:.3f}", str(out),
                ]
            else:
                cmd += ["-vf", vf, *ENC, "-t", f"{dur:.3f}", str(out)]
            _run(cmd)
        else:
            pw = int(round(tw * 1.05))
            ph = int(round(th * 1.05))
            pw -= pw % 2
            ph -= ph % 2
            xexpr = f"max(0,min(iw-{tw},(iw-{tw})*{s.focus_x:.2f}+(iw*{s.pan_dx:.3f})*t/{dur:.3f}))"
            vf = (
                f"fps={FPS},scale={pw}:{ph}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={tw}:{th}:'{xexpr}':(ih-{th})/2,setsar=1,format=yuv420p"
            )
            has_a = any_real_audio and _has_audio_stream(s.path)
            if has_a:
                _run([
                    "ffmpeg", "-nostdin", "-v", "error", "-y", "-stream_loop", "-1",
                    "-ss", f"{s.source_start:.3f}", "-t", f"{dur:.3f}",
                    "-i", s.path, "-vf", vf, *ENC, "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                    "-t", f"{dur:.3f}", str(out),
                ])
            elif any_real_audio:
                _run([
                    "ffmpeg", "-nostdin", "-v", "error", "-y", "-stream_loop", "-1",
                    "-ss", f"{s.source_start:.3f}", "-t", f"{dur:.3f}",
                    "-i", s.path,
                    "-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-map", "0:v:0", "-map", "1:a:0", "-vf", vf, *ENC, "-c:a", "aac", "-b:a", "128k",
                    "-shortest", "-t", f"{dur:.3f}", str(out),
                ])
            else:
                _run([
                    "ffmpeg", "-nostdin", "-v", "error", "-y", "-stream_loop", "-1",
                    "-ss", f"{s.source_start:.3f}", "-t", f"{dur:.3f}",
                    "-i", s.path, "-an", "-vf", vf, *ENC, "-t", f"{dur:.3f}", str(out),
                ])
        seg_files.append(out)

    list_file = seg_dir / "list.txt"
    list_file.write_text("".join(f"file '{p}'\n" for p in seg_files), encoding="utf-8")
    picture = workdir / "picture.mp4"
    _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(picture)])

    lastframe = workdir / "lastframe.png"
    _run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, end_start - 0.1):.3f}",
        "-i", str(picture), "-frames:v", "1", str(lastframe),
    ])
    return picture, lastframe, any_real_audio


def _build_static_layer(spec: ReelSpec, pal: dict[str, Any], logo_white: Image.Image) -> Image.Image:
    _ = logo_white  # keep Reel clean without cluttered logo overlay
    a = np.zeros((H, W, 4), dtype=np.uint8)
    ys = np.arange(H)
    bot = np.clip((ys - 1060) / 860.0, 0, 1) ** 1.5 * 140
    top = np.clip((290 - ys) / 290.0, 0, 1) ** 1.5 * 85
    a[..., 3] = np.maximum(bot, top)[:, None]
    a[..., 0:3] = (12, 12, 12)
    img = Image.fromarray(a, "RGBA")
    d = ImageDraw.Draw(img)

    # Subtle top-left location/category pill below 250px Instagram safe zone
    if spec.tag_pill.strip():
        f = _font("Bold", 26)
        tag = spec.tag_pill.strip().upper()
        tw = d.textlength(tag, font=f)
        d.rounded_rectangle((64, 268, 64 + tw + 44, 322), radius=27, fill=(17, 17, 17, 185))
        tb = d.textbbox((0, 0), tag, font=f)
        d.text((86, 268 + (54 - (tb[3] - tb[1])) / 2 - tb[1]), tag, font=f, fill=(255, 255, 255, 255))

    return img


def _hook_layer(t: float, spec: ReelSpec, pal: dict[str, Any]) -> Image.Image:
    v = _vis(t, -1.0, spec.hook_end, 0.25, 0.28)
    al = int(255 * v)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    lines = [ln.strip() for ln in spec.hook_lines if ln.strip()][:4]
    if not lines:
        return layer

    # Fit each line inside 860px max width
    rendered: list[tuple[str, ImageFont.FreeTypeFont, tuple[int, int, int]]] = []
    for idx, text in enumerate(lines):
        is_primary = idx < 2
        max_sz = 96 if idx == 0 else (76 if idx == 1 else 46)
        min_sz = 46 if is_primary else 34
        weight = "Bold" if is_primary else "Medium"
        sz = max_sz
        f = _font(weight, sz)
        while sz > min_sz and d.textlength(text, font=f) > 840:
            sz -= 4
            f = _font(weight, sz)
        col = pal["accent_rgb"] if idx in (0, 3) else (255, 255, 255)
        rendered.append((text, f, col))

    row_heights = [int(f.size * 1.25) for _, f, _ in rendered]
    total_h = sum(row_heights)
    box_h = total_h + 90
    box_y = 660
    bw = 920
    d.rounded_rectangle(
        ((W - bw) // 2, box_y, (W + bw) // 2, box_y + box_h),
        radius=40,
        fill=pal["overlay_rgb"] + (int(215 * v),),
    )

    draws = []
    cur_y = box_y + 42
    for (tx, f, col), rh in zip(rendered, row_heights):
        draws.append(((W - d.textlength(tx, font=f)) / 2, cur_y, tx, f, col + (al,)))
        cur_y += rh
    return _shadow_text(layer, draws)


def _name_card_layer(t: float, spec: ReelSpec, pal: dict[str, Any]) -> Image.Image:
    a, b = spec.name_card_window
    inn = _ease((t - a) / 0.35)
    v = _vis(t, a, b, 0.35, 0.25)
    al = int(255 * v)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    t1, t2 = spec.name_card_title.strip(), spec.name_card_subtitle.strip()
    sz1, sz2 = 46, 32
    f1, f2 = _font("Bold", sz1), _font("Medium", sz2)
    while sz1 > 30 and d.textlength(t1, font=f1) > 840:
        sz1 -= 2
        f1 = _font("Bold", sz1)
    while sz2 > 24 and d.textlength(t2, font=f2) > 840:
        sz2 -= 2
        f2 = _font("Medium", sz2)

    w = min(W - 100, max(d.textlength(t1, font=f1), d.textlength(t2, font=f2)) + 90)
    x = 50 - int((w + 80) * (1.0 - inn))
    y = 1140
    d.rounded_rectangle((x, y, x + w, y + 156), radius=20, fill=pal["overlay_rgb"] + (int(228 * v),))
    d.rectangle((x, y, x + 10, y + 156), fill=pal["accent_rgb"] + (al,))
    d.text((x + 38, y + 20), t1, font=f1, fill=(255, 255, 255, al))
    d.text((x + 40, y + 92), t2, font=f2, fill=pal["accent_rgb"] + (al,))
    return layer


def _counter_layer(t: float, c: CounterSpec, pal: dict[str, Any]) -> Image.Image:
    inn = _ease((t - c.start) / 0.35)
    v = _vis(t, c.start, c.end)
    al = int(255 * v)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    cy = 435 - int(36 * (1.0 - inn))
    txt = c.value.strip()
    m = re.match(r"^([^\d]*)(\d+)(.*)$", txt)
    if m and "." not in txt and "," not in txt:
        prefix, num_s, suffix = m.groups()
        val = int(int(num_s) * _ease(min(1.0, (t - c.start) / 1.25)))
        txt = f"{prefix}{val}{suffix}"

    d.rounded_rectangle((120, cy - 34, W - 120, cy + 236), radius=36, fill=pal["overlay_rgb"] + (int(215 * v),))

    sz = 120
    f = _font("Bold", sz)
    while sz > 64 and d.textlength(txt, font=f) > 760:
        sz -= 6
        f = _font("Bold", sz)
    d.text(((W - d.textlength(txt, font=f)) / 2, cy - 10), txt, font=f, fill=pal["accent_rgb"] + (al,))

    lsz = 42
    f2 = _font("Medium", lsz)
    while lsz > 28 and d.textlength(c.label, font=f2) > 760:
        lsz -= 2
        f2 = _font("Medium", lsz)
    d.text(((W - d.textlength(c.label, font=f2)) / 2, cy + 148), c.label, font=f2, fill=(255, 255, 255, al))
    return layer


def _caption_layer(t: float, ph: PhraseSpec, pal: dict[str, Any]) -> Image.Image:
    p = _ease((t - ph.start) / 0.22)
    al = int(255 * _vis(t, ph.start, ph.end, 0.18, 0.14))
    f = _font("Bold", int(70 * (0.90 + 0.10 * p)))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    toks = ph.text.split()
    if not toks:
        return layer
    lines: list[list[str]] = []
    cur: list[str] = []
    for w in toks:
        if cur and d.textlength(" ".join(cur + [w]), font=f) > W - 170:
            lines.append(cur)
            cur = [w]
        else:
            cur.append(w)
    lines.append(cur)

    lh = int(f.size * 1.22)
    # Keep captions well above bottom 400px Instagram UI safe zone (center around y=1320)
    y0 = 1320 - (len(lines) - 1) * lh // 2 + int(18 * (1.0 - p))
    bw = min(W - 80, max(d.textlength(" ".join(ln), font=f) for ln in lines) + 76)
    ov = pal["overlay_rgb"]
    d.rounded_rectangle(
        ((W - bw) / 2, y0 - 20, (W + bw) / 2, y0 + len(lines) * lh + 14),
        radius=28,
        fill=(max(0, ov[0] - 10), max(0, ov[1] - 18), max(0, ov[2] - 18), int(al * 0.78)),
    )

    hi_set = {re.sub(r"[^\w%₹]+", "", w).lower() for w in ph.highlight_words}
    draws = []
    for li, ln in enumerate(lines):
        x = (W - d.textlength(" ".join(ln), font=f)) / 2
        for w in ln:
            clean = re.sub(r"[^\w%₹]+", "", w).lower()
            col = pal["accent_rgb"] if clean in hi_set else (255, 255, 255)
            draws.append((x, y0 + li * lh, w, f, col + (al,)))
            x += d.textlength(w + " ", font=f)
    return _shadow_text(layer, draws)


def _end_frame(t: float, bg: Image.Image, spec: ReelSpec, pal: dict[str, Any], end_logo: Image.Image) -> Image.Image:
    e = t - spec.end_card_start
    img = bg.copy()
    top = int(H * (1.0 - _ease(e / 0.45)))
    panel = Image.new("RGBA", (W, H), pal["end_bg"] + (255,))
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rectangle((0, top, W, H), fill=255)
    img.paste(panel, (0, 0), mask)
    if top > 0:
        ImageDraw.Draw(img).rectangle((0, max(0, top - 10), W, top), fill=pal["end_pill_bg"] + (255,))

    d = ImageDraw.Draw(img)
    lp = _ease((e - 0.25) / 0.45)
    if lp > 0:
        lw = int(760 * (0.86 + 0.14 * lp))
        lh = int(round(end_logo.height * lw / end_logo.width))
        a = np.array(end_logo.resize((lw, lh), Image.Resampling.LANCZOS))
        a[..., 3] = (a[..., 3] * lp).astype(np.uint8)
        img.alpha_composite(Image.fromarray(a, "RGBA"), ((W - lw) // 2, 660 - int(28 * (1.0 - lp))))

    for k, (txt, col, y) in enumerate((("Good news,", pal["end_text"], 900), ("every day.", pal["end_accent"], 985))):
        p = _ease((e - 0.55 - 0.14 * k) / 0.35)
        if p > 0:
            f = _font("Bold", 66)
            d.text(((W - d.textlength(txt, font=f)) / 2, y + int(18 * (1.0 - p))), txt, font=f, fill=col + (int(255 * p),))

    p = _ease((e - 0.85) / 0.35)
    if p > 0:
        f = _font("Medium", 40)
        txt = f"Follow {HANDLE}"
        tw = d.textlength(txt, font=f)
        d.rounded_rectangle(
            ((W - tw) / 2 - 42, 1130, (W + tw) / 2 + 42, 1216),
            radius=43,
            fill=pal["end_pill_bg"] + (int(255 * p),),
        )
        d.text(((W - tw) / 2, 1146), txt, font=f, fill=pal["end_pill_fg"] + (int(255 * p),))

    p = _ease((e - 1.05) / 0.35)
    if p > 0 and spec.end_credit:
        f = _font("Light", 26)
        d.text(
            ((W - d.textlength(spec.end_credit, font=f)) / 2, 1420),
            spec.end_credit,
            font=f,
            fill=pal["end_text"] + (int(200 * p),),
        )
    return img


def _render_overlay(spec: ReelSpec, pal: dict[str, Any], lastframe: Path, workdir: Path) -> Path:
    logo_white = Image.open(logo_path("white")).convert("RGBA")
    end_logo = Image.open(logo_path(pal["end_logo"])).convert("RGBA") if spec.include_end_card else logo_white
    base = _build_static_layer(spec, pal, logo_white)
    bg = Image.open(lastframe).convert("RGBA")

    overlay_mov = workdir / "overlay.mov"
    total_frames = round(spec.total_duration * FPS)
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba",
            "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "qtrle", str(overlay_mov),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        for k in range(total_frames):
            t = k / FPS
            if spec.include_end_card and t >= spec.end_card_start:
                proc.stdin.write(_end_frame(t, bg, spec, pal, end_logo).tobytes())
                continue
            img = base.copy()
            if 0.0 <= t < spec.hook_end:
                img = Image.alpha_composite(img, _hook_layer(t, spec, pal))
            if spec.name_card_window[0] <= t < spec.name_card_window[1]:
                img = Image.alpha_composite(img, _name_card_layer(t, spec, pal))
            for c in spec.counters:
                if c.start <= t < c.end:
                    img = Image.alpha_composite(img, _counter_layer(t, c, pal))
            # Never show subtitles during the opening hook (prevents repeating headline in subtitles)
            if t >= spec.hook_end:
                for ph in spec.phrases:
                    if ph.start <= t < ph.end:
                        img = Image.alpha_composite(img, _caption_layer(t, ph, pal))
            proc.stdin.write(img.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait(timeout=90)
        if rc != 0:
            raise RuntimeError(f"ffmpeg overlay encode failed with code {rc}")
    return overlay_mov


def _mix_audio(spec: ReelSpec, workdir: Path, picture_path: Path | None = None, has_real_audio: bool = False) -> Path:
    bed_wav = workdir / "bed.wav"
    dur = float(spec.total_duration)
    render_music_bed(spec.music_bed_id, dur + 2.0, bed_wav)
    audio_m4a = workdir / "audio.m4a"
    fade_d = min(0.85, max(0.35, dur * 0.04))
    fade_st = max(0.2, dur - fade_d)

    if spec.vo_path and Path(spec.vo_path).exists():
        ms = int(spec.vo_offset * 1000)
        # IMPORTANT: loudnorm upsamples internally to 192kHz and buffers frames.
        # Always resample back to 48kHz + asetpts=PTS-STARTPTS + apad/atrim BEFORE asplit & sidechaincompress
        # so amix never truncates the audio stream early or leaves a silent pause at the end.
        fc = (
            f"[0:a]aresample=48000,adelay={ms}|{ms},loudnorm=I=-16:TP=-2,"
            f"aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"asplit=2[vo][sc];"
            f"[1:a]aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"volume=0.28,afade=t=out:st={fade_st:.3f}:d={fade_d:.3f}[bed];"
            f"[bed][sc]sidechaincompress=threshold=0.03:ratio=5:attack=20:release=350[duck];"
            f"[vo][duck]amix=inputs=2:duration=first:normalize=0,"
            f"alimiter=limit=0.92,aresample=48000,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={max(0.2, dur - 0.35):.3f}:d=0.35"
        )
        _run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(spec.vo_path), "-i", str(bed_wav),
            "-filter_complex", fc, "-t", f"{dur:.3f}", "-ac", "2", "-ar", "48000",
            "-c:a", "aac", "-b:a", "192k", str(audio_m4a),
        ])
    elif has_real_audio and picture_path and picture_path.exists():
        # Optional VO omitted: blend authentic footage sound cleanly with subtle licensed/procedural music bed
        fc = (
            f"[0:a]aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,volume=0.95[real];"
            f"[1:a]aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,volume=0.22[bed];"
            f"[real][bed]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-15:TP=-1.5,"
            f"aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={fade_st:.3f}:d={fade_d:.3f}"
        )
        _run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(picture_path), "-i", str(bed_wav),
            "-filter_complex", fc, "-t", f"{dur:.3f}", "-ac", "2", "-ar", "48000",
            "-c:a", "aac", "-b:a", "192k", str(audio_m4a),
        ])
    else:
        fc = (
            f"[0:a]aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"loudnorm=I=-15:TP=-1.5,aresample=48000,apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},"
            f"asetpts=PTS-STARTPTS,afade=t=out:st={fade_st:.3f}:d={fade_d:.3f}"
        )
        _run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(bed_wav),
            "-filter_complex", fc, "-t", f"{dur:.3f}", "-ac", "2", "-ar", "48000",
            "-c:a", "aac", "-b:a", "192k", str(audio_m4a),
        ])
    return audio_m4a


def _render_layout_overlay(spec: ReelSpec, layout_key: str, workdir: Path) -> Path:
    """Render 30fps RGBA overlay stream for any of the 8 approved Reel layouts."""
    from automation.reel_layouts import build_layout_static_frame, draw_layout_dynamic_overlay

    headline = (spec.headline or " ".join(spec.hook_lines) or spec.name_card_title or "Real Stories. Real India.").strip()
    metric_val = spec.counters[0].value if spec.counters else ""
    metric_lbl = spec.counters[0].label if spec.counters else ""
    base = build_layout_static_frame(
        layout_key=layout_key,
        segment_key=spec.segment_key or "CHANGEMAKERS",
        headline=headline,
        location_label=spec.tag_pill,
        source_label=spec.source_label or spec.end_credit,
        shots=spec.shots,
        pip_photo_path=spec.pip_photo_path,
        pip_label=spec.pip_label,
        primary_metric_value=metric_val,
        primary_metric_label=metric_lbl,
    )

    overlay_mov = workdir / "overlay.mov"
    total_frames = round(spec.total_duration * FPS)
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba",
            "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "qtrle", str(overlay_mov),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        for k in range(total_frames):
            t = k / FPS
            frame = base.copy()
            draw_layout_dynamic_overlay(
                frame,
                t=t,
                layout_key=layout_key,
                segment_key=spec.segment_key or "CHANGEMAKERS",
                hook_lines=spec.hook_lines,
                hook_end=spec.hook_end,
                phrases=spec.phrases,
                counters=spec.counters,
            )
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait(timeout=120)
        if rc != 0:
            raise RuntimeError(f"ffmpeg layout overlay encode failed with code {rc}")
    return overlay_mov


def render_reel(
    spec: ReelSpec,
    style: SeriesStyle,
    out_mp4: str | Path,
    out_cover_png: str | Path,
) -> tuple[Path, Path]:
    """Render the complete 9:16 Reel MP4 using the 8-layout rotating system (no logo outro)."""
    from automation.reel_layouts import REEL_LAYOUTS, select_reel_layout

    out_video = Path(out_mp4)
    out_cover = Path(out_cover_png)
    out_video.parent.mkdir(parents=True, exist_ok=True)
    out_cover.parent.mkdir(parents=True, exist_ok=True)

    # Resolve asset-aware rotating layout from the 8 approved templates
    if spec.layout_id and spec.layout_id in REEL_LAYOUTS:
        chosen_key = spec.layout_id
        print(f"[reel_renderer] Using explicit Reel layout '{chosen_key}' ({REEL_LAYOUTS[chosen_key].display_name})", flush=True)
    else:
        chosen_key, reason = select_reel_layout(
            shots=spec.shots,
            segment_key=spec.segment_key or "CHANGEMAKERS",
            category=getattr(style, "name", ""),
            has_counters=bool(spec.counters),
            recent_layouts=spec.recent_layouts,
        )
        spec.layout_id = chosen_key
        print(f"[reel_renderer] {reason}", flush=True)

    layout = REEL_LAYOUTS[chosen_key]
    vx, vy, vw, vh = layout.video_box

    with tempfile.TemporaryDirectory(prefix="impactstory_reel_") as td:
        workdir = Path(td)
        keep_real_audio = (not spec.vo_path) and spec.preserve_real_sound
        picture, _lastframe, has_real_audio = _render_shots(
            spec.shots,
            workdir,
            spec.end_card_start,
            preserve_audio=keep_real_audio,
            target_w=vw,
            target_h=vh,
        )
        overlay = _render_layout_overlay(spec, chosen_key, workdir)
        audio = _mix_audio(spec, workdir, picture_path=picture, has_real_audio=has_real_audio)

        if layout.blur_backdrop:
            # Ambient dark-blurred backdrop + sharp moving cinema card at (vx, vy) + studio RGBA overlay
            fc = (
                f"[0:v]split=2[bgraw][fg];"
                f"[bgraw]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                f"boxblur=24:2,eq=brightness=-0.22:saturation=0.85[bg];"
                f"[bg][fg]overlay={vx}:{vy}:shortest=1[stage];"
                f"[stage][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
            )
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-y",
                "-i", str(picture), "-i", str(overlay), "-i", str(audio),
                "-filter_complex", fc,
                "-map", "[v]", "-map", "2:a",
                *ENC, "-c:a", "copy", "-movflags", "+faststart",
                "-t", f"{spec.total_duration:.2f}", str(out_video),
            ]
        elif (vx, vy, vw, vh) == (0, 0, W, H):
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-y",
                "-i", str(picture), "-i", str(overlay), "-i", str(audio),
                "-filter_complex", "[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v]",
                "-map", "[v]", "-map", "2:a",
                *ENC, "-c:a", "copy", "-movflags", "+faststart",
                "-t", f"{spec.total_duration:.2f}", str(out_video),
            ]
        else:
            r, g, b = layout.backdrop_rgb
            bg_hex = f"0x{r:02x}{g:02x}{b:02x}"
            fc = (
                f"color=c={bg_hex}:s={W}x{H}:r={FPS}:d={spec.total_duration + 0.5:.2f}[bg];"
                f"[bg][0:v]overlay={vx}:{vy}:shortest=1[stage];"
                f"[stage][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
            )
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-y",
                "-i", str(picture), "-i", str(overlay), "-i", str(audio),
                "-filter_complex", fc,
                "-map", "[v]", "-map", "2:a",
                *ENC, "-c:a", "copy", "-movflags", "+faststart",
                "-t", f"{spec.total_duration:.2f}", str(out_video),
            ]
        _run(cmd)

        cover_ts = min(max(0.2, spec.cover_at), max(0.3, spec.hook_end - 0.3))
        _run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{cover_ts:.2f}",
            "-i", str(out_video), "-frames:v", "1", str(out_cover),
        ])

    return out_video, out_cover


def probe_video_qc(mp4_path: str | Path) -> dict[str, Any]:
    """Return duration, audio duration sync, resolution, fps, and size metadata for QC."""
    p = Path(mp4_path)
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration,size:stream=width,height,r_frame_rate,codec_type,duration",
            "-of", "json", str(p),
        ],
        stdin=subprocess.DEVNULL,
        timeout=30,
        text=True,
    )
    info = json.loads(out)
    v_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
    vid_dur = round(float(v_stream.get("duration") or info.get("format", {}).get("duration", 0.0)), 2)
    aud_dur = round(float(a_stream.get("duration") or 0.0), 2) if a_stream else 0.0
    return {
        "duration_s": round(float(info.get("format", {}).get("duration", 0.0)), 2),
        "video_duration_s": vid_dur,
        "audio_duration_s": aud_dur,
        "audio_sync_ok": bool(a_stream) and abs(vid_dur - aud_dur) <= 0.25,
        "size_mb": round(int(info.get("format", {}).get("size", 0)) / (1024 * 1024), 2),
        "width": v_stream.get("width"),
        "height": v_stream.get("height"),
        "fps": v_stream.get("r_frame_rate"),
        "has_audio": bool(a_stream),
    }
