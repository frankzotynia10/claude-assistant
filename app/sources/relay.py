"""Outlook mail, calendar and Teams messages relayed in by a cloud scheduled task.

Work tenants often block app registrations, so the assistant can't sign in to Microsoft Graph
itself. An hourly cloud task reads the mailbox through Claude's Microsoft 365 connector and
posts the raw records here (through n8n). This module turns them into Items. The records are
untrusted data: only known fields are read, and every string is length-capped.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .base import Item, parse_when

MAIL_SOURCE = "outlook_mail"
CAL_SOURCE = "outlook_calendar"
TEAMS_SOURCE = "teams"
TEAMS_ID = re.compile(r"(?<![\w:])(?:8|28|29):[\w:.-]{20,}")  # some apps put these in their messages
KEEP_MESSAGES = 6  # shown per chat
KEEP_SEEN = 120  # message ids remembered per chat, more than one relay can carry


def _s(v: Any, n: int) -> str:
    return str(v or "").strip()[:n]


class RelayMail(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=400)
    subject: str | None = None
    sender: str | None = None
    senderName: str | None = None
    receivedDateTime: str
    summary: str | None = None
    webLink: str | None = None
    importance: str | None = None


class RelayTime(BaseModel):
    model_config = ConfigDict(extra="ignore")
    dateTime: str
    timeZone: str | None = "UTC"


class RelayEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=400)
    subject: str | None = None
    start: RelayTime
    end: RelayTime
    isAllDay: bool = False
    isCancelled: bool = False
    showAs: str | None = None
    calendarOwnerResponse: str | None = None
    location: str | None = None
    webLink: str | None = None
    isOrganizer: bool = False
    summary: str | None = None  # start of the description


class RelayPerson(BaseModel):
    model_config = ConfigDict(extra="ignore")
    displayName: str | None = None
    email: str | None = None


class RelayMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=100)
    uri: str = Field(default="", max_length=1000)
    chatId: str | None = None  # absent for channel posts
    summary: str | None = None
    createdDateTime: str
    sender: RelayPerson | None = Field(default=None, alias="from")
    webUrl: str | None = None

    @field_validator("sender", mode="before")
    @classmethod
    def _name_only(cls, v: Any) -> Any:
        """Reading a chat directly gives just the sender's name; search gives name and email."""
        return {"displayName": v} if isinstance(v, str) else v


class RelayChat(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(max_length=400)
    chatType: str | None = None  # oneOnOne | group | meeting
    topic: str | None = None


class RelayOwner(BaseModel):
    """Who "me" is in Teams: tells your own replies apart and spots mentions of you."""
    model_config = ConfigDict(extra="ignore")
    emails: list[str] = Field(default_factory=list, max_length=10)
    names: list[str] = Field(default_factory=list, max_length=10)


class RelayBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    emails: list[RelayMail] = Field(default_factory=list, max_length=100)
    events: list[RelayEvent] = Field(default_factory=list, max_length=150)
    messages: list[RelayMessage] = Field(default_factory=list, max_length=200)
    chats: list[RelayChat] = Field(default_factory=list, max_length=100)
    # Sent only when Teams was read, so a failed read doesn't look like a quiet hour.
    me: RelayOwner | None = None
    # True when `events` is every event in the lookahead window, so missing ones can be retired.
    events_complete: bool = False


# Outlook sometimes names zones the Windows way.
WINDOWS_ZONES = {
    "Eastern Standard Time": "America/New_York", "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver", "US Mountain Standard Time": "America/Phoenix",
    "Pacific Standard Time": "America/Los_Angeles", "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu", "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin", "Romance Standard Time": "Europe/Paris",
    "India Standard Time": "Asia/Kolkata", "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo", "AUS Eastern Standard Time": "Australia/Sydney",
}


def _link(url: str | None) -> str:
    u = _s(url, 1000)
    return u if u.startswith("https://") else ""


def _when(t: RelayTime, all_day: bool, tz: ZoneInfo) -> str:
    raw = t.dateTime.strip()
    if all_day:  # an all-day event is a date in your own time zone
        return parse_when(raw[:10], tz).isoformat()
    name = (t.timeZone or "UTC").strip()
    try:
        zone = timezone.utc if name.upper() in ("UTC", "Z") else ZoneInfo(WINDOWS_ZONES.get(name, name))
    except Exception:  # an unknown zone name: UTC is the connector's default
        zone = timezone.utc
    dt = datetime.fromisoformat(parse_when(raw, timezone.utc).replace(tzinfo=None).isoformat())
    return dt.replace(tzinfo=zone).astimezone(timezone.utc).isoformat()


def mail_items(mails: list[RelayMail], tz: ZoneInfo) -> list[Item]:
    out = []
    for m in mails:
        addr, name = _s(m.sender, 200), _s(m.senderName, 120)
        out.append(Item(
            source=MAIL_SOURCE, external_id=m.id, kind="email",
            title=_s(m.subject, 300) or "(no subject)",
            body=" ".join(_s(m.summary, 1200).split())[:400],
            url=_link(m.webLink),
            ts=parse_when(m.receivedDateTime, tz).isoformat(),
            meta={"from": f"{name} <{addr}>" if name else addr, "bulk": False, "account": "Outlook",
                  "important": (m.importance or "").lower() == "high"},
        ))
    return out


def event_items(events: list[RelayEvent], tz: ZoneInfo) -> list[Item]:
    out = []
    for ev in events:
        response = (ev.calendarOwnerResponse or "none")
        organizer = ev.isOrganizer or response == "organizer"
        if response == "organizer":
            response = "accepted"
        start = _when(ev.start, ev.isAllDay, tz)
        out.append(Item(
            source=CAL_SOURCE, external_id=ev.id, kind="event",
            title=_s(ev.subject, 300) or "(no title)",
            body=_s(ev.location, 200),
            url=_link(ev.webLink),
            ts=start,
            meta={"start": start, "end": _when(ev.end, ev.isAllDay, tz), "all_day": ev.isAllDay,
                  "response": response, "cancelled": ev.isCancelled,
                  "busy": (ev.showAs or "busy") not in ("free", "workingElsewhere"),
                  "calendar": "Outlook", "organizer": organizer,
                  "notes": " ".join(_s(ev.summary, 2000).split())[:600]},
        ))
    return out


def _conversation(m: RelayMessage) -> tuple[str, str]:
    """(stable id, kind) of the chat or channel a message belongs to."""
    place = m.uri.rsplit("/messages/", 1)[0]
    cid = m.chatId or (unquote(place.split("/chats/", 1)[1]) if "/chats/" in place else "")
    if not cid:
        return place, "channel"
    if cid.endswith("@unq.gbl.spaces"):
        return cid, "oneOnOne"
    return cid, "meeting" if cid.startswith("19:meeting_") else "group"


def _sent(m: RelayMessage, tz: ZoneInfo) -> str:
    """A Teams message id is its exact send time in ms; the search index's own time can be seconds off."""
    if len(m.id) == 13 and m.id.isdigit():
        return datetime.fromtimestamp(int(m.id) / 1000, timezone.utc).isoformat(timespec="milliseconds")
    return parse_when(m.createdDateTime, tz).isoformat(timespec="milliseconds")


def _plain(text: str | None) -> str:
    """Message text without markup or Teams' own user ids. A long message can be cut off mid-tag."""
    text = html.unescape(re.sub(r"</?[a-zA-Z][^>]*(?:>|$)", " ", text or ""))
    return " ".join(TEAMS_ID.sub(" ", text).split())


def teams_items(body: RelayBody, tz: ZoneInfo, stored: dict[str, dict]) -> tuple[list[Item], list[str]]:
    """One item per conversation that has messages you haven't answered.

    `stored` is the items already filed, by conversation id. Returns the items to save and the ids
    of conversations you have since replied in. Notes to yourself are never read.
    """
    me = body.me or RelayOwner()
    mine = {e.strip().lower() for e in me.emails if e.strip()}
    names = [n.strip() for n in me.names if n.strip()]
    full_names = {n.lower() for n in names if " " in n}
    chats = {c.id: c for c in body.chats}
    convs: dict[str, list[tuple[str, RelayMessage]]] = {}
    for m in {m.id: m for m in body.messages}.values():
        cid, _ = _conversation(m)
        if not cid or cid.startswith("48:"):  # 48:notes is the chat with yourself
            continue
        convs.setdefault(cid, []).append((_sent(m, tz), m))

    items, answered = [], []
    for cid, msgs in convs.items():
        msgs.sort(key=lambda x: (x[0], x[1].id))
        kind = (chats[cid].chatType if cid in chats else None) or _conversation(msgs[0][1])[1]
        topic = _s(chats[cid].topic, 120) if cid in chats else ""
        is_me = lambda m: bool(m.sender and (_s(m.sender.email, 200).lower() in mine
                                             or _s(m.sender.displayName, 200).lower() in full_names))
        my_last = max((at for at, m in msgs if is_me(m)), default="")
        if kind == "channel":  # posting in a channel isn't answering everyone in it
            my_last = ""
        old = stored.get(cid)
        # Search can miss a message and find it an hour later, so go by id, not by time.
        seen = old["meta"].get("seen", []) if old else []
        fresh = [
            {"at": at, "who": _s(m.sender and (m.sender.displayName or m.sender.email), 80) or "Someone",
             "email": _s(m.sender and m.sender.email, 200), "url": _link(m.webUrl),
             "text": _plain(m.summary)[:500] or "(a file, picture or reaction)"}
            for at, m in msgs if not is_me(m) and at > my_last and m.id not in seen
        ]
        replied = bool(old) and my_last > old["ts"]
        if replied:
            answered.append(cid)
        if not fresh:
            continue
        # Add to what's still waiting; after you reply or clear it, only newer messages count.
        waiting = old["meta"].get("messages", []) if old and old["status"] == "new" and not replied else []
        keep = sorted(waiting + fresh, key=lambda m: m["at"])[-KEEP_MESSAGES:]
        last = keep[-1]
        people = list(dict.fromkeys(m["who"] for m in keep))
        text = "\n".join(m["text"] if kind == "oneOnOne" else f"{m['who']}: {m['text']}" for m in keep)
        mentioned = any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", m["text"], re.I) for n in names for m in keep)
        items.append(Item(
            source=TEAMS_SOURCE, external_id=cid, kind="message",
            title=last["who"] if kind == "oneOnOne" else topic or ", ".join(people[:3]),
            body=text[-1500:], url=last["url"], ts=last["at"],
            meta={"from": f"{last['who']} <{last['email']}>" if last["email"] else last["who"],
                  "chat": kind, "mentioned": mentioned, "messages": keep,
                  "seen": (seen + [m.id for _, m in msgs if m.id not in seen])[-KEEP_SEEN:]},
        ))
    return items, answered
