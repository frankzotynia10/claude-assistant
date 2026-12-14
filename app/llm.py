"""Calls Claude through the Claude Code CLI on your subscription, kept as cheap as possible.

Every call: no tools, no MCP servers, no settings or CLAUDE.md, a short custom system prompt
(replacing Claude Code's large default one), one turn, and a daily cap on how many calls run.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from . import config as _config
from .config import Config
from .db import DB

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


class LimitReached(LLMError):
    pass


class Claude:
    def __init__(self, db: DB, cfg: Config):
        self.db, self.cfg = db, cfg
        self.workdir = _config.DATA_DIR / "llm-workdir"  # empty, so nothing project-specific is loaded
        self.workdir.mkdir(parents=True, exist_ok=True)

    def calls_today(self) -> int:
        tz = ZoneInfo(self.cfg.timezone)
        start = datetime.combine(datetime.now(tz).date(), dtime(0), tz)
        return self.db.llm_calls_since(start.astimezone(ZoneInfo("UTC")).isoformat())

    def remaining_today(self) -> int:
        return max(0, self.cfg.llm.daily_call_limit - self.calls_today())

    def run(self, prompt: str, *, model: str, system: str, purpose: str) -> str:
        if self.remaining_today() <= 0:
            raise LimitReached(f"Daily limit of {self.cfg.llm.daily_call_limit} Claude calls reached.")
        exe = shutil.which(os.environ.get("CLAUDE_BIN", "claude"))
        if not exe:
            raise LLMError("The claude CLI is not installed or not on PATH.")
        cmd = [
            exe, "-p",
            "--model", model,
            "--output-format", "json",
            "--tools", "",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
            "--system-prompt", system,
        ]
        started = time.monotonic()
        rec = {"purpose": purpose, "model": model}
        try:
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                timeout=self.cfg.llm.timeout_seconds, cwd=self.workdir,
            )
        except subprocess.TimeoutExpired:
            self.db.record_llm_call(**rec, ok=False, error="timeout")
            raise LLMError("Claude timed out.")
        ms = int((time.monotonic() - started) * 1000)
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            err = (proc.stderr or proc.stdout or "no output").strip()[:500]
            self.db.record_llm_call(**rec, ok=False, duration_ms=ms, error=err)
            raise LLMError(f"Claude CLI failed: {err}")
        usage = data.get("usage") or {}
        ok = not data.get("is_error")
        self.db.record_llm_call(
            **rec, ok=ok, duration_ms=ms,
            # On a subscription this is what the call would have cost on the API, not a charge.
            cost_usd=float(data.get("total_cost_usd") or 0),
            input_tokens=int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            error=None if ok else str(data.get("result"))[:500],
        )
        if not ok:
            raise LLMError(f"Claude returned an error: {data.get('result')}")
        return str(data.get("result") or "")


def extract_json(text: str):
    """Pull the first JSON array or object out of a model reply (tolerates ``` fences)."""
    for open_c, close_c in (("[", "]"), ("{", "}")):
        a, b = text.find(open_c), text.rfind(close_c)
        if a != -1 and b > a:
            try:
                return json.loads(text[a : b + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"No JSON in reply: {text[:200]}")
