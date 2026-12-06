"""Telegram Bot API notifier (free). Needs TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID."""
from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx

log = logging.getLogger(__name__)


def configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send(text: str, files: list[str] | None = None) -> bool:
    if not configured():
        return False
    base = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}"
    chat = os.environ["TELEGRAM_CHAT_ID"]
    try:
        with httpx.Client(timeout=30) as c:
            for i in range(0, len(text), 3900):  # Telegram limit is 4096 chars
                r = c.post(f"{base}/sendMessage", data={"chat_id": chat, "text": text[i:i + 3900],
                                                        "disable_web_page_preview": "true"})
                r.raise_for_status()
            for f in files or []:
                p = Path(f)
                if p.exists():
                    with p.open("rb") as fh:
                        c.post(f"{base}/sendDocument", data={"chat_id": chat}, files={"document": (p.name, fh)})
        return True
    except httpx.HTTPError as e:
        # Never log the URL: it contains the bot token.
        log.warning("Telegram send failed: %s", type(e).__name__)
        return False
