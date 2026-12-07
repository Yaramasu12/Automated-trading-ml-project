"""Bearer-token authentication for the FastAPI control plane.

Public read-only endpoints (`/health`, `/state`, `/api/v1/health`) bypass auth.
Every endpoint that toggles the kill switch, changes execution mode, places paper
or shadow orders, enqueues intents, updates exit marks, arms live trading,
approves manual orders, fetches account snapshots, or otherwise mutates control
plane state requires a `Bearer <token>` header that matches `API_AUTH_TOKEN`.

WebSocket connections require the same token via `?token=...` on the URL or via
the first JSON message `{"action": "auth", "token": "..."}` before any
mutating command is accepted. Mutating commands sent before authentication are
rejected with `{"error": "unauthenticated"}`.

If `API_AUTH_REQUIRED=false` is set explicitly *and* `API_AUTH_TOKEN` is empty,
auth is bypassed (development only). Any other configuration enforces auth and
will return 503 if no token is configured to fail closed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from trading_platform.config import Settings, load_settings

try:
    from fastapi import HTTPException, Request, status
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("Install API dependencies with: pip install -r requirements.txt") from exc


_settings_cache: Settings | None = None


def _settings() -> Settings:
    global _settings_cache
    if _settings_cache is None:
        _settings_cache = load_settings()
    return _settings_cache


def set_settings_for_tests(settings: Settings | None) -> None:
    """Override the cached settings (test helper)."""
    global _settings_cache
    _settings_cache = settings


def _auth_disabled(settings: Settings) -> bool:
    return (not settings.api_auth_required) and not settings.api_auth_token


def verify_token(token: str | None) -> bool:
    """Constant-time check; returns True only when token matches configured value."""
    settings = _settings()
    if _auth_disabled(settings):
        return True
    if not settings.api_auth_token:
        return False
    if not token:
        return False
    return hmac.compare_digest(token, settings.api_auth_token)


# --- Browser session login (signed, stateless cookie) -----------------------
# The browser never holds the raw control-plane token. Instead it exchanges a
# password once (see /auth/login) for an HMAC-signed cookie carrying only an
# expiry. The signing key is derived from the control-plane secret, so the
# cookie needs no server-side store (survives API restarts) and rotating
# API_AUTH_TOKEN automatically invalidates every outstanding session.


def _bearer_from_header(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1].strip()


def login_secret(settings: Settings) -> str:
    """The password accepted by /auth/login. Explicit DASHBOARD_PASSWORD when
    set, else the API token itself (so login works before a password is set)."""
    return settings.dashboard_password or settings.api_auth_token


def check_login_password(password: str | None, settings: Settings | None = None) -> bool:
    settings = settings or _settings()
    expected = login_secret(settings)
    if not expected or not password:
        return False
    return hmac.compare_digest(password, expected)


def _session_signing_key(settings: Settings) -> bytes:
    base = settings.api_auth_token or settings.dashboard_password or ""
    return hashlib.sha256(b"trading-session-v1:" + base.encode("utf-8")).digest()


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_session(settings: Settings | None = None, ttl_seconds: int | None = None) -> str:
    """Create a signed session value: ``<base64url(payload)>.<base64url(sig)>``."""
    settings = settings or _settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.session_ttl_seconds
    payload = _b64u(json.dumps({"exp": int(time.time()) + int(ttl)}, separators=(",", ":")).encode())
    sig = _b64u(hmac.new(_session_signing_key(settings), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify_session(cookie_value: str | None, settings: Settings | None = None) -> bool:
    settings = settings or _settings()
    if not cookie_value or "." not in cookie_value:
        return False
    payload, _, sig = cookie_value.rpartition(".")
    expected = _b64u(hmac.new(_session_signing_key(settings), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        data = json.loads(_b64u_decode(payload))
    except Exception:
        return False
    return int(data.get("exp", 0)) > int(time.time())


def is_authenticated(authorization: str | None, session_cookie: str | None) -> bool:
    """True when EITHER a valid bearer token OR a valid session cookie is
    presented. Used by both the REST dependency and the WebSocket handler."""
    settings = _settings()
    if _auth_disabled(settings):
        return True
    if not settings.api_auth_token:
        return False
    presented = _bearer_from_header(authorization)
    if presented and hmac.compare_digest(presented, settings.api_auth_token):
        return True
    return verify_session(session_cookie, settings)


def require_auth(request: Request) -> None:
    """FastAPI dependency: accept a Bearer token (scripts/API clients) OR a
    signed session cookie (browser) on protected routes."""
    settings = _settings()
    if _auth_disabled(settings):
        return
    if not settings.api_auth_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API_AUTH_TOKEN is not configured; control plane refuses to operate without auth.",
        )
    authorization = request.headers.get("authorization")
    session_cookie = request.cookies.get(settings.session_cookie_name)
    if is_authenticated(authorization, session_cookie):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required: log in to the dashboard, or send a valid 'Bearer <token>'.",
        headers={"WWW-Authenticate": "Bearer"},
    )
