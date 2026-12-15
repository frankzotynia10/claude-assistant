"""HTTP API (for the web page now and the iOS app later) plus the background schedule."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import AliasChoices, BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from . import access, memory, notify, push, wow
from .assistant import ALERTS, Assistant
from .config import DATA_DIR, load_config
from .connectors import ConnectorError, Connectors
from .db import DB, utcnow
from .llm import LimitReached, LLMError
from .settings import Store
from .sources.base import Item
from .sources.custom import web_url
from .sources.relay import RelayBody

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines carry URLs with secrets (Discord webhook)
logging.getLogger("apscheduler").setLevel(logging.WARNING)  # the reminder check runs every 30 seconds
log = logging.getLogger("assistant")


def _hide_private_address(record: logging.LogRecord) -> bool:
    """The key in /api/in/<key> and /api/siri/<key> is a secret, so keep it out of the request log."""
    if isinstance(record.args, tuple):
        record.args = tuple(re.sub(r"/api/(in|siri)/[^\s?]+", r"/api/\1/***", a) if isinstance(a, str) else a
                            for a in record.args)
    return True


logging.getLogger("uvicorn.access").addFilter(_hide_private_address)

WEB = Path(__file__).parent / "web"
# A home-screen app keeps its page for days, so each answer names the current version and an older page
# reloads itself.
_page = (WEB / "index.html").read_text(encoding="utf-8")
VERSION = hashlib.sha1(_page.encode()).hexdigest()[:12]
PAGE = _page.replace("__VERSION__", VERSION)
PRIORITY_ORDER = {"ignore": 0, "low": 1, "normal": 2, "high": 3}

DATA_DIR.mkdir(parents=True, exist_ok=True)
store = Store(DATA_DIR / "connectors.json", load_config())
cfg = store.config()  # config.yaml plus what was changed on the Connectors page
db = DB(DATA_DIR / "assistant.db")
assistant = Assistant(cfg, db)
connectors = Connectors(cfg, db, assistant, store)


@asynccontextmanager
async def lifespan(_: FastAPI):
    push.vapid()  # create the push signing key on first start
    sched = None
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        sched = BackgroundScheduler(timezone=cfg.timezone)
        sched.add_job(assistant.poll, "interval", minutes=cfg.poll_minutes, id="poll",
                      next_run_time=utcnow() + timedelta(seconds=5), max_instances=1, coalesce=True)
        sched.add_job(memory.fire_due, "interval", seconds=30, args=[db, cfg], id="reminders",
                      max_instances=1, coalesce=True)
        if cfg.brief_enabled:  # off by default: the Inbox already shows the same things
            hh, mm = (int(x) for x in cfg.brief_time.split(":"))
            sched.add_job(assistant.make_brief, CronTrigger(hour=hh, minute=mm, timezone=cfg.timezone),
                          id="brief", max_instances=1, coalesce=True)
        if cfg.wow.enabled:
            for t in cfg.wow.report_times:
                h, mi = (int(x) for x in t.split(":"))
                sched.add_job(wow.run_report, CronTrigger(hour=h, minute=mi, timezone=cfg.timezone),
                              args=[cfg, db], id=f"wow-{t}", max_instances=1, coalesce=True,
                              misfire_grace_time=1800)
        sched.start()
        log.info("polling every %s min; brief %s", cfg.poll_minutes, cfg.brief_time if cfg.brief_enabled else "off")
    yield
    if sched:
        sched.shutdown(wait=False)


# No public API docs: the service may sit on the internet behind a reverse proxy.
app = FastAPI(title="Claude Assistant", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _from_siri(request: Request) -> bool:
    """A shortcut can't sign in to Cloudflare Access. Its secret key lets it in, to its own address only."""
    path = request.url.path
    return path.startswith("/api/siri/") and connectors.behind(path.removeprefix("/api/siri/"), "siri") is not None


@app.middleware("http")
async def cloudflare_access(request: Request, call_next):
    ca = cfg.cloudflare_access
    if access.enabled(ca) and access.needs_check(request.headers) and not _from_siri(request):
        token = access.token_from(request.headers, request.cookies)
        if not await run_in_threadpool(access.verify, ca, token):
            return JSONResponse({"detail": "Sign in through Cloudflare Access."}, status_code=403)
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["X-App-Version"] = VERSION
    return response


def auth(authorization: str = Header(default="")) -> None:
    expected = os.environ.get("API_TOKEN", "")
    if not expected:
        raise HTTPException(500, "API_TOKEN is not set on the server.")
    if not secrets.compare_digest(authorization.encode(), f"Bearer {expected}".encode()):
        raise HTTPException(401, "Bad or missing token.")


def _llm_http_error(e: LLMError) -> HTTPException:
    return HTTPException(429 if isinstance(e, LimitReached) else 502, str(e))


NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/")
def index():
    return HTMLResponse(PAGE, headers=NO_CACHE)


@app.get("/sw.js")
def service_worker():
    return FileResponse(WEB / "sw.js", media_type="text/javascript", headers=NO_CACHE)


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(WEB / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/icons/{name}")
def icon(name: str):
    if name not in ("icon-192.png", "icon-512.png", "apple-touch-icon.png"):
        raise HTTPException(404)
    return FileResponse(WEB / "icons" / name, media_type="image/png")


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


@app.post("/api/items/{item_id}/not-important", dependencies=[Depends(auth)])
def not_important(item_id: int):
    """Hide an item. Mail and Teams chats also teach the sorter; anything else stays hidden by title."""
    item = db.get_item(item_id)
    if not item:
        raise HTTPException(404, "No such item.")
    if item["kind"] == "reminder":
        raise HTTPException(400, "Tick a reminder instead.")
    memory.mark_not_important(db, item)
    return {"ok": True}


@app.get("/api/reminders", dependencies=[Depends(auth)])
def list_reminders():
    """The Reminders list: gone off, still to come, and ones with no time."""
    return memory.open_reminders(db, cfg, utcnow())


@app.post("/api/reminders/{reminder_id}/done", dependencies=[Depends(auth)])
def finish_reminder(reminder_id: int):
    if not memory.finish_reminder(db, cfg, reminder_id, utcnow()):
        raise HTTPException(404, "Already gone.")
    return {"ok": True}


@app.get("/api/memory", dependencies=[Depends(auth)])
def get_memory():
    tz, now = ZoneInfo(cfg.timezone), utcnow()
    return {
        "facts": memory.facts(db),
        "reminders": [{**r, "when": memory.due_text(r["due"], tz, r["repeat"], now) or "no time"}
                      for r in memory.reminders(db)],
        "feedback": memory.feedback(db),
        "muted": sorted(memory.muted(db)),
    }


@app.delete("/api/memory/{kind}/{row_id}", dependencies=[Depends(auth)])
def delete_memory(kind: Literal["facts", "reminders", "feedback"], row_id: int, background: BackgroundTasks):
    if not (memory.put_back(db, row_id) if kind == "feedback" else memory.delete(db, kind, row_id)):
        raise HTTPException(404, "Already gone.")
    if kind == "feedback":  # others with the same title come back too
        background.add_task(assistant.poll)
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


@app.post("/api/items/{item_id}/merge", dependencies=[Depends(auth)])
def merge(item_id: int):
    """Merge a pull request the assistant is tracking (an open PR item), then mark it done."""
    from .sources.github import MergeError, merge_pr

    item = db.get_item(item_id)
    if not item or item["kind"] != "pr" or item["source"] != "github":
        raise HTTPException(404, "No such pull request.")
    if item["status"] != "new":
        raise HTTPException(400, "This pull request is no longer open in the assistant.")
    try:
        result = merge_pr(item["meta"])
    except MergeError as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # GitHub down, token missing
        log.warning("merge of %s failed: %s", item["external_id"], e)
        raise HTTPException(502, f"Could not reach GitHub: {e}")
    db.set_status(item_id, "done")
    log.info("merged %s by %s", item["external_id"], result["method"])
    return result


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


class AskTurn(BaseModel):
    me: bool
    text: str


class AskBody(BaseModel):
    question: str
    history: list[AskTurn] = Field(default_factory=list, max_length=40)


@app.post("/api/ask", dependencies=[Depends(auth)])
def ask(body: AskBody):
    try:
        return {"answer": assistant.ask(body.question, [(m.me, m.text) for m in body.history])}
    except LLMError as e:
        raise _llm_http_error(e)


@app.post("/api/poll", dependencies=[Depends(auth)])
def poll():
    return assistant.poll()


class ReportBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=30000)
    source: str = Field(default="", max_length=60)


def _preview(content: str) -> str:
    for line in content.splitlines():
        line = line.strip().lstrip("#*-• ").replace("**", "")
        if line:
            return line[:180]
    return ""


@app.post("/api/reports", dependencies=[Depends(auth)])
def add_report(body: ReportBody):
    """Reports from scheduled jobs (weekly job search, workout check-in...), shown under Brief."""
    rid = db.add_report(body.source.strip(), body.title.strip(), body.content.strip())
    notify.send(cfg, db, body.title.strip(), _preview(body.content), priority=3,
                click=f"/?tab=brief&report={rid}", tags=["memo"], tag=f"report-{rid}")
    return {"id": rid}


@app.post("/api/relay/outlook", dependencies=[Depends(auth)])
def relay_outlook(body: RelayBody, background: BackgroundTasks):
    """Outlook mail and calendar from the hourly cloud task (see app/sources/relay.py).

    Triage can call Claude, so it runs after the response is sent.
    """
    background.add_task(_ingest, body)
    return {"accepted": {"emails": len(body.emails), "events": len(body.events)}}


def _ingest(body: RelayBody) -> None:
    try:
        log.info("Outlook relay: %s", assistant.ingest(body))
    except Exception:
        log.exception("Outlook relay failed")


class ConnectorBody(BaseModel):
    type: str = ""  # only when adding one
    name: str | None = None
    enabled: bool | None = None
    settings: dict = Field(default_factory=dict)
    link: str | None = None
    token: str | None = None
    forget_token: bool = False  # go back to the one in .env


def _connector(fn, *args):
    try:
        return fn(*args)
    except KeyError:
        raise HTTPException(404, "No such connector.")
    except ConnectorError as e:
        raise HTTPException(400, str(e))


@app.get("/api/connectors", dependencies=[Depends(auth)])
def list_connectors():
    return {"connectors": connectors.all(), "types": connectors.types(),
            "behind_access": access.enabled(cfg.cloudflare_access), "discord": connectors.discord()}


class DiscordBody(BaseModel):
    webhook: str = Field(default="", max_length=500)  # empty = forget the saved one


@app.put("/api/discord", dependencies=[Depends(auth)])
def set_discord(body: DiscordBody):
    """Choose the Discord channel for the auction house report."""
    return _connector(connectors.set_discord, body.webhook)


@app.post("/api/connectors", dependencies=[Depends(auth)])
def add_connector(body: ConnectorBody, background: BackgroundTasks):
    out = _connector(connectors.add, body.type, body.model_dump())
    background.add_task(assistant.poll)
    return out


@app.put("/api/connectors/{cid}", dependencies=[Depends(auth)])
def update_connector(cid: str, body: ConnectorBody, background: BackgroundTasks):
    row, note = _connector(connectors.update, cid, body.model_dump())
    background.add_task(assistant.poll)
    return {"connector": row, "note": note}


@app.post("/api/connectors/{cid}/test", dependencies=[Depends(auth)])
def test_connector(cid: str, body: ConnectorBody):
    """Try a connector, with unsaved changes if given. Saves nothing."""
    return {"note": _connector(connectors.test, cid, body.model_dump())}


@app.post("/api/connectors/{cid}/address", dependencies=[Depends(auth)])
def new_connector_address(cid: str):
    """A new private address; the old one stops working."""
    return {"address": _connector(connectors.new_address, cid)}


@app.delete("/api/connectors/{cid}", dependencies=[Depends(auth)])
def remove_connector(cid: str):
    _connector(connectors.remove, cid)
    return {"ok": True}


class NoteBody(BaseModel):
    title: str = Field(validation_alias=AliasChoices("title", "subject"))
    message: str = Field(default="", validation_alias=AliasChoices("message", "text", "body"))
    url: str = ""
    priority: Literal["high", "normal", "low"] = "normal"  # high also sends a push
    id: str = ""  # send the same id again to update the item

    @field_validator("title", "message", "id")
    @classmethod
    def _short(cls, v: str, info) -> str:
        v = v.strip()[:{"title": 200, "message": 2000, "id": 200}[info.field_name]]
        if info.field_name == "title" and not v:
            raise ValueError("title is empty")
        return v


class AlertBody(NoteBody):
    source: str = Field(default="Alert", min_length=1, max_length=60)  # shown on the item


@app.post("/api/alerts", dependencies=[Depends(auth)])
def add_alert(body: AlertBody, background: BackgroundTasks):
    """Something your own server noticed, for the Inbox. High priority also sends a push."""
    background.add_task(assistant.receive, Item(
        source=ALERTS, external_id=body.id or secrets.token_hex(8), kind="note", title=body.title, body=body.message,
        url=web_url(body.url), ts=utcnow().isoformat(), meta={"label": body.source, "level": body.priority}))
    return {"ok": True}


@app.post("/api/in/{key}")
def private_address(key: str, body: NoteBody, background: BackgroundTasks):
    """Other tools send items here. The key in the address is what lets them in."""
    if not connectors.behind(key):
        raise HTTPException(404, "No such address.")
    background.add_task(_receive, key, body.model_dump())
    return {"ok": True}


def _receive(key: str, note: dict) -> None:
    try:
        connectors.receive(key, note)
    except Exception:
        log.exception("could not file an item from a private address")


class SiriBody(BaseModel):
    say: str = Field(max_length=2000)


@app.post("/api/siri/{key}")
def siri(key: str, body: SiriBody):
    """Something said to Siri. Answers in plain text for it to read out (see app/voice.py)."""
    answer = connectors.hear(key, body.say)
    if answer is None:
        raise HTTPException(404, "No such address.")
    return PlainTextResponse(answer)


@app.get("/api/reports", dependencies=[Depends(auth)])
def list_reports(limit: int = 20):
    return db.reports(max(1, min(limit, 100)))


@app.post("/api/wow/report", dependencies=[Depends(auth)])
def wow_report():
    """Write an auction house report now (it also runs on its own at report_times)."""
    if not cfg.wow.enabled:
        raise HTTPException(400, "The WoW report is off (wow.enabled in config.yaml).")
    try:
        return wow.run_report(cfg, db)
    except Exception as e:  # the price site is down or changed shape
        log.warning("AH report failed: %s", e)
        raise HTTPException(502, f"Could not build the report: {e}")


@app.get("/api/push/key", dependencies=[Depends(auth)])
def push_key():
    return {"publicKey": push.public_key()}


class Subscription(BaseModel):
    endpoint: str
    keys: dict[str, str]


@app.post("/api/push/subscribe", dependencies=[Depends(auth)])
def push_subscribe(sub: Subscription, user_agent: str = Header(default="")):
    try:
        push.save_subscription(db, sub.model_dump(), user_agent)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


class Endpoint(BaseModel):
    endpoint: str


@app.post("/api/push/unsubscribe", dependencies=[Depends(auth)])
def push_unsubscribe(body: Endpoint):
    push.delete_subscription(db, body.endpoint)
    return {"ok": True}


@app.post("/api/push/test", dependencies=[Depends(auth)])
def push_test():
    sent = push.send_all(db, cfg, "Test notification", "Notifications from your assistant work.",
                         url="/?tab=status", tag="test")
    return {"sent": sent}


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
        "connector_problems": sum(c["state"] in ("error", "not_configured") for c in connectors.all()),
        "enabled_sources": [s.name for s in assistant.sources],
        "llm_calls_today": assistant.llm.calls_today(),
        "llm_daily_limit": cfg.llm.daily_call_limit,
        "llm_usage_7d": usage,
        "push_devices": db.q("SELECT COUNT(*) AS n FROM push_subscriptions")[0]["n"],
        "poll_minutes": cfg.poll_minutes,
        "brief_time": cfg.brief_time,
        "timezone": cfg.timezone,
    }
