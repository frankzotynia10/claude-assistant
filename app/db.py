"""SQLite storage for items, Claude call usage, briefs and fix suggestions."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .sources.base import Item

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    fingerprint TEXT NOT NULL,
    priority TEXT,            -- NULL until triaged: ignore | low | normal | high
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'new',   -- new | done | dismissed | gone | off (its source is turned off)
    notified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (source, external_id)
);
CREATE INDEX IF NOT EXISTS items_status ON items (status, priority);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    ok INTEGER NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS briefs (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    content TEXT NOT NULL,
    used_llm INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id),
    ts TEXT NOT NULL,
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    keys TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    due TEXT NOT NULL,        -- UTC time, or just a date or '' (both: listed, no alert)
    text TEXT NOT NULL,
    repeat TEXT               -- NULL | daily | weekdays | weekly
);

CREATE TABLE IF NOT EXISTS feedback (  -- items marked "not important"
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    item_id INTEGER NOT NULL UNIQUE,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    automated INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS source_status (
    source TEXT PRIMARY KEY,
    state TEXT NOT NULL,      -- ok | error | not_configured
    detail TEXT NOT NULL,
    ts TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    if "meta" in d:
        d["meta"] = json.loads(d["meta"] or "{}")
    return d


QUIET = timedelta(hours=12)


def _quiet(last_seen: str, now: str) -> bool:
    return datetime.fromisoformat(now) - datetime.fromisoformat(last_seen) > QUIET


class DB:
    def __init__(self, path: str | Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [_row(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def x(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self.lock:
            return self.conn.execute(sql, tuple(params)).lastrowid or 0

    # ---- items -------------------------------------------------------------

    def known_ids(self, source: str, external_ids: list[str]) -> set[str]:
        if not external_ids:
            return set()
        marks = ",".join("?" * len(external_ids))
        rows = self.q(
            f"SELECT external_id FROM items WHERE source=? AND external_id IN ({marks})",
            [source, *external_ids],
        )
        return {r["external_id"] for r in rows}

    def upsert_items(self, items: list[Item], seen_at: str) -> int:
        """Insert new items and refresh changed ones. Returns how many were new or changed.

        A changed item (say a PR whose CI went from passing to failing) goes back to
        status 'new' and is triaged and, if it is important, alerted again. So does a note
        another tool sends again after a quiet spell: the same failure is back.
        """
        changed = 0
        with self.lock:
            for it in items:
                fp = it.fingerprint()
                rows = self.q(
                    "SELECT id, fingerprint, status, last_seen FROM items WHERE source=? AND external_id=?",
                    (it.source, it.external_id),
                )
                meta = json.dumps(it.meta, sort_keys=True)
                if not rows:
                    self.x(
                        "INSERT INTO items (source, external_id, kind, title, body, url, ts, meta,"
                        " fingerprint, created_at, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (it.source, it.external_id, it.kind, it.title, it.body, it.url, it.ts,
                         meta, fp, seen_at, seen_at),
                    )
                    changed += 1
                elif rows[0]["fingerprint"] != fp or (it.kind == "note" and _quiet(rows[0]["last_seen"], seen_at)):
                    self.x(
                        "UPDATE items SET kind=?, title=?, body=?, url=?, ts=?, meta=?, fingerprint=?,"
                        " priority=NULL, reason=NULL, notified=0, status='new', last_seen=? WHERE id=?",
                        (it.kind, it.title, it.body, it.url, it.ts, meta, fp, seen_at, rows[0]["id"]),
                    )
                    changed += 1
                else:
                    # Reappearing after being marked gone (e.g. a PR reopened) makes it new again.
                    self.x(
                        "UPDATE items SET last_seen=?,"
                        " status=CASE WHEN status='gone' THEN 'new' ELSE status END WHERE id=?",
                        (seen_at, rows[0]["id"]),
                    )
        return changed

    def mark_gone(self, source: str, kind: str, seen_at: str) -> None:
        """For sources that return the full current set, retire items no longer returned."""
        self.x(
            "UPDATE items SET status='gone' WHERE source=? AND kind=? AND last_seen < ?"
            " AND status='new'",
            (source, kind, seen_at),
        )

    def retire(self, source: str, external_id: str) -> None:
        self.x("UPDATE items SET status='gone' WHERE source=? AND external_id=? AND status='new'",
               (source, external_id))

    def set_source_active(self, source: str, on: bool) -> None:
        """Turning a source off hides its open items; turning it on brings them back."""
        self.x("UPDATE items SET status=? WHERE source=? AND status=?",
               ("new", source, "off") if on else ("off", source, "new"))

    def patch_meta(self, source: str, changes: dict[str, Any]) -> None:
        with self.lock:
            for r in self.q("SELECT id, meta FROM items WHERE source=?", (source,)):
                self.x("UPDATE items SET meta=? WHERE id=?",
                       (json.dumps({**r["meta"], **changes}, sort_keys=True), r["id"]))

    def forget_source(self, source: str) -> None:
        self.x("DELETE FROM items WHERE source=?", (source,))
        self.x("DELETE FROM source_status WHERE source=?", (source,))

    def resort_group_chats(self) -> None:
        """Group chats hidden by the "mentions" rule go back to Claude when that rule is lifted."""
        self.x("UPDATE items SET priority=NULL WHERE source='teams' AND status='new'"
               " AND reason='Group chat that doesn''t mention you'")

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        rows = self.q("SELECT * FROM items WHERE id=?", (item_id,))
        return rows[0] if rows else None

    def set_priority(self, item_id: int, priority: str, reason: str) -> None:
        self.x("UPDATE items SET priority=?, reason=? WHERE id=?", (priority, reason, item_id))

    def set_status(self, item_id: int, status: str) -> None:
        self.x("UPDATE items SET status=? WHERE id=?", (status, item_id))

    def mark_notified(self, ids: list[int]) -> None:
        for i in ids:
            self.x("UPDATE items SET notified=1 WHERE id=?", (i,))

    # ---- reports from scheduled jobs ----------------------------------------

    def add_report(self, source: str, title: str, content: str) -> int:
        return self.x(
            "INSERT INTO reports (ts, source, title, content) VALUES (?,?,?,?)",
            (utcnow().isoformat(), source, title, content),
        )

    def reports(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.q("SELECT * FROM reports ORDER BY ts DESC LIMIT ?", (limit,))

    # ---- status, usage -----------------------------------------------------

    def set_source_status(self, source: str, state: str, detail: str) -> None:
        self.x(
            "INSERT INTO source_status (source, state, detail, ts) VALUES (?,?,?,?)"
            " ON CONFLICT(source) DO UPDATE SET state=excluded.state, detail=excluded.detail,"
            " ts=excluded.ts",
            (source, state, detail[:500], utcnow().isoformat()),
        )

    def record_llm_call(self, **kw: Any) -> None:
        self.x(
            "INSERT INTO llm_calls (ts, purpose, model, ok, cost_usd, input_tokens, output_tokens,"
            " duration_ms, error) VALUES (?,?,?,?,?,?,?,?,?)",
            (utcnow().isoformat(), kw["purpose"], kw["model"], int(kw["ok"]),
             kw.get("cost_usd", 0.0), kw.get("input_tokens", 0), kw.get("output_tokens", 0),
             kw.get("duration_ms", 0), kw.get("error")),
        )

    def llm_calls_since(self, since_iso: str) -> int:
        return self.q("SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ?", (since_iso,))[0]["n"]
