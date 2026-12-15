"""Failed ingest must not keep the upload, and those bytes must count toward quotas.

The upload handler writes the file before extraction. Rows that finish as failed
are omitted from the thread and user totals, so a later upload is still allowed
and the bytes stay on disk. These tests fail until both parts are fixed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.slices import skip_reason, slice_ready

pytestmark = [
    pytest.mark.unit,
    pytest.mark.slice05,
    pytest.mark.skipif(not slice_ready(5), reason=skip_reason(5)),
]

_GOOD = b"We found a clear measurable result in the north field this season."
_TWO_CHUNKS = (
    b"We found a measurable increase in the first sample after treatment.\n\n"
    b"We found a measurable increase in the second sample after treatment."
)


@pytest.fixture(autouse=True)
def _upload_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from app.config import settings

    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "stub")
    return tmp_path


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _register_and_thread(client) -> tuple[dict, str]:
    user = client.post(
        "/api/auth/register", json={"email": _email(), "password": "correct-horse"}
    )
    assert user.status_code == 201, user.text
    thread = client.post("/api/threads", json={"title": "Docs"})
    assert thread.status_code == 201, thread.text
    return user.json(), thread.json()["id"]


def _post(client, thread_id: str, parts: list[tuple[str, bytes]]):
    files = [("files", (name, data, "text/plain")) for name, data in parts]
    return client.post(f"/api/threads/{thread_id}/documents", files=files)


def _rows(thread_id: str) -> list[dict]:
    from sqlalchemy import select

    from app import db
    from app.models import Document

    with db.SessionLocal() as session:
        found = session.scalars(
            select(Document)
            .where(Document.thread_id == uuid.UUID(thread_id))
            .order_by(Document.created_at)
        )
        return [
            {
                "status": row.status,
                "file_size": row.file_size,
                "error_message": row.error_message,
                "file_path": row.file_path,
            }
            for row in found
        ]


def _leftovers(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def _spy_writes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from app.services import files as files_service

    calls: list[int] = []
    real = files_service.write_bytes

    def wrapped(relative: str, data: bytes):
        calls.append(len(data))
        return real(relative, data)

    monkeypatch.setattr(files_service, "write_bytes", wrapped)
    return calls


def _caps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    thread_bytes: int = 50_000_000,
    user_bytes: int = 1_000_000_000,
    files: int = 20,
    file_bytes: int = 10_485_760,
) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", thread_bytes)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", user_bytes)
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", files)
    monkeypatch.setattr(settings, "MAX_FILE_SIZE", file_bytes)


@pytest.mark.parametrize(
    ("name", "payload", "detail"),
    [
        ("blank.txt", b" " * 900, "empty extract"),
        ("long.txt", b"We found a measurable result in the field today.", "extracted text too large"),
        ("digits.txt", b"12345678", "no usable text after dropping junk chunks"),
        ("chunks.txt", _TWO_CHUNKS, "too many chunks"),
    ],
)
def test_failed_ingest_removes_file_before_returning_error(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, payload: bytes, detail: str
) -> None:
    from app.config import settings

    if detail == "extracted text too large":
        monkeypatch.setattr(settings, "MAX_CONTENT_CHARS", 10)
    if detail == "too many chunks":
        monkeypatch.setattr(settings, "MAX_CHUNKS_PER_DOCUMENT", 1)
        monkeypatch.setattr(settings, "CHUNK_SIZE", 80)
        monkeypatch.setattr(settings, "CHUNK_OVERLAP", 0)

    _, thread_id = _register_and_thread(client)
    response = _post(client, thread_id, [(name, payload)])
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail
    rows = _rows(thread_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["file_size"] == len(payload)
    assert _leftovers(tmp_path) == [], _leftovers(tmp_path)


def test_ingest_exception_removes_file_before_returning_error(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import extract as extract_service

    def _boom(_data: bytes, _kind: str) -> str:
        raise RuntimeError("extract boom")

    monkeypatch.setattr(extract_service, "extract_text", _boom)
    _, thread_id = _register_and_thread(client)
    response = _post(client, thread_id, [("notes.txt", _GOOD)])
    assert response.status_code == 422, response.text
    assert "extract boom" in response.json()["detail"]
    rows = _rows(thread_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert _leftovers(tmp_path) == [], _leftovers(tmp_path)


def test_interrupted_ingest_removes_file(client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ingest that returns while the row is still processing hits the finally path."""
    import app.routers.documents as documents

    def _leave_processing(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(documents, "_ingest_one", _leave_processing)
    _, thread_id = _register_and_thread(client)
    response = _post(client, thread_id, [("notes.txt", _GOOD)])
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "ingest interrupted"
    rows = _rows(thread_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["error_message"] == "ingest interrupted"
    assert _leftovers(tmp_path) == [], _leftovers(tmp_path)


def test_failed_batch_removes_every_stored_file(client, tmp_path: Path) -> None:
    _, thread_id = _register_and_thread(client)
    response = _post(
        client,
        thread_id,
        [("a.txt", b" " * 400), ("b.txt", b" " * 500)],
    )
    assert response.status_code == 422, response.text
    assert len(_rows(thread_id)) == 2
    assert _leftovers(tmp_path) == [], _leftovers(tmp_path)


def test_partial_batch_keeps_ready_file_only_and_counts_failed_bytes(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = b" " * 400
    _caps(monkeypatch, thread_bytes=len(_GOOD) + len(bad) + len(bad) - 1, user_bytes=10_000_000, files=10)
    _, thread_id = _register_and_thread(client)
    first = _post(client, thread_id, [("notes.txt", _GOOD), ("blank.txt", bad)])
    assert first.status_code == 201, first.text
    stored = [path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()]
    assert stored == [_GOOD]
    rows = _rows(thread_id)
    assert sorted(row["status"] for row in rows) == ["failed", "ready"]

    writes = _spy_writes(monkeypatch)
    second = _post(client, thread_id, [("again.txt", bad)])
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == "Thread size quota exceeded"
    assert writes == []
    stored_after = [path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()]
    assert stored_after == [_GOOD]


def test_blank_upload_under_file_cap_counts_toward_thread_quota(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b" " * 900
    _caps(monkeypatch, thread_bytes=1000, user_bytes=10_000_000, files=20, file_bytes=1000)
    _, thread_id = _register_and_thread(client)
    first = _post(client, thread_id, [("blank.txt", payload)])
    assert first.status_code == 422, first.text
    assert first.json()["detail"] == "empty extract"
    assert _rows(thread_id)[0]["file_size"] == len(payload)

    writes = _spy_writes(monkeypatch)
    second = _post(client, thread_id, [("blank-2.txt", payload)])
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == "Thread size quota exceeded"
    assert writes == []
    assert len(_rows(thread_id)) == 1


def test_blank_uploads_count_toward_user_quota_across_threads(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b" " * 900
    _caps(monkeypatch, thread_bytes=50_000_000, user_bytes=1000, files=20, file_bytes=1000)
    _, thread_a = _register_and_thread(client)
    thread_b = client.post("/api/threads", json={"title": "Other"}).json()["id"]
    first = _post(client, thread_a, [("blank.txt", payload)])
    assert first.status_code == 422, first.text

    writes = _spy_writes(monkeypatch)
    second = _post(client, thread_b, [("blank.txt", payload)])
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == "User size quota exceeded"
    assert writes == []
    assert _rows(thread_b) == []


def test_failed_rows_count_toward_thread_file_cap(client, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b" " * 32
    _caps(monkeypatch, thread_bytes=50_000_000, user_bytes=50_000_000, files=1, file_bytes=1000)
    _, thread_id = _register_and_thread(client)
    first = _post(client, thread_id, [("blank.txt", payload)])
    assert first.status_code == 422, first.text

    writes = _spy_writes(monkeypatch)
    second = _post(client, thread_id, [("blank-2.txt", payload)])
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == "Thread file count quota exceeded"
    assert writes == []
    assert len(_rows(thread_id)) == 1


def test_multiple_failed_rows_sum_toward_thread_cap(client, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b" " * 400
    _caps(monkeypatch, thread_bytes=1000, user_bytes=50_000_000, files=20, file_bytes=1000)
    _, thread_id = _register_and_thread(client)
    for index in range(2):
        response = _post(client, thread_id, [(f"blank-{index}.txt", payload)])
        assert response.status_code == 422, response.text

    writes = _spy_writes(monkeypatch)
    third = _post(client, thread_id, [("blank-2.txt", payload)])
    assert third.status_code == 413, third.text
    assert third.json()["detail"] == "Thread size quota exceeded"
    assert writes == []
    assert len(_rows(thread_id)) == 2
    assert sum(row["file_size"] for row in _rows(thread_id)) == 800


def test_stale_processing_removes_stored_file(client, tmp_path: Path) -> None:
    from app import db
    from app.models import Document
    from app.services import files as files_service

    user, thread_id = _register_and_thread(client)
    relative = files_service.new_relative_path(uuid.UUID(user["id"]), uuid.UUID(thread_id), "txt")
    files_service.write_bytes(relative, b" " * 900)
    with db.SessionLocal() as session:
        session.add(
            Document(
                thread_id=uuid.UUID(thread_id),
                user_id=uuid.UUID(user["id"]),
                file_path=relative,
                file_name="stuck.txt",
                file_size=900,
                file_type="text/plain",
                title="stuck.txt",
                status="processing",
                updated_at=datetime.now(timezone.utc) - timedelta(seconds=601),
            )
        )
        session.commit()

    listed = client.get(f"/api/threads/{thread_id}/documents")
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["status"] == "failed"
    assert listed.json()[0]["error_message"] == "ingest timed out"
    assert _leftovers(tmp_path) == [], _leftovers(tmp_path)


def test_stale_failed_bytes_count_toward_thread_quota(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import db
    from app.models import Document
    from app.services import files as files_service

    _caps(monkeypatch, thread_bytes=1000, user_bytes=50_000_000, files=20, file_bytes=1000)
    user, thread_id = _register_and_thread(client)
    relative = files_service.new_relative_path(uuid.UUID(user["id"]), uuid.UUID(thread_id), "txt")
    files_service.write_bytes(relative, b" " * 900)
    with db.SessionLocal() as session:
        session.add(
            Document(
                thread_id=uuid.UUID(thread_id),
                user_id=uuid.UUID(user["id"]),
                file_path=relative,
                file_name="stuck.txt",
                file_size=900,
                file_type="text/plain",
                title="stuck.txt",
                status="processing",
                updated_at=datetime.now(timezone.utc) - timedelta(seconds=601),
            )
        )
        session.commit()

    listed = client.get(f"/api/threads/{thread_id}/documents")
    assert listed.json()[0]["status"] == "failed"
    assert listed.json()[0]["error_message"] == "ingest timed out"

    writes = _spy_writes(monkeypatch)
    second = _post(client, thread_id, [("blank.txt", b" " * 200)])
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == "Thread size quota exceeded"
    assert writes == []
    assert len(_rows(thread_id)) == 1
