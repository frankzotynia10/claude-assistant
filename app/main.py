"""HTTP API (for the web page now and the iOS app later) plus the background schedule."""
from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .assistant import Assistant
from .config import DATA_DIR, load_config
from .db import DB, utcnow
from .llm import LimitReached, LLMError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("assistant")

WEB = Path(__file__).parent / "web"
PRIORITY_ORDER = {"ignore": 0, "low": 1, "normal": 2, "high": 3}

cfg = load_config()
DATA_DIR.mkdir(parents=True, exist_ok=True)
db = DB(DATA_DIR / "assistant.db")
assistant = Assistant(cfg, db)


@asynccontextmanager
async def lifespan(_: FastAPI):
    sched = None
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        sched = BackgroundScheduler(timezone=cfg.timezone)
        sched.add_job(assistant.poll, "interval", minutes=cfg.poll_minutes, id="poll",
                      next_run_time=utcnow() + timedelta(seconds=5), max_instances=1, coalesce=True)
        hh, mm = (int(x) for x in cfg.brief_time.split(":"))
        sched.add_job(assistant.make_brief, CronTrigger(hour=hh, minute=mm, timezone=cfg.timezone),
                      id="brief", max_instances=1, coalesce=True)
        sched.start()
        log.info("polling every %s min; brief at %s %s", cfg.poll_minutes, cfg.brief_time, cfg.timezone)
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Claude Assistant", lifespan=lifespan)


def auth(authorization: str = Header(default="")) -> None:
    expected = os.environ.get("API_TOKEN", "")
    if not expected:
        raise HTTPException(500, "API_TOKEN is not set on the server.")
    if not secrets.compare_digest(authorization.encode(), f"Bearer {expected}".encode()):
        raise HTTPException(401, "Bad or missing token.")


def _llm_http_error(e: LLMError) -> HTTPException:
    return HTTPException(429 if isinstance(e, LimitReached) else 502, str(e))


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/items", dependencies=[Depends(auth)])
def items(min_priority: str = "normal", status: str = "new"):
    floor = PRIORITY_ORDER.get(min_priority, 2)
    rows = db.q("SELECT * FROM items WHERE status=? AND priority IS NOT NULL", (status,))
    rows = [r for r in rows if PRIORITY_ORDER.get(r["priority"], 0) >= floor]
    rows.sort(key=lambda r: (-PRIORITY_ORDER[r["priority"]], r["kind"] != "event", r["ts"]))
    return rows


class StatusBody(BaseModel):
    status: str


@app.post("/api/items/{item_id}/status", dependencies=[Depends(auth)])
def set_status(item_id: int, body: StatusBody):
    if body.status not in ("new", "done", "dismissed"):
        raise HTTPException(400, "status must be new, done or dismissed")
    if not db.get_item(item_id):
        raise HTTPException(404, "No such item.")
    db.set_status(item_id, body.status)
    return {"ok": True}


@app.post("/api/items/{item_id}/suggest-fix", dependencies=[Depends(auth)])
def suggest_fix(item_id: int):
    item = db.get_item(item_id)
    if not item:
        raise HTTPException(404, "No such item.")
    try:
        return assistant.suggest_fix(item)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LLMError as e:
        raise _llm_http_error(e)


@app.get("/api/items/{item_id}/suggestions", dependencies=[Depends(auth)])
def suggestions(item_id: int):
    return db.q("SELECT * FROM suggestions WHERE item_id=? ORDER BY ts DESC", (item_id,))


@app.get("/api/brief/latest", dependencies=[Depends(auth)])
def latest_brief():
    rows = db.q("SELECT * FROM briefs ORDER BY ts DESC LIMIT 1")
    return rows[0] if rows else None


@app.post("/api/brief/run", dependencies=[Depends(auth)])
def run_brief():
    return assistant.make_brief(push=False)


class AskBody(BaseModel):
    question: str


@app.post("/api/ask", dependencies=[Depends(auth)])
def ask(body: AskBody):
    try:
        return {"answer": assistant.ask(body.question)}
    except LLMError as e:
        raise _llm_http_error(e)


@app.post("/api/poll", dependencies=[Depends(auth)])
def poll():
    return assistant.poll()


@app.get("/api/status", dependencies=[Depends(auth)])
def status():
    week_ago = (utcnow() - timedelta(days=7)).isoformat()
    usage = db.q(
        "SELECT purpose, model, COUNT(*) AS calls, SUM(ok) AS ok, SUM(input_tokens) AS input_tokens,"
        " SUM(output_tokens) AS output_tokens, ROUND(SUM(cost_usd), 4) AS api_equivalent_usd"
        " FROM llm_calls WHERE ts >= ? GROUP BY purpose, model ORDER BY calls DESC",
        (week_ago,),
    )
    return {
        "sources": db.q("SELECT * FROM source_status ORDER BY source"),
        "enabled_sources": [s.name for s in assistant.sources],
        "llm_calls_today": assistant.llm.calls_today(),
        "llm_daily_limit": cfg.llm.daily_call_limit,
        "llm_usage_7d": usage,
        "poll_minutes": cfg.poll_minutes,
        "brief_time": cfg.brief_time,
        "timezone": cfg.timezone,
    }
