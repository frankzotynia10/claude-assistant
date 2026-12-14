"""Incomplete Asana tasks assigned to you."""
from __future__ import annotations

import os

import httpx

from .base import FetchContext, FetchResult, Item, SourceNotConfigured, parse_when

API = "https://app.asana.com/api/1.0"


class AsanaSource:
    name = "asana"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        token = os.environ.get("ASANA_TOKEN")
        if not token:
            raise SourceNotConfigured("ASANA_TOKEN is not set.")
        items = []
        with httpx.Client(base_url=API, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            ws = ctx.cfg.sources.asana.workspace_gid
            if not ws:
                me = c.get("/users/me", params={"opt_fields": "workspaces"})
                me.raise_for_status()
                ws = me.json()["data"]["workspaces"][0]["gid"]
            params = {
                "assignee": "me", "workspace": ws, "completed_since": "now", "limit": 100,
                "opt_fields": "name,due_on,due_at,permalink_url,notes,projects.name",
            }
            for _ in range(5):
                r = c.get("/tasks", params=params)
                r.raise_for_status()
                data = r.json()
                for t in data["data"]:
                    due = t.get("due_on")
                    if t.get("due_at"):
                        due = parse_when(t["due_at"], ctx.tz).astimezone(ctx.tz).date().isoformat()
                    items.append(Item(
                        source=self.name, external_id=t["gid"], kind="task",
                        title=t["name"] or "(untitled task)",
                        body=(t.get("notes") or "")[:300],
                        url=t.get("permalink_url", ""),
                        ts=t.get("due_at") or "",
                        meta={"due_on": due, "projects": [p["name"] for p in t.get("projects", [])]},
                    ))
                nxt = data.get("next_page")
                if not nxt:
                    break
                params["offset"] = nxt["offset"]
        return FetchResult(items, {"task"})
