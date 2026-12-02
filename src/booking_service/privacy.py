"""Masking of personal data in logs and stored tool arguments (NFR-13, D17)."""

from __future__ import annotations

import logging
import re
from typing import Any

_PHONE = re.compile(r"(?<![\w-])\+?\d[\d\s().-]{6,}\d(?![\w-])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_SENSITIVE_KEYS = {"caller_name", "name", "caller_phone", "phone", "email", "notes", "message", "body",
                   "to", "to_address", "transcript", "number"}


def mask_phone(p: str) -> str:
    digits = re.sub(r"\D", "", p)
    return f"***{digits[-3:]}" if len(digits) >= 3 else "***"


def mask_text(text: str) -> str:
    text = _EMAIL.sub(lambda mo: mo.group(0)[0] + "***@***", text)
    return _PHONE.sub(lambda mo: mask_phone(mo.group(0)), text)


def mask_value(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key in ("caller_phone", "phone", "to", "to_address", "number") and isinstance(value, str):
        return mask_text(value) if "@" in value else mask_phone(value)
    if key in ("caller_name", "name") and isinstance(value, str):
        return (value[:1] + "***") if value else value
    if key in _SENSITIVE_KEYS and isinstance(value, str):
        return f"<{len(value)} chars>"
    return value


def mask_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (mask_dict(v) if isinstance(v, dict) else mask_value(k, v)) for k, v in (d or {}).items()}


class PiiMaskingFilter(logging.Filter):
    """Mask phone numbers and emails in every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return True
        record.msg = mask_text(msg)
        record.args = ()
        return True


def configure_logging(level: str = "INFO", mask: bool = True) -> None:
    root = logging.getLogger()
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(stream)
    root.setLevel(level.upper())
    for h in root.handlers:
        if mask and not any(isinstance(f, PiiMaskingFilter) for f in h.filters):
            h.addFilter(PiiMaskingFilter())
