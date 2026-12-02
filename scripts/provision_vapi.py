"""Point a Vapi phone number at this server, with fallback forwarding to the business line.

    python scripts/provision_vapi.py demo-dental --phone-number-id <vapi phone number id>          # dry run
    python scripts/provision_vapi.py demo-dental --phone-number-id <id> --apply                    # PATCH via API

Needs VAPI_API_KEY, PUBLIC_BASE_URL (https) and VAPI_SECRET in the environment / .env.

What it sets on the Vapi phone number:
  * no fixed assistant, so every inbound call sends `assistant-request` to our server, which builds
    the tenant's assistant (greeting, returning-caller name, tools, transfer number);
  * server.url = <PUBLIC_BASE_URL>/voice/vapi;
  * fallbackDestination = the tenant's business_phone, so callers reach a person if our server
    fails or times out (NFR-04).

Field names follow docs.vapi.ai as of December 2026. Check the PATCH response, and place one
test call, before relying on it.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
load_dotenv(ROOT / ".env")

from booking_service.settings import get_settings  # noqa: E402
from booking_service.tenant_config import load_yaml  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tenant_id")
    ap.add_argument("--phone-number-id", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    s = get_settings()
    cfg = load_yaml(ROOT / "tenants" / f"{a.tenant_id}.yaml")
    if not s.public_base_url.startswith("https://"):
        print("PUBLIC_BASE_URL must be https:// (use the cloudflared tunnel for testing).")
        return 2
    server: dict = {"url": f"{s.public_base_url.rstrip('/')}/voice/vapi", "timeoutSeconds": 10}
    if s.vapi_secret:
        server["headers"] = {"X-Vapi-Secret": s.vapi_secret}
    body = {"assistantId": None, "server": server}
    if cfg.business_phone:
        body["fallbackDestination"] = {"type": "number", "number": cfg.business_phone,
                                       "message": "Please hold while I connect you."}
    else:
        print("WARNING: tenant has no business_phone, so there is no fallback forwarding.")
    print(json.dumps(body, indent=2).replace(s.vapi_secret or "\x00", "***"))
    if not a.apply:
        print("\nDry run. Re-run with --apply to PATCH the phone number.")
        return 0
    if not s.vapi_api_key:
        print("VAPI_API_KEY is not set.")
        return 2
    r = httpx.patch(f"https://api.vapi.ai/phone-number/{a.phone_number_id}", json=body,
                    headers={"Authorization": f"Bearer {s.vapi_api_key}"}, timeout=15)
    print(r.status_code, r.text[:1000])
    return 0 if r.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
