"""Voice platform adapter (NFR-22): outbound calls, live-call control, data deletion.

Vapi is the implementation; `SimulatedVoice` is used when VAPI_API_KEY is not set, so the
whole outbound flow can be exercised locally. Endpoint shapes follow docs.vapi.ai (Dec 2026):
POST /call, DELETE /call/{id}, and the live-call control URL accepting {"type": "say"}.
Verify them with one real call before relying on them.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Protocol

from booking_service.adapters.http import request
from booking_service.settings import get_settings

log = logging.getLogger(__name__)


class VoicePlatform(Protocol):
    name: str

    def place_call(self, phone_number_id: str, to: str, assistant: dict[str, Any],
                   metadata: dict[str, Any]) -> tuple[str, str]: ...  # (provider call id, status)

    def delete_call_data(self, call_id: str) -> None: ...

    def say(self, control_url: str, text: str) -> None: ...


class VapiPlatform:
    name = "vapi"
    BASE = "https://api.vapi.ai"

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {get_settings().vapi_api_key}"}

    def place_call(self, phone_number_id, to, assistant, metadata):  # type: ignore[no-untyped-def]
        body = {"phoneNumberId": phone_number_id, "customer": {"number": to},
                "assistant": assistant | {"metadata": {**assistant.get("metadata", {}), **metadata}}}
        resp = request("POST", f"{self.BASE}/call", headers=self._h(), json=body, idempotent=False)
        return str(resp.json().get("id")), "placed"

    def delete_call_data(self, call_id):  # type: ignore[no-untyped-def]
        request("DELETE", f"{self.BASE}/call/{call_id}", headers=self._h())

    def say(self, control_url, text):  # type: ignore[no-untyped-def]
        request("POST", control_url, json={"type": "say", "content": text}, retries=0, timeout=3)


class SimulatedVoice:
    name = "simulated"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.said: list[tuple[str, str]] = []
        self.fail = False

    def place_call(self, phone_number_id, to, assistant, metadata):  # type: ignore[no-untyped-def]
        if self.fail:
            from booking_service.adapters.http import ExternalError

            raise ExternalError("voice platform down (simulated)")
        cid = f"simcall-{uuid.uuid4().hex[:10]}"
        self.calls.append({"id": cid, "to": to, "assistant": assistant, "metadata": metadata})
        log.info("SIMULATED outbound call %s", cid)
        return cid, "simulated"

    def delete_call_data(self, call_id):  # type: ignore[no-untyped-def]
        self.deleted.append(call_id)

    def say(self, control_url, text):  # type: ignore[no-untyped-def]
        self.said.append((control_url, text))


_override: VoicePlatform | None = None
_sim = SimulatedVoice()


def register(platform: VoicePlatform | None) -> None:
    global _override
    _override = platform


def get_platform() -> VoicePlatform:
    if _override is not None:
        return _override
    return VapiPlatform() if get_settings().vapi_api_key else _sim
