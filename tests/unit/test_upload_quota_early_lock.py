"""Storage quotas must hold for overlapping multi-file uploads.

`upload_documents` locks the thread row, checks the file-count, thread-byte,
and user-byte caps once, then commits after every file. That commit ends the
transaction and drops the row lock while the rest of the batch is still
written. A second request can pass the same checks against a total that does
not yet include the in-flight files.

These tests drive that handler through the HTTP route on two threads. They
fail while a batch can be stored past either cap, including when a later read
of the committed totals still happens before the remaining files are reserved
under the same lock. A rejected upload must not create files.

Sizes are 10-byte files so each file still ingests to `ready`. The comparisons
match the production caps: a 3-file batch is 30 against a 50 thread cap (the
same ratio as 10 MiB files against 50 MiB), and a user who already holds
`cap - batch - one file` is the window under the 1 GiB user cap. No other
route applies these caps.

Run (Postgres with the app schema; the suite fixture starts pgvector when
Docker is available):

    pytest tests/unit/test_upload_quota_early_lock.py -vv
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import db
from app.config import settings
from app.models import Document
from app.services import files as files_service

pytestmark = pytest.mark.unit

FILE_BYTES = b"abcdefghij"
BATCH_FILES = 3
BATCH_BYTES = len(FILE_BYTES) * BATCH_FILES
THREAD_BYTE_CAP = 50
THREAD_FILE_CAP = 5
USER_BYTE_CAP = 50
USER_SEED_BYTES = USER_BYTE_CAP - BATCH_BYTES - len(FILE_BYTES)
PAUSE_SECONDS = 8.0


@dataclass
class _Race:
    baseline: int
    measure: Callable[[], int]
    written: dict[str, list[str]] = field(default_factory=dict)
    partial_visible: int | None = None
    saw_lock_waiter: bool = False
    statuses: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _order: list[str] = field(default_factory=list)
    _counts: dict[str, int] = field(default_factory=dict)
    _finished: int = 0
    _cond: threading.Condition = field(default_factory=threading.Condition)

    def note_write(self, label: str, relative: str) -> bool:
        with self._lock:
            self.written.setdefault(label, []).append(relative)
            if label not in self._order:
                self._order.append(label)
            self._counts[label] = self._counts.get(label, 0) + 1
            return self._order[0] == label and self._counts[label] == 2

    def mark_finished(self) -> None:
        with self._cond:
            self._finished += 1
            self._cond.notify_all()

    def wait_for_overlap(self) -> None:
        """Hold the first request on its second file.

        If that request already committed an earlier file, wait until the other
        request finishes so its check runs against the partial total. If the
        thread or user row lock is still held, the other request is blocked in
        Postgres; return so the holder can finish its reservation.
        """
        self.partial_visible = self.measure()
        deadline = time.monotonic() + PAUSE_SECONDS
        while time.monotonic() < deadline:
            with self._cond:
                if self._finished >= 1:
                    return
            if self.measure() <= self.baseline and _tuple_lock_waiting():
                self.saw_lock_waiter = True
                return
            time.sleep(0.02)


@pytest.fixture(scope="session")
def quota_database_url(request: pytest.FixtureRequest) -> str:
    override = os.environ.get("QUOTA_TEST_DATABASE_URL")
    if override:
        from tests.conftest import _alembic_upgrade

        _alembic_upgrade(override)
        return override
    return request.getfixturevalue("postgres_url")


@pytest.fixture
def quota_client(quota_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    from app.main import app

    db.configure_engine(quota_database_url)
    monkeypatch.setattr(settings, "UPLOAD_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "stub")
    with TestClient(app) as client:
        yield client


def _tuple_lock_waiting() -> bool:
    with db.engine.connect() as conn:
        waiting = conn.scalar(
            text("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'tuple' AND NOT granted")
        )
    return bool(waiting)


def _register(client) -> uuid.UUID:
    email = f"quota-{uuid.uuid4().hex[:12]}@example.com"
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": "correct-horse"},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["id"])


def _new_thread(client) -> uuid.UUID:
    response = client.post("/api/threads", json={"title": "quota"})
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["id"])


def _seed_ready_bytes(user_id: uuid.UUID, thread_id: uuid.UUID, size: int) -> None:
    with db.SessionLocal() as session:
        session.add(
            Document(
                thread_id=thread_id,
                user_id=user_id,
                file_path=f"{user_id}/{thread_id}/{uuid.uuid4()}.txt",
                file_name="seed.txt",
                file_size=size,
                file_type="text/plain",
                title="seed.txt",
                status="ready",
            )
        )
        session.commit()


def _quota(session: Session, *, user_id: uuid.UUID | None, thread_id: uuid.UUID | None, kind: str) -> int:
    filters = [Document.status.in_(("processing", "ready"))]
    if user_id is not None:
        filters.append(Document.user_id == user_id)
    if thread_id is not None:
        filters.append(Document.thread_id == thread_id)
    if kind == "count":
        value = session.scalar(select(func.count()).select_from(Document).where(*filters))
    else:
        value = session.scalar(
            select(func.coalesce(func.sum(Document.file_size), 0)).where(*filters)
        )
    return int(value or 0)


def _measure(user_id: uuid.UUID | None, thread_id: uuid.UUID | None, kind: str) -> Callable[[], int]:
    def read() -> int:
        with db.SessionLocal() as session:
            return _quota(session, user_id=user_id, thread_id=thread_id, kind=kind)

    return read


def _disk_usage(root: Path, kind: str) -> int:
    files = [path for path in root.rglob("*") if path.is_file()]
    if kind == "count":
        return len(files)
    return sum(path.stat().st_size for path in files)


def _batch(label: str) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [
        ("files", (f"{label}-file-{index}.txt", FILE_BYTES, "text/plain"))
        for index in range(BATCH_FILES)
    ]


def _run_overlap(
    client,
    uploads: list[tuple[str, str]],
    *,
    measure: Callable[[], int],
    baseline: int,
    monkeypatch: pytest.MonkeyPatch,
) -> _Race:
    race = _Race(baseline=baseline, measure=measure)
    batch_label: threading.local = threading.local()

    def display_name(filename: str | None) -> str:
        name = files_service_display(filename)
        label = name.split("-file-", 1)[0]
        batch_label.value = label
        with race._lock:
            race.written.setdefault(label, [])
        return name

    files_service_display = files_service.display_name

    def write_bytes(relative: str, data: bytes):
        label = getattr(batch_label, "value", "")
        pause = race.note_write(label, relative)
        if pause:
            race.wait_for_overlap()
        return files_service_write(relative, data)

    files_service_write = files_service.write_bytes
    monkeypatch.setattr(files_service, "display_name", display_name)
    monkeypatch.setattr(files_service, "write_bytes", write_bytes)

    statuses: dict[str, int] = {}
    errors: list[BaseException] = []
    status_lock = threading.Lock()
    started = threading.Barrier(len(uploads))

    def post(url: str, label: str) -> None:
        try:
            started.wait(PAUSE_SECONDS)
            response = client.post(url, files=_batch(label))
            with status_lock:
                statuses[label] = response.status_code
        except BaseException as exc:  # noqa: BLE001 — surface harness failures
            errors.append(exc)
        finally:
            race.mark_finished()

    workers = [
        threading.Thread(target=post, args=(url, label), name=label) for url, label in uploads
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(PAUSE_SECONDS + 20)
    alive = [worker.name for worker in workers if worker.is_alive()]
    assert not alive, f"uploads still running: {alive}"
    assert not errors, errors
    race.statuses = statuses
    return race


def _assert_capped(race: _Race, *, cap: int, disk_cap: int, root: Path, kind: str) -> None:
    metric = race.measure()
    disk = _disk_usage(root, kind)
    detail = (
        f"metric={metric} cap={cap} disk={disk} disk_cap={disk_cap} "
        f"statuses={race.statuses} written={race.written} "
        f"partial_visible={race.partial_visible} baseline={race.baseline} "
        f"saw_lock_waiter={race.saw_lock_waiter}"
    )
    assert metric <= cap, detail
    assert disk <= disk_cap, detail
    assert 201 in race.statuses.values(), detail
    for label, status in race.statuses.items():
        if status != 201:
            created = race.written.get(label, [])
            assert created == [], detail


def test_overlapping_uploads_stay_within_thread_byte_cap(
    quota_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two 30-byte batches on one thread must not leave more than 50 bytes."""
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", THREAD_BYTE_CAP)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", 1_073_741_824)
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", 20)
    _register(quota_client)
    thread_id = _new_thread(quota_client)
    race = _run_overlap(
        quota_client,
        [(f"/api/threads/{thread_id}/documents", "alpha"), (f"/api/threads/{thread_id}/documents", "beta")],
        measure=_measure(None, thread_id, "bytes"),
        baseline=0,
        monkeypatch=monkeypatch,
    )
    _assert_capped(race, cap=THREAD_BYTE_CAP, disk_cap=THREAD_BYTE_CAP, root=tmp_path, kind="bytes")


def test_overlapping_uploads_stay_within_thread_file_cap(
    quota_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two 3-file batches must not leave more than 5 processing or ready files."""
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", THREAD_FILE_CAP)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", 1_000_000)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", 1_073_741_824)
    _register(quota_client)
    thread_id = _new_thread(quota_client)
    race = _run_overlap(
        quota_client,
        [(f"/api/threads/{thread_id}/documents", "alpha"), (f"/api/threads/{thread_id}/documents", "beta")],
        measure=_measure(None, thread_id, "count"),
        baseline=0,
        monkeypatch=monkeypatch,
    )
    _assert_capped(race, cap=THREAD_FILE_CAP, disk_cap=THREAD_FILE_CAP, root=tmp_path, kind="count")


def test_overlapping_uploads_stay_within_user_byte_cap(
    quota_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel batches on two threads must not pass the per-user byte cap.

    The account already holds the largest seed that still lets each batch pass
    a check that sees only the other request's first committed file.
    """
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", USER_BYTE_CAP)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", 1_000_000)
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", 20)
    user_id = _register(quota_client)
    seed_thread = _new_thread(quota_client)
    left = _new_thread(quota_client)
    right = _new_thread(quota_client)
    _seed_ready_bytes(user_id, seed_thread, USER_SEED_BYTES)
    race = _run_overlap(
        quota_client,
        [
            (f"/api/threads/{left}/documents", "alpha"),
            (f"/api/threads/{right}/documents", "beta"),
        ],
        measure=_measure(user_id, None, "bytes"),
        baseline=USER_SEED_BYTES,
        monkeypatch=monkeypatch,
    )
    _assert_capped(
        race,
        cap=USER_BYTE_CAP,
        disk_cap=USER_BYTE_CAP - USER_SEED_BYTES,
        root=tmp_path,
        kind="bytes",
    )


def test_rejected_single_batch_over_cap_writes_nothing(
    quota_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch that does not fit is refused before any file is created.

    Guards the side effect separately from the race: a fix that re-checks and
    then writes the first file anyway still fails.
    """
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_THREAD", len(FILE_BYTES))
    monkeypatch.setattr(settings, "MAX_FILES_PER_THREAD", 20)
    monkeypatch.setattr(settings, "MAX_TOTAL_SIZE_PER_USER", 1_073_741_824)
    _register(quota_client)
    thread_id = _new_thread(quota_client)
    response = quota_client.post(
        f"/api/threads/{thread_id}/documents",
        files=_batch("solo"),
    )
    assert response.status_code == 413, response.text
    assert _disk_usage(tmp_path, "count") == 0
    with db.SessionLocal() as session:
        stored = _quota(session, user_id=None, thread_id=thread_id, kind="count")
    assert stored == 0
