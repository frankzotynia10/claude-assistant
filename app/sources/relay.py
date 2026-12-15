"""Outlook mail and calendar relayed in by a cloud scheduled task.

Work tenants often block app registrations, so the assistant can't sign in to Microsoft Graph
itself. An hourly cloud task reads the mailbox through Claude's Microsoft 365 connector and
posts the raw records here (through n8n). This module turns them into Items. The records are
untrusted data: only known fields are read, and every string is length-capped.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .base import Item, parse_when

MAIL_SOURCE = "outlook_mail"
CAL_SOURCE = "outlook_calendar"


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


class RelayBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    emails: list[RelayMail] = Field(default_factory=list, max_length=100)
    events: list[RelayEvent] = Field(default_factory=list, max_length=150)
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
