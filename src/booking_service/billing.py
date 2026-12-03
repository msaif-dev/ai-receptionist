"""Usage metering and invoice amounts per tenant and month (FR-38, NFR-17)."""

from __future__ import annotations

import csv
import datetime as dt
import io
from typing import Any

from sqlalchemy import func, select

from booking_service import models as m
from booking_service.db import session_scope
from booking_service.tenant_config import get_config
from booking_service.timeutil import now_utc


def month_bounds(month: str | None) -> tuple[str, dt.datetime, dt.datetime]:
    if month:
        start = dt.datetime.strptime(month, "%Y-%m").replace(tzinfo=dt.UTC)
    else:
        start = now_utc().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    return start.strftime("%Y-%m"), start, end


def usage(tenant_id: str, month: str | None = None) -> dict[str, Any]:
    label, start, end = month_bounds(month)
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None:
            raise KeyError(tenant_id)
        n_calls, secs, cost = s.execute(select(
            func.count(m.Call.id), func.coalesce(func.sum(m.Call.duration_s), 0), func.coalesce(func.sum(m.Call.cost), 0.0)
        ).where(m.Call.tenant_id == tenant_id, m.Call.channel == "voice", m.Call.started_at >= start,
                m.Call.started_at < end)).one()
        chats = s.scalar(select(func.count(m.Call.id)).where(
            m.Call.tenant_id == tenant_id, m.Call.channel != "voice", m.Call.started_at >= start,
            m.Call.started_at < end)) or 0
        sms = s.scalar(select(func.count(m.Message.id)).where(
            m.Message.tenant_id == tenant_id, m.Message.channel.in_(["sms", "whatsapp"]),
            m.Message.status.in_(["sent", "simulated", "unknown"]), m.Message.created_at >= start,
            m.Message.created_at < end)) or 0
        bookings = s.scalar(select(func.count(m.Appointment.id)).where(
            m.Appointment.tenant_id == tenant_id, m.Appointment.created_at >= start,
            m.Appointment.created_at < end)) or 0
    minutes = round(float(secs or 0) / 60, 1)
    plan = cfg.plan
    overage_minutes = max(0.0, minutes - plan.included_minutes)
    amount = round(plan.monthly_fee + overage_minutes * plan.overage_per_minute + sms * plan.sms_price, 2)
    vendor_cost = round(float(cost or 0), 2)
    return {
        "tenant_id": tenant_id, "name": cfg.name, "month": label, "currency": plan.currency,
        "voice_calls": int(n_calls or 0), "voice_minutes": minutes, "chats": int(chats), "sms_sent": int(sms),
        "bookings": int(bookings), "included_minutes": plan.included_minutes,
        "overage_minutes": round(overage_minutes, 1), "monthly_fee": plan.monthly_fee,
        "overage_charge": round(overage_minutes * plan.overage_per_minute, 2),
        "sms_charge": round(sms * plan.sms_price, 2), "invoice_amount": amount,
        "vendor_voice_cost": vendor_cost,
        "cost_per_minute": round(vendor_cost / minutes, 3) if minutes else None,
        "cost_per_minute_target": cfg.cost_per_minute_target,
        "margin": round(amount - vendor_cost, 2),
    }


def all_usage(month: str | None = None) -> list[dict[str, Any]]:
    with session_scope() as s:
        ids = list(s.scalars(select(m.Tenant.id).order_by(m.Tenant.id)))
    return [usage(t, month) for t in ids]


def to_csv(rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return buf.getvalue()
