"""Factory Acceptance Tests (FATs) due this week, across the whole Asana workspace.

One item per FAT task, showing the customer project, the day and who runs it. That is all the
owner wants from Asana; mentions and assigned tasks are left to Asana itself.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

import httpx

from ..settings import secret
from .base import FetchContext, FetchResult, Item, SourceNotConfigured

API = "https://app.asana.com/api/1.0"
CODE = re.compile(r"\s*<[^<>]*>\s*$")  # trailing project codes like "<S12345>"


def week_window(today: date) -> tuple[date, date]:
    """Monday to Sunday of this week; on Saturday and Sunday, next week."""
    start = today - timedelta(days=today.weekday())
    if today.weekday() >= 5:
        start += timedelta(days=7)
    return start, start + timedelta(days=6)


def project_name(projects: list[str], skip: list[str]) -> str:
    keep = [p for p in projects if p not in skip] or projects
    return CODE.sub("", keep[0]).strip() if keep else "(no project)"


def is_fat(name: str, patterns: list[str]) -> bool:
    n = (name or "").lower()
    return any(p.strip() and p.strip().lower() in n for p in patterns)


class AsanaSource:
    name = "asana"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        token = secret("ASANA_TOKEN")
        if not token:
            raise SourceNotConfigured("No Asana token yet. Add one on the Connectors page.")
        c = ctx.cfg.sources.asana
        start, end = week_window(ctx.now.astimezone(ctx.tz).date())
        items = []
        with httpx.Client(base_url=API, timeout=30, headers={"Authorization": f"Bearer {token}"}) as client:
            ws = c.workspace_gid
            if not ws:
                me = client.get("/users/me", params={"opt_fields": "workspaces"})
                me.raise_for_status()
                ws = me.json()["data"]["workspaces"][0]["gid"]
            r = client.get(f"/workspaces/{ws}/tasks/search", params={
                "text": c.fat_search, "completed": "false",
                "due_on.after": (start - timedelta(days=1)).isoformat(),
                "due_on.before": (end + timedelta(days=1)).isoformat(),
                "opt_fields": "name,due_on,assignee.name,projects.name,permalink_url",
                "sort_by": "due_date", "sort_ascending": "true", "limit": 100,
            })
            r.raise_for_status()
            for t in r.json()["data"]:
                due = t.get("due_on")
                if not due or not is_fat(t["name"], c.fat_titles) or not (start <= date.fromisoformat(due) <= end):
                    continue
                projects = [p["name"] for p in t.get("projects", [])]
                who = (t.get("assignee") or {}).get("name") or "Unassigned"
                items.append(Item(
                    source=self.name, external_id=t["gid"], kind="fat",
                    title=project_name(projects, c.skip_projects),
                    body=t["name"].strip(),
                    url=t.get("permalink_url", ""),
                    ts=datetime.fromisoformat(due + "T12:00:00+00:00").isoformat(),
                    meta={"due_on": due, "assignee": who, "projects": projects},
                ))
        # Mentions and tasks from earlier versions are retired along with FATs no longer due.
        return FetchResult(items, {"fat", "mention", "task"})
