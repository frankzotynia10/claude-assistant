import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.config import Config
from app.db import DB
from app.llm import LLMError, extract_json
from app.sources.base import Item, parse_when
from app.triage import find_conflicts, rule_priority, run_triage

TODAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)


def cfg(**rules) -> Config:
    c = Config(timezone="America/New_York")
    for k, v in rules.items():
        setattr(c.rules, k, v)
    return c


def item(kind, meta, id=1, title="t"):
    return {"id": id, "kind": kind, "meta": meta, "title": title, "body": "", "priority": None, "reason": None}


# ---- rules ------------------------------------------------------------------

def test_email_rules():
    c = cfg(vip_senders=["boss@work.com"], ignore_senders=["@spam.io"])
    assert rule_priority(item("email", {"from": "Boss <BOSS@work.com>"}), c, TODAY, {})[0] == "high"
    assert rule_priority(item("email", {"from": "x@spam.io"}), c, TODAY, {})[0] == "ignore"
    assert rule_priority(item("email", {"from": "news@shop.com", "bulk": True}), c, TODAY, {})[0] == "ignore"
    assert rule_priority(item("email", {"from": "friend@mail.com"}), c, TODAY, {}) == (None, "")


def test_pr_rules():
    c = cfg()
    failing = {"checks": "failing", "failing": [[1, "test"], [2, "lint"]]}
    assert rule_priority(item("pr", failing), c, TODAY, {}) == ("high", "CI failing: test, lint")
    assert rule_priority(item("pr", {"checks": "passing", "review_requested": True}), c, TODAY, {})[0] == "high"
    assert rule_priority(item("pr", {"checks": "passing", "author": "dependabot[bot]"}), c, TODAY, {})[0] == "low"


def test_task_due_dates():
    c = cfg()
    assert rule_priority(item("task", {"due_on": "2026-12-13"}), c, TODAY, {})[0] == "high"
    assert rule_priority(item("task", {"due_on": "2026-12-14"}), c, TODAY, {}) == ("high", "Due today")
    assert rule_priority(item("task", {"due_on": "2026-12-16"}), c, TODAY, {})[0] == "normal"
    assert rule_priority(item("task", {"due_on": None}), c, TODAY, {})[0] == "low"


def ev(id, start, end, **meta):
    return item("event", {"start": start, "end": end, "busy": True, "response": "accepted", **meta}, id=id, title=f"E{id}")


def test_conflicts_across_calendars():
    events = [
        ev(1, "2026-12-14T15:00:00+00:00", "2026-12-14T16:00:00+00:00", calendar="Google"),
        ev(2, "2026-12-14T15:30:00+00:00", "2026-12-14T16:30:00+00:00", calendar="Outlook"),
        ev(3, "2026-12-14T16:00:00+00:00", "2026-12-14T17:00:00+00:00"),  # touches 1, overlaps 2
        ev(4, "2026-12-14T15:00:00+00:00", "2026-12-14T18:00:00+00:00", response="declined"),
        ev(5, "2026-12-14T15:00:00+00:00", "2026-12-14T18:00:00+00:00", busy=False),
    ]
    c = find_conflicts(events)
    assert set(c) == {1, 2, 3}
    assert c[1] == ["E2"] and sorted(c[2]) == ["E1", "E3"]
    assert rule_priority(events[0], cfg(), TODAY, c) == ("high", "Conflicts with E2")
    assert rule_priority(events[3], cfg(), TODAY, c)[0] == "ignore"


def test_hidden_event_titles():
    c = cfg(ignore_event_titles=["Lunch", "block out"])
    lunch = ev(1, "2026-12-14T17:00:00+00:00", "2026-12-14T18:00:00+00:00")
    lunch["title"] = "LUNCH"
    block = ev(2, "2026-12-14T17:30:00+00:00", "2026-12-14T19:00:00+00:00")
    block["title"] = " Block  Out "
    meeting = ev(3, "2026-12-14T17:30:00+00:00", "2026-12-14T18:00:00+00:00")
    meeting["title"] = "Lunch with Dana"
    conflicts = find_conflicts([lunch, block, meeting], c)
    assert conflicts == {}  # hidden events don't make conflicts
    assert rule_priority(lunch, c, TODAY, conflicts) == ("ignore", "Hidden event title")
    assert rule_priority(block, c, TODAY, conflicts)[0] == "ignore"
    assert rule_priority(meeting, c, TODAY, conflicts)[0] == "normal"  # only whole titles match


def test_gmail_actionable_only_hides_low(tmp_path):
    from datetime import datetime, timezone
    from app.db import DB
    from app.sources.base import Item
    from app.triage import run_triage

    db = DB(tmp_path / "t.db")
    db.upsert_items([Item(source="gmail", external_id=str(i), kind="email", title=f"m{i}",
                          meta={"from": "a@b.com"}) for i in (1, 2)], "2026-12-14T00:00:00+00:00")
    ids = [r["id"] for r in db.q("SELECT id FROM items ORDER BY external_id")]
    db.set_priority(ids[0], "low", "Shipping notice")  # judged before the setting was on

    class FakeLLM:
        def run(self, prompt, **kw):
            return '[{"id": %d, "priority": "low", "reason": "Receipt"}]' % ids[1]
    c = cfg()
    c.sources.gmail.actionable_only = True
    run_triage(db, c, FakeLLM(), datetime(2026, 12, 14, tzinfo=timezone.utc))
    got = {r["id"]: (r["priority"], r["reason"]) for r in db.q("SELECT * FROM items")}
    assert got == {ids[0]: ("ignore", "Shipping notice"), ids[1]: ("ignore", "Receipt")}


def test_work_meeting_filter():
    from app.config import EventFilter
    c = cfg()
    c.sources.outlook_calendar.only_if = EventFilter(
        title_contains=["tech call", "on your network"], organizer=True, description_mentions=["Alex", "Example"])

    def meeting(title, **meta):
        it = ev(1, "2026-12-15T15:00:00+00:00", "2026-12-15T16:00:00+00:00", **meta)
        it.update(title=title, source="outlook_calendar")
        return rule_priority(it, c, TODAY, {})[0]

    assert meeting("AB12345 EXAMPLE CITY - Tech call") == "normal"
    assert meeting("Site tech-call") == "normal"
    assert meeting("Example Co On Your Network call #2") == "normal"
    assert meeting("Weekly sync", organizer=True) == "normal"
    assert meeting("Site check-in", notes="Agenda: Alex to walk through the upgrade.") == "normal"
    assert meeting("Site check-in", notes="Alexandria site, nothing new.") == "ignore"  # whole words only
    assert meeting("External Issues Review") == "ignore"
    assert meeting("Techcall-ish thing") == "ignore"
    # Other calendars and unset filters are untouched
    personal = ev(2, "2026-12-15T15:00:00+00:00", "2026-12-15T16:00:00+00:00")
    personal.update(title="Dentist", source="google_calendar")
    assert rule_priority(personal, c, TODAY, {})[0] == "normal"


# ---- parsing ----------------------------------------------------------------

def test_parse_when():
    ny = ZoneInfo("America/New_York")
    assert parse_when("2026-12-14", ny).isoformat() == "2026-12-14T05:00:00+00:00"
    assert parse_when("2026-12-14T15:00:00.0000000", ny).isoformat() == "2026-12-14T15:00:00+00:00"
    assert parse_when("2026-12-14T10:00:00-05:00", ny).isoformat() == "2026-12-14T15:00:00+00:00"
    assert parse_when("2026-12-14T15:00:00Z", ny).hour == 15


def test_extract_json():
    assert extract_json('```json\n[{"id": 1}]\n```') == [{"id": 1}]
    with pytest.raises(LLMError):
        extract_json("no json here")


# ---- storage and the triage loop ----------------------------------------------

def pr_item(checks):
    return Item("github", "o/r#1", "pr", "o/r#1: fix", meta={"checks": checks, "failing": [[9, "test"]] if checks == "failing" else []})


def test_upsert_change_resets_triage(tmp_path):
    db = DB(tmp_path / "t.db")
    assert db.upsert_items([pr_item("passing")], "2026-12-14T10:00:00+00:00") == 1
    i = db.q("SELECT * FROM items")[0]
    db.set_priority(i["id"], "normal", "x")
    db.mark_notified([i["id"]])
    assert db.upsert_items([pr_item("passing")], "2026-12-14T10:20:00+00:00") == 0
    assert db.upsert_items([pr_item("failing")], "2026-12-14T10:40:00+00:00") == 1
    i = db.q("SELECT * FROM items")[0]
    assert i["priority"] is None and i["notified"] == 0 and i["status"] == "new"


def test_mark_gone(tmp_path):
    db = DB(tmp_path / "t.db")
    db.upsert_items([pr_item("passing")], "2026-12-14T10:00:00+00:00")
    db.mark_gone("github", "pr", "2026-12-14T10:20:00+00:00")
    assert db.q("SELECT status FROM items")[0]["status"] == "gone"
    db.upsert_items([pr_item("passing")], "2026-12-14T10:40:00+00:00")  # reopened
    assert db.q("SELECT status FROM items")[0]["status"] == "new"


class FakeClaude:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, 0

    def run(self, prompt, **kw):
        self.calls += 1
        if self.error:
            raise self.error
        return self.reply(prompt)


def _emails(db, n):
    db.upsert_items([Item("gmail", f"m{i}", "email", f"Subject {i}", meta={"from": f"p{i}@x.com"}) for i in range(n)],
                    "2026-12-14T10:00:00+00:00")


def test_triage_batches_and_alerts(tmp_path):
    db = DB(tmp_path / "t.db")
    _emails(db, 30)
    db.upsert_items([pr_item("failing")], "2026-12-14T10:00:00+00:00")

    def reply(prompt):
        payload = json.loads(prompt.split("<emails>\n")[1].split("\n</emails>")[0])
        return json.dumps([{"id": e["id"], "priority": "high" if e["subject"] == "Subject 3" else "low", "reason": "r"} for e in payload])

    llm = FakeClaude(reply)
    alerts = run_triage(db, cfg(), llm, NOW)
    assert llm.calls == 2  # 30 emails in batches of 25
    assert sorted(a["title"] for a in alerts) == ["Subject 3", "o/r#1: fix"]
    db.mark_notified([a["id"] for a in alerts])
    assert run_triage(db, cfg(), llm, NOW) == [] and llm.calls == 2  # nothing re-sent to Claude


def test_triage_failure_does_not_retry(tmp_path):
    db = DB(tmp_path / "t.db")
    _emails(db, 3)
    llm = FakeClaude(error=LLMError("limit"))
    run_triage(db, cfg(), llm, NOW)
    run_triage(db, cfg(), llm, NOW)
    assert llm.calls == 1
    assert {r["priority"] for r in db.q("SELECT priority FROM items")} == {"normal"}


# ---- email noise and Asana mentions ---------------------------------------------

def test_account_notices_and_bulk_are_hidden():
    c = cfg()
    notice = item("email", {"from": "Google <no-reply@accounts.google.com>"}, title="Security alert")
    assert rule_priority(notice, c, TODAY, {}) == ("ignore", "Automated account notice")
    code = item("email", {"from": "Microsoft <account-security-noreply@microsoft.com>"}, title="Your single-use code")
    assert rule_priority(code, c, TODAY, {})[0] == "ignore"
    assert rule_priority(item("email", {"from": "news@shop.com", "bulk": True}), c, TODAY, {})[0] == "ignore"
    # A person writing about a password is still Claude's call.
    person = item("email", {"from": "Dana <dana@work.com>"}, title="Password for the shared drive")
    assert rule_priority(person, c, TODAY, {}) == (None, "")


def test_rules_rejudge_already_triaged_email(tmp_path):
    db = DB(tmp_path / "a.db")
    db.upsert_items([Item("gmail", "1", "email", "Security alert", meta={"from": "no-reply@accounts.google.com"})], NOW.isoformat())
    (row,) = db.q("SELECT id FROM items")
    db.set_priority(row["id"], "high", "Claude said so")

    class NoClaude:
        def run(self, *a, **k):
            raise AssertionError("rules should decide this")

    run_triage(db, cfg(), NoClaude(), NOW)
    assert db.q("SELECT priority FROM items")[0]["priority"] == "ignore"


def test_asana_fats():
    from datetime import date
    from app.sources.asana import is_fat, project_name, week_window
    assert week_window(date(2026, 12, 16)) == (date(2026, 12, 14), date(2026, 12, 20))  # Wednesday
    assert week_window(date(2026, 12, 19)) == (date(2026, 12, 21), date(2026, 12, 27))  # Saturday: next week
    titles = ["Conduct Factory Acceptance Test"]
    assert is_fat("Conduct Factory Acceptance Test (FAT)", titles)
    assert not is_fat("Example FAT Setup and System Integration (In-House)", titles)
    assert not is_fat("Generate FAT (Final) / SAT (Draft) Form", titles)
    assert project_name(["Resource Calendar", "Example Control Room Upgrade <S12345>"], ["Resource Calendar"]) \
        == "Example Control Room Upgrade"
    assert project_name(["Resource Calendar"], ["Resource Calendar"]) == "Resource Calendar"
    fat = item("fat", {"due_on": "2026-12-16", "assignee": "Sam Lee"})
    assert rule_priority(fat, cfg(), date(2026, 12, 14), {}) == ("normal", "FAT Wednesday Dec 16 · Sam Lee")
    assert rule_priority(fat, cfg(), date(2026, 12, 15), {})[1] == "FAT tomorrow · Sam Lee"