import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("API_TOKEN", "t0ken")
    import importlib
    import sys
    from app import config, push
    importlib.reload(config)  # pick up DATA_DIR before the app module is (re)loaded
    monkeypatch.setattr(push, "KEY_PATH", tmp_path / "vapid.pem")
    monkeypatch.setattr(push, "_vapid", None)
    if "app.main" in sys.modules:
        m = importlib.reload(sys.modules["app.main"])
    else:
        m = importlib.import_module("app.main")
    sent = []
    monkeypatch.setattr(m.notify, "send", lambda cfg, db, title, msg, **kw: sent.append((title, msg, kw["click"])) or True)
    with TestClient(m.app) as c:
        c.sent = sent
        yield c


H = {"Authorization": "Bearer t0ken"}


def test_report_roundtrip_and_push(client):
    r = client.post("/api/reports", json={"title": "Weekly job search", "source": "Routine",
                                          "content": "## Top matches\n- **Staff SE** at n8n"}, headers=H)
    assert r.status_code == 200
    rid = r.json()["id"]
    assert client.sent == [("Weekly job search", "Top matches", f"/?tab=brief&report={rid}")]
    rows = client.get("/api/reports", headers=H).json()
    assert rows[0]["title"] == "Weekly job search" and rows[0]["source"] == "Routine"


def test_report_needs_token_and_limits(client):
    assert client.post("/api/reports", json={"title": "x", "content": "y"}).status_code == 401
    assert client.post("/api/reports", json={"title": "", "content": "y"}, headers=H).status_code == 422
    assert client.post("/api/reports", json={"title": "x", "content": "y" * 30001}, headers=H).status_code == 422
