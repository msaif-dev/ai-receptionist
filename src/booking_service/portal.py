"""JSON API for the Streamlit front end (`ui/`): same sign-in as the dashboard (HTTP Basic,
`admin` + ADMIN_API_KEY, or tenant id + owner password). Owners only see their own business.

Staff actions go through the same booking tools on the "staff" channel, so double-booking
protection, notifications, calendar and CRM sync all apply; staff may override the caller-facing
cut-off and notice rules. Every action is in the audit log with the user's name.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, or_, select
from starlette.concurrency import run_in_threadpool

from booking_service import billing
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.security import dashboard_user
from booking_service.service import ToolContext, ToolError, call_tool, queue_mark, queue_position
from booking_service.tenant_config import TenantConfig, get_config, save_to_db
from booking_service.timeutil import iso_local, now_utc

router = APIRouter(prefix="/api/v1/portal", tags=["portal"])


def _allowed(user: str, tenant_id: str) -> TenantConfig:
    if user != "admin" and user != tenant_id:
        raise HTTPException(403, "not your business")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg is None:
        raise HTTPException(404, "no such business")
    return cfg


def _staff(user: str, tenant_id: str) -> ToolContext:
    return ToolContext(tenant_id=tenant_id, channel="staff", session_id=None, actor=f"staff:{user}")


def _local(t: dt.datetime | None, cfg: TenantConfig) -> str | None:
    return iso_local(t, cfg.tz) if t else None


@router.get("/me")
def me(user: str = Depends(dashboard_user)) -> dict[str, Any]:
    with session_scope() as s:
        q = select(m.Tenant).order_by(m.Tenant.id)
        if user != "admin":
            q = q.where(m.Tenant.id == user)
        tenants = [{"id": t.id, "name": t.name, "status": t.status, "timezone": t.timezone} for t in s.scalars(q)]
    return {"user": user, "role": "admin" if user == "admin" else "owner", "tenants": tenants}


@router.get("/tenants/{tenant_id}/overview")
def overview(tenant_id: str, days: int = 30, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    cfg = _allowed(user, tenant_id)
    since = now_utc() - dt.timedelta(days=days)
    with session_scope() as s:
        def count(model: Any, *conds: Any) -> int:
            return int(s.scalar(select(func.count()).select_from(model).where(*conds)) or 0)

        book_intent = count(m.Call, m.Call.tenant_id == tenant_id, m.Call.started_at >= since, m.Call.intent == "book")
        booked_calls = count(m.Call, m.Call.tenant_id == tenant_id, m.Call.started_at >= since,
                             m.Call.intent == "book", m.Call.outcome == "booked")
        stats = {
            "calls": count(m.Call, m.Call.tenant_id == tenant_id, m.Call.started_at >= since, m.Call.channel == "voice"),
            "chats": count(m.Call, m.Call.tenant_id == tenant_id, m.Call.started_at >= since, m.Call.channel != "voice"),
            "bookings": count(m.Appointment, m.Appointment.tenant_id == tenant_id, m.Appointment.created_at >= since),
            "cancellations": count(m.Appointment, m.Appointment.tenant_id == tenant_id,
                                   m.Appointment.status == "cancelled", m.Appointment.cancelled_at >= since),
            "no_shows": count(m.Appointment, m.Appointment.tenant_id == tenant_id, m.Appointment.status == "no_show",
                              m.Appointment.start_utc >= since),
            "upcoming": count(m.Appointment, m.Appointment.tenant_id == tenant_id, m.Appointment.status == "booked",
                              m.Appointment.start_utc >= now_utc()),
            "missed_call_texts": count(m.Message, m.Message.tenant_id == tenant_id,
                                       m.Message.template.in_(["sms_missed_call", "sms_dropped_call"]),
                                       m.Message.created_at >= since),
            "open_messages": count(m.BusinessMessage, m.BusinessMessage.tenant_id == tenant_id,
                                   m.BusinessMessage.handled_at.is_(None)),
            "queue_waiting": count(m.QueueEntry, m.QueueEntry.tenant_id == tenant_id, m.QueueEntry.status == "waiting"),
            "booking_completion_rate": round(booked_calls / book_intent, 3) if book_intent else None,
        }
    return {"tenant": {"id": cfg.id, "name": cfg.name, "status": cfg.status, "timezone": cfg.timezone,
                       "assistant_name": cfg.assistant_name, "queue_enabled": cfg.walk_in_queue.enabled,
                       "outbound_enabled": cfg.outbound.enabled, "languages": cfg.languages},
            "stats": stats, "usage": billing.usage(tenant_id)}


@router.get("/tenants/{tenant_id}/timeseries")
def timeseries(tenant_id: str, days: int = 30, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    """Daily counts in the business's own timezone."""
    cfg = _allowed(user, tenant_id)
    days = max(1, min(days, 180))
    today = now_utc().astimezone(cfg.tz).date()
    start_day = today - dt.timedelta(days=days - 1)
    since = dt.datetime.combine(start_day, dt.time(0), cfg.tz).astimezone(dt.UTC)
    buckets = {start_day + dt.timedelta(days=i): {"calls": 0, "chats": 0, "bookings": 0, "cancellations": 0}
               for i in range(days)}
    with session_scope() as s:
        for started, channel in s.execute(select(m.Call.started_at, m.Call.channel).where(
                m.Call.tenant_id == tenant_id, m.Call.started_at >= since)):
            d = started.astimezone(cfg.tz).date()
            if d in buckets:
                buckets[d]["calls" if channel == "voice" else "chats"] += 1
        for created, in s.execute(select(m.Appointment.created_at).where(
                m.Appointment.tenant_id == tenant_id, m.Appointment.created_at >= since,
                m.Appointment.rescheduled_from_id.is_(None))):
            d = created.astimezone(cfg.tz).date()
            if d in buckets:
                buckets[d]["bookings"] += 1
        for cancelled, in s.execute(select(m.Appointment.cancelled_at).where(
                m.Appointment.tenant_id == tenant_id, m.Appointment.cancelled_at >= since)):
            if cancelled is None:
                continue
            d = cancelled.astimezone(cfg.tz).date()
            if d in buckets:
                buckets[d]["cancellations"] += 1
    return [{"date": d.isoformat(), **v} for d, v in sorted(buckets.items())]


@router.get("/tenants/{tenant_id}/appointments")
def appointments(tenant_id: str, scope: str = "upcoming", status: str | None = None, q: str | None = None,
                 limit: int = 200, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    now = now_utc()
    with session_scope() as s:
        query = select(m.Appointment).join(m.Caller, m.Caller.id == m.Appointment.caller_id).where(
            m.Appointment.tenant_id == tenant_id)
        if scope == "upcoming":
            query = query.where(m.Appointment.start_utc >= now).order_by(m.Appointment.start_utc)
        elif scope == "past":
            query = query.where(m.Appointment.start_utc < now).order_by(m.Appointment.start_utc.desc())
        else:
            query = query.order_by(m.Appointment.start_utc.desc())
        if status:
            query = query.where(m.Appointment.status == status)
        if q:
            like = f"%{q.strip()}%"
            query = query.where(or_(m.Caller.name.ilike(like), m.Caller.phone.ilike(like), m.Appointment.id.ilike(like)))
        return [{"id": a.id, "ref": a.id[:8].upper(), "start": _local(a.start_utc, cfg), "end": _local(a.end_utc, cfg),
                 "service": a.service.name, "provider": a.provider.name, "status": a.status,
                 "caller_name": a.caller.name, "caller_phone": a.caller.phone, "caller_email": a.caller.email,
                 "source": a.source, "notes": a.notes, "confirmed": a.confirmed_at is not None,
                 "calendar_sync": a.calendar_sync, "rescheduled_from": a.rescheduled_from_id}
                for a in s.scalars(query.limit(min(limit, 1000)))]


@router.get("/tenants/{tenant_id}/availability")
def availability(tenant_id: str, service: str, date: str | None = None, preferred_time: str | None = None,
                 provider: str | None = None, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    return call_tool(_staff(user, tenant_id), "check_availability",
                     {"service": service, "date": date, "preferred_time": preferred_time, "provider": provider})


@router.post("/tenants/{tenant_id}/appointments")
async def create_appointment(tenant_id: str, body: dict[str, Any] = Body(...),
                             user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    allowed = {"service", "start", "caller_name", "caller_phone", "email", "notes", "provider", "language"}
    args = {k: v for k, v in body.items() if k in allowed}
    return await run_in_threadpool(call_tool, _staff(user, tenant_id), "book_appointment", args)


@router.post("/tenants/{tenant_id}/appointments/{appointment_id}/cancel")
async def cancel(tenant_id: str, appointment_id: str, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    return await run_in_threadpool(call_tool, _staff(user, tenant_id), "cancel_appointment",
                                   {"appointment_id": appointment_id})


@router.post("/tenants/{tenant_id}/appointments/{appointment_id}/reschedule")
async def reschedule(tenant_id: str, appointment_id: str, body: dict[str, Any] = Body(...),
                     user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    return await run_in_threadpool(call_tool, _staff(user, tenant_id), "reschedule_appointment", {
        "appointment_id": appointment_id, "new_start": body.get("new_start"), "provider": body.get("provider")})


@router.post("/tenants/{tenant_id}/appointments/{appointment_id}/status")
def set_status(tenant_id: str, appointment_id: str, status: str = Body(..., embed=True),
               user: str = Depends(dashboard_user)) -> dict[str, Any]:
    """Mark a past appointment completed or no-show (section 5.3 statuses)."""
    _allowed(user, tenant_id)
    if status not in ("completed", "no_show"):
        raise HTTPException(422, "status must be completed or no_show")
    with session_scope() as s:
        a = s.get(m.Appointment, appointment_id)
        if a is None or a.tenant_id != tenant_id:
            raise HTTPException(404, "no such appointment")
        if a.status not in ("booked", "completed", "no_show"):
            raise HTTPException(409, f"a {a.status} appointment can't be marked {status}")
        if a.start_utc > now_utc():
            raise HTTPException(409, "the appointment hasn't started yet")
        a.status = status
        s.add(m.AuditLog(tenant_id=tenant_id, actor=f"staff:{user}", action=f"appointment_{status}",
                         payload={"appointment_id": appointment_id}))
    return {"status": "ok"}


@router.get("/tenants/{tenant_id}/calls")
def calls_list(tenant_id: str, channel: str | None = None, limit: int = 100,
               user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        q = select(m.Call).where(m.Call.tenant_id == tenant_id).order_by(m.Call.started_at.desc())
        if channel:
            q = q.where(m.Call.channel == channel)
        out = []
        for c in s.scalars(q.limit(min(limit, 500))):
            caller = s.get(m.Caller, c.caller_id) if c.caller_id else None
            out.append({"id": c.id, "started": _local(c.started_at, cfg), "channel": c.channel,
                        "direction": c.direction, "purpose": c.purpose, "caller_phone": c.caller_phone,
                        "caller_name": caller.name if caller else None, "duration_s": c.duration_s,
                        "intent": c.intent, "outcome": c.outcome, "cost": c.cost, "ended_reason": c.ended_reason})
        return out


@router.get("/tenants/{tenant_id}/calls/{call_id}")
def call_detail(tenant_id: str, call_id: str, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        c = s.get(m.Call, call_id)
        if c is None or c.tenant_id != tenant_id:
            raise HTTPException(404, "no such call")
        tools = [{"at": _local(t.created_at, cfg), "tool": t.tool, "status": t.status, "result": t.result_code,
                  "latency_ms": t.latency_ms, "args": t.args}
                 for t in s.scalars(select(m.ToolInvocation).where(m.ToolInvocation.tenant_id == tenant_id,
                                                                    m.ToolInvocation.call_id == call_id)
                                    .order_by(m.ToolInvocation.id))]
        return {"id": c.id, "started": _local(c.started_at, cfg), "ended": _local(c.ended_at, cfg),
                "channel": c.channel, "direction": c.direction, "purpose": c.purpose, "caller_phone": c.caller_phone,
                "duration_s": c.duration_s, "intent": c.intent, "outcome": c.outcome, "cost": c.cost,
                "ended_reason": c.ended_reason, "summary": c.summary, "transcript": c.transcript,
                "recording_url": c.recording_url, "transfer_to": c.transfer_to, "metrics": c.metrics,
                "emergency": c.emergency_handled, "tools": tools}


@router.get("/tenants/{tenant_id}/messages")
def taken_messages(tenant_id: str, open_only: bool = False, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        q = select(m.BusinessMessage).where(m.BusinessMessage.tenant_id == tenant_id)
        if open_only:
            q = q.where(m.BusinessMessage.handled_at.is_(None))
        return [{"id": b.id, "at": _local(b.created_at, cfg), "caller_name": b.caller_name,
                 "caller_phone": b.caller_phone, "body": b.body, "handled": b.handled_at is not None,
                 "call_id": b.call_id}
                for b in s.scalars(q.order_by(m.BusinessMessage.created_at.desc()).limit(200))]


@router.post("/tenants/{tenant_id}/messages/{msg_id}/handled")
def message_handled(tenant_id: str, msg_id: int, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    with session_scope() as s:
        b = s.get(m.BusinessMessage, msg_id)
        if b is None or b.tenant_id != tenant_id:
            raise HTTPException(404, "no such message")
        b.handled_at = now_utc()
    return {"status": "ok"}


@router.get("/tenants/{tenant_id}/notifications")
def notifications(tenant_id: str, limit: int = 200, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        return [{"at": _local(x.created_at, cfg), "channel": x.channel, "template": x.template, "to": x.to_address,
                 "status": x.status, "body": x.body, "error": x.last_error}
                for x in s.scalars(select(m.Message).where(m.Message.tenant_id == tenant_id)
                                   .order_by(m.Message.created_at.desc()).limit(min(limit, 1000)))]


@router.get("/tenants/{tenant_id}/queue")
def queue(tenant_id: str, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        out = []
        for e in s.scalars(select(m.QueueEntry).where(m.QueueEntry.tenant_id == tenant_id,
                                                      m.QueueEntry.status == "waiting").order_by(m.QueueEntry.id)):
            caller = s.get(m.Caller, e.caller_id)
            out.append({"id": e.id, "position": queue_position(s, e), "joined": _local(e.joined_at, cfg),
                        "name": caller.name if caller else None, "phone": caller.phone if caller else None,
                        "notified": e.notified_at is not None})
        return out


@router.post("/tenants/{tenant_id}/queue")
async def queue_add(tenant_id: str, body: dict[str, Any] = Body(...), user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    return await run_in_threadpool(call_tool, _staff(user, tenant_id), "join_queue",
                                   {"caller_name": body.get("caller_name"), "caller_phone": body.get("caller_phone")})


@router.post("/tenants/{tenant_id}/queue/{entry_id}")
def queue_update(tenant_id: str, entry_id: int, status: str = Body(..., embed=True),
                 user: str = Depends(dashboard_user)) -> dict[str, Any]:
    _allowed(user, tenant_id)
    try:
        return queue_mark(tenant_id, entry_id, status, actor=f"staff:{user}")
    except ToolError as exc:
        raise HTTPException(422, exc.message) from exc


@router.get("/tenants/{tenant_id}/waitlist")
def waitlist(tenant_id: str, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    _allowed(user, tenant_id)
    with session_scope() as s:
        out = []
        for w in s.scalars(select(m.WaitlistEntry).where(m.WaitlistEntry.tenant_id == tenant_id)
                           .order_by(m.WaitlistEntry.created_at.desc()).limit(200)):
            caller, svc = s.get(m.Caller, w.caller_id), s.get(m.Service, w.service_id)
            out.append({"id": w.id, "name": caller.name if caller else None, "phone": caller.phone if caller else None,
                        "service": svc.name if svc else None, "from": w.date_from.isoformat(),
                        "to": w.date_to.isoformat(), "status": w.status})
        return out


@router.get("/tenants/{tenant_id}/callers")
def callers(tenant_id: str, q: str | None = None, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    _allowed(user, tenant_id)
    with session_scope() as s:
        query = select(m.Caller).where(m.Caller.tenant_id == tenant_id)
        if q:
            like = f"%{q.strip()}%"
            query = query.where(or_(m.Caller.name.ilike(like), m.Caller.phone.ilike(like)))
        out = []
        for c in s.scalars(query.order_by(m.Caller.updated_at.desc()).limit(300)):
            n = s.scalar(select(func.count(m.Appointment.id)).where(m.Appointment.caller_id == c.id)) or 0
            out.append({"id": c.id, "name": c.name, "phone": c.phone, "email": c.email, "language": c.language,
                        "verified": c.phone_verified, "sms_opted_out": c.opted_out, "calls_opted_out": c.call_opted_out,
                        "appointments": int(n)})
        return out


@router.get("/tenants/{tenant_id}/outbound-calls")
def outbound_calls(tenant_id: str, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        out = []
        for r in s.scalars(select(m.OutboundCall).where(m.OutboundCall.tenant_id == tenant_id)
                           .order_by(m.OutboundCall.id.desc()).limit(200)):
            caller = s.get(m.Caller, r.caller_id)
            out.append({"id": r.id, "kind": r.kind, "campaign": r.campaign_id, "status": r.status,
                        "attempts": r.attempts, "scheduled_for": _local(r.scheduled_for, cfg),
                        "name": caller.name if caller else None, "phone": caller.phone if caller else None,
                        "call_id": r.provider_call_id, "error": r.last_error})
        return out


@router.get("/tenants/{tenant_id}/config")
def get_tenant_config(tenant_id: str, user: str = Depends(dashboard_user)) -> dict[str, Any]:
    cfg = _allowed(user, tenant_id)
    return cfg.model_dump(mode="json")


@router.put("/tenants/{tenant_id}/config")
def put_tenant_config(tenant_id: str, body: dict[str, Any] = Body(...),
                      user: str = Depends(dashboard_user)) -> dict[str, Any]:
    if user != "admin":
        raise HTTPException(403, "only the operator can change configuration")
    try:
        cfg = TenantConfig.model_validate({**body, "id": tenant_id})
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False)) from exc
    with session_scope() as s:
        if cfg.phone_number:
            clash = s.scalar(select(m.Tenant.id).where(m.Tenant.phone_number == cfg.phone_number, m.Tenant.id != tenant_id))
            if clash:
                raise HTTPException(409, f"phone number already used by {clash}")
        save_to_db(s, cfg, actor="admin-ui")
    return {"status": "ok"}


@router.get("/tenants/{tenant_id}/audit")
def audit(tenant_id: str, limit: int = 200, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    cfg = _allowed(user, tenant_id)
    with session_scope() as s:
        return [{"at": _local(a.at, cfg), "actor": a.actor, "action": a.action, "payload": a.payload}
                for a in s.scalars(select(m.AuditLog).where(m.AuditLog.tenant_id == tenant_id)
                                   .order_by(m.AuditLog.id.desc()).limit(min(limit, 1000)))]


@router.get("/alerts")
def alerts(limit: int = 100, user: str = Depends(dashboard_user)) -> list[dict[str, Any]]:
    with session_scope() as s:
        q = select(m.Alert).order_by(m.Alert.id.desc()).limit(limit)
        if user != "admin":
            q = q.where(m.Alert.tenant_id == user)
        return [{"at": a.created_at.isoformat(), "kind": a.kind, "tenant_id": a.tenant_id, "message": a.message}
                for a in s.scalars(q)]
