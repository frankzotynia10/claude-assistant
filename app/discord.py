"""Post a report to a Discord channel through a webhook (DISCORD_WEBHOOK_URL)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx

ASSETS = Path(__file__).parent / "assets"


def webhook() -> str:
    return os.environ.get("DISCORD_WEBHOOK_URL", "").strip()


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
    r.raise_for_status()
