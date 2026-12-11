"""Oversized document uploads must be refused before they are buffered.

A signed-in user can post a multipart body larger than the 10 MiB per-file cap
and smaller than the 55 MiB proxy and API body caps. The upload handler reads
each part into memory before that cap is applied, and nothing limits how many
of those requests buffer at once. These tests fail while that is true and pass
once each part is stopped at the per-file cap and only a few uploads buffer
together.

Run:

    python3 -m pytest tests/unit/test_upload_buffer_dos.py
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
import tracemalloc
import uuid
from pathlib import Path

import anyio
import pytest
from fastapi.routing import APIRoute

from app.config import settings
from app.db import get_db
from app.deps import get_current_user, get_owned_thread
from app.main import app
from tests.paths import NGINX

pytestmark = pytest.mark.unit

# Peak traced memory may include one read chunk and the multipart parser's
# short-lived copies. It must not include the rest of an oversized part.
RETAINED_SLACK = 1024 * 1024
# Two API workers each buffering this many 55 MiB bodies stay well under a
# gigabyte. The default thread pool allows 40, which does not.
MAX_CONCURRENT_BUFFERING = 4
PARALLEL_UPLOADS = 8
OVERSHOOT = 2 * 1024 * 1024
CHUNK_BYTES = 256 * 1024
GATE_WAIT_SECONDS = 1.0
THREAD_ID = "00000000-0000-0000-0000-0000000000a1"
FIELD_NAME = "files"


def _file_upload_routes() -> list[tuple[str, str, str]]:
    """Every mounted route that accepts a file, as (method, path, field)."""
    found: list[tuple[str, str, str]] = []

    def walk(router: object, prefix: str) -> None:
        for route in router.routes:  # type: ignore[attr-defined]
            if type(route).__name__ == "_IncludedRouter":
                child = prefix + (route.include_context.prefix or "")
                walk(route.original_router, child)
                continue
            if not isinstance(route, APIRoute) or not route.dependant.body_params:
                continue
            for param in route.dependant.body_params:
                if type(param.field_info).__name__ != "File":
                    continue
                method = "POST" if "POST" in route.methods else sorted(route.methods)[0]
                path = (prefix + route.path).replace("{thread_id}", THREAD_ID)
                found.append((method, path, param.name))

    walk(app.router, "")
    return found


def _pdf(size: int) -> bytes:
    prefix = b"%PDF-1.4\n"
    assert size >= len(prefix)
    return prefix + (b"A" * (size - len(prefix)))


def _multipart(field: str, parts: list[tuple[str, bytes]]) -> tuple[bytes, bytes]:
    boundary = b"----raggeduploadlimit"
    chunks: list[bytes] = []
    for name, payload in parts:
        chunks.append(
            b"--"
            + boundary
            + b"\r\n"
            + f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'.encode()
            + b"Content-Type: application/pdf\r\n\r\n"
            + payload
            + b"\r\n"
        )
    chunks.append(b"--" + boundary + b"--\r\n")
    return boundary, b"".join(chunks)


def _chunks(body: bytes) -> list[bytes]:
    return [body[index : index + CHUNK_BYTES] for index in range(0, len(body), CHUNK_BYTES)]


@pytest.fixture
def signed_in_user():
    """Skip the database and satisfy the auth dependencies the handler runs after."""
    user_id = uuid.uuid4()

    def override_user():
        return type("User", (), {"id": user_id})()

    def override_thread():
        return type("Thread", (), {"id": uuid.UUID(THREAD_ID), "user_id": user_id})()

    def override_db():
        yield None

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_owned_thread] = override_thread
    app.dependency_overrides[get_db] = override_db
    yield
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_owned_thread, None)
    app.dependency_overrides.pop(get_db, None)


async def _invoke(
    method: str,
    path: str,
    body: bytes,
    *,
    content_type: bytes,
    content_length: int | None,
    on_first_byte: object | None = None,
    trace: bool = True,
) -> tuple[int | None, int]:
    """Return (status, peak traced bytes). Status is None when the app errors later."""
    parts = _chunks(body)
    index = 0
    status: dict[str, int | None] = {"code": None}
    entered = False

    async def receive() -> dict[str, object]:
        nonlocal index, entered
        if index == 0 and on_first_byte is not None:
            entered = True
            await on_first_byte()  # type: ignore[operator]
        if index >= len(parts):
            return {"type": "http.disconnect"}
        chunk = parts[index]
        index += 1
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(parts),
        }

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start" and status["code"] is None:
            status["code"] = int(message["status"])  # type: ignore[arg-type]

    headers = [(b"content-type", content_type), (b"accept", b"application/json")]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("203.0.113.20", 4242),
        "server": ("test", 80),
    }
    if trace:
        tracemalloc.start()
    try:
        try:
            await app(scope, receive, send)
        except Exception:
            if status["code"] == 413:
                raise
        if not trace:
            return status["code"], 0
        _current, peak = tracemalloc.get_traced_memory()
        return status["code"], peak
    finally:
        if trace:
            tracemalloc.stop()


def _assert_not_retained(peak: int, file_size: int) -> None:
    ceiling = settings.MAX_FILE_SIZE + RETAINED_SLACK
    assert peak <= ceiling, (
        f"upload retained {peak} traced bytes of a {file_size}-byte part; "
        f"the per-file cap is {settings.MAX_FILE_SIZE}"
    )


def test_oversized_upload_is_rejected_without_retaining_the_part(signed_in_user) -> None:
    routes = _file_upload_routes()
    assert routes, "document upload route is not mounted"
    file_size = settings.MAX_FILE_SIZE + OVERSHOOT
    assert file_size < settings.MAX_UPLOAD_BODY_BYTES

    async def check(method: str, path: str, field: str) -> None:
        boundary, body = _multipart(field, [("big.pdf", _pdf(file_size))])
        assert settings.MAX_FILE_SIZE < len(body) < settings.MAX_UPLOAD_BODY_BYTES
        status, peak = await _invoke(
            method,
            path,
            body,
            content_type=b"multipart/form-data; boundary=" + boundary,
            content_length=len(body),
        )
        assert status == 413, f"{method} {path} returned {status} after buffering {peak} bytes"
        _assert_not_retained(peak, file_size)

    async def all_routes() -> None:
        for method, path, field in routes:
            await check(method, path, field)

    anyio.run(all_routes)


def test_chunked_oversized_upload_is_rejected_without_retaining_the_part(
    signed_in_user,
) -> None:
    """A missing Content-Length must not bypass the per-file cap."""
    file_size = settings.MAX_FILE_SIZE + OVERSHOOT

    async def check(method: str, path: str, field: str) -> None:
        boundary, body = _multipart(field, [("big.pdf", _pdf(file_size))])
        status, peak = await _invoke(
            method,
            path,
            body,
            content_type=b"multipart/form-data; boundary=" + boundary,
            content_length=None,
        )
        assert status == 413, f"{method} {path} returned {status}"
        _assert_not_retained(peak, file_size)

    async def all_routes() -> None:
        for method, path, field in _file_upload_routes():
            await check(method, path, field)

    anyio.run(all_routes)


def test_file_at_the_per_file_cap_is_not_refused_for_size(signed_in_user) -> None:
    boundary, body = _multipart(FIELD_NAME, [("notes.pdf", _pdf(settings.MAX_FILE_SIZE))])
    path = f"/api/threads/{THREAD_ID}/documents"

    async def check() -> int | None:
        status, _peak = await _invoke(
            "POST",
            path,
            body,
            content_type=b"multipart/form-data; boundary=" + boundary,
            content_length=len(body),
        )
        return status

    assert anyio.run(check) != 413


def test_several_files_under_the_cap_are_not_refused_for_size(signed_in_user) -> None:
    """The 55 MiB request cap is what allows more than one file; each file stays at 10 MiB."""
    half = settings.MAX_FILE_SIZE // 2
    boundary, body = _multipart(
        FIELD_NAME,
        [("one.pdf", _pdf(half)), ("two.pdf", _pdf(half))],
    )
    assert len(body) > settings.MAX_FILE_SIZE
    path = f"/api/threads/{THREAD_ID}/documents"

    async def check() -> int | None:
        status, _peak = await _invoke(
            "POST",
            path,
            body,
            content_type=b"multipart/form-data; boundary=" + boundary,
            content_length=len(body),
        )
        return status

    assert anyio.run(check) != 413


def test_parallel_uploads_cannot_all_buffer_at_once(signed_in_user) -> None:
    file_size = settings.MAX_FILE_SIZE + OVERSHOOT
    boundary, body = _multipart(FIELD_NAME, [("big.pdf", _pdf(file_size))])
    path = f"/api/threads/{THREAD_ID}/documents"
    content_type = b"multipart/form-data; boundary=" + boundary

    async def all_requests() -> tuple[list[int | None], int]:
        gate = _BufferGate(PARALLEL_UPLOADS)
        results: list[int | None] = []

        async def collect() -> None:
            entered = False

            async def on_first_byte() -> None:
                nonlocal entered
                await gate.arrive()
                entered = True
                await gate.wait_for_peers()

            try:
                status, _peak = await _invoke(
                    "POST",
                    path,
                    body,
                    content_type=content_type,
                    content_length=len(body),
                    on_first_byte=on_first_byte,
                    trace=False,
                )
                results.append(status)
            finally:
                if entered:
                    await gate.leave()

        async with anyio.create_task_group() as group:
            for _ in range(PARALLEL_UPLOADS):
                group.start_soon(collect)
        return results, gate.peak

    statuses, peak = anyio.run(all_requests)
    assert peak <= MAX_CONCURRENT_BUFFERING, (
        f"{peak} uploads buffered at once; the cap is {MAX_CONCURRENT_BUFFERING}"
    )
    assert statuses, "parallel uploads produced no responses"
    assert all(status in {413, 429, 503} for status in statuses), statuses
    assert 413 in statuses, statuses


class _BufferGate:
    def __init__(self, launch: int) -> None:
        self.launch = launch
        self.inflight = 0
        self.peak = 0
        self._lock = anyio.Lock()
        self._release = anyio.Event()

    async def arrive(self) -> None:
        async with self._lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            if self.inflight >= self.launch:
                self._release.set()

    async def wait_for_peers(self) -> None:
        with anyio.move_on_after(GATE_WAIT_SECONDS):
            await self._release.wait()

    async def leave(self) -> None:
        async with self._lock:
            self.inflight -= 1


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(port: int, log_path: Path) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.2):
                return
        except OSError:
            time.sleep(0.05)
    detail = log_path.read_text() if log_path.exists() else "nginx produced no error log"
    raise AssertionError(detail)


def _hold_partial_upload(port: int, path: str) -> str:
    """Send a normal-sized upload and stop. 'held' means the proxy kept the connection."""
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: localhost\r\n"
        f"Content-Type: multipart/form-data; boundary=----held\r\n"
        f"Content-Length: {1024 * 1024}\r\n"
        f"Connection: keep-alive\r\n"
        f"\r\n"
    ).encode() + b"A" * 1024
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(request)
        sock.settimeout(2)
        try:
            data = sock.recv(256)
        except socket.timeout:
            return "held"
    finally:
        sock.close()
    if not data:
        return "rejected"
    line = data.split(b"\r\n", 1)[0]
    return "rejected" if line.startswith(b"HTTP/") else "held"


def test_nginx_caps_concurrent_document_uploads(tmp_path: Path) -> None:
    nginx = shutil.which("nginx")
    assert nginx, "nginx is required to exercise web/nginx.conf"

    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(16)
    upstream_port = int(upstream.getsockname()[1])
    stop = threading.Event()

    def accept_forever() -> None:
        upstream.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _addr = upstream.accept()
            except socket.timeout:
                continue
            conn.close()

    threading.Thread(target=accept_forever, daemon=True).start()
    listen = _free_port()
    html = tmp_path / "html"
    html.mkdir()
    for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
        (tmp_path / name).mkdir()
    shipped = NGINX.read_text()
    shipped = shipped.replace("listen 80;", f"listen 127.0.0.1:{listen};", 1)
    shipped = shipped.replace("http://api:8000", f"http://127.0.0.1:{upstream_port}")
    shipped = shipped.replace("root /usr/share/nginx/html;", f"root {html};", 1)
    shipped_path = tmp_path / "shipped.conf"
    shipped_path.write_text(shipped)
    log_path = tmp_path / "error.log"
    config = tmp_path / "nginx.conf"
    config.write_text(
        "\n".join(
            [
                "worker_processes 1;",
                f"pid {tmp_path / 'nginx.pid'};",
                f"error_log {log_path} warn;",
                "events { worker_connections 64; }",
                "http {",
                f"    access_log {tmp_path / 'access.log'};",
                f"    client_body_temp_path {tmp_path / 'client_body'} 1 2;",
                f"    proxy_temp_path {tmp_path / 'proxy'} 1 2;",
                f"    fastcgi_temp_path {tmp_path / 'fastcgi'} 1 2;",
                f"    uwsgi_temp_path {tmp_path / 'uwsgi'} 1 2;",
                f"    scgi_temp_path {tmp_path / 'scgi'} 1 2;",
                f"    include {shipped_path};",
                "}",
                "",
            ]
        )
    )
    process = subprocess.Popen(
        [nginx, "-p", str(tmp_path), "-c", str(config), "-g", "daemon off;"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    path = f"/api/threads/{THREAD_ID}/documents"
    try:
        try:
            _wait_for_port(listen, log_path)
        except AssertionError:
            if process.poll() is not None:
                _out, err = process.communicate()
                raise AssertionError(err.decode() or log_path.read_text()) from None
            raise
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt() -> None:
            outcome = _hold_partial_upload(listen, path)
            with lock:
                outcomes.append(outcome)

        workers = [threading.Thread(target=attempt) for _ in range(PARALLEL_UPLOADS)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
        held = outcomes.count("held")
        rejected = outcomes.count("rejected")
        assert held + rejected == PARALLEL_UPLOADS, outcomes
        assert 1 <= held <= MAX_CONCURRENT_BUFFERING, outcomes
        assert rejected >= PARALLEL_UPLOADS - MAX_CONCURRENT_BUFFERING, outcomes
    finally:
        stop.set()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        upstream.close()
