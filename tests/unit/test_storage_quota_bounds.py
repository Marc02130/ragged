"""Storage quotas must bound rows and the ingest queue, not only file bytes.

Creating a thread inserts a row with no count limit. Upload quotas add up
``file_size`` and cap how many files sit in one thread, so a signed-in user
can open many threads and store a few tiny files in each. Those rows (and, once
ingest runs, their vector chunks) are much larger than the byte counter, and
each accepted file is also appended to an in-memory ingest queue that has no
maximum length. These tests fail while that is true. They pass once:

- ``MAX_THREADS_PER_USER`` is at most 100 and ``POST /api/threads`` refuses
  the next thread without inserting a row. Archived threads still count.
  Deleting one frees one slot. A second account is not blocked.
- ``MAX_DOCUMENTS_PER_USER`` is at most 400 and an upload that would exceed it
  is refused with no new row and no new file, including when every thread in
  the batch still has room under ``MAX_FILES_PER_THREAD``. Failed rows count.
  Two uploads that race for the last slot cannot both commit.
- A stored document is charged at least 4096 bytes against
  ``MAX_TOTAL_SIZE_PER_USER`` (a 1-byte file's measured document row is about
  262 bytes, and a successful ingest adds a vector chunk of about 2253 bytes).
  Existing rows are charged that minimum too, and a batch that does not fit is
  refused entirely.
- ``INGEST_MAX_WAITING`` is at most 32 waiting jobs for the whole process.
  An upload that would grow the queue past that is refused with no new row
  and no new file, including a second account and overlapping requests.

Conversation rows are already capped by ``MAX_CONVERSATION_ROWS_PER_USER`` and
are not part of this hole.

The tests fail on purpose until those limits are enforced. Run:

    pytest tests/unit/test_storage_quota_bounds.py -o addopts=

Against a local database instead of Docker:

    RAG_USE_LOCAL_DB=1 DATABASE_URL=postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/DB \\
        pytest tests/unit/test_storage_quota_bounds.py -o addopts=
"""

from __future__ import annotations

import os
import shutil
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

pytestmark = pytest.mark.unit

# Obvious placeholder. Not a credential used anywhere else.
PLACEHOLDER_PASSWORD = "placeholder-password"
TINY = b"x"
NOTE = b"hello world notes"

# One account must stop at or before these counts. They match the product's
# capacity target (tens of threads, 20 files per thread) and stay far below
# a volume-filling number of rows.
THREAD_CEILING = 100
DOCUMENT_CEILING = 400
# Measured on PostgreSQL 16: a short document row is ~262 bytes and one
# vector(384) chunk is ~2253 bytes. 4096 covers both, plus a 4KiB file block.
MIN_STORED_BYTES = 4096
WAITING_CEILING = 32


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

    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16") as postgres:
        url = _psycopg_url(postgres.get_connection_url())
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url


@pytest.fixture(autouse=True)
def _fast_isolated_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from app.config import settings

    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", 4)
    return tmp_path


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _register(client: TestClient) -> str:
    response = client.post(
        "/api/auth/register",
        json={"email": _email(), "password": PLACEHOLDER_PASSWORD},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _count(model: type, user_id: str) -> int:
    from app import db

    with db.SessionLocal() as session:
        counted = session.scalar(
            select(func.count()).select_from(model).where(model.user_id == uuid.UUID(user_id))
        )
    return int(counted or 0)


def _paths(user_id: str) -> set[str]:
    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        return set(
            session.scalars(
                select(Document.file_path).where(Document.user_id == uuid.UUID(user_id))
            )
        )


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


def _assert_no_orphan_files(root: Path, user_id: str) -> None:
    extras = _files(root) - _paths(user_id)
    assert extras == set()


def _create_thread(client: TestClient):
    return client.post("/api/threads", json={"title": "notes"})


def _open_session(source: TestClient) -> TestClient:
    """A second client on the same signed-in cookie.

    Starlette's TestClient runs requests on one portal, so overlapping calls
    need their own client. Lifespan has no handlers; entering twice is safe.
    """
    opened = TestClient(source.app)
    opened.__enter__()
    opened.cookies.update(source.cookies)
    return opened


def _upload(client: TestClient, thread_id: str, payloads: list[bytes]):
    files = [
        ("files", (f"note-{index}.txt", payload, "text/plain"))
        for index, payload in enumerate(payloads)
    ]
    return client.post(f"/api/threads/{thread_id}/documents", files=files)


def _relax_count_caps(monkeypatch: pytest.MonkeyPatch, *, documents: int, threads: int) -> None:
    """Keep a byte or queue test from tripping a count cap that is not under test."""
    from app.config import settings

    if hasattr(settings, "MAX_THREADS_PER_USER"):
        monkeypatch.setattr(settings, "MAX_THREADS_PER_USER", threads)
    if hasattr(settings, "MAX_DOCUMENTS_PER_USER"):
        monkeypatch.setattr(settings, "MAX_DOCUMENTS_PER_USER", documents)
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", max(settings.MAX_FILES_PER_THREAD, 100))


def _skip_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave reserved rows in place without embedding them."""
    from app.services.ingest_queue import IngestBatch, queue

    monkeypatch.setattr(queue, "submit", lambda _user_id, _runs: IngestBatch([]))


def _waiting() -> int:
    from app.services.ingest_queue import queue

    with queue._lock:
        return sum(len(pending) for pending in queue._waiting.values())


def _running() -> int:
    from app.services.ingest_queue import queue

    with queue._lock:
        return queue._total_running


def test_should_reject_thread_creation_when_the_user_reaches_the_cap(
    client: TestClient,
) -> None:
    from app.main import app
    from app.models import Thread

    user_id = _register(client)
    created: list[str] = []
    refused = False
    for _ in range(THREAD_CEILING + 1):
        before = _count(Thread, user_id)
        response = _create_thread(client)
        after = _count(Thread, user_id)
        if response.status_code == 201:
            assert after == before + 1
            created.append(response.json()["id"])
            continue
        assert response.status_code == 413, response.text
        assert after == before
        refused = True
        break
    assert refused, f"created {len(created)} threads without a per-user cap"
    assert len(created) <= THREAD_CEILING
    cap = len(created)

    archived = client.post(f"/api/threads/{created[0]}/archive")
    assert archived.status_code == 200, archived.text
    still = _create_thread(client)
    assert still.status_code == 413, still.text
    assert _count(Thread, user_id) == cap

    removed = created.pop()
    assert client.delete(f"/api/threads/{removed}").status_code == 204
    assert _count(Thread, user_id) == cap - 1
    opened = _create_thread(client)
    assert opened.status_code == 201, opened.text
    created.append(opened.json()["id"])
    assert _count(Thread, user_id) == cap

    # One free slot. Two overlapping creates must not both insert.
    freed = created.pop()
    assert client.delete(f"/api/threads/{freed}").status_code == 204
    codes: list[int] = []
    barrier = threading.Barrier(2)
    racers = [_open_session(client), _open_session(client)]

    def _race(racer: TestClient) -> None:
        try:
            barrier.wait(timeout=5)
            codes.append(_create_thread(racer).status_code)
        finally:
            racer.__exit__(None, None, None)

    workers = [threading.Thread(target=_race, args=(racer,)) for racer in racers]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert _count(Thread, user_id) <= cap
    assert codes.count(201) <= 1
    while _count(Thread, user_id) < cap:
        refill = _create_thread(client)
        assert refill.status_code == 201, refill.text

    with TestClient(app) as other:
        _register(other)
        allowed = _create_thread(other)
        assert allowed.status_code == 201, allowed.text
    blocked = _create_thread(client)
    assert blocked.status_code == 413, blocked.text


def test_should_reject_uploads_when_the_user_reaches_the_document_cap(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import settings
    from app.models import Document, Thread

    _skip_ingest(monkeypatch)
    if hasattr(settings, "MAX_THREADS_PER_USER"):
        monkeypatch.setattr(settings, "MAX_THREADS_PER_USER", DOCUMENT_CEILING + 5)

    user_id = _register(client)
    threads: list[str] = []
    refused = False
    while _count(Document, user_id) <= DOCUMENT_CEILING:
        opened = _create_thread(client)
        assert opened.status_code == 201, opened.text
        thread_id = opened.json()["id"]
        threads.append(thread_id)
        before = _count(Document, user_id)
        before_files = _files(tmp_path)
        response = _upload(client, thread_id, [TINY])
        after = _count(Document, user_id)
        if after == before:
            assert response.status_code == 413, response.text
            assert _files(tmp_path) == before_files
            assert _count_for_thread(thread_id) == 0
            refused = True
            break
        assert after == before + 1
    assert refused, (
        f"stored {_count(Document, user_id)} documents across {len(threads)} threads "
        f"without a per-user document cap"
    )
    assert _count(Document, user_id) <= DOCUMENT_CEILING
    cap = _count(Document, user_id)
    _assert_no_orphan_files(tmp_path, user_id)

    # The last successful document is on threads[-2] when the final thread was refused,
    # or on threads[-1] if refusal happened after a row was not added on a new thread.
    # The refused upload was the only attempt on its thread, so an earlier thread holds a row.
    assert len(threads) >= 2
    holder = threads[-2]
    listed = client.get(f"/api/threads/{holder}/documents")
    assert listed.status_code == 200, listed.text
    victim_doc = listed.json()[0]["id"]
    assert client.delete(f"/api/threads/{holder}/documents/{victim_doc}").status_code == 204
    assert _count(Document, user_id) == cap - 1

    spare = threads[-1]
    assert _count_for_thread(spare) == 0
    codes: list[int] = []
    barrier = threading.Barrier(2)
    racers = [_open_session(client), _open_session(client)]

    def _race(racer: TestClient) -> None:
        try:
            barrier.wait(timeout=5)
            codes.append(_upload(racer, spare, [TINY]).status_code)
        finally:
            racer.__exit__(None, None, None)

    workers = [threading.Thread(target=_race, args=(racer,)) for racer in racers]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert _count(Document, user_id) <= cap
    assert _count_for_thread(spare) <= 1
    assert codes.count(201) + codes.count(202) <= 1
    _assert_no_orphan_files(tmp_path, user_id)

    # A batch that needs two slots when only one is free must not keep a row or a file.
    if _count(Document, user_id) < cap:
        filler = _upload(client, spare, [TINY])
        assert filler.status_code in (200, 202), filler.text
    assert _count(Document, user_id) == cap
    before_files = _files(tmp_path)
    batch = _upload(client, spare, [TINY, TINY])
    assert batch.status_code == 413, batch.text
    assert _count(Document, user_id) == cap
    assert _files(tmp_path) == before_files

    from app.main import app

    with TestClient(app) as other:
        other_id = _register(other)
        other_thread = _create_thread(other)
        assert other_thread.status_code == 201, other_thread.text
        allowed = _upload(other, other_thread.json()["id"], [TINY])
        assert allowed.status_code in (200, 202), allowed.text
        assert _count(Document, other_id) == 1
    assert _count(Thread, user_id) >= 1


def _count_for_thread(thread_id: str) -> int:
    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        counted = session.scalar(
            select(func.count())
            .select_from(Document)
            .where(Document.thread_id == uuid.UUID(thread_id))
        )
    return int(counted or 0)


def test_should_charge_a_minimum_size_per_stored_row_against_the_byte_quota(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import settings
    from app.models import Document

    _skip_ingest(monkeypatch)
    _relax_count_caps(monkeypatch, documents=1000, threads=1000)
    user_id = _register(client)
    first = _create_thread(client)
    second = _create_thread(client)
    assert first.status_code == 201 and second.status_code == 201
    first_id = first.json()["id"]
    second_id = second.json()["id"]

    # Park one tiny row while the byte budget is still large, then shrink it.
    parked = _upload(client, first_id, [TINY])
    assert parked.status_code in (200, 202), parked.text
    assert _count(Document, user_id) == 1

    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", MIN_STORED_BYTES * 2 - 1)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", MIN_STORED_BYTES * 2 - 1)
    before_files = _files(tmp_path)
    refused = _upload(client, second_id, [TINY])
    assert refused.status_code == 413, refused.text
    assert _count(Document, user_id) == 1
    assert _files(tmp_path) == before_files

    # A fresh account with room for three minimum-sized rows cannot store a
    # fourth 1-byte file, and can store at least one.
    with TestClient(client.app) as fresh:
        fresh_id = _register(fresh)
        thread = _create_thread(fresh)
        assert thread.status_code == 201, thread.text
        thread_id = thread.json()["id"]
        monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", MIN_STORED_BYTES * 3)
        monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", MIN_STORED_BYTES * 3)
        stored = 0
        stopped = False
        for _ in range((MIN_STORED_BYTES * 3) // MIN_STORED_BYTES + 2):
            before = _count(Document, fresh_id)
            response = _upload(fresh, thread_id, [TINY])
            after = _count(Document, fresh_id)
            if after == before:
                assert response.status_code == 413, response.text
                stopped = True
                break
            stored = after
        assert stopped, f"stored {stored} one-byte files inside a {MIN_STORED_BYTES * 3}-byte budget"
        assert 1 <= stored <= 3

        monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", MIN_STORED_BYTES * 3 - 1)
        monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", MIN_STORED_BYTES * 3 - 1)
        # This account already holds `stored` minimum charges, which may already
        # fill the smaller budget. Use a new account so the batch is the part
        # that crosses the line: one row, then two more in one request.
    with TestClient(client.app) as batch_user:
        batch_id = _register(batch_user)
        thread = _create_thread(batch_user)
        assert thread.status_code == 201, thread.text
        thread_id = thread.json()["id"]
        one = _upload(batch_user, thread_id, [TINY])
        assert one.status_code in (200, 202), one.text
        assert _count(Document, batch_id) == 1
        before_files = _files(tmp_path)
        batch = _upload(batch_user, thread_id, [TINY, TINY])
        assert batch.status_code == 413, batch.text
        assert _count(Document, batch_id) == 1
        assert _files(tmp_path) == before_files


def test_should_reject_uploads_when_the_ingest_queue_is_full(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import settings
    from app.main import app
    from app.models import Document
    from app.services import embeddings as embeddings_service

    _relax_count_caps(monkeypatch, documents=1000, threads=1000)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", 1024 * 1024 * 1024)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", 1024 * 1024 * 1024)
    monkeypatch.setattr(settings, "INGEST_WAIT_SECONDS", 0.2)

    user_id = _register(client)
    release = threading.Event()
    entered = threading.Event()
    real_embed = embeddings_service.embed_texts

    def _blocked(texts, user=None, session=None):
        entered.set()
        release.wait(timeout=30)
        return real_embed(texts, user=user, session=session)

    monkeypatch.setattr(embeddings_service, "embed_texts", _blocked)
    holder_client = _open_session(client)
    holder_error: list[BaseException] = []

    def _hold_one_job() -> None:
        try:
            thread = _create_thread(holder_client)
            assert thread.status_code == 201, thread.text
            response = _upload(holder_client, thread.json()["id"], [NOTE])
            # The response returns while embed is still blocked. The worker
            # stays inside embed until ``release`` is set.
            assert response.status_code in (200, 202), response.text
        except BaseException as exc:  # noqa: BLE001 — re-raised on the test thread
            holder_error.append(exc)

    holder = threading.Thread(target=_hold_one_job, name="blocked-ingest")
    try:
        holder.start()
        assert entered.wait(timeout=15), "ingest never reached embedding"
        refused = False
        attempts = 0
        while attempts <= WAITING_CEILING + 1:
            attempts += 1
            thread = _create_thread(client)
            assert thread.status_code == 201, thread.text
            before = _count(Document, user_id)
            before_files = _files(tmp_path)
            response = _upload(client, thread.json()["id"], [NOTE])
            after = _count(Document, user_id)
            if _waiting() > WAITING_CEILING:
                pytest.fail(f"ingest queue grew to {_waiting()} waiting jobs")
            if after == before:
                assert response.status_code in (413, 429, 503), response.text
                assert _files(tmp_path) == before_files
                refused = True
                break
            assert response.status_code in (200, 202), response.text
        assert refused, f"accepted {attempts} uploads with {_waiting()} jobs still waiting"
        assert _waiting() <= WAITING_CEILING
        _assert_no_orphan_files(tmp_path, user_id)

        with TestClient(app) as other:
            other_id = _register(other)
            other_refused = False
            for _ in range(WAITING_CEILING + 1):
                thread = _create_thread(other)
                assert thread.status_code == 201, thread.text
                before = _count(Document, other_id)
                before_files = _files(tmp_path)
                response = _upload(other, thread.json()["id"], [NOTE])
                after = _count(Document, other_id)
                if _waiting() > WAITING_CEILING:
                    pytest.fail(
                        f"a second account grew the ingest queue to {_waiting()} waiting jobs"
                    )
                if after == before:
                    assert response.status_code in (413, 429, 503), response.text
                    assert _files(tmp_path) == before_files
                    other_refused = True
                    break
            assert other_refused, "second account kept enqueueing after the queue was full"
            assert _waiting() <= WAITING_CEILING
            _assert_no_orphan_files(tmp_path, other_id)
    finally:
        release.set()
        holder.join(timeout=10)
        holder_client.__exit__(None, None, None)
        deadline = threading.Event()
        for _ in range(200):
            if _waiting() == 0 and _running() == 0:
                break
            deadline.wait(0.05)
    assert holder_error == []
