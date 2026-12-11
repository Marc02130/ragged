"""Question embedding must be budgeted before the local model runs.

Spec for the question route and ``rag.answer`` (the only caller):

- Every question consumes one request from ``settings.LLM_REQUEST_BUDGET_PER_USER``
  before the local embedding model runs, including a user with no chat credential.
  A question past that budget is HTTP 429. The model is not called, and no
  conversation row is inserted.
- ``settings.MAX_CONVERSATION_ROWS_PER_USER`` caps stored conversation rows for
  that user across every thread. A question inserts one user row and one
  assistant row, so it is refused with HTTP 429 before embedding when
  ``existing_rows + 2`` would exceed the cap. Nothing is inserted for the
  refused question.
- Both limits are per authenticated user. Spending one user's budget or filling
  one user's rows does not block another user. A question posted to a thread
  the caller does not own does not embed, does not write either user's rows,
  and does not spend the caller's question budget.
- The budget and the row cap are reserved atomically before embedding. Overlapping
  questions cannot all pass a check and then embed.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import settings
from app.services import embeddings as embeddings_service

pytestmark = [pytest.mark.unit]

_PASSWORD = "correct-horse"
_USER_CHAT_KEY = "example-user-chat-key"
_OPERATOR_KEY = "example-operator-key"


class EmbedProbe:
    """Stand-in for fastembed's synchronous ``TextEmbedding.embed`` generator.

    The product calls ``model.embed(batch)`` on the request thread and consumes
    every yielded vector before it continues. This probe records that call and
    can block inside it so overlapping requests are visible.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.entered = 0
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.release.set()
        probe = self

        class Model:
            def __init__(self, model_name: str, **kwargs: object) -> None:
                self.model_name = model_name

            def embed(
                self,
                documents: str | list[str],
                batch_size: int = 256,
                parallel: int | None = None,
                **kwargs: object,
            ) -> Iterator[list[float]]:
                docs = [documents] if isinstance(documents, str) else list(documents)
                with probe.lock:
                    probe.entered += 1
                    probe.calls.append(docs)
                if not probe.release.wait(timeout=8):
                    raise TimeoutError("embedding gate was not released")
                width = settings.EMBEDDING_DIM
                for _doc in docs:
                    yield [0.01] * width

        self.Model = Model

    def reset(self) -> None:
        with self.lock:
            self.calls.clear()
            self.entered = 0
        self.release.set()


def _assign_cap(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    name = "MAX_CONVERSATION_ROWS_PER_USER"
    if name in type(settings).model_fields:
        monkeypatch.setattr(settings, name, value)
        return
    object.__setattr__(settings, name, value)


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[EmbedProbe]:
    import fastembed

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-not-set")
    monkeypatch.setattr(settings, "XAI_API_KEY", "")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(settings, "OPERATOR_ACCOUNT_EMAIL", "")
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 1)
    _assign_cap(monkeypatch, 100_000)
    created = EmbedProbe()
    monkeypatch.setattr(embeddings_service, "_model", None)
    monkeypatch.setattr(fastembed, "TextEmbedding", created.Model)
    yield created
    embeddings_service._model = None
    if "MAX_CONVERSATION_ROWS_PER_USER" not in type(settings).model_fields:
        try:
            object.__delattr__(settings, "MAX_CONVERSATION_ROWS_PER_USER")
        except AttributeError:
            pass


def _email() -> str:
    return f"budget-{uuid.uuid4().hex[:12]}@example.com"


def _register(client) -> dict:
    response = client.post(
        "/api/auth/register",
        json={"email": _email(), "password": _PASSWORD},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _open_thread(client, title: str = "Ask") -> str:
    response = client.post("/api/threads", json={"title": title})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _ask(client, thread_id: str, content: str):
    return client.post(
        f"/api/threads/{thread_id}/messages",
        json={"content": content},
    )


def _use_session(client, token: str) -> None:
    # httpx 0.28+ keeps the cookie from the last Set-Cookie beside a same-named
    # jar entry, and the request then sends the newer session. Clear first, the
    # same way session-revocation tests install a copied cookie.
    client.cookies.clear()
    client.cookies.set(settings.COOKIE_NAME, token)


def _row_count(user_id: str) -> int:
    from app import db
    from app.models import Conversation

    with db.SessionLocal() as session:
        count = session.scalar(
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.user_id == uuid.UUID(user_id))
        )
    return int(count or 0)


def _contents(user_id: str) -> list[str]:
    from app import db
    from app.models import Conversation

    with db.SessionLocal() as session:
        rows = session.scalars(
            select(Conversation.content).where(Conversation.user_id == uuid.UUID(user_id))
        ).all()
    return list(rows)


def _ensure_llm_settings(user_id: str) -> None:
    """Create the settings row before overlapping questions.

    ``resolve_chat_credential`` inserts that row on first use. Concurrent
    first inserts collide on the primary key and hide the budget race.
    """
    from app import db
    from app.models import UserLlmSettings

    with db.SessionLocal() as session:
        key = uuid.UUID(user_id)
        if session.get(UserLlmSettings, key) is None:
            session.add(UserLlmSettings(user_id=key, chat_provider="openai"))
            session.commit()


def _seed_chunk(user_id: str, thread_id: str) -> None:
    from app import db
    from app.models import Document, VectorChunk

    embedding = [1.0] + [0.0] * (settings.EMBEDDING_DIM - 1)
    with db.SessionLocal() as session:
        doc = Document(
            thread_id=uuid.UUID(thread_id),
            user_id=uuid.UUID(user_id),
            file_path=f"{user_id}/{thread_id}/{uuid.uuid4()}.txt",
            file_name="notes.txt",
            file_size=12,
            file_type="text/plain",
            title="notes.txt",
            status="ready",
            embedding_model=settings.EMBEDDING_MODEL,
            chunk_count=1,
        )
        session.add(doc)
        session.flush()
        session.add(
            VectorChunk(
                document_id=doc.id,
                thread_id=uuid.UUID(thread_id),
                user_id=uuid.UUID(user_id),
                content="the sky is teal",
                embedding=embedding,
                embedding_model=settings.EMBEDDING_MODEL,
                chunk_index=0,
            )
        )
        session.commit()


def _wait_until_stable(probe: EmbedProbe, workers: list[threading.Thread]) -> int:
    deadline = time.monotonic() + 5
    last = -1
    stable_at: float | None = None
    while time.monotonic() < deadline:
        current = probe.entered
        alive = any(worker.is_alive() for worker in workers)
        if current != last:
            last = current
            stable_at = time.monotonic()
        elif stable_at is not None and time.monotonic() - stable_at >= 0.4:
            if current > 0 or not alive:
                break
        if not alive:
            break
        time.sleep(0.02)
    return probe.entered


def _finish(workers: list[threading.Thread], probe: EmbedProbe) -> None:
    probe.release.set()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)


def test_placeholder_key_budget_stops_before_local_embed(client, probe: EmbedProbe) -> None:
    user = _register(client)
    thread_id = _open_thread(client)
    allowed = "a" * 8000
    refused = "b" * 8000

    first = _ask(client, thread_id, allowed)
    assert first.status_code == 200, first.text
    assert probe.entered == 1
    assert probe.calls == [[allowed]]
    assert _row_count(user["id"]) == 2
    assert allowed in _contents(user["id"])

    second = _ask(client, thread_id, refused)
    assert second.status_code == 429, second.text
    assert probe.entered == 1
    assert probe.calls == [[allowed]]
    assert _row_count(user["id"]) == 2
    assert refused not in _contents(user["id"])
    listed = client.get(f"/api/threads/{thread_id}/messages")
    assert listed.status_code == 200
    assert [row["content"] for row in listed.json()] == [
        allowed,
        first.json()["assistant_message"]["content"],
    ]


def test_zero_request_budget_stores_nothing(client, probe: EmbedProbe, monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 0)
    user = _register(client)
    thread_id = _open_thread(client)
    response = _ask(client, thread_id, "unmetered question")
    assert response.status_code == 429, response.text
    assert probe.entered == 0
    assert _row_count(user["id"]) == 0


def test_question_budget_is_per_user(client, probe: EmbedProbe) -> None:
    first_user = _register(client)
    first_token = client.cookies.get(settings.COOKIE_NAME)
    first_thread = _open_thread(client)
    assert _ask(client, first_thread, "first user question").status_code == 200
    assert _ask(client, first_thread, "first user again").status_code == 429

    second_user = _register(client)
    second_thread = _open_thread(client)
    allowed = _ask(client, second_thread, "second user question")
    assert allowed.status_code == 200, allowed.text
    assert _row_count(second_user["id"]) == 2

    _use_session(client, first_token)
    blocked = _ask(client, first_thread, "first user still blocked")
    assert blocked.status_code == 429, blocked.text
    assert _row_count(first_user["id"]) == 2
    assert probe.entered == 2


def test_row_cap_refuses_pair_that_would_exceed_before_embed(
    client, probe: EmbedProbe, monkeypatch
) -> None:
    _assign_cap(monkeypatch, 3)
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 100)
    user = _register(client)
    first_thread = _open_thread(client, "One")
    second_thread = _open_thread(client, "Two")

    first = _ask(client, first_thread, "fits under the cap")
    assert first.status_code == 200, first.text
    assert _row_count(user["id"]) == 2
    assert probe.entered == 1

    refused = _ask(client, second_thread, "would store the third and fourth rows")
    assert refused.status_code == 429, refused.text
    assert probe.entered == 1
    assert _row_count(user["id"]) == 2
    assert "would store the third and fourth rows" not in _contents(user["id"])


def test_row_cap_does_not_block_another_user(client, probe: EmbedProbe, monkeypatch) -> None:
    _assign_cap(monkeypatch, 2)
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 100)
    owner = _register(client)
    owner_token = client.cookies.get(settings.COOKIE_NAME)
    owner_thread = _open_thread(client)
    assert _ask(client, owner_thread, "fills the cap").status_code == 200
    assert _ask(client, owner_thread, "over the cap").status_code == 429

    other = _register(client)
    other_thread = _open_thread(client)
    allowed = _ask(client, other_thread, "other user still asks")
    assert allowed.status_code == 200, allowed.text
    assert _row_count(other["id"]) == 2
    assert _row_count(owner["id"]) == 2

    _use_session(client, owner_token)
    assert _ask(client, owner_thread, "owner still capped").status_code == 429
    assert probe.entered == 2


def test_unowned_thread_does_not_embed_or_spend_budget(client, probe: EmbedProbe) -> None:
    owner = _register(client)
    owner_thread = _open_thread(client)
    attacker = _register(client)
    attacker_thread = _open_thread(client)

    missing = _ask(client, owner_thread, "ask in someone else's thread")
    assert missing.status_code == 404, missing.text
    assert probe.entered == 0
    assert _row_count(owner["id"]) == 0
    assert _row_count(attacker["id"]) == 0

    own = _ask(client, attacker_thread, "budget still available")
    assert own.status_code == 200, own.text
    assert probe.entered == 1
    assert _row_count(attacker["id"]) == 2
    assert _row_count(owner["id"]) == 0


def test_budget_applies_when_retrieval_finds_a_chunk(client, probe: EmbedProbe) -> None:
    user = _register(client)
    thread_id = _open_thread(client)
    _seed_chunk(user["id"], thread_id)

    first = _ask(client, thread_id, "what color is the sky?")
    assert first.status_code == 200, first.text
    assert first.json()["assistant_message"]["sources"]
    assert probe.entered == 1

    second = _ask(client, thread_id, "ask again after the budget")
    assert second.status_code == 429, second.text
    assert probe.entered == 1
    assert _row_count(user["id"]) == 2


def test_personal_key_over_budget_still_skips_embed(client, probe: EmbedProbe) -> None:
    from app.services.llm_budget import LlmBudgetExceeded, reserve

    user = _register(client)
    saved = client.put(
        "/api/settings/llm",
        json={"openai_api_key": _USER_CHAT_KEY, "chat_provider": "openai"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["openai"]["configured"] is True
    reserve(uuid.UUID(user["id"]), 1)
    with pytest.raises(LlmBudgetExceeded):
        reserve(uuid.UUID(user["id"]), 1)

    thread_id = _open_thread(client)
    response = _ask(client, thread_id, "credentialed and over budget")
    assert response.status_code == 429, response.text
    assert probe.entered == 0
    assert _row_count(user["id"]) == 0


def test_operator_key_rejects_other_users_before_embed(
    client, probe: EmbedProbe, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "OPENAI_API_KEY", _OPERATOR_KEY)
    monkeypatch.setattr(settings, "OPERATOR_ACCOUNT_EMAIL", "operator@example.com")
    user = _register(client)
    thread_id = _open_thread(client)
    response = _ask(client, thread_id, "non-operator with a reserved server key")
    assert response.status_code == 403, response.text
    assert probe.entered == 0
    assert _row_count(user["id"]) == 0


def _run_overlapping(workers: list[threading.Thread], probe: EmbedProbe) -> int:
    probe.reset()
    probe.release.clear()
    for worker in workers:
        worker.start()
    overlapped = _wait_until_stable(probe, workers)
    _finish(workers, probe)
    return overlapped


def test_concurrent_question_budget_reserves_before_embed(
    client, probe: EmbedProbe, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 1)
    _assign_cap(monkeypatch, 100_000)
    user = _register(client)
    thread_id = _open_thread(client)
    _ensure_llm_settings(user["id"])
    codes: list[int] = []
    errors: list[str] = []

    def once(index: int) -> None:
        from app import db
        from app.models import User
        from app.services import rag as rag_service

        try:
            with db.SessionLocal() as session:
                row = session.get(User, uuid.UUID(user["id"]))
                assert row is not None
                rag_service.answer(session, row, uuid.UUID(thread_id), f"overlap budget {index}")
            codes.append(200)
        except HTTPException as exc:
            codes.append(exc.status_code)
        except Exception as exc:  # noqa: BLE001 — surface the failure in the assertion
            errors.append(repr(exc))

    workers = [threading.Thread(target=once, args=(index,)) for index in range(4)]
    overlapped = _run_overlapping(workers, probe)

    assert not errors, errors
    assert overlapped <= 1
    assert probe.entered <= 1
    assert sorted(codes) == [200, 429, 429, 429]
    assert _row_count(user["id"]) == 2


def test_concurrent_posts_reserve_the_route_budget_before_embed(
    client, probe: EmbedProbe
) -> None:
    user = _register(client)
    thread_id = _open_thread(client)
    _ensure_llm_settings(user["id"])
    token = client.cookies.get(settings.COOKIE_NAME)
    codes: list[int] = []
    errors: list[str] = []

    def once(index: int) -> None:
        try:
            response = client.post(
                f"/api/threads/{thread_id}/messages",
                json={"content": f"route overlap {index}"},
                headers={"cookie": f"{settings.COOKIE_NAME}={token}"},
            )
            codes.append(response.status_code)
        except Exception as exc:  # noqa: BLE001 — surface client races in the assertion
            errors.append(repr(exc))

    workers = [threading.Thread(target=once, args=(index,)) for index in range(4)]
    overlapped = _run_overlapping(workers, probe)

    assert not errors, errors
    assert overlapped <= 1
    assert probe.entered <= 1
    assert sorted(codes) == [200, 429, 429, 429]
    assert _row_count(user["id"]) == 2


def test_concurrent_row_cap_reserves_before_embed(
    client, probe: EmbedProbe, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "LLM_REQUEST_BUDGET_PER_USER", 100)
    _assign_cap(monkeypatch, 2)
    user = _register(client)
    thread_id = _open_thread(client)
    _ensure_llm_settings(user["id"])
    codes: list[int] = []
    errors: list[str] = []

    def once(index: int) -> None:
        from app import db
        from app.models import User
        from app.services import rag as rag_service

        try:
            with db.SessionLocal() as session:
                row = session.get(User, uuid.UUID(user["id"]))
                assert row is not None
                rag_service.answer(session, row, uuid.UUID(thread_id), f"overlap cap {index}")
            codes.append(200)
        except HTTPException as exc:
            codes.append(exc.status_code)
        except Exception as exc:  # noqa: BLE001 — surface the failure in the assertion
            errors.append(repr(exc))

    workers = [threading.Thread(target=once, args=(index,)) for index in range(4)]
    overlapped = _run_overlapping(workers, probe)

    assert not errors, errors
    assert overlapped <= 1
    assert probe.entered <= 1
    assert sorted(codes) == [200, 429, 429, 429]
    assert _row_count(user["id"]) == 2
