"""Teams messages relayed by the cloud task: one item per chat, gone once you've answered."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.brief import digest
from app.config import Config
from app.db import DB
from app.llm import LLMError
from app.sources.relay import TEAMS_SOURCE, RelayBody, teams_items
from app.triage import run_triage

UTC = ZoneInfo("UTC")
NOW = datetime(2026, 12, 14, 20, tzinfo=timezone.utc)
ME = {"emails": ["Alex@example.com"], "names": ["Alex"]}
DIRECT, GROUP, NOTES = "19:a_b@unq.gbl.spaces", "19:abc@thread.v2", "48:notes"
CHANNEL = "teams:///teams/t1/channels/19%3Ac1%40thread.tacv2"


def msg(minute, text, who="Sam Lee", chat=DIRECT):
    mid = f"17{minute:04}"
    uri = f"{chat}/messages/{mid}" if chat == CHANNEL else f"teams:///chats/x/messages/{mid}"
    return {"id": mid, "uri": uri, "chatId": None if chat == CHANNEL else chat, "summary": text,
            "createdDateTime": f"2026-12-14T15:{minute:02}:00.000Z", "webUrl": f"https://teams.microsoft.com/l/message/{mid}",
            "from": {"displayName": who, "email": who.split()[0].lower() + "@example.com"}}


def relay(db, *messages, chats=()):
    stored = {i["external_id"]: i for i in db.q("SELECT * FROM items WHERE source=?", (TEAMS_SOURCE,))}
    items, answered = teams_items(RelayBody(messages=list(messages), chats=list(chats), me=ME), UTC, stored)
    for c in answered:
        db.retire(TEAMS_SOURCE, c)
    return db.upsert_items(items, NOW.isoformat())


def only(db):
    rows = db.q("SELECT * FROM items")
    assert len(rows) == 1
    return rows[0]


def test_one_item_per_chat_that_grows(tmp_path):
    db = DB(tmp_path / "t.db")
    assert relay(db, msg(2, "can you look at the rack?"), msg(1, "hey")) == 1
    it = only(db)
    assert (it["kind"], it["title"], it["body"]) == ("message", "Sam Lee", "hey\ncan you look at the rack?")
    assert it["url"].endswith("170002") and it["meta"]["chat"] == "oneOnOne"
    db.set_priority(it["id"], "high", "x")
    db.mark_notified([it["id"]])
    # The next hourly run overlaps, or has only part of the same messages: no new alert.
    assert relay(db, msg(1, "hey"), msg(2, "can you look at the rack?")) == 0
    assert relay(db, msg(2, "can you look at the rack?")) == 0
    assert only(db)["notified"] == 1
    assert relay(db, msg(2, "can you look at the rack?"), msg(5, "today if possible")) == 1
    it = only(db)
    assert it["body"].splitlines() == ["hey", "can you look at the rack?", "today if possible"]
    assert it["priority"] is None and it["notified"] == 0


def test_replying_clears_it(tmp_path):
    db = DB(tmp_path / "t.db")
    assert relay(db, msg(1, "hey"), msg(2, "on it", who="Alex Doe")) == 0  # answered before it was seen
    assert db.q("SELECT * FROM items") == []
    relay(db, msg(3, "one more thing?"))
    relay(db, msg(3, "one more thing?"), msg(4, "sure", who="Alex Doe"))
    assert only(db)["status"] == "gone"
    relay(db, msg(3, "one more thing?"), msg(4, "sure", who="Alex Doe"), msg(6, "when?"))
    assert (only(db)["status"], only(db)["body"]) == ("new", "when?")


def test_ticked_off_chat_returns_only_with_new_messages(tmp_path):
    db = DB(tmp_path / "t.db")
    relay(db, msg(1, "hey"))
    db.x("UPDATE items SET status='done'")
    assert relay(db, msg(1, "hey")) == 0 and only(db)["status"] == "done"
    assert relay(db, msg(1, "hey"), msg(9, "new question")) == 1
    assert (only(db)["status"], only(db)["body"]) == ("new", "new question")


def test_notes_to_self_never_stored(tmp_path):
    db = DB(tmp_path / "t.db")
    assert relay(db, msg(1, "my-secret", who="Alex Doe", chat=NOTES), msg(2, "my-secret", chat=NOTES)) == 0
    assert db.q("SELECT * FROM items") == []


def test_groups_and_channels(tmp_path):
    db = DB(tmp_path / "t.db")
    relay(db, msg(1, "lunch?", chat=GROUP), msg(2, "Alexandria site is done", who="Kim Roe", chat=GROUP),
          msg(3, "Alex can you post the plan", chat=CHANNEL), msg(4, "", who="Alex Doe", chat=CHANNEL),
          chats=[{"id": GROUP, "chatType": "group", "topic": "Install crew"}])
    got = {i["meta"]["chat"]: i for i in db.q("SELECT * FROM items")}
    assert got["group"]["title"] == "Install crew" and got["group"]["meta"]["mentioned"] is False  # whole words only
    assert got["group"]["body"] == "Sam Lee: lunch?\nKim Roe: Alexandria site is done"
    assert got["channel"]["meta"]["mentioned"] is True  # your own post doesn't answer a channel


class FakeClaude:
    def __init__(self, error=None):
        self.error, self.seen = error, []

    def run(self, prompt, **kw):
        if self.error:
            raise self.error
        self.seen = json.loads(prompt.split("<emails>\n")[1].split("\n</emails>")[0])
        return json.dumps([{"id": e["id"], "priority": "high", "reason": "Wants an answer"} for e in self.seen])


def _three(db):
    relay(db, msg(1, "got a minute?"), msg(2, "lunch?", chat=GROUP), msg(3, "Alex please check", chat="19:meeting_z@thread.v2"))


def test_sorting(tmp_path):
    db, llm = DB(tmp_path / "t.db"), FakeClaude()
    _three(db)
    assert len(run_triage(db, Config(), llm, NOW)) == 3
    assert {e["teams"]: e["names_owner"] for e in llm.seen} == {
        "direct message to the owner": False, "group chat": False, "meeting chat": True}
    assert "Sam Lee: got a minute? — Wants an answer" in digest(db, Config(), NOW)
    llm.seen = []
    run_triage(db, Config(), llm, NOW)
    assert llm.seen == []  # judged once


def test_mentions_only_and_claude_down(tmp_path):
    db, cfg = DB(tmp_path / "t.db"), Config()
    cfg.sources.teams.group_chats = "mentions"
    _three(db)
    run_triage(db, cfg, FakeClaude(LLMError("limit")), NOW)
    assert {i["meta"]["chat"]: i["priority"] for i in db.q("SELECT * FROM items")} == {
        "oneOnOne": "normal", "group": "ignore", "meeting": "normal"}
    db2 = DB(tmp_path / "u.db")
    _three(db2)
    run_triage(db2, Config(), FakeClaude(LLMError("limit")), NOW)
    assert {i["meta"]["chat"]: i["priority"] for i in db2.q("SELECT * FROM items")}["group"] == "low"


def test_late_found_message_is_added(tmp_path):
    db = DB(tmp_path / "t.db")
    relay(db, msg(5, "any update?"))
    assert relay(db, msg(3, "can you send the plan?"), msg(5, "any update?")) == 1  # search missed it before
    assert only(db)["body"] == "can you send the plan?\nany update?"
    assert relay(db, msg(3, "can you send the plan?"), msg(5, "any update?")) == 0


def test_chat_read_directly(tmp_path):
    """Records read from a chat have a bare name, HTML text and no chatId; times come from the id."""
    db = DB(tmp_path / "t.db")

    def direct(ms, who, text, when):
        return {"id": str(ms), "uri": f"teams:///chats/19%3Aabc%40thread.v2/messages/{ms}", "from": who,
                "summary": text, "createdDateTime": when}
    t = 1797260400000  # the index can be seconds late, which must not put a question after its answer
    asked = direct(t, "Sam Lee", "<p>is A &amp; B < 5 ready?</p><p>the <span sty", "2026-12-14T15:00:09Z")
    reply = direct(t + 4000, "Alex Doe", "<p>yes</p>", "2026-12-14T15:00:04Z")
    me = {"emails": ["alex@example.com"], "names": ["Alex", "Alex Doe"]}
    got = lambda *m: teams_items(RelayBody(messages=list(m), me=me), UTC, {})[0]
    assert got(asked, reply) == []
    it = got(asked)[0]
    assert (it.external_id, it.body, it.meta["chat"]) == (GROUP, "Sam Lee: is A & B < 5 ready? the", "group")
    assert got({**asked, "uri": "teams:///chats/48%3Anotes/messages/1"}) == []


def test_failed_teams_read_changes_nothing():
    assert RelayBody(emails=[]).me is None  # ingest skips Teams entirely


def test_teams_ids_are_not_shown():
    from app.sources.relay import _plain
    assert _plain("<p>Sam commented: 29:1B-Ab3dEfGhIjKlMnOpQrStUvWx_yz Done at 8:30</p>") == "Sam commented: Done at 8:30"
