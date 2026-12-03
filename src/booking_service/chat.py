"""Text channels: web chat (FR-09) and WhatsApp/SMS replies via Twilio, all through the LangGraph agent.

Each conversation's call record uses the same id as the agent thread (`<tenant>:<channel>:<session>`),
which is also the session id the tools log under, so the dashboard shows every chat's tools,
intent, outcome and transcript (NFR-15).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from booking_service import calls, outbox
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.security import verify_twilio
from booking_service.settings import get_settings
from booking_service.tenant_config import TenantConfig, get_config, tenant_by_phone, to_e164
from booking_service.timeutil import now_utc, speak

log = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])

_graph: Any = None
_graph_lock = threading.Lock()
_checkpointer_cm: Any = None


def get_graph() -> Any:
    """Compile the agent once with a durable checkpointer (Postgres or SQLite)."""
    global _graph, _checkpointer_cm
    with _graph_lock:
        if _graph is not None:
            return _graph
        from appointment_agent.graph import build_graph

        url = get_settings().database_url
        checkpointer: Any
        if url.startswith("postgres"):
            from langgraph.checkpoint.postgres import PostgresSaver

            conn = url.replace("postgresql+psycopg://", "postgresql://")
            _checkpointer_cm = PostgresSaver.from_conn_string(conn)
            checkpointer = _checkpointer_cm.__enter__()
            checkpointer.setup()
        elif url.startswith("sqlite"):
            import sqlite3

            from langgraph.checkpoint.sqlite import SqliteSaver

            path = url.split("///", 1)[-1]
            ck_path = str(Path(path).with_name(Path(path).stem + "-chat.db")) if path != ":memory:" else ":memory:"
            checkpointer = SqliteSaver(sqlite3.connect(ck_path, check_same_thread=False))
        else:  # pragma: no cover
            from langgraph.checkpoint.memory import InMemorySaver

            checkpointer = InMemorySaver()
        _graph = build_graph(checkpointer)
        return _graph


def reset_graph(graph: Any = None) -> None:
    """Tests install a graph built with an in-memory checkpointer."""
    global _graph
    _graph = graph


def thread_id(tenant_id: str, channel: str, session: str) -> str:
    return f"{tenant_id}:{channel}:{session}"


def _text(msg: Any) -> str:
    c = msg.content
    if isinstance(c, str):
        return c
    return " ".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in c)


def run_agent(tenant_id: str, channel: str, session: str, text: str, caller_phone: str | None = None) -> str:
    tid = thread_id(tenant_id, channel, session)
    calls.start_call(tenant_id, tid, caller_phone, channel)
    config = {"configurable": {"thread_id": tid, "tenant_id": tenant_id, "channel": channel,
                               "caller_phone": caller_phone}, "recursion_limit": 25}
    state = get_graph().invoke({"messages": [HumanMessage(content=text[:2000])]}, config)
    reply = "Sorry, I didn't catch that. Could you say it another way?"
    for msg in reversed(state["messages"]):
        if isinstance(msg, AIMessage) and msg.content and not msg.tool_calls:
            reply = _text(msg)
            break
    transcript = "\n".join(f"{'User' if isinstance(x, HumanMessage) else 'AI'}: {_text(x)}"
                           for x in state["messages"]
                           if isinstance(x, HumanMessage) or (isinstance(x, AIMessage) and x.content and not x.tool_calls))
    try:
        calls.refresh_outcome(tenant_id, tid, channel, transcript)
    except Exception:  # pragma: no cover - never fail the reply because of bookkeeping
        log.exception("could not update the conversation record")
    return reply


# --------------------------------------------------------------------------------------
# Web chat
# --------------------------------------------------------------------------------------

_hits: dict[str, deque[float]] = defaultdict(deque)


def _rate_limit(key: str) -> None:
    limit = get_settings().chat_rate_limit_per_min
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Too many messages. Please wait a minute.")
    q.append(now)


class ChatIn(BaseModel):
    session_id: str = Field(default_factory=lambda: uuid.uuid4().hex, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    message: str = Field(min_length=1, max_length=2000)


def _chat_cfg(tenant_id: str) -> TenantConfig:
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg is None or cfg.status != "active" or not cfg.channels.web_chat:
        raise HTTPException(404, "chat not available")
    return cfg


@router.post("/api/v1/chat/{tenant_id}")
async def chat_message(tenant_id: str, body: ChatIn, request: Request) -> dict[str, str]:
    _chat_cfg(tenant_id)
    _rate_limit(f"{request.client.host if request.client else '-'}:{tenant_id}")
    _rate_limit(f"session:{body.session_id}")
    reply = await run_in_threadpool(run_agent, tenant_id, "chat", body.session_id, body.message, None)
    return {"session_id": body.session_id, "reply": reply}


@router.get("/api/v1/chat/{tenant_id}/info")
async def chat_info(tenant_id: str) -> dict[str, Any]:
    """Public details a chat front end needs (name, assistant, languages)."""
    cfg = _chat_cfg(tenant_id)
    return {"id": cfg.id, "name": cfg.name, "assistant_name": cfg.assistant_name, "languages": cfg.languages,
            "business_type": cfg.business_type, "walk_in_queue": cfg.walk_in_queue.enabled}


@router.get("/chat/{tenant_id}", response_class=HTMLResponse)
async def chat_page(tenant_id: str) -> HTMLResponse:
    cfg = _chat_cfg(tenant_id)
    html = (Path(__file__).parent / "static" / "chat.html").read_text(encoding="utf-8")
    html = html.replace("{{TENANT_ID}}", escape(cfg.id)).replace("{{BUSINESS}}", escape(cfg.name))
    html = html.replace("{{ASSISTANT}}", escape(cfg.assistant_name))
    return HTMLResponse(html)


# --------------------------------------------------------------------------------------
# Twilio inbound: WhatsApp conversations and SMS reply keywords (FR-26)
# --------------------------------------------------------------------------------------


def _twiml(text: str | None = None) -> Response:
    inner = f"<Message>{escape(text)}</Message>" if text else ""
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{inner}</Response>', media_type="application/xml")


@router.post("/messaging/twilio/whatsapp")
async def whatsapp_inbound(form: dict[str, str] = Depends(verify_twilio)) -> Response:
    sender = form.get("From", "").removeprefix("whatsapp:")
    to = form.get("To", "").removeprefix("whatsapp:")
    with session_scope() as s:
        tenant_id = tenant_by_phone(s, to)
        cfg = get_config(s, tenant_id) if tenant_id else None
    if cfg is None or not cfg.channels.whatsapp:
        return _twiml()
    try:
        phone = to_e164(sender, cfg.region)
    except ValueError:
        return _twiml()
    _rate_limit(f"wa:{phone}")
    reply = await run_in_threadpool(run_agent, cfg.id, "whatsapp", phone, form.get("Body", ""), phone)
    return _twiml(reply)


def handle_sms_reply(tenant_id: str, phone: str, body: str, sid: str) -> str:
    """Deterministic SMS keywords: C/YES confirm, X/CANCEL cancel, CALL callback, STOP opt out, START opt in."""
    word = body.strip().upper().split()[0] if body.strip() else ""
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        assert cfg is not None
        caller = s.scalar(select(m.Caller).where(m.Caller.tenant_id == tenant_id, m.Caller.phone == phone))
        if caller is not None:
            caller.phone_verified = True  # they texted from it
        base = {"business": cfg.name, "phone": cfg.business_phone or cfg.phone_number or ""}
        lang = (caller.language if caller else None) or "en"
        if word in ("STOP", "UNSUBSCRIBE", "STOPALL", "END", "QUIT"):
            if caller:
                caller.opted_out = True
                caller.call_opted_out = True
            return "opted_out"  # Twilio itself replies to STOP on most numbers.
        if word in ("START", "UNSTOP"):
            if caller:
                caller.opted_out = False
            return "opted_in"
        if word in ("CALL", "CALLBACK"):
            s.add(m.BusinessMessage(tenant_id=tenant_id, caller_name=(caller.name if caller and caller.name else "Unknown"),
                                    caller_phone=phone, body="Callback requested by text message."))
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_callback_ack", to=phone,
                           dedupe_key=f"reply:{sid}", values={"business": cfg.name}, caller=caller, lang=lang)
            return "callback_requested"
        appt = None
        if caller:
            appt = s.scalar(select(m.Appointment).where(
                m.Appointment.tenant_id == tenant_id, m.Appointment.caller_id == caller.id,
                m.Appointment.status == m.AppointmentStatus.BOOKED, m.Appointment.start_utc > now_utc())
                .order_by(m.Appointment.start_utc))
        if appt is None or caller is None:
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_unknown_reply", to=phone,
                           dedupe_key=f"reply:{sid}", values=base, caller=caller, lang=lang)
            return "no_appointment"
        vals = base | {"service": appt.service.name, "when": speak(appt.start_utc, cfg.tz, lang),
                       "cutoff": cfg.rules.cancellation_cutoff_hours}
        if word in ("C", "Y", "YES", "CONFIRM", "SI", "SÍ"):
            appt.confirmed_at = now_utc()
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_confirm_ack", to=phone,
                           dedupe_key=f"reply:{sid}", values=vals, caller=caller, appointment_id=appt.id, lang=lang)
            return "confirmed"
        if word in ("X", "CANCEL", "N", "NO", "CANCELAR"):
            appt_id = appt.id
        else:
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_unknown_reply", to=phone,
                           dedupe_key=f"reply:{sid}", values=base, caller=caller, lang=lang)
            return "unknown"
    from booking_service.service import ToolContext, cancel_appointment

    res = cancel_appointment(ToolContext(tenant_id=tenant_id, channel="sms", session_id=f"sms-{sid}",
                                         caller_phone=phone), appointment_id=appt_id)
    if res.get("status") == "inside_cutoff":
        with session_scope() as s:
            outbox.enqueue(s, tenant_id=tenant_id, channel="sms", template="sms_cancel_too_late", to=phone,
                           dedupe_key=f"reply:{sid}", values=vals, caller=caller, lang=lang)
        return "too_late"
    return "cancelled" if res.get("status") == "ok" else str(res.get("status"))


@router.post("/messaging/twilio/sms")
async def sms_inbound(form: dict[str, str] = Depends(verify_twilio)) -> Response:
    to, sender = form.get("To", ""), form.get("From", "")
    with session_scope() as s:
        tenant_id = tenant_by_phone(s, to)
        if tenant_id is None:  # SMS may be sent from a separate sms_from number
            for t in s.scalars(select(m.Tenant)):
                if (t.settings or {}).get("sms_from") == to:
                    tenant_id = t.id
        cfg = get_config(s, tenant_id) if tenant_id else None
    if cfg is None:
        return _twiml()
    try:
        phone = to_e164(sender, cfg.region)
    except ValueError:
        return _twiml()
    await run_in_threadpool(handle_sms_reply, cfg.id, phone, form.get("Body", ""), form.get("MessageSid", uuid.uuid4().hex))
    outbox.kick()
    return _twiml()
