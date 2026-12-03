"""Encryption at rest for per-tenant credentials (OAuth refresh tokens, CRM tokens)."""

from __future__ import annotations

from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from booking_service import models as m
from booking_service.settings import get_settings


class CredentialsError(RuntimeError):
    pass


def _fernet() -> Fernet:
    key = get_settings().credentials_key
    if not key:
        raise CredentialsError("CREDENTIALS_KEY is not set. Generate one with: "
                               "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")
    try:
        return Fernet(key.encode())
    except ValueError as exc:
        raise CredentialsError("CREDENTIALS_KEY is not a valid Fernet key") from exc


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise CredentialsError("credential cannot be decrypted (CREDENTIALS_KEY changed?)") from exc


def store(s: Session, tenant_id: str, kind: str, secret: str, meta: dict[str, Any] | None = None) -> None:
    row = s.scalar(select(m.TenantCredential).where(m.TenantCredential.tenant_id == tenant_id,
                                                     m.TenantCredential.kind == kind))
    if row is None:
        row = m.TenantCredential(tenant_id=tenant_id, kind=kind)
        s.add(row)
    row.secret_encrypted = encrypt(secret)
    row.meta = meta or {}
    s.add(m.AuditLog(tenant_id=tenant_id, actor="admin", action="credential_stored", payload={"kind": kind}))


def load(s: Session, tenant_id: str, kind: str) -> str | None:
    row = s.scalar(select(m.TenantCredential).where(m.TenantCredential.tenant_id == tenant_id,
                                                     m.TenantCredential.kind == kind))
    return decrypt(row.secret_encrypted) if row else None


def remove(s: Session, tenant_id: str, kind: str) -> bool:
    row = s.scalar(select(m.TenantCredential).where(m.TenantCredential.tenant_id == tenant_id,
                                                     m.TenantCredential.kind == kind))
    if row is None:
        return False
    s.delete(row)
    return True


def kinds(s: Session, tenant_id: str) -> list[str]:
    return list(s.scalars(select(m.TenantCredential.kind).where(m.TenantCredential.tenant_id == tenant_id)))
