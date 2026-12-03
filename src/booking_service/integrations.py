"""CRM / practice-software sync (FR-37).

Events are queued in `integration_events` inside the booking transaction and delivered by the
outbox worker:

* `webhook`: POST JSON to the tenant's https URL, signed with HMAC-SHA256 over
  "<X-Timestamp>.<body>" using the tenant's `crm_webhook_secret` credential. `X-Event-Id` lets
  the receiver deduplicate. Works with Zapier/Make or any practice software with an API.
* `hubspot`: upsert the contact (by phone) and add a note, using a private-app token stored
  as the tenant's `hubspot_token` credential.

Delivery retries with exponential backoff and raises an alert after 6 failures.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from typing import Any, Protocol

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_service import crypto
from booking_service import models as m
from booking_service.adapters.http import request
from booking_service.db import session_scope
from booking_service.security import sign
from booking_service.tenant_config import TenantConfig, get_config
from booking_service.timeutil import iso_local, now_utc

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 6


def appointment_payload(cfg: TenantConfig, a: m.Appointment) -> dict[str, Any]:
    return {
        "appointment": {"id": a.id, "ref": a.id[:8].upper(), "status": a.status, "service": a.service.name,
                        "service_id": a.service.key, "provider": a.provider.name, "start": iso_local(a.start_utc, cfg.tz),
                        "end": iso_local(a.end_utc, cfg.tz), "source": a.source, "notes": a.notes,
                        "rescheduled_from": a.rescheduled_from_id},
        "caller": {"name": a.caller.name, "phone": a.caller.phone, "email": a.caller.email,
                   "language": a.caller.language},
        "tenant": {"id": cfg.id, "name": cfg.name},
    }


def enqueue(s: Session, cfg: TenantConfig, kind: str, a: m.Appointment) -> None:
    """Queue an event if the tenant has a CRM configured. Safe to call twice (deduplicated)."""
    if cfg.crm.provider == "none":
        return
    ev = m.IntegrationEvent(tenant_id=cfg.id, kind=kind, payload=appointment_payload(cfg, a) | {"event": kind},
                            dedupe_key=f"{kind}:{a.id}")
    try:
        with s.begin_nested():
            s.add(ev)
    except IntegrityError:
        pass


class CrmAdapter(Protocol):
    def deliver(self, s: Session, cfg: TenantConfig, event: m.IntegrationEvent) -> None: ...


class WebhookCrm:
    def deliver(self, s, cfg, event):  # type: ignore[no-untyped-def]
        body = json.dumps(event.payload, default=str).encode()
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-Event-Id": str(event.id), "X-Event-Kind": event.kind,
                   "X-Timestamp": ts}
        secret = crypto.load(s, cfg.id, "crm_webhook_secret")
        if secret:
            headers["X-Signature"] = sign(secret, ts, body)
        request("POST", str(cfg.crm.url), content=body, headers=headers)


class HubSpotCrm:
    BASE = "https://api.hubapi.com"

    def deliver(self, s, cfg, event):  # type: ignore[no-untyped-def]
        token = crypto.load(s, cfg.id, "hubspot_token")
        if not token:
            raise RuntimeError("no hubspot_token credential for this tenant")
        h = {"Authorization": f"Bearer {token}"}
        caller, appt = event.payload["caller"], event.payload["appointment"]
        first, _, last = (caller.get("name") or "").partition(" ")
        props = {k: v for k, v in {"firstname": first, "lastname": last, "phone": caller.get("phone"),
                                   "email": caller.get("email")}.items() if v}
        found = request("POST", f"{self.BASE}/crm/v3/objects/contacts/search", headers=h, json={
            "filterGroups": [{"filters": [{"propertyName": "phone", "operator": "EQ", "value": caller["phone"]}]}],
            "limit": 1}).json().get("results", [])
        if found:
            cid = found[0]["id"]
            request("PATCH", f"{self.BASE}/crm/v3/objects/contacts/{cid}", headers=h, json={"properties": props})
        else:
            cid = request("POST", f"{self.BASE}/crm/v3/objects/contacts", headers=h,
                          json={"properties": props}).json()["id"]
        note = (f"AI receptionist: {event.kind.replace('appointment.', '')} - {appt['service']} on {appt['start']}"
                f" with {appt['provider']} (ref {appt['ref']}).")
        request("POST", f"{self.BASE}/crm/v3/objects/notes", headers=h, json={
            "properties": {"hs_timestamp": now_utc().isoformat(), "hs_note_body": note},
            "associations": [{"to": {"id": cid}, "types": [
                {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}]}]})


_overrides: dict[str, CrmAdapter] = {}


def register(provider: str, adapter: CrmAdapter) -> None:
    _overrides[provider] = adapter


def get_adapter(provider: str) -> CrmAdapter:
    if provider in _overrides:
        return _overrides[provider]
    adapters: dict[str, CrmAdapter] = {"webhook": WebhookCrm(), "hubspot": HubSpotCrm()}
    return adapters[provider]


def drain(limit: int = 100) -> int:
    now = now_utc()
    with session_scope() as s:
        ids = list(s.scalars(select(m.IntegrationEvent.id).where(
            m.IntegrationEvent.status.in_(["queued", "retry"]),
            or_(m.IntegrationEvent.next_attempt_at.is_(None), m.IntegrationEvent.next_attempt_at <= now))
            .order_by(m.IntegrationEvent.id).limit(limit)))
    done = 0
    for eid in ids:
        alert = None
        with session_scope() as s:
            ev = s.get(m.IntegrationEvent, eid)
            if ev is None or ev.status not in ("queued", "retry"):
                continue
            cfg = get_config(s, ev.tenant_id)
            if cfg is None or cfg.crm.provider == "none":
                ev.status = "skipped"
                continue
            ev.attempts += 1
            try:
                get_adapter(cfg.crm.provider).deliver(s, cfg, ev)
                ev.status, ev.sent_at, ev.last_error = "sent", now_utc(), None
            except Exception as exc:
                ev.last_error = str(exc)[:500]
                if ev.attempts >= MAX_ATTEMPTS:
                    ev.status = "failed"
                    alert = (f"crm:{ev.id}", f"CRM sync ({cfg.crm.provider}) for {cfg.id} failed: {exc}", cfg.id)
                else:
                    ev.status = "retry"
                    ev.next_attempt_at = now + dt.timedelta(minutes=2 ** ev.attempts)
            done += 1
        if alert:
            from booking_service.alerts import raise_alert

            raise_alert("crm_failed", *alert)
    return done
