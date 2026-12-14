"""Gmail and Google Calendar, read-only, through Google's own APIs."""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

from ..config import DATA_DIR
from .base import FetchContext, FetchResult, Item, SourceNotConfigured, parse_when

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]
TOKEN_PATH = DATA_DIR / "google_token.json"
BULK_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"}


def _service(name: str, version: str):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    if not TOKEN_PATH.exists():
        raise SourceNotConfigured("No Google sign-in yet: run scripts/auth_google.py (see README).")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if not creds.valid:
        if not (creds.expired and creds.refresh_token):
            raise SourceNotConfigured("Google sign-in is invalid: run scripts/auth_google.py again.")
        try:
            creds.refresh(Request())
        except Exception as e:  # revoked, or a 'Testing' consent screen expired it
            raise SourceNotConfigured(f"Google sign-in expired ({e}): run scripts/auth_google.py again.")
        TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    return build(name, version, credentials=creds, cache_discovery=False)


class GmailSource:
    name = "gmail"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        c = ctx.cfg.sources.gmail
        svc = _service("gmail", "v1")
        resp = svc.users().messages().list(userId="me", q=c.query, maxResults=c.max_results).execute()
        ids = [m["id"] for m in resp.get("messages", [])]
        known = ctx.db.known_ids(self.name, ids)
        items = []
        for mid in ids:
            if mid in known:  # mail never changes, so skip what we already have
                continue
            m = svc.users().messages().get(
                userId="me", id=mid, format="metadata",
                metadataHeaders=["From", "Subject", "List-Unsubscribe", "Precedence"],
            ).execute()
            h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
            bulk = (
                "list-unsubscribe" in h
                or h.get("precedence", "").lower() in ("bulk", "list", "junk")
                or bool(BULK_LABELS & set(m.get("labelIds", [])))
            )
            items.append(Item(
                source=self.name, external_id=mid, kind="email",
                title=h.get("subject") or "(no subject)",
                body=html.unescape(m.get("snippet", "")),
                url=f"https://mail.google.com/mail/u/0/#all/{m['threadId']}",
                ts=datetime.fromtimestamp(int(m["internalDate"]) / 1000, tz=timezone.utc).isoformat(),
                meta={"from": h.get("from", ""), "bulk": bulk, "account": "Gmail"},
            ))
        return FetchResult(items)


class GoogleCalendarSource:
    name = "google_calendar"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        svc = _service("calendar", "v3")
        tmin = ctx.now
        tmax = ctx.now + timedelta(hours=ctx.cfg.calendar_lookahead_hours)
        items = []
        for cal in ctx.cfg.sources.google_calendar.calendar_ids:
            page = None
            while True:
                resp = svc.events().list(
                    calendarId=cal, timeMin=tmin.isoformat(), timeMax=tmax.isoformat(),
                    singleEvents=True, orderBy="startTime", maxResults=250, pageToken=page,
                ).execute()
                for ev in resp.get("items", []):
                    items.append(self._item(cal, ev, ctx))
                page = resp.get("nextPageToken")
                if not page:
                    break
        return FetchResult(items, {"event"})

    def _item(self, cal: str, ev: dict, ctx: FetchContext) -> Item:
        start, end = ev.get("start", {}), ev.get("end", {})
        all_day = "dateTime" not in start
        me = next((a for a in ev.get("attendees", []) if a.get("self")), None)
        start_s = start.get("dateTime") or start.get("date", "")
        end_s = end.get("dateTime") or end.get("date", "")
        return Item(
            source=self.name, external_id=f"{cal}:{ev['id']}", kind="event",
            title=ev.get("summary") or "(no title)",
            body=(ev.get("location") or "")[:200],
            url=ev.get("htmlLink", ""),
            ts=parse_when(start_s, ctx.tz).isoformat(),
            meta={
                "start": parse_when(start_s, ctx.tz).isoformat(),
                "end": parse_when(end_s, ctx.tz).isoformat(),
                "all_day": all_day,
                "response": me.get("responseStatus", "accepted") if me else "accepted",
                "cancelled": ev.get("status") == "cancelled",
                "busy": ev.get("transparency") != "transparent",
                "calendar": "Google",
            },
        )
