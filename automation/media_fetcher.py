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
import time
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


class PixabayClient:
    """Rate-limit-safe Pixabay Photos & Videos client with multi-key rotation and 3-4s pacing."""

    PHOTO_BASE = "https://pixabay.com/api/"
    VIDEO_BASE = "https://pixabay.com/api/videos/"

    @classmethod
    def _load_keys(cls, api_key: str | None = None) -> list[str]:
        raw = api_key or os.getenv("PIXABAY_API_KEYS", "") or os.getenv("PIXABAY_API_KEY", "")
        keys = [k.strip() for k in re.split(r"[\s,;]+", raw) if k.strip()]
        return list(dict.fromkeys(keys))

    @classmethod
    def has_configured_keys(cls) -> bool:
        return bool(cls._load_keys())

    def __init__(
        self,
        api_key: str | None = None,
        excluded_ids: set[str] | None = None,
        min_delay_sec: float | None = None,
    ):
        self.api_keys = self._load_keys(api_key)
        self._key_idx = 0
        self.excluded_ids = set(excluded_ids or set())
        self.min_delay_sec = (
            float(min_delay_sec)
            if min_delay_sec is not None
            else float(os.getenv("PIXABAY_MIN_DELAY_SEC", "3.5"))
        )
        self._last_req_ts = 0.0
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def _ensure_key(self) -> None:
        if not self.api_keys:
            raise RuntimeError("Missing PIXABAY_API_KEY / PIXABAY_API_KEYS environment variable.")

    def _next_key(self) -> str:
        key = self.api_keys[self._key_idx % len(self.api_keys)]
        self._key_idx += 1
        return key

    def _paced_get(
        self,
        url: str,
        params: dict[str, Any],
        timeout: float = 25.0,
        deadline: float | None = None,
    ) -> requests.Response | None:
        self._ensure_key()
        attempts = max(2, len(self.api_keys))
        for _ in range(attempts):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            now = time.monotonic()
            wait = self.min_delay_sec - (now - self._last_req_ts)
            if self._last_req_ts > 0 and wait > 0:
                if deadline is not None:
                    wait = min(wait, max(0.0, deadline - now))
                if wait > 0:
                    time.sleep(wait)
            req_timeout = timeout if deadline is None else max(3.0, min(timeout, deadline - time.monotonic()))
            req_params = {**params, "key": self._next_key()}
            self._last_req_ts = time.monotonic()
            try:
                resp = self.session.get(url, params=req_params, timeout=req_timeout)
            except Exception:
                continue
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After") or max(4.0, self.min_delay_sec))
                sleep_s = min(retry_after, 10.0)
                if deadline is not None:
                    sleep_s = min(sleep_s, max(0.0, deadline - time.monotonic()))
                if sleep_s > 0:
                    time.sleep(sleep_s)
                continue
            if resp.ok:
                return resp
        return None

    def fetch_photo(
        self,
        queries: list[str],
        dest_dir: Path,
        filename: str = "post_photo.jpg",
        deadline: float | None = None,
    ) -> DownloadedMedia:
        self._ensure_key()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for q in queries + ["india community smiling", "india nature sunrise"]:
            if deadline is not None and time.monotonic() >= deadline:
                break
            resp = self._paced_get(
                self.PHOTO_BASE,
                {
                    "q": q[:100],
                    "image_type": "photo",
                    "orientation": "vertical",
                    "safesearch": "true",
                    "per_page": 12,
                },
                timeout=25.0,
                deadline=deadline,
            )
            if not resp:
                continue
            for hit in resp.json().get("hits", []):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                pid = f"pb_{hit.get('id', '')}"
                if not hit.get("id") or pid in self.excluded_ids:
                    continue
                if int(hit.get("imageWidth") or 0) < 900 or int(hit.get("imageHeight") or 0) < 900:
                    continue
                img_url = hit.get("largeImageURL") or hit.get("webformatURL")
                if not img_url:
                    continue
                out = dest_dir / filename
                dl_timeout = 30.0 if deadline is None else max(3.0, min(30.0, deadline - time.monotonic()))
                r = self.session.get(img_url, timeout=dl_timeout)
                if r.ok and len(r.content) > 20_000:
                    out.write_bytes(r.content)
                    self.excluded_ids.add(pid)
                    author = hit.get("user", "Pixabay")
                    return DownloadedMedia(
                        path=out,
                        is_photo=True,
                        source_id=pid,
                        source_label=f"Pixabay {pid} ({author})",
                        source_url=hit.get("pageURL", "https://pixabay.com/"),
                        is_representative=True,
                    )
        raise RuntimeError(f"Could not find a suitable Pixabay photo for queries: {queries}")

    def fetch_reel_clips(self, queries: list[str], dest_dir: Path, count: int = 6) -> list[DownloadedMedia]:
        """Fetch real Pixabay HD videos with 3-4s pacing (falling back to Pixabay photos if needed)."""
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
            found = self._try_fetch_video(q, dest_dir, idx)
            if found:
                results.append(found)
                continue
            try:
                ph = self.fetch_photo([q], dest_dir, filename=f"pb_ph_{idx:02d}.jpg")
                results.append(ph)
            except Exception:
                continue
        if not results:
            raise RuntimeError("Failed to fetch any Pixabay video clips or photos for Reel.")
        return results

    def _try_fetch_video(self, query: str, dest_dir: Path, idx: int) -> DownloadedMedia | None:
        resp = self._paced_get(
            self.VIDEO_BASE,
            {"q": query[:100], "safesearch": "true", "per_page": 10},
            timeout=25.0,
        )
        if not resp:
            return None
        for hit in resp.json().get("hits", []):
            vid_id = f"pbv_{hit.get('id', '')}"
            if not hit.get("id") or vid_id in self.excluded_ids:
                continue
            if int(hit.get("duration") or 0) < 3:
                continue
            videos = hit.get("videos") or {}
            candidates = [
                v for k in ("large", "medium", "small")
                if isinstance((v := videos.get(k)), dict) and v.get("url") and int(v.get("width") or 0) >= 720
            ]
            if not candidates:
                continue
            candidates.sort(key=lambda v: abs(int(v.get("height") or 0) - 1080))
            url = candidates[0].get("url")
            if not url:
                continue
            out = dest_dir / f"pb_{idx:02d}_{hit.get('id')}.mp4"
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
                    source_label=f"Pixabay video {vid_id} ({query})",
                    source_url=hit.get("pageURL", "https://pixabay.com/videos/"),
                    is_representative=True,
                )
        return None


class PexelsClient:
    BASE = "https://api.pexels.com"

    def __init__(self, api_key: str | None = None, excluded_ids: set[str] | None = None):
        self.api_key = api_key or os.getenv("PEXELS_API_KEY", "")
        self.excluded_ids = set(excluded_ids or set())
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        if self.api_key:
            self.session.headers["Authorization"] = self.api_key
        self._pixabay: PixabayClient | None = None

    def _get_pixabay(self) -> PixabayClient | None:
        if self._pixabay is None and PixabayClient.has_configured_keys():
            self._pixabay = PixabayClient(excluded_ids=self.excluded_ids)
        return self._pixabay

    def _ensure_key(self) -> None:
        if not self.api_key:
            raise RuntimeError("Missing PEXELS_API_KEY environment variable.")

    def fetch_photo(
        self,
        queries: list[str],
        dest_dir: Path,
        filename: str = "post_photo.jpg",
        deadline: float | None = None,
    ) -> DownloadedMedia:
        if not self.api_key:
            pb = self._get_pixabay()
            if pb is not None:
                res = pb.fetch_photo(queries, dest_dir, filename=filename, deadline=deadline)
                self.excluded_ids.update(pb.excluded_ids)
                return res
        self._ensure_key()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for q in queries + ["india community smiling", "india nature sunrise"]:
            if deadline is not None and time.monotonic() >= deadline:
                break
            req_timeout = 25 if deadline is None else max(3.0, min(25.0, deadline - time.monotonic()))
            resp = self.session.get(
                f"{self.BASE}/v1/search",
                params={"query": q, "per_page": 12, "orientation": "portrait"},
                timeout=req_timeout,
            )
            if not resp.ok:
                continue
            for photo in resp.json().get("photos", []):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                pid = str(photo.get("id", ""))
                if not pid or pid in self.excluded_ids:
                    continue
                if photo.get("width", 0) < 900 or photo.get("height", 0) < 900:
                    continue
                img_url = photo.get("src", {}).get("large2x") or photo.get("src", {}).get("original")
                if not img_url:
                    continue
                out = dest_dir / filename
                dl_timeout = 30 if deadline is None else max(3.0, min(30.0, deadline - time.monotonic()))
                r = self.session.get(img_url, timeout=dl_timeout)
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
        pb = self._get_pixabay()
        if pb is not None:
            res = pb.fetch_photo(queries, dest_dir, filename=filename, deadline=deadline)
            self.excluded_ids.update(pb.excluded_ids)
            return res
        raise RuntimeError(f"Could not find a suitable Pexels photo for queries: {queries}")

    def fetch_reel_clips(self, queries: list[str], dest_dir: Path, count: int = 6) -> list[DownloadedMedia]:
        """Fetch real Pexels HD videos (falling back to Pixabay or Pexels photos with Ken Burns if needed)."""
        if not self.api_key:
            pb = self._get_pixabay()
            if pb is not None:
                res = pb.fetch_reel_clips(queries, dest_dir, count=count)
                self.excluded_ids.update(pb.excluded_ids)
                return res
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
            pb = self._get_pixabay()
            if pb is not None:
                res = pb.fetch_reel_clips(queries, dest_dir, count=count)
                self.excluded_ids.update(pb.excluded_ids)
                return res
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


_COMPETITOR_IMAGE_HOSTS = ("thebetterindia.com", "publive.online")


def _is_competitor_url(url: str | None) -> bool:
    low = (url or "").strip().lower()
    return any(host in low for host in _COMPETITOR_IMAGE_HOSTS)


def try_download_primary_photo(
    url: str | None,
    dest_dir: Path,
    credit: str | None = None,
    referer: str | None = None,
) -> DownloadedMedia | None:
    """Attempt to download an actual original web photo (PIB/NGO/newsroom/article photo; never competitor CDNs)."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    if _is_competitor_url(url) or _is_competitor_url(referer):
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
    """Scrape og:image, twitter:image, and high-res inline photos from verified non-competitor source articles."""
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
        if not page_url or not page_url.startswith(("http://", "https://")) or _is_competitor_url(page_url):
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
    """Zero-API-key real photography fetcher via Wikimedia Commons + Wikipedia public APIs."""

    API = "https://commons.wikimedia.org/w/api.php"
    WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"

    _BAD_TITLE_TOKENS = (
        "logo", "flag", "map", "diagram", "chart", "coat of arms",
        "emblem", "seal", "stamp", "icon", "minister", "modi", "rahul",
        "gandhi", "president", "governor", "politician", "screenshot",
        "addressing", "inaugurat", "calling on", "press conference",
        "shri ", "smt ", "smt.", "shri.", "cabinet", "parliament",
        "deputy secretary", "secretary of state", "ambassador", "valedictory",
        ".svg", "wikipedia-logo", "commons-logo",
    )

    _QUERY_STOPWORDS = {
        "the", "and", "for", "with", "from", "into", "that", "this",
        "of", "in", "on", "at", "to", "a", "an", "by", "or",
        "making", "using", "showing", "fresh", "friendly", "natural",
        "happy", "smiling", "young", "modern", "bright", "warm",
        "colorful", "local", "traditional", "small", "big", "real",
        "scene", "photo", "image", "picture", "portrait", "view",
    }

    _CATEGORY_RULES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
        (("solar", "sun", "panel"), ("Category:Solar_energy_in_India", "Category:Renewable_energy_in_India")),
        (
            ("eco", "green", "clean", "waste", "bio", "recycl", "climate", "esg", "sustain", "plastic", "tree", "forest", "environment"),
            ("Category:Environment_of_India", "Category:Nature_of_India", "Category:Renewable_energy_in_India"),
        ),
        (("water", "river", "lake", "rain", "well"), ("Category:Water_in_India",)),
        (("women", "woman", "girl", "female", "mother", "entrepreneur", "livelihood"), ("Category:Women_of_India",)),
        (("farm", "agri", "crop", "soil", "village", "rural", "harvest"), ("Category:Agriculture_in_India", "Category:Villages_in_India")),
        (("school", "student", "college", "teach", "edu", "class", "scholar", "book"), ("Category:Education_in_India",)),
        (("health", "hospital", "doctor", "clinic", "medic", "nurse"), ("Category:Healthcare_in_India",)),
        (("tech", "science", "space", "innovat", "lab", "digital", "startup", "patent"), ("Category:Science_in_India", "Category:Economy_of_India")),
    )

    _DEFAULT_CATEGORIES: tuple[str, ...] = (
        "Category:Environment_of_India",
        "Category:Nature_of_India",
        "Category:Solar_energy_in_India",
        "Category:Women_of_India",
        "Category:Agriculture_in_India",
        "Category:Education_in_India",
        "Category:Science_in_India",
        "Category:Villages_in_India",
    )

    def __init__(self, excluded_ids: set[str] | None = None):
        self.excluded_ids = set(excluded_ids or set())
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    @classmethod
    def _is_bad_title(cls, title: str) -> bool:
        low = title.lower()
        return any(bad in low for bad in cls._BAD_TITLE_TOKENS)

    @classmethod
    def _expand_queries(cls, queries: list[str]) -> list[str]:
        """Turn verbose 6-8 word Pexels-style queries into concise 2-3 word Commons queries."""
        expanded: list[str] = []
        seen: set[str] = set()

        def _add(q: str) -> None:
            q_clean = " ".join(q.split()).strip()
            key = q_clean.lower()
            if q_clean and key not in seen:
                seen.add(key)
                expanded.append(q_clean)

        for raw_q in queries:
            words = re.findall(r"[A-Za-z0-9]+", raw_q)
            if not words:
                continue
            if len(words) <= 3:
                _add(" ".join(words))
                continue
            has_india = any(w.lower() in ("india", "indian") for w in words)
            core = [
                w for w in words
                if w.lower() not in cls._QUERY_STOPWORDS and w.lower() not in ("india", "indian")
            ]
            if not core:
                core = [w for w in words if w.lower() not in ("india", "indian")] or words
            if has_india and len(core) >= 2:
                _add(f"{core[0]} {core[1]} India")
            if len(core) >= 2:
                _add(f"{core[0]} {core[1]}")
            if len(core) >= 4:
                _add(f"{core[2]} {core[3]}")
            elif len(core) == 3:
                _add(f"{core[1]} {core[2]}")

        for fb in ("India solar", "India agriculture", "India village", "India students", "India nature"):
            _add(fb)
        return expanded

    @classmethod
    def _select_fallback_categories(cls, queries: list[str]) -> list[str]:
        blob = " ".join(queries).lower()
        cats: list[str] = []
        for keywords, mapped in cls._CATEGORY_RULES:
            if any(kw in blob for kw in keywords):
                for c in mapped:
                    if c not in cats:
                        cats.append(c)
        for c in cls._DEFAULT_CATEGORIES:
            if c not in cats:
                cats.append(c)
        return cats

    def _api_get_json(
        self,
        api_url: str,
        params: dict[str, Any],
        max_retries: int = 3,
        deadline: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Call MediaWiki API with backoff on cirrussearch-too-busy-error / 429 / 5xx."""
        last_err = ""
        for attempt in range(max_retries):
            if deadline is not None and time.monotonic() >= deadline:
                return None, "deadline_exceeded"
            req_timeout = 20.0 if deadline is None else max(2.0, min(20.0, deadline - time.monotonic()))
            try:
                resp = self.session.get(api_url, params=params, timeout=req_timeout)
            except Exception as exc:
                last_err = str(exc)
                if deadline is not None and time.monotonic() + 1.0 >= deadline:
                    return None, "deadline_exceeded"
                time.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"http_{resp.status_code}"
                wait_s = 1.2 * (attempt + 1)
                if deadline is not None and time.monotonic() + wait_s >= deadline:
                    return None, last_err
                time.sleep(wait_s)
                continue
            if not resp.ok:
                return None, f"http_{resp.status_code}"

            try:
                body = resp.json()
            except Exception as exc:
                return None, str(exc)

            err_code = str((body.get("error") or {}).get("code") or "")
            if err_code in ("cirrussearch-too-busy-error", "maxlag", "ratelimited"):
                last_err = err_code
                wait_s = 1.5 * (attempt + 1)
                if deadline is not None and time.monotonic() + wait_s >= deadline:
                    return None, last_err
                time.sleep(wait_s)
                continue
            if err_code:
                return None, err_code
            return body, ""
        return None, last_err

    def _download_candidate(
        self,
        img_urls: list[str],
        dest_dir: Path,
        out_name: str,
        source_id: str,
        source_label: str,
        source_url: str,
        deadline: float | None = None,
    ) -> DownloadedMedia | None:
        from io import BytesIO

        for img_url in img_urls:
            if not img_url:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                return None
            dl_timeout = 25.0 if deadline is None else max(2.0, min(25.0, deadline - time.monotonic()))
            try:
                ir = self.session.get(img_url, timeout=dl_timeout)
                if not ir.ok or len(ir.content) < 25_000:
                    continue
                with Image.open(BytesIO(ir.content)) as im:
                    rgb = im.convert("RGB")
                    if rgb.width < 800 or rgb.height < 500:
                        continue
                    out = dest_dir / out_name
                    rgb.save(out, format="JPEG", quality=93)
                self.excluded_ids.add(source_id)
                return DownloadedMedia(
                    path=out,
                    is_photo=True,
                    source_id=source_id,
                    source_label=source_label,
                    source_url=source_url,
                    is_representative=False,
                )
            except Exception:
                continue
        return None

    def _consume_commons_pages(
        self,
        pages: dict[str, Any],
        dest_dir: Path,
        results: list[DownloadedMedia],
        count: int,
        prefix: str,
        deadline: float | None = None,
    ) -> None:
        for page_id, page in pages.items():
            if len(results) >= count:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            wm_id = f"wm_{page_id}"
            if wm_id in self.excluded_ids:
                continue
            title = str(page.get("title", ""))
            if self._is_bad_title(title):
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
            urls = [u for u in (info.get("thumburl"), info.get("url")) if u]
            if not urls:
                continue
            item = self._download_candidate(
                urls,
                dest_dir,
                f"{prefix}_{len(results):02d}_{page_id}.jpg",
                source_id=wm_id,
                source_label=f"Wikimedia Commons ({title or wm_id})",
                source_url=info.get("descriptionurl") or urls[0],
                deadline=deadline,
            )
            if item is not None:
                results.append(item)

    def _fetch_wikipedia_pageimages(
        self,
        queries: list[str],
        dest_dir: Path,
        results: list[DownloadedMedia],
        count: int,
        prefix: str,
        deadline: float | None = None,
    ) -> None:
        """Fallback: English Wikipedia search + curated lead pageimages (separate search cluster)."""
        for q in queries:
            if len(results) >= count:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            body, _ = self._api_get_json(
                self.WIKIPEDIA_API,
                {
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": q,
                    "gsrlimit": 8,
                    "prop": "pageimages",
                    "piprop": "original|thumbnail",
                    "pithumbsize": 1280,
                },
                max_retries=2,
                deadline=deadline,
            )
            if not body:
                continue
            pages = (body.get("query") or {}).get("pages") or {}
            for page_id, page in pages.items():
                if len(results) >= count:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                wp_id = f"wp_{page_id}"
                if wp_id in self.excluded_ids:
                    continue
                title = str(page.get("title", ""))
                thumb = page.get("thumbnail") or {}
                orig = page.get("original") or {}
                orig_url = str(orig.get("source") or "")
                thumb_url = str(thumb.get("source") or "")
                if not orig_url and not thumb_url:
                    continue
                url_name = (orig_url or thumb_url).rsplit("/", 1)[-1]
                if self._is_bad_title(title) or self._is_bad_title(url_name):
                    continue
                if orig and (int(orig.get("width") or 0) < 800 or int(orig.get("height") or 0) < 500):
                    continue
                urls = [u for u in (thumb_url, orig_url) if u]
                item = self._download_candidate(
                    urls,
                    dest_dir,
                    f"{prefix}_wp_{len(results):02d}_{page_id}.jpg",
                    source_id=wp_id,
                    source_label=f"Wikipedia Commons ({title or wp_id})",
                    source_url=f"https://en.wikipedia.org/?curid={page_id}",
                    deadline=deadline,
                )
                if item is not None:
                    results.append(item)
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(0.3)

    def _fetch_category_photos(
        self,
        queries: list[str],
        dest_dir: Path,
        results: list[DownloadedMedia],
        count: int,
        prefix: str,
        deadline: float | None = None,
    ) -> None:
        """Guaranteed SQL-backed Commons category fallback (zero CirrusSearch load)."""
        for cat in self._select_fallback_categories(queries):
            if len(results) >= count:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            body, _ = self._api_get_json(
                self.API,
                {
                    "action": "query",
                    "format": "json",
                    "generator": "categorymembers",
                    "gcmtitle": cat,
                    "gcmtype": "file",
                    "gcmlimit": 25,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "iiurlwidth": 1280,
                },
                max_retries=2,
                deadline=deadline,
            )
            if not body:
                continue
            pages = (body.get("query") or {}).get("pages") or {}
            self._consume_commons_pages(pages, dest_dir, results, count, prefix, deadline=deadline)
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(0.3)

    def fetch_photos(
        self,
        queries: list[str],
        dest_dir: Path,
        count: int = 1,
        prefix: str = "wm",
        deadline: float | None = None,
    ) -> list[DownloadedMedia]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        results: list[DownloadedMedia] = []
        search_pool = self._expand_queries(queries)
        consecutive_busy = 0

        # Stage 1: Wikimedia Commons CirrusSearch with shortened queries + retry/backoff
        for q in search_pool:
            if len(results) >= count:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            if consecutive_busy >= 3:
                break
            body, err = self._api_get_json(
                self.API,
                {
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrnamespace": 6,
                    "gsrsearch": f"filetype:bitmap {q}",
                    "gsrlimit": 10,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "iiurlwidth": 1280,
                },
                max_retries=3 if deadline is None else 1,
                deadline=deadline,
            )
            if err == "cirrussearch-too-busy-error":
                consecutive_busy += 1
                continue
            consecutive_busy = 0
            if body:
                pages = (body.get("query") or {}).get("pages") or {}
                self._consume_commons_pages(pages, dest_dir, results, count, prefix, deadline=deadline)
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(0.4)

        # Stage 2: English Wikipedia pageimages search (separate search index)
        if len(results) < count and (deadline is None or time.monotonic() < deadline):
            wp_queries = list(queries) + search_pool[:4]
            self._fetch_wikipedia_pageimages(wp_queries, dest_dir, results, count, prefix, deadline=deadline)

        # Stage 3: Wikimedia Commons SQL categorymembers (immune to CirrusSearch overload)
        if len(results) < count and (deadline is None or time.monotonic() < deadline):
            self._fetch_category_photos(queries, dest_dir, results, count, prefix, deadline=deadline)

        return results

    def fetch_photo(
        self,
        queries: list[str],
        dest_dir: Path,
        filename: str = "post_photo.jpg",
        deadline: float | None = None,
    ) -> DownloadedMedia:
        items = self.fetch_photos(queries, dest_dir, count=1, prefix="wm_post", deadline=deadline)
        if not items:
            raise RuntimeError(f"Could not find a suitable Wikimedia Commons photo for queries: {queries}")
        chosen = items[0]
        final = dest_dir / filename
        chosen.path.replace(final)
        chosen.path = final
        return chosen

    def fetch_reel_clips(
        self,
        queries: list[str],
        dest_dir: Path,
        count: int = 5,
        deadline: float | None = None,
    ) -> list[DownloadedMedia]:
        """Fetch real high-resolution Wikimedia Commons photos for Ken Burns Reel shots."""
        return self.fetch_photos(queries, dest_dir, count=count, prefix="wm_reel", deadline=deadline)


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
            resp = requests.post(url, headers=headers, json=payload, timeout=60)
            if not resp.ok:
                # Fallback to eleven_multilingual_v2 if eleven_v4 returns 400/422 on account
                if take_idx == 1 and payload["model_id"] == "eleven_v4" and resp.status_code in (400, 422):
                    payload["model_id"] = "eleven_multilingual_v2"
                    resp = requests.post(url, headers=headers, json=payload, timeout=60)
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
