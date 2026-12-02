"""Owner dashboard (FR-35) and operator view (FR-36), server-rendered."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select

from booking_service import models as m
from booking_service.api import operator_metrics
from booking_service.calls import minutes_this_month
from booking_service.db import session_scope
from booking_service.security import dashboard_user
from booking_service.tenant_config import TenantConfig, get_config, save_to_db
from booking_service.timeutil import now_utc

router = APIRouter(prefix="/dashboard", tags=["dashboard"], include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _local(t: dt.datetime | None, tz: Any) -> str:
    return t.astimezone(tz).strftime("%a %d %b %Y %H:%M") if t else ""


def _allowed(user: str, tenant_id: str) -> None:
    if user != "admin" and user != tenant_id:
        raise HTTPException(403, "not your business")


@router.get("", response_class=HTMLResponse)
def home(request: Request, user: str = Depends(dashboard_user)) -> Any:
    if user != "admin":
        return RedirectResponse(f"/dashboard/t/{user}", status_code=303)
    return templates.TemplateResponse(request, "operator.html", {"metrics": operator_metrics(30), "user": user})


@router.get("/t/{tenant_id}", response_class=HTMLResponse)
def tenant_view(tenant_id: str, request: Request, user: str = Depends(dashboard_user)) -> Any:
    _allowed(user, tenant_id)
    now = now_utc()
    since = now - dt.timedelta(days=30)
    minutes = round(minutes_this_month(tenant_id), 1)
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None:
            raise HTTPException(404)
        tz = cfg.tz
        upcoming = [{
            "when": _local(a.start_utc, tz), "service": a.service.name, "provider": a.provider.name,
            "name": a.caller.name, "phone": a.caller.phone, "source": a.source, "ref": a.id[:8].upper(),
            "confirmed": bool(a.confirmed_at), "sync": a.calendar_sync,
        } for a in s.scalars(select(m.Appointment).where(
            m.Appointment.tenant_id == tenant_id, m.Appointment.status == m.AppointmentStatus.BOOKED,
            m.Appointment.start_utc >= now).order_by(m.Appointment.start_utc).limit(100))]
        recent_calls = [{
            "id": c.id, "when": _local(c.started_at, tz), "channel": c.channel, "phone": c.caller_phone or "",
            "duration": c.duration_s, "intent": c.intent, "outcome": c.outcome,
            "cost": f"${c.cost:.2f}" if c.cost is not None else "",
        } for c in s.scalars(select(m.Call).where(m.Call.tenant_id == tenant_id)
                             .order_by(m.Call.started_at.desc()).limit(50))]
        taken = [{"id": b.id, "when": _local(b.created_at, tz), "name": b.caller_name, "phone": b.caller_phone,
                  "body": b.body, "handled": bool(b.handled_at)}
                 for b in s.scalars(select(m.BusinessMessage).where(m.BusinessMessage.tenant_id == tenant_id)
                                    .order_by(m.BusinessMessage.created_at.desc()).limit(50))]
        outbound = [{"when": _local(x.created_at, tz), "channel": x.channel, "template": x.template,
                     "to": x.to_address, "status": x.status}
                    for x in s.scalars(select(m.Message).where(m.Message.tenant_id == tenant_id)
                                       .order_by(m.Message.created_at.desc()).limit(50))]

        def count(model: Any, *conds: Any) -> int:
            return s.scalar(select(func.count()).select_from(model).where(*conds)) or 0

        stats = {
            "calls": count(m.Call, m.Call.tenant_id == tenant_id, m.Call.started_at >= since),
            "booked": count(m.Appointment, m.Appointment.tenant_id == tenant_id, m.Appointment.created_at >= since),
            "cancelled": count(m.Appointment, m.Appointment.tenant_id == tenant_id,
                               m.Appointment.status == m.AppointmentStatus.CANCELLED, m.Appointment.cancelled_at >= since),
            "missed_texts": count(m.Message, m.Message.tenant_id == tenant_id, m.Message.template == "sms_missed_call",
                                  m.Message.created_at >= since),
            "messages_open": count(m.BusinessMessage, m.BusinessMessage.tenant_id == tenant_id,
                                   m.BusinessMessage.handled_at.is_(None)),
            "minutes": minutes, "cap": cfg.minutes_cap,
        }
    return templates.TemplateResponse(request, "tenant.html", {
        "cfg": cfg, "upcoming": upcoming, "calls": recent_calls, "taken": taken, "outbound": outbound,
        "stats": stats, "user": user})


@router.get("/t/{tenant_id}/calls/{call_id}", response_class=HTMLResponse)
def call_view(tenant_id: str, call_id: str, request: Request, user: str = Depends(dashboard_user)) -> Any:
    _allowed(user, tenant_id)
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        c = s.get(m.Call, call_id)
        if cfg is None or c is None or c.tenant_id != tenant_id:
            raise HTTPException(404)
        tools = [{"at": _local(t.created_at, cfg.tz), "tool": t.tool, "status": t.status, "code": t.result_code,
                  "ms": t.latency_ms, "args": t.args}
                 for t in s.scalars(select(m.ToolInvocation).where(m.ToolInvocation.tenant_id == tenant_id,
                                                                    m.ToolInvocation.call_id == call_id)
                                    .order_by(m.ToolInvocation.id))]
        call = {"id": c.id, "when": _local(c.started_at, cfg.tz), "channel": c.channel, "phone": c.caller_phone,
                "duration": c.duration_s, "intent": c.intent, "outcome": c.outcome, "cost": c.cost,
                "ended_reason": c.ended_reason, "summary": c.summary, "transcript": c.transcript,
                "recording_url": c.recording_url}
    return templates.TemplateResponse(request, "call.html", {"cfg": cfg, "call": call, "tools": tools, "user": user})


def _same_origin(request: Request) -> None:
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    if origin and urlparse(origin).netloc != request.url.netloc:
        raise HTTPException(403, "cross-site request refused")


@router.get("/t/{tenant_id}/config", response_class=HTMLResponse)
def config_view(tenant_id: str, request: Request, user: str = Depends(dashboard_user)) -> Any:
    """Operator edit screen for a tenant's configuration (FR-34). Changes apply without a redeploy."""
    if user != "admin":
        raise HTTPException(403, "operator only")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg is None:
        raise HTTPException(404)
    text = yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    return templates.TemplateResponse(request, "config.html", {"cfg": cfg, "text": text, "error": None,
                                                               "saved": request.query_params.get("saved"), "user": user})


@router.post("/t/{tenant_id}/config", response_class=HTMLResponse)
async def config_save(tenant_id: str, request: Request, user: str = Depends(dashboard_user)) -> Any:
    if user != "admin":
        raise HTTPException(403, "operator only")
    _same_origin(request)
    text = str((await request.form()).get("config", ""))
    try:
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise ValueError("the configuration must be a YAML mapping")
        data["id"] = tenant_id
        cfg = TenantConfig.model_validate(data)
        with session_scope() as s:
            save_to_db(s, cfg, actor="admin-dashboard")
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        with session_scope() as s:
            current = get_config(s, tenant_id)
        return templates.TemplateResponse(request, "config.html", {
            "cfg": current, "text": text, "error": str(exc), "saved": None, "user": user}, status_code=422)
    return RedirectResponse(f"/dashboard/t/{tenant_id}/config?saved=1", status_code=303)


@router.post("/t/{tenant_id}/messages/{msg_id}/handled")
def mark_handled(tenant_id: str, msg_id: int, request: Request, user: str = Depends(dashboard_user)) -> Any:
    _allowed(user, tenant_id)
    _same_origin(request)
    with session_scope() as s:
        b = s.get(m.BusinessMessage, msg_id)
        if b is None or b.tenant_id != tenant_id:
            raise HTTPException(404)
        b.handled_at = now_utc()
    return RedirectResponse(f"/dashboard/t/{tenant_id}#messages", status_code=303)
