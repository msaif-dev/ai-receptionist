"""Run configuration for the text agent and model loading with a fallback (fixes D12)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, fields
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable, RunnableConfig, ensure_config

from booking_service.settings import get_settings

log = logging.getLogger(__name__)


@dataclass(kw_only=True)
class Configuration:
    """Values passed in `config["configurable"]`. Set by the transport, never by the model."""

    tenant_id: str = "demo-dental"
    channel: str = "chat"  # chat | whatsapp
    caller_phone: str | None = None  # verified sender number (WhatsApp), else None
    thread_id: str | None = None

    @classmethod
    def from_runnable_config(cls, config: RunnableConfig | None = None) -> Configuration:
        configurable = ensure_config(config).get("configurable") or {}
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in configurable.items() if k in names})


class ModelUnavailable(RuntimeError):
    pass


def _init(name: str) -> BaseChatModel:
    from langchain.chat_models import init_chat_model

    provider, _, model = name.partition(":")
    if not model:
        raise ValueError(f"model must be 'provider:model', got {name!r}")
    return init_chat_model(model, model_provider=provider, temperature=get_settings().agent_temperature,
                           timeout=20, max_retries=1)


_cache: dict[tuple, Runnable] = {}


def load_model(tools: list[Any], primary: str | None = None, fallback: str | None = None) -> Runnable:
    """Primary model with tools bound, falling back to the second model on any error.

    `primary` / `fallback` are a tenant's own choice (section 5.2); otherwise AGENT_MODEL and
    AGENT_FALLBACK_MODEL apply.
    """
    s = get_settings()
    first, second = primary or s.agent_model, fallback or s.agent_fallback_model
    key = (first, second, tuple(t.name for t in tools))
    if key in _cache:
        return _cache[key]
    models = []
    for name in (first, second):
        if not name:
            continue
        try:
            models.append(_init(name).bind_tools(tools))
        except Exception as exc:  # missing package or API key
            log.warning("model %s unavailable: %s", name, exc)
    if not models:
        raise ModelUnavailable("No chat model could be loaded. Set AGENT_MODEL and the provider's API key.")
    runnable = models[0].with_fallbacks(models[1:]) if len(models) > 1 else models[0]
    _cache[key] = runnable
    return runnable
