"""Telegram Updates & Notifications helper (zero Gemini API calls).

Provides:
- Local `posts/` missing-asset checks for scheduled items in `publish.json`.
- Daily Telegram reminders of upcoming scheduled posts (topic, date/time IST, missing assets check).
- Clean caption summaries for Instagram upload/publish confirmation alerts.

Usage:
    python3 -m automation.telegram_alerts                 # today + tomorrow IST
    python3 -m automation.telegram_alerts --days 3        # next 3 days IST
    python3 -m automation.telegram_alerts --date 2026-12-27 --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from automation.config import IST, LOCKED_IG_USERNAME, POSTS_DIR, REPO_ROOT
from automation.notify import send_notification


_STATUS_ICONS = {
    "planned": "⏳",
    "published": "✅",
    "hold": "⏸️",
    "held": "⏸️",
    "failed": "❌",
}


def resolve_local_post_file(media_ref: str, date_dir: Path | None = None) -> Path | None:
    """Resolve a raw GitHub URL or relative path to its local file path under `posts/`.

    Returns the resolved local `Path` if the reference points into `posts/`, or `None` for
    external non-repo URLs.
    """
    raw = (media_ref or "").strip()
    if not raw:
        return None

    # Local relative or absolute path directly referencing posts/
    if not raw.startswith(("http://", "https://")):
        cand = Path(raw)
        if cand.is_absolute():
            return cand
        if raw.startswith("posts/"):
            return REPO_ROOT / raw
        if date_dir is not None:
            return date_dir / raw
        return REPO_ROOT / raw

    parsed = urlparse(raw)
    url_path = unquote(parsed.path or "")
    match = re.search(r"/(posts/.+)$", url_path)
    if match:
        return REPO_ROOT / match.group(1)
    return None


def check_item_local_assets(item: dict[str, Any], date_dir: Path | None = None) -> list[str]:
    """Verify every `media` and `cover` file for a scheduled item exists locally under `posts/`.

    Returns a list of human-readable missing-file paths (e.g. `posts/2026-12-27/reel.mp4`).
    """
    refs: list[str] = [str(u) for u in (item.get("media") or []) if str(u).strip()]
    cover = str(item.get("cover") or "").strip()
    if cover:
        refs.append(cover)

    if not refs:
        return ["(no media files listed in publish.json)"]

    missing: list[str] = []
    for ref in refs:
        local_path = resolve_local_post_file(ref, date_dir=date_dir)
        if local_path is None:
            continue  # External URL checked remotely at publish time
        if not local_path.is_file() or local_path.stat().st_size == 0:
            try:
                rel = str(local_path.relative_to(REPO_ROOT))
            except ValueError:
                rel = str(local_path)
            missing.append(rel)
    return missing


def extract_item_topic(item: dict[str, Any], max_chars: int = 80) -> str:
    """Return a concise topic label from an item's topic/title/category/caption."""
    for key in ("topic", "title", "headline"):
        val = str(item.get(key) or "").strip()
        if val:
            return val[:max_chars]

    category = str(item.get("category") or "").strip()
    caption = str(item.get("caption") or "").strip()
    first_sentence = ""
    if caption:
        # Strip leading/trailing whitespace & hashtags for a clean headline snippet
        no_tags = re.sub(r"#\S+", "", caption).strip()
        first_line = no_tags.splitlines()[0].strip() if no_tags else ""
        parts = re.split(r"(?<=[.!?।])\s+", first_line, maxsplit=1)
        first_sentence = (parts[0] if parts else first_line).strip()

    if category and first_sentence:
        cat_label = category.replace("_", " ").strip().title()
        snippet = first_sentence[: max(24, max_chars - len(cat_label) - 3)]
        if len(first_sentence) > len(snippet):
            snippet = snippet.rstrip(" ,;:-") + "…"
        return f"{cat_label}: {snippet}"
    if first_sentence:
        return (first_sentence[: max_chars - 1].rstrip(" ,;:-") + "…") if len(first_sentence) > max_chars else first_sentence
    if category:
        return category.replace("_", " ").strip().title()
    return f"{item.get('type', 'post')} ({item.get('id', 'item')})"


def summarize_caption(caption: str, max_chars: int = 240) -> str:
    """Return a clean, single-block caption summary for Telegram publish confirmations."""
    cleaned = re.sub(r"\s+", " ", (caption or "").strip())
    if not cleaned:
        return "(no caption — Story/visual only)"
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max_chars - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "…"


_ALLOWED_HANDLES = frozenset(
    {
        "",
        "impact",
        "theimpactstory",
        "@theimpactstory",
        LOCKED_IG_USERNAME.lower(),
        f"@{LOCKED_IG_USERNAME.lower()}",
    }
)


def _find_page_lock_violation(doc: dict[str, Any], date_str: str) -> str:
    """Return a clear error string if publish.json targets any account other than @theimpactstory."""
    from automation.config import LOCKED_FB_PAGE_ID, LOCKED_IG_USER_ID

    lock = doc.get("page_lock") or {}
    if (
        str(lock.get("instagram_user_id")) != LOCKED_IG_USER_ID
        or str(lock.get("facebook_page_id")) != LOCKED_FB_PAGE_ID
    ):
        return (
            f"PAGE LOCK VIOLATION in posts/{date_str}/publish.json: "
            f"expected IG={LOCKED_IG_USER_ID}, FB={LOCKED_FB_PAGE_ID}, got {lock}"
        )
    for key in ("handle", "account", "page_key", "brand", "ig_username"):
        val = str(doc.get(key) or "").strip()
        if val and val.lower() not in _ALLOWED_HANDLES:
            return (
                f"PAGE LOCK VIOLATION in posts/{date_str}/publish.json: "
                f"{key}={val!r} is forbidden (project is locked to @{LOCKED_IG_USERNAME} only)"
            )
    for item in doc.get("items", []):
        if not isinstance(item, dict):
            continue
        for key in ("handle", "account", "page_key", "brand", "ig_username"):
            val = str(item.get(key) or "").strip()
            if val and val.lower() not in _ALLOWED_HANDLES:
                return (
                    f"PAGE LOCK VIOLATION in posts/{date_str}/publish.json item '{item.get('id', '?')}': "
                    f"{key}={val!r} is forbidden (project is locked to @{LOCKED_IG_USERNAME} only)"
                )
    return ""


def collect_upcoming_schedule(
    start_date: dt.date | None = None,
    *,
    days: int = 2,
) -> list[dict[str, Any]]:
    """Inspect `posts/<YYYY-MM-DD>/publish.json` across `days` starting at `start_date` (IST)."""
    base_date = start_date or dt.datetime.now(IST).date()
    day_reports: list[dict[str, Any]] = []

    for offset in range(max(1, days)):
        day = base_date + dt.timedelta(days=offset)
        date_str = day.isoformat()
        date_dir = POSTS_DIR / date_str
        pub_file = date_dir / "publish.json"

        if not pub_file.is_file():
            day_reports.append(
                {
                    "date": date_str,
                    "exists": False,
                    "error": f"Missing posts/{date_str}/publish.json",
                    "items": [],
                }
            )
            continue

        try:
            doc = json.loads(pub_file.read_text(encoding="utf-8"))
        except Exception as exc:
            day_reports.append(
                {
                    "date": date_str,
                    "exists": True,
                    "error": f"Invalid JSON in posts/{date_str}/publish.json: {exc}",
                    "items": [],
                }
            )
            continue

        lock_err = _find_page_lock_violation(doc, date_str)
        if lock_err:
            day_reports.append(
                {
                    "date": date_str,
                    "exists": True,
                    "error": lock_err,
                    "items": [],
                }
            )
            continue

        parsed_items: list[dict[str, Any]] = []
        for item in doc.get("items", []):
            status = str(item.get("status") or "planned").strip().lower()
            if item.get("last_error") and status == "planned":
                status = "failed"
            missing_files = check_item_local_assets(item, date_dir=date_dir)
            parsed_items.append(
                {
                    "id": str(item.get("id") or "?"),
                    "slot": str(item.get("slot") or item.get("publish_at") or "??:??"),
                    "type": str(item.get("type") or "post"),
                    "handle": f"@{LOCKED_IG_USERNAME}",
                    "topic": extract_item_topic(item),
                    "status": status,
                    "missing_files": missing_files,
                    "permalink": str((item.get("permalinks") or {}).get("instagram") or ""),
                    "last_error": item.get("last_error"),
                }
            )

        day_reports.append(
            {
                "date": date_str,
                "exists": True,
                "error": "",
                "items": parsed_items,
            }
        )

    return day_reports


def build_daily_reminder_message(
    target_date: dt.date | None = None,
    *,
    days: int = 2,
) -> tuple[str, list[str], str]:
    """Build `(title, body_lines, level)` for the daily Telegram schedule & missing-asset reminder."""
    now_ist = dt.datetime.now(IST)
    base_date = target_date or now_ist.date()
    reports = collect_upcoming_schedule(base_date, days=days)

    lines: list[str] = []
    missing_asset_alerts: list[str] = []
    has_today_missing_kit = False
    total_planned = 0

    for idx, rep in enumerate(reports):
        date_str = rep["date"]
        day_tag = "Today" if date_str == now_ist.date().isoformat() else (
            "Tomorrow" if date_str == (now_ist.date() + dt.timedelta(days=1)).isoformat() else date_str
        )
        lines.append(f"📅 {day_tag} ({date_str}):")

        if not rep["exists"]:
            if idx == 0:
                has_today_missing_kit = True
                lines.append(f"  🚨 No publish.json found at posts/{date_str}/publish.json")
            else:
                lines.append(f"  ℹ️ Not built yet (posts/{date_str}/publish.json pending)")
            continue

        if rep["error"]:
            has_today_missing_kit = True
            lines.append(f"  🚨 {rep['error']}")
            continue

        if not rep["items"]:
            lines.append("  • No items scheduled.")
            continue

        for it in rep["items"]:
            icon = _STATUS_ICONS.get(it["status"], "•")
            if it["status"] == "planned":
                total_planned += 1

            asset_note = "✅ assets OK"
            if it["missing_files"]:
                asset_note = f"🚨 MISSING: {', '.join(it['missing_files'])}"
                if it["status"] != "published":
                    missing_asset_alerts.append(
                        f"{date_str} {it['slot']} IST ({it['id']}): {', '.join(it['missing_files'])}"
                    )

            line = (
                f"  {icon} {it['slot']} IST | {it['handle']} | {it['id']} ({it['type']}) — "
                f"{it['topic']} [{it['status']}] | {asset_note}"
            )
            if it["status"] == "published" and it["permalink"]:
                line += f"\n     🔗 {it['permalink']}"
            lines.append(line)

    if missing_asset_alerts:
        lines.append("")
        lines.append("🚨 Missing Asset Check — Action Needed:")
        for alert in missing_asset_alerts:
            lines.append(f"  • {alert}")
    elif not has_today_missing_kit:
        lines.append("")
        lines.append(f"✅ Missing assets check passed ({total_planned} upcoming planned slot(s) verified in posts/).")

    if has_today_missing_kit or missing_asset_alerts:
        level = "warning"
        title = f"Daily Schedule Reminder ({base_date.isoformat()}) — Missing Assets Detected"
    else:
        level = "info"
        title = f"📋 Daily Schedule Reminder ({base_date.isoformat()} · {now_ist.strftime('%H:%M IST')})"

    return title, lines, level


def send_daily_reminder(
    target_date: dt.date | None = None,
    *,
    days: int = 2,
    dry_run: bool = False,
) -> bool:
    """Send the daily schedule & missing-assets reminder to Telegram."""
    title, lines, level = build_daily_reminder_message(target_date, days=days)
    if dry_run:
        print(f"[DRY-RUN] {title}\n" + "\n".join(lines), flush=True)
        return True
    return send_notification(
        title,
        lines,
        level=level,
        include_run_url=(level in ("warning", "error")),
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Send Telegram daily schedule reminder & missing-assets check (zero Gemini calls)."
    )
    parser.add_argument("--date", default="", help="Start date YYYY-MM-DD (default: today IST)")
    parser.add_argument("--days", type=int, default=2, help="Number of days to include (default: 2 = today + tomorrow)")
    parser.add_argument("--dry-run", action="store_true", help="Print reminder to stdout without sending to Telegram")
    args = parser.parse_args()

    target = dt.date.fromisoformat(args.date) if args.date else None
    send_daily_reminder(target, days=args.days, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
