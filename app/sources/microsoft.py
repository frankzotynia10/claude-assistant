"""Outlook mail and calendar (Microsoft 365 or personal), read-only, through Microsoft Graph."""
from __future__ import annotations

import os
from datetime import timedelta

import httpx

from ..config import DATA_DIR
from .base import FetchContext, FetchResult, Item, SourceNotConfigured, parse_when

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read", "Calendars.Read"]
CACHE_PATH = DATA_DIR / "ms_token_cache.json"


def msal_app():
    import msal

    client_id = os.environ.get("MS_CLIENT_ID")
    if not client_id:
        raise SourceNotConfigured("MS_CLIENT_ID is not set (see README: Microsoft setup).")
    tenant = os.environ.get("MS_TENANT", "common")
    cache = msal.SerializableTokenCache()
    if CACHE_PATH.exists():
        cache.deserialize(CACHE_PATH.read_text(encoding="utf-8"))
    app = msal.PublicClientApplication(
        client_id, authority=f"https://login.microsoftonline.com/{tenant}", token_cache=cache
    )
    return app, cache


def save_cache(cache) -> None:
    if cache.has_state_changed:
        CACHE_PATH.write_text(cache.serialize(), encoding="utf-8")


def _token() -> str:
    app, cache = msal_app()
    accounts = app.get_accounts()
    if not accounts:
        raise SourceNotConfigured("No Microsoft sign-in yet: run scripts/auth_microsoft.py.")
    result = app.acquire_token_silent(SCOPES, account=accounts[0])
    save_cache(cache)
    if not result or "access_token" not in result:
        raise SourceNotConfigured("Microsoft sign-in expired: run scripts/auth_microsoft.py again.")
    return result["access_token"]


def _get_all(url: str, params: dict | None = None, headers: dict | None = None, pages: int = 5) -> list:
    h = {"Authorization": f"Bearer {_token()}", **(headers or {})}
    out: list = []
    with httpx.Client(timeout=30) as c:
        for _ in range(pages):
            r = c.get(url, params=params, headers=h)
            r.raise_for_status()
            data = r.json()
            out.extend(data.get("value", []))
            url, params = data.get("@odata.nextLink"), None
            if not url:
                break
    return out


class OutlookMailSource:
    name = "outlook_mail"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        c = ctx.cfg.sources.outlook_mail
        since = (ctx.now - timedelta(days=c.days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
        msgs = _get_all(
            f"{GRAPH}/me/mailFolders/inbox/messages",
            {
                "$top": str(c.max_results),
                "$orderby": "receivedDateTime desc",
                "$filter": f"receivedDateTime ge {since}",
                "$select": "id,subject,from,receivedDateTime,bodyPreview,webLink,inferenceClassification",
            },
            pages=1,
        )
        known = ctx.db.known_ids(self.name, [m["id"] for m in msgs])
        items = []
        for m in msgs:
            if m["id"] in known:
                continue
            addr = (m.get("from") or {}).get("emailAddress") or {}
            items.append(Item(
                source=self.name, external_id=m["id"], kind="email",
                title=m.get("subject") or "(no subject)",
                body=(m.get("bodyPreview") or "")[:400],
                url=m.get("webLink", ""),
                ts=parse_when(m["receivedDateTime"], ctx.tz).isoformat(),
                meta={
                    "from": f"{addr.get('name', '')} <{addr.get('address', '')}>",
                    # Outlook's own "Other" (not Focused) inbox is a good bulk-mail signal.
                    "bulk": m.get("inferenceClassification") == "other",
                    "account": "Outlook",
                },
            ))
        return FetchResult(items)


class OutlookCalendarSource:
    name = "outlook_calendar"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        end = ctx.now + timedelta(hours=ctx.cfg.calendar_lookahead_hours)
        events = _get_all(
            f"{GRAPH}/me/calendarView",
            {
                "startDateTime": ctx.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDateTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "$top": "100",
                "$orderby": "start/dateTime",
                "$select": "id,subject,start,end,isAllDay,location,webLink,responseStatus,"
                           "isCancelled,showAs,isOrganizer,bodyPreview",
            },
            headers={"Prefer": 'outlook.timezone="UTC"'},
        )
        items = []
        for ev in events:
            all_day = bool(ev.get("isAllDay"))
            s, e = ev["start"]["dateTime"], ev["end"]["dateTime"]
            if all_day:  # all-day events are dates in your own time zone
                s, e = s[:10], e[:10]
            response = (ev.get("responseStatus") or {}).get("response", "none")
            if response == "organizer":
                response = "accepted"
            start = parse_when(s, ctx.tz).isoformat()
            items.append(Item(
                source=self.name, external_id=ev["id"], kind="event",
                title=ev.get("subject") or "(no title)",
                body=((ev.get("location") or {}).get("displayName") or "")[:200],
                url=ev.get("webLink", ""),
                ts=start,
                meta={
                    "start": start,
                    "end": parse_when(e, ctx.tz).isoformat(),
                    "all_day": all_day,
                    "response": response,
                    "cancelled": bool(ev.get("isCancelled")),
                    "busy": ev.get("showAs") not in ("free", "workingElsewhere"),
                    "calendar": "Outlook",
                    "organizer": bool(ev.get("isOrganizer")),
                    "notes": " ".join((ev.get("bodyPreview") or "").split())[:600],
                },
            ))
        return FetchResult(items, {"event"})
