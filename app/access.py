"""Cloudflare Access check at the origin.

Cloudflare Access only guards traffic that goes through Cloudflare. Anyone who connects to the home
IP directly with the right Host header reaches the reverse proxy without passing Access. So when
Access is configured, every request that came through a reverse proxy (it carries X-Forwarded-For)
must also carry a valid Access JWT signed for this application. Direct LAN requests to the
container port (no proxy headers) are left to the API token alone.
"""
from __future__ import annotations

import logging

import jwt
from jwt import PyJWKClient

from .config import AccessConfig

log = logging.getLogger(__name__)
_clients: dict[str, PyJWKClient] = {}


def _jwks(team_domain: str) -> PyJWKClient:
    if team_domain not in _clients:
        _clients[team_domain] = PyJWKClient(
            f"https://{team_domain}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10
        )
    return _clients[team_domain]


def enabled(cfg: AccessConfig) -> bool:
    return bool(cfg.team_domain and cfg.aud)


def token_from(headers, cookies) -> str:
    return headers.get("cf-access-jwt-assertion") or cookies.get("CF_Authorization") or ""


def verify(cfg: AccessConfig, token: str, jwks: PyJWKClient | None = None) -> bool:
    if not token:
        return False
    try:
        key = (jwks or _jwks(cfg.team_domain)).get_signing_key_from_jwt(token).key
        jwt.decode(
            token, key, algorithms=["RS256"], audience=cfg.aud,
            issuer=f"https://{cfg.team_domain}", options={"require": ["exp", "aud", "iss"]},
        )
        return True
    except Exception as e:
        log.info("rejected Access token: %s", e)
        return False


def needs_check(headers) -> bool:
    """True for requests that came through a reverse proxy."""
    return bool(headers.get("x-forwarded-for") or headers.get("x-real-ip") or headers.get("cf-ray"))
