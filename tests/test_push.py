import base64
import json

import pytest

from app import notify, push
from app.config import Config
from app.db import DB

SUB = {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": "key", "auth": "secret"}}


class FakeResponse:
    def __init__(self, status):
        self.status_code = status


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "_vapid", None)
    monkeypatch.setattr(push, "KEY_PATH", tmp_path / "vapid.pem")
    return DB(tmp_path / "t.db")


def test_public_key_is_stable_p256_point(db, tmp_path):
    k1 = push.public_key()
    raw = base64.urlsafe_b64decode(k1 + "=" * (-len(k1) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point
    push._vapid = None  # reload from disk
    assert push.public_key() == k1


def test_subscription_validation(db):
    push.save_subscription(db, SUB, "iPhone")
    push.save_subscription(db, SUB, "iPhone again")  # same endpoint updates, no duplicate
    assert db.q("SELECT COUNT(*) AS n FROM push_subscriptions")[0]["n"] == 1
    with pytest.raises(ValueError):
        push.save_subscription(db, {"endpoint": "http://insecure", "keys": SUB["keys"]})
    with pytest.raises(ValueError):
        push.save_subscription(db, {"endpoint": SUB["endpoint"], "keys": {}})


def test_send_all_drops_expired(db, monkeypatch):
    push.save_subscription(db, SUB)
    push.save_subscription(db, {**SUB, "endpoint": "https://fcm.googleapis.com/gone"})
    calls = []

    def fake_webpush(info, data, **kw):
        calls.append((info["endpoint"], json.loads(data), kw["vapid_claims"]))
        if info["endpoint"].endswith("gone"):
            raise push.WebPushException("gone", response=FakeResponse(410))

    monkeypatch.setattr(push, "webpush", fake_webpush)
    cfg = Config()
    cfg.notify.public_url = "https://assistant.example.org"
    assert push.send_all(db, cfg, "Title", "Body", url="/?tab=brief", tag="brief") == 1
    assert calls[0][1] == {"title": "Title", "body": "Body", "url": "/?tab=brief", "tag": "brief"}
    assert calls[0][2]["sub"] == "https://assistant.example.org"
    assert [r["endpoint"] for r in db.q("SELECT endpoint FROM push_subscriptions")] == [SUB["endpoint"]]


def test_alert_summary_goes_to_push(db, monkeypatch):
    sent = []
    monkeypatch.setattr(push, "send_all", lambda db, cfg, title, body, url="/", tag="": sent.append((title, url)) or 1)
    items = [{"id": i, "kind": "email", "title": f"T{i}", "reason": "r", "url": ""} for i in range(5)]
    assert notify.alert_items(Config(), db, items) is True
    assert sent == [("5 things need you", "/?tab=inbox")]
