"""Operator chat-key fallback must not be an open quota, and every account needs a budget.

These tests exercise register -> thread -> POST /api/threads/{id}/messages. That handler
calls rewrite, then retrieval grading, then the answer completion. Each of those calls
``chat.complete``, which posts to OpenAI, xAI, or Anthropic with whatever
``resolve_key`` returns.

While the bug is present a newly registered account with no personal key still causes
those posts, authenticated with the operator environment key, and further questions
keep causing posts. The tests fail in that state on purpose. They pass once:

* ``OPERATOR_ACCOUNT_EMAIL`` is the only account that may use ``OPENAI_API_KEY``,
  ``XAI_API_KEY``, or ``ANTHROPIC_API_KEY``. Comparison is case-insensitive. An empty
  value means nobody may use those environment keys. Every other account must have
  saved its own key for the selected provider. ``POST /api/threads/{id}/messages``
  then returns 400 or 403 and does not call the provider (not rewrite, not grading,
  not the answer).
* ``LLM_REQUEST_BUDGET_PER_USER`` is the maximum number of provider calls per user
  across rewrite, grading, and answer. ``LLM_TOKEN_BUDGET_PER_USER`` is the maximum
  sum of ``max_tokens`` reserved for those calls. Both limits are read on every
  attempt from the environment variable of that name, or from the attribute of the
  same name on ``app.config.settings`` when the environment variable is unset.
  The next call that would exceed either limit is not sent. The message returns 429.
  Counters are per user and survive later requests in the same process. Limits are
  not cached for the process lifetime.

Placeholders below are not real credentials.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

pytestmark = [pytest.mark.unit]

API_ROOT = Path(__file__).resolve().parents[2] / "api"
PROVIDERS = ("openai", "xai", "anthropic")
OPERATOR_KEYS = {
    "openai": "operator-fallback-openai",
    "xai": "operator-fallback-xai",
    "anthropic": "operator-fallback-anthropic",
}
PERSONAL_KEYS = {
    "openai": "user-owned-openai",
    "xai": "user-owned-xai",
    "anthropic": "user-owned-anthropic",
}
ENV_FIELDS = {
    "openai": "OPENAI_API_KEY",
    "xai": "XAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}
QUESTION = "What did we find about the teal measurement?"
FINDING_A = (
    "We found the morning measurement stayed teal across the repeated sample. "
    "The result was associated with the same instrument reading and did not drift."
)
FINDING_B = (
    "We found a second sample on the same morning was also teal. "
    "These findings showed that the color reading was stable."
)
QUERY_VEC = [1.0] + [0.0] * 383
NO_KEY_STATUSES = {400, 403}
HUGE_TOKEN_BUDGET = 1_000_000
HUGE_REQUEST_BUDGET = 1_000


@dataclass
class ProviderCall:
    path: str
    credential: str
    body: dict
    prompt: str
    kind: str


def _kind(prompt: str) -> str:
    if "Filter retrieved chunks" in prompt and "CHUNKS:" in prompt:
        return "grade"
    if "CURRENT QUESTION:" in prompt and "Do not answer the question." in prompt:
        return "rewrite"
    if "You are a document Q&A assistant" in prompt and "SOURCES:" in prompt:
        return "answer"
    return "other"


def _reply(kind: str) -> str:
    if kind == "rewrite":
        return json.dumps(
            {
                "rewrite": "teal measurement result",
                "aliases": ["teal"],
                "hyde": [
                    "A news lede about a teal measurement.",
                    "A personal note about a teal measurement.",
                ],
            }
        )
    if kind == "grade":
        return json.dumps({"keep": [1, 2]})
    return "The notes record a teal measurement."


def _chat_completion(model: str, content: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 1},
    }


def _anthropic_message(content: str) -> dict:
    return {
        "content": [{"type": "text", "text": content}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


class _ProviderHandler(BaseHTTPRequestHandler):
    calls: list[ProviderCall]

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        body = json.loads(raw.decode())
        prompt = body["messages"][0]["content"]
        kind = _kind(prompt)
        x_api_key = self.headers.get("x-api-key")
        authorization = self.headers.get("Authorization") or ""
        if x_api_key:
            credential = x_api_key
        elif authorization.lower().startswith("bearer "):
            credential = authorization.split(" ", 1)[1]
        else:
            credential = ""
        self.calls.append(
            ProviderCall(
                path=self.path,
                credential=credential,
                body=body,
                prompt=prompt,
                kind=kind,
            )
        )
        if x_api_key or self.path.rstrip("/").endswith("/messages"):
            payload = _anthropic_message(_reply(kind))
        else:
            payload = _chat_completion(str(body.get("model") or ""), _reply(kind))
        encoded = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, fmt: str, *args) -> None:
        return


class ProviderCapture:
    def __init__(self) -> None:
        self.calls: list[ProviderCall] = []
        handler = type("Handler", (_ProviderHandler,), {"calls": self.calls})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)
        self._server.server_close()

    def clear(self) -> None:
        self.calls.clear()

    def kinds(self) -> list[str]:
        return [call.kind for call in self.calls]


def _psycopg_url(url: str) -> str:
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _upgrade(url: str) -> None:
    os.environ["DATABASE_URL"] = url
    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def _can_connect(url: str) -> bool:
    from sqlalchemy import create_engine

    try:
        engine = create_engine(url, pool_pre_ping=True)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        engine.dispose()
    except Exception:
        return False
    return True


@pytest.fixture(scope="session")
def budget_database_url(request: pytest.FixtureRequest) -> str:
    override = os.environ.get("RAG_TEST_DATABASE_URL")
    if override:
        url = _psycopg_url(override)
        _upgrade(url)
        return url
    if shutil.which("docker"):
        return request.getfixturevalue("postgres_url")
    url = os.environ.get("DATABASE_URL")
    if url and _can_connect(_psycopg_url(url)):
        url = _psycopg_url(url)
        _upgrade(url)
        return url
    pytest.skip("postgres with pgvector is not available")


@pytest.fixture
def api_client(budget_database_url: str) -> Iterator[TestClient]:
    from app import db
    from app.main import app

    db.configure_engine(budget_database_url)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[ProviderCapture]:
    capture = ProviderCapture()
    monkeypatch.setenv("OPENAI_BASE_URL", capture.base)
    from app.config import settings
    from app.services import embeddings as embeddings_service

    monkeypatch.setattr(settings, "XAI_BASE_URL", capture.base)
    monkeypatch.setattr(settings, "ANTHROPIC_API_URL", f"{capture.base}/messages")
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(
        embeddings_service,
        "embed_texts",
        lambda texts, user=None, session=None: [list(QUERY_VEC) for _ in texts],
    )
    try:
        yield capture
    finally:
        capture.close()


def _email() -> str:
    return f"quota-{uuid.uuid4().hex[:12]}@example.com"


def _set_limits(
    monkeypatch: pytest.MonkeyPatch,
    *,
    operator_email: str,
    request_budget: int,
    token_budget: int,
) -> None:
    """Publish the contract limits both as env vars and settings attributes.

    The check has to read one of those on each provider attempt. Assigning an
    attribute the Settings model does not declare yet uses object.__setattr__,
    because a normal assignment raises before the fix adds the field.
    """

    monkeypatch.setenv("OPERATOR_ACCOUNT_EMAIL", operator_email)
    monkeypatch.setenv("LLM_REQUEST_BUDGET_PER_USER", str(request_budget))
    monkeypatch.setenv("LLM_TOKEN_BUDGET_PER_USER", str(token_budget))
    from app.config import settings

    object.__setattr__(settings, "OPERATOR_ACCOUNT_EMAIL", operator_email)
    object.__setattr__(settings, "LLM_REQUEST_BUDGET_PER_USER", request_budget)
    object.__setattr__(settings, "LLM_TOKEN_BUDGET_PER_USER", token_budget)


def _set_operator_keys(monkeypatch: pytest.MonkeyPatch, provider: str) -> str:
    from app.config import settings

    chosen = ""
    for name in PROVIDERS:
        value = OPERATOR_KEYS[name] if name == provider else ""
        if name == "openai" and name != provider:
            value = "sk-not-set"
        monkeypatch.setattr(settings, ENV_FIELDS[name], value)
        if name == provider:
            chosen = value
    return chosen


def _register(client: TestClient, email: str | None = None) -> dict:
    payload = {"email": email or _email(), "password": "correct-horse"}
    response = client.post("/api/auth/register", json=payload)
    assert response.status_code == 201
    return response.json()


def _thread(client: TestClient) -> str:
    response = client.post("/api/threads", json={"title": "Quota"})
    assert response.status_code == 201
    return response.json()["id"]


def _select(client: TestClient, provider: str, personal_key: str | None = None) -> None:
    body: dict[str, str] = {}
    if personal_key is not None:
        body[f"{provider}_api_key"] = personal_key
    if provider != "openai" or personal_key is not None:
        body["chat_provider"] = provider
    if not body:
        return
    response = client.put("/api/settings/llm", json=body)
    if personal_key is None and response.status_code == 422:
        return
    assert response.status_code == 200


def _seed_two_hits(user_id: str, thread_id: str) -> None:
    from app import db
    from app.config import settings
    from app.models import Document, VectorChunk

    with db.SessionLocal() as session:
        document = Document(
            thread_id=uuid.UUID(thread_id),
            user_id=uuid.UUID(user_id),
            file_path=f"{user_id}/{thread_id}/{uuid.uuid4()}.txt",
            file_name="notes.txt",
            file_size=len(FINDING_A) + len(FINDING_B),
            file_type="text/plain",
            title="notes.txt",
            status="ready",
            embedding_model=settings.EMBEDDING_MODEL,
            chunk_count=2,
        )
        session.add(document)
        session.flush()
        for index, content in enumerate((FINDING_A, FINDING_B)):
            session.add(
                VectorChunk(
                    document_id=document.id,
                    thread_id=uuid.UUID(thread_id),
                    user_id=uuid.UUID(user_id),
                    content=content,
                    embedding=list(QUERY_VEC),
                    embedding_model=settings.EMBEDDING_MODEL,
                    chunk_index=index,
                )
            )
        session.commit()


def _ask(client: TestClient, thread_id: str, content: str = QUESTION):
    return client.post(f"/api/threads/{thread_id}/messages", json={"content": content})


def _assert_call_shape(call: ProviderCall, provider: str) -> None:
    from app.config import settings
    from app.services.llm_keys import CHAT_MODELS

    assert call.kind in {"rewrite", "grade", "answer"}
    assert call.body["model"] == CHAT_MODELS[provider]
    assert call.body["max_tokens"] == settings.OPENAI_MAX_TOKENS
    assert QUESTION in call.prompt
    if provider == "anthropic":
        assert call.path.rstrip("/").endswith("/messages")
    else:
        assert call.path.endswith("/chat/completions")


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_reject_unkeyed_user_before_rewrite_when_thread_has_no_chunks(
    api_client: TestClient,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    operator_key = _set_operator_keys(monkeypatch, provider_name)
    _set_limits(
        monkeypatch,
        operator_email="operator-only@example.com",
        request_budget=HUGE_REQUEST_BUDGET,
        token_budget=HUGE_TOKEN_BUDGET,
    )
    _register(api_client)
    _select(api_client, provider_name)
    thread_id = _thread(api_client)
    for _ in range(3):
        response = _ask(api_client, thread_id)
        assert response.status_code in NO_KEY_STATUSES
    assert provider.calls == []
    assert operator_key not in {call.credential for call in provider.calls}


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_reject_unkeyed_user_before_grade_and_answer(
    api_client: TestClient,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    _set_operator_keys(monkeypatch, provider_name)
    _set_limits(
        monkeypatch,
        operator_email="operator-only@example.com",
        request_budget=HUGE_REQUEST_BUDGET,
        token_budget=HUGE_TOKEN_BUDGET,
    )
    user = _register(api_client)
    _select(api_client, provider_name)
    thread_id = _thread(api_client)
    _seed_two_hits(user["id"], thread_id)
    response = _ask(api_client, thread_id)
    assert response.status_code in NO_KEY_STATUSES
    assert provider.kinds() == []


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_allow_operator_fallback_until_request_budget_is_spent(
    api_client: TestClient,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    operator_email = _email()
    operator_key = _set_operator_keys(monkeypatch, provider_name)
    _set_limits(
        monkeypatch,
        operator_email=operator_email,
        request_budget=3,
        token_budget=HUGE_TOKEN_BUDGET,
    )
    _register(api_client, operator_email)
    _select(api_client, provider_name)
    user_id = api_client.get("/api/auth/me").json()["id"]
    thread_id = _thread(api_client)
    _seed_two_hits(user_id, thread_id)

    first = _ask(api_client, thread_id)
    assert first.status_code == 200
    assert provider.kinds() == ["rewrite", "grade", "answer"]
    for call in provider.calls:
        _assert_call_shape(call, provider_name)
        assert call.credential == operator_key

    provider.clear()
    second = _ask(api_client, thread_id, content="What did we find about the teal measurement again?")
    assert second.status_code == 429
    assert provider.calls == []


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_stop_grade_and_answer_when_request_budget_allows_only_rewrite(
    api_client: TestClient,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    operator_email = _email()
    operator_key = _set_operator_keys(monkeypatch, provider_name)
    _set_limits(
        monkeypatch,
        operator_email=operator_email,
        request_budget=1,
        token_budget=HUGE_TOKEN_BUDGET,
    )
    _register(api_client, operator_email)
    _select(api_client, provider_name)
    user_id = api_client.get("/api/auth/me").json()["id"]
    thread_id = _thread(api_client)
    _seed_two_hits(user_id, thread_id)

    response = _ask(api_client, thread_id)
    assert response.status_code == 429
    assert len(provider.calls) <= 1
    assert "grade" not in provider.kinds()
    assert "answer" not in provider.kinds()
    for call in provider.calls:
        _assert_call_shape(call, provider_name)
        assert call.credential == operator_key
        assert call.kind == "rewrite"


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_refuse_before_the_call_when_token_reservation_exceeds_budget(
    api_client: TestClient,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    from app.config import settings

    operator_email = _email()
    _set_operator_keys(monkeypatch, provider_name)
    _set_limits(
        monkeypatch,
        operator_email=operator_email,
        request_budget=HUGE_REQUEST_BUDGET,
        token_budget=settings.OPENAI_MAX_TOKENS,
    )
    _register(api_client, operator_email)
    _select(api_client, provider_name)
    user_id = api_client.get("/api/auth/me").json()["id"]
    thread_id = _thread(api_client)
    _seed_two_hits(user_id, thread_id)

    response = _ask(api_client, thread_id)
    assert response.status_code == 429
    reserved = 0
    for call in provider.calls:
        _assert_call_shape(call, provider_name)
        reserved += int(call.body["max_tokens"])
        assert reserved <= settings.OPENAI_MAX_TOKENS
    assert len(provider.calls) <= 1
    assert "grade" not in provider.kinds()
    assert "answer" not in provider.kinds()

    provider.clear()
    follow_up = _ask(api_client, thread_id, content="What did we find about the teal measurement again?")
    assert follow_up.status_code == 429
    assert provider.calls == []


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_should_budget_personal_keys_separately_for_each_user(
    budget_database_url: str,
    provider: ProviderCapture,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    from app import db
    from app.main import app

    db.configure_engine(budget_database_url)
    operator_key = _set_operator_keys(monkeypatch, provider_name)
    personal_key = PERSONAL_KEYS[provider_name]
    _set_limits(
        monkeypatch,
        operator_email="operator-only@example.com",
        request_budget=3,
        token_budget=HUGE_TOKEN_BUDGET,
    )
    with TestClient(app) as first, TestClient(app) as second:
        user = _register(first)
        _select(first, provider_name, personal_key)
        thread_id = _thread(first)
        _seed_two_hits(user["id"], thread_id)
        opened = _ask(first, thread_id)
        assert opened.status_code == 200
        assert provider.kinds() == ["rewrite", "grade", "answer"]
        for call in provider.calls:
            _assert_call_shape(call, provider_name)
            assert call.credential == personal_key
            assert call.credential != operator_key

        provider.clear()
        blocked = _ask(first, thread_id, content="What did we find about the teal measurement again?")
        assert blocked.status_code == 429
        assert provider.calls == []

        other = _register(second)
        _select(second, provider_name, personal_key)
        other_thread = _thread(second)
        _seed_two_hits(other["id"], other_thread)
        allowed = _ask(second, other_thread)
        assert allowed.status_code == 200
        assert provider.kinds() == ["rewrite", "grade", "answer"]
        assert {call.credential for call in provider.calls} == {personal_key}
