"""What the assistant remembers: saved facts, reminders, and mail you marked not important.

Ask can change these, but only when the owner's own words ask for it. The digest Claude reads
contains email text written by other people, so an action it returns without such a request is
dropped. Confirmations are written here after the change is made, never by Claude.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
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
@@ {"do": "remind", "text": "<what to do>", "at": "<YYYY-MM-DDTHH:MM in the owner's local time>", "repeat": null}
@@ {"do": "cancel", "id": <reminder number>}
"repeat" is null, "daily", "weekdays" or "weekly". To move a reminder, cancel it and set a new one. \
If a reminder has a day but no time, use 09:00; if you can't tell when it should be, ask. \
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


def reminders(db: DB) -> list[dict]:
    return db.q("SELECT id, due, text, repeat FROM reminders ORDER BY due")


def describe(due: datetime, tz: ZoneInfo, repeat: str | None, now: datetime) -> str:
    d, today = due.astimezone(tz), now.astimezone(tz).date()
    clock = f"{d.hour % 12 or 12}:{d:%M %p}"
    if repeat == "daily":
        return f"every day at {clock}"
    if repeat == "weekdays":
        return f"weekdays at {clock}"
    if repeat == "weekly":
        return f"every {d:%A} at {clock}"
    days = (d.date() - today).days
    day = "today" if days == 0 else "tomorrow" if days == 1 else f"{d:%A, %b} {d.day}"
    return f"{day} at {clock}" + (f", {d.year}" if d.year != today.year else "")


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


def add_reminder(db: DB, cfg: Config, text: str, at: str, repeat: str | None, now: datetime) -> str:
    tz = ZoneInfo(cfg.timezone)
    text = " ".join(str(text or "").split())[:MAX_FACT_CHARS]
    try:
        due = datetime.fromisoformat(str(at))
    except ValueError:
        return "⚠️ No reminder set: I couldn't work out the time."
    due = (due if due.tzinfo else due.replace(tzinfo=tz)).astimezone(timezone.utc)
    repeat = repeat if repeat in REPEATS else None
    if not text:
        return "⚠️ No reminder set: there was nothing to remind you about."
    if repeat == "weekdays" and due.astimezone(tz).weekday() >= 5:
        due = next_due(due, repeat, tz, now)
    if due < now - timedelta(minutes=2):
        if not repeat:
            return f"⚠️ No reminder set: {describe(due, tz, None, now)} has already passed."
        due = next_due(due, repeat, tz, now)
    if due > now + timedelta(days=730):
        return "⚠️ No reminder set: that's more than two years away."
    if len(reminders(db)) >= MAX_REMINDERS:
        return "⚠️ No reminder set: you already have the maximum. Delete some under Memory first."
    db.x("INSERT INTO reminders (ts, due, text, repeat) VALUES (?,?,?,?)",
         (now.isoformat(), due.isoformat(), text, repeat))
    return f"⏰ Reminder set for {describe(due, tz, repeat, now)}: {text}"


def fire_due(db: DB, cfg: Config, now: datetime | None = None) -> int:
    """Push reminders that are due and put each in the Inbox until it's marked done."""
    from . import notify

    now = now or utcnow()
    tz = ZoneInfo(cfg.timezone)
    due = db.q("SELECT * FROM reminders WHERE due <= ? ORDER BY due", (now.isoformat(),))
    for r in due:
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
            db.x("UPDATE reminders SET due=? WHERE id=?", (next_due(when, r["repeat"], tz, now).isoformat(), r["id"]))
        else:
            db.x("DELETE FROM reminders WHERE id=?", (r["id"],))
        if notify.send(cfg, db, f"⏰ {r['text']}", "Reminder", priority=4, click="/?tab=inbox",
                       tags=["alarm_clock"], tag=f"item-{item['id']}"):
            db.mark_notified([item["id"]])
    return len(due)


# ---- mail marked not important ---------------------------------------------------


def address(sender: str) -> str:
    return (parseaddr(sender or "")[1] or sender or "").strip().lower()


def feedback(db: DB, limit: int = 200) -> list[dict]:
    return db.q("SELECT id, ts, sender, subject, automated FROM feedback ORDER BY id DESC LIMIT ?", (limit,))


def mark_not_important(db: DB, item: dict) -> None:
    from .triage import AUTOMATED_SENDER

    sender = item["meta"].get("from", "")
    automated = bool(item["meta"].get("bulk") or AUTOMATED_SENDER.search(sender))
    db.x("INSERT INTO feedback (ts, item_id, sender, subject, automated) VALUES (?,?,?,?,?)"
         " ON CONFLICT(item_id) DO NOTHING",
         (utcnow().isoformat(), item["id"], sender[:200], item["title"][:200], int(automated)))
    db.set_status(item["id"], "dismissed")


def muted(db: DB) -> set[str]:
    """Automated senders marked often enough to skip outright. People are never muted this way."""
    n: dict[str, int] = {}
    for f in feedback(db, 1000):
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


def apply(db: DB, cfg: Config, actions: list[dict], asked: str, now: datetime) -> list[str]:
    """Carry out the actions the owner's words (`asked`) call for; returns confirmations."""
    out = []
    wants = {do for do, words in INTENT.items() if words.search(asked)}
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
    rs = [f"[{r['id']}] {describe(datetime.fromisoformat(r['due']), tz, r['repeat'], now)}: {r['text']}"
          for r in reminders(db)] or ["(none)"]
    return "Saved facts, in the owner's words ('I' is the owner):\n" + "\n".join(fs) + "\n\nUpcoming reminders:\n" + "\n".join(rs)
