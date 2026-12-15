"""Connectors added on the Connectors page that need no code: calendar links and news feeds.
(The third kind, a private address, is pushed to; see app/connectors.py.) What they return is
untrusted data."""
from __future__ import annotations

import calendar
import html
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from ..config import CustomConnector
from .base import FetchContext, FetchResult, Item, SourceError, parse_when

MAX_BYTES = 8_000_000
FEED_ITEMS = 10  # newest entries shown per feed
FEED_DAYS = 3


def clean_link(link: str) -> str:
    """The link as http(s), or SourceError. webcal: is how calendar apps spell https."""
    link = re.sub(r"^webcals?://", "https://", link.strip(), flags=re.I)
    try:
        parts = urlsplit(link)
        ok = parts.scheme in ("http", "https") and bool(parts.hostname) and not re.search(r"\s", link)
    except ValueError:
        ok = False
    if not ok or len(link) > 2000:
        raise SourceError("That isn't a web link. It should start with https://")
    return link


def web_url(link: str | None) -> str:
    """Safe to put behind an Open button, or ''."""
    link = (link or "").strip()
    return link if re.match(r"https?://", link, re.I) and len(link) <= 2000 else ""


def plain(text: str | None, n: int) -> str:
    return " ".join(html.unescape(re.sub(r"</?[a-zA-Z][^>]*(?:>|$)", " ", text or "")).split())[:n]


def download(link: str) -> bytes:
    """Errors never include the link: a private calendar link is as good as a password."""
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": "claude-assistant"}) as c:
            with c.stream("GET", clean_link(link)) as r:
                if r.status_code != 200:
                    raise SourceError(f"The link answered with an error ({r.status_code}).")
                out = bytearray()
                for chunk in r.iter_bytes():
                    out += chunk
                    if len(out) > MAX_BYTES:
                        raise SourceError("The file behind this link is too big.")
                return bytes(out)
    except httpx.TimeoutException:
        raise SourceError("The link took too long to answer.") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise SourceError("Couldn't reach that link.") from None


class CalendarLink:
    """Any calendar that offers an iCal (.ics) link, repeating events included."""

    def __init__(self, c: CustomConnector):
        self.c, self.name = c, c.id

    def fetch(self, ctx: FetchContext) -> FetchResult:
        import icalendar
        import recurring_ical_events

        data = download(self.c.link)
        if b"BEGIN:VCALENDAR" not in data[:2000].upper():
            raise SourceError("That link isn't a calendar. Look for an iCal or .ics link.")
        try:
            cal = icalendar.Calendar.from_ical(data)
            found = recurring_ical_events.of(cal, skip_bad_series=True).between(
                ctx.now.astimezone(ctx.tz),
                (ctx.now + timedelta(hours=ctx.cfg.calendar_lookahead_hours)).astimezone(ctx.tz))
            items = [self._item(ev, ctx) for ev in found]
        except Exception as e:  # the libraries raise many types on a malformed calendar
            raise SourceError(f"That calendar couldn't be read ({type(e).__name__}).") from None
        return FetchResult(items, {"event"})

    def _item(self, ev, ctx: FetchContext) -> Item:
        start = ev["DTSTART"].dt
        end = ev["DTEND"].dt if "DTEND" in ev else start

        def iso(d: date) -> str:
            if not isinstance(d, datetime):
                return parse_when(d.isoformat(), ctx.tz).isoformat()
            return (d if d.tzinfo else d.replace(tzinfo=ctx.tz)).astimezone(timezone.utc).isoformat()

        return Item(
            source=self.name, external_id=f"{str(ev.get('UID', ''))[:200]}:{iso(start)}", kind="event",
            title=plain(str(ev.get("SUMMARY", "")), 300) or "(no title)",
            body=plain(str(ev.get("LOCATION", "")), 200), url=web_url(str(ev.get("URL", ""))), ts=iso(start),
            meta={
                "start": iso(start), "end": iso(end), "all_day": not isinstance(start, datetime),
                "response": "accepted",
                "cancelled": str(ev.get("STATUS", "")).upper() == "CANCELLED",
                "busy": self.c.clashes and str(ev.get("TRANSP", "")).upper() != "TRANSPARENT",
                "calendar": self.c.name, "label": self.c.name,
            },
        )


class NewsFeed:
    """RSS or Atom. Only recent entries, and only those with one of the keywords if any are set."""

    def __init__(self, c: CustomConnector):
        self.c, self.name = c, c.id

    def fetch(self, ctx: FetchContext) -> FetchResult:
        import feedparser

        feed = feedparser.parse(download(self.c.link))
        if not feed.get("version"):
            raise SourceError("That link isn't a news feed. Look for an RSS or Atom link.")
        oldest = ctx.now - timedelta(days=FEED_DAYS)
        words = [w.lower() for w in self.c.keywords]
        items = []
        for e in feed.entries:
            title, body = plain(e.get("title"), 300), plain(e.get("summary"), 400)
            when = e.get("published_parsed") or e.get("updated_parsed")
            ts = datetime.fromtimestamp(calendar.timegm(when), timezone.utc) if when else None
            key = e.get("id") or e.get("link") or title
            if not key or (ts and ts < oldest) or (words and not any(w in f"{title} {body}".lower() for w in words)):
                continue
            items.append(Item(
                source=self.name, external_id=str(key)[:400], kind="news", title=title or "(no title)",
                body=body, url=web_url(e.get("link")), ts=ts.isoformat() if ts else "",
                meta={"label": self.c.name, "level": self.c.level},
            ))
        items.sort(key=lambda i: i.ts, reverse=True)
        return FetchResult(items[:FEED_ITEMS], {"news"})
