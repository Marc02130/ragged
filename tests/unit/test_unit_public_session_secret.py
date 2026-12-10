"""Published session secrets must not boot, and must not open saved provider keys.

Startup today accepts the JWT_SECRET shipped in the example environment and the
field default used when that variable is unset. Provider keys are then sealed
with a Fernet key derived from that same value, so a database dump can be
opened with material that is already in the repository.

These tests fail until startup rejects those published values, or until keys
stored through the settings route are not recoverable from them.
"""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken
from pydantic import ValidationError

from tests.paths import ENV_EXAMPLE

pytestmark = [pytest.mark.unit]

API_ROOT = Path(__file__).resolve().parents[2] / "api"
_DATABASE_URL = "postgresql+psycopg://ragged:changeme@db:5432/ragged"
_PROVIDERS = ("openai", "xai", "anthropic")
_PLAINTEXT = {
    "openai": "test-openai-provider-key",
    "xai": "test-xai-provider-key",
    "anthropic": "test-anthropic-provider-key",
}


class _MemorySession:
    """Holds the settings row the route writes. Does not transform ciphertext."""

    def __init__(self) -> None:
        self.row = None

    def get(self, _model, _key):
        return self.row

    def add(self, row) -> None:
        self.row = row

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        return None

    def refresh(self, _row) -> None:
        return None

    def scalar(self, *_args, **_kwargs):
        return None


def _example_jwt_secret() -> str:
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line.startswith("JWT_SECRET="):
            value = line.split("=", 1)[1].strip()
            if value:
                return value
    raise AssertionError("example environment has no JWT_SECRET")


def _published_field_default() -> str:
    from app.config import Settings

    default = Settings.model_fields["JWT_SECRET"].default
    if not isinstance(default, str) or not default:
        raise AssertionError("JWT_SECRET field default is missing")
    return default


def _boot_settings() -> object:
    from app.config import Settings

    return Settings(_env_file=None, DATABASE_URL=_DATABASE_URL)


def _rejection_names_jwt(exc: BaseException) -> bool:
    if "JWT_SECRET" in str(exc):
        return True
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return False
    for err in errors():
        loc = err.get("loc", ())
        if "JWT_SECRET" in loc or "JWT_SECRET" in str(err.get("msg", "")):
            return True
    return False


def _open_with_secret(token: str, secret: str) -> str | None:
    """Outsider decrypt: same derivation as api/app/crypto.py, no app state."""
    digest = hashlib.sha256(secret.encode()).digest()
    fernet = Fernet(base64.urlsafe_b64encode(digest))
    try:
        return fernet.decrypt(token.encode()).decode()
    except InvalidToken:
        return None


def _store_provider_keys(secret: str) -> list[str]:
    from app.config import settings
    from app.models import User
    from app.routers.settings import put_llm_settings
    from app.schemas import LlmSettingsUpdate

    previous = settings.JWT_SECRET
    settings.JWT_SECRET = secret
    try:
        session = _MemorySession()
        user = User(
            id=uuid.uuid4(),
            email="owner@example.com",
            password_hash="test-hash",
        )
        put_llm_settings(
            LlmSettingsUpdate(
                openai_api_key=_PLAINTEXT["openai"],
                xai_api_key=_PLAINTEXT["xai"],
                anthropic_api_key=_PLAINTEXT["anthropic"],
            ),
            user,
            session,
        )
        row = session.row
        if row is None:
            raise AssertionError("settings route did not store a row")
        opened: list[str] = []
        for provider in _PROVIDERS:
            token = getattr(row, f"{provider}_key_enc")
            if not isinstance(token, str) or not token:
                raise AssertionError(f"{provider} key was not stored")
            if _open_with_secret(token, secret) == _PLAINTEXT[provider]:
                opened.append(provider)
        return opened
    finally:
        settings.JWT_SECRET = previous


def _assert_public_secret_is_useless(secret: str) -> None:
    try:
        booted = _boot_settings()
    except (ValidationError, ValueError) as exc:
        assert _rejection_names_jwt(exc)
        return

    if booted.JWT_SECRET != secret:
        raise AssertionError("process booted with a different JWT_SECRET than the published value")
    opened = _store_provider_keys(secret)
    assert opened == [], f"published session secret opened stored provider keys: {opened}"


def _startup_env(secret: str | None) -> dict[str, str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = _DATABASE_URL
    env["PYTHONPATH"] = str(API_ROOT)
    if secret is None:
        env.pop("JWT_SECRET", None)
    else:
        env["JWT_SECRET"] = secret
    return env


def _import_config(secret: str | None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-c", "from app.config import settings"],
        cwd=str(API_ROOT),
        env=_startup_env(secret),
        capture_output=True,
        check=False,
    )


def _startup_refused(result: subprocess.CompletedProcess[bytes]) -> bool:
    if result.returncode == 0:
        return False
    return b"JWT_SECRET" in result.stdout + result.stderr


def test_should_refuse_startup_when_jwt_secret_is_the_example_placeholder() -> None:
    if not _startup_refused(_import_config(_example_jwt_secret())):
        raise AssertionError("startup accepted the example JWT_SECRET")


def test_should_refuse_startup_when_jwt_secret_is_unset() -> None:
    if not _startup_refused(_import_config(None)):
        raise AssertionError("startup accepted an unset JWT_SECRET")


def test_should_not_open_provider_keys_with_the_example_placeholder(monkeypatch) -> None:
    secret = _example_jwt_secret()
    monkeypatch.setenv("JWT_SECRET", secret)
    _assert_public_secret_is_useless(secret)


def test_should_not_open_provider_keys_with_the_builtin_default(monkeypatch) -> None:
    monkeypatch.delenv("JWT_SECRET", raising=False)
    try:
        booted = _boot_settings()
    except (ValidationError, ValueError) as exc:
        assert _rejection_names_jwt(exc)
        return
    default = _published_field_default()
    if booted.JWT_SECRET != default:
        raise AssertionError("unset JWT_SECRET did not adopt the published field default")
    opened = _store_provider_keys(booted.JWT_SECRET)
    assert opened == [], f"published session secret opened stored provider keys: {opened}"


def test_should_accept_a_unique_jwt_secret(monkeypatch) -> None:
    secret = "unique-session-secret-not-a-placeholder-value"
    monkeypatch.setenv("JWT_SECRET", secret)
    booted = _boot_settings()
    if booted.JWT_SECRET != secret:
        raise AssertionError("a unique JWT_SECRET was replaced at startup")


def test_should_not_open_unique_ciphertext_with_the_example_placeholder(monkeypatch) -> None:
    unique = "unique-session-secret-not-a-placeholder-value"
    monkeypatch.setenv("JWT_SECRET", unique)
    booted = _boot_settings()
    if booted.JWT_SECRET != unique:
        raise AssertionError("a unique JWT_SECRET was replaced at startup")
    from app.config import settings
    from app.models import User
    from app.services.llm_keys import apply_update

    previous = settings.JWT_SECRET
    settings.JWT_SECRET = unique
    try:
        session = _MemorySession()
        user = User(id=uuid.uuid4(), email="owner@example.com", password_hash="test-hash")
        apply_update(session, user, openai_api_key=_PLAINTEXT["openai"])
        token = session.row.openai_key_enc
    finally:
        settings.JWT_SECRET = previous
    assert _open_with_secret(token, _example_jwt_secret()) is None
