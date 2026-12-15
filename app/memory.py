"""What the assistant remembers: saved facts, reminders, and mail and chats you marked not important.

Ask can change these, but only when the owner's own words ask for it. The digest Claude reads
contains email text written by other people, so an action it returns without such a request is
dropped. Confirmations are written here after the change is made, never by Claude.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from zoneinfo import ZoneInfo

from .config import Config
from .db import DB, utcnow
from .sources.base import Item

log = logging.getLogger(__name__)

MAX_FACTS = 50
MAX_FACT_CHARS = 300
MAX_REMINDERS = 100
MAX_ACTIONS = 5
EXAMPLES = 40  # marked emails shown to the sorter
LEARNED = ("email", "message")  # kinds Claude sorts
MUTE_AFTER = 2  # marks before an automated sender is skipped without asking Claude
REPEATS = ("daily", "weekdays", "weekly")

INTENT = {
    "remember": re.compile(r"\b(remember|memori[sz]e|keep in mind|note that|make a note|from now on|for future|don'?t forget)\b", re.I),
    "forget": re.compile(r"\b(forget|delete|remove|erase|clear|no longer|not true)\b", re.I),
    "remind": re.compile(r"\b(remind|reminders?|alert me|ping me|nudge me|notify me|don'?t let me forget)\b", re.I),
    "cancel": re.compile(r"\b(cancel|delete|remove|stop|clear|never ?mind|move|change|push|instead|reschedule)\b", re.I),
}

ACTION_HELP = """\
You can also save facts and set reminders, only when the owner's message asks for it. To do so, end \
your reply with one line per action, each starting with @@ followed by JSON:
@@ {"do": "remember", "text": "<one short fact in the owner's own words, like: Dana is my manager>"}
@@ {"do": "forget", "id": <fact number>}
@@ {"do": "remind", "text": "<what to do>", "at": "<YYYY-MM-DDTHH:MM in the owner's local time, or YYYY-MM-DD, or null>", "repeat": null}
@@ {"do": "cancel", "id": <reminder number>}
"repeat" is null, "daily", "weekdays" or "weekly". To move a reminder, cancel it and set a new one. \
Never invent a time or ask for one: if the owner gives a day but no time, "at" is just the date, and \
if they give neither, "at" is null. Those stay on their list without an alert. Words like "in the \
morning" (09:00), "at noon" or "tonight" (20:00) do count as a time. Only a repeating reminder needs \
a time, so ask if it's missing. \
The app shows its own confirmation, so never claim that something was saved, set or cancelled, and \
never mention the @@ lines. With only an action to do, reply with just the @@ lines."""


# ---- facts --------------------------------------------------------------------


def facts(db: DB) -> list[dict]:
    return db.q("SELECT id, ts, text FROM facts ORDER BY id")


def facts_text(db: DB) -> str:
    return "\n".join(f"- {f['text']}" for f in facts(db))


def add_fact(db: DB, text: str) -> str:
    text = " ".join(str(text or "").split())[:MAX_FACT_CHARS]
    if not text:
        return "⚠️ There was nothing to save."
    have = facts(db)
    if any(f["text"].lower() == text.lower() for f in have):
        return f"✓ Already remembered: {text}"
    if len(have) >= MAX_FACTS:
        return f"⚠️ Not saved: memory is full ({MAX_FACTS} facts). Delete some under Memory first."
    db.x("INSERT INTO facts (ts, text) VALUES (?,?)", (utcnow().isoformat(), text))
    return f"✓ Remembered: {text}"


def delete(db: DB, table: str, row_id: int) -> dict | None:
    """Delete one row and return it. `table` is always one of our own names, never user input."""
    assert table in ("facts", "reminders", "feedback")
    rows = db.q(f"SELECT * FROM {table} WHERE id=?", (row_id,))
    if rows:
        db.x(f"DELETE FROM {table} WHERE id=?", (row_id,))
    return rows[0] if rows else None


# ---- reminders ----------------------------------------------------------------


_reminder_lock = threading.RLock()  # so ticking one can't race with it going off


def reminders(db: DB) -> list[dict]:
    """Reminders that haven't gone off. `due` is a UTC time, just a date (no alert), or "" (no alert).
    Soonest first, undated last."""
    return db.q("SELECT id, due, text, repeat FROM reminders ORDER BY due='', due, id")


def _timed(due: str) -> bool:
    return "T" in due


def due_text(due: str, tz: ZoneInfo, repeat: str | None, now: datetime) -> str:
    if not due:
        return ""
    if _timed(due):
        return describe(datetime.fromisoformat(due), tz, repeat, now)
    return _day(date.fromisoformat(due), now.astimezone(tz).date())


def _day(d: date, today: date) -> str:
    near = {-1: "yesterday", 0: "today", 1: "tomorrow"}.get((d - today).days)
    return near or f"{d:%A, %b} {d.day}" + (f", {d.year}" if d.year != today.year else "")


def _gone_off(db: DB) -> dict[int, dict]:
    """Inbox items for reminders that went off and aren't done, by reminder id."""
    rows = db.q("SELECT * FROM items WHERE source='reminder' AND status='new' ORDER BY ts")
    return {int(r["external_id"].split("@")[0]): r for r in rows}


def open_reminders(db: DB, cfg: Config, now: datetime) -> list[dict]:
    """Everything for the Reminders list, one row each: due ones first, then by time, undated last."""
    tz = ZoneInfo(cfg.timezone)
    today = now.astimezone(tz).date().isoformat()
    with _reminder_lock:
        off, waiting = _gone_off(db), reminders(db)
    repeats = {r["id"]: r["repeat"] for r in waiting}
    out = [{"id": i, "text": r["title"], "due": True, "repeat": repeats.get(i),
            "when": due_text(r["meta"]["due"], tz, None, now)} for i, r in off.items()]
    rest = [{"id": r["id"], "text": r["text"], "repeat": r["repeat"], "when": due_text(r["due"], tz, r["repeat"], now),
             "due": bool(r["due"]) and not _timed(r["due"]) and r["due"] <= today}
            for r in waiting if r["id"] not in off]  # a repeating one comes back once you tick it
    return out + sorted(rest, key=lambda r: not r["due"])


def finish_reminder(db: DB, cfg: Config, reminder_id: int, now: datetime) -> bool:
    """Tick a reminder. One that went off is done; a repeating one ticked early skips to its next time."""
    tz = ZoneInfo(cfg.timezone)
    with _reminder_lock:
        if item := _gone_off(db).get(reminder_id):
            db.set_status(item["id"], "done")
            return True
        row = next((r for r in reminders(db) if r["id"] == reminder_id), None)
        if row is None:
            return False
        if row["repeat"]:
            later = next_due(datetime.fromisoformat(row["due"]), row["repeat"], tz, now)
            db.x("UPDATE reminders SET due=? WHERE id=?", (later.isoformat(), reminder_id))
        else:
            db.x("DELETE FROM reminders WHERE id=?", (reminder_id,))
        return True


def describe(due: datetime, tz: ZoneInfo, repeat: str | None, now: datetime) -> str:
    d, today = due.astimezone(tz), now.astimezone(tz).date()
    clock = f"{d.hour % 12 or 12}:{d:%M %p}"
    if repeat == "daily":
        return f"every day at {clock}"
    if repeat == "weekdays":
        return f"weekdays at {clock}"
    if repeat == "weekly":
        return f"every {d:%A} at {clock}"
    return f"{_day(d.date(), today)} at {clock}"


def next_due(due: datetime, repeat: str, tz: ZoneInfo, now: datetime) -> datetime:
    """The next time after now, at the same local clock time (so it survives clock changes)."""
    local = due.astimezone(tz).replace(tzinfo=None)
    step = timedelta(days=7 if repeat == "weekly" else 1)
    while True:
        local += step
        if repeat == "weekdays" and local.weekday() >= 5:
            continue
        if local.replace(tzinfo=tz) > now:
            return local.replace(tzinfo=tz).astimezone(timezone.utc)


def add_reminder(db: DB, cfg: Config, text: str, at: str | None, repeat: str | None, now: datetime) -> str:
    tz = ZoneInfo(cfg.timezone)
    text = " ".join(str(text or "").split())[:MAX_FACT_CHARS]
    at = str(at or "").strip()
    repeat = repeat if repeat in REPEATS else None
    if not text:
        return "⚠️ No reminder set: there was nothing to remind you about."
    if len(reminders(db)) >= MAX_REMINDERS:
        return "⚠️ No reminder set: you already have the maximum. Tick some off first."
    try:
        day = date.fromisoformat(at) if at and not _timed(at) else None
        due = datetime.fromisoformat(at) if _timed(at) else None
    except ValueError:
        return "⚠️ No reminder set: I couldn't work out the time."
    if due is None:  # no time, so it only goes on the list
        if repeat:
            return "⚠️ No reminder set: a repeating one needs a time."
        today = now.astimezone(tz).date()
        if day and day < today:
            return f"⚠️ No reminder set: {_day(day, today)} has already passed."
        if day and day > today + timedelta(days=730):
            return "⚠️ No reminder set: that's more than two years away."
        db.x("INSERT INTO reminders (ts, due, text, repeat) VALUES (?,?,?,NULL)",
             (now.isoformat(), day.isoformat() if day else "", text))
        return f"✓ Added to your reminders{' for ' + _day(day, today) if day else ''}, with no alert: {text}"
    due = (due if due.tzinfo else due.replace(tzinfo=tz)).astimezone(timezone.utc)
    if repeat == "weekdays" and due.astimezone(tz).weekday() >= 5:
        due = next_due(due, repeat, tz, now)
    if due < now - timedelta(minutes=2):
        if not repeat:
            return f"⚠️ No reminder set: {describe(due, tz, None, now)} has already passed."
        due = next_due(due, repeat, tz, now)
    if due > now + timedelta(days=730):
        return "⚠️ No reminder set: that's more than two years away."
    db.x("INSERT INTO reminders (ts, due, text, repeat) VALUES (?,?,?,?)",
         (now.isoformat(), due.isoformat(), text, repeat))
    return f"⏰ Reminder set for {describe(due, tz, repeat, now)}: {text}"


def fire_due(db: DB, cfg: Config, now: datetime | None = None) -> int:
    """Push reminders whose time has come. Each stays on the list, marked due, until it's ticked."""
    from . import notify

    now = now or utcnow()
    tz = ZoneInfo(cfg.timezone)
    went_off = []
    with _reminder_lock:
        for r in [r for r in reminders(db) if _timed(r["due"]) and r["due"] <= now.isoformat()]:
            when = datetime.fromisoformat(r["due"])
            ext = f"{r['id']}@{r['due']}"
            # A repeating reminder replaces its last copy instead of piling up.
            db.x("UPDATE items SET status='gone' WHERE source='reminder' AND status='new' AND external_id LIKE ?",
                 (f"{r['id']}@%",))
            db.upsert_items([Item("reminder", ext, "reminder", r["text"], "", "", r["due"], {"due": r["due"]})],
                            now.isoformat())
            item = db.q("SELECT id FROM items WHERE source='reminder' AND external_id=?", (ext,))[0]
            db.set_priority(item["id"], "high", "Reminder")
            # Moved on before sending, so a failed push can't repeat every minute. The Inbox item
            # stays un-notified in that case and the next poll tries the push again.
            if r["repeat"]:
                db.x("UPDATE reminders SET due=? WHERE id=?",
                     (next_due(when, r["repeat"], tz, now).isoformat(), r["id"]))
            else:
                db.x("DELETE FROM reminders WHERE id=?", (r["id"],))
            went_off.append((item["id"], r["text"]))
    for item_id, text in went_off:
        if notify.send(cfg, db, f"⏰ {text}", "Reminder", priority=4, click="/?tab=inbox",
                       tags=["alarm_clock"], tag=f"item-{item_id}"):
            db.mark_notified([item_id])
    return len(went_off)


# ---- marked not important ---------------------------------------------------


def address(sender: str) -> str:
    return (parseaddr(sender or "")[1] or sender or "").strip().lower()


def feedback(db: DB, limit: int = 200) -> list[dict]:
    return db.q("SELECT f.id, f.ts, f.sender, f.subject, f.automated, COALESCE(i.kind, 'email') AS kind"
                " FROM feedback f LEFT JOIN items i ON i.id = f.item_id ORDER BY f.id DESC LIMIT ?", (limit,))


def lessons(db: DB, limit: int) -> list[dict]:
    """Marked mail and Teams chats: what Claude learns from."""
    return [f for f in feedback(db, 1000) if f["kind"] in LEARNED][:limit]


def hidden(db: DB) -> set[tuple[str, str]]:
    """(source, title) of everything else that was marked. Fixed rules sort those, so there's nothing
    to learn: the same title from the same place just stays hidden."""
    rows = db.q("SELECT i.source, i.title, i.kind FROM feedback f JOIN items i ON i.id = f.item_id")
    return {(r["source"], r["title"]) for r in rows if r["kind"] not in LEARNED}


def mark_not_important(db: DB, item: dict) -> None:
    from .triage import AUTOMATED_SENDER

    learned = item["kind"] in LEARNED
    sender = item["meta"].get("from", "") if learned else ""
    automated = learned and bool(item["meta"].get("bulk") or AUTOMATED_SENDER.search(sender))
    subject = item["title"]
    if item["kind"] == "message":  # the chat's name alone says nothing about why
        last = (item["body"].splitlines() or [""])[-1]
        subject = f"Teams chat {subject[:60]}: {last}"
    db.x("INSERT INTO feedback (ts, item_id, sender, subject, automated) VALUES (?,?,?,?,?)"
         " ON CONFLICT(item_id) DO UPDATE SET ts=excluded.ts, sender=excluded.sender, subject=excluded.subject",
         (utcnow().isoformat(), item["id"], sender[:200], subject[:200], int(automated)))
    db.set_status(item["id"], "dismissed")
    if not learned:  # other open ones with this title, such as next week's meeting
        db.x("UPDATE items SET priority='ignore', reason=? WHERE source=? AND title=? AND status='new'",
             (HIDDEN_REASON, item["source"], item["title"]))


HIDDEN_REASON = "You marked this not important"


def put_back(db: DB, feedback_id: int) -> bool:
    """Undo "Not important": the sorter forgets it and the item returns to the Inbox."""
    row = delete(db, "feedback", feedback_id)
    if row is None:
        return False
    item = db.get_item(row["item_id"])
    if item and item["status"] == "dismissed":
        db.set_status(item["id"], "new")
    return True


def muted(db: DB) -> set[str]:
    """Automated senders marked often enough to skip outright. People are never muted this way."""
    n: dict[str, int] = {}
    for f in lessons(db, 1000):
        if f["automated"]:
            a = address(f["sender"])
            n[a] = n.get(a, 0) + 1
    return {a for a, c in n.items() if a and c >= MUTE_AFTER}


# ---- what Claude asked for -----------------------------------------------------------


def split_reply(reply: str) -> tuple[str, list[dict]]:
    text, actions = [], []
    for line in reply.splitlines():
        s = line.strip().strip("`").strip()
        if not s.startswith("@@"):
            text.append(line)
            continue
        try:
            a = json.loads(s[2:].strip())
        except json.JSONDecodeError:
            log.warning("unreadable action from Claude dropped")
            continue
        if isinstance(a, dict):
            actions.append(a)
    return "\n".join(text).strip(), actions[:MAX_ACTIONS]


def apply(db: DB, cfg: Config, actions: list[dict], asked: str, now: datetime,
          allowed: set[str] | None = None) -> list[str]:
    """Carry out the actions the owner's words (`asked`) call for; returns confirmations.
    `allowed` is for a caller that has already checked what they call for."""
    out = []
    wants = allowed or {do for do, words in INTENT.items() if words.search(asked)}
    if "remind" in wants and any(a.get("do") == "remind" for a in actions):
        wants.add("cancel")  # "actually make it 3pm": moving one is a cancel plus a new reminder
    for a in actions:
        do = a.get("do")
        if do not in wants:
            log.warning("action %r dropped: the owner didn't ask for it", do)
            continue
        if do == "remember":
            out.append(add_fact(db, a.get("text", "")))
        elif do == "remind":
            out.append(add_reminder(db, cfg, a.get("text", ""), a.get("at", ""), a.get("repeat"), now))
        else:
            try:
                row = delete(db, "facts" if do == "forget" else "reminders", int(a.get("id")))
            except (TypeError, ValueError):
                row = None
            if row:
                out.append(("✓ Forgot: " if do == "forget" else "✓ Cancelled reminder: ") + row["text"])
            else:
                out.append("⚠️ I couldn't find that one. Check the list under Memory.")
    return out


def context(db: DB, cfg: Config, now: datetime) -> str:
    tz = ZoneInfo(cfg.timezone)
    fs = [f"[{f['id']}] {f['text']}" for f in facts(db)] or ["(none)"]
    rs = [f"[{r['id']}] {due_text(r['due'], tz, r['repeat'], now) or 'no time'}: {r['text']}"
          for r in reminders(db)] or ["(none)"]
    return "Saved facts, in the owner's words ('I' is the owner):\n" + "\n".join(fs) + "\n\nReminders still to come, or on the list with no time:\n" + "\n".join(rs)
