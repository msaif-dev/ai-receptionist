"""Process-wide settings, read from the environment (and `.env`).

Startup checks live in :func:`validate_for_startup`: in production they fail fast with a
clear message; in development they only warn, and missing vendor keys switch the matching
adapter to a simulated mode that logs and stores instead of sending.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """All settings. Every field maps to an upper-case environment variable."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = Field(default="development", description="development | production | test")
    log_level: str = "INFO"
    database_url: str = f"sqlite:///{(PROJECT_ROOT / 'data' / 'receptionist.db').as_posix()}"
    tenants_dir: str = str(PROJECT_ROOT / "tenants")
    sync_tenants_on_startup: bool = True
    public_base_url: str = "http://localhost:8000"

    # Auth
    admin_api_key: str = ""
    vapi_secret: str = ""
    vapi_hmac_secret: str = ""
    vapi_api_key: str = ""
    signature_tolerance_s: int = 300

    # Messaging (Twilio). Empty = simulated.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    twilio_whatsapp_from: str = ""
    sms_daily_cap_per_number: int = 6

    # Email (SMTP). Empty host = simulated.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "receptionist@example.com"
    smtp_starttls: bool = True

    # Google Calendar: a shared service account, and/or per-tenant OAuth (section 5.2)
    google_service_account_file: str = ""
    google_service_account_json: str = ""
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""

    # Encrypts per-tenant credentials at rest (Fernet key)
    credentials_key: str = ""

    # Streamlit UI (only used for links in emails/pages)
    ui_url: str = "http://localhost:8501"

    # Text agent model
    agent_model: str = "google_genai:gemini-2.5-flash"
    agent_fallback_model: str = "google_genai:gemini-3.5-flash-lite"
    agent_temperature: float = 0.3

    # Resilience
    external_timeout_s: float = 5.0
    external_retries: int = 2

    # Background jobs
    scheduler_enabled: bool = True
    scheduler_interval_s: int = 30

    # Alerting
    alert_email: str = ""
    alert_webhook_url: str = ""
    alert_error_rate: float = 0.05
    alert_window_min: int = 15

    # Privacy
    mask_pii_in_logs: bool = True

    # Public chat
    chat_rate_limit_per_min: int = 20

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def twilio_enabled(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token)

    @property
    def smtp_enabled(self) -> bool:
        return bool(self.smtp_host)


class StartupError(RuntimeError):
    """Raised when the process cannot start safely."""


def validate_for_startup(s: Settings) -> list[str]:
    """Check configuration. Raises StartupError in production; returns warnings otherwise."""
    problems: list[str] = []
    warnings: list[str] = []

    if not s.admin_api_key:
        problems.append("ADMIN_API_KEY is not set (admin API and operator dashboard are locked).")
    elif len(s.admin_api_key) < 24:
        problems.append("ADMIN_API_KEY must be at least 24 characters.")
    if not s.vapi_secret and not s.vapi_hmac_secret:
        problems.append("Neither VAPI_SECRET nor VAPI_HMAC_SECRET is set: voice webhooks cannot be verified.")
    if s.is_production and s.is_sqlite:
        problems.append("DATABASE_URL points at SQLite; production needs Postgres.")
    if ":postgres@" in s.database_url:
        problems.append("DATABASE_URL uses the default password 'postgres'. Set a real password.")
    if s.is_production and not s.public_base_url.startswith("https://"):
        problems.append("PUBLIC_BASE_URL must be an https:// URL in production.")
    if not s.twilio_enabled:
        warnings.append("TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN not set: SMS and WhatsApp are SIMULATED.")
    if not s.smtp_enabled:
        warnings.append("SMTP_HOST not set: emails are SIMULATED (stored, not sent).")
    if not (s.google_service_account_file or s.google_service_account_json):
        warnings.append("Google service account not set: tenants with calendar.provider=google cannot sync.")
    if not s.credentials_key:
        warnings.append("CREDENTIALS_KEY not set: per-business Google sign-in and CRM tokens cannot be stored.")
    if not s.vapi_api_key:
        warnings.append("VAPI_API_KEY not set: outbound calls are SIMULATED and recordings can't be deleted at Vapi.")
    if not s.alert_email and not s.alert_webhook_url:
        warnings.append("ALERT_EMAIL / ALERT_WEBHOOK_URL not set: alerts only go to the log.")

    if s.is_production and problems:
        raise StartupError("Refusing to start in production:\n  - " + "\n  - ".join(problems))
    return problems + warnings


@lru_cache
def get_settings() -> Settings:
    return Settings()
