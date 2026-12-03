"""Vapi voice integration: per-tenant assistant, tool-call webhooks, transfers, live emergency
check, end-of-call reports.

Request/response shapes follow docs.vapi.ai (server URL events, custom tools, transfer call).
Fields whose location the docs leave open (caller number, dialled number) are read from every
documented place; see `_caller_number` and `_dialled_number`.

Transfers: the assistant's transferCall tool has no fixed destination, so Vapi asks us
(`transfer-destination-request`) and we answer from the tenant's rules: the number approved by
transfer_to_human for this call, else the transfer number during staffed hours, else refuse
(the assistant then offers to take a message). FR-29, FR-30, FR-31.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from booking_service import calls, rules
from booking_service import models as m
from booking_service.adapters import voice as voice_platform
from booking_service.db import session_scope
from booking_service.prompts import build_system_prompt, first_message, tool_specs_for
from booking_service.security import verify_vapi
from booking_service.service import ToolContext, call_tool, lookup_caller
from booking_service.settings import get_settings
from booking_service.tenant_config import TenantConfig, get_config, load_dir, tenant_by_phone, to_e164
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


def build_assistant(cfg: TenantConfig, caller: dict | None = None, purpose: str | None = None,
                    opening: str | None = None, purpose_detail: str = "") -> dict[str, Any]:
    """Assistant for an inbound call (assistant-request) or an outbound reminder/recall call."""
    tools: list[dict[str, Any]] = []
    fillers = {"check_availability": "Let me check that for you.", "book_appointment": "One moment while I book that.",
               "reschedule_appointment": "One moment.", "cancel_appointment": "One moment.",
               "find_appointments": "Let me look that up."}
    for spec in tool_specs_for(cfg, "voice", purpose):
        tools.append({
            "type": "function",
            "function": {"name": spec["name"], "description": spec["description"], "parameters": spec["parameters"]},
            "server": _server(cfg.id),
            "messages": [{"type": "request-start", "content": fillers.get(spec["name"], "")},
                         {"type": "request-failed",
                          "content": "Sorry, I'm having trouble with our system. I can take a message or transfer you."}],
        })
    # No fixed destination: Vapi asks us where to transfer, and we apply staffed hours (FR-30).
    tools.append({"type": "transferCall",
                  "messages": [{"type": "request-failed", "role": "system",
                                "content": "The transfer was refused because nobody is available. Offer to take a "
                                           "message instead."}]})
    tools.append({"type": "endCall"})
    assistant: dict[str, Any] = {
        "name": f"{cfg.assistant_name} - {cfg.name}"[:40],
        "firstMessage": opening or first_message(cfg, caller),
        "model": {
            "provider": cfg.voice.model_provider,
            "model": cfg.voice.model,
            "temperature": 0.3,
            "messages": [{"role": "system",
                          "content": build_system_prompt(cfg, "voice", caller, purpose, purpose_detail)}],
            "tools": tools,
        },
        "voice": {"provider": cfg.voice.provider, "voiceId": cfg.voice.voice_id},
        "server": _server(cfg.id),
        "serverMessages": ["tool-calls", "end-of-call-report", "transfer-destination-request", "transcript"],
        "silenceTimeoutSeconds": cfg.voice.silence_timeout_s,
        "maxDurationSeconds": cfg.voice.max_duration_s,
        # FR-05: re-ask twice, then the call ends on silence and a text offers a callback (FR-27).
        "messagePlan": {"idleMessages": ["Are you still there?",
                                         "Sorry, I'm having trouble hearing you. If we get cut off, we'll text you "
                                         "so you can call us back."],
                        "idleMessageMaxSpokenCount": 2, "idleTimeoutSeconds": 8},
        "endCallMessage": f"Thanks for calling {cfg.name}. Goodbye.",
        "artifactPlan": {"recordingEnabled": bool(cfg.recording_notice)},
        "metadata": {"tenant_id": cfg.id, **({"purpose": purpose} if purpose else {})},
    }
    if cfg.voice.transcriber:
        assistant["transcriber"] = cfg.voice.transcriber
    assistant.update(cfg.voice.extra)
    return assistant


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
        try:
            with session_scope() as s:
                return tenant_by_phone(s, num)
        except Exception:
            log.exception("tenant lookup failed; trying tenant files")
            yaml_cfg = _yaml_tenant(num)
            return yaml_cfg.id if yaml_cfg else None
    return None


def _yaml_tenant(dialled: str | None) -> TenantConfig | None:
    """Last resort when the database is down: find the tenant in the YAML files on disk."""
    if not dialled:
        return None
    try:
        for cfg in load_dir(Path(get_settings().tenants_dir)):
            if cfg.phone_number == dialled:
                return cfg
    except Exception:
        log.exception("could not read tenant files")
    return None


def _normalise(cfg: TenantConfig | None, raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return to_e164(raw, cfg.region if cfg else "GB")
    except ValueError:
        return None


def _forward(cfg: TenantConfig | None, reason: str) -> JSONResponse:
    """Send the call to the business line (NFR-04)."""
    if cfg is None or not cfg.business_phone:
        return JSONResponse({"error": "Sorry, we can't take your call right now. Please try again later."})
    try:
        with session_scope() as s:
            s.add(m.AuditLog(tenant_id=cfg.id, actor="voice", action="fallback_forward", payload={"reason": reason}))
    except Exception:
        log.exception("could not record the fallback (database down?)")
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
        if cfg is None:  # database down before we read the tenant: use the files on disk
            cfg = _yaml_tenant(_dialled_number(msg))
            if cfg is not None and tenant_id and cfg.id != tenant_id:
                cfg = None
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
    call_id = str(_get(msg, "call", "id") or "")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        call = s.get(m.Call, call_id) if call_id else None
        approved = call.transfer_to if call is not None and call.tenant_id == tenant_id else None
    if approved:
        number = approved
    elif cfg and cfg.transfer_number and rules.is_staffed(cfg, now_utc()):
        number = cfg.transfer_number
    else:
        return JSONResponse({"error": "The team isn't available right now. Offer to take a message."})
    return JSONResponse({"destination": {"type": "number", "number": number},
                         "message": {"type": "request-start", "message": "Putting you through now."}})


def handle_transcript(msg: dict, tenant_id: str) -> JSONResponse:
    """Deterministic emergency check on what the caller actually said (FR-31, voice)."""
    if msg.get("role") != "user" or msg.get("transcriptType") not in (None, "final"):
        return JSONResponse({"ok": True})
    text = str(msg.get("transcript") or "").lower()
    call_id = str(_get(msg, "call", "id") or "")
    with session_scope() as s:
        cfg = get_config(s, tenant_id)
        if cfg is None or not any(k.lower() in text for k in cfg.emergency_keywords):
            return JSONResponse({"ok": True})
        call = s.get(m.Call, call_id) if call_id else None
        if call is not None and call.emergency_handled:
            return JSONResponse({"ok": True})
        if call is not None:
            call.emergency_handled = True
        s.add(m.ToolInvocation(tenant_id=tenant_id, call_id=call_id or None, tool="emergency_guard",
                               args={"matched": True}, status="ok", result_code="emergency", latency_ms=0))
        message = cfg.emergency_message.strip()
    control_url = _get(msg, "call", "monitor", "controlUrl")
    if control_url:
        try:
            voice_platform.get_platform().say(str(control_url), message)
        except Exception:
            log.exception("could not speak the emergency message into the call")
    return JSONResponse({"ok": True})


async def _dispatch(request: Request, body: bytes, path_tenant: str | None) -> JSONResponse:
    t0 = time.perf_counter()
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    msg = payload.get("message") or {}
    mtype = msg.get("type", "")
    from starlette.concurrency import run_in_threadpool

    tenant_id = await run_in_threadpool(_resolve_tenant, msg, path_tenant)
    if mtype == "assistant-request":
        resp = await run_in_threadpool(handle_assistant_request, msg, tenant_id)
    elif tenant_id is None:
        resp = JSONResponse({"error": "unknown tenant"}, status_code=200)
    elif mtype == "tool-calls":
        resp = await run_in_threadpool(handle_tool_calls, msg, tenant_id)
    elif mtype == "transfer-destination-request":
        resp = await run_in_threadpool(handle_transfer_destination, msg, tenant_id)
    elif mtype == "transcript":
        resp = await run_in_threadpool(handle_transcript, msg, tenant_id)
    elif mtype == "end-of-call-report":
        await run_in_threadpool(calls.end_call, tenant_id, msg)
        resp = JSONResponse({"ok": True})
    else:
        resp = JSONResponse({"ok": True})
    if mtype != "transcript":
        log.info("vapi %s for %s in %d ms", mtype, tenant_id, (time.perf_counter() - t0) * 1000)
    return resp


@router.post("")
async def vapi_webhook(request: Request, body: bytes = Depends(verify_vapi)) -> JSONResponse:
    """Phone-number level server URL: the tenant is resolved from the dialled number."""
    return await _dispatch(request, body, None)


@router.post("/{tenant_id}")
async def vapi_tenant_webhook(tenant_id: str, request: Request, body: bytes = Depends(verify_vapi)) -> JSONResponse:
    return await _dispatch(request, body, tenant_id)
