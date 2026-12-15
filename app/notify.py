"""Notifications: web push to the home-screen app, plus ntfy if a topic is set."""
from __future__ import annotations

import logging
import os

import httpx

from . import push
from .config import Config
from .db import DB

log = logging.getLogger(__name__)
ICONS = {"email": "email", "event": "calendar", "pr": "octopus", "task": "white_check_mark", "mention": "speech_balloon", "fat": "factory",
         "reminder": "alarm_clock", "message": "speech_balloon", "news": "newspaper"}


def _ntfy(cfg: Config, title: str, message: str, priority: int, click: str, tags: list[str] | None) -> bool:
    n = cfg.notify
    if not n.ntfy_topic:
        return False
    body = {"topic": n.ntfy_topic, "title": title[:250], "message": message[:3500], "priority": priority}
    if click.startswith("/"):  # an app page: ntfy needs a full address
        click = n.public_url.rstrip("/") + click if n.public_url else ""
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


def send(cfg: Config, db: DB, title: str, message: str, *, priority: int = 3, click: str = "",
         tags: list[str] | None = None, tag: str = "") -> bool:
    """True if at least one channel delivered it."""
    pushed = push.send_all(db, cfg, title, message, url=click or "/", tag=tag)
    ntfied = _ntfy(cfg, title, message, priority, click, tags)
    return bool(pushed or ntfied)


def alert_items(cfg: Config, db: DB, items: list[dict]) -> bool:
    """One notification each for up to three items, otherwise a single summary."""
    if not items:
        return True
    if len(items) <= 3:
        return all(
            send(cfg, db, it["title"], it["reason"] or it["body"][:180], priority=4, click=it["url"],
                 tags=[ICONS.get(it["kind"], "bell")], tag=f"item-{it['id']}")
            for it in items
        )
    lines = "\n".join(f"• {it['title']}" for it in items[:10])
    more = f"\n…and {len(items) - 10} more" if len(items) > 10 else ""
    return send(cfg, db, f"{len(items)} things need you", lines + more, priority=4,
                click="/?tab=inbox", tags=["bell"], tag="summary")
