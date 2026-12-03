"""Text agent graph (web chat and WhatsApp).

    START -> guard --(emergency keyword)--> END
                  \\-> agent <-> tools
                         \\-> END

* `guard` answers emergency keywords deterministically, before any model call (FR-31).
* `tools` is a single ToolNode, so every tool call in a turn gets a result (fixes D5).
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from appointment_agent.configuration import Configuration, ModelUnavailable, load_model
from appointment_agent.tools import TOOLS, context_from_config
from booking_service import models as m
from booking_service.db import session_scope
from booking_service.prompts import build_system_prompt, tool_specs_for
from booking_service.service import call_tool, lookup_caller
from booking_service.tenant_config import get_config

MAX_HISTORY = 40


class AgentState(MessagesState):
    pass


def _text(msg: BaseMessage) -> str:
    c = msg.content
    if isinstance(c, str):
        return c
    return " ".join(p if isinstance(p, str) else str(p.get("text", "")) for p in c)


def _cfg(config: RunnableConfig):  # type: ignore[no-untyped-def]
    c = Configuration.from_runnable_config(config)
    with session_scope() as s:
        cfg = get_config(s, c.tenant_id)
    if cfg is None:
        raise ValueError(f"unknown tenant {c.tenant_id!r}")
    return c, cfg


def guard(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    last = state["messages"][-1] if state["messages"] else None
    if not isinstance(last, HumanMessage):
        return {}
    _, cfg = _cfg(config)
    text = _text(last).lower()
    if any(k.lower() in text for k in cfg.emergency_keywords):
        # Record the emergency against the conversation and check whether a transfer is possible.
        res = call_tool(context_from_config(config), "transfer_to_human", {"reason": "emergency"})
        extra = (" Please call us now so the team can help." if res.get("action") == "transfer"
                 else " Our team isn't available right now, so please contact emergency services.")
        return {"messages": [AIMessage(content=cfg.emergency_message.strip() + extra, name="guard")]}
    return {}


def route_after_guard(state: AgentState) -> Literal["agent", "__end__"]:
    last = state["messages"][-1]
    return "__end__" if isinstance(last, AIMessage) and last.name == "guard" else "agent"


def _history(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Keep the recent history, starting at a human turn so no tool message is orphaned."""
    if len(messages) <= MAX_HISTORY:
        return list(messages)
    tail = list(messages[-MAX_HISTORY:])
    for i, msg in enumerate(tail):
        if isinstance(msg, HumanMessage):
            return tail[i:]
    return tail


def agent(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    c, cfg = _cfg(config)
    caller = lookup_caller(cfg.id, c.caller_phone) if c.caller_phone else None
    system = SystemMessage(content=build_system_prompt(cfg, c.channel, caller))
    allowed = {spec["name"] for spec in tool_specs_for(cfg, c.channel)}
    t0 = time.perf_counter()
    try:
        model = load_model([t for t in TOOLS if t.name in allowed], cfg.agent_model, cfg.agent_fallback_model)
        response = model.invoke([system, *_history(state["messages"])], config)
        _record_model_latency(cfg.id, config, t0, "ok")
    except ModelUnavailable:
        response = AIMessage(content="Sorry, our assistant is unavailable right now. Please call us on "
                                     f"{cfg.business_phone or cfg.phone_number}.")
    except Exception:
        _record_model_latency(cfg.id, config, t0, "error")
        response = AIMessage(content="Sorry, I'm having a technical problem. Please try again in a moment, or call "
                                     f"{cfg.business_phone or cfg.phone_number}.")
    return {"messages": [response]}


def _record_model_latency(tenant_id: str, config: RunnableConfig, t0: float, status: str) -> None:
    """Per-step latency for the model, next to the tool timings (NFR-15)."""
    try:
        thread = (config.get("configurable") or {}).get("thread_id")
        with session_scope() as s:
            s.add(m.ToolInvocation(tenant_id=tenant_id, call_id=thread, tool="model_turn", args={}, status=status,
                                   result_code=status, latency_ms=int((time.perf_counter() - t0) * 1000)))
    except Exception:  # pragma: no cover
        pass


def route_after_agent(state: AgentState) -> Literal["tools", "__end__"]:
    last = state["messages"][-1]
    return "tools" if isinstance(last, AIMessage) and last.tool_calls else "__end__"


def build_graph(checkpointer: Any = None):  # type: ignore[no-untyped-def]
    builder = StateGraph(AgentState)
    builder.add_node("guard", guard)
    builder.add_node("agent", agent)
    builder.add_node("tools", ToolNode(TOOLS, handle_tool_errors=True))
    builder.add_edge(START, "guard")
    builder.add_conditional_edges("guard", route_after_guard, ["agent", END])
    builder.add_conditional_edges("agent", route_after_agent, ["tools", END])
    builder.add_edge("tools", "agent")
    graph = builder.compile(checkpointer=checkpointer)
    graph.name = "appointment_agent"
    return graph


# Exported for `langgraph dev` / LangGraph Studio (the platform supplies the checkpointer).
appointment_agent_graph = build_graph()
