"""Questions must not keep a pooled database connection while the chat provider runs.

Asking a question checks out a connection for the request transaction, then calls the
provider from query rewrite, hit grading, and the final answer before that transaction
commits. The shipping pool is DB_POOL_SIZE + DB_MAX_OVERFLOW per API process
(docker-compose starts two processes). These tests require the connection to be back
in the pool before any of those provider calls, so sign-in, readiness, and upload still
get a connection while questions are waiting on the provider.

They fail while the request transaction stays open across that wait.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Iterator
from urllib.parse import urlparse

import httpx
import pytest
import uvicorn

from app.config import settings
from app.services.rag import GRADE_INSTRUCTIONS
from app.services.rewrite import REWRITE_INSTRUCTIONS

pytestmark = pytest.mark.unit

PASSWORD = "correct-horse"
PLACEHOLDER_KEY = "placeholder-not-a-real-key"
QUESTION = "what color is the sky"
ANSWER = "The sky is teal."
REWRITE_BODY = (
    '{"rewrite":"what color is the sky","aliases":["teal"],'
    '"hyde":["The sky was teal today.","I saw a teal sky."]}'
)
GRADE_BODY = '{"keep": [1, 2]}'
DIM = 384

_PROVIDER_HOSTS = {
    "api.openai.com",
    urlparse(settings.XAI_BASE_URL).hostname,
    urlparse(settings.ANTHROPIC_API_URL).hostname,
}


class _Gate:
    """Observes provider HTTP sends and can hold them open."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.samples: list[tuple[str, int]] = []
        self.hold = False
        self.release = threading.Event()
        self.release.set()
        self.inside = 0
        self.target = 0
        self.full = threading.Event()

    def reset(self, *, hold: bool, target: int) -> None:
        with self.lock:
            self.samples.clear()
            self.inside = 0
        self.hold = hold
        self.target = target
        self.full.clear()
        if hold:
            self.release.clear()
        else:
            self.release.set()

    def note(self, phase: str, checked_out: int) -> None:
        with self.lock:
            self.samples.append((phase, checked_out))
            self.inside += 1
            reached = self.inside
        if self.hold and reached >= self.target:
            self.full.set()
        if self.hold:
            self.release.wait(timeout=20)


_gate = _Gate()
_real_send = httpx.Client.send


def _phase(request: httpx.Request) -> str:
    text = request.content.decode(errors="replace")
    if REWRITE_INSTRUCTIONS[:40] in text:
        return "rewrite"
    if GRADE_INSTRUCTIONS[:40] in text:
        return "grade"
    return "answer"


def _provider_payload(host: str, phase: str) -> dict:
    text = {"rewrite": REWRITE_BODY, "grade": GRADE_BODY, "answer": ANSWER}[phase]
    if host == urlparse(settings.ANTHROPIC_API_URL).hostname:
        return {"content": [{"type": "text", "text": text}]}
    return {
        "id": "chatcmpl-pool-hold",
        "object": "chat.completion",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
        ],
    }


def _send(self: httpx.Client, request: httpx.Request, *args, **kwargs):
    host = request.url.host
    if host not in _PROVIDER_HOSTS:
        return _real_send(self, request, *args, **kwargs)
    from app import db

    phase = _phase(request)
    _gate.note(phase, db.engine.pool.checkedout())
    payload = _provider_payload(host, phase)
    return httpx.Response(200, json=payload, request=request)


def _embed_without_model(texts: list[str], **_kwargs: object) -> list[list[float]]:
    vector = _unit_vec()
    return [vector for _ in texts]


def _unit_vec() -> list[float]:
    values = [0.0] * DIM
    values[0] = 1.0
    values[1] = math.sqrt(max(0.0, 1.0 - 1.0))
    return values


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _register(base: str) -> tuple[httpx.Client, dict]:
    client = httpx.Client(base_url=base, timeout=30)
    response = client.post(
        "/api/auth/register", json={"email": _email(), "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    return client, response.json()


def _save_key(client: httpx.Client, provider: str) -> None:
    field = f"{provider}_api_key"
    response = client.put(
        "/api/settings/llm",
        json={field: PLACEHOLDER_KEY, "chat_provider": provider},
    )
    assert response.status_code == 200, response.text
    assert response.json()["chat_provider"] == provider


def _thread(client: httpx.Client) -> str:
    response = client.post("/api/threads", json={"title": "Ask"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _seed_chunks(user_id: str, thread_id: str) -> None:
    from app import db
    from app.models import Document, VectorChunk

    vector = _unit_vec()
    with db.SessionLocal() as session:
        doc = Document(
            thread_id=uuid.UUID(thread_id),
            user_id=uuid.UUID(user_id),
            file_path=f"{user_id}/{thread_id}/{uuid.uuid4()}.txt",
            file_name="notes.txt",
            file_size=32,
            file_type="text/plain",
            title="notes.txt",
            status="ready",
            embedding_model=settings.EMBEDDING_MODEL,
            chunk_count=2,
        )
        session.add(doc)
        session.flush()
        for index, content in enumerate(("the sky is teal", "the lake is blue")):
            session.add(
                VectorChunk(
                    document_id=doc.id,
                    thread_id=uuid.UUID(thread_id),
                    user_id=uuid.UUID(user_id),
                    content=content,
                    embedding=vector,
                    embedding_model=settings.EMBEDDING_MODEL,
                    chunk_index=index,
                )
            )
        session.commit()


def _ask(client: httpx.Client, thread_id: str) -> httpx.Response:
    return client.post(
        f"/api/threads/{thread_id}/messages",
        json={"content": QUESTION},
        timeout=30,
    )


@pytest.fixture(scope="module")
def api_base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """One API process against local Postgres, with provider HTTP stopped in-process."""
    import os

    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import OperationalError

    from app import db
    from app.main import app
    from tests.conftest import _alembic_upgrade, _psycopg_url

    url = _psycopg_url(os.environ["DATABASE_URL"])
    try:
        probe = create_engine(url, pool_size=1, max_overflow=0)
        with probe.connect() as connection:
            connection.execute(text("SELECT 1"))
        probe.dispose()
    except OperationalError:
        pytest.skip("Postgres is not reachable at DATABASE_URL")

    upload_root = tmp_path_factory.mktemp("uploads")
    previous_upload = settings.UPLOAD_ROOT
    previous_provider = settings.EMBEDDING_PROVIDER
    settings.UPLOAD_ROOT = str(upload_root)
    settings.EMBEDDING_PROVIDER = "local"
    _alembic_upgrade(url)
    db.configure_engine(url)
    httpx.Client.send = _send  # type: ignore[method-assign]
    from app.services import embeddings as embeddings_service

    previous_embed = embeddings_service.embed_texts
    embeddings_service.embed_texts = _embed_without_model  # type: ignore[method-assign]

    sock_port = _free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=sock_port, log_level="warning", workers=1
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, name="api-pool-hold", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    started = False
    while time.monotonic() < deadline:
        try:
            health = httpx.get(f"http://127.0.0.1:{sock_port}/api/health", timeout=0.5)
            if health.status_code == 200:
                started = True
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    if not started:
        server.should_exit = True
        thread.join(timeout=5)
        httpx.Client.send = _real_send  # type: ignore[method-assign]
        embeddings_service.embed_texts = previous_embed  # type: ignore[method-assign]
        settings.UPLOAD_ROOT = previous_upload
        settings.EMBEDDING_PROVIDER = previous_provider
        pytest.fail("API process did not start")

    try:
        yield f"http://127.0.0.1:{sock_port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        httpx.Client.send = _real_send  # type: ignore[method-assign]
        embeddings_service.embed_texts = previous_embed  # type: ignore[method-assign]
        settings.UPLOAD_ROOT = previous_upload
        settings.EMBEDDING_PROVIDER = previous_provider
        db.engine.dispose()


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def fast_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep local-embedding control flow without loading the embedding model."""
    from app.services import embeddings as embeddings_service

    vector = _unit_vec()

    def embed(texts: list[str], **_kwargs: object) -> list[list[float]]:
        return [vector for _ in texts]

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")


def test_should_release_pool_connection_before_rewrite_grade_and_answer(
    api_base: str, fast_embeddings: None
) -> None:
    """Rewrite, grading, and the answer each call the provider. None may hold the pool."""
    client, user = _register(api_base)
    thread_id = _thread(client)
    _seed_chunks(user["id"], thread_id)
    problems: list[str] = []
    try:
        for provider in ("openai", "xai", "anthropic"):
            _save_key(client, provider)
            _gate.reset(hold=False, target=0)
            response = _ask(client, thread_id)
            if response.status_code != 200:
                problems.append(f"{provider} question returned {response.status_code}: {response.text}")
                continue
            content = response.json()["assistant_message"]["content"]
            if content != ANSWER:
                problems.append(f"{provider} answer was {content!r}")
            phases = [phase for phase, _held in _gate.samples]
            held = [count for _phase_name, count in _gate.samples]
            if phases != ["rewrite", "grade", "answer"]:
                problems.append(f"{provider} provider calls were {phases}")
            if held != [0, 0, 0]:
                problems.append(
                    f"{provider} kept a pooled connection checked out during {phases}: {held}"
                )
    finally:
        client.close()
    assert not problems, "; ".join(problems)


def test_should_keep_sign_in_ready_and_upload_available_while_questions_wait_on_provider(
    api_base: str, fast_embeddings: None
) -> None:
    """Enough in-flight questions to fill the pool must not block other database work."""
    from app import db

    capacity = settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW
    victim, victim_user = _register(api_base)
    victim_thread = _thread(victim)
    attackers: list[tuple[httpx.Client, str]] = []
    for _ in range(capacity):
        client, _user = _register(api_base)
        _save_key(client, "openai")
        attackers.append((client, _thread(client)))

    baseline = victim.post(
        f"/api/threads/{victim_thread}/documents",
        files={"files": ("before.txt", b"the sky is teal\n", "text/plain")},
        timeout=30,
    )
    assert baseline.status_code == 200, baseline.text

    errors: list[BaseException | str] = []
    _gate.reset(hold=True, target=capacity)

    def ask(client: httpx.Client, thread_id: str) -> None:
        try:
            response = _ask(client, thread_id)
            if response.status_code != 200:
                errors.append(f"{response.status_code} {response.text}")
        except Exception as exc:  # noqa: BLE001 — surface the worker failure
            errors.append(exc)

    threads = [
        threading.Thread(target=ask, args=(client, thread_id), daemon=True)
        for client, thread_id in attackers
    ]
    for thread in threads:
        thread.start()
    try:
        assert _gate.full.wait(20), f"questions never reached the provider: {errors}"
        problems = _probe_while_questions_wait(victim, victim_user["email"], victim_thread)
        held_while_waiting = [count for _phase, count in _gate.samples[:capacity]]
        if held_while_waiting != [0] * capacity:
            problems.append(f"connections checked out during provider wait: {held_while_waiting}")
        if db.engine.pool.checkedout() >= capacity:
            problems.append(
                f"pool still exhausted during provider wait: {db.engine.pool.checkedout()} of {capacity}"
            )
        assert not problems, "; ".join(problems)
    finally:
        _gate.release.set()
        for thread in threads:
            thread.join(timeout=20)
        victim.close()
        for client, _thread_id in attackers:
            client.close()


def _probe_while_questions_wait(victim: httpx.Client, email: str, thread_id: str) -> list[str]:
    """Sign-in, readiness, upload, and thread create must finish while questions wait."""
    problems: list[str] = []

    def run(label: str, call) -> None:
        try:
            response = call()
        except httpx.TimeoutException:
            problems.append(f"{label} timed out while questions waited on the provider")
            return
        if response.status_code >= 500 or response.status_code == 503:
            problems.append(f"{label} returned {response.status_code}: {response.text}")
        elif label == "sign-in" and response.status_code != 200:
            problems.append(f"sign-in returned {response.status_code}: {response.text}")
        elif label == "readiness" and response.status_code != 200:
            problems.append(f"readiness returned {response.status_code}: {response.text}")
        elif label == "upload" and response.status_code != 200:
            problems.append(f"upload returned {response.status_code}: {response.text}")
        elif label == "thread create" and response.status_code != 201:
            problems.append(f"thread create returned {response.status_code}: {response.text}")

    run("readiness", lambda: victim.get("/api/ready", timeout=3))
    run(
        "sign-in",
        lambda: victim.post(
            "/api/auth/login",
            json={"email": email, "password": PASSWORD},
            timeout=3,
        ),
    )
    run(
        "upload",
        lambda: victim.post(
            f"/api/threads/{thread_id}/documents",
            files={"files": ("notes.txt", b"the sky is teal\n", "text/plain")},
            timeout=3,
        ),
    )
    run(
        "thread create",
        lambda: victim.post("/api/threads", json={"title": "during questions"}, timeout=3),
    )
    return problems
