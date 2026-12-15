"""Open pull requests that involve you, with their CI state; and the material for fix suggestions."""
from __future__ import annotations

import re

import httpx

from ..settings import secret
from .base import FetchContext, FetchResult, Item, SourceNotConfigured

API = "https://api.github.com"
FAILED = {"failure", "timed_out", "startup_failure"}
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", re.M)


def _client() -> httpx.Client:
    token = secret("GITHUB_TOKEN")
    if not token:
        raise SourceNotConfigured("No GitHub token yet. Add one on the Connectors page.")
    return httpx.Client(
        base_url=API, timeout=30,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


def _json(r: httpx.Response):
    r.raise_for_status()
    return r.json()


class GitHubSource:
    name = "github"

    def fetch(self, ctx: FetchContext) -> FetchResult:
        repos = set(ctx.cfg.sources.github.repos)
        with _client() as gh:
            login = _json(gh.get("/user"))["login"]
            found: dict[str, dict] = {}
            for query, flag in (
                (f"is:pr is:open archived:false author:{login}", "mine"),
                (f"is:pr is:open archived:false review-requested:{login}", "review_requested"),
                (f"is:pr is:open archived:false user:{login}", "on_my_repo"),
            ):
                for it in _json(gh.get("/search/issues", params={"q": query, "per_page": 50}))["items"]:
                    repo = it["repository_url"].split("/repos/", 1)[1]
                    if repos and repo not in repos:
                        continue
                    e = found.setdefault(f"{repo}#{it['number']}", {"repo": repo, "n": it["number"], "flags": set()})
                    e["flags"].add(flag)

            items = []
            for key, e in found.items():
                pr = _json(gh.get(f"/repos/{e['repo']}/pulls/{e['n']}"))
                checks, failing = self._checks(gh, e["repo"], pr["head"]["sha"])
                items.append(Item(
                    source=self.name, external_id=key, kind="pr",
                    title=f"{key}: {pr['title']}",
                    body=(pr.get("body") or "")[:300],
                    url=pr["html_url"],
                    ts=pr["created_at"],
                    meta={
                        "repo": e["repo"], "number": e["n"],
                        "author": pr["user"]["login"],
                        "draft": pr.get("draft", False),
                        "head_sha": pr["head"]["sha"],
                        "checks": checks,
                        "failing": failing,  # [[job_id, name], ...]
                        "review_requested": "review_requested" in e["flags"],
                    },
                ))
        return FetchResult(items, {"pr"})

    @staticmethod
    def _checks(gh: httpx.Client, repo: str, sha: str) -> tuple[str, list]:
        runs = _json(gh.get(f"/repos/{repo}/commits/{sha}/check-runs", params={"per_page": 100}))["check_runs"]
        status = _json(gh.get(f"/repos/{repo}/commits/{sha}/status"))
        failing = [[r["id"], r["name"]] for r in runs if r.get("conclusion") in FAILED]
        failing += [[None, s["context"]] for s in status.get("statuses", []) if s["state"] in ("failure", "error")]
        if failing:
            return "failing", failing
        if any(r["status"] != "completed" for r in runs) or (status.get("total_count") and status["state"] == "pending"):
            return "pending", []
        return ("passing" if runs or status.get("total_count") else "none"), []


def fix_context(meta: dict, max_diff: int = 40_000, log_lines: int = 150) -> str:
    """Collect the PR diff and the tail of each failing GitHub Actions job's log."""
    repo, n = meta["repo"], meta["number"]
    parts = []
    with _client() as gh:
        r = gh.get(f"/repos/{repo}/pulls/{n}", headers={"Accept": "application/vnd.github.diff"})
        r.raise_for_status()
        diff = r.text
        if len(diff) > max_diff:
            diff = diff[:max_diff] + "\n[diff truncated]"
        for job_id, name in meta.get("failing", [])[:3]:
            if job_id is None:
                parts.append(f"### Failing status check: {name}\n(no log available)")
                continue
            # Redirects to log storage; httpx drops the GitHub token on the cross-site hop.
            lr = gh.get(f"/repos/{repo}/actions/jobs/{job_id}/logs", follow_redirects=True)
            if lr.status_code != 200:
                parts.append(f"### Failing check: {name}\n(log unavailable: HTTP {lr.status_code})")
                continue
            text = LOG_TIMESTAMP.sub("", ANSI.sub("", lr.text))
            tail = "\n".join(text.splitlines()[-log_lines:])
            parts.append(f"### Failing check: {name} (last {log_lines} log lines)\n{tail}")
    return "\n\n".join(parts) + f"\n\n### PR diff\n{diff}"


class MergeError(Exception):
    """The pull request can't be merged right now; the message says why."""


def merge_pr(meta: dict) -> dict:
    """Merge an open pull request, but only if it is ready: not a draft, CI not failing or
    pending, and GitHub reports it mergeable. Uses the repo's preferred method (squash first)."""
    import time

    repo, n = meta["repo"], meta["number"]
    with _client() as gh:
        pr = _json(gh.get(f"/repos/{repo}/pulls/{n}"))
        if pr["state"] != "open":
            raise MergeError("This pull request is already closed or merged.")
        if pr.get("draft"):
            raise MergeError("This pull request is still a draft.")
        for _ in range(3):  # GitHub computes mergeability in the background
            if pr.get("mergeable") is not None:
                break
            time.sleep(2)
            pr = _json(gh.get(f"/repos/{repo}/pulls/{n}"))
        if pr.get("mergeable") is False:
            raise MergeError("GitHub says it has conflicts. Dependabot usually rebases it within minutes.")
        if pr.get("mergeable") is None:
            raise MergeError("GitHub hasn't finished checking it can merge. Try again in a minute.")
        checks, failing = GitHubSource._checks(gh, repo, pr["head"]["sha"])
        if checks == "failing":
            raise MergeError("CI is failing: " + ", ".join(name for _, name in failing[:3]))
        if checks == "pending":
            raise MergeError("CI is still running. Try again when it finishes.")
        r = _json(gh.get(f"/repos/{repo}"))
        method = ("squash" if r.get("allow_squash_merge", True)
                  else "merge" if r.get("allow_merge_commit", True) else "rebase")
        resp = gh.put(f"/repos/{repo}/pulls/{n}/merge",
                      json={"sha": pr["head"]["sha"], "merge_method": method})
        if resp.status_code == 403:
            raise MergeError("The GitHub token isn't allowed to merge here. It needs "
                             "Pull requests and Contents: Read and write on this repo.")
        if resp.status_code in (405, 409, 422):
            raise MergeError("GitHub refused: " + str(resp.json().get("message", resp.text))[:200])
        resp.raise_for_status()
        return {"merged": True, "method": method, "sha": resp.json().get("sha", "")}
