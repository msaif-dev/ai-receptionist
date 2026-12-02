"""Vapi voice integration: per-tenant assistant, tool-call webhooks, transfers, end-of-call reports.

Request/response shapes follow docs.vapi.ai (server URL events, custom tools, transfer call).
Fields whose location the docs leave open (caller number, dialled number) are read from every
documented place; see `_caller_number` and `_dialled_number`.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from booking_service import calls, rules
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.prompts import TOOL_SPECS, build_system_prompt, first_message
from booking_service.security import verify_vapi
from booking_service.service import ToolContext, call_tool, lookup_caller
from booking_service.settings import get_settings
from booking_service.tenant_config import TenantConfig, get_config, tenant_by_phone, to_e164
from booking_service.timeutil import now_utc

log = logging.getLogger(__name__)
router = APIRouter(prefix="/voice/vapi", tags=["voice"])


def server_url(tenant_id: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/voice/vapi/{tenant_id}"


def _server(tenant_id: str) -> dict[str, Any]:
    srv: dict[str, Any] = {"url": server_url(tenant_id), "timeoutSeconds": 10}
    secret = get_settings().vapi_secret
    if secret:
        srv["headers"] = {"X-Vapi-Secret": secret}
    return srv


def build_assistant(cfg: TenantConfig, caller: dict | None = None) -> dict[str, Any]:
    """Transient assistant returned for an inbound call (assistant-request)."""
    tools: list[dict[str, Any]] = []
    fillers = {"check_availability": "Let me check that for you.", "book_appointment": "One moment while I book that.",
               "reschedule_appointment": "One moment.", "cancel_appointment": "One moment.",
               "find_appointments": "Let me look that up."}
    for spec in TOOL_SPECS:
        tool: dict[str, Any] = {
            "type": "function",
            "function": {"name": spec["name"], "description": spec["description"], "parameters": spec["parameters"]},
            "server": _server(cfg.id),
            "messages": [{"type": "request-start", "content": fillers.get(spec["name"], "")},
                         {"type": "request-failed",
                          "content": "Sorry, I'm having trouble with our system. I can take a message or transfer you."}],
        }
        tools.append(tool)
    if cfg.transfer_number:
        tools.append({"type": "transferCall", "destinations": [{
            "type": "number", "number": cfg.transfer_number,
            "description": "The business's front desk", "message": "Putting you through now, please hold."}]})
    tools.append({"type": "endCall"})
    return {
        "name": f"{cfg.assistant_name} - {cfg.name}"[:40],
        "firstMessage": first_message(cfg, caller),
        "model": {
            "provider": cfg.voice.model_provider,
            "model": cfg.voice.model,
            "temperature": 0.3,
            "messages": [{"role": "system", "content": build_system_prompt(cfg, "voice", caller)}],
            "tools": tools,
        },
        "voice": {"provider": cfg.voice.provider, "voiceId": cfg.voice.voice_id},
        "server": _server(cfg.id),
        "serverMessages": ["tool-calls", "end-of-call-report", "transfer-destination-request"],
        "silenceTimeoutSeconds": cfg.voice.silence_timeout_s,
        "maxDurationSeconds": cfg.voice.max_duration_s,
        "messagePlan": {"idleMessages": ["Are you still there?", "Sorry, I didn't catch that. Could you say it again?"],
                        "idleMessageMaxSpokenCount": 2, "idleTimeoutSeconds": 8},
        "endCallMessage": f"Thanks for calling {cfg.name}. Goodbye.",
        "artifactPlan": {"recordingEnabled": bool(cfg.recording_notice)},
        "metadata": {"tenant_id": cfg.id},
    }


# --------------------------------------------------------------------------------------
# Payload helpers
# --------------------------------------------------------------------------------------


def _get(d: dict, *path: str) -> Any:
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _caller_number(msg: dict) -> str | None:
    return (_get(msg, "customer", "number") or _get(msg, "call", "customer", "number"))


def _dialled_number(msg: dict) -> str | None:
    return (_get(msg, "phoneNumber", "number") or _get(msg, "call", "phoneNumber", "number")
            or _get(msg, "call", "phoneNumberNumber"))


def _resolve_tenant(msg: dict, path_tenant: str | None) -> str | None:
    if path_tenant:
        return path_tenant
    tid = _get(msg, "assistant", "metadata", "tenant_id") or _get(msg, "call", "assistant", "metadata", "tenant_id")
    if tid:
        return str(tid)
    num = _dialled_number(msg)
    if num:
        with session_scope() as s:
            return tenant_by_phone(s, num)
    return None


def _normalise(cfg: TenantConfig, raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return to_e164(raw, cfg.region)
    except ValueError:
        return None


def _forward(cfg: TenantConfig | None, reason: str) -> JSONResponse:
    """Send the call to the business line (NFR-04)."""
    if cfg is None or not cfg.business_phone:
        return JSONResponse({"error": "Sorry, we can't take your call right now. Please try again later."})
    with session_scope() as s:
        s.add(m.AuditLog(tenant_id=cfg.id, actor="voice", action="fallback_forward", payload={"reason": reason}))
    return JSONResponse({"destination": {"type": "number", "number": cfg.business_phone,
                                         "message": "Please hold while I connect you."}})


# --------------------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------------------


def handle_assistant_request(msg: dict, tenant_id: str | None) -> JSONResponse:
    cfg = None
    try:
        if tenant_id is None:
            return JSONResponse({"error": "Sorry, this number is not in service."})
        with session_scope() as s:
            cfg = get_config(s, tenant_id)
        if cfg is None:
            return JSONResponse({"error": "Sorry, this number is not in service."})
        if cfg.status != "active":
            return _forward(cfg, "tenant paused")
        if cfg.minutes_cap and calls.minutes_this_month(cfg.id) >= cfg.minutes_cap:
            return _forward(cfg, "minutes cap reached")
        caller_phone = _normalise(cfg, _caller_number(msg))
        call_id = _get(msg, "call", "id")
        if call_id:
            calls.start_call(cfg.id, str(call_id), caller_phone)
        caller = lookup_caller(cfg.id, caller_phone)
        return JSONResponse({"assistant": build_assistant(cfg, caller)})
    except Exception as exc:
        log.exception("assistant-request failed")
        return _forward(cfg, f"assistant-request error: {type(exc).__name__}")


def handle_tool_calls(msg: dict, tenant_id: str) -> JSONResponse:
    call_id = str(_get(msg, "call", "id") or "")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    results = []
    caller_phone = _normalise(cfg, _caller_number(msg)) if cfg else None
    if caller_phone is None and call_id:
        caller_phone = calls.call_phone(call_id)
    items = msg.get("toolCallList") or [tw.get("toolCall", {}) for tw in msg.get("toolWithToolCallList") or []]
    for item in items:
        fn = item.get("function") or {}
        name = fn.get("name") or item.get("name") or ""
        args = fn.get("arguments", item.get("arguments", {})) or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        ctx = ToolContext(tenant_id=tenant_id, channel="voice", session_id=call_id or None,
                          caller_phone=caller_phone, request_id=item.get("id"))
        result = call_tool(ctx, name, args)
        results.append({"name": name, "toolCallId": item.get("id"), "result": json.dumps(result, ensure_ascii=False)})
    return JSONResponse({"results": results})


def handle_transfer_destination(msg: dict, tenant_id: str) -> JSONResponse:
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
    if cfg and cfg.transfer_number and rules.is_staffed(cfg, now_utc()):
        return JSONResponse({"destination": {"type": "number", "number": cfg.transfer_number},
                             "message": {"type": "request-start", "message": "Putting you through now."}})
    return JSONResponse({"error": "The team isn't available right now. Offer to take a message."})


async def _dispatch(request: Request, body: bytes, path_tenant: str | None) -> JSONResponse:
    t0 = time.perf_counter()
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    msg = payload.get("message") or {}
    mtype = msg.get("type", "")
    tenant_id = _resolve_tenant(msg, path_tenant)
    from starlette.concurrency import run_in_threadpool

    if mtype == "assistant-request":
        resp = await run_in_threadpool(handle_assistant_request, msg, tenant_id)
    elif tenant_id is None:
        resp = JSONResponse({"error": "unknown tenant"}, status_code=200)
    elif mtype == "tool-calls":
        resp = await run_in_threadpool(handle_tool_calls, msg, tenant_id)
    elif mtype == "transfer-destination-request":
        resp = await run_in_threadpool(handle_transfer_destination, msg, tenant_id)
    elif mtype == "end-of-call-report":
        await run_in_threadpool(calls.end_call, tenant_id, msg)
        resp = JSONResponse({"ok": True})
    else:
        resp = JSONResponse({"ok": True})
    log.info("vapi %s for %s in %d ms", mtype, tenant_id, (time.perf_counter() - t0) * 1000)
    return resp


@router.post("")
async def vapi_webhook(request: Request, body: bytes = Depends(verify_vapi)) -> JSONResponse:
    """Phone-number level server URL: the tenant is resolved from the dialled number."""
    return await _dispatch(request, body, None)


@router.post("/{tenant_id}")
async def vapi_tenant_webhook(tenant_id: str, request: Request, body: bytes = Depends(verify_vapi)) -> JSONResponse:
    return await _dispatch(request, body, tenant_id)
