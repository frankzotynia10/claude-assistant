"""The Connectors page: what each connector is, whether it works, and changing it safely.

A change to a connector that's on is tried against the real service first and only saved if it
works. Saved tokens and private links are never sent back to the page.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import secrets
import threading
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from . import discord
from .assistant import Assistant
from .config import Config, CustomConnector
from .db import DB, utcnow
from .settings import Store, trying
from .sources import build_sources
from .sources.base import FetchContext, Item, SourceError, SourceNotConfigured
from .sources.custom import clean_link, web_url

MAX_CUSTOM = 20


class ConnectorError(ValueError):
    """Shown to the user as is."""


def _f(key: str, label: str, kind: str, hint: str = "", options: list[tuple[str, str]] | None = None) -> dict:
    return {"key": key, "label": label, "kind": kind, "hint": hint, "options": options}


BUILTIN: dict[str, dict[str, Any]] = {
    "gmail": {"name": "Gmail", "fields": [
        _f("query", "Which mail to read", "text", "A Gmail search, such as in:inbox newer_than:2d"),
        _f("actionable_only", "Only mail that needs action", "bool", "Hides mail rated low. Applies to new mail."),
    ]},
    "google_calendar": {"name": "Google Calendar", "fields": [
        _f("calendar_ids", "Calendars", "list", "One per line: primary, or a calendar's ID from its settings."),
    ]},
    "outlook_mail": {"name": "Outlook mail", "fields": []},
    "outlook_calendar": {"name": "Outlook calendar", "fields": [
        _f("only_if.title_contains", "Show meetings with these words in the title", "list", "One per line."),
        _f("only_if.description_mentions", "Or that mention", "list", "One per line, such as your name."),
        _f("only_if.organizer", "Or that I organize", "bool", "With all three empty, every meeting shows."),
    ]},
    "teams": {"name": "Teams", "fields": [
        _f("group_chats", "Group chats", "choice", "Direct messages always count.",
           [("relevant", "Let Claude pick what needs me"), ("mentions", "Only messages that name me")]),
    ]},
    "github": {"name": "GitHub", "fields": [
        _f("repos", "Only these repositories", "list",
           "One owner/name per line. Empty means every pull request that involves you."),
    ], "token": {"env": "GITHUB_TOKEN", "label": "GitHub token",
                 "url": "https://github.com/settings/personal-access-tokens"}},
    "asana": {"name": "Asana", "fields": [
        _f("fat_search", "Search for", "text"),
        _f("fat_titles", "Task name contains", "list", "One per line."),
        _f("skip_projects", "Projects to leave out of the title", "list", "One per line."),
    ], "token": {"env": "ASANA_TOKEN", "label": "Asana token", "url": "https://app.asana.com/0/my-apps"}},
}
TYPES: dict[str, dict[str, Any]] = {
    "calendar": {
        "name": "Calendar link", "link": "iCal link",
        "about": "Any calendar that has an iCal (.ics) link: school, sports, family.",
        "fields": [_f("clashes", "Warn me about clashes", "bool",
                      "Turn off for calendars you only follow, like a team's games.")]},
    "feed": {
        "name": "News feed", "link": "Feed link",
        "about": "An RSS or Atom link: a blog, new releases, a status page.",
        "fields": [_f("keywords", "Only entries with these words", "list", "One per line. Empty means everything."),
                   _f("level", "Show as", "choice", "", [("normal", "Worth a look"), ("low", "Low priority")])]},
    "inbox": {
        "name": "Private address", "link": None,
        "about": "Lets Home Assistant, n8n or a script put items in your Inbox.", "fields": []},
    "siri": {
        "name": "Siri shortcut", "link": None,
        "about": "Say a reminder or ask about your day with an iPhone shortcut.", "fields": []},
}
ADDRESSES = {"inbox": "/api/in/", "siri": "/api/siri/"}  # kinds reached by a secret address
UNUSED = {"inbox": "Nothing received yet", "siri": "Not used yet"}


def _clean(field: dict, value: Any) -> Any:
    label = field["label"]
    if field["kind"] == "bool":
        if not isinstance(value, bool):
            raise ConnectorError(f"{label}: should be on or off.")
        return value
    if field["kind"] == "choice":
        if value not in [k for k, _ in field["options"]]:
            raise ConnectorError(f"{label}: pick one of the choices.")
        return value
    if field["kind"] == "list":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConnectorError(f"{label}: should be a list.")
        out = list(dict.fromkeys(v.strip() for v in value if v.strip()))
        if len(out) > 50 or any(len(v) > 200 for v in out):
            raise ConnectorError(f"{label}: that's too long.")
        if field["key"] == "repos" and (bad := [v for v in out if not re.fullmatch(r"[\w.-]+/[\w.-]+", v)]):
            raise ConnectorError(f"“{bad[0]}” should look like owner/name.")
        return out
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ConnectorError(f"{label}: can't be empty.")
    return value.strip()


def _name(value: Any) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > 40:
        raise ConnectorError("Give it a name of up to 40 characters.")
    return name


def _token(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[\x21-\x7e]{8,500}", value):
        raise ConnectorError("That doesn't look like a token. Paste just the token, with nothing around it.")
    return value


def _link(link: str) -> str:
    try:
        return clean_link(link)
    except SourceError as e:
        raise ConnectorError(str(e)) from None


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def explain(e: Exception) -> str:
    if isinstance(e, (SourceError, SourceNotConfigured)):
        return str(e)
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code in (401, 403):
            return f"It refused the token ({code}). It may be wrong, expired or missing a permission."
        return f"The service answered with an error ({code})."
    if isinstance(e, httpx.TimeoutException):
        return "The service took too long to answer."
    if isinstance(e, httpx.HTTPError):
        return "Couldn't reach the service."
    return f"{type(e).__name__}: {e}"[:300]


class Connectors:
    def __init__(self, cfg: Config, db: DB, assistant: Assistant, store: Store):
        self.cfg, self.db, self.assistant, self.store = cfg, db, assistant, store
        self.lock = threading.Lock()  # one change at a time

    # ---- reading -----------------------------------------------------------

    @staticmethod
    def _switch(cid: str) -> str:
        """The setting the on/off switch controls. Without a Microsoft app registration, Outlook
        and Teams only arrive through the relay."""
        if cid == "teams" or (cid.startswith("outlook_") and not os.environ.get("MS_CLIENT_ID")):
            return "relay"
        return "enabled"

    def _custom(self, cid: str) -> CustomConnector:
        for c in self.cfg.custom:
            if c.id == cid:
                return c
        raise KeyError(cid)

    def get(self, cid: str) -> dict:
        row = (self.db.q("SELECT * FROM source_status WHERE source=?", (cid,)) or [{}])[0]
        out = {"id": cid, "state": row.get("state", ""), "detail": row.get("detail", ""), "ts": row.get("ts", "")}
        if cid in BUILTIN:
            spec, conf = BUILTIN[cid], getattr(self.cfg.sources, cid)
            switch = self._switch(cid)
            values = conf.model_dump()
            values.update({f"only_if.{k}": v for k, v in (values.get("only_if") or {}).items()})
            out.update(type=cid, builtin=True, name=spec["name"], enabled=getattr(conf, switch),
                       relayed=switch == "relay", can_test=switch != "relay", link=None, token=None)
            if t := spec.get("token"):
                saved = ("page" if self.store.data["tokens"].get(t["env"])
                         else "server" if os.environ.get(t["env"]) else "")
                out["token"] = {"label": t["label"], "url": t["url"], "saved": saved}
        else:
            c = self._custom(cid)
            spec, values = TYPES[c.type], c.model_dump()
            out.update(type=c.type, builtin=False, name=c.name, enabled=c.enabled, relayed=False, token=None,
                       can_test=c.type not in ADDRESSES,
                       link={"label": spec["link"], "host": urlsplit(c.link).hostname or ""} if spec["link"] else None)
        empty = {"list": [], "bool": False}
        out["fields"] = [{**f, "value": values.get(f["key"], empty.get(f["kind"], ""))} for f in spec["fields"]]
        if not out["enabled"]:
            out["state"] = "off"
        return out

    def all(self) -> list[dict]:
        return [self.get(cid) for cid in [*BUILTIN, *(c.id for c in self.cfg.custom)]]

    @staticmethod
    def types() -> list[dict]:
        defaults = CustomConnector(id="x", type="feed", name="x").model_dump()
        return [{"type": t, "name": s["name"], "about": s["about"], "link": s["link"],
                 "fields": [{**f, "value": defaults[f["key"]]} for f in s["fields"]]} for t, s in TYPES.items()]

    # ---- changing ----------------------------------------------------------

    def _edited(self, cid: str, patch: dict) -> tuple[dict, dict[str, str]]:
        """The saved data with `patch` applied, plus a token to try. Nothing is saved yet."""
        data, tokens = copy.deepcopy(self.store.data), {}
        builtin = cid in BUILTIN
        spec = BUILTIN[cid] if builtin else TYPES[self._custom(cid).type]
        target = data["sources"].setdefault(cid, {}) if builtin else next(c for c in data["custom"] if c["id"] == cid)

        fields = {f["key"]: f for f in spec["fields"]}
        for key, value in (patch.get("settings") or {}).items():
            if key not in fields:
                raise ConnectorError("There's no such setting.")
            value = _clean(fields[key], value)
            if key.startswith("only_if."):
                if target.get("only_if") is None:
                    current = getattr(self.cfg.sources, cid).only_if
                    target["only_if"] = current.model_dump() if current else {}
                target["only_if"][key.split(".", 1)[1]] = value
            else:
                target[key] = value
        if "only_if" in target and not any((target["only_if"] or {}).values()):
            target["only_if"] = None  # an empty filter would hide every meeting

        if patch.get("enabled") is not None:
            target[self._switch(cid) if builtin else "enabled"] = bool(patch["enabled"])
        if patch.get("name") is not None:
            if builtin:
                raise ConnectorError("This one can't be renamed.")
            target["name"] = _name(patch["name"])
        if patch.get("link"):
            if builtin or not spec["link"]:
                raise ConnectorError("This one has no link.")
            target["link"] = _link(patch["link"])
        if patch.get("token") or patch.get("forget_token"):
            if not spec.get("token"):
                raise ConnectorError("This one has no token.")
            env = spec["token"]["env"]
            if patch.get("token"):
                data["tokens"][env] = tokens[env] = _token(patch["token"])
            else:
                data["tokens"].pop(env, None)
                tokens[env] = os.environ.get(env, "")
        return data, tokens

    def _config(self, data: dict) -> Config:
        try:
            return self.store.config(data, strict=True)
        except (ValidationError, TypeError):  # the message would repeat the values
            raise ConnectorError("Those settings don't fit together.") from None

    def _try(self, cid: str, cfg: Config, tokens: dict[str, str]) -> str:
        """Fetch once from the real service with this config. Stores nothing."""
        src = next((s for s in build_sources(cfg) if s.name == cid), None)
        if src is None:
            raise ConnectorError("There's nothing to test.")
        try:
            with trying(tokens):
                res = src.fetch(FetchContext(cfg, self.db, utcnow()))
        except Exception as e:
            raise ConnectorError(explain(e)) from None
        if not res.authoritative_kinds:
            return "It works."  # mail: only new mail is counted, so 0 would read like a problem
        n = len(res.items)
        return f"It works. {n or 'No'} item{'' if n == 1 else 's'} right now."

    def test(self, cid: str, patch: dict) -> str:
        data, tokens = self._edited(cid, {**patch, "enabled": True})
        if not self.get(cid)["can_test"]:
            raise ConnectorError("This one can't be tested from here: its items are sent to the app.")
        return self._try(cid, self._config(data), tokens)

    def update(self, cid: str, patch: dict) -> tuple[dict, str]:
        with self.lock:
            data, tokens = self._edited(cid, patch)
            before = self.get(cid)
            cfg = self._config(data)
            on = before["enabled"] if patch.get("enabled") is None else bool(patch["enabled"])
            touched = any(patch.get(k) for k in ("settings", "link", "token", "forget_token"))
            note = ""
            if on and before["can_test"] and (touched or not before["enabled"]):
                note = self._try(cid, cfg, tokens)
            self._apply(data, cfg)
            if note:
                self.db.set_source_status(cid, "ok", note)
            if on != before["enabled"]:
                self.db.set_source_active(cid, on)
            if not before["builtin"]:
                c = self._custom(cid)
                self.db.patch_meta(cid, {
                    "label": c.name,
                    **({"calendar": c.name} if c.type == "calendar" else {}),
                    **({"level": c.level} if c.type == "feed" else {}),
                })
            if cid == "teams" and "group_chats" in (patch.get("settings") or {}):
                self.db.resort_group_chats()
            return self.get(cid), note

    def add(self, kind: str, body: dict) -> dict:
        with self.lock:
            if kind not in TYPES:
                raise ConnectorError("There's no such kind of connector.")
            if len(self.store.data["custom"]) >= MAX_CUSTOM:
                raise ConnectorError(f"That's the limit of {MAX_CUSTOM}. Remove one first.")
            spec = TYPES[kind]
            row = {"id": "c_" + secrets.token_hex(4), "type": kind, "name": _name(body.get("name")), "enabled": True}
            fields = {f["key"]: f for f in spec["fields"]}
            for key, value in (body.get("settings") or {}).items():
                if key not in fields:
                    raise ConnectorError("There's no such setting.")
                row[key] = _clean(fields[key], value)
            address = None
            if spec["link"]:
                row["link"] = _link(body.get("link") or "")
            else:
                address, row["key_hash"] = self._address(kind)
            data = copy.deepcopy(self.store.data)
            data["custom"].append(row)
            cfg = self._config(data)
            note = self._try(row["id"], cfg, {}) if spec["link"] else UNUSED[kind]
            self._apply(data, cfg)
            self.db.set_source_status(row["id"], "ok", note)
            return {"connector": self.get(row["id"]), "note": note, "address": address}

    @staticmethod
    def _address(kind: str) -> tuple[str, str]:
        """A new private address, shown once, and the hash that's kept."""
        key = secrets.token_urlsafe(24)
        return ADDRESSES[kind] + key, _hash(key)

    def new_address(self, cid: str) -> str:
        with self.lock:
            if cid in BUILTIN or self._custom(cid).type not in ADDRESSES:
                raise ConnectorError("This one has no address.")
            address, key_hash = self._address(self._custom(cid).type)
            data = copy.deepcopy(self.store.data)
            next(c for c in data["custom"] if c["id"] == cid)["key_hash"] = key_hash
            self._apply(data, self._config(data))
            return address

    def remove(self, cid: str) -> None:
        with self.lock:
            self._custom(cid)  # only added ones can be removed
            data = copy.deepcopy(self.store.data)
            data["custom"] = [c for c in data["custom"] if c["id"] != cid]
            self._apply(data, self._config(data))
            self.db.forget_source(cid)

    def discord(self) -> dict | None:
        """Where the auction house report goes, if it's on."""
        if not self.cfg.wow.enabled:
            return None
        return {"on": discord.wanted(self.cfg.wow.deliver), "saved": bool(self.store.data["tokens"].get(discord.NAME))}

    def set_discord(self, url: str) -> dict | None:
        """Send reports to this webhook's channel, or with "" go back to what config.yaml says."""
        url = url.strip()
        with self.lock:
            data = copy.deepcopy(self.store.data)
            if url:
                try:
                    discord.check(url)
                except ValueError as e:
                    raise ConnectorError(str(e)) from None
                data["tokens"][discord.NAME] = url
            else:
                data["tokens"].pop(discord.NAME, None)
            self.store.save(data)
            return self.discord()

    def _apply(self, data: dict, cfg: Config) -> None:
        self.store.save(data)
        self.assistant.use(cfg)

    # ---- private addresses -------------------------------------------------

    def behind(self, key: str, kind: str = "inbox") -> CustomConnector | None:
        """The connector behind this address, if there is one and it's on."""
        h = _hash(key)
        return next((c for c in self.cfg.custom if c.type == kind and c.enabled
                     and secrets.compare_digest(c.key_hash, h)), None)

    def spoken(self, key: str, kind: str, said: str) -> str | None:
        """Siri's question or reminder; None if the address isn't one of ours."""
        c = self.behind(key, "siri")
        if c is None:
            return None
        answer = self.assistant.spoken(kind, said)
        self.db.set_source_status(c.id, "ok", "Last reminder" if kind == "remind" else "Last question")
        return answer

    def receive(self, key: str, note: dict) -> None:
        """File one item sent to a private address."""
        c = self.behind(key)
        if c is None:  # removed a moment ago
            return
        self.db.set_source_status(c.id, "ok", "Item received")
        self.assistant.receive(Item(
            source=c.id, external_id=note["id"] or secrets.token_hex(8), kind="note", title=note["title"],
            body=note["message"], url=web_url(note["url"]), ts=utcnow().isoformat(),
            meta={"label": c.name, "level": note["priority"]},
        ))
