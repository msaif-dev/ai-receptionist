"""Fixed message templates. The model never writes a message body or picks a destination (NFR-12)."""

from __future__ import annotations

import re
from string import Formatter

TEMPLATES: dict[str, dict[str, str]] = {
    "sms_booked": {
        "body": "{business}: your {service} is booked for {when}{with_provider}. Ref {ref}. "
                "Reply C to confirm or X to cancel. Reply STOP to opt out.",
    },
    "sms_rescheduled": {
        "body": "{business}: your {service} has moved to {when}{with_provider}. Ref {ref}. "
                "Reply X to cancel. Reply STOP to opt out.",
    },
    "sms_cancelled": {
        "body": "{business}: your {service} on {when} is cancelled. Call {phone} to rebook. Reply STOP to opt out.",
    },
    "sms_reminder": {
        "body": "{business} reminder: {service} {when}{with_provider}. Reply C to confirm or X to cancel. "
                "Reply STOP to opt out.",
    },
    "sms_missed_call": {
        "body": "Sorry we missed your call to {business}. Call back on {phone}{booking_link_text}. Reply STOP to opt out.",
    },
    "sms_waitlist_open": {
        "body": "{business}: a {service} slot has opened on {when}. Call {phone} to book it. Reply STOP to opt out.",
    },
    "sms_confirm_ack": {"body": "{business}: thanks, your {service} on {when} is confirmed."},
    "sms_cancel_ack": {"body": "{business}: your {service} on {when} is cancelled. Call {phone} to rebook."},
    "sms_cancel_too_late": {
        "body": "{business}: your {service} on {when} is inside the {cutoff}-hour cancellation window. "
                "Please call {phone}.",
    },
    "sms_opt_out_ack": {"body": "{business}: you will no longer receive messages. Reply START to opt back in."},
    "sms_unknown_reply": {"body": "{business}: reply C to confirm, X to cancel, or call {phone}."},
    "email_booked": {
        "subject": "Your {service} at {business} on {when}",
        "body": "Hello {name},\n\nYour {service} at {business} is booked for {when}{with_provider}.\n"
                "Reference: {ref}\nAddress: {address}\n\nTo change or cancel, call {phone}.\n\n{business}",
    },
    "email_call_summary": {
        "subject": "[{business}] Call from {caller}: {outcome}",
        "body": "Call summary\n\nCaller: {caller} ({caller_phone})\nWhen: {when}\nDuration: {duration}\n"
                "Intent: {intent}\nOutcome: {outcome}\nActions: {actions}\n\nSummary:\n{summary}\n\n"
                "Recording: {recording}\n",
    },
    "email_message_taken": {
        "subject": "[{business}] Message from {caller}",
        "body": "A caller left a message.\n\nName: {caller}\nPhone: {caller_phone}\nWhen: {when}\n\n"
                "Message:\n{message}\n",
    },
    "email_alert": {"subject": "[AI receptionist alert] {kind}", "body": "{message}\n"},
}

_URL = re.compile(r"(https?://|www\.)\S+", re.I)


def clean_text(value: str, limit: int = 60) -> str:
    """Strip anything link-like or control characters from model-supplied text placed in a template."""
    value = _URL.sub("", value or "")
    value = re.sub(r"[\x00-\x1f<>]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def clean_name(value: str) -> str:
    v = re.sub(r"[^\w\s'.-]", "", clean_text(value, 60), flags=re.UNICODE)
    return re.sub(r"\s+", " ", v).strip()


def render(template: str, **values: object) -> tuple[str | None, str]:
    """Return (subject, body). Every placeholder must be supplied."""
    tpl = TEMPLATES[template]
    needed = {f for _, f, _, _ in Formatter().parse(tpl["body"] + tpl.get("subject", "")) if f}
    missing = needed - values.keys()
    if missing:
        raise KeyError(f"template {template} missing values: {sorted(missing)}")
    subject = tpl["subject"].format(**values) if "subject" in tpl else None
    return subject, tpl["body"].format(**values)
