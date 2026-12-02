import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from booking_service import privacy, templates
from booking_service.settings import Settings, StartupError, validate_for_startup
from booking_service.tenant_config import TenantConfig, load_dir, to_e164

ROOT = Path(__file__).resolve().parents[2]

BASE = {"id": "x-clinic", "name": "X", "timezone": "Europe/London", "greeting": "Hi",
        "hours": {"mon": [["09:00", "17:00"]]},
        "services": [{"id": "a", "name": "A", "duration_minutes": 30}]}


def test_demo_tenants_load_and_template_is_skipped():
    ids = [c.id for c in load_dir(ROOT / "tenants")]
    assert ids == ["demo-dental", "demo-plumbing"]


@pytest.mark.parametrize("change, msg", [
    ({"timezone": "Mars/Base"}, "unknown timezone"),
    ({"id": "Bad Id"}, "id must be"),
    ({"hours": {"funday": [["09:00", "10:00"]]}}, "unknown weekday"),
    ({"hours": {"mon": [["17:00", "09:00"]]}}, "closes before"),
    ({"hours": {"mon": [["9am", "5pm"]]}}, "HH:MM"),
    ({"transfer_number": "12345"}, "phone number"),
    ({"services": []}, "at least one service"),
    ({"unexpected_field": 1}, "Extra inputs"),
])
def test_invalid_tenant_config_rejected(change, msg):
    with pytest.raises(ValidationError) as exc:
        TenantConfig.model_validate(BASE | change)
    assert msg in str(exc.value)


def test_default_provider_created_and_numbers_normalised():
    cfg = TenantConfig.model_validate(BASE | {"transfer_number": "020 7946 0102"})
    assert cfg.transfer_number == "+442079460102"
    assert [p.id for p in cfg.providers] == ["default"]


def test_service_lookup_by_alias_and_partial_name():
    cfg = load_dir(ROOT / "tenants")[0]
    assert cfg.service("scale and polish").id == "hygiene"
    assert cfg.service("CHECK-UP").id == "checkup"
    assert cfg.service("cleaning").id == "hygiene"
    assert cfg.service("root canal") is None


def test_to_e164():
    assert to_e164("07911 123456", "GB") == "+447911123456"
    with pytest.raises(ValueError):
        to_e164("not a number")


def test_templates_render_and_require_all_values():
    subject, body = templates.render("sms_booked", business="B", service="S", when="Mon", with_provider="", ref="R",
                                     phone="P")
    assert subject is None and "Reply STOP" in body
    with pytest.raises(KeyError):
        templates.render("sms_booked", business="B")


def test_model_text_is_sanitised_before_templating():
    name = templates.clean_name("Jane <script>Doe</script> http://evil.example/x")
    assert "<" not in name and "http" not in name and name.startswith("Jane")
    assert "http" not in templates.clean_text("visit https://evil.example now")


def test_masking():
    assert privacy.mask_text("call +447911123456 or mail jane@example.com") == "call ***456 or mail j***@***"
    masked = privacy.mask_dict({"caller_name": "Jane", "caller_phone": "+447911123456", "service": "Check-up",
                                "notes": "toothache"})
    assert masked == {"caller_name": "J***", "caller_phone": "***456", "service": "Check-up", "notes": "<9 chars>"}


def test_log_filter_masks_records(caplog):
    privacy.configure_logging("INFO", mask=True)
    handler = logging.getLogger().handlers[0]
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "sms to %s", ("+447911123456",), None)
    for f in handler.filters:
        f.filter(record)
    assert record.getMessage() == "sms to ***456"


def test_startup_checks():
    dev = Settings(app_env="development", admin_api_key="", vapi_secret="", _env_file=None)  # type: ignore[call-arg]
    warnings = validate_for_startup(dev)
    assert any("ADMIN_API_KEY" in w for w in warnings)
    prod = Settings(app_env="production", admin_api_key="short", vapi_secret="", database_url="sqlite:///x.db",
                    public_base_url="http://plain.example",
                    _env_file=None)  # type: ignore[call-arg]
    with pytest.raises(StartupError) as exc:
        validate_for_startup(prod)
    text = str(exc.value)
    assert "ADMIN_API_KEY" in text and "VAPI" in text and "SQLite" in text and "https" in text
    pg_default = Settings(app_env="production", admin_api_key="x" * 30, vapi_secret="s",
                          database_url="postgresql://postgres:postgres@db/x", public_base_url="https://a.b",
                          _env_file=None)  # type: ignore[call-arg]
    with pytest.raises(StartupError, match="default password"):
        validate_for_startup(pg_default)
