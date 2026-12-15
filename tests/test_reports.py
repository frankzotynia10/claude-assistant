import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("API_TOKEN", "t0ken")
    import importlib
    import sys
    from app import config, push
    importlib.reload(config)  # pick up DATA_DIR before the app module is (re)loaded
    monkeypatch.setattr(push, "KEY_PATH", tmp_path / "vapid.pem")
    monkeypatch.setattr(push, "_vapid", None)
    if "app.main" in sys.modules:
        m = importlib.reload(sys.modules["app.main"])
    else:
        m = importlib.import_module("app.main")
    sent = []
    monkeypatch.setattr(m.notify, "send", lambda cfg, db, title, msg, **kw: sent.append((title, msg, kw["click"])) or True)
    with TestClient(m.app) as c:
        c.sent = sent
        yield c


H = {"Authorization": "Bearer t0ken"}


def test_report_roundtrip_and_push(client):
    r = client.post("/api/reports", json={"title": "Weekly job search", "source": "Routine",
                                          "content": "## Top matches\n- **Staff SE** at n8n"}, headers=H)
    assert r.status_code == 200
    rid = r.json()["id"]
    assert client.sent == [("Weekly job search", "Top matches", f"/?tab=brief&report={rid}")]
    rows = client.get("/api/reports", headers=H).json()
    assert rows[0]["title"] == "Weekly job search" and rows[0]["source"] == "Routine"


def test_report_needs_token_and_limits(client):
    assert client.post("/api/reports", json={"title": "x", "content": "y"}).status_code == 401
    assert client.post("/api/reports", json={"title": "", "content": "y"}, headers=H).status_code == 422
    assert client.post("/api/reports", json={"title": "x", "content": "y" * 30001}, headers=H).status_code == 422


MAIL = {"id": "AAMk1=", "subject": "Re: site visit", "sender": "sam@example.com", "senderName": "Sam",
        "receivedDateTime": "2026-12-14T20:45:20.000Z", "summary": "Thank you!\r\n\r\nSam",
        "webLink": "https://outlook.office365.com/owa/?ItemID=1", "importance": "normal", "extra": "ignored"}
EVENT = {"id": "AAkA1", "subject": "Site call", "start": {"dateTime": "2026-12-15T15:30:00.0000000", "timeZone": "UTC"},
         "end": {"dateTime": "2026-12-15T16:00:00.0000000", "timeZone": "UTC"}, "isAllDay": False,
         "isCancelled": False, "showAs": "tentative", "calendarOwnerResponse": "notResponded",
         "location": "Microsoft Teams Meeting", "webLink": "javascript:alert(1)"}
PTO = {"id": "AAkA2", "subject": "PTO", "start": {"dateTime": "2026-12-14T00:00:00.0000000", "timeZone": "UTC"},
       "end": {"dateTime": "2026-12-15T00:00:00.0000000", "timeZone": "UTC"}, "isAllDay": True,
       "calendarOwnerResponse": "organizer", "showAs": "oof", "summary": "Out\r\n\r\nall day"}


def test_outlook_relay(client, monkeypatch):
    import app.assistant as a
    monkeypatch.setattr(a, "run_triage", lambda *args: [])
    r = client.post("/api/relay/outlook", headers=H,
                    json={"emails": [MAIL], "events": [EVENT, PTO], "events_complete": True})
    assert r.status_code == 200 and r.json() == {"accepted": {"emails": 1, "events": 2}}
    from app.main import db
    items = {i["external_id"]: i for i in db.q("SELECT * FROM items")}
    m = items["AAMk1="]
    assert m["source"] == "outlook_mail" and m["kind"] == "email" and m["body"] == "Thank you! Sam"
    assert m["meta"]["from"] == "Sam <sam@example.com>"
    ev = items["AAkA1"]
    assert ev["ts"] == "2026-12-15T15:30:00+00:00" and ev["url"] == ""  # non-https link dropped
    assert ev["meta"]["response"] == "notResponded"
    pto = items["AAkA2"]  # all-day: local midnight in the configured timezone (UTC in tests)
    assert pto["ts"] == "2026-12-14T00:00:00+00:00" and pto["meta"]["response"] == "accepted"
    assert pto["meta"]["organizer"] is True and pto["meta"]["notes"] == "Out all day"
    assert ev["meta"]["organizer"] is False

    # A later complete event list without PTO retires it; mail is never retired.
    client.post("/api/relay/outlook", headers=H, json={"events": [EVENT], "events_complete": True})
    status = {i["external_id"]: i["status"] for i in db.q("SELECT * FROM items")}
    assert status == {"AAMk1=": "new", "AAkA1": "new", "AAkA2": "gone"}

    assert client.post("/api/relay/outlook", json={"emails": [MAIL]}).status_code == 401
    assert client.post("/api/relay/outlook", headers=H, json={"emails": [{"id": "x"}]}).status_code == 422


def _pr_item(db, status="new"):
    from app.db import utcnow
    from app.sources.base import Item
    db.upsert_items([Item(source="github", external_id="me/app#70", kind="pr", title="me/app#70: bump x",
                          meta={"repo": "me/app", "number": 70, "checks": "passing"})], utcnow().isoformat())
    iid = db.q("SELECT id FROM items WHERE external_id='me/app#70'")[0]["id"]
    db.set_status(iid, status)
    return iid


def test_merge_pr(client, monkeypatch):
    from app.main import db
    from app.sources import github
    calls = []
    monkeypatch.setattr(github, "merge_pr", lambda meta: calls.append(meta["number"]) or {"merged": True, "method": "squash", "sha": "abc"})
    iid = _pr_item(db)
    r = client.post(f"/api/items/{iid}/merge", headers=H)
    assert r.status_code == 200 and r.json()["method"] == "squash" and calls == [70]
    assert db.get_item(iid)["status"] == "done"
    assert client.post(f"/api/items/{iid}/merge", headers=H).status_code == 400  # no longer open
    assert client.post(f"/api/items/{iid}/merge").status_code == 401


def test_merge_refusal_is_explained(client, monkeypatch):
    from app.main import db
    from app.sources import github

    def refuse(meta):
        raise github.MergeError("CI is still running. Try again when it finishes.")
    monkeypatch.setattr(github, "merge_pr", refuse)
    iid = _pr_item(db)
    r = client.post(f"/api/items/{iid}/merge", headers=H)
    assert r.status_code == 409 and "still running" in r.json()["detail"]
    assert db.get_item(iid)["status"] == "new"
    assert client.post("/api/items/99999/merge", headers=H).status_code == 404


def test_memory_api(client):
    from app import memory
    from app.main import db
    from app.sources.base import Item
    c, h = client, H
    assert c.get("/api/memory").status_code == 401
    memory.add_fact(db, "Off on Fridays")
    now = "2026-12-15T14:00:00+00:00"
    db.upsert_items([Item("gmail", "m1", "email", "Deal", "", "", now, {"from": "noreply@shop.com"})], now)
    item = db.q("SELECT id FROM items WHERE external_id='m1'")[0]
    assert c.post(f"/api/items/{item['id']}/not-important", headers=h).status_code == 200
    m = c.get("/api/memory", headers=h).json()
    assert m["facts"][0]["text"] == "Off on Fridays" and m["feedback"][0]["subject"] == "Deal"
    assert c.delete(f"/api/memory/facts/{m['facts'][0]['id']}", headers=h).status_code == 200
    assert c.delete("/api/memory/items/1", headers=h).status_code == 422
    assert c.get("/api/memory", headers=h).json()["facts"] == []


def test_reminders_api(client):
    import app.main as m
    m.memory.add_reminder(m.db, m.cfg, "Buy a ladder", None, None, m.utcnow())
    assert client.get("/api/reminders").status_code == 401
    r = client.get("/api/reminders", headers=H).json()[0]
    assert r["text"] == "Buy a ladder" and r["when"] == "" and not r["due"]
    assert client.get("/api/memory", headers=H).json()["reminders"][0]["when"] == "no time"
    assert client.post(f"/api/reminders/{r['id']}/done", headers=H).json() == {"ok": True}
    assert client.post(f"/api/reminders/{r['id']}/done", headers=H).status_code == 404
    assert client.get("/api/reminders", headers=H).json() == []


def test_page_and_api_agree_on_the_version(client):
    page = client.get("/").text
    version = client.get("/api/health").headers["X-App-Version"]
    assert f'const VERSION = "{version}"' in page and "__VERSION__" not in page
