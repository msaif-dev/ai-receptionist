"""Shared fixtures.

* Default: each test gets a fresh SQLite database (copied from a migrated template).
* `TEST_DB=postgres`: the whole suite runs on Postgres (`TEST_POSTGRES_URL` or `.env.test`).
* Tests marked `postgres` always use Postgres and are skipped if it is not reachable.
* The clock is frozen at Monday 7 December 2026, 09:00 UTC (= 09:00 London) unless moved.
* Vendors are replaced by in-memory fakes; nothing leaves the machine.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
from pathlib import Path

import pytest
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]

_ENV = {
    "APP_ENV": "test", "ADMIN_API_KEY": "test-admin-key-0123456789abcdef", "VAPI_SECRET": "test-vapi-secret",
    "VAPI_HMAC_SECRET": "", "TWILIO_ACCOUNT_SID": "", "TWILIO_AUTH_TOKEN": "", "TWILIO_FROM_NUMBER": "",
    "SMTP_HOST": "", "GOOGLE_SERVICE_ACCOUNT_FILE": "", "GOOGLE_SERVICE_ACCOUNT_JSON": "",
    "TENANTS_DIR": str(ROOT / "tenants"), "SCHEDULER_ENABLED": "false", "PUBLIC_BASE_URL": "https://receptionist.test",
    "ALERT_EMAIL": "ops@example.com", "ALERT_WEBHOOK_URL": "", "SYNC_TENANTS_ON_STARTUP": "true",
    "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
}
os.environ.update(_ENV)

PG_URL = os.environ.get("TEST_POSTGRES_URL") or (dotenv_values(ROOT / ".env.test").get("TEST_POSTGRES_URL")
                                                  if (ROOT / ".env.test").exists() else None)
USE_PG = os.environ.get("TEST_DB") == "postgres"

FROZEN = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.UTC)  # Monday

# Valid-format numbers (never contacted: all senders are fakes).
WRITE_TOOLS = {"book_appointment", "reschedule_appointment", "cancel_appointment"}

CALLER = "+447911123456"
CALLER2 = "+447911123457"
CALLER3 = "+447911123458"


def _pg_available() -> bool:
    if not PG_URL:
        return False
    try:
        import psycopg

        with psycopg.connect(PG_URL.replace("postgresql+psycopg://", "postgresql://"), connect_timeout=3):
            return True
    except Exception:
        return False


PG_OK = _pg_available()


class Clock:
    def __init__(self) -> None:
        self.now = FROZEN

    def set(self, value: dt.datetime) -> None:
        self.now = value

    def advance(self, **kw: float) -> None:
        self.now += dt.timedelta(**kw)


def _reset_settings(url: str) -> None:
    os.environ["DATABASE_URL"] = url
    from booking_service.settings import get_settings

    get_settings.cache_clear()


def _truncate_pg(url: str) -> None:
    from sqlalchemy import create_engine, text

    eng = create_engine(url)
    with eng.begin() as conn:
        tables = [r[0] for r in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'"))]
        if tables:
            conn.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE"))
    eng.dispose()


@pytest.fixture(scope="session")
def sqlite_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("tpl") / "template.db"
    url = f"sqlite:///{path.as_posix()}"
    _reset_settings(url)
    from booking_service.db import run_migrations

    run_migrations(url)
    return path


@pytest.fixture(scope="session")
def pg_migrated() -> str:
    if not PG_OK:
        pytest.skip("Postgres not reachable (set TEST_POSTGRES_URL)")
    from sqlalchemy import create_engine, text

    eng = create_engine(PG_URL)  # type: ignore[arg-type]
    with eng.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    eng.dispose()
    from booking_service.db import run_migrations

    run_migrations(PG_URL)
    return PG_URL  # type: ignore[return-value]


def _setup_db(url: str) -> None:
    _reset_settings(url)
    from booking_service import tenant_config
    from booking_service.adapters import calendar as cal
    from booking_service.db import init_engine, session_scope

    init_engine(url)
    tenant_config.invalidate()
    cal.busy_cache.clear()
    with session_scope() as s:
        tenant_config.sync_from_dir(s, ROOT / "tenants", overwrite=True)
    tenant_config.invalidate()


@pytest.fixture
def clock():
    from booking_service import timeutil

    c = Clock()
    timeutil.set_clock(lambda: c.now)
    yield c
    timeutil.set_clock(None)


@pytest.fixture
def fakes():
    """In-memory SMS / email / WhatsApp senders and a Google-calendar stand-in."""
    from booking_service import integrations
    from booking_service.adapters import calendar as cal
    from booking_service.adapters import messaging
    from booking_service.adapters import voice as voice_platform

    senders = {ch: messaging.SimulatedSender(ch) for ch in ("sms", "email", "whatsapp")}
    simvoice = voice_platform.SimulatedVoice()
    voice_platform.register(simvoice)
    for ch, snd in senders.items():
        messaging.register(ch, snd)
    memcal = cal.MemoryCalendar()
    cal.register("google", memcal)
    yield {"sms": senders["sms"].outbox, "email": senders["email"].outbox, "whatsapp": senders["whatsapp"].outbox,
           "calendar": memcal, "voice": simvoice}
    messaging._overrides.clear()
    cal._registry.clear()
    integrations._overrides.clear()
    voice_platform.register(None)


@pytest.fixture(autouse=True)
def db(request: pytest.FixtureRequest, tmp_path: Path, clock, fakes):  # type: ignore[no-untyped-def]
    wants_pg = USE_PG or request.node.get_closest_marker("postgres") is not None
    if wants_pg:
        url = request.getfixturevalue("pg_migrated")
        _truncate_pg(url)
    else:
        template = request.getfixturevalue("sqlite_template")
        path = tmp_path / "test.db"
        shutil.copy(template, path)
        url = f"sqlite:///{path.as_posix()}"
    _setup_db(url)
    from booking_service import chat

    chat._hits.clear()
    yield url
    from booking_service.db import get_engine

    get_engine().dispose()


@pytest.fixture
def ctx():
    from booking_service.service import ToolContext

    def make(tenant: str = "demo-dental", channel: str = "voice", session: str | None = "call-1",
             phone: str | None = CALLER) -> ToolContext:
        return ToolContext(tenant_id=tenant, channel=channel, session_id=session, caller_phone=phone)

    return make


@pytest.fixture
def tool(ctx):
    from booking_service.service import call_tool

    def run(name: str, _ctx=None, **args):  # type: ignore[no-untyped-def]
        if name in WRITE_TOOLS:
            args.setdefault("caller_confirmed", True)  # the caller said yes to the read-back
        return call_tool(_ctx or ctx(), name, args)

    return run


@pytest.fixture
def drain():
    from booking_service import outbox

    return outbox.drain


@pytest.fixture
def update_tenant():
    """Change a tenant's config in the database for one test."""
    from booking_service import tenant_config as tc
    from booking_service.db import session_scope

    def apply(tenant_id: str = "demo-dental", **changes):  # type: ignore[no-untyped-def]
        with session_scope() as s:
            cfg = tc.read_from_db(s, tenant_id)
            assert cfg is not None
            data = cfg.model_dump(mode="json") | changes
            tc.save_to_db(s, tc.TenantConfig.model_validate(data))
        tc.invalidate()

    return apply


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from booking_service.app import app

    with TestClient(app) as c:
        yield c
