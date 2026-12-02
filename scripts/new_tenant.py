"""Scaffold a new tenant from tenants/_template.yaml and validate it.

    python scripts/new_tenant.py acme-dental "Acme Dental" Europe/London --region GB

Then edit tenants/acme-dental.yaml and validate again with --check.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from booking_service.tenant_config import load_yaml  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tenant_id")
    ap.add_argument("name", nargs="?")
    ap.add_argument("timezone", nargs="?")
    ap.add_argument("--region", default="GB")
    ap.add_argument("--check", action="store_true", help="only validate an existing file")
    a = ap.parse_args()
    path = ROOT / "tenants" / f"{a.tenant_id}.yaml"
    if not a.check:
        if path.exists():
            print(f"{path} already exists")
            return 1
        if not (a.name and a.timezone):
            ap.error("name and timezone are required")
        text = (ROOT / "tenants" / "_template.yaml").read_text(encoding="utf-8")
        text = text.replace("id: CHANGE-ME", f"id: {a.tenant_id}").replace("name: CHANGE ME", f"name: {a.name}")
        text = re.sub(r"^timezone: .*$", f"timezone: {a.timezone}", text, flags=re.M)
        text = re.sub(r"^region: .*$", f"region: {a.region}", text, flags=re.M)
        text = text.replace("Bright Smile Dental", a.name)
        path.write_text(text, encoding="utf-8")
        print(f"Created {path}. Edit every value (numbers, hours, services, FAQs, emergency keywords).")
    try:
        cfg = load_yaml(path)
    except Exception as exc:
        print(f"INVALID: {exc}")
        return 2
    print(f"OK: {cfg.name} ({cfg.timezone}), {len(cfg.services)} services, {len(cfg.providers)} providers, "
          f"{len(cfg.faqs)} FAQs, AI number {cfg.phone_number}, fallback {cfg.business_phone}")
    if cfg.business_phone is None:
        print("WARNING: business_phone is empty, so calls cannot be forwarded when the system fails (NFR-04).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
