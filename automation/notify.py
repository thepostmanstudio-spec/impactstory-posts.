"""Optional notification helpers (Telegram, Discord, and GitHub Actions Step Summary)."""
from __future__ import annotations

import os
from pathlib import Path

import requests


def send_notification(title: str, lines: list[str]) -> None:
    """Emit summary to stdout, GitHub Step Summary, and optionally Telegram/Discord."""
    body = "\n".join(lines)
    full_text = f"{title}\n\n{body}" if lines else title
    print(full_text)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as fh:
                fh.write(f"## {title}\n\n")
                for ln in lines:
                    fh.write(f"{ln}\n")
                fh.write("\n")
        except Exception:
            pass

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
    tg_chat = os.getenv("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={
                    "chat_id": tg_chat,
                    "text": full_text[:4000],
                    "disable_web_page_preview": False,
                },
                timeout=15,
            )
        except Exception as exc:
            print(f"[notify] Telegram send failed: {exc}")

    discord_url = os.getenv("DISCORD_WEBHOOK_URL")
    if discord_url:
        try:
            requests.post(
                discord_url,
                json={"content": full_text[:1950]},
                timeout=15,
            )
        except Exception as exc:
            print(f"[notify] Discord send failed: {exc}")
