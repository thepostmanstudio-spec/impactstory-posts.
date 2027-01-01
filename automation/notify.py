"""Notification helpers (Telegram, Discord, and GitHub Actions Step Summary)."""
from __future__ import annotations

import os
import re
from pathlib import Path

import requests

_LEVEL_ICONS = {
    "success": "✅",
    "warning": "⚠️",
    "error": "🚨",
    "info": "",
}


def github_run_url() -> str | None:
    """Return the current GitHub Actions workflow run URL when running in CI."""
    server = os.getenv("GITHUB_SERVER_URL", "").strip().rstrip("/")
    repo = os.getenv("GITHUB_REPOSITORY", "").strip().strip("/")
    run_id = os.getenv("GITHUB_RUN_ID", "").strip()
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_MAX_MEDIA_CAPTION_LEN = 1024
TELEGRAM_MAX_VIDEO_BYTES = 50 * 1024 * 1024  # Telegram Bot API 50 MB upload cap
TELEGRAM_ALERT_PREFIX = "[THEIMPACTSTORY]"


def ensure_telegram_prefix(text: str) -> str:
    """Ensure every outbound Telegram message/alert from this project starts with `[THEIMPACTSTORY]`."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if cleaned.upper().startswith(TELEGRAM_ALERT_PREFIX):
        return cleaned
    return f"{TELEGRAM_ALERT_PREFIX} {cleaned}"


def _resolve_telegram_creds(chat_id: str | None = None, token: str | None = None) -> tuple[str, str]:
    tg_token = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
    tg_chat = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
    return tg_token, tg_chat


def split_telegram_message(text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LEN) -> list[str]:
    """Split a long Telegram message cleanly into sequential chunks <= max_length without truncating."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_length:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    min_soft_split = max(1, max_length // 4)

    while len(remaining) > max_length:
        window = remaining[:max_length]
        split_at = -1

        # Prefer paragraph break, then line break, then word boundary
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx >= min_soft_split:
                split_at = idx
                break

        if split_at == -1:
            # Try any line/space break before hard-splitting an unbroken token
            for sep in ("\n", " "):
                idx = window.rfind(sep)
                if idx > 0:
                    split_at = idx
                    break

        if split_at == -1:
            chunk = remaining[:max_length]
            remaining = remaining[max_length:]
        else:
            chunk = remaining[:split_at].rstrip()
            remaining = remaining[split_at:].lstrip()

        if chunk:
            chunks.append(chunk)

    if remaining:
        chunks.append(remaining)
    return chunks


def _send_single_telegram_chunk(
    text: str,
    *,
    tg_token: str,
    tg_chat: str,
    reply_to_message_id: int | None = None,
    disable_web_page_preview: bool = False,
) -> int | None:
    payload: dict[str, object] = {
        "chat_id": tg_chat,
        "text": text,
        "disable_web_page_preview": disable_web_page_preview,
    }
    thread_id = os.getenv("TELEGRAM_THREAD_ID", "").strip()
    if thread_id.isdigit():
        payload["message_thread_id"] = int(thread_id)
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
        payload["allow_sending_without_reply"] = True

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            json=payload,
            timeout=20,
        )
        if not resp.ok:
            print(f"[notify] Telegram HTTP {resp.status_code}: {resp.text[:300]}")
            return None
        data = resp.json()
        if not data.get("ok"):
            print(f"[notify] Telegram API error: {data}")
            return None
        result = data.get("result") or {}
        mid = result.get("message_id")
        return int(mid) if mid is not None else 0
    except Exception as exc:
        print(f"[notify] Telegram send failed: {exc}")
        return None


def send_telegram_message_returning_id(
    text: str,
    *,
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
    disable_web_page_preview: bool = False,
) -> int | None:
    """Send a Telegram message (splitting cleanly if >4096 chars) and return the first message_id."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    if not tg_token or not tg_chat:
        return None

    prefixed = ensure_telegram_prefix(text)
    chunks = split_telegram_message(prefixed, TELEGRAM_MAX_MESSAGE_LEN)
    if not chunks:
        return None

    first_id: int | None = None
    for idx, chunk in enumerate(chunks):
        mid = _send_single_telegram_chunk(
            chunk,
            tg_token=tg_token,
            tg_chat=tg_chat,
            reply_to_message_id=reply_to_message_id if idx == 0 else None,
            disable_web_page_preview=disable_web_page_preview,
        )
        if mid is None:
            return None
        if idx == 0:
            first_id = mid
    return first_id


def send_telegram_message(
    text: str,
    *,
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
    disable_web_page_preview: bool = False,
) -> bool:
    """Send a Telegram message via Bot API without truncation, splitting >4096 chars cleanly.

    Returns True if all chunks were delivered.
    """
    return (
        send_telegram_message_returning_id(
            text,
            chat_id=chat_id,
            token=token,
            reply_to_message_id=reply_to_message_id,
            disable_web_page_preview=disable_web_page_preview,
        )
        is not None
    )


def edit_telegram_message(
    message_id: int,
    text: str,
    *,
    chat_id: str | None = None,
    token: str | None = None,
    disable_web_page_preview: bool = False,
) -> bool:
    """Edit an existing Telegram message in place (used for live progress updates)."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    cleaned = ensure_telegram_prefix(text)
    if not tg_token or not tg_chat or not cleaned or len(cleaned) > TELEGRAM_MAX_MESSAGE_LEN:
        return False

    payload: dict[str, object] = {
        "chat_id": tg_chat,
        "message_id": int(message_id),
        "text": cleaned,
        "disable_web_page_preview": disable_web_page_preview,
    }
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{tg_token}/editMessageText",
            json=payload,
            timeout=20,
        )
        if not resp.ok:
            if "message is not modified" in resp.text.lower():
                return True
            print(f"[notify] Telegram editMessageText HTTP {resp.status_code}: {resp.text[:300]}")
            return False
        data = resp.json()
        if not data.get("ok"):
            desc = str(data.get("description") or "").lower()
            if "message is not modified" in desc:
                return True
            print(f"[notify] Telegram editMessageText API error: {data}")
            return False
        return True
    except Exception as exc:
        print(f"[notify] Telegram edit failed: {exc}")
        return False


def update_or_send_telegram_message(
    ack_message_id: int | None,
    text: str,
    *,
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
    disable_web_page_preview: bool = False,
) -> bool:
    """Update an acknowledgement message with chunk 1 and send any remaining >4096-char chunks sequentially."""
    prefixed = ensure_telegram_prefix(text)
    chunks = split_telegram_message(prefixed, TELEGRAM_MAX_MESSAGE_LEN)
    if not chunks:
        return False

    if ack_message_id:
        if edit_telegram_message(
            ack_message_id,
            chunks[0],
            chat_id=chat_id,
            token=token,
            disable_web_page_preview=disable_web_page_preview,
        ):
            all_ok = True
            for chunk in chunks[1:]:
                if not send_telegram_message(
                    chunk,
                    chat_id=chat_id,
                    token=token,
                    disable_web_page_preview=disable_web_page_preview,
                ):
                    all_ok = False
            return all_ok

    return send_telegram_message(
        prefixed,
        chat_id=chat_id,
        token=token,
        reply_to_message_id=reply_to_message_id,
        disable_web_page_preview=disable_web_page_preview,
    )


def send_telegram_video(
    video_path: str | Path,
    *,
    caption: str = "",
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
    supports_streaming: bool = True,
) -> bool:
    """Upload and send a local MP4 video via Telegram `sendVideo` when strictly under 50 MB."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    path = Path(video_path)
    if not tg_token or not tg_chat or not path.is_file():
        return False

    size_bytes = path.stat().st_size
    if size_bytes <= 0 or size_bytes >= TELEGRAM_MAX_VIDEO_BYTES:
        print(
            f"[notify] Skipping sendVideo for {path.name}: size {size_bytes / (1024 * 1024):.2f} MB "
            "is outside Telegram's 50 MB limit."
        )
        return False

    clean_cap = ensure_telegram_prefix(caption) if (caption or "").strip() else ""
    overflow_caption = ""
    if len(clean_cap) > TELEGRAM_MAX_MEDIA_CAPTION_LEN:
        overflow_caption = clean_cap
        clean_cap = ""

    data: dict[str, object] = {
        "chat_id": tg_chat,
        "supports_streaming": "true" if supports_streaming else "false",
    }
    if clean_cap:
        data["caption"] = clean_cap
    if reply_to_message_id is not None:
        data["reply_to_message_id"] = str(reply_to_message_id)
        data["allow_sending_without_reply"] = "true"

    try:
        with path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendVideo",
                data=data,
                files={"video": (path.name, fh, "video/mp4")},
                timeout=120,
            )
        if not resp.ok:
            print(f"[notify] Telegram sendVideo HTTP {resp.status_code}: {resp.text[:300]}")
            return False
        body = resp.json()
        if not body.get("ok"):
            print(f"[notify] Telegram sendVideo API error: {body}")
            return False
    except Exception as exc:
        print(f"[notify] Telegram sendVideo failed: {exc}")
        return False

    if overflow_caption:
        return send_telegram_message(
            overflow_caption,
            chat_id=tg_chat,
            token=tg_token,
            reply_to_message_id=reply_to_message_id,
        )
    return True


def send_telegram_photo(
    photo_path: str | Path,
    *,
    caption: str = "",
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
) -> bool:
    """Upload and send a local image via Telegram `sendPhoto` (never truncating captions)."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    path = Path(photo_path)
    if not tg_token or not tg_chat or not path.is_file():
        return False

    clean_cap = ensure_telegram_prefix(caption) if (caption or "").strip() else ""
    overflow_caption = ""
    if len(clean_cap) > TELEGRAM_MAX_MEDIA_CAPTION_LEN:
        overflow_caption = clean_cap
        clean_cap = ""

    data: dict[str, object] = {"chat_id": tg_chat}
    if clean_cap:
        data["caption"] = clean_cap
    if reply_to_message_id is not None:
        data["reply_to_message_id"] = str(reply_to_message_id)
        data["allow_sending_without_reply"] = "true"

    suffix = path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"

    try:
        with path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendPhoto",
                data=data,
                files={"photo": (path.name, fh, mime)},
                timeout=60,
            )
        if not resp.ok:
            print(f"[notify] Telegram sendPhoto HTTP {resp.status_code}: {resp.text[:300]}")
            return False
        body = resp.json()
        if not body.get("ok"):
            print(f"[notify] Telegram sendPhoto API error: {body}")
            return False
    except Exception as exc:
        print(f"[notify] Telegram sendPhoto failed: {exc}")
        return False

    if overflow_caption:
        return send_telegram_message(
            overflow_caption,
            chat_id=tg_chat,
            token=tg_token,
            reply_to_message_id=reply_to_message_id,
        )
    return True


def send_telegram_document(
    file_path: str | Path,
    *,
    caption: str = "",
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
) -> bool:
    """Upload and send a file via Telegram `sendDocument` (preserves PNG alpha transparency)."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    path = Path(file_path)
    if not tg_token or not tg_chat or not path.is_file():
        return False

    clean_cap = ensure_telegram_prefix(caption) if (caption or "").strip() else ""
    overflow_caption = ""
    if len(clean_cap) > TELEGRAM_MAX_MEDIA_CAPTION_LEN:
        overflow_caption = clean_cap
        clean_cap = ""

    data: dict[str, object] = {"chat_id": tg_chat}
    if clean_cap:
        data["caption"] = clean_cap
    if reply_to_message_id is not None:
        data["reply_to_message_id"] = str(reply_to_message_id)
        data["allow_sending_without_reply"] = "true"

    try:
        with path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendDocument",
                data=data,
                files={"document": (path.name, fh)},
                timeout=90,
            )
        if not resp.ok:
            print(f"[notify] Telegram sendDocument HTTP {resp.status_code}: {resp.text[:300]}")
            return False
        body = resp.json()
        if not body.get("ok"):
            print(f"[notify] Telegram sendDocument API error: {body}")
            return False
    except Exception as exc:
        print(f"[notify] Telegram sendDocument failed: {exc}")
        return False

    if overflow_caption:
        return send_telegram_message(
            overflow_caption,
            chat_id=tg_chat,
            token=tg_token,
            reply_to_message_id=reply_to_message_id,
        )
    return True


def send_telegram_audio(
    audio_path: str | Path,
    *,
    caption: str = "",
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
) -> bool:
    """Upload and send an audio/voiceover file via Telegram `sendAudio`."""
    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    path = Path(audio_path)
    if not tg_token or not tg_chat or not path.is_file():
        return False

    clean_cap = ensure_telegram_prefix(caption) if (caption or "").strip() else ""
    overflow_caption = ""
    if len(clean_cap) > TELEGRAM_MAX_MEDIA_CAPTION_LEN:
        overflow_caption = clean_cap
        clean_cap = ""

    data: dict[str, object] = {"chat_id": tg_chat}
    if clean_cap:
        data["caption"] = clean_cap
    if reply_to_message_id is not None:
        data["reply_to_message_id"] = str(reply_to_message_id)
        data["allow_sending_without_reply"] = "true"

    mime = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/wav"
    try:
        with path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendAudio",
                data=data,
                files={"audio": (path.name, fh, mime)},
                timeout=90,
            )
        if not resp.ok:
            print(f"[notify] Telegram sendAudio HTTP {resp.status_code}: {resp.text[:300]}")
            return False
        body = resp.json()
        if not body.get("ok"):
            print(f"[notify] Telegram sendAudio API error: {body}")
            return False
    except Exception as exc:
        print(f"[notify] Telegram sendAudio failed: {exc}")
        return False

    if overflow_caption:
        return send_telegram_message(
            overflow_caption,
            chat_id=tg_chat,
            token=tg_token,
            reply_to_message_id=reply_to_message_id,
        )
    return True


def send_notification(
    title: str,
    lines: list[str],
    *,
    level: str = "info",
    include_run_url: bool = False,
    disable_web_page_preview: bool = False,
) -> None:
    """Emit summary to stdout, GitHub Step Summary, Telegram, and optionally Discord."""
    icon = _LEVEL_ICONS.get(level, "")
    decorated_title = title
    if icon and not title.startswith(icon):
        decorated_title = f"{icon} {title}"
    decorated_title = ensure_telegram_prefix(decorated_title)

    out_lines = [ln for ln in lines if ln]
    if include_run_url or level in ("warning", "error"):
        run_url = github_run_url()
        if run_url and not any(run_url in ln for ln in out_lines):
            out_lines.append(f"Logs: {run_url}")

    body = "\n".join(out_lines)
    full_text = f"{decorated_title}\n\n{body}" if out_lines else decorated_title
    print(full_text)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(f"## {decorated_title}\n\n")
                for ln in out_lines:
                    fh.write(f"- {ln}\n")
                fh.write("\n")
        except Exception:
            pass

    send_telegram_message(full_text, disable_web_page_preview=disable_web_page_preview)

    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        try:
            requests.post(
                discord_url,
                json={"content": full_text[:1950]},
                timeout=15,
            )
        except Exception as exc:
            print(f"[notify] Discord send failed: {exc}")


def format_post_status_line(
    *,
    ok: bool,
    post_type: str,
    topic: str,
    link: str = "",
    error: str = "",
) -> str:
    """Format a strict one-line Telegram status alert: `[BRAND] ✅ Type | Topic | Link`."""
    icon = "✅" if ok else "❌"
    type_label = (post_type or "post").strip().capitalize()
    clean_topic = re.sub(r"\s+", " ", (topic or type_label).strip())
    if len(clean_topic) > 65:
        clean_topic = clean_topic[:64].rstrip(" ,;:-|—-") + "…"

    if ok:
        clean_link = re.sub(r"\s+", " ", (link or "").strip())
        if not clean_link or "no permalink" in clean_link.lower():
            clean_link = "Live"
        body = f"{icon} {type_label} | {clean_topic} | {clean_link}"
    else:
        clean_err = re.sub(r"\s+", " ", (error or "Publish failed").strip())
        if len(clean_err) > 100:
            clean_err = clean_err[:99].rstrip(" ,;:-") + "…"
        body = f"{icon} {type_label} | {clean_topic} | FAILED: {clean_err}"
    return ensure_telegram_prefix(body)


def send_post_status_alert(
    *,
    ok: bool,
    post_type: str,
    topic: str,
    link: str = "",
    error: str = "",
) -> bool:
    """Send a strict one-line Telegram post done/fail alert (plus stdout + GitHub Step Summary)."""
    line = format_post_status_line(
        ok=ok,
        post_type=post_type,
        topic=topic,
        link=link,
        error=error,
    )
    print(line)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(f"- {line}\n")
        except Exception:
            pass

    return send_telegram_message(line, disable_web_page_preview=True)


_PLATFORM_DISPLAY_NAMES: dict[str, str] = {
    "instagram": "Instagram",
    "facebook": "Facebook",
    "youtube": "YouTube",
    "linkedin": "LinkedIn",
    "x": "X",
    "twitter": "X",
    "website": "Website",
}


def format_consolidated_channel_report(
    channel_name: str,
    platform_results: list[dict[str, str]],
) -> str:
    """Format ONE clean consolidated Telegram report per channel run.

    Exact structure:
    📢 Channel: [CHANNEL_NAME]

    1. [Platform Name]
    Status: SUCCESS / FAIL
    Link: [Full Published URL or N/A]
    """
    chan = (channel_name or "@theimpactstory").strip()
    blocks: list[str] = [f"📢 Channel: {chan}"]
    for idx, entry in enumerate(platform_results, start=1):
        raw_plat = str(entry.get("platform") or "").strip()
        plat_name = _PLATFORM_DISPLAY_NAMES.get(raw_plat.lower(), raw_plat or "Platform")
        ok = str(entry.get("status") or "").strip().upper() == "SUCCESS"
        status_str = "SUCCESS" if ok else "FAIL"
        raw_link = str(entry.get("link") or "").strip()
        link_str = raw_link if (ok and raw_link.startswith("http")) else "N/A"
        blocks.append(f"{idx}. {plat_name}\nStatus: {status_str}\nLink: {link_str}")
    return "\n\n".join(blocks)


def send_consolidated_channel_report(
    channel_name: str,
    platform_results: list[dict[str, str]],
    *,
    chat_id: str | None = None,
    token: str | None = None,
) -> bool:
    """Send ONE consolidated Telegram message per channel run (no extra prefix or error dumps)."""
    if not platform_results:
        return False
    report = format_consolidated_channel_report(channel_name, platform_results)
    print(report)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(f"```\n{report}\n```\n\n")
        except Exception:
            pass

    tg_token, tg_chat = _resolve_telegram_creds(chat_id=chat_id, token=token)
    if not tg_token or not tg_chat:
        return False
    chunks = split_telegram_message(report, TELEGRAM_MAX_MESSAGE_LEN)
    ok_all = True
    for chunk in chunks:
        mid = _send_single_telegram_chunk(
            chunk,
            tg_token=tg_token,
            tg_chat=tg_chat,
            disable_web_page_preview=True,
        )
        if mid is None:
            ok_all = False
    return ok_all


def send_failure_alert(
    title: str,
    error: Exception | str,
    context_lines: list[str] | None = None,
) -> None:
    """Send a concise one-line failure alert to Telegram (full details in stdout + Step Summary)."""
    err_type = type(error).__name__ if isinstance(error, Exception) else "Error"
    err_msg = str(error).strip() or err_type
    lines = list(context_lines or [])
    lines.append(f"Error ({err_type}): {err_msg}")
    run_url = github_run_url()
    if run_url:
        lines.append(f"Logs: {run_url}")

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(f"## {ensure_telegram_prefix(title)}\n\n")
                for ln in lines:
                    fh.write(f"- {ln}\n")
                fh.write("\n")
        except Exception:
            pass

    send_post_status_alert(
        ok=False,
        post_type="Post",
        topic=title,
        error=err_msg,
    )
