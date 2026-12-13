"""Fail-closed access to the parent portal's authenticated utility status API."""
from __future__ import annotations

import json
import os
from typing import Any, Mapping
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SESSION_COOKIE_NAME = "session_id"
JOGLOG_UTILITY_KEY = "joglog"
DEFAULT_PORTAL_URL = "http://127.0.0.1:8080"
STATUS_TIMEOUT_SECONDS = 2.0
MAX_STATUS_BYTES = 1024 * 1024


def portal_base_url() -> str:
    """Resolve the server-configured portal origin, never a browser-supplied URL."""
    configured = os.environ.get("MACAPP_PORTAL_URL", "").strip()
    candidate = configured or DEFAULT_PORTAL_URL
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return DEFAULT_PORTAL_URL
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return DEFAULT_PORTAL_URL
    return candidate.rstrip("/")


def _session_id(request: Any) -> str | None:
    # Gradio wraps the original Starlette request in its .request attribute.
    wrapped = getattr(request, "request", None)
    source = wrapped if wrapped is not None else request
    cookies = getattr(source, "cookies", None)
    if not isinstance(cookies, Mapping):
        return None
    value = cookies.get(SESSION_COOKIE_NAME)
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    if "\r" in value or "\n" in value:
        return None
    return value


def _fetch_status(session_id: str, *, opener: Any = None) -> dict[str, Any] | None:
    status_request = Request(
        portal_base_url() + "/api/utilities/status",
        headers={
            "Accept": "application/json",
            "Cookie": f"{SESSION_COOKIE_NAME}={session_id}",
        },
        method="GET",
    )
    # Do not route this authenticated localhost/server-local call through a
    # deployment-wide HTTP(S)_PROXY. Only the existing portal session is sent.
    client = opener or build_opener(ProxyHandler({}))
    with client.open(status_request, timeout=STATUS_TIMEOUT_SECONDS) as response:
        payload = response.read(MAX_STATUS_BYTES + 1)
    if len(payload) > MAX_STATUS_BYTES:
        return None
    decoded = json.loads(payload.decode("utf-8"))
    return decoded if isinstance(decoded, dict) else None


def joglog_is_running(request: Any, *, opener: Any = None) -> bool:
    """Return true only for an authenticated status of exactly ``running``."""
    session_id = _session_id(request)
    if session_id is None:
        return False
    try:
        payload = _fetch_status(session_id, opener=opener)
    except Exception:
        # Status is an optional page-load default; network/JSON/auth failures
        # must not prevent the Weijianwei app from loading.
        return False
    if payload is None or not isinstance(payload.get("utilities"), list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("key") == JOGLOG_UTILITY_KEY
        and item.get("status") == "running"
        for item in payload["utilities"]
    )
