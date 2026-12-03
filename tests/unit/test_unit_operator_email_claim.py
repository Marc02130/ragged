"""Operator server keys must not belong to whoever registers the configured email.

These tests fail while public registration of OPERATOR_ACCOUNT_EMAIL creates
the account, and while an account is treated as the operator because its email
matches that setting. They pass once registration of that address is refused
with no user left behind, and once server keys are not granted by email match.
"""

from __future__ import annotations

import math
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.unit]

PASSWORD = "placeholder-password"
OPENAI_PLACEHOLDER = "sk-live-operator-openai-for-tests"
XAI_PLACEHOLDER = "xai-live-operator-for-tests"
ANTHROPIC_PLACEHOLDER = "sk-ant-live-operator-for-tests"
MODEL_TEXT = '{"rewrite":"what color is the sky","aliases":[],"hyde":[],"keep":[1,2]}'
DIM = 384
QUERY_VEC = [1.0] + [0.0] * (DIM - 1)


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def _arm(monkeypatch, operator_email: str, **keys: str) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "OPERATOR_ACCOUNT_EMAIL", operator_email)
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", keys.get("openai", "sk-not-set"))
    monkeypatch.setattr(settings, "XAI_API_KEY", keys.get("xai", ""))
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", keys.get("anthropic", ""))
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")


def _server_key_material() -> set[str]:
    from app.config import settings
    from app.services.llm_keys import _is_placeholder

    values = {
        settings.OPENAI_API_KEY,
        settings.XAI_API_KEY,
        settings.ANTHROPIC_API_KEY,
    }
    return {value for value in values if value and not _is_placeholder(value)}


def _presented_credentials(request: httpx.Request) -> set[str]:
    found: set[str] = set()
    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token:
            found.add(token)
    api_key = request.headers.get("x-api-key")
    if api_key:
        found.add(api_key)
    return found


def _hosts_presenting_server_key(captured: list[httpx.Request]) -> list[str]:
    material = _server_key_material()
    return [
        request.url.host
        for request in captured
        if _presented_credentials(request) & material
    ]


def _provider_response(request: httpx.Request) -> httpx.Response:
    if "anthropic.com" in request.url.host:
        body = {"content": [{"type": "text", "text": MODEL_TEXT}]}
    else:
        body = {
            "id": "chatcmpl-placeholder",
            "object": "chat.completion",
            "created": 0,
            "model": "placeholder",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": MODEL_TEXT},
                    "finish_reason": "stop",
                }
            ],
        }
    return httpx.Response(200, json=body, request=request)


@pytest.fixture
def outbound(monkeypatch) -> list[httpx.Request]:
    """Record provider calls the app built, and do not let them leave the process."""
    captured: list[httpx.Request] = []
    original = httpx.Client.send

    def send(self, request, **kwargs):
        if request.url.host == "testserver":
            return original(self, request, **kwargs)
        captured.append(request)
        return _provider_response(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return captured


def _user_count(email: str) -> int:
    from sqlalchemy import func, select

    from app import db
    from app.models import User

    with db.SessionLocal() as session:
        count = session.scalar(
            select(func.count()).select_from(User).where(User.email == email.lower())
        )
    return int(count or 0)


def _session_count(email: str) -> int:
    from sqlalchemy import func, select

    from app import db
    from app.models import User, UserSession

    with db.SessionLocal() as session:
        count = session.scalar(
            select(func.count())
            .select_from(UserSession)
            .join(User, User.id == UserSession.user_id)
            .where(User.email == email.lower())
        )
    return int(count or 0)


def _usage(user_id: str) -> tuple[int, int]:
    from sqlalchemy import text

    from app import db

    with db.SessionLocal() as session:
        row = session.execute(
            text(
                """
                SELECT COALESCE(SUM(requests), 0), COALESCE(SUM(tokens), 0)
                FROM llm_usage
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id},
        ).one()
    return int(row[0]), int(row[1])


def _install_account(email: str) -> str:
    """Insert the row public registration would persist, without using that route."""
    from app import db
    from app.auth_utils import hash_password
    from app.models import User

    with db.SessionLocal() as session:
        user = User(email=email.lower(), password_hash=hash_password(PASSWORD))
        session.add(user)
        session.commit()
        session.refresh(user)
        return str(user.id)


def _login(client, email: str) -> dict:
    response = client.post(
        "/api/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 200
    return response.json()


def _unit_vec(similarity: float) -> list[float]:
    values = [0.0] * DIM
    values[0] = similarity
    values[1] = math.sqrt(max(0.0, 1.0 - similarity * similarity))
    return values


def _seed_chunks(user_id: str, thread_id: str) -> None:
    from app import db
    from app.models import Document, VectorChunk

    with db.SessionLocal() as session:
        document = Document(
            thread_id=uuid.UUID(thread_id),
            user_id=uuid.UUID(user_id),
            file_path=f"{user_id}/{thread_id}/{uuid.uuid4()}.txt",
            file_name="notes.txt",
            file_size=24,
            file_type="text/plain",
            title="notes.txt",
            status="ready",
            embedding_model="sentence-transformers/all-MiniLM-L6-v2",
            chunk_count=2,
        )
        session.add(document)
        session.flush()
        for index, content in enumerate(("the sky is teal", "the sea is teal")):
            session.add(
                VectorChunk(
                    document_id=document.id,
                    thread_id=uuid.UUID(thread_id),
                    user_id=uuid.UUID(user_id),
                    content=content,
                    embedding=_unit_vec(0.9),
                    embedding_model="sentence-transformers/all-MiniLM-L6-v2",
                    chunk_index=index,
                )
            )
        session.commit()


def _patch_embeddings(monkeypatch) -> None:
    from app.services import embeddings as embeddings_service

    def embed(texts, **_kwargs):
        return [QUERY_VEC for _ in texts]

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)


def _ask(client, user_id: str, monkeypatch):
    _patch_embeddings(monkeypatch)
    thread = client.post("/api/threads", json={"title": "Notes"})
    assert thread.status_code == 201
    thread_id = thread.json()["id"]
    _seed_chunks(user_id, thread_id)
    return client.post(
        f"/api/threads/{thread_id}/messages",
        json={"content": "what color is the sky"},
    )


def _assert_no_server_key_use(captured: list[httpx.Request], user_id: str, response) -> None:
    assert _hosts_presenting_server_key(captured) == []
    assert _usage(user_id) == (0, 0)
    for secret in _server_key_material():
        assert secret not in response.text


def test_public_register_does_not_claim_operator_email(client, monkeypatch) -> None:
    email = _email("operator")
    _arm(monkeypatch, f"  {email.upper()}  ", openai=OPENAI_PLACEHOLDER)

    response = client.post(
        "/api/auth/register",
        json={"email": email.upper(), "password": PASSWORD},
    )

    assert _user_count(email) == 0
    assert _session_count(email) == 0
    assert response.status_code >= 400
    assert client.get("/api/auth/me").status_code == 401
    for secret in _server_key_material():
        assert secret not in response.text


def test_email_match_does_not_report_server_keys_configured(client, monkeypatch) -> None:
    email = _email("operator")
    _arm(
        monkeypatch,
        email,
        openai=OPENAI_PLACEHOLDER,
        xai=XAI_PLACEHOLDER,
        anthropic=ANTHROPIC_PLACEHOLDER,
    )
    _install_account(email)
    _login(client, email)

    response = client.get("/api/settings/llm")

    assert response.status_code == 200
    body = response.json()
    assert body["openai"]["configured"] is False
    assert body["xai"]["configured"] is False
    assert body["anthropic"]["configured"] is False
    for secret in _server_key_material():
        assert secret not in response.text


def test_email_match_cannot_select_provider_with_only_a_server_key(client, monkeypatch) -> None:
    email = _email("operator")
    _arm(
        monkeypatch,
        email,
        openai=OPENAI_PLACEHOLDER,
        xai=XAI_PLACEHOLDER,
        anthropic=ANTHROPIC_PLACEHOLDER,
    )
    _install_account(email)
    _login(client, email)

    for provider in ("openai", "xai", "anthropic"):
        saved = client.put("/api/settings/llm", json={"chat_provider": provider})
        assert saved.status_code == 422
        for secret in _server_key_material():
            assert secret not in saved.text


def test_email_match_openai_chat_does_not_use_server_key(
    client, monkeypatch, outbound
) -> None:
    email = _email("operator")
    _arm(monkeypatch, email, openai=OPENAI_PLACEHOLDER)
    user_id = _install_account(email)
    _login(client, email)

    posted = _ask(client, user_id, monkeypatch)

    _assert_no_server_key_use(outbound, user_id, posted)
    assert posted.status_code == 403


def test_email_match_xai_chat_does_not_use_server_key(
    client, monkeypatch, outbound
) -> None:
    email = _email("operator")
    _arm(monkeypatch, email, xai=XAI_PLACEHOLDER)
    user_id = _install_account(email)
    _login(client, email)
    saved = client.put("/api/settings/llm", json={"chat_provider": "xai"})

    posted = _ask(client, user_id, monkeypatch)

    _assert_no_server_key_use(outbound, user_id, posted)
    assert saved.status_code == 422
    assert posted.status_code == 403


def test_email_match_anthropic_chat_does_not_use_server_key(
    client, monkeypatch, outbound
) -> None:
    email = _email("operator")
    _arm(monkeypatch, email, anthropic=ANTHROPIC_PLACEHOLDER)
    user_id = _install_account(email)
    _login(client, email)
    saved = client.put("/api/settings/llm", json={"chat_provider": "anthropic"})

    posted = _ask(client, user_id, monkeypatch)

    _assert_no_server_key_use(outbound, user_id, posted)
    assert saved.status_code == 422
    assert posted.status_code == 403


def test_empty_operator_email_does_not_grant_server_key(
    client, monkeypatch, outbound
) -> None:
    _arm(monkeypatch, "", openai=OPENAI_PLACEHOLDER)
    email = _email("member")
    registered = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert registered.status_code == 201
    user_id = registered.json()["id"]

    settings_response = client.get("/api/settings/llm")
    posted = _ask(client, user_id, monkeypatch)

    assert settings_response.json()["openai"]["configured"] is False
    _assert_no_server_key_use(outbound, user_id, posted)
    assert posted.status_code == 403


def test_other_account_cannot_use_operator_server_key(
    client, monkeypatch, outbound
) -> None:
    _arm(monkeypatch, _email("operator"), openai=OPENAI_PLACEHOLDER)
    email = _email("member")
    registered = client.post(
        "/api/auth/register", json={"email": email, "password": PASSWORD}
    )
    assert registered.status_code == 201
    user_id = registered.json()["id"]

    settings_response = client.get("/api/settings/llm")
    posted = _ask(client, user_id, monkeypatch)

    assert settings_response.json()["openai"]["configured"] is False
    _assert_no_server_key_use(outbound, user_id, posted)
    assert posted.status_code == 403
