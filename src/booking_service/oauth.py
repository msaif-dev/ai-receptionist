"""Per-tenant Google Calendar connection with OAuth (section 5.2).

1. The operator opens GET /admin/tenants/{id}/google/connect (admin key) and sends the
   returned URL to the business.
2. The business signs in to Google and approves calendar access.
3. Google redirects to /oauth/google/callback; the refresh token is stored encrypted for that
   tenant and used for all its calendar calls from then on.

Needs GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET (a Google Cloud OAuth client of type
"Web application" with <PUBLIC_BASE_URL>/oauth/google/callback as an authorised redirect URI)
and CREDENTIALS_KEY.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from markupsafe import escape

from booking_service import crypto
from booking_service.adapters import calendar as cal
from booking_service.adapters.http import request
from booking_service.db import session_scope
from booking_service.security import require_admin
from booking_service.settings import get_settings
from booking_service.tenant_config import bump_version, get_config

router = APIRouter(tags=["oauth"])
SCOPE = "https://www.googleapis.com/auth/calendar"
STATE_TTL_S = 3600


def _redirect_uri() -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/oauth/google/callback"


def _state_key() -> bytes:
    s = get_settings()
    return (s.credentials_key or s.admin_api_key).encode()


def make_state(tenant_id: str) -> str:
    raw = base64.urlsafe_b64encode(json.dumps({"t": tenant_id, "exp": int(time.time()) + STATE_TTL_S}).encode()).decode()
    sig = hmac.new(_state_key(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def read_state(state: str) -> str:
    try:
        raw, sig = state.rsplit(".", 1)
    except ValueError as exc:
        raise HTTPException(400, "bad state") from exc
    if not hmac.compare_digest(hmac.new(_state_key(), raw.encode(), hashlib.sha256).hexdigest(), sig):
        raise HTTPException(400, "bad state signature")
    data = json.loads(base64.urlsafe_b64decode(raw.encode()))
    if data["exp"] < time.time():
        raise HTTPException(400, "link expired; ask for a new one")
    return str(data["t"])


@router.get("/admin/tenants/{tenant_id}/google/connect", dependencies=[Depends(require_admin)])
def connect_url(tenant_id: str) -> dict[str, str]:
    s = get_settings()
    if not (s.google_oauth_client_id and s.google_oauth_client_secret and s.credentials_key):
        raise HTTPException(400, "Set GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET and CREDENTIALS_KEY first.")
    with session_scope() as sess:
        if get_config(sess, tenant_id) is None:
            raise HTTPException(404, "no such tenant")
    params = {"client_id": s.google_oauth_client_id, "redirect_uri": _redirect_uri(), "response_type": "code",
              "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": make_state(tenant_id)}
    return {"auth_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params),
            "redirect_uri": _redirect_uri()}


@router.get("/oauth/google/callback", response_class=HTMLResponse, include_in_schema=False)
def callback(state: str = "", code: str = "", error: str = "") -> HTMLResponse:
    if error:
        return HTMLResponse(f"<h1>Not connected</h1><p>Google said: {escape(error)}</p>", status_code=400)
    tenant_id = read_state(state)
    s = get_settings()
    resp = request("POST", "https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": s.google_oauth_client_id, "client_secret": s.google_oauth_client_secret,
        "redirect_uri": _redirect_uri(), "grant_type": "authorization_code"}, idempotent=False)
    token = resp.json().get("refresh_token")
    if not token:
        return HTMLResponse("<h1>Not connected</h1><p>Google did not return a refresh token. Remove the app's "
                            "access in your Google account settings and try the link again.</p>", status_code=400)
    with session_scope() as sess:
        crypto.store(sess, tenant_id, "google_oauth", token, {"connected": int(time.time())})
        bump_version(sess, tenant_id)
    cal.forget_tenant(tenant_id)
    cal.busy_cache.clear()
    return HTMLResponse(f"<h1>Google Calendar connected</h1><p>{escape(tenant_id)} can now sync bookings. "
                        "You can close this page.</p>")
