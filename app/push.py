"""Web push to the home-screen app (iOS 16.4+, and any modern browser). No Apple account needed.

The server signs each push with a VAPID key pair it creates on first start (kept in /data).
Each browser that turns notifications on sends us a subscription; we keep it in SQLite and
drop it when the push service says it's gone.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02
from pywebpush import WebPushException, webpush

from .config import DATA_DIR, Config
from .db import DB, utcnow

log = logging.getLogger(__name__)
KEY_PATH = DATA_DIR / "vapid_private.pem"
_lock = threading.Lock()
_vapid: Vapid02 | None = None


def vapid(path: Path | None = None) -> Vapid02:
    global _vapid
    path = path or KEY_PATH
    with _lock:
        if _vapid is None:
            if path.exists():
                _vapid = Vapid02.from_file(str(path))
            else:
                v = Vapid02()
                v.generate_keys()
                v.save_key(str(path))
                _vapid = v
                log.info("created VAPID key at %s", path)
        return _vapid


def public_key(path: Path | None = None) -> str:
    """The applicationServerKey the browser needs, base64url without padding."""
    raw = vapid(path).public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def contact(cfg: Config) -> str:
    # Apple's push service wants a real mailto: or https: contact in the token.
    url = cfg.notify.public_url
    return url if url.startswith("https://") else "mailto:assistant@example.com"


def save_subscription(db: DB, sub: dict, user_agent: str = "") -> None:
    endpoint = sub.get("endpoint", "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("Not a valid push subscription.")
    db.x(
        "INSERT INTO push_subscriptions (endpoint, keys, user_agent, created_at) VALUES (?,?,?,?)"
        " ON CONFLICT(endpoint) DO UPDATE SET keys=excluded.keys, user_agent=excluded.user_agent",
        (endpoint, json.dumps(keys), user_agent[:300], utcnow().isoformat()),
    )


def delete_subscription(db: DB, endpoint: str) -> None:
    db.x("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))


def send_all(db: DB, cfg: Config, title: str, body: str, url: str = "/", tag: str = "") -> int:
    """Push to every subscribed device. Returns how many accepted it."""
    subs = db.q("SELECT endpoint, keys FROM push_subscriptions")
    if not subs:
        return 0
    payload = json.dumps({"title": title[:200], "body": body[:1000], "url": url or "/", "tag": tag})
    sent = 0
    for s in subs:
        info = {"endpoint": s["endpoint"], "keys": json.loads(s["keys"])}
        try:
            webpush(
                info, data=payload, vapid_private_key=vapid(),
                vapid_claims={"sub": contact(cfg)}, ttl=12 * 3600, timeout=10,
            )
            sent += 1
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):  # the device unsubscribed or the app was removed
                delete_subscription(db, s["endpoint"])
                log.info("removed expired push subscription")
            else:
                log.warning("web push failed (%s): %s", status, e)
        except Exception as e:  # network trouble: try again next alert
            log.warning("web push failed: %s", e)
    return sent
