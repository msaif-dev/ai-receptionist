"""HTTP client for the booking service. The UI never touches the database directly."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import httpx

BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8000").rstrip("/")

# Tests replace this with a factory returning FastAPI's TestClient.
client_factory: Callable[[], httpx.Client] = lambda: httpx.Client(base_url=BACKEND_URL, timeout=60)  # noqa: E731
_client: httpx.Client | None = None


def http() -> httpx.Client:
    global _client
    if _client is None:
        _client = client_factory()
    return _client


def reset() -> None:
    global _client
    _client = None


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


def _check(r: httpx.Response) -> Any:
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise ApiError(r.status_code, detail)
    ctype = r.headers.get("content-type", "")
    return r.json() if "json" in ctype else r.text


class Api:
    """Calls made as the signed-in user (operator `admin` or a business owner)."""

    def __init__(self, username: str, password: str) -> None:
        self.auth = (username, password)
        self.is_admin = username == "admin"

    def get(self, path: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v not in (None, "")}
        return _check(http().get(path, params=params, auth=self.auth))

    def post(self, path: str, json: Any = None) -> Any:
        return _check(http().post(path, json=json if json is not None else {}, auth=self.auth))

    def put(self, path: str, json: Any) -> Any:
        return _check(http().put(path, json=json, auth=self.auth))

    def delete(self, path: str) -> Any:
        return _check(http().delete(path, auth=self.auth))

    # Admin endpoints use the admin key header; the operator's password is the admin key.
    def admin(self, method: str, path: str, json: Any = None, **params: Any) -> Any:
        if not self.is_admin:
            raise ApiError(403, "operator only")
        headers = {"X-Admin-Key": self.auth[1]}
        params = {k: v for k, v in params.items() if v not in (None, "")}
        return _check(http().request(method, path, json=json, params=params, headers=headers))

    # Portal shortcuts
    def t(self, tenant_id: str, suffix: str = "") -> str:
        return f"/api/v1/portal/tenants/{tenant_id}{suffix}"


def public_chat(tenant_id: str, session_id: str, message: str) -> str:
    return _check(http().post(f"/api/v1/chat/{tenant_id}", json={"session_id": session_id, "message": message}))["reply"]


def public_info(tenant_id: str) -> dict[str, Any]:
    return _check(http().get(f"/api/v1/chat/{tenant_id}/info"))


def login(username: str, password: str) -> dict[str, Any]:
    return _check(http().get("/api/v1/portal/me", auth=(username, password)))
