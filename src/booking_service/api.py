"""HTTP API: authenticated tool endpoints for any client, and the operator/admin API."""

from __future__ import annotations

import datetime as dt
import secrets
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select, update
from starlette.concurrency import run_in_threadpool

from booking_service import billing, calls, crypto, outbound, scheduler, voice
from booking_service import models as m
from booking_service.adapters import voice as voice_platform
from booking_service.db import session_scope
from booking_service.prompts import TOOL_SPECS
from booking_service.security import hash_key, hash_password, new_api_key, require_admin, tenant_from_api_key
from booking_service.service import TOOLS, ToolContext, call_tool
from booking_service.settings import get_settings
from booking_service.tenant_config import (
    TenantConfig,
    get_config,
    invalidate,
    save_to_db,
    sync_from_dir,
    to_e164,
)
from booking_service.timeutil import now_utc

tools_router = APIRouter(prefix="/api/v1", tags=["tools"])
admin_router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


# --------------------------------------------------------------------------------------
# Tools API (tenant API key; tenant_id comes from the key, never from the body)
# --------------------------------------------------------------------------------------


@tools_router.get("/tools")
async def list_tools(tenant_id: str = Depends(tenant_from_api_key)) -> dict[str, Any]:
    return {"tenant_id": tenant_id, "tools": TOOL_SPECS}


@tools_router.post("/tools/{name}")
async def run_tool(name: str, request: Request, tenant_id: str = Depends(tenant_from_api_key),
                   idempotency_key: str | None = Header(default=None),
                   x_session_id: str | None = Header(default=None)) -> dict[str, Any]:
    if name not in TOOLS:
        raise HTTPException(404, f"unknown tool {name}")
    try:
        args = await request.json() if await request.body() else {}
    except ValueError as exc:
        raise HTTPException(400, "body must be JSON") from exc
    if not isinstance(args, dict):
        raise HTTPException(400, "body must be a JSON object of tool arguments")
    ctx = ToolContext(tenant_id=tenant_id, channel="api", session_id=x_session_id, request_id=idempotency_key)
    return await run_in_threadpool(call_tool, ctx, name, args)


# --------------------------------------------------------------------------------------
# Admin API (X-Admin-Key)
# --------------------------------------------------------------------------------------


@admin_router.get("/tenants")
def list_tenants() -> list[dict[str, Any]]:
    with session_scope() as s:
        return [{"id": t.id, "name": t.name, "status": t.status, "phone_number": t.phone_number,
                 "timezone": t.timezone} for t in s.scalars(select(m.Tenant).order_by(m.Tenant.id))]


@admin_router.get("/tenants/{tenant_id}")
def get_tenant(tenant_id: str) -> dict[str, Any]:
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg is None:
        raise HTTPException(404, "no such tenant")
    return cfg.model_dump(mode="json")


@admin_router.put("/tenants/{tenant_id}")
def put_tenant(tenant_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Create or replace a tenant's configuration without a redeploy (FR-34)."""
    body = {**body, "id": tenant_id}
    try:
        cfg = TenantConfig.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False)) from exc
    with session_scope() as s:
        if cfg.phone_number:
            clash = s.scalar(select(m.Tenant.id).where(m.Tenant.phone_number == cfg.phone_number, m.Tenant.id != tenant_id))
            if clash:
                raise HTTPException(409, f"phone number already used by {clash}")
        save_to_db(s, cfg, actor="admin")
    invalidate(tenant_id)
    return {"ok": True, "tenant_id": tenant_id}


@admin_router.post("/tenants/{tenant_id}/status")
def set_status(tenant_id: str, status: str = Body(..., embed=True)) -> dict[str, Any]:
    if status not in ("active", "paused"):
        raise HTTPException(422, "status must be active or paused")
    with session_scope() as s:
        t = s.get(m.Tenant, tenant_id)
        if t is None:
            raise HTTPException(404, "no such tenant")
        t.status = status
        t.config_version = (t.config_version or 0) + 1  # every worker picks this up on its next read
        s.add(m.AuditLog(tenant_id=tenant_id, actor="admin", action="status", payload={"status": status}))
    invalidate(tenant_id)
    return {"ok": True, "status": status}


@admin_router.post("/tenants/{tenant_id}/api-keys")
def create_api_key(tenant_id: str, label: str = Body("", embed=True)) -> dict[str, Any]:
    key = new_api_key()
    with session_scope() as s:
        if s.get(m.Tenant, tenant_id) is None:
            raise HTTPException(404, "no such tenant")
        row = m.ApiKey(tenant_id=tenant_id, key_hash=hash_key(key), label=label)
        s.add(row)
        s.flush()
        s.add(m.AuditLog(tenant_id=tenant_id, actor="admin", action="api_key_created", payload={"key_id": row.id}))
        kid = row.id
    return {"key_id": kid, "api_key": key, "note": "Shown once. Store it in the client's secret store."}


@admin_router.delete("/tenants/{tenant_id}/api-keys/{key_id}")
def revoke_api_key(tenant_id: str, key_id: int) -> dict[str, Any]:
    with session_scope() as s:
        row = s.get(m.ApiKey, key_id)
        if row is None or row.tenant_id != tenant_id:
            raise HTTPException(404, "no such key")
        row.revoked_at = now_utc()
    return {"ok": True}


@admin_router.post("/tenants/{tenant_id}/signing-secret")
def rotate_signing_secret(tenant_id: str, enabled: bool = Body(True, embed=True)) -> dict[str, Any]:
    secret = secrets.token_hex(32) if enabled else None
    with session_scope() as s:
        t = s.get(m.Tenant, tenant_id)
        if t is None:
            raise HTTPException(404, "no such tenant")
        t.signing_secret = secret
    return {"signing_secret": secret, "note": "HMAC-SHA256 over '<X-Timestamp>.<raw body>', hex, in X-Signature."}


@admin_router.post("/tenants/{tenant_id}/dashboard-password")
def set_dashboard_password(tenant_id: str, password: str = Body(..., embed=True, min_length=12)) -> dict[str, Any]:
    with session_scope() as s:
        t = s.get(m.Tenant, tenant_id)
        if t is None:
            raise HTTPException(404, "no such tenant")
        t.dashboard_password_hash = hash_password(password)
    return {"ok": True, "login": f"username '{tenant_id}' at /dashboard"}


@admin_router.post("/reload-yaml")
def reload_yaml(overwrite: bool = False) -> dict[str, Any]:
    with session_scope() as s:
        ids = sync_from_dir(s, get_settings().tenants_dir, overwrite=overwrite)
    invalidate()
    return {"synced": ids}


@admin_router.get("/tenants/{tenant_id}/vapi-assistant")
def preview_assistant(tenant_id: str) -> dict[str, Any]:
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg is None:
        raise HTTPException(404, "no such tenant")
    return voice.build_assistant(cfg)


@admin_router.delete("/tenants/{tenant_id}/callers/{phone}")
def erase_caller(tenant_id: str, phone: str) -> dict[str, Any]:
    """Right-to-erasure (NFR-14): anonymise the caller and delete their transcripts and messages."""
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None:
            raise HTTPException(404, "no such tenant")
        try:
            e164 = to_e164(phone, cfg.region)
        except ValueError as exc:
            raise HTTPException(422, "invalid phone") from exc
        caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == e164))
        if caller is None:
            raise HTTPException(404, "no such caller")
        anon = f"erased-{caller.id}"
        # By id or number: a first-time caller's call starts before their caller record exists.
        voice_calls = list(s.scalars(select(m.Call.id).where(
            m.Call.tenant_id == tenant_id, m.Call.channel == "voice",
            or_(m.Call.caller_id == caller.id, m.Call.caller_phone == e164))))
        s.execute(update(m.Call).where(m.Call.tenant_id == tenant_id, m.Call.caller_phone == e164).values(
            transcript=None, recording_url=None, summary=None, caller_phone=None))
        s.execute(update(m.Message).where(m.Message.tenant_id == tenant_id, m.Message.caller_id == caller.id).values(
            body="[erased]", to_address=anon))
        s.execute(update(m.BusinessMessage).where(m.BusinessMessage.tenant_id == tenant_id,
                                                  m.BusinessMessage.caller_phone == e164).values(
            body="[erased]", caller_name="[erased]", caller_phone=anon[:20]))
        s.execute(delete(m.WaitlistEntry).where(m.WaitlistEntry.caller_id == caller.id))
        s.execute(update(m.QueueEntry).where(m.QueueEntry.caller_id == caller.id).values(status="left"))
        s.execute(update(m.Appointment).where(m.Appointment.caller_id == caller.id).values(notes=None))
        s.execute(update(m.OutboundCall).where(m.OutboundCall.caller_id == caller.id,
                                               m.OutboundCall.status == "queued").values(status="skipped"))
        caller.name, caller.email, caller.phone, caller.opted_out = None, None, anon[:20], True
        caller.call_opted_out, caller.language = True, None
        s.add(m.AuditLog(tenant_id=tenant_id, actor="admin", action="caller_erased", payload={"caller_id": caller.id}))
    deleted_at_platform = 0
    for cid in voice_calls:  # recordings and transcripts held by the voice platform (NFR-14)
        try:
            voice_platform.get_platform().delete_call_data(cid)
            deleted_at_platform += 1
        except Exception:
            pass
    return {"ok": True, "voice_platform_calls_deleted": deleted_at_platform}


CREDENTIAL_KINDS = {"hubspot_token", "crm_webhook_secret", "google_oauth"}


@admin_router.get("/tenants/{tenant_id}/credentials")
def list_credentials(tenant_id: str) -> dict[str, Any]:
    with session_scope() as s:
        return {"stored": crypto.kinds(s, tenant_id)}


@admin_router.put("/tenants/{tenant_id}/credentials/{kind}")
def put_credential(tenant_id: str, kind: str, secret: str = Body(..., embed=True, min_length=8)) -> dict[str, Any]:
    if kind not in CREDENTIAL_KINDS:
        raise HTTPException(422, f"kind must be one of {sorted(CREDENTIAL_KINDS)}")
    try:
        with session_scope() as s:
            if s.get(m.Tenant, tenant_id) is None:
                raise HTTPException(404, "no such tenant")
            crypto.store(s, tenant_id, kind, secret)
    except crypto.CredentialsError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "kind": kind}


@admin_router.delete("/tenants/{tenant_id}/credentials/{kind}")
def delete_credential(tenant_id: str, kind: str) -> dict[str, Any]:
    with session_scope() as s:
        return {"ok": crypto.remove(s, tenant_id, kind)}


@admin_router.get("/billing")
def billing_report(month: str | None = None) -> list[dict[str, Any]]:
    """Usage and invoice amounts for every tenant for a month (YYYY-MM; default this month)."""
    try:
        return billing.all_usage(month)
    except ValueError as exc:
        raise HTTPException(422, "month must be YYYY-MM") from exc


@admin_router.get("/billing.csv", response_class=PlainTextResponse)
def billing_csv(month: str | None = None) -> PlainTextResponse:
    rows = billing.all_usage(month)
    label = rows[0]["month"] if rows else (month or "")
    return PlainTextResponse(billing.to_csv(rows), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="usage-{label}.csv"'})


@admin_router.get("/tenants/{tenant_id}/outbound-calls")
def list_outbound(tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
    with session_scope() as s:
        rows = s.scalars(select(m.OutboundCall).where(m.OutboundCall.tenant_id == tenant_id)
                         .order_by(m.OutboundCall.id.desc()).limit(limit))
        return [{"id": r.id, "kind": r.kind, "campaign": r.campaign_id, "status": r.status, "attempts": r.attempts,
                 "scheduled_for": r.scheduled_for.isoformat(), "provider_call_id": r.provider_call_id,
                 "last_error": r.last_error} for r in rows]


@admin_router.post("/jobs/outbound")
def run_outbound() -> dict[str, int]:
    return {"placed": outbound.run()}


@admin_router.post("/jobs/run")
def run_jobs() -> dict[str, int]:
    return scheduler.run_once()


def _pct(values: list[int], p: float) -> int | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))]


def operator_metrics(days: int = 30) -> dict[str, Any]:
    """Operator view across tenants (FR-36): volume, failures, cost, minutes, tool latency."""
    since = now_utc() - dt.timedelta(days=days)
    out: dict[str, Any] = {"since": since.isoformat(), "tenants": [], "tools": {}}
    with session_scope() as s:
        tenant_ids = list(s.scalars(select(m.Tenant.id)))
    month_minutes = {tid: calls.minutes_this_month(tid) for tid in tenant_ids}
    with session_scope() as s:
        tenants = list(s.scalars(select(m.Tenant).order_by(m.Tenant.id)))
        for t in tenants:
            q = select(func.count(m.Call.id), func.coalesce(func.sum(m.Call.cost), 0.0),
                       func.coalesce(func.sum(m.Call.duration_s), 0)).where(
                m.Call.tenant_id == t.id, m.Call.started_at >= since, m.Call.channel == "voice")
            n_calls, cost, secs = s.execute(q).one()
            booked = s.scalar(select(func.count(m.Appointment.id)).where(
                m.Appointment.tenant_id == t.id, m.Appointment.created_at >= since)) or 0
            errors = s.scalar(select(func.count(m.ToolInvocation.id)).where(
                m.ToolInvocation.tenant_id == t.id, m.ToolInvocation.created_at >= since,
                m.ToolInvocation.status == "error")) or 0
            outcomes = dict(s.execute(select(m.Call.outcome, func.count(m.Call.id)).where(
                m.Call.tenant_id == t.id, m.Call.started_at >= since).group_by(m.Call.outcome)).all())
            book_calls = s.scalar(select(func.count(m.Call.id)).where(
                m.Call.tenant_id == t.id, m.Call.started_at >= since, m.Call.intent == "book")) or 0
            booked_calls = s.scalar(select(func.count(m.Call.id)).where(
                m.Call.tenant_id == t.id, m.Call.started_at >= since, m.Call.intent == "book",
                m.Call.outcome == "booked")) or 0
            turn: list[float] = [c.metrics["turn_latency_ms"] for c in s.scalars(select(m.Call).where(
                m.Call.tenant_id == t.id, m.Call.started_at >= since, m.Call.metrics.is_not(None)))
                if isinstance(c.metrics, dict) and isinstance(c.metrics.get("turn_latency_ms"), int | float)]
            minutes = float(secs or 0) / 60
            cost = float(cost or 0.0)
            out["tenants"].append({
                "id": t.id, "name": t.name, "status": t.status, "calls": n_calls, "minutes": round(minutes, 1),
                "minutes_this_month": round(month_minutes.get(t.id, 0.0), 1), "minutes_cap": t.minutes_cap,
                "cost_usd": round(float(cost), 2), "cost_per_minute": round(float(cost) / minutes, 3) if minutes else None,
                "appointments_created": booked, "tool_errors": errors,
                # NFR-06: share of calls with booking intent that ended in a booking (target 85%)
                "booking_completion_rate": round(booked_calls / book_calls, 3) if book_calls else None,
                # NFR-01: average voice turn latency reported by the voice platform
                "voice_turn_latency_ms": round(sum(turn) / len(turn)) if turn else None,
                "outcomes": {str(k): v for k, v in outcomes.items()},
                "missed_call_texts": s.scalar(select(func.count(m.Message.id)).where(
                    m.Message.tenant_id == t.id, m.Message.template == "sms_missed_call",
                    m.Message.created_at >= since)) or 0,
            })
        rows = s.execute(select(m.ToolInvocation.tool, m.ToolInvocation.latency_ms, m.ToolInvocation.status).where(
            m.ToolInvocation.created_at >= since)).all()
    by_tool: dict[str, list[int]] = {}
    errs: dict[str, int] = {}
    for tool, lat, status in rows:
        by_tool.setdefault(tool, []).append(lat)
        errs[tool] = errs.get(tool, 0) + (status == "error")
    for tool, lats in sorted(by_tool.items()):
        out["tools"][tool] = {"count": len(lats), "p50_ms": _pct(lats, 0.5), "p95_ms": _pct(lats, 0.95),
                              "errors": errs.get(tool, 0)}
    return out


@admin_router.get("/metrics")
def metrics(days: int = 30) -> dict[str, Any]:
    return operator_metrics(days)
