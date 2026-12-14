"""Push notifications through ntfy (free; the ntfy iPhone app receives them)."""
from __future__ import annotations

import logging
import os

import httpx

from .config import Config

log = logging.getLogger(__name__)
ICONS = {"email": "email", "event": "calendar", "pr": "octopus", "task": "white_check_mark"}


def send(cfg: Config, title: str, message: str, *, priority: int = 3, click: str = "", tags: list[str] | None = None) -> bool:
    n = cfg.notify
    if not n.ntfy_topic:
        return False
    body = {"topic": n.ntfy_topic, "title": title[:250], "message": message[:3500], "priority": priority}
    if click or n.public_url:
        body["click"] = click or n.public_url
    if tags:
        body["tags"] = tags
    headers = {}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    try:
        r = httpx.post(n.ntfy_url.rstrip("/"), json=body, headers=headers, timeout=10)
        r.raise_for_status()
        return True
    except httpx.HTTPError as e:
        log.warning("ntfy failed: %s", e)
        return False


def alert_items(cfg: Config, items: list[dict]) -> bool:
    """One notification each for up to three items, otherwise a single summary."""
    if not items:
        return True
    if len(items) <= 3:
        return all(
            send(cfg, it["title"], it["reason"] or "", priority=4, click=it["url"],
                 tags=[ICONS.get(it["kind"], "bell")])
            for it in items
        )
    lines = "\n".join(f"• {it['title']}" for it in items[:10])
    more = f"\n…and {len(items) - 10} more" if len(items) > 10 else ""
    return send(cfg, f"{len(items)} things need you", lines + more, priority=4, tags=["bell"])
