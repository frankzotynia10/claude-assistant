"""Shared types for sources: an Item is one email, event, PR or task."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from ..config import Config
    from ..db import DB


class SourceNotConfigured(Exception):
    """The source is enabled but its sign-in or token is missing or expired."""


@dataclass
class Item:
    source: str
    external_id: str
    kind: str  # email | event | pr | task | mention | fat | reminder
    title: str
    body: str = ""
    url: str = ""
    ts: str = ""  # ISO 8601, UTC
    # Only put stable facts here: any change re-triages the item and may alert again.
    meta: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        raw = json.dumps([self.title, self.body, self.ts, self.meta], sort_keys=True)
        return hashlib.sha1(raw.encode()).hexdigest()


@dataclass
class FetchResult:
    items: list[Item]
    # Kinds this fetch returns in full; items of these kinds not returned are retired.
    authoritative_kinds: set[str] = field(default_factory=set)


@dataclass
class FetchContext:
    cfg: "Config"
    db: "DB"
    now: datetime

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.cfg.timezone)


class Source(Protocol):
    name: str

    def fetch(self, ctx: FetchContext) -> FetchResult: ...


_FRACTION = re.compile(r"(\.\d{6})\d+")


def parse_when(value: str, tz: ZoneInfo) -> datetime:
    """Parse a date or datetime from any of the APIs into an aware UTC datetime.

    A bare date (all-day event, due date) means local midnight. A naive datetime means UTC.
    """
    value = value.strip()
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time(0), tz).astimezone(timezone.utc)
    value = _FRACTION.sub(r"\1", value.replace("Z", "+00:00"))
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
