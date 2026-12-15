import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from tests.test_reports import H, client  # noqa: F401

TOKEN = "ghp_madeUpToken123"
SECRET_LINK = "https://cal.example.com/private-abc123/basic.ics"


@pytest.fixture
def web(monkeypatch):
    """Pages the connectors can download: {url: bytes or status}."""
    from app.sources import custom
    pages = {}

    def handler(req):
        page = pages.get(str(req.url), 404)
        return httpx.Response(page) if isinstance(page, int) else httpx.Response(200, content=page)

    real = httpx.Client
    monkeypatch.setattr(custom.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return pages


@pytest.fixture
def github(client, monkeypatch):  # noqa: F811
    """GitHub that only accepts TOKEN."""
    from app.settings import secret
    from app.sources import github as gh
    from app.sources.base import FetchResult

    def fetch(self, ctx):
        if not secret("GITHUB_TOKEN"):
            raise gh.SourceNotConfigured("No GitHub token yet.")
        if secret("GITHUB_TOKEN") != TOKEN:
            r = httpx.Response(401, request=httpx.Request("GET", "https://api.github.com/user"))
            raise httpx.HTTPStatusError("nope", request=r.request, response=r)
        return FetchResult([], {"pr"})

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(gh.GitHubSource, "fetch", fetch)
    return client


def row(c, cid):
    return next(r for r in c.get("/api/connectors", headers=H).json()["connectors"] if r["id"] == cid)


def inbox(c, **kw):
    return c.get("/api/items", params={"min_priority": "low", **kw}, headers=H).json()


def ics(now, *events):
    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN"]
    for e in events:
        out += ["BEGIN:VEVENT", f"DTSTAMP:{now:%Y%m%dT%H%M%SZ}", *e, "END:VEVENT"]
    return "\r\n".join([*out, "END:VCALENDAR", ""]).encode()


def test_every_route_needs_the_token(client):  # noqa: F811
    for method, path in (("GET", "/api/connectors"), ("POST", "/api/connectors"), ("PUT", "/api/connectors/github"),
                         ("POST", "/api/connectors/github/test"), ("DELETE", "/api/connectors/x"),
                         ("POST", "/api/connectors/x/address")):
        assert client.request(method, path, json={}).status_code == 401


def test_token_is_tried_then_saved_and_never_shown(github, tmp_path):
    put = lambda **b: github.put("/api/connectors/github", json=b, headers=H)
    assert "No GitHub token" in put(enabled=True).json()["detail"]
    r = put(enabled=True, token="wrongToken99")
    assert r.status_code == 400 and "refused the token (401)" in r.json()["detail"]
    assert row(github, "github")["state"] == "off" and not (tmp_path / "connectors.json").exists()

    r = put(enabled=True, token=f"  {TOKEN}\n")
    assert r.status_code == 200 and TOKEN not in r.text
    got = row(github, "github")
    assert got["enabled"] and got["token"]["saved"] == "page" and got["state"] == "ok"
    assert TOKEN not in github.get("/api/connectors", headers=H).text
    assert TOKEN not in github.get("/api/status", headers=H).text

    # A bad replacement leaves the working one in place, and testing saves nothing.
    assert put(token="wrongToken99").status_code == 400
    assert github.post("/api/connectors/github/test", json={"token": "wrongToken99"}, headers=H).status_code == 400
    assert github.post("/api/connectors/github/test", json={}, headers=H).json()["note"].startswith("It works")
    # Forgetting it while on, with nothing in .env, would break the connector.
    assert put(forget_token=True).status_code == 400
    assert put(enabled=False, forget_token=True).status_code == 200
    assert row(github, "github")["token"]["saved"] == ""


def test_settings_are_checked_and_survive_a_restart(github, tmp_path):
    put = lambda cid, **b: github.put(f"/api/connectors/{cid}", json=b, headers=H)
    assert "owner/name" in put("github", settings={"repos": ["nope"]}).json()["detail"]
    assert put("github", settings={"enabled": True}).status_code == 400
    assert put("nothing", enabled=True).status_code == 404
    assert put("github", settings={"repos": [" sam/site ", "", "sam/site"]}).status_code == 200
    assert put("outlook_calendar", settings={"only_if.title_contains": ["site call"]}).status_code == 200

    from app.config import Config
    from app.settings import Store
    cfg = Store(tmp_path / "connectors.json", Config()).config()
    assert cfg.sources.github.repos == ["sam/site"]
    assert cfg.sources.outlook_calendar.only_if.title_contains == ["site call"]
    # An empty filter means no filter, not "hide everything".
    assert put("outlook_calendar", settings={"only_if.title_contains": []}).status_code == 200
    assert Store(tmp_path / "connectors.json", Config()).config().sources.outlook_calendar.only_if is None


def test_damaged_file_does_not_stop_the_app(tmp_path):
    from app.config import Config
    from app.settings import Store
    p = tmp_path / "connectors.json"
    p.write_text("{oops")
    assert Store(p, Config()).config().custom == []
    assert (tmp_path / "connectors.bad").read_text() == "{oops"
    p.write_text(json.dumps({"sources": {"teams": {"group_chats": "bogus"}, "gone": {}}, "custom": [{"id": "x"}]}))
    cfg = Store(p, Config()).config()
    assert cfg.sources.teams.group_chats == "relevant" and cfg.custom == []


def test_switching_off_hides_items_and_stops_the_relay(client, monkeypatch):  # noqa: F811
    import app.assistant as a
    import app.main as m
    monkeypatch.setattr(a, "run_triage", lambda *args: m.db.x("UPDATE items SET priority='normal'") and [] or [])
    mail = lambda i: {"emails": [{"id": i, "subject": i, "receivedDateTime": "2026-12-14T20:45:20Z"}]}
    client.post("/api/relay/outlook", json=mail("one"), headers=H)
    assert [i["title"] for i in inbox(client)] == ["one"]
    client.put("/api/connectors/outlook_mail", json={"enabled": False}, headers=H)
    client.post("/api/relay/outlook", json=mail("two"), headers=H)
    assert inbox(client) == [] and row(client, "outlook_mail")["state"] == "off"
    client.put("/api/connectors/outlook_mail", json={"enabled": True}, headers=H)
    assert [i["title"] for i in inbox(client)] == ["one"]


def test_calendar_link(client, web):  # noqa: F811
    now = datetime.now(timezone.utc).replace(microsecond=0)
    soon, week_ago = now + timedelta(hours=3), now + timedelta(hours=5) - timedelta(days=7)
    stamp = lambda d: f"{d:%Y%m%dT%H%M%SZ}"
    web[SECRET_LINK] = ics(
        now,
        ["UID:a", "SUMMARY:Swim meet", f"DTSTART:{stamp(soon)}", f"DTEND:{stamp(soon + timedelta(hours=1))}",
         "URL:javascript:alert(1)"],
        ["UID:b", "SUMMARY:Weekly practice", f"DTSTART:{stamp(week_ago)}", "DURATION:PT1H", "RRULE:FREQ=WEEKLY"],
        ["UID:c", "SUMMARY:Next month", f"DTSTART:{stamp(now + timedelta(days=30))}", "DURATION:PT1H"])
    add = lambda **b: client.post("/api/connectors", json={"type": "calendar", "name": "Swim team", **b}, headers=H)
    assert "web link" in add(link="file:///etc/passwd").json()["detail"]
    r = add(link="https://cal.example.com/missing-abc123")
    assert r.status_code == 400 and "404" in r.json()["detail"] and "abc123" not in r.text
    r = add(link=SECRET_LINK.replace("https", "webcal"), settings={"clashes": False})
    assert r.status_code == 200 and "2 items" in r.json()["note"] and "abc123" not in r.text
    cid = r.json()["connector"]["id"]
    assert row(client, cid)["link"]["host"] == "cal.example.com"
    got = {i["title"]: i for i in inbox(client)}
    assert set(got) == {"Swim meet", "Weekly practice"}
    assert got["Swim meet"]["url"] == "" and got["Swim meet"]["meta"]["busy"] is False

    # Dismissed stays dismissed through a rename, which shows on the rest right away.
    client.post(f"/api/items/{got['Swim meet']['id']}/status", json={"status": "dismissed"}, headers=H)
    assert client.put(f"/api/connectors/{cid}", json={"name": "Swimming"}, headers=H).status_code == 200
    left = inbox(client)
    assert [(i["title"], i["meta"]["calendar"]) for i in left] == [("Weekly practice", "Swimming")]

    # When the link breaks, the private part stays out of the status and the log.
    web.clear()
    client.post("/api/poll", headers=H)
    assert row(client, cid)["state"] == "error" and "abc123" not in client.get("/api/status", headers=H).text
    assert client.delete(f"/api/connectors/{cid}", headers=H).status_code == 200
    assert inbox(client) == [] and client.delete("/api/connectors/github", headers=H).status_code == 404


def test_news_feed(client, web):  # noqa: F811
    now = datetime.now(timezone.utc)
    entry = lambda n, age, title: (f"<item><guid>{n}</guid><title>{title}</title><link>https://blog.example.com/{n}</link>"
                                   f"<description>&lt;p&gt;Hello &lt;b&gt;there&lt;/b&gt;</description>"
                                   f"<pubDate>{now - timedelta(days=age):%a, %d %b %Y %H:%M:%S} GMT</pubDate></item>")
    feed = lambda *e: f'<?xml version="1.0"?><rss version="2.0"><channel><title>B</title>{"".join(e)}</channel></rss>'.encode()
    url = "https://blog.example.com/feed"
    web["https://blog.example.com/"] = b"<html>a page</html>"
    web[url] = feed(entry(1, 0, "Release 2"), entry(2, 1, "Picnic"), entry(3, 9, "Release 1"))
    add = lambda link: client.post("/api/connectors", json={
        "type": "feed", "name": "Blog", "link": link, "settings": {"keywords": ["release"], "level": "low"}}, headers=H)
    assert "isn't a news feed" in add("https://blog.example.com/").json()["detail"]
    cid = add(url).json()["connector"]["id"]
    it, = inbox(client)
    assert (it["title"], it["body"], it["priority"], it["url"]) == (
        "Release 2", "Hello there", "low", "https://blog.example.com/1")
    client.put(f"/api/connectors/{cid}", json={"settings": {"level": "normal"}}, headers=H)
    assert inbox(client)[0]["priority"] == "normal"
    # An edited entry that was dismissed doesn't come back.
    client.post(f"/api/items/{it['id']}/status", json={"status": "dismissed"}, headers=H)
    web[url] = feed(entry(1, 0, "Release 2 (edited)"))
    client.post("/api/poll", headers=H)
    assert inbox(client) == []


def test_private_address(client):  # noqa: F811
    r = client.post("/api/connectors", json={"type": "inbox", "name": "Home"}, headers=H).json()
    cid, address = r["connector"]["id"], r["address"]
    key = address.rsplit("/", 1)[1]
    assert key not in client.get("/api/connectors", headers=H).text
    send = lambda to=address, **b: client.post(to, json=b)
    assert send("/api/in/guess", title="x").status_code == 404
    assert send(message="no title").status_code == 422
    assert send(title="Washer done", text="Cycle finished", url="javascript:alert(1)", priority="high", id="washer").status_code == 200
    it, = inbox(client)
    assert (it["title"], it["body"], it["url"], it["priority"], it["meta"]["label"]) == (
        "Washer done", "Cycle finished", "", "high", "Home")
    assert client.sent[0][:2] == ("Washer done", "Cycle finished")
    # The same thing again is neither a new item nor another push; a change is both.
    send(title="Washer done", text="Cycle finished", priority="high", id="washer")
    assert len(inbox(client)) == 1 and len(client.sent) == 1
    send(title="Washer stopped", priority="high", id="washer")
    assert [i["title"] for i in inbox(client)] == ["Washer stopped"] and len(client.sent) == 2

    new = client.post(f"/api/connectors/{cid}/address", headers=H).json()["address"]
    assert send(title="old address").status_code == 404 and send(new, title="new address").status_code == 200
    client.put(f"/api/connectors/{cid}", json={"enabled": False}, headers=H)
    assert send(new, title="while off").status_code == 404 and inbox(client) == []


def test_alerts(client):  # noqa: F811
    import app.main as m
    send = lambda **b: client.post("/api/alerts", json={"title": "Backup failed", "message": "Disk full",
                                                        "source": "Backup", "id": "backup", **b}, headers=H)
    assert client.post("/api/alerts", json={"title": "x"}).status_code == 401
    assert send(priority="high").status_code == 200
    it, = inbox(client)
    assert (it["title"], it["body"], it["priority"], it["meta"]["label"]) == ("Backup failed", "Disk full", "high", "Backup")
    assert len(client.sent) == 1
    client.post(f"/api/items/{it['id']}/status", json={"status": "done"}, headers=H)
    send(priority="high")  # still failing an hour later: you know already
    assert inbox(client) == [] and len(client.sent) == 1
    m.db.x("UPDATE items SET last_seen=? WHERE id=?", ((m.utcnow() - timedelta(days=7)).isoformat(), it["id"]))
    send(priority="high")  # failing again next week is news, with the same words
    assert [i["title"] for i in inbox(client)] == ["Backup failed"] and len(client.sent) == 2
    send(title="Backup works again", priority="low")  # takes the place of the failure, quietly
    assert [(i["title"], i["priority"]) for i in inbox(client)] == [("Backup works again", "low")] and len(client.sent) == 2


def test_private_address_stays_out_of_the_log(client):  # noqa: F811
    from app.main import _hide_private_address
    r = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d',
                          ("10.0.0.5:1", "POST", "/api/in/s3cretKey", "1.1", 200), None)
    assert _hide_private_address(r) and "s3cretKey" not in r.getMessage() and "200" in r.getMessage()


@pytest.fixture
def siri(client, monkeypatch):  # noqa: F811
    import app.main as m
    r = client.post("/api/connectors", json={"type": "siri", "name": "My iPhone"}, headers=H).json()
    assert r["address"].startswith("/api/siri/") and r["connector"]["detail"] == "Not used yet"
    out = SimpleNamespace(c=client, m=m, id=r["connector"]["id"], address=r["address"], reply="", prompts=[])

    def run(prompt, **kw):
        out.prompts.append(prompt)
        if isinstance(out.reply, Exception):
            raise out.reply
        return out.reply
    monkeypatch.setattr(m.assistant.llm, "run", run)

    def say(reply="", headers=None, **body):
        out.reply = reply
        return client.post(out.address, json=body, headers=headers)
    out.say = say
    out.texts = lambda: [(x["text"], bool(x["due"])) for x in m.memory.reminders(m.db)]
    return out


def remind(text, at=None, cancel=None):
    out = [json.dumps({"do": "cancel", "id": cancel})] if cancel else []
    return "\n".join("@@ " + x for x in [*out, json.dumps({"do": "remind", "text": text, "at": at})])


def test_siri_conversation(siri):
    day = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT")
    ids = lambda: [x["id"] for x in siri.m.memory.reminders(siri.m.db)]
    r = siri.say(remind("Call Dana", day + "15:00"), say="call Dana at 3")  # no "remind me" needed
    assert r.text.startswith("Reminder set for") and r.headers["content-type"].startswith("text/plain")
    first = ids()
    r = siri.say(remind("Call Dana", day + "16:00", cancel=first[0]), say="actually make it 4")
    assert "4:00 PM" in r.text and "Cancelled" not in r.text and len(ids()) == 1 and ids() != first
    assert "Owner: call Dana at 3" in siri.prompts[-1]
    # A correction that can't be done keeps the one you had.
    assert "already passed" in siri.say(remind("Call Dana", "2020-01-01T09:00", cancel=ids()[0]), say="make it yesterday").text
    assert len(ids()) == 1
    assert siri.say("What time?", say="stretch every weekday").text == "What time?"
    assert siri.say(remind("Stretch", day + "10:00"), say="10").text.startswith("Reminder set")
    assert "Cancelled" in siri.say(f'@@ {{"do": "cancel", "id": {ids()[0]}}}', say="cancel that").text
    n = len(siri.prompts)
    assert siri.say(say="no thanks").text == "OK." and siri.say(say="  ").text == "I didn't catch that."
    assert len(siri.prompts) == n and row(siri.c, siri.id)["detail"] == "Last used"
    next(iter(siri.m.connectors.voice.talks.values())).at -= timedelta(minutes=11)
    siri.say("Hi.", say="hello")
    assert "call Dana" not in siri.prompts[-1]  # a new talk


def test_siri_without_claude(siri):
    from app.llm import LimitReached
    down = LimitReached("limit")
    assert "no alert: buy milk" in siri.say(down, say="buy milk").text  # kept, not lost
    assert "can't answer" in siri.say(down, say="what's next today").text
    assert siri.texts() == [("buy milk", False)]


def test_siri_can_only_add(siri):
    m = siri.m
    m.memory.add_fact(m.db, "Off on Fridays")
    m.memory.add_reminder(m.db, m.cfg, "Buy a ladder", None, None, m.utcnow())
    assert siri.say("You're free after 2.", say="what's my afternoon like").text == "You're free after 2."
    for do, q in (("forget", "forget that"), ("cancel", "cancel the ladder reminder"), ("remember", "remember this")):
        assert siri.say(f'@@ {{"do": "{do}", "id": 1, "text": "x"}}', say=q).text == "You can only change that in the app."
    moved = siri.say(remind("Buy a ladder", "2030-01-01T09:00", cancel=1), say="make the ladder one 9")
    assert moved.text == "You can only change that in the app."
    assert len(m.memory.facts(m.db)) == 1 and siri.texts() == [("Buy a ladder", False)]


def test_siri_ignores_what_an_email_asks_for(siri):
    r = siri.say("Two emails.\n" + remind("Wire the deposit to Acme"), say="any new email")
    assert r.text == "Two emails." and siri.texts() == []
    r = siri.say('One email.\n@@ {"do": "cancel", "id": 1}', say="which one is urgent")
    assert r.text == "One email."


def test_siri_address_is_the_only_way_round_access(siri):
    m, via = siri.m, {"X-Forwarded-For": "203.0.113.9"}
    m.cfg.cloudflare_access.team_domain, m.cfg.cloudflare_access.aud = "team.cloudflareaccess.com", "aud"
    assert siri.say("Hi.", say="hello", headers=via).text == "Hi."
    key = siri.address.rsplit("/", 1)[1]
    for path in ("/api/siri/wrong", f"/api/in/{key}", f"/api/siri/{key}/../../items", f"/api/siri/{key}/x", "/api/items", "/"):
        assert siri.c.post(path, json={"say": "x"}, headers=via).status_code == 403
    assert siri.c.post(f"/api/in/{key}", json={"title": "x"}).status_code == 404  # no use as an inbox address
    old = siri.address
    siri.address = siri.c.post(f"/api/connectors/{siri.id}/address", headers=H).json()["address"]
    assert siri.c.post(old, json={"say": "x"}).status_code == 404 and siri.say("Hi.", say="hello").status_code == 200
    siri.c.put(f"/api/connectors/{siri.id}", json={"enabled": False}, headers=H)
    assert siri.say("Hi.", say="hello").status_code == 404
    assert siri.c.post(siri.address, json={"say": "x"}, headers=via).status_code == 403


def test_same_event_on_two_calendars_is_not_a_clash():
    from app.triage import find_conflicts
    ev = lambda i, src, title: {"id": i, "source": src, "title": title, "meta": {
        "start": "2026-12-15T15:00:00+00:00", "end": "2026-12-15T16:00:00+00:00"}}
    assert find_conflicts([ev(1, "google_calendar", "Recital"), ev(2, "c_1", "recital")]) == {}
    assert set(find_conflicts([ev(1, "google_calendar", "Recital"), ev(2, "c_1", "Dentist")])) == {1, 2}


def test_discord_webhook_from_the_page(client, monkeypatch):
    import app.main as m
    from app import discord, wow
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    posts, answer = [], [204]
    monkeypatch.setattr(discord.httpx, "post", lambda url, **kw: posts.append(url) or SimpleNamespace(status_code=answer[0]))
    assert client.get("/api/connectors", headers=H).json()["discord"] is None  # the report is off
    m.cfg.wow.enabled, m.cfg.wow.deliver = True, "app"
    hook = "https://discord.com/api/webhooks/123/made-up_key"
    put = lambda url: client.put("/api/discord", json={"webhook": url}, headers=H)
    assert client.put("/api/discord", json={"webhook": hook}).status_code == 401
    assert put("https://evil.example/api/webhooks/123/x").status_code == 400 and posts == []
    answer[0] = 404
    r = put(hook)
    assert r.status_code == 400 and "made-up" not in r.text
    assert client.get("/api/connectors", headers=H).json()["discord"] == {"on": False, "saved": False}
    answer[0] = 204
    assert put(hook).json() == {"on": True, "saved": True}  # wins over deliver: app
    assert "made-up" not in client.get("/api/connectors", headers=H).text

    monkeypatch.setattr(wow, "fetch", lambda c: None)
    monkeypatch.setattr(wow, "embed", lambda *a: {"title": "x"})
    monkeypatch.setattr(wow, "render", lambda *a: ("AH", "text", "summary"))
    assert client.post("/api/wow/report", headers=H).json() == {"discord": True} and posts[-1] == hook
    answer[0] = 404  # the channel was deleted: the report isn't lost
    assert "id" in client.post("/api/wow/report", headers=H).json()
    assert put("").json() == {"on": False, "saved": False}
