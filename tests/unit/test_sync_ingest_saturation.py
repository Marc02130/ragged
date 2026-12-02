"""Document ingest must not pin the shared API workers or database pool.

These tests fail while upload extracts, chunks, and embeds inside the request
that also serves sign-in, upload, and questions. They pass once that work is
capped, leaves the request, stops when the client disconnects, and the
shipped proxy and container health check no longer hide a stuck ingest.

Run:
    pytest tests/unit/test_sync_ingest_saturation.py -o addopts=
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from tests.paths import COMPOSE, NGINX, ROOT

pytestmark = pytest.mark.unit

API_ROOT = ROOT / "api"
PASSWORD = "correct-horse"
NOTE = (
    "The field notes record that the riverside tomatoes ripened early "
    "after a warm week.\n"
)
# Small enough that one account cannot fill the shipped pool (5 + 5) and
# another person's sign-in, upload, or question still has a connection.
MAX_GLOBAL_INGESTS = 2
MAX_PER_USER_INGESTS = 1
RESPONSE_BUDGET_SECONDS = 5.0


class IngestGate:
    def __init__(self) -> None:
        self.hold = threading.Event()
        self._lock = threading.Lock()
        self.current = 0
        self.max_seen = 0
        self.entered = 0
        self.real_model_calls = 0
        self.per_user: dict[str, int] = {}
        self.per_user_max: dict[str, int] = {}

    def track_model(self) -> None:
        self.real_model_calls += 1

    def enter(self, user_id: str) -> None:
        with self._lock:
            self.entered += 1
            self.current += 1
            self.max_seen = max(self.max_seen, self.current)
            self.per_user[user_id] = self.per_user.get(user_id, 0) + 1
            self.per_user_max[user_id] = max(
                self.per_user_max.get(user_id, 0), self.per_user[user_id]
            )

    def leave(self, user_id: str) -> None:
        with self._lock:
            self.current -= 1
            self.per_user[user_id] -= 1


def _upgrade(url: str) -> None:
    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def _pool_capacity() -> int:
    from app.config import settings

    return settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW


@pytest.fixture(scope="module")
def api_base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    import os

    from app import db
    from app.config import settings
    from app.main import app

    url = os.environ["DATABASE_URL"]
    _upgrade(url)
    upload_root = tmp_path_factory.mktemp("uploads")
    settings.UPLOAD_ROOT = str(upload_root)
    db.configure_engine(url)

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=8766,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="ingest-test-api", daemon=True)
    thread.start()
    base = "http://127.0.0.1:8766"
    deadline = time.monotonic() + 15
    last_error = "not started"
    while time.monotonic() < deadline:
        try:
            response = httpx.get(base + "/api/health", timeout=0.5)
            if response.status_code == 200:
                break
            last_error = f"status {response.status_code}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
        time.sleep(0.05)
    else:
        server.should_exit = True
        raise RuntimeError(last_error)
    yield base
    server.should_exit = True
    thread.join(timeout=5)


def _register(base: str) -> tuple[str, str, dict[str, str]]:
    email = f"user-{uuid.uuid4().hex[:12]}@example.com"
    with httpx.Client(base_url=base, timeout=30) as client:
        response = client.post(
            "/api/auth/register",
            json={"email": email, "password": PASSWORD},
        )
        assert response.status_code == 201, response.text
        return response.json()["id"], email, dict(client.cookies)


def _new_thread(base: str, cookies: dict[str, str]) -> str:
    with httpx.Client(base_url=base, timeout=30) as client:
        response = client.post(
            "/api/threads",
            json={"title": "notes"},
            cookies=cookies,
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]


def _install_gate(monkeypatch: pytest.MonkeyPatch, attacker_ids: set[str], gate: IngestGate) -> None:
    from app.config import settings
    from app.services import embeddings as embeddings_service

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    embeddings_service._model = None
    embeddings_service.embed_texts(["warmup note"], user=None, session=None)
    model = embeddings_service._get_model()
    real_embed = model.embed

    def counting_embed(*args, **kwargs):
        gate.track_model()
        return real_embed(*args, **kwargs)

    monkeypatch.setattr(model, "embed", counting_embed)
    real_embed_texts = embeddings_service.embed_texts

    def gated(texts, user=None, session=None):
        user_id = str(user.id) if user is not None else ""
        if user_id not in attacker_ids:
            return real_embed_texts(texts, user=user, session=session)
        gate.enter(user_id)
        try:
            vectors = real_embed_texts(texts, user=user, session=session)
            gate.hold.wait(timeout=30)
            return vectors
        finally:
            gate.leave(user_id)

    monkeypatch.setattr(embeddings_service, "embed_texts", gated)


def _upload(
    base: str,
    cookies: dict[str, str],
    thread_id: str,
    payload: bytes,
    bucket: list[tuple[int, int | None, str]],
    index: int,
    timeout: float,
) -> None:
    try:
        with httpx.Client(base_url=base, timeout=timeout) as client:
            response = client.post(
                f"/api/threads/{thread_id}/documents",
                files=[("files", (f"notes-{index}.txt", payload, "text/plain"))],
                cookies=cookies,
            )
        bucket.append((index, response.status_code, response.text[:300]))
    except Exception as exc:
        bucket.append((index, None, type(exc).__name__))


def _call(
    base: str,
    method: str,
    path: str,
    bucket: list[tuple[str, int | None, str]],
    *,
    cookies: dict[str, str] | None = None,
    json_body: dict | None = None,
    files=None,
    timeout: float = RESPONSE_BUDGET_SECONDS,
) -> None:
    try:
        with httpx.Client(base_url=base, timeout=timeout) as client:
            response = client.request(
                method,
                path,
                cookies=cookies,
                json=json_body,
                files=files,
            )
        bucket.append((path, response.status_code, response.text[:300]))
    except Exception as exc:
        bucket.append((path, None, type(exc).__name__))


def _checked_out() -> int:
    from app import db

    return db.engine.pool.checkedout()


def test_cross_thread_uploads_return_and_stay_under_the_ingest_cap(
    api_base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel uploads on many threads must not embed without a small cap."""
    attacker, _email, cookies = _register(api_base)
    threads = [_new_thread(api_base, cookies) for _ in range(_pool_capacity() + 2)]
    gate = IngestGate()
    _install_gate(monkeypatch, {attacker}, gate)
    bucket: list[tuple[int, int | None, str]] = []
    workers = [
        threading.Thread(
            target=_upload,
            args=(api_base, cookies, thread_id, NOTE.encode(), bucket, index, 20),
        )
        for index, thread_id in enumerate(threads)
    ]
    for worker in workers:
        worker.start()
    try:
        observed = _wait_until_entered(gate, 30)
        assert observed, f"ingest never started; uploads={bucket} model_calls={gate.real_model_calls}"
        deadline = time.monotonic() + RESPONSE_BUDGET_SECONDS
        while time.monotonic() < deadline and len(bucket) < len(workers):
            time.sleep(0.05)
        snapshot = list(bucket)
        per_user = max(gate.per_user_max.values(), default=0)
        checked = _checked_out()
    finally:
        gate.hold.set()
        for worker in workers:
            worker.join(timeout=20)
    assert len(snapshot) == len(workers), (
        f"uploads stayed on the request path while embedding was in progress; "
        f"finished={len(snapshot)}/{len(workers)} max_ingest={gate.max_seen} "
        f"per_user={per_user} model_calls={gate.real_model_calls} "
        f"checked_out={checked} details={snapshot}"
    )
    assert all(status in (200, 201, 202) for _, status, _ in snapshot), snapshot
    assert gate.real_model_calls >= 1
    assert gate.max_seen <= MAX_GLOBAL_INGESTS, gate.max_seen
    assert per_user <= MAX_PER_USER_INGESTS, gate.per_user_max


def test_same_thread_upload_burst_leaves_sign_in_upload_and_questions(
    api_base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported one-thread burst must not block other people."""
    attacker, _attacker_email, attacker_cookies = _register(api_base)
    _victim_id, victim_email, victim_cookies = _register(api_base)
    attacker_thread = _new_thread(api_base, attacker_cookies)
    victim_thread = _new_thread(api_base, victim_cookies)
    gate = IngestGate()
    _install_gate(monkeypatch, {attacker}, gate)
    count = _pool_capacity()
    bucket: list[tuple[int, int | None, str]] = []
    workers = [
        threading.Thread(
            target=_upload,
            args=(
                api_base,
                attacker_cookies,
                attacker_thread,
                NOTE.encode(),
                bucket,
                index,
                20,
            ),
        )
        for index in range(count)
    ]
    for worker in workers:
        worker.start()
    victim_results: list[tuple[str, int | None, str]] = []
    victims = [
        threading.Thread(
            target=_call,
            args=(api_base, "POST", "/api/auth/login", victim_results),
            kwargs={"json_body": {"email": victim_email, "password": PASSWORD}},
        ),
        threading.Thread(
            target=_call,
            args=(api_base, "POST", f"/api/threads/{victim_thread}/documents", victim_results),
            kwargs={
                "cookies": victim_cookies,
                "files": [("files", ("victim.txt", NOTE.encode(), "text/plain"))],
            },
        ),
        threading.Thread(
            target=_call,
            args=(api_base, "POST", f"/api/threads/{victim_thread}/messages", victim_results),
            kwargs={
                "cookies": victim_cookies,
                "json_body": {"content": "What ripened early?"},
            },
        ),
    ]
    upload_snapshot: list[tuple[int, int | None, str]] = []
    victim_snapshot: list[tuple[str, int | None, str]] = []
    checked = 0
    try:
        assert _wait_until_entered(gate, 30), bucket
        fill_deadline = time.monotonic() + 10
        while time.monotonic() < fill_deadline and _checked_out() < count:
            time.sleep(0.05)
        for victim_worker in victims:
            victim_worker.start()
        deadline = time.monotonic() + RESPONSE_BUDGET_SECONDS
        while time.monotonic() < deadline and len(bucket) < count:
            time.sleep(0.05)
        for victim_worker in victims:
            victim_worker.join(timeout=RESPONSE_BUDGET_SECONDS + 1)
        upload_snapshot = list(bucket)
        victim_snapshot = list(victim_results)
        checked = _checked_out()
    finally:
        gate.hold.set()
        for worker in workers:
            worker.join(timeout=20)

    failed = [item for item in victim_snapshot if item[1] != 200]
    assert len(upload_snapshot) == count and not failed, (
        f"same-thread ingest still occupied the request and the pool; "
        f"uploads_finished={len(upload_snapshot)}/{count} checked_out={checked} "
        f"uploads={upload_snapshot} others={victim_snapshot}"
    )
    assert all(status in (200, 201, 202) for _, status, _ in upload_snapshot), upload_snapshot


def test_client_disconnect_stops_later_embed_batches(
    api_base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the socket during embedding must stop later batches."""
    from app.config import settings
    from app.services import classify, embeddings as embeddings_service
    from app.services import chunk as chunk_service

    _user, _email, cookies = _register(api_base)
    thread_id = _new_thread(api_base, cookies)
    payload = _prose_with_chunks(chunk_service, classify, settings, 40)
    expected_batches = _batch_count(chunk_service, classify, settings, payload)
    assert expected_batches >= 2

    started = threading.Event()
    calls = {"n": 0}
    lock = threading.Lock()

    class SlowModel:
        def embed(self, documents, batch_size=256, parallel=None, **kwargs):
            texts = [documents] if isinstance(documents, str) else list(documents)
            with lock:
                calls["n"] += 1
                started.set()
            time.sleep(0.4)
            for _text in texts:
                yield [0.02] * settings.EMBEDDING_DIM

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    previous = embeddings_service._model
    embeddings_service._model = SlowModel()
    box: dict[str, httpx.Client] = {}
    outcome: list[BaseException | httpx.Response] = []

    def upload() -> None:
        client = httpx.Client(base_url=api_base, timeout=None)
        box["client"] = client
        try:
            outcome.append(
                client.post(
                    f"/api/threads/{thread_id}/documents",
                    files=[("files", ("long.txt", payload, "text/plain"))],
                    cookies=cookies,
                )
            )
        except Exception as exc:
            outcome.append(exc)

    worker = threading.Thread(target=upload)
    try:
        worker.start()
        assert started.wait(20), "embedding batch never started"
        box["client"].close()
        time.sleep(1.0)
        with lock:
            seen = calls["n"]
        assert seen == 1, (
            f"embedding continued after the client disconnected; "
            f"batches={seen} expected_stop_before={expected_batches}"
        )
    finally:
        embeddings_service._model = previous
        worker.join(timeout=5)


def test_compose_healthcheck_fails_when_the_pool_is_exhausted(api_base: str) -> None:
    """The container probe must notice a database pool with nothing left."""
    healthcheck = yaml.safe_load(COMPOSE.read_text())["services"]["api"]["healthcheck"]
    command = " ".join(str(part) for part in healthcheck["test"])
    match = re.search(r"/api/[A-Za-z0-9_-]+", command)
    assert match, command
    path = match.group(0)
    timeout_s = _seconds(healthcheck["timeout"])
    from app import db

    held = [db.engine.connect() for _ in range(_pool_capacity())]
    try:
        for conn in held:
            conn.execute(text("SELECT 1"))
        try:
            response = httpx.get(api_base + path, timeout=timeout_s)
        except httpx.TimeoutException:
            response = None
        assert response is None or response.status_code >= 500, (
            f"compose healthcheck {path} returned "
            f"{None if response is None else response.status_code} "
            f"within {timeout_s}s while every pooled connection was checked out"
        )
    finally:
        for conn in held:
            conn.close()


def test_proxy_propagates_client_abort_and_does_not_wait_ten_minutes() -> None:
    """nginx must not keep embedding after the browser goes away."""
    text = NGINX.read_text()
    assert "proxy_ignore_client_abort on" not in text
    read_timeout = _directive_seconds(text, "proxy_read_timeout")
    send_timeout = _directive_seconds(text, "proxy_send_timeout")
    assert read_timeout <= 60, read_timeout
    assert send_timeout <= 60, send_timeout


def _wait_until_entered(gate: IngestGate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if gate.entered >= 1:
            return True
        time.sleep(0.05)
    return False


def _prose_with_chunks(chunk_service, classify, settings, minimum: int) -> bytes:
    sentence = NOTE
    text = sentence
    while True:
        kept = _kept_chunks(chunk_service, classify, settings, text.encode())
        if len(kept) >= minimum:
            return text.encode()
        text += sentence * 40


def _batch_count(chunk_service, classify, settings, payload: bytes) -> int:
    from app.services.embeddings import EMBED_BATCH

    kept = _kept_chunks(chunk_service, classify, settings, payload)
    return (len(kept) + EMBED_BATCH - 1) // EMBED_BATCH


def _kept_chunks(chunk_service, classify, settings, payload: bytes) -> list:
    labeled = chunk_service.split_with_headings(
        payload.decode(),
        chunk_size=settings.CHUNK_SIZE,
        overlap=settings.CHUNK_OVERLAP,
    )
    return [
        (piece, heading)
        for piece, heading in labeled
        if not classify.is_junk_chunk(piece, heading)
    ]


def _seconds(value: str) -> float:
    assert value.endswith("s"), value
    return float(value[:-1])


def _directive_seconds(config: str, name: str) -> float:
    match = re.search(rf"{name}\s+(\d+)s\s*;", config)
    assert match, name
    return float(match.group(1))
