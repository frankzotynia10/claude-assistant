"""Asana comments that @mention you, from the last week. Assigned tasks are left to Asana itself."""
from __future__ import annotations

import html
import os
import re
from datetime import timedelta

import httpx

from .base import FetchContext, FetchResult, Item, SourceNotConfigured

API = "https://app.asana.com/api/1.0"
LOOKBACK_DAYS = 7
_TAGS = re.compile(r"<[^>]+>")


def mentions(html_text: str, user_gid: str) -> bool:
    return f'data-asana-gid="{user_gid}"' in (html_text or "")


def plain(html_text: str) -> str:
    return " ".join(html.unescape(_TAGS.sub("", html_text or "")).split())


class AsanaSource:
    name = "asana"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        token = os.environ.get("ASANA_TOKEN")
        if not token:
            raise SourceNotConfigured("ASANA_TOKEN is not set.")
        since = (ctx.now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        items = []
        with httpx.Client(base_url=API, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            me = c.get("/users/me", params={"opt_fields": "gid,workspaces"})
            me.raise_for_status()
            me = me.json()["data"]
            ws = ctx.cfg.sources.asana.workspace_gid or me["workspaces"][0]["gid"]
            # Being @mentioned makes you a follower, so followed tasks touched this week cover it.
            r = c.get(f"/workspaces/{ws}/tasks/search", params={
                "followers.any": "me", "modified_at.after": since, "limit": 100,
                "opt_fields": "name,permalink_url,projects.name",
            })
            r.raise_for_status()
            for t in r.json()["data"]:
                s = c.get(f"/tasks/{t['gid']}/stories", params={
                    "opt_fields": "type,created_at,created_by.gid,created_by.name,html_text",
                })
                s.raise_for_status()
                for st in s.json()["data"]:
                    author = st.get("created_by") or {}
                    if (st.get("type") != "comment" or st.get("created_at", "") < since
                            or author.get("gid") == me["gid"] or not mentions(st.get("html_text"), me["gid"])):
                        continue
                    who = author.get("name") or "Someone"
                    items.append(Item(
                        source=self.name, external_id=st["gid"], kind="mention",
                        title=f"{who} mentioned you: {t['name'] or '(untitled task)'}",
                        body=plain(st.get("html_text"))[:300],
                        url=t.get("permalink_url", ""),
                        ts=st["created_at"],
                        meta={"from": who, "projects": [p["name"] for p in t.get("projects", [])]},
                    ))
        # "task" stays authoritative so the assigned tasks shown before are cleared out.
        return FetchResult(items, {"task", "mention"})
