"""Authentication and request verification (NFR-10)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select

from booking_service import models as m
from booking_service.db import session_scope
from booking_service.settings import get_settings


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_api_key() -> str:
    return "rk_" + secrets.token_urlsafe(32)


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(pw: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_b64, dk_b64 = stored.split("$")
    dk = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt_b64), n=2**14, r=8, p=1)
    return hmac.compare_digest(dk, base64.b64decode(dk_b64))


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def _fresh(ts: str, tolerance: int) -> bool:
    try:
        t = float(ts)
    except ValueError:
        return False
    if t > 1e12:  # milliseconds
        t /= 1000
    return abs(time.time() - t) <= tolerance


# --------------------------------------------------------------------------------------
# Tenant API key (+ optional HMAC request signing)
# --------------------------------------------------------------------------------------


async def tenant_from_api_key(request: Request, x_api_key: str = Header(default="")) -> str:
    if not x_api_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "X-API-Key header required")
    with session_scope() as s:
        row = s.scalar(select(m.ApiKey).where(m.ApiKey.key_hash == hash_key(x_api_key), m.ApiKey.revoked_at.is_(None)))
        if row is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API key")
        tenant = s.get(m.Tenant, row.tenant_id)
        assert tenant is not None
        secret = tenant.signing_secret
        tenant_id = tenant.id
    if secret:
        ts = request.headers.get("x-timestamp", "")
        sig = request.headers.get("x-signature", "")
        body = await request.body()
        if not ts or not sig or not _fresh(ts, get_settings().signature_tolerance_s):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "signed request required (X-Timestamp, X-Signature)")
        if not hmac.compare_digest(sign(secret, ts, body), sig):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad signature")
    return tenant_id


# --------------------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------------------


async def require_admin(x_admin_key: str = Header(default="")) -> str:
    expected = get_settings().admin_api_key
    if not expected or not x_admin_key or not hmac.compare_digest(x_admin_key, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "admin key required")
    return "admin"


# --------------------------------------------------------------------------------------
# Vapi webhooks
# --------------------------------------------------------------------------------------


async def verify_vapi(request: Request) -> bytes:
    """Accept the legacy X-Vapi-Secret header, a Bearer token, or an HMAC signature."""
    s = get_settings()
    body = await request.body()
    if s.vapi_hmac_secret:
        ts, sig = request.headers.get("x-timestamp", ""), request.headers.get("x-signature", "")
        if ts and sig and _fresh(ts, s.signature_tolerance_s) and hmac.compare_digest(sign(s.vapi_hmac_secret, ts, body), sig):
            return body
    if s.vapi_secret:
        given = request.headers.get("x-vapi-secret", "")
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            given = given or auth[7:]
        if given and hmac.compare_digest(given, s.vapi_secret):
            return body
    if not s.vapi_secret and not s.vapi_hmac_secret and not s.is_production:
        return body  # development without secrets (warned at startup)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "webhook not verified")


# --------------------------------------------------------------------------------------
# Twilio webhooks
# --------------------------------------------------------------------------------------


def twilio_signature(url: str, params: dict[str, str], token: str) -> str:
    data = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()


async def verify_twilio(request: Request) -> dict[str, str]:
    s = get_settings()
    form = {k: str(v) for k, v in (await request.form()).items()}
    if not s.twilio_auth_token:
        if s.is_production:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Twilio not configured")
        return form
    url = s.public_base_url.rstrip("/") + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    given = request.headers.get("x-twilio-signature", "")
    if not given or not hmac.compare_digest(twilio_signature(url, form, s.twilio_auth_token), given):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad Twilio signature")
    return form


# --------------------------------------------------------------------------------------
# Dashboard (HTTP Basic): user "admin" + ADMIN_API_KEY, or tenant id + dashboard password
# --------------------------------------------------------------------------------------

_basic = HTTPBasic(realm="AI receptionist dashboard")


def dashboard_user(creds: HTTPBasicCredentials = Depends(_basic)) -> str:
    s = get_settings()
    if creds.username == "admin":
        if s.admin_api_key and hmac.compare_digest(creds.password, s.admin_api_key):
            return "admin"
    else:
        with session_scope() as sess:
            t = sess.get(m.Tenant, creds.username)
            if t is not None and verify_password(creds.password, t.dashboard_password_hash):
                return t.id
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials", headers={"WWW-Authenticate": "Basic"})
