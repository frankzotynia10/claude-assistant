"""What the Connectors page changes: overrides on top of config.yaml, tokens, and added connectors.

Everything is in one file, DATA_DIR/connectors.json, readable only by the app's user because it
holds tokens and private links. config.yaml and .env are never written to; a value saved here wins.
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import Config, CustomConnector, SourcesConfig

log = logging.getLogger(__name__)

_tokens: dict[str, str] = {}  # saved on the page
_trying: ContextVar[dict[str, str]] = ContextVar("trying", default={})  # being tested, not saved yet


def secret(name: str) -> str:
    """A token: the one being tested, else the one saved on the page, else the one in .env."""
    trial = _trying.get()
    if name in trial:
        return trial[name]
    return _tokens.get(name) or os.environ.get(name, "")


def on_page(name: str) -> bool:
    """Was this one saved in the app?"""
    return bool(_tokens.get(name))


@contextmanager
def trying(tokens: dict[str, str]):
    mark = _trying.set(tokens)
    try:
        yield
    finally:
        _trying.reset(mark)


class Store:
    def __init__(self, path: Path, base: Config):
        self.path, self.base = path, base.model_copy(deep=True)
        self.data: dict[str, Any] = {"sources": {}, "tokens": {}, "custom": []}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.data = {"sources": dict(raw.get("sources", {})), "tokens": dict(raw.get("tokens", {})),
                             "custom": list(raw.get("custom", []))}
            except (ValueError, TypeError, AttributeError) as e:
                # Keep the file for a look, and start from config.yaml rather than not at all.
                bad = path.with_suffix(".bad")
                os.replace(path, bad)
                log.error("%s can't be read (%s). Moved to %s; using config.yaml.",
                          path.name, type(e).__name__, bad.name)
        self._publish()

    def _publish(self) -> None:
        _tokens.clear()
        _tokens.update(self.data["tokens"])

    def config(self, data: dict[str, Any] | None = None, strict: bool = False) -> Config:
        """config.yaml with `data` (default: what's saved) on top."""
        data = data or self.data
        out = self.base.model_copy(deep=True)
        for name, changes in data["sources"].items():
            if name not in SourcesConfig.model_fields:
                continue
            current = getattr(out.sources, name)
            try:
                setattr(out.sources, name, type(current).model_validate({**current.model_dump(), **changes}))
            except (ValidationError, TypeError):
                if strict:
                    raise
                log.error("saved settings for %s no longer fit; using config.yaml for it", name)
        out.custom = []
        for c in data["custom"]:
            try:
                out.custom.append(CustomConnector.model_validate(c))
            except ValidationError:
                if strict:
                    raise
                log.error("skipping a saved connector that no longer fits")
        return out

    def save(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.path)
        self.data = data
        self._publish()
