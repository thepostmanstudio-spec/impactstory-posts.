"""3 Dec 2026 Reel: India's boxers at the World Boxing Cup Finals, Tashkent (12 medals sure, 4 women in gold bouts).
Pexels clips (no identifiable faces) + animated captions/counter/name card + baked anthem bed (engine/anthem_bed.py).
No voiceover: ElevenLabs hosts unreachable from the build sandbox. usage: python3 engine/reel1203.py [shots] [overlay] [audio] [final]
"""
import os
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

R = "/home/claude/reel1203"
RAW = f"{R}/raw"
SEG = f"{R}/seg"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = f"{REPO}/engine/fonts"
W, H, FPS = 1080, 1920, 30
TEAL, GOLD, WHITE = (0, 91, 80), (232, 176, 75), (255, 255, 255)
ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(FPS)]
os.makedirs(SEG, exist_ok=True)

END_START, TOTAL = 19.6, 23.5

# [clip, source start, reel start, reel end, focus x 0..1, pan dx]
SHOTS = [
    ["px_15890622", 0.5, 0.0, 2.8, 0.50, 0.0],     # tricolour on a tall flagpole, portrait
    ["px_9944602", 1.0, 2.8, 5.4, 0.35, 0.0],      # glove dropped by the ring corner (framed to exclude branded shoe; face appears only after 6 s)
    ["px_7986046", 0.5, 5.4, 8.2, 0.50, 0.0],      # gloves on gym floor
    ["px_9945087", 0.2, 8.2, 11.4, 0.45, 0.02],    # glove over a blue ring floor (stop before the shoe at ~4 s)
    ["px_15890622", 5.5, 11.4, 14.6, 0.50, 0.0],   # tricolour, later section
    ["px_9945087", 8.5, 14.6, 17.8, 0.50, 0.0],    # gloves at rest on the ring floor
    ["px_15157907", 9.0, 17.8, TOTAL, 0.50, 0.0],  # schoolboys waving the tricolour (end card wipes over)
]

GAMMA = {"px_9944602": 1.35, "px_9945087": 1.2}  # lift murky ring shots

# text chunks: (words, start, end, gold words)
PHRASES = [
    ("Three of them won their semi-finals 5-0", 11.5, 14.5, {"5-0"}),
    ("On 3 December, they box for gold", 14.7, 17.7, {"gold"}),
    ("Cheer them on, India!", 17.9, 19.5, {"India!"}),
]
HOOK = (0.0, 2.8)
NAME = (3.0, 5.3)
COUNTERS = [(5.5, 8.1, "12", "medals sure for India")]
WIN = (8.3, 11.3)


def run(cmd):
    subprocess.run(cmd, check=True)


def font(w, s):
    return ImageFont.truetype(f"{FONTS}/Poppins-{w}.ttf", s)


def ease(x):
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def vis(t, a, b, fin=0.3, fout=0.25):
    return ease((t - a) / fin) * (1 - ease(max(0, (t - (b - fout)) / fout)))


def render_shots():
    files = []
    for i, (clip, ss, a, b, fx, dx) in enumerate(SHOTS):
        dur = b - a
        out = f"{SEG}/s{i:02d}.mp4"
        xexpr = f"max(0,min(iw-{W},(iw-{W})*{fx}+(iw*{dx})*t/{dur:.3f}))"
        if clip.startswith("ph_"):
            # cover 1080x1920, slow push-in (scale 1.06 -> 1.14) + gentle pan
            vf = (f"scale={W*2}:{H*2}:force_original_aspect_ratio=increase,crop={W*2}:{H*2},"
                  f"zoompan=z='1.06+0.08*on/{int(dur*FPS)}':x='(iw-iw/zoom)*{fx}':y='(ih-ih/zoom)/2':"
                  f"d=1:s={W}x{H}:fps={FPS},eq=saturation=1.05:contrast=1.03,setsar=1,format=yuv420p")
            run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}",
                 "-i", f"{RAW}/{clip}.jpg", "-vf", vf, *ENC, "-t", f"{dur:.3f}", out])
        else:
            g = GAMMA.get(clip, 1.0)
            vf = (f"fps={FPS},scale=1134:2016:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H}:'{xexpr}':(ih-{H})/2,"
                  f"eq=saturation=1.08:contrast=1.03:gamma={g},setsar=1,format=yuv420p")
            run(["ffmpeg", "-v", "error", "-y", "-ss", str(ss), "-t", f"{dur:.3f}", "-i", f"{RAW}/{clip}.mp4", "-an",
                 "-vf", vf, *ENC, "-t", f"{dur:.3f}", out])
        files.append(out)
    with open(f"{SEG}/list.txt", "w") as f:
        f.writelines(f"file '{p}'\n" for p in files)
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", f"{SEG}/list.txt", "-c", "copy",
         f"{R}/picture.mp4"])
    run(["ffmpeg", "-v", "error", "-y", "-ss", str(END_START), "-i", f"{R}/picture.mp4", "-frames:v", "1",
         f"{R}/lastframe.png"])


LOGO = Image.open(f"{REPO}/assets/logos/theimpactstory_horizontal_white.png").convert("RGBA")


def logo(width):
    return LOGO.resize((width, int(LOGO.height * width / LOGO.width)), Image.LANCZOS)


def static_layer():
    a = np.zeros((H, W, 4), dtype=np.uint8)
    ys = np.arange(H)
    bot = np.clip((ys - 1000) / 920, 0, 1) ** 1.5 * 130
    top = np.clip((300 - ys) / 300, 0, 1) ** 1.5 * 95
    a[..., 3] = np.maximum(bot, top)[:, None]
    a[..., 0:3] = (0, 35, 30)
    img = Image.fromarray(a, "RGBA")
    d = ImageDraw.Draw(img)
    f = font("Bold", 30)
    t = "BIG NEWS"
    tw = d.textlength(t, font=f)
    d.rounded_rectangle((64, 268, 64 + tw + 48, 328), radius=30, fill=GOLD)
    d.text((88, 276), t, font=f, fill=TEAL)
    fr = font("Medium", 24)
    label = "Representative footage"
    rw = d.textlength(label, font=fr)
    d.rounded_rectangle((60, 342, 60 + rw + 24, 378), radius=18, fill=(0, 0, 0, 120))
    d.text((72, 345), label, font=fr, fill=(240, 244, 242))
    lg = logo(250)
    d.rounded_rectangle((W - 250 - 84, 258, W - 44, 272 + lg.height + 14), radius=26, fill=(0, 0, 0, 110))
    img.alpha_composite(lg, (W - 250 - 64, 272))
    return img


def shadow_text(layer, draws, blur=8):
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    d = ImageDraw.Draw(layer)
    for x, y, t, f, c in draws:
        sd.text((x + 3, y + 5), t, font=f, fill=(0, 0, 0, min(190, c[3])))
    for x, y, t, f, c in draws:
        d.text((x, y), t, font=f, fill=c, stroke_width=3, stroke_fill=(0, 30, 25, min(160, c[3])))
    return Image.alpha_composite(sh.filter(ImageFilter.GaussianBlur(blur)), layer)


def caption(t, words, a, b, gold):
    p = ease((t - a) / 0.25)
    al = int(255 * vis(t, a, b, 0.2, 0.15))
    f = font("Bold", int(78 * (0.88 + 0.12 * p)))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    toks = words.split()
    lines, cur = [], []
    for w in toks:
        if cur and d.textlength(" ".join(cur + [w]), font=f) > W - 170:
            lines.append(cur)
            cur = [w]
        else:
            cur.append(w)
    lines.append(cur)
    lh = int(f.size * 1.2)
    y0 = 1260 - (len(lines) - 1) * lh // 2 + int(20 * (1 - p))
    bw = max(d.textlength(" ".join(ln), font=f) for ln in lines) + 80
    d.rounded_rectangle(((W - bw) / 2, y0 - 22, (W + bw) / 2, y0 + len(lines) * lh + 14), radius=28,
                        fill=(0, 60, 52, int(al * 0.72)))
    draws = []
    for li, ln in enumerate(lines):
        x = (W - d.textlength(" ".join(ln), font=f)) / 2
        for w in ln:
            draws.append((x, y0 + li * lh, w, f, (GOLD if w in gold else WHITE) + (al,)))
            x += d.textlength(w + " ", font=f)
    return shadow_text(layer, draws)


def hook(t):
    a, b = HOOK
    v = vis(t, a - 1, b, 0.25, 0.3)
    al = int(255 * v)
    s = 1.0
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    y = 640
    bw = int(920 * s)
    d.rounded_rectangle(((W - bw) // 2, y - 50, (W + bw) // 2, y + int(480 * s)), radius=40,
                        fill=(0, 91, 80, int(210 * v)))
    rows = [("12 MEDALS.", font("Bold", int(112 * s)), GOLD, 0),
            ("4 GOLD FIGHTS.", font("Bold", int(96 * s)), WHITE, int(140 * s)),
            ("India's women boxers", font("Medium", int(50 * s)), WHITE, int(290 * s)),
            ("are going for gold", font("Medium", int(50 * s)), GOLD, int(360 * s))]
    draws = [((W - d.textlength(tx, font=f)) / 2, y + dy, tx, f, c + (al,)) for tx, f, c, dy in rows]
    return shadow_text(layer, draws)


def name_card(t):
    a, b = NAME
    inn = ease((t - a) / 0.35)
    v = vis(t, a, b, 0.35, 0.25)
    al = int(255 * v)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    f1, f2 = font("Bold", 58), font("Medium", 34)
    t1, t2 = "World Boxing Cup Finals", "Tashkent, Uzbekistan · 2026"
    w = max(d.textlength(t1, font=f1), d.textlength(t2, font=f2)) + 90
    x = 50 - int((w + 80) * (1 - inn))
    y = 1180
    d.rounded_rectangle((x, y, x + w, y + 160), radius=20, fill=(0, 91, 80, int(228 * v)))
    d.rectangle((x, y, x + 10, y + 160), fill=GOLD + (al,))
    d.text((x + 40, y + 16), t1, font=f1, fill=WHITE + (al,))
    d.text((x + 42, y + 98), t2, font=f2, fill=GOLD + (al,))
    return layer


def counter(t, c):
    a, b, txt, label = c
    inn = ease((t - a) / 0.35)
    v = vis(t, a, b)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    cy = 560 - int(40 * (1 - inn))
    if txt.isdigit():
        txt = str(int(int(txt) * ease(min(1, (t - a) / 1.4))))
    d.rounded_rectangle((160, cy - 40, W - 160, cy + 250), radius=36, fill=(0, 91, 80, int(215 * v)))
    f = font("Bold", 130)
    d.text(((W - d.textlength(txt, font=f)) / 2, cy - 20), txt, font=f, fill=GOLD + (int(255 * v),))
    f2 = font("Medium", 44)
    d.text(((W - d.textlength(label, font=f2)) / 2, cy + 150), label, font=f2, fill=WHITE + (int(255 * v),))
    return layer


def win_card(t):
    a, b = WIN
    v = vis(t, a, b, 0.3, 0.25)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    y = 470
    d.rounded_rectangle((90, y - 40, W - 90, y + 610), radius=36, fill=(0, 91, 80, int(225 * v)))
    hf = font("Bold", 40)
    tx = "IN THE GOLD-MEDAL BOUTS"
    d.text(((W - d.textlength(tx, font=hf)) / 2, y), tx, font=hf, fill=GOLD + (int(255 * v),))
    rows = [("Jyoti Gulia", "48 kg"), ("Poonam", "54 kg"), ("Saneh", "65 kg"), ("Alfiya Pathan", "80+ kg")]
    for k, (nm, wt) in enumerate(rows):
        p = vis(t, a + 0.25 + 0.3 * k, b, 0.3, 0.25)
        yy = y + 90 + k * 125 + int(25 * (1 - ease((t - a - 0.25 - 0.3 * k) / 0.3)))
        al = int(255 * p)
        d.text((150, yy), nm, font=font("Bold", 62), fill=WHITE + (al,))
        f2 = font("Medium", 44)
        d.text((W - 150 - d.textlength(wt, font=f2), yy + 12), wt, font=f2, fill=GOLD + (al,))
    return layer


def end_frame(t, bg):
    e = t - END_START
    img = bg.copy()
    top = int(H * (1 - ease(e / 0.5)))
    panel = Image.new("RGBA", (W, H), TEAL + (255,))
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rectangle((0, top, W, H), fill=255)
    img.paste(panel, (0, 0), mask)
    if top > 0:
        ImageDraw.Draw(img).rectangle((0, top - 10, W, top), fill=GOLD)
    d = ImageDraw.Draw(img)
    lp = ease((e - 0.35) / 0.5)
    if lp > 0:
        lw = int(800 * (0.85 + 0.15 * lp))
        a = np.array(logo(lw))
        a[..., 3] = (a[..., 3] * lp).astype(np.uint8)
        img.alpha_composite(Image.fromarray(a, "RGBA"), ((W - lw) // 2, 650 - int(30 * (1 - lp))))
    for k, (txt, col, y) in enumerate((("Good news,", WHITE, 900), ("every day.", GOLD, 985))):
        p = ease((e - 0.7 - 0.15 * k) / 0.4)
        if p > 0:
            f = font("Bold", 66)
            d.text(((W - d.textlength(txt, font=f)) / 2, y + int(20 * (1 - p))), txt, font=f,
                   fill=col + (int(255 * p),))
    p = ease((e - 1.0) / 0.4)
    if p > 0:
        f = font("Medium", 42)
        txt = "Follow @theimpactstory"
        tw = d.textlength(txt, font=f)
        d.rounded_rectangle(((W - tw) / 2 - 40, 1130, (W + tw) / 2 + 40, 1216), radius=43, fill=GOLD + (int(255 * p),))
        d.text(((W - tw) / 2, 1146), txt, font=f, fill=TEAL + (int(255 * p),))
    p = ease((e - 1.3) / 0.4)
    if p > 0:
        f = font("Light", 28)
        txt = "Footage: Pexels · representative, not of the boxers named"
        d.text(((W - d.textlength(txt, font=f)) / 2, 1440), txt, font=f, fill=(190, 222, 215, int(255 * p)))
    return img


def overlay_stream():
    base = static_layer()
    bg = Image.open(f"{R}/lastframe.png").convert("RGBA")
    n = round(TOTAL * FPS)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{H}",
                             "-r", str(FPS), "-i", "-", "-c:v", "qtrle", f"{R}/overlay.mov"], stdin=subprocess.PIPE)
    for k in range(n):
        t = k / FPS
        if t >= END_START:
            proc.stdin.write(end_frame(t, bg).tobytes())
            continue
        img = base.copy()
        if HOOK[0] <= t < HOOK[1]:
            img = Image.alpha_composite(img, hook(t))
        if NAME[0] <= t < NAME[1]:
            img = Image.alpha_composite(img, name_card(t))
        for c in COUNTERS:
            if c[0] <= t < c[1]:
                img = Image.alpha_composite(img, counter(t, c))
        if WIN[0] <= t < WIN[1]:
            img = Image.alpha_composite(img, win_card(t))
        for words, a, b, gold in PHRASES:
            if a <= t < b:
                img = Image.alpha_composite(img, caption(t, words, a, b, gold))
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()


def mix_audio():
    subprocess.run(["python3", f"{REPO}/engine/anthem_bed.py", str(TOTAL + 1)], cwd=R, check=True)
    run(["ffmpeg", "-v", "error", "-y", "-i", f"{R}/anthem.wav", "-af",
         f"volume=0.9,loudnorm=I=-15:TP=-1.5,alimiter=limit=0.7:level=false,aresample=48000,afade=t=in:d=0.4,atrim=0:{TOTAL:.2f},"
         f"afade=t=out:st={TOTAL - 1.6:.2f}:d=1.6", "-c:a", "aac", "-b:a", "192k", f"{R}/audio.m4a"])


def final():
    out = f"{R}/reel.mp4"
    run(["ffmpeg", "-v", "error", "-y", "-i", f"{R}/picture.mp4", "-i", f"{R}/overlay.mov", "-i", f"{R}/audio.m4a",
         "-filter_complex", "[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v]", "-map", "[v]", "-map", "2:a",
         *ENC, "-c:a", "copy", "-movflags", "+faststart", "-t", f"{TOTAL:.2f}", out])


if __name__ == "__main__":
    steps = sys.argv[1:] or ["shots", "overlay", "audio", "final"]
    for s, fn in (("shots", render_shots), ("overlay", overlay_stream), ("audio", mix_audio), ("final", final)):
        if s in steps:
            fn()
