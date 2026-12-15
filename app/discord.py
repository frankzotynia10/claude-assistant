"""Post a report to a Discord channel through a webhook, saved in the app or as DISCORD_WEBHOOK_URL.

Anyone with the webhook's address can post to the channel, so it never goes in an error or a log.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

from .settings import on_page, secret

ASSETS = Path(__file__).parent / "assets"
NAME = "DISCORD_WEBHOOK_URL"
ADDRESS = re.compile(r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")


def webhook() -> str:
    return secret(NAME).strip()


def wanted(deliver: str) -> bool:
    """Should reports go to Discord? One saved in the app wins over wow.deliver in config.yaml."""
    return on_page(NAME) or (deliver == "discord" and bool(webhook()))


def check(url: str) -> None:
    """Say hello in the channel. Raises ValueError, safe to show, if that can't be done."""
    if not ADDRESS.fullmatch(url):
        raise ValueError("That isn't a Discord webhook address. It starts with https://discord.com/api/webhooks/")
    try:
        r = httpx.post(url, json={"username": "Auction House", "allowed_mentions": {"parse": []},
                                  "content": "Auction house reports will show up in this channel."}, timeout=15)
    except httpx.HTTPError:
        raise ValueError("Couldn't reach Discord. Try again in a minute.") from None
    if r.status_code in (401, 403, 404):
        raise ValueError("Discord doesn't know that webhook. It may have been deleted, or part of it is missing.")
    if r.status_code >= 400:
        raise ValueError(f"Discord answered with an error ({r.status_code}).")


def clip(lines: list[str], limit: int = 1024) -> str:
    """Join whole lines until a field's 1024-character limit."""
    out, size = [], 0
    for ln in lines:
        if size + len(ln) + 1 > limit:
            break
        out.append(ln)
        size += len(ln) + 1
    return "\n".join(out) or "—"


def post(embed: dict, image: str | None = None, username: str = "Auction House") -> None:
    url = webhook()
    if not url:
        raise RuntimeError("DISCORD_WEBHOOK_URL is not set.")
    files = {}
    if image:
        p = ASSETS / image
        embed = {**embed, "image": {"url": f"attachment://{p.name}"}}
        files["files[0]"] = (p.name, p.read_bytes(), "image/webp")
    payload = {"username": username, "embeds": [embed], "allowed_mentions": {"parse": []}}
    r = httpx.post(url, data={"payload_json": json.dumps(payload)}, files=files or None, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Discord answered with an error ({r.status_code}).")
