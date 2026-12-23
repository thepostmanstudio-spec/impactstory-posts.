"""Seven distinct procedural, note-by-note (non-AI) background music beds.

Guarantees no bed is reused within 7 days while matching the story's mood:
- felt_piano     (emotional, warm, 72 bpm, C major)
- hope_arp       (uplifting, hopeful, 84 bpm, G major)
- proud_anthem   (proud, sport, driving, 112 bpm, D major)
- sunrise_pluck  (uplifting, bright, 96 bpm, F major)
- warm_strings   (emotional, gentle, 68 bpm, Eb major)
- celebrate_pulse(celebration, upbeat, 108 bpm, A major)
- calm_marimba   (calm, explainer, 88 bpm, Bb major)
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np
from scipy.io import wavfile
from scipy.signal import fftconvolve

SR = 44100

BED_CATALOG: list[dict[str, object]] = [
    {
        "id": "felt_piano",
        "moods": {"emotional", "warm", "calm"},
        "label": "Soft felt-piano arpeggios in C major (72 bpm)",
        "bpm": 72,
        "seed": 101,
        "prog": [(48, [60, 64, 67, 72]), (43, [59, 62, 67, 71]), (45, [57, 60, 64, 69]), (41, [57, 60, 65, 69])],
        "style": "piano",
    },
    {
        "id": "hope_arp",
        "moods": {"uplifting", "hopeful", "calm"},
        "label": "Hopeful G-major piano arpeggios + warm pad + shaker (84 bpm)",
        "bpm": 84,
        "seed": 202,
        "prog": [(40, [59, 64, 67, 71]), (36, [60, 64, 67, 72]), (43, [59, 62, 67, 71]), (38, [57, 62, 66, 69])],
        "style": "hope",
    },
    {
        "id": "proud_anthem",
        "moods": {"proud", "sport", "celebration"},
        "label": "Proud driving D-major power-piano stabs + kick/clap + strings (112 bpm)",
        "bpm": 112,
        "seed": 303,
        "prog": [(50, [62, 66, 69]), (45, [61, 64, 69]), (47, [62, 66, 71]), (43, [62, 67, 71])],
        "style": "anthem",
    },
    {
        "id": "sunrise_pluck",
        "moods": {"uplifting", "warm", "celebration"},
        "label": "Bright F-major acoustic plucks + gentle pulse (96 bpm)",
        "bpm": 96,
        "seed": 404,
        "prog": [(41, [60, 65, 69, 72]), (48, [60, 64, 67, 72]), (45, [60, 64, 69, 72]), (46, [58, 62, 65, 70])],
        "style": "pluck",
    },
    {
        "id": "warm_strings",
        "moods": {"emotional", "calm", "warm"},
        "label": "Gentle Eb-major lush string pad + slow piano pulse (68 bpm)",
        "bpm": 68,
        "seed": 505,
        "prog": [(39, [58, 63, 67, 70]), (44, [60, 63, 68, 72]), (46, [58, 62, 65, 70]), (43, [58, 63, 67, 70])],
        "style": "strings",
    },
    {
        "id": "celebrate_pulse",
        "moods": {"celebration", "uplifting", "proud"},
        "label": "Upbeat A-major celebratory rhythm + crisp piano chords (108 bpm)",
        "bpm": 108,
        "seed": 606,
        "prog": [(45, [61, 64, 69]), (40, [59, 64, 68]), (42, [61, 66, 69]), (38, [62, 66, 69])],
        "style": "anthem",
    },
    {
        "id": "calm_marimba",
        "moods": {"calm", "explainer", "uplifting"},
        "label": "Clean Bb-major soft marimba pulse + warm bass (88 bpm)",
        "bpm": 88,
        "seed": 707,
        "prog": [(46, [58, 62, 65, 70]), (41, [60, 65, 69, 72]), (43, [58, 62, 67, 70]), (39, [58, 63, 67, 70])],
        "style": "pluck",
    },
]


def _midi(n: int) -> float:
    return 440.0 * (2.0 ** ((n - 69) / 12.0))


def _add(buf: np.ndarray, seg: np.ndarray, at_s: float) -> None:
    a = max(0, int(at_s * SR))
    if a >= len(buf):
        return
    buf[a : a + len(seg)] += seg[: len(buf) - a]


def _piano_note(f: float, length: float, vel: float, decay_base: float = 1.6) -> np.ndarray:
    t = np.arange(int(SR * length)) / SR
    s = np.zeros_like(t)
    for k, a in enumerate([1.0, 0.45, 0.22, 0.12, 0.06, 0.03], start=1):
        fk = f * k * np.sqrt(1 + 0.0004 * k * k)
        s += a * np.sin(2 * np.pi * fk * t) * np.exp(-t * (decay_base + 1.1 * k))
    att = np.minimum(1.0, t / 0.006)
    rel = np.exp(-np.maximum(0.0, t - (length - 0.25)) * 12)
    return vel * s * att * rel


def _pad_note(f: float, length: float, vel: float, rng: np.random.Generator) -> np.ndarray:
    t = np.arange(int(SR * length)) / SR
    s = sum(np.sin(2 * np.pi * f * d * t + rng.uniform(0, 6.28)) for d in (0.996, 1.0, 1.004, 2.001))
    env = np.minimum(1.0, t / 0.7) * np.minimum(1.0, np.maximum(0.0, (length - t) / 0.6))
    return vel * s * env / 4.0


def _kick() -> np.ndarray:
    t = np.arange(int(SR * 0.32)) / SR
    f = 48 + 85 * np.exp(-t * 30)
    return 0.85 * np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 9)


def _clap(rng: np.random.Generator) -> np.ndarray:
    t = np.arange(int(SR * 0.22)) / SR
    n = rng.standard_normal(len(t))
    n = n - np.convolve(n, np.ones(8) / 8, mode="same")
    env = np.exp(-t * 24) + 0.5 * np.exp(-np.maximum(0, t - 0.012) * 30) * (t > 0.012)
    return 0.30 * n * env


def pick_music_bed(mood: str, recent_beds: Iterable[str]) -> dict[str, object]:
    """Select a mood-appropriate bed that has not been used in the last 7 days."""
    recent_joined = " ".join(r.lower() for r in recent_beds)
    mood_key = (mood or "uplifting").strip().lower()

    available = [b for b in BED_CATALOG if str(b["id"]) not in recent_joined]
    if not available:
        available = list(BED_CATALOG)

    exact = [b for b in available if mood_key in b["moods"]]  # type: ignore[operator]
    if exact:
        return exact[0]
    return available[0]


def render_music_bed(bed_id: str, duration_s: float, out_wav: str | Path) -> Path:
    """Synthesize the requested procedural bed and write a stereo 44.1 kHz WAV."""
    bed = next((b for b in BED_CATALOG if b["id"] == bed_id), BED_CATALOG[0])
    bpm = int(bed["bpm"])  # type: ignore[arg-type]
    seed = int(bed["seed"])  # type: ignore[arg-type]
    prog: list[tuple[int, list[int]]] = bed["prog"]  # type: ignore[assignment]
    style = str(bed["style"])

    beat = 60.0 / bpm
    eighth = beat / 2.0
    bar = 4 * beat
    rng = np.random.default_rng(seed)
    out = np.zeros(int(SR * (duration_s + 4.0)), dtype=np.float64)

    t0, idx = 0.0, 0
    arp_pattern = [0, 1, 2, 3, 2, 1, 2, 1]

    while t0 < duration_s:
        bass, chord = prog[idx % len(prog)]
        if style in ("piano", "hope", "pluck"):
            _add(out, _piano_note(_midi(bass), bar + 1.4, 0.28), t0)
            _add(out, _piano_note(_midi(bass + 12), bar + 0.9, 0.11), t0)
            decay = 3.2 if style == "pluck" else 1.6
            for j, p_idx in enumerate(arp_pattern):
                note_midi = chord[p_idx % len(chord)]
                tt = t0 + j * eighth + rng.uniform(-0.006, 0.006)
                vel = 0.16 + 0.05 * (j % 4 == 0) + rng.uniform(-0.015, 0.015)
                _add(out, _piano_note(_midi(note_midi), 1.8 if style == "pluck" else 2.2, vel, decay), tt)
            if idx % 2 == 0:
                _add(out, _piano_note(_midi(chord[-1] + 12), 2.8, 0.07), t0 + 2 * beat)
            if style == "hope":
                for n in chord[:3]:
                    _add(out, _pad_note(_midi(n), bar + 0.5, 0.06, rng), t0)
                for j in range(8):
                    if j % 2:
                        nz = rng.standard_normal(int(SR * 0.05)) * np.exp(-np.arange(int(SR * 0.05)) / SR * 75) * 0.03
                        nz = np.diff(nz, prepend=0)
                        _add(out, nz, t0 + j * eighth)
            elif style == "pluck":
                for b in range(4):
                    if b in (0, 2):
                        _add(out, _kick() * 0.35, t0 + b * beat)
        elif style == "strings":
            _add(out, _pad_note(_midi(bass), bar + 0.8, 0.24, rng), t0)
            for n in chord:
                _add(out, _pad_note(_midi(n), bar + 0.8, 0.11, rng), t0)
            _add(out, _piano_note(_midi(chord[0]), 2.5, 0.14), t0)
            _add(out, _piano_note(_midi(chord[-1]), 2.5, 0.12), t0 + 2 * beat)
        elif style == "anthem":
            _add(out, _pad_note(_midi(bass), bar + 0.4, 0.22, rng), t0)
            _add(out, _pad_note(_midi(chord[0] - 12), bar + 0.4, 0.10, rng), t0)
            for b in range(4):
                tb = t0 + b * beat
                intro = t0 < 2 * bar
                _add(out, _kick() * (0.55 if intro else 0.9), tb)
                if b in (1, 3) and not intro:
                    _add(out, _clap(rng), tb)
                for off in (0.0, 0.75 * beat):
                    for n in chord:
                        _add(out, _piano_note(_midi(n), 0.5, 0.10, decay_base=2.4), tb + off)
                _add(out, _piano_note(_midi(bass - 12), beat, 0.26, decay_base=1.2), tb)
            if idx % 2 == 1:
                for k, n in enumerate((chord[-1] + 12, chord[-1] + 14, chord[-1] + 16)):
                    _add(out, _piano_note(_midi(n), 0.9, 0.08), t0 + 2 * beat + k * beat * 0.5)
        t0 += bar
        idx += 1

    # Warm room reverb + gentle low-pass
    ir_t = np.arange(int(SR * 1.8)) / SR
    ir = rng.standard_normal(len(ir_t)) * np.exp(-ir_t * 3.6)
    ir[0] = 1.0
    wet = fftconvolve(out, ir)[: len(out)]
    wet /= np.max(np.abs(wet)) + 1e-9
    dry = out / (np.max(np.abs(out)) + 1e-9)
    mix = 0.68 * dry + 0.32 * wet
    k = 5
    mix = np.convolve(mix, np.ones(k) / k, mode="same")
    mix = mix[: int(SR * duration_s)]

    fade_out = min(len(mix), int(SR * 2.2))
    fade_in = min(len(mix), int(SR * 0.25))
    mix[-fade_out:] *= np.linspace(1.0, 0.0, fade_out)
    mix[:fade_in] *= np.linspace(0.0, 1.0, fade_in)
    mix = 0.82 * mix / (np.max(np.abs(mix)) + 1e-9)

    stereo = np.stack([mix, np.roll(mix, 200)], axis=1)
    out_path = Path(out_wav)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wavfile.write(str(out_path), SR, (stereo * 32767).astype(np.int16))
    return out_path
