"""Streamlit front end, run headlessly with AppTest against the real FastAPI app (in-process)."""

from __future__ import annotations

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from tests.conftest import ROOT  # noqa: E402

ADMIN_KEY = "test-admin-key-0123456789abcdef"


@pytest.fixture
def ui(client, monkeypatch):
    from ui.lib import api as api_mod

    monkeypatch.setattr(api_mod, "client_factory", lambda: client)
    api_mod.reset()
    yield api_mod
    api_mod.reset()


def _page(module: str) -> None:  # runs inside AppTest
    import importlib

    importlib.import_module(module).render()


def page(module: str, user: str = "admin", password: str = ADMIN_KEY) -> AppTest:
    from ui.lib import api as api_mod
    from ui.lib.api import Api

    me = api_mod.login(user, password)
    at = AppTest.from_function(_page, args=(module,), default_timeout=60)
    at.session_state["api"] = Api(user, password)
    at.session_state["role"] = me["role"]
    at.session_state["tenants"] = me["tenants"]
    at.session_state["user"] = user
    at.session_state["tenant_id"] = "demo-dental"
    return at


def test_entry_point_shows_chat_and_signs_in(ui):
    at = AppTest.from_file(str(ROOT / "ui" / "app.py"), default_timeout=60).run()
    assert not at.exception
    assert any("Bright Smile Dental" in t.value for t in at.title)
    at.sidebar.text_input[0].input("admin")
    at.sidebar.text_input[1].input("wrong")
    at.sidebar.button[0].click().run()
    assert any("Wrong user or password" in e.value for e in at.sidebar.error)
    at.sidebar.text_input[1].input(ADMIN_KEY)
    at.sidebar.button[0].click().run()
    assert not at.exception
    assert at.session_state["role"] == "admin" and len(at.session_state["tenants"]) == 2
    assert any("Bright Smile Dental" in t.value for t in at.title)  # Overview is the default page


def test_customer_chat_round_trip(ui, monkeypatch):
    from booking_service import chat

    monkeypatch.setattr(chat, "run_agent", lambda *a: "Hello from Sam")
    at = AppTest.from_function(_page, args=("ui.views.chat",), default_timeout=60).run()
    at.chat_input[0].set_value("Is there parking?").run()
    assert not at.exception
    texts = [md.value for msg in at.chat_message for md in msg.markdown]
    assert "Is there parking?" in texts and "Hello from Sam" in texts


@pytest.mark.parametrize("module", ["ui.views.overview", "ui.views.appointments", "ui.views.calls",
                                    "ui.views.inbox", "ui.views.queue", "ui.views.customers",
                                    "ui.views.settings", "ui.views.operator"])
def test_every_page_renders_for_operator(ui, tool, module):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    tool("take_message", caller_name="Bob Smith", message="Please call back")
    at = page(module).run()
    assert not at.exception, at.exception
    assert not at.error, [e.value for e in at.error]


@pytest.mark.parametrize("module", ["ui.views.overview", "ui.views.appointments", "ui.views.calls",
                                    "ui.views.inbox", "ui.views.queue", "ui.views.customers", "ui.views.settings"])
def test_owner_pages_render_and_are_read_only(ui, client, module):
    client.post("/admin/tenants/demo-dental/dashboard-password", json={"password": "owner-password-123"},
                headers={"X-Admin-Key": ADMIN_KEY})
    at = page(module, "demo-dental", "owner-password-123").run()
    assert not at.exception, at.exception
    if module == "ui.views.settings":
        assert any("contact your operator" in i.value for i in at.info)
        assert all(ti.disabled for ti in at.text_input)


def test_operator_changes_settings_from_ui(ui, client):
    at = page("ui.views.settings").run()
    name_box = next(ti for ti in at.text_input if ti.label == "Assistant name")
    name_box.input("Robin")
    next(b for b in at.button if b.label == "Save changes").click().run()
    assert not at.exception
    cfg = client.get("/admin/tenants/demo-dental", headers={"X-Admin-Key": ADMIN_KEY}).json()
    assert cfg["assistant_name"] == "Robin"


def test_overview_numbers(ui, tool):
    tool("book_appointment", service="Check-up", start="2026-12-08T10:00", caller_name="Jane Doe")
    at = page("ui.views.overview").run()
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Bookings made"] == "1" and metrics["Upcoming appointments"] == "1"
