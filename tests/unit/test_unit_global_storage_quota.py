"""Host-wide document storage ceilings.

Per-account quotas still apply, and they are not the ceiling under test.
These tests fail while a second account can keep storing originals, extracted
text, and embeddings after the host totals are already full.

A fix must add these settings on ``Settings`` and enforce them for every
upload, including the reservation in ``_reserve_batch`` and the derived text
and embeddings written during ingest:

- ``MAX_GLOBAL_UPLOAD_BYTES``: sum of ``documents.file_size`` for every
  account and every status (processing, ready, and failed).
- ``MAX_GLOBAL_FILE_COUNT``: number of ``documents`` rows for every account
  and every status.
- ``MAX_GLOBAL_DERIVED_BYTES``: utf-8 size of ``documents.content`` (empty
  when null), plus utf-8 size of every ``vector_chunks.content``, plus 1536
  bytes for every embedding (384 float32 values).

Defaults must be integers in range. Both byte ceilings are at least 1 and at
most ``MAX_TOTAL_SIZE_PER_USER``. The file ceiling is from 1 through 20000.

Rejection is HTTP 413 whose ``detail`` contains "global". The read of the
totals and the commit of the new rows hold one lock, so two accounts cannot
both pass a check against the same stale total. A request that would exceed a
ceiling commits no document row and writes no upload file. That includes a
multi-file request and two accounts uploading together.
"""

from __future__ import annotations

import contextvars
import threading
import uuid
from collections.abc import Callable

import pytest

pytestmark = pytest.mark.unit

NOTE_A = b"The glacier retreated after the warm season and the river rose.\n"
NOTE_B = b"Field notes record that the south ridge lost ice each July.\n"
EMBEDDING_BYTES = 384 * 4
_MISSING = object()
_in_reserve = contextvars.ContextVar("global_quota_in_reserve", default=False)


@pytest.fixture(autouse=True)
def _upload_root(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def peer_client(client):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as other:
        yield other


@pytest.fixture
def limits():
    from app.config import settings

    touched: dict[str, object] = {}

    def set_limit(name: str, value: int) -> None:
        # object.__setattr__ so a missing field can still be injected. The
        # upload path has to read the attribute; assigning it is not enforcement.
        if name not in touched:
            touched[name] = settings.__dict__.get(name, _MISSING)
        object.__setattr__(settings, name, value)

    yield set_limit
    for name, old in touched.items():
        if old is _MISSING:
            settings.__dict__.pop(name, None)
        else:
            object.__setattr__(settings, name, old)


def _email() -> str:
    return f"quota-{uuid.uuid4().hex[:12]}@example.com"


def _register(client) -> tuple[str, str]:
    created = client.post(
        "/api/auth/register",
        json={"email": _email(), "password": "correct-horse"},
    )
    assert created.status_code == 201, created.text
    thread = client.post("/api/threads", json={"title": "Docs"})
    assert thread.status_code == 201, thread.text
    return created.json()["id"], thread.json()["id"]


def _upload(client, thread_id: str, blobs: list[tuple[str, bytes]]):
    return client.post(
        f"/api/threads/{thread_id}/documents",
        files=[("files", (name, data, "text/plain")) for name, data in blobs],
    )


def _files(root) -> list:
    return sorted(path for path in root.rglob("*") if path.is_file())


def _upload_bytes() -> int:
    from sqlalchemy import func, select

    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        return int(
            session.scalar(select(func.coalesce(func.sum(Document.file_size), 0))) or 0
        )


def _file_count() -> int:
    from sqlalchemy import func, select

    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        return int(session.scalar(select(func.count()).select_from(Document)) or 0)


def _derived_bytes() -> int:
    from sqlalchemy import select

    from app import db
    from app.models import Document, VectorChunk

    with db.SessionLocal() as session:
        documents = session.scalars(select(Document)).all()
        chunks = session.scalars(select(VectorChunk)).all()
    total = 0
    for document in documents:
        if document.content:
            total += len(document.content.encode("utf-8"))
    for chunk in chunks:
        total += len(chunk.content.encode("utf-8"))
        total += EMBEDDING_BYTES
    return total


def _rows_for(user_id: str) -> int:
    from sqlalchemy import func, select

    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(Document)
                .where(Document.user_id == uuid.UUID(user_id))
            )
            or 0
        )


def _assert_rejected(response, root, files_before: list, user_id: str, rows_before: int) -> None:
    assert response.status_code == 413, response.text
    assert "global" in response.json()["detail"].lower()
    assert _files(root) == files_before
    assert _rows_for(user_id) == rows_before


def _open_room(set_limit: Callable[[str, int], None]) -> None:
    """Leave the ceilings that this test is not exercising far above the data."""
    set_limit("MAX_GLOBAL_UPLOAD_BYTES", _upload_bytes() + 50_000_000)
    set_limit("MAX_GLOBAL_FILE_COUNT", _file_count() + 10_000)
    set_limit("MAX_GLOBAL_DERIVED_BYTES", _derived_bytes() + 50_000_000)


def test_shipped_global_ceilings_are_finite() -> None:
    from app.config import Settings

    per_user = Settings.model_fields["MAX_TOTAL_SIZE_PER_USER"].default
    assert isinstance(per_user, int)
    for name in ("MAX_GLOBAL_UPLOAD_BYTES", "MAX_GLOBAL_DERIVED_BYTES"):
        field = Settings.model_fields.get(name)
        assert field is not None and isinstance(field.default, int)
        assert 1 <= field.default <= per_user
    files = Settings.model_fields.get("MAX_GLOBAL_FILE_COUNT")
    assert files is not None and isinstance(files.default, int)
    assert 1 <= files.default <= 20_000


def test_second_account_cannot_grow_past_global_upload_bytes(
    client, peer_client, tmp_path, limits
) -> None:
    _open_room(limits)
    room = _upload_bytes() + len(NOTE_A)
    limits("MAX_GLOBAL_UPLOAD_BYTES", room)
    _, thread_a = _register(client)
    stored = _upload(client, thread_a, [("a.txt", NOTE_A)])
    assert stored.status_code == 200, stored.text
    assert _upload_bytes() == room

    files_before = _files(tmp_path)
    user_b, thread_b = _register(peer_client)
    rows_before = _rows_for(user_b)
    rejected = _upload(peer_client, thread_b, [("b.txt", NOTE_B)])
    _assert_rejected(rejected, tmp_path, files_before, user_b, rows_before)
    assert _upload_bytes() == room


def test_second_account_cannot_grow_past_global_file_count(
    client, peer_client, tmp_path, limits
) -> None:
    _open_room(limits)
    room = _file_count() + 1
    limits("MAX_GLOBAL_FILE_COUNT", room)
    _, thread_a = _register(client)
    stored = _upload(client, thread_a, [("a.txt", NOTE_A)])
    assert stored.status_code == 200, stored.text
    assert _file_count() == room

    files_before = _files(tmp_path)
    user_b, thread_b = _register(peer_client)
    rejected = _upload(peer_client, thread_b, [("b.txt", NOTE_B)])
    _assert_rejected(rejected, tmp_path, files_before, user_b, 0)
    assert _file_count() == room


def test_batch_over_global_upload_bytes_leaves_no_file(
    client, peer_client, tmp_path, limits, monkeypatch
) -> None:
    from app.services import files as files_service

    _open_room(limits)
    room = _upload_bytes() + len(NOTE_A)
    limits("MAX_GLOBAL_UPLOAD_BYTES", room)
    _, thread_a = _register(client)
    stored = _upload(client, thread_a, [("a.txt", NOTE_A)])
    assert stored.status_code == 200, stored.text

    writes: list[str] = []
    real_write = files_service.write_bytes

    def spy(relative: str, data: bytes):
        writes.append(relative)
        return real_write(relative, data)

    monkeypatch.setattr(files_service, "write_bytes", spy)
    files_before = _files(tmp_path)
    user_b, thread_b = _register(peer_client)
    rejected = _upload(
        peer_client,
        thread_b,
        [("b.txt", NOTE_B), ("c.txt", NOTE_A)],
    )
    _assert_rejected(rejected, tmp_path, files_before, user_b, 0)
    assert writes == []
    assert _upload_bytes() == room


def test_second_account_cannot_grow_past_global_derived_bytes(
    client, peer_client, tmp_path, limits, monkeypatch
) -> None:
    _open_room(limits)
    _, thread_a = _register(client)
    stored = _upload(client, thread_a, [("a.txt", NOTE_A)])
    assert stored.status_code == 200, stored.text
    assert stored.json()[0]["status"] == "ready"
    room = _derived_bytes()
    assert room > len(NOTE_A)
    limits("MAX_GLOBAL_DERIVED_BYTES", room)

    from app.services import files as files_service

    writes: list[str] = []
    real_write = files_service.write_bytes

    def spy(relative: str, data: bytes):
        writes.append(relative)
        return real_write(relative, data)

    monkeypatch.setattr(files_service, "write_bytes", spy)
    files_before = _files(tmp_path)
    user_b, thread_b = _register(peer_client)
    rejected = _upload(peer_client, thread_b, [("b.txt", NOTE_B)])
    _assert_rejected(rejected, tmp_path, files_before, user_b, 0)
    assert writes == []
    assert _derived_bytes() == room


def test_concurrent_accounts_cannot_overshoot_global_upload_bytes(
    client, peer_client, tmp_path, limits, monkeypatch
) -> None:
    """Both uploads read the totals before either commits.

    A second look at those totals, without a lock held until the insert
    commits, still lets both accounts store the file.
    """
    from sqlalchemy.orm import Session

    from app.routers import documents
    from app.services import files as files_service

    _open_room(limits)
    payload = NOTE_A
    room = _upload_bytes() + len(payload)
    limits("MAX_GLOBAL_UPLOAD_BYTES", room)
    user_a, thread_a = _register(client)
    user_b, thread_b = _register(peer_client)

    writes: list[str] = []
    real_write = files_service.write_bytes

    def spy(relative: str, data: bytes):
        writes.append(relative)
        return real_write(relative, data)

    monkeypatch.setattr(files_service, "write_bytes", spy)

    barrier = threading.Barrier(2)
    original_commit = Session.commit
    original_reserve = documents._reserve_batch

    def commit(self):
        if _in_reserve.get():
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
        return original_commit(self)

    def reserve(*args, **kwargs):
        token = _in_reserve.set(True)
        try:
            return original_reserve(*args, **kwargs)
        finally:
            _in_reserve.reset(token)

    monkeypatch.setattr(Session, "commit", commit)
    monkeypatch.setattr(documents, "_reserve_batch", reserve)

    outcomes: list[tuple[int, str]] = []
    errors: list[BaseException] = []
    started = threading.Barrier(2)

    def run(http, thread_id: str) -> None:
        try:
            started.wait(timeout=5)
            response = _upload(http, thread_id, [("a.txt", payload)])
            outcomes.append((response.status_code, response.text))
        except BaseException as exc:  # noqa: BLE001 — report the worker failure
            errors.append(exc)

    workers = [
        threading.Thread(target=run, args=(client, thread_a)),
        threading.Thread(target=run, args=(peer_client, thread_b)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert errors == []
    codes = [code for code, _text in outcomes]
    assert sorted(codes) == [200, 413]
    rejected = next(text for code, text in outcomes if code == 413)
    assert "global" in rejected.lower()
    assert _upload_bytes() == room
    assert len(writes) == 1
    assert len(_files(tmp_path)) == 1
    assert _rows_for(user_a) + _rows_for(user_b) == 1
