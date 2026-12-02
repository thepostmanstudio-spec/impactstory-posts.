"""Proud, driving sports bed: 112 bpm in D, I-V-vi-IV power-piano stabs + kick/clap + low strings pad.
Written note by note (no AI). usage: python3 anthem_bed.py <seconds>  -> anthem.wav in cwd"""
import sys
import numpy as np
from scipy.io import wavfile
from scipy.signal import fftconvolve

SR = 44100
DUR = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
BPM = 112
beat = 60 / BPM
rng = np.random.default_rng(1203)


def midi(n):
    return 440 * 2 ** ((n - 69) / 12)


def tone(f, length, vel, decay=2.2, parts=(1.0, 0.5, 0.25, 0.12, 0.06)):
    t = np.arange(int(SR * length)) / SR
    s = np.zeros_like(t)
    for k, a in enumerate(parts, start=1):
        s += a * np.sin(2 * np.pi * f * k * np.sqrt(1 + 0.0003 * k * k) * t) * np.exp(-t * (decay + 0.9 * k))
    return vel * s * np.minimum(1, t / 0.004) * np.exp(-np.maximum(0, t - (length - 0.12)) * 20)


def pad(f, length, vel):
    t = np.arange(int(SR * length)) / SR
    s = sum(np.sin(2 * np.pi * f * d * t + rng.uniform(0, 6)) for d in (0.997, 1.0, 1.003, 2.0 * 1.001))
    env = np.minimum(1, t / 0.6) * np.minimum(1, (length - t) / 0.5)
    return vel * s * env / 4


def kick():
    t = np.arange(int(SR * 0.35)) / SR
    f = 50 + 90 * np.exp(-t * 30)
    return 0.9 * np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 9)


def clap():
    t = np.arange(int(SR * 0.25)) / SR
    n = rng.standard_normal(len(t))
    n = n - np.convolve(n, np.ones(8) / 8, mode="same")  # crude high-pass
    env = np.exp(-t * 22) + 0.5 * np.exp(-np.maximum(0, t - 0.012) * 30) * (t > 0.012)
    return 0.35 * n * env


def add(buf, seg, at):
    a = max(0, int(at * SR))
    if a >= len(buf):
        return
    buf[a:a + len(seg)] += seg[: len(buf) - a]


prog = [(50, [62, 66, 69]), (45, [61, 64, 69]), (47, [62, 66, 71]), (43, [62, 67, 71])]  # D A Bm G
out = np.zeros(int(SR * (DUR + 3)))
bar = 4 * beat
t0, i = 0.0, 0
while t0 < DUR:
    bass, ch = prog[i % 4]
    add(out, pad(midi(bass), bar + 0.4, 0.22), t0)
    add(out, pad(midi(ch[0] - 12), bar + 0.4, 0.10), t0)
    for b in range(4):
        tb = t0 + b * beat
        intro = t0 < 2 * bar  # first two bars lighter
        add(out, kick() * (0.6 if intro else 1.0), tb)
        if b in (1, 3) and not intro:
            add(out, clap(), tb)
        for off in (0, 0.75 * beat):  # dotted stab rhythm
            for n in ch:
                add(out, tone(midi(n), 0.5, 0.10 + rng.uniform(-0.01, 0.01)), tb + off + rng.uniform(-0.004, 0.004))
        add(out, tone(midi(bass - 12), beat, 0.28, decay=1.2), tb)
    if i % 2 == 1:  # rising melody hook
        for k, n in enumerate((ch[-1] + 12, ch[-1] + 14, ch[-1] + 16)):
            add(out, tone(midi(n), 0.9, 0.09), t0 + 2 * beat + k * beat * 0.5)
    t0 += bar
    i += 1

ir_t = np.arange(int(SR * 1.6)) / SR
ir = rng.standard_normal(len(ir_t)) * np.exp(-ir_t * 4.5)
ir[0] = 1.0
wet = fftconvolve(out, ir)[: len(out)]
wet /= np.max(np.abs(wet)) + 1e-9
dry = out / (np.max(np.abs(out)) + 1e-9)
mix = 0.75 * dry + 0.25 * wet
mix = mix[: int(SR * DUR)]
mix[-int(SR * 2):] *= np.linspace(1, 0, int(SR * 2))
mix[: int(SR * 0.1)] *= np.linspace(0, 1, int(SR * 0.1))
mix = 0.85 * mix / np.max(np.abs(mix))
st = np.stack([mix, np.roll(mix, 180)], axis=1)
wavfile.write("anthem.wav", SR, (st * 32767).astype(np.int16))
print("anthem.wav", DUR)
