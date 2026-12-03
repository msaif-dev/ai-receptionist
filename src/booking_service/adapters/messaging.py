"""Notification adapters: SMS and WhatsApp (Twilio) and email (SMTP).

Without credentials each adapter runs in simulated mode: the message is stored with status
`simulated` and logged (masked), so the whole flow can be exercised locally.
"""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from booking_service.adapters.http import request
from booking_service.settings import get_settings

log = logging.getLogger(__name__)


@dataclass
class SendResult:
    status: str  # sent | simulated
    provider_id: str | None = None


class Sender(Protocol):
    def send(self, to: str, body: str, subject: str | None = None, from_: str | None = None) -> SendResult: ...


class SimulatedSender:
    def __init__(self, channel: str) -> None:
        self.channel = channel
        self.outbox: list[dict] = []

    def send(self, to, body, subject=None, from_=None):  # type: ignore[no-untyped-def]
        self.outbox.append({"to": to, "body": body, "subject": subject})
        log.info("SIMULATED %s to %s: %s", self.channel, to, (subject or body)[:80])
        return SendResult("simulated")


class TwilioSender:
    def __init__(self, whatsapp: bool = False) -> None:
        self.whatsapp = whatsapp

    def send(self, to, body, subject=None, from_=None):  # type: ignore[no-untyped-def]
        s = get_settings()
        sender = from_ or (s.twilio_whatsapp_from if self.whatsapp else s.twilio_from_number)
        if self.whatsapp:
            to, sender = f"whatsapp:{to}", f"whatsapp:{sender}"
        resp = request(
            "POST",
            f"https://api.twilio.com/2010-04-01/Accounts/{s.twilio_account_sid}/Messages.json",
            auth=(s.twilio_account_sid, s.twilio_auth_token),
            data={"To": to, "From": sender, "Body": body},
            idempotent=False,  # never resend an SMS that may already have gone out (NFR-08)
        )
        return SendResult("sent", resp.json().get("sid"))


class SmtpSender:
    def send(self, to, body, subject=None, from_=None):  # type: ignore[no-untyped-def]
        s = get_settings()
        msg = EmailMessage()
        msg["From"] = from_ or s.smtp_from
        msg["To"] = to
        msg["Subject"] = subject or "Message"
        msg.set_content(body)
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.external_timeout_s) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
        return SendResult("sent")


_overrides: dict[str, Sender] = {}


def register(channel: str, sender: Sender) -> None:
    _overrides[channel] = sender


def get_sender(channel: str) -> Sender:
    if channel in _overrides:
        return _overrides[channel]
    s = get_settings()
    if channel in ("sms", "whatsapp"):
        return TwilioSender(whatsapp=channel == "whatsapp") if s.twilio_enabled else _sim(channel)
    if channel == "email":
        return SmtpSender() if s.smtp_enabled else _sim(channel)
    raise ValueError(f"unknown channel {channel}")


_sims: dict[str, SimulatedSender] = {}


def _sim(channel: str) -> SimulatedSender:
    if channel not in _sims:
        _sims[channel] = SimulatedSender(channel)
    return _sims[channel]
