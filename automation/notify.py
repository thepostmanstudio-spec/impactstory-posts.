"""Notification helpers (Telegram, Discord, and GitHub Actions Step Summary)."""
from __future__ import annotations

import os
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


def send_telegram_message(
    text: str,
    *,
    chat_id: str | None = None,
    token: str | None = None,
    reply_to_message_id: int | None = None,
    disable_web_page_preview: bool = False,
) -> bool:
    """Send a Telegram message via Bot API. Returns True if delivered."""
    tg_token = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
    tg_chat = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
    if not tg_token or not tg_chat:
        return False

    clipped = text.strip()
    if len(clipped) > 4000:
        clipped = clipped[:3997] + "..."

    payload: dict[str, object] = {
        "chat_id": tg_chat,
        "text": clipped,
        "disable_web_page_preview": disable_web_page_preview,
    }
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
            return False
        data = resp.json()
        if not data.get("ok"):
            print(f"[notify] Telegram API error: {data}")
            return False
        return True
    except Exception as exc:
        print(f"[notify] Telegram send failed: {exc}")
        return False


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


def send_failure_alert(
    title: str,
    error: Exception | str,
    context_lines: list[str] | None = None,
) -> None:
    """Send an immediate high-visibility failure alert (Telegram + Step Summary + stdout)."""
    err_type = type(error).__name__ if isinstance(error, Exception) else "Error"
    err_msg = str(error).strip() or err_type
    if len(err_msg) > 800:
        err_msg = err_msg[:797] + "..."
    lines = list(context_lines or [])
    lines.append(f"Error ({err_type}): {err_msg}")
    send_notification(title, lines, level="error", include_run_url=True)
