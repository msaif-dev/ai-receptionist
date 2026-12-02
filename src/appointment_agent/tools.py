"""LangChain tools that call the booking service in-process.

The tenant, channel, session and verified phone come from the run config, never from the
model's arguments (NFR-11, NFR-12).
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool

from appointment_agent.configuration import Configuration
from booking_service.prompts import TOOL_SPECS
from booking_service.service import ToolContext, call_tool


def context_from_config(config: RunnableConfig) -> ToolContext:
    c = Configuration.from_runnable_config(config)
    thread = c.thread_id or (config.get("configurable") or {}).get("thread_id")
    return ToolContext(tenant_id=c.tenant_id, channel=c.channel, session_id=thread, caller_phone=c.caller_phone)


def _make(spec: dict[str, Any]) -> StructuredTool:
    name = spec["name"]

    def run(config: RunnableConfig, **kwargs: Any) -> str:
        return json.dumps(call_tool(context_from_config(config), name, kwargs), ensure_ascii=False)

    return StructuredTool.from_function(func=run, name=name, description=spec["description"],
                                        args_schema=spec["parameters"])


TOOLS: list[StructuredTool] = [_make(s) for s in TOOL_SPECS]
