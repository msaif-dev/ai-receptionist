"""Simulate a full Vapi phone call against a running server, without Vapi or a phone.

    python scripts/simulate_call.py                       # book, using http://localhost:8000
    python scripts/simulate_call.py --flow cancel --caller +447911123456
    python scripts/simulate_call.py --base https://xyz.trycloudflare.com --flow all

Sends the same webhook messages Vapi sends (assistant-request, tool-calls, end-of-call-report),
with X-Vapi-Secret from .env, and prints what the assistant would hear back.
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


class Call:
    def __init__(self, base: str, number: str, caller: str) -> None:
        self.base, self.number, self.caller = base.rstrip("/"), number, caller
        self.id = f"sim-{uuid.uuid4().hex[:10]}"
        self.started = datetime.now(UTC)
        self.h = {"X-Vapi-Secret": os.environ.get("VAPI_SECRET", "")}
        self.tenant: str | None = None

    def post(self, message: dict, path: str = "/voice/vapi") -> dict:
        r = httpx.post(self.base + path, json={"message": message}, headers=self.h, timeout=20)
        r.raise_for_status()
        return r.json()

    def start(self) -> dict:
        out = self.post({"type": "assistant-request", "call": {"id": self.id, "customer": {"number": self.caller}},
                         "phoneNumber": {"number": self.number}, "customer": {"number": self.caller}})
        if "assistant" in out:
            self.tenant = out["assistant"]["metadata"]["tenant_id"]
            print(f"AI: {out['assistant']['firstMessage']}")
        else:
            print("Call not answered by the AI:", out)
        return out

    def tool(self, name: str, **args: object) -> dict:
        tc = {"id": f"tc-{uuid.uuid4().hex[:6]}", "type": "function", "function": {"name": name, "arguments": args}}
        out = self.post({"type": "tool-calls", "call": {"id": self.id}, "customer": {"number": self.caller},
                         "toolCallList": [tc]}, f"/voice/vapi/{self.tenant}")
        result = json.loads(out["results"][0]["result"])
        print(f"  [{name}] -> {result.get('status')}: {result.get('message') or result.get('answer', '')}")
        return result

    def end(self, seconds: int = 95) -> None:
        self.post({"type": "end-of-call-report", "endedReason": "assistant-ended-call",
                   "startedAt": self.started.isoformat(), "endedAt": (self.started + timedelta(seconds=seconds)).isoformat(),
                   "cost": round(seconds / 60 * 0.11, 3), "call": {"id": self.id}, "customer": {"number": self.caller},
                   "artifact": {"transcript": "(simulated call)"}, "analysis": {"summary": "Simulated call."}},
                  f"/voice/vapi/{self.tenant}")
        print(f"Call {self.id} ended; see /dashboard/t/{self.tenant}/calls/{self.id}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--number", default="+442079460100", help="the AI number that was dialled (tenant)")
    ap.add_argument("--caller", default="+447911123456")
    ap.add_argument("--flow", choices=["book", "reschedule", "cancel", "question", "transfer", "missed", "all"],
                    default="book")
    a = ap.parse_args()
    flows = ["book", "question", "reschedule", "cancel", "transfer", "missed"] if a.flow == "all" else [a.flow]
    for flow in flows:
        print(f"\n=== {flow} ===")
        c = Call(a.base, a.number, a.caller)
        if "assistant" not in c.start():
            return 1
        if flow == "missed":
            c.end(seconds=5)
            continue
        if flow == "book":
            av = c.tool("check_availability", service="check-up", date_from=str(datetime.now(UTC).date() + timedelta(days=1)),
                        preferred_time="morning")
            if av.get("slots"):
                c.tool("book_appointment", service="check-up", start=av["slots"][0]["start"], caller_name="Jane Doe",
                       caller_confirmed=True)
        elif flow == "question":
            c.tool("get_business_info", topic="is there parking")
            c.tool("get_business_info", topic="do you sell gift vouchers")
        elif flow in ("reschedule", "cancel"):
            found = c.tool("find_appointments")
            if not found.get("appointments"):
                print("  (no appointment: run --flow book first)")
            elif flow == "cancel":
                c.tool("cancel_appointment", appointment_id=found["appointments"][0]["appointment_id"],
                       caller_confirmed=True)
            else:
                appt = found["appointments"][0]
                day = datetime.fromisoformat(appt["start"]).date() + timedelta(days=1)
                av = c.tool("check_availability", service=appt["service"], date=str(day))
                if av.get("slots"):
                    c.tool("reschedule_appointment", appointment_id=appt["appointment_id"], new_start=av["slots"][0]["start"],
                           caller_confirmed=True)
        elif flow == "transfer":
            c.tool("transfer_to_human", reason="caller asked for a person")
        c.end()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
