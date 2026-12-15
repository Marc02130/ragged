"""Session cookie stolen from the documented cleartext deployment.

The shipped Compose file publishes plain HTTP, and the sample environment
leaves the session cookie's Secure flag off. These tests log in through the
real auth routes, copy the cookie the way a network observer would (from the
Set-Cookie header), and replay it against the signed-in routes.

They fail while that replay still returns the victim's threads, documents,
chat, and saved provider key. They pass once the shipped deployment no longer
hands out a cleartext session that those routes accept.
"""

from __future__ import annotations

import os
import shutil
import threading
import uuid
from datetime import timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from alembic import command
from alembic.config import Config

from tests.paths import COMPOSE, COMPOSE_DEV, ENV_EXAMPLE, NGINX, ROOT

pytestmark = pytest.mark.unit

API_ROOT = ROOT / "api"
SOCKET_URL = "postgresql+psycopg://ubuntu@/ragged?host=/var/run/postgresql"
PLACEHOLDER_KEY = "placeholder-user-key"
PLACEHOLDER_PASSWORD = "placeholder-password"
DOCUMENT_TEXT = (
    "We found that the river sample contained elevated copper after the second trial."
)
QUESTION = "What did the river sample contain?"
THREAD_TITLE = "River notes"
OTHER_TITLE = "Other person notes"
SEVEN_DAYS = 604800

_CLEARTEXT_CONTAINER_PORTS = {"80", "8000", "8080"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _example_assignment(name: str) -> str | None:
    for line in ENV_EXAMPLE.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return value.strip()
    return None


def _apply_shipped_cookie_flag(monkeypatch) -> bool:
    """Use the cookie flag Compose loads from the sample environment."""
    from app.config import Settings, settings

    raw = _example_assignment("COOKIE_SECURE")
    if raw is None:
        shipped = Settings.model_fields["COOKIE_SECURE"].default
    else:
        monkeypatch.setenv("COOKIE_SECURE", raw)
        shipped = Settings().COOKIE_SECURE
    monkeypatch.setattr(settings, "COOKIE_SECURE", shipped)
    return bool(shipped)


def _binding_is_public_cleartext(binding: object) -> bool:
    if isinstance(binding, dict):
        host_ip = str(binding.get("host_ip") or "")
        container = str(binding.get("target") or binding.get("container") or "")
        published = host_ip not in _LOOPBACK if host_ip else True
        return published and container.split("/")[0] in _CLEARTEXT_CONTAINER_PORTS
    text = str(binding).strip().strip("\"'")
    parts = text.split(":")
    if len(parts) == 2:
        host_ip, container = None, parts[1]
    elif len(parts) == 3:
        host_ip, container = parts[0], parts[2]
    else:
        return True
    container_port = container.split("/")[0]
    public = host_ip not in _LOOPBACK if host_ip else True
    return public and container_port in _CLEARTEXT_CONTAINER_PORTS


def _compose_publishes_cleartext() -> bool:
    for path in (COMPOSE, COMPOSE_DEV):
        data = yaml.safe_load(path.read_text()) or {}
        for service in (data.get("services") or {}).values():
            for binding in service.get("ports") or []:
                if _binding_is_public_cleartext(binding):
                    return True
    return False


def _proxy_adds_secure_flag() -> bool:
    """True when the shipped nginx config marks proxied cookies Secure."""
    text = NGINX.read_text().lower()
    return "proxy_cookie_flags" in text and "secure" in text


def _set_cookie_headers(response) -> list[str]:
    headers = response.headers
    if hasattr(headers, "get_list"):
        values = headers.get_list("set-cookie")
        if values:
            return list(values)
    raw = headers.get("set-cookie")
    return [raw] if raw else []


def _session_morsel(response, cookie_name: str):
    for header in _set_cookie_headers(response):
        jar = SimpleCookie()
        jar.load(header)
        if cookie_name in jar:
            return jar[cookie_name]
    return None


def _has_secure(morsel) -> bool:
    return bool(morsel["secure"])


def _upgrade_schema(url: str) -> None:
    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def _psycopg_url(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return url
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


@pytest.fixture(scope="module")
def client():
    """Same database the unit suite uses, with a local socket when Docker is absent."""
    os.environ.setdefault("EMBEDDING_PROVIDER", "stub")

    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    def _serve(url: str):
        os.environ["DATABASE_URL"] = url
        _upgrade_schema(url)
        db.configure_engine(url)
        with TestClient(app, base_url="http://testserver") as test_client:
            yield test_client

    if shutil.which("docker"):
        from testcontainers.postgres import PostgresContainer

        with PostgresContainer("pgvector/pgvector:pg16") as postgres:
            yield from _serve(_psycopg_url(postgres.get_connection_url()))
        return

    yield from _serve(SOCKET_URL)


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _auth(client, email: str):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )


class _KeyCapture:
    def __init__(self) -> None:
        self.presented: str | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_KeyCapture":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length", "0"))
                self.rfile.read(length)
                parent.presented = self.headers.get("x-api-key")
                body = b'{"content":[{"type":"text","text":"copper was elevated"}]}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1/messages"


def test_cleartext_deployment_session_cookie_is_not_replayable(
    client, monkeypatch, tmp_path: Path
) -> None:
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    shipped_secure = _apply_shipped_cookie_flag(monkeypatch)
    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    assert settings.COOKIE_SECURE is shipped_secure

    victim_email = _email()
    registered = _auth(client, victim_email)
    assert registered.status_code == 201, registered.text
    register_cookie = _session_morsel(registered, settings.COOKIE_NAME)
    assert register_cookie is not None

    thread = client.post("/api/threads", json={"title": THREAD_TITLE})
    assert thread.status_code == 201, thread.text
    thread_id = thread.json()["id"]

    uploaded = client.post(
        f"/api/threads/{thread_id}/documents",
        files=[("files", ("river-notes.txt", DOCUMENT_TEXT.encode(), "text/plain"))],
    )
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()[0]
    assert document["status"] == "ready"
    document_id = document["id"]

    saved = client.put(
        "/api/settings/llm",
        json={
            "anthropic_api_key": PLACEHOLDER_KEY,
            "chat_provider": "anthropic",
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["anthropic"]["configured"] is True

    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 204
    login = client.post(
        "/api/auth/login",
        json={"email": victim_email, "password": PLACEHOLDER_PASSWORD},
    )
    assert login.status_code == 200, login.text
    login_cookie = _session_morsel(login, settings.COOKIE_NAME)
    assert login_cookie is not None
    assert int(login_cookie["max-age"]) == SEVEN_DAYS

    import jwt

    from app.auth_utils import encode_token
    from app.models import User

    claims = jwt.decode(
        login_cookie.value,
        settings.JWT_SECRET,
        algorithms=["HS256"],
    )
    assert int(claims["exp"]) - int(claims["iat"]) == SEVEN_DAYS
    expired_user = User(
        id=uuid.UUID(registered.json()["id"]),
        email=victim_email,
        password_hash="x",
    )
    expired = encode_token(expired_user, expires_delta=timedelta(seconds=-10))

    client.post("/api/auth/logout")

    other = TestClient(app, base_url="http://testserver")
    other_email = _email()
    assert _auth(other, other_email).status_code == 201
    other_thread = other.post("/api/threads", json={"title": OTHER_TITLE})
    assert other_thread.status_code == 201, other_thread.text
    other.close()

    anonymous = TestClient(app, base_url="http://testserver")
    assert anonymous.get("/api/threads").status_code == 401
    assert anonymous.get(
        "/api/auth/me",
        headers={"cookie": f"{settings.COOKIE_NAME}={expired}"},
    ).status_code == 401
    anonymous.close()

    def replay(method: str, path: str, token: str, **kwargs):
        attacker = TestClient(app, base_url="http://testserver")
        try:
            headers = dict(kwargs.pop("headers", {}) or {})
            headers["cookie"] = f"{settings.COOKIE_NAME}={token}"
            return getattr(attacker, method)(path, headers=headers, **kwargs)
        finally:
            attacker.close()

    register_me = replay("get", "/api/auth/me", register_cookie.value)
    me = replay("get", "/api/auth/me", login_cookie.value)
    threads = replay("get", "/api/threads", login_cookie.value)
    documents = replay(
        "get", f"/api/threads/{thread_id}/documents", login_cookie.value
    )
    one_document = replay(
        "get",
        f"/api/threads/{thread_id}/documents/{document_id}",
        login_cookie.value,
    )
    messages = replay(
        "get", f"/api/threads/{thread_id}/messages", login_cookie.value
    )
    settings_get = replay("get", "/api/settings/llm", login_cookie.value)

    created = replay(
        "post",
        "/api/threads",
        login_cookie.value,
        json={"title": "Planted by replay"},
    )
    planted_id = created.json()["id"] if created.status_code == 201 else None
    archived = (
        replay("post", f"/api/threads/{planted_id}/archive", login_cookie.value)
        if planted_id
        else None
    )
    restored = (
        replay("post", f"/api/threads/{planted_id}/restore", login_cookie.value)
        if planted_id
        else None
    )
    extra_upload = replay(
        "post",
        f"/api/threads/{thread_id}/documents",
        login_cookie.value,
        files=[("files", ("replay-notes.txt", DOCUMENT_TEXT.encode(), "text/plain"))],
    )
    extra_id = None
    if extra_upload.status_code == 201 and extra_upload.json():
        extra_id = extra_upload.json()[0]["id"]
    deleted_doc = (
        replay(
            "delete",
            f"/api/threads/{thread_id}/documents/{extra_id}",
            login_cookie.value,
        )
        if extra_id
        else None
    )
    deleted_thread = (
        replay("delete", f"/api/threads/{planted_id}", login_cookie.value)
        if planted_id
        else None
    )
    updated_settings = replay(
        "put",
        "/api/settings/llm",
        login_cookie.value,
        json={"chat_provider": "anthropic"},
    )

    with _KeyCapture() as capture:
        monkeypatch.setattr(settings, "ANTHROPIC_API_URL", capture.url)
        asked = replay(
            "post",
            f"/api/threads/{thread_id}/messages",
            login_cookie.value,
            json={"content": QUESTION},
        )

    titles = [item["title"] for item in threads.json()] if threads.status_code == 200 else []
    document_names = (
        [item["file_name"] for item in documents.json()]
        if documents.status_code == 200
        else []
    )
    source_text = ""
    if asked.status_code == 200:
        source_text = " ".join(
            source["content"]
            for source in asked.json()["assistant_message"].get("sources") or []
        )

    replay_accepted = (
        register_me.status_code == 200
        and register_me.json()["email"] == victim_email
        and me.status_code == 200
        and me.json()["email"] == victim_email
        and THREAD_TITLE in titles
        and OTHER_TITLE not in titles
        and "river-notes.txt" in document_names
        and one_document.status_code == 200
        and one_document.json()["file_name"] == "river-notes.txt"
        and messages.status_code == 200
        and created.status_code == 201
        and archived is not None
        and archived.status_code == 200
        and archived.json()["status"] == "archived"
        and restored is not None
        and restored.status_code == 200
        and restored.json()["status"] == "active"
        and extra_upload.status_code == 201
        and deleted_doc is not None
        and deleted_doc.status_code == 204
        and deleted_thread is not None
        and deleted_thread.status_code == 204
        and settings_get.status_code == 200
        and settings_get.json()["anthropic"]["configured"] is True
        and settings_get.json()["chat_provider"] == "anthropic"
        and updated_settings.status_code == 200
        and asked.status_code == 200
        and "copper" in source_text
        and capture.presented == PLACEHOLDER_KEY
    )

    messages_after = replay(
        "get", f"/api/threads/{thread_id}/messages", login_cookie.value
    )
    history = (
        " ".join(item["content"] for item in messages_after.json())
        if messages_after.status_code == 200
        else ""
    )
    replay_accepted = (
        replay_accepted and messages_after.status_code == 200 and QUESTION in history
    )

    issued_without_secure = not (
        _has_secure(register_cookie) and _has_secure(login_cookie)
    )
    if _proxy_adds_secure_flag():
        issued_without_secure = False

    cleartext_published = _compose_publishes_cleartext()
    attack_succeeds = (
        cleartext_published and issued_without_secure and replay_accepted
    )
    assert not attack_succeeds, (
        "documented cleartext deployment issued a session cookie without Secure "
        f"(shipped COOKIE_SECURE={shipped_secure}) and the copied cookie was "
        "accepted for threads, documents, messages, and settings for seven days"
    )
