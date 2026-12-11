"""A correct password must open a session after other clients fill the email failure cap.

The sign-in handler records a row for the submitted email before it checks the
password, and refuses the email once that count reaches the cap. These tests
fail while that refusal happens before the password check.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

pytestmark = pytest.mark.unit

# Obvious placeholders. Not a credential used anywhere else.
PLACEHOLDER_PASSWORD = "placeholder-password"
PLACEHOLDER_WRONG_PASSWORD = "placeholder-wrong-password"
PLACEHOLDER_PROVIDER_KEY = "placeholder-provider-key"

ATTACKER_HOST = "203.0.113.10"
VICTIM_HOST = "203.0.113.20"


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """Use a local database when requested, otherwise the suite's pgvector container."""
    from tests.conftest import _alembic_upgrade, _psycopg_url

    if os.environ.get("RAG_USE_LOCAL_DB") == "1" and os.environ.get("DATABASE_URL"):
        url = _psycopg_url(os.environ["DATABASE_URL"])
        _alembic_upgrade(url)
        yield url
        return

    if not shutil.which("docker"):
        pytest.skip("docker is not available")

    if os.environ.get("RAG_USE_COMPOSE_DB") == "1" and os.environ.get("DATABASE_URL"):
        url = _psycopg_url(os.environ["DATABASE_URL"])
        _alembic_upgrade(url)
        yield url
        return

    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16") as postgres:
        url = _psycopg_url(postgres.get_connection_url())
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _recorded_failures(email: str) -> int:
    from app.db import SessionLocal
    from app.models import LoginAttempt

    with SessionLocal() as session:
        count = session.scalar(
            select(func.count())
            .select_from(LoginAttempt)
            .where(LoginAttempt.email == email.lower())
        )
    return int(count or 0)


def _assert_no_session(client: TestClient) -> None:
    me = client.get("/api/auth/me")
    assert me.status_code == 401


def _fill_email_cap(client: TestClient, email: str) -> None:
    """Submit one wrong password per allowed failure, then one more once the cap is full."""
    from app.config import settings

    # Mixed case still names the same account: login normalizes before the counter.
    submitted = email.upper()
    for _ in range(settings.AUTH_MAX_FAILED_LOGINS):
        response = client.post(
            "/api/auth/login",
            json={"email": submitted, "password": PLACEHOLDER_WRONG_PASSWORD},
        )
        assert response.status_code != 200
        _assert_no_session(client)
    blocked = client.post(
        "/api/auth/login",
        json={"email": submitted, "password": PLACEHOLDER_WRONG_PASSWORD},
    )
    assert blocked.status_code != 200
    _assert_no_session(client)


def _register_account(client: TestClient, email: str) -> str:
    registered = client.post(
        "/api/auth/register",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )
    assert registered.status_code == 201
    stored = registered.json()["email"]
    thread = client.post("/api/threads", json={"title": "private notes"})
    assert thread.status_code == 201
    thread_id = thread.json()["id"]
    saved = client.put(
        "/api/settings/llm",
        json={"openai_api_key": PLACEHOLDER_PROVIDER_KEY, "chat_provider": "openai"},
    )
    assert saved.status_code == 200
    assert saved.json()["openai"]["configured"] is True
    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204
    _assert_no_session(client)
    documents = client.get(f"/api/threads/{thread_id}/documents")
    assert documents.status_code == 401
    settings_response = client.get("/api/settings/llm")
    assert settings_response.status_code == 401
    return thread_id


def _assert_account_opens(client: TestClient, email: str, thread_id: str) -> None:
    from app.config import settings
    from app.routers import auth as auth_router

    recorded_before = _recorded_failures(email)
    checked: list[bool] = []
    real_verify = auth_router.verify_password

    def _verify(password: str, password_hash: str | None) -> bool:
        # The cap is already full, so this only runs if the password is checked
        # before the handler decides the account is locked.
        checked.append(password == PLACEHOLDER_PASSWORD)
        return real_verify(password, password_hash)

    auth_router.verify_password = _verify
    try:
        login = client.post(
            "/api/auth/login",
            json={"email": email, "password": PLACEHOLDER_PASSWORD},
        )
    finally:
        auth_router.verify_password = real_verify
    assert login.status_code == 200, (
        f"status={login.status_code} body={login.text} "
        f"recorded_before={recorded_before} cap={settings.AUTH_MAX_FAILED_LOGINS} "
        f"password_checked={bool(checked)}"
    )
    assert checked and all(checked)
    assert _recorded_failures(email) < settings.AUTH_MAX_FAILED_LOGINS
    assert login.json()["email"] == email
    assert "ragged_session=" in login.headers.get("set-cookie", "").lower()
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == email
    documents = client.get(f"/api/threads/{thread_id}/documents")
    assert documents.status_code == 200
    assert documents.json() == []
    provider = client.get("/api/settings/llm")
    assert provider.status_code == 200
    assert provider.json()["openai"]["configured"] is True
    # A correct password has to clear the email counter. Re-reading a full
    # window on the next sign-in and refusing again is still the bug.
    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204
    again = client.post(
        "/api/auth/login",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )
    assert again.status_code == 200, (
        f"status={again.status_code} body={again.text} recorded={_recorded_failures(email)}"
    )
    assert again.json()["email"] == email


@pytest.mark.parametrize("same_address", [False, True])
def test_should_start_a_session_when_the_email_failure_cap_is_full(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, same_address: bool
) -> None:
    from app.config import settings
    from app.main import app

    # `client` applies migrations and points the app at that database.
    assert client.app is not None
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", 4)
    email = _email()
    victim_host = ATTACKER_HOST if same_address else VICTIM_HOST
    with TestClient(app, client=(ATTACKER_HOST, 50000)) as attacker:
        thread_id = _register_account(attacker, email)
        _fill_email_cap(attacker, email)
    with TestClient(app, client=(victim_host, 50000)) as victim:
        _assert_account_opens(victim, email, thread_id)
