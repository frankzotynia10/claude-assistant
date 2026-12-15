from __future__ import annotations

from ..config import Config
from .base import Source


def build_sources(cfg: Config) -> list[Source]:
    """The sources that are turned on. Imports are lazy so unused SDKs aren't needed."""
    s = cfg.sources
    out: list[Source] = []
    if s.gmail.enabled or s.google_calendar.enabled:
        from .google import GmailSource, GoogleCalendarSource
        if s.gmail.enabled:
            out.append(GmailSource())
        if s.google_calendar.enabled:
            out.append(GoogleCalendarSource())
    if s.outlook_mail.enabled or s.outlook_calendar.enabled:
        from .microsoft import OutlookCalendarSource, OutlookMailSource
        if s.outlook_mail.enabled:
            out.append(OutlookMailSource())
        if s.outlook_calendar.enabled:
            out.append(OutlookCalendarSource())
    if s.github.enabled:
        from .github import GitHubSource
        out.append(GitHubSource())
    if s.asana.enabled:
        from .asana import AsanaSource
        out.append(AsanaSource())
    for c in cfg.custom:
        if c.enabled and c.type in ("calendar", "feed"):
            from .custom import CalendarLink, NewsFeed
            out.append(CalendarLink(c) if c.type == "calendar" else NewsFeed(c))
    return out
