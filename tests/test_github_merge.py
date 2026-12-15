import httpx
import pytest

from app.sources import github

META = {"repo": "me/app", "number": 70}


def fake(pr=None, runs=None, merge_status=200, repo=None):
    pr = {"state": "open", "draft": False, "mergeable": True, "head": {"sha": "abc"}, **(pr or {})}
    seen = {}

    def handler(req: httpx.Request):
        path = req.url.path
        if path.endswith("/pulls/70/merge"):
            seen["merge"] = req.read().decode()
            return httpx.Response(merge_status, json={"sha": "def", "message": "nope"})
        if path.endswith("/pulls/70"):
            return httpx.Response(200, json=pr)
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": runs if runs is not None else [{"status": "completed", "conclusion": "success", "name": "ci", "id": 1}]})
        if path.endswith("/status"):
            return httpx.Response(200, json={"state": "success", "total_count": 0, "statuses": []})
        if path == "/repos/me/app":
            return httpx.Response(200, json=repo or {"allow_squash_merge": True})
        return httpx.Response(404)

    client = httpx.Client(base_url=github.API, transport=httpx.MockTransport(handler))
    return client, seen


def run(monkeypatch, **kw):
    client, seen = fake(**kw)
    monkeypatch.setattr(github, "_client", lambda: client)
    return seen


def test_merges_with_squash_and_pins_the_sha(monkeypatch):
    seen = run(monkeypatch)
    assert github.merge_pr(META) == {"merged": True, "method": "squash", "sha": "def"}
    assert '"sha":"abc"' in seen["merge"].replace(" ", "") and "squash" in seen["merge"]


def test_falls_back_to_merge_commit(monkeypatch):
    seen = run(monkeypatch, repo={"allow_squash_merge": False, "allow_merge_commit": True})
    assert github.merge_pr(META)["method"] == "merge"


@pytest.mark.parametrize("kw, words", [
    ({"pr": {"draft": True}}, "draft"),
    ({"pr": {"state": "closed"}}, "already closed"),
    ({"pr": {"mergeable": False}}, "conflicts"),
    ({"runs": [{"status": "in_progress", "conclusion": None, "name": "ci", "id": 1}]}, "still running"),
    ({"runs": [{"status": "completed", "conclusion": "failure", "name": "tests", "id": 1}]}, "CI is failing: tests"),
    ({"merge_status": 403}, "isn't allowed to merge"),
    ({"merge_status": 405}, "GitHub refused"),
])
def test_refuses_when_not_ready(monkeypatch, kw, words):
    seen = run(monkeypatch, **kw)
    with pytest.raises(github.MergeError, match=words):
        github.merge_pr(META)
    if "merge_status" not in kw:
        assert "merge" not in seen  # never even tried
