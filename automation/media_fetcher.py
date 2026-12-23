"""Real media fetcher (Pexels Photos & Videos + safe primary press photos) and ElevenLabs VO generator.

Strictly enforces owner rules:
- Real photos and footage ONLY (zero AI images)
- 30-day deduplication on Pexels IDs
- ElevenLabs eleven_v4 with word-level timestamps (/with-timestamps), 2 takes, automatic best-take selection
"""
from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from automation.config import VOICE_POOL

USER_AGENT = "TheImpactStoryBot/1.0 (+https://github.com/thepostmanstudio-spec/impactstory-posts.)"


@dataclass
class DownloadedMedia:
    path: Path
    is_photo: bool
    source_id: str
    source_label: str
    source_url: str
    is_representative: bool = True


@dataclass
class VoiceoverResult:
    mp3_path: Path | None
    duration_s: float
    word_timings: list[tuple[str, float, float]]  # (word, start_s, end_s)
    voice_name: str
    voice_id: str
    takes_generated: int
    picked_note: str


class PexelsClient:
    BASE = "https://api.pexels.com"

    def __init__(self, api_key: str | None = None, excluded_ids: set[str] | None = None):
        self.api_key = api_key or os.getenv("PEXELS_API_KEY", "")
        self.excluded_ids = set(excluded_ids or set())
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        if self.api_key:
            self.session.headers["Authorization"] = self.api_key

    def _ensure_key(self) -> None:
        if not self.api_key:
            raise RuntimeError("Missing PEXELS_API_KEY environment variable.")

    def fetch_photo(self, queries: list[str], dest_dir: Path, filename: str = "post_photo.jpg") -> DownloadedMedia:
        self._ensure_key()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for q in queries + ["india community smiling", "india nature sunrise"]:
            resp = self.session.get(
                f"{self.BASE}/v1/search",
                params={"query": q, "per_page": 12, "orientation": "portrait"},
                timeout=25,
            )
            if not resp.ok:
                continue
            for photo in resp.json().get("photos", []):
                pid = str(photo.get("id", ""))
                if not pid or pid in self.excluded_ids:
                    continue
                if photo.get("width", 0) < 900 or photo.get("height", 0) < 900:
                    continue
                img_url = photo.get("src", {}).get("large2x") or photo.get("src", {}).get("original")
                if not img_url:
                    continue
                out = dest_dir / filename
                r = self.session.get(img_url, timeout=30)
                if r.ok and len(r.content) > 20_000:
                    out.write_bytes(r.content)
                    self.excluded_ids.add(pid)
                    photographer = photo.get("photographer", "Pexels")
                    return DownloadedMedia(
                        path=out,
                        is_photo=True,
                        source_id=pid,
                        source_label=f"Pexels {pid} ({photographer})",
                        source_url=photo.get("url", f"https://www.pexels.com/photo/{pid}/"),
                        is_representative=True,
                    )
        raise RuntimeError(f"Could not find a suitable Pexels photo for queries: {queries}")

    def fetch_reel_clips(self, queries: list[str], dest_dir: Path, count: int = 6) -> list[DownloadedMedia]:
        """Fetch real Pexels HD videos (falling back to Pexels photos with Ken Burns if needed)."""
        self._ensure_key()
        dest_dir.mkdir(parents=True, exist_ok=True)
        results: list[DownloadedMedia] = []
        search_pool = list(queries) + [
            "india village sunrise",
            "indian students smiling",
            "india city skyline",
            "india nature green",
        ]

        for idx, q in enumerate(search_pool):
            if len(results) >= count:
                break
            # Prefer portrait HD videos first, then landscape HD videos (we crop cleanly to 9:16)
            found = self._try_fetch_video(q, dest_dir, idx, orientation="portrait") or self._try_fetch_video(
                q, dest_dir, idx, orientation="landscape"
            )
            if found:
                results.append(found)
                continue
            # Fallback to high-res Pexels photo for Ken Burns push-in (per README 2 Dec lesson)
            try:
                ph = self.fetch_photo([q], dest_dir, filename=f"ph_{idx:02d}.jpg")
                results.append(ph)
            except Exception:
                continue

        if not results:
            raise RuntimeError("Failed to fetch any Pexels video clips or photos for Reel.")
        return results

    def _try_fetch_video(self, query: str, dest_dir: Path, idx: int, orientation: str) -> DownloadedMedia | None:
        resp = self.session.get(
            f"{self.BASE}/videos/search",
            params={"query": query, "per_page": 10, "orientation": orientation},
            timeout=25,
        )
        if not resp.ok:
            return None

        for vid in resp.json().get("videos", []):
            vid_id = str(vid.get("id", ""))
            if not vid_id or vid_id in self.excluded_ids:
                continue
            if int(vid.get("duration", 0)) < 3:
                continue
            files = [
                f for f in vid.get("video_files", [])
                if f.get("file_type") == "video/mp4" and int(f.get("width") or 0) >= 720
            ]
            if not files:
                continue
            # Prefer ~1080p HD MP4 (not 4K bloat)
            files.sort(key=lambda f: abs(int(f.get("height") or 0) - 1080))
            chosen = files[0]
            url = chosen.get("link")
            if not url:
                continue
            out = dest_dir / f"px_{idx:02d}_{vid_id}.mp4"
            r = self.session.get(url, timeout=60, stream=True)
            if not r.ok:
                continue
            with out.open("wb") as fh:
                for chunk in r.iter_content(chunk_size=131072):
                    if chunk:
                        fh.write(chunk)
            if out.stat().st_size > 100_000:
                self.excluded_ids.add(vid_id)
                return DownloadedMedia(
                    path=out,
                    is_photo=False,
                    source_id=vid_id,
                    source_label=f"Pexels video {vid_id} ({query})",
                    source_url=vid.get("url", f"https://www.pexels.com/video/{vid_id}/"),
                    is_representative=True,
                )
        return None


def try_download_primary_photo(
    url: str | None,
    dest_dir: Path,
    credit: str | None = None,
    referer: str | None = None,
) -> DownloadedMedia | None:
    """Attempt to download an actual original web photo (PIB/NGO/newsroom/article photo)."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    if referer:
        headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=20)
        if not r.ok or len(r.content) < 25_000:
            return None
        ctype = r.headers.get("Content-Type", "").lower()
        if ctype and "image/" not in ctype and "octet-stream" not in ctype:
            return None
        from io import BytesIO
        with Image.open(BytesIO(r.content)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w < 640 or h < 420:
                return None
            out = dest_dir / "primary_source_photo.jpg"
            rgb.save(out, format="JPEG", quality=94)
        return DownloadedMedia(
            path=out,
            is_photo=True,
            source_id="original_web",
            source_label=credit or "Original web photo",
            source_url=url,
            is_representative=False,
        )
    except Exception:
        return None


def try_fetch_original_article_photos(
    article_urls: list[str],
    dest_dir: Path,
    credit: str | None = None,
    limit: int = 4,
) -> list[DownloadedMedia]:
    """Scrape og:image, twitter:image, and high-res inline photos from verified source articles."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    found_items: list[DownloadedMedia] = []
    seen_urls: set[str] = set()

    for page_url in article_urls:
        if len(found_items) >= limit:
            break
        if not page_url or not page_url.startswith(("http://", "https://")):
            continue
        try:
            r = requests.get(page_url, headers=headers, timeout=20)
            if not r.ok:
                continue
            html = r.text
            candidates: list[str] = []
            for pat in (
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
                r'<img[^>]+src=["\'](https?://[^"\']+\.(?:jpg|jpeg|png|webp)(?:\?[^"\']*)?)["\']',
            ):
                candidates.extend(re.findall(pat, html, re.I))
            for cand in candidates:
                if len(found_items) >= limit:
                    break
                cand = cand.replace("&amp;", "&").strip()
                if cand in seen_urls:
                    continue
                low = cand.lower()
                if any(
                    bad in low
                    for bad in (
                        "logo", "favicon", "avatar", "default-og", "placeholder",
                        "icon", "sprite", "banner-ad", "author", "profile", "flag", "svg",
                    )
                ):
                    continue
                seen_urls.add(cand)
                sub = dest_dir / f"article_{len(found_items):02d}"
                item = try_download_primary_photo(cand, sub, credit=credit, referer=page_url)
                if item is not None:
                    # Rename cleanly into dest_dir
                    final_path = dest_dir / f"orig_{len(found_items):02d}.jpg"
                    item.path.replace(final_path)
                    try:
                        sub.rmdir()
                    except OSError:
                        pass
                    item.path = final_path
                    item.source_id = f"orig_{len(found_items):02d}"
                    found_items.append(item)
        except Exception:
            continue
    return found_items


def try_fetch_original_article_photo(
    article_urls: list[str],
    dest_dir: Path,
    credit: str | None = None,
) -> DownloadedMedia | None:
    """Return the first high-res original photo scraped from verified source articles."""
    items = try_fetch_original_article_photos(article_urls, dest_dir, credit=credit, limit=1)
    return items[0] if items else None


class WikimediaCommonsClient:
    """Zero-API-key real photography fetcher via Wikimedia Commons public API."""

    API = "https://commons.wikimedia.org/w/api.php"

    def __init__(self, excluded_ids: set[str] | None = None):
        self.excluded_ids = set(excluded_ids or set())
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch_photos(
        self,
        queries: list[str],
        dest_dir: Path,
        count: int = 1,
        prefix: str = "wm",
    ) -> list[DownloadedMedia]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        results: list[DownloadedMedia] = []
        search_pool = list(queries) + [
            "India solar energy landscape",
            "India village agriculture farmers",
            "India students classroom science",
            "India technology innovation",
        ]
        from io import BytesIO

        for q in search_pool:
            if len(results) >= count:
                break
            try:
                resp = self.session.get(
                    self.API,
                    params={
                        "action": "query",
                        "format": "json",
                        "generator": "search",
                        "gsrnamespace": 6,
                        "gsrsearch": f"filetype:bitmap {q}",
                        "gsrlimit": 10,
                        "prop": "imageinfo",
                        "iiprop": "url|size|mime",
                        "iiurlwidth": 1600,
                    },
                    timeout=20,
                )
                if not resp.ok:
                    continue
                pages = (resp.json().get("query") or {}).get("pages") or {}
            except Exception:
                continue

            for page_id, page in pages.items():
                if len(results) >= count:
                    break
                wm_id = f"wm_{page_id}"
                if wm_id in self.excluded_ids:
                    continue
                title = str(page.get("title", "")).lower()
                if any(
                    bad in title
                    for bad in (
                        "logo", "flag", "map", "diagram", "chart", "coat of arms",
                        "emblem", "seal", "stamp", "icon", "minister", "modi", "rahul",
                        "gandhi", "president", "governor", "politician", "screenshot",
                        "addressing", "inaugurat", "calling on", "press conference",
                        "shri ", "smt ", "smt.", "shri.", "cabinet", "parliament",
                    )
                ):
                    continue
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime", "")).lower()
                if mime not in ("image/jpeg", "image/png", "image/webp"):
                    continue
                if int(info.get("width") or 0) < 800 or int(info.get("height") or 0) < 500:
                    continue
                img_url = info.get("thumburl") or info.get("url")
                if not img_url:
                    continue
                try:
                    ir = self.session.get(img_url, timeout=25)
                    if not ir.ok or len(ir.content) < 25_000:
                        continue
                    with Image.open(BytesIO(ir.content)) as im:
                        rgb = im.convert("RGB")
                        if rgb.width < 800 or rgb.height < 500:
                            continue
                        out = dest_dir / f"{prefix}_{len(results):02d}_{page_id}.jpg"
                        rgb.save(out, format="JPEG", quality=93)
                    self.excluded_ids.add(wm_id)
                    results.append(
                        DownloadedMedia(
                            path=out,
                            is_photo=True,
                            source_id=wm_id,
                            source_label=f"Wikimedia Commons ({page.get('title', wm_id)})",
                            source_url=info.get("descriptionurl") or img_url,
                            is_representative=False,
                        )
                    )
                except Exception:
                    continue
        return results

    def fetch_photo(self, queries: list[str], dest_dir: Path, filename: str = "post_photo.jpg") -> DownloadedMedia:
        items = self.fetch_photos(queries, dest_dir, count=1, prefix="wm_post")
        if not items:
            raise RuntimeError(f"Could not find a suitable Wikimedia Commons photo for queries: {queries}")
        chosen = items[0]
        final = dest_dir / filename
        chosen.path.replace(final)
        chosen.path = final
        return chosen


def _alignment_to_words(alignment: dict[str, Any]) -> list[tuple[str, float, float]]:
    """Convert ElevenLabs character-level alignment arrays into (word, start_s, end_s) tuples."""
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    words: list[tuple[str, float, float]] = []
    buf: list[str] = []
    w_start: float | None = None
    w_end: float = 0.0

    for ch, st, en in zip(chars, starts, ends):
        if ch.isspace():
            if buf and w_start is not None:
                words.append(("".join(buf), float(w_start), float(w_end)))
                buf, w_start = [], None
        else:
            if w_start is None:
                w_start = float(st)
            buf.append(ch)
            w_end = float(en)
    if buf and w_start is not None:
        words.append(("".join(buf), float(w_start), float(w_end)))
    return words


def generate_voiceover(
    script: str,
    voice_key: str,
    dest_dir: Path,
    takes: int = 2,
    api_key: str | None = None,
) -> VoiceoverResult:
    """Generate 2 takes via ElevenLabs eleven_v4 with timestamps and return the best take.

    Gracefully returns a captions-only fallback (mp3_path=None) if ELEVENLABS_API_KEY is unset or fails.
    """
    voice_info = VOICE_POOL.get(voice_key, VOICE_POOL["ruhaan_soft"])
    voice_id = voice_info["voice_id"]
    voice_name = voice_info["name"]
    key = api_key or os.getenv("ELEVENLABS_API_KEY", "")

    if not key:
        return VoiceoverResult(
            mp3_path=None,
            duration_s=24.0,
            word_timings=[],
            voice_name=voice_name,
            voice_id=voice_id,
            takes_generated=0,
            picked_note="ELEVENLABS_API_KEY not set — rendered captions-only Reel with music bed.",
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    payload = {
        "text": script,
        "model_id": os.getenv("ELEVENLABS_MODEL_ID", "eleven_v4"),
        "output_format": "mp3_44100_128",
        "voice_settings": {
            "stability": 0.52,
            "similarity_boost": 0.78,
            "style": 0.25,
            "use_speaker_boost": True,
        },
    }

    expected_words = len(re.findall(r"\w+", script))
    candidates: list[tuple[float, Path, float, list[tuple[str, float, float]], int]] = []

    for take_idx in range(1, max(1, takes) + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=90)
            if not resp.ok:
                # Fallback to eleven_multilingual_v2 if eleven_v4 returns 400/422 on account
                if take_idx == 1 and payload["model_id"] == "eleven_v4" and resp.status_code in (400, 422):
                    payload["model_id"] = "eleven_multilingual_v2"
                    resp = requests.post(url, headers=headers, json=payload, timeout=90)
                if not resp.ok:
                    continue
            body = resp.json()
            audio_b64 = body.get("audio_base64")
            if not audio_b64:
                continue
            mp3_bytes = base64.b64decode(audio_b64)
            out_mp3 = dest_dir / f"vo{take_idx}_{voice_key}.mp3"
            out_mp3.write_bytes(mp3_bytes)
            alignment = body.get("alignment") or body.get("normalized_alignment") or {}
            words = _alignment_to_words(alignment)
            dur = words[-1][2] if words else max(18.0, expected_words / 2.6)
            # Prefer duration cleanly in [19s, 27.5s] and word count close to expected
            word_err = abs(len(words) - expected_words) if words else 5
            dur_pen = 0.0 if 18.0 <= dur <= 27.5 else abs(dur - 24.0)
            score = word_err * 2.0 + dur_pen
            candidates.append((score, out_mp3, dur, words, take_idx))
        except Exception:
            continue

    if not candidates:
        return VoiceoverResult(
            mp3_path=None,
            duration_s=24.0,
            word_timings=[],
            voice_name=voice_name,
            voice_id=voice_id,
            takes_generated=0,
            picked_note="ElevenLabs request failed — fell back to captions-only Reel with music bed.",
        )

    candidates.sort(key=lambda c: c[0])
    _, best_path, best_dur, best_words, best_idx = candidates[0]
    return VoiceoverResult(
        mp3_path=best_path,
        duration_s=best_dur,
        word_timings=best_words,
        voice_name=voice_name,
        voice_id=voice_id,
        takes_generated=len(candidates),
        picked_note=f"Picked take {best_idx} of {len(candidates)} ({best_dur:.1f} s, {len(best_words)} timed words).",
    )
