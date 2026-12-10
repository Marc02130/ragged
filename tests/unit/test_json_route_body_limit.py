"""Oversized JSON bodies must be refused before they are buffered.

Non-upload API routes accept only a few thousand characters, but the public
nginx server applies its 55 MB upload limit to every location, and FastAPI
reads the whole body before those field limits run. These tests are the
spec for that hole: they fail while an anonymous client can still pin
multi-megabyte bodies in the API process, and they pass once a small limit
is enforced before the body is read. Document upload keeps the large limit.
"""

from __future__ import annotations

import http.client
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import uuid
from pathlib import Path

import anyio
import pytest
from fastapi.routing import APIRoute

from app.main import app
from tests.paths import NGINX

pytestmark = pytest.mark.unit

# MessageCreate.content is 8000 characters. Four-byte UTF-8 plus JSON framing
# still fits in 64 KiB. Anything larger is not a legitimate JSON call.
MAX_JSON_BODY_BYTES = 64 * 1024
CHUNK_BYTES = 8 * 1024
# Large enough that nginx's compiled 1 MB default cannot satisfy both sides:
# JSON routes must reject it, and document upload must still accept it.
PROBE_BYTES = 8 * 1024 * 1024
THREAD_ID = "00000000-0000-0000-0000-000000000001"
UPLOAD_PATH = f"/api/threads/{THREAD_ID}/documents"

REQUIRED_JSON_ROUTES = {
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/threads"),
    ("POST", f"/api/threads/{THREAD_ID}/messages"),
    ("PUT", "/api/settings/llm"),
}


def _json_body_routes() -> list[tuple[str, str]]:
    """Every mounted JSON body route, with path parameters filled in."""
    found: list[tuple[str, str]] = []

    def walk(router: object, prefix: str) -> None:
        for route in router.routes:  # type: ignore[attr-defined]
            if type(route).__name__ == "_IncludedRouter":
                child = prefix + (route.include_context.prefix or "")
                walk(route.original_router, child)
                continue
            if not isinstance(route, APIRoute) or not route.dependant.body_params:
                continue
            kinds = [type(param.field_info).__name__ for param in route.dependant.body_params]
            if any(kind in {"File", "Form"} for kind in kinds):
                continue
            method = "PUT" if "PUT" in route.methods else "POST"
            path = (prefix + route.path).replace("{thread_id}", THREAD_ID)
            found.append((method, path))

    walk(app.router, "")
    return found


def _body_of(size: int) -> bytes:
    padding = max(0, size - len(b'{"x":""}'))
    body = b'{"x":"' + (b"A" * padding) + b'"}'
    if len(body) < size:
        body += b" " * (size - len(body))
    return body[:size]


async def _invoke(
    method: str,
    path: str,
    body: bytes,
    *,
    content_length: int | None,
    content_type: bytes,
    chunk_size: int = CHUNK_BYTES,
) -> tuple[int, int]:
    """Return (status, body bytes pulled before the response starts)."""
    chunks = [body[index : index + chunk_size] for index in range(0, len(body), chunk_size)]
    if not chunks:
        chunks = [b""]
    pulled = 0
    index = 0
    status_holder: dict[str, int | None] = {"status": None, "pulled": None}

    async def receive() -> dict[str, object]:
        nonlocal pulled, index
        if index >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[index]
        index += 1
        pulled += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(chunks),
        }

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start" and status_holder["pulled"] is None:
            status_holder["status"] = int(message["status"])  # type: ignore[arg-type]
            status_holder["pulled"] = pulled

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
        "client": ("203.0.113.10", 4242),
        "server": ("test", 80),
    }
    await app(scope, receive, send)
    assert status_holder["status"] is not None, f"{method} {path} produced no response"
    return int(status_holder["status"]), int(status_holder["pulled"])


def test_json_routes_reject_oversized_content_length_before_reading() -> None:
    routes = _json_body_routes()
    assert set(REQUIRED_JSON_ROUTES) <= set(routes)

    oversized = _body_of(MAX_JSON_BODY_BYTES + 1)

    async def check(method: str, path: str) -> None:
        status, pulled = await _invoke(
            method,
            path,
            oversized,
            content_length=len(oversized),
            content_type=b"application/json",
        )
        assert status == 413, f"{method} {path} returned {status} after reading {pulled} bytes"
        assert pulled == 0, (
            f"{method} {path} read {pulled} bytes before rejecting "
            f"Content-Length {len(oversized)}"
        )

    async def all_routes() -> None:
        for method, path in routes:
            await check(method, path)

    anyio.run(all_routes)


def test_json_routes_stop_chunked_bodies_at_the_small_limit() -> None:
    """A missing Content-Length must not bypass the limit."""
    routes = _json_body_routes()
    body = _body_of(PROBE_BYTES // 8)

    async def check(method: str, path: str) -> None:
        status, pulled = await _invoke(
            method,
            path,
            body,
            content_length=None,
            content_type=b"application/json",
        )
        assert status == 413, f"{method} {path} returned {status}"
        assert pulled <= MAX_JSON_BODY_BYTES + CHUNK_BYTES, (
            f"{method} {path} buffered {pulled} bytes of a chunked body"
        )

    async def all_routes() -> None:
        for method, path in routes:
            await check(method, path)

    anyio.run(all_routes)


def test_json_route_still_reads_a_body_at_the_small_limit() -> None:
    body = _body_of(MAX_JSON_BODY_BYTES)

    async def check() -> None:
        status, pulled = await _invoke(
            "POST",
            "/api/threads",
            body,
            content_length=len(body),
            content_type=b"application/json",
        )
        assert status != 413
        assert pulled == len(body)

    anyio.run(check)


def test_parallel_oversized_json_requests_are_rejected_without_buffering() -> None:
    """Several in-flight thread creates must each be refused before buffering."""
    body = _body_of(256 * 1024)

    async def one() -> tuple[int, int]:
        return await _invoke(
            "POST",
            "/api/threads",
            body,
            content_length=len(body),
            content_type=b"application/json",
        )

    async def all_requests() -> list[tuple[int, int]]:
        results: list[tuple[int, int]] = []

        async def collect() -> None:
            results.append(await one())

        async with anyio.create_task_group() as group:
            for _ in range(8):
                group.start_soon(collect)
        return results

    for status, pulled in anyio.run(all_requests):
        assert status == 413, f"parallel request returned {status} after reading {pulled} bytes"
        assert pulled == 0, f"parallel request buffered {pulled} bytes"


def test_document_upload_is_not_capped_at_the_json_limit() -> None:
    payload = b"%PDF-1.4\n" + (b"A" * (PROBE_BYTES // 8))
    boundary = b"----raggedbodylimit"
    body = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="files"; filename="note.pdf"\r\n'
        b"Content-Type: application/pdf\r\n\r\n" + payload + b"\r\n"
        b"--" + boundary + b"--\r\n"
    )
    assert len(body) > MAX_JSON_BODY_BYTES

    async def check() -> None:
        status, _pulled = await _invoke(
            "POST",
            UPLOAD_PATH,
            body,
            content_length=len(body),
            content_type=b"multipart/form-data; boundary=" + boundary,
        )
        assert status != 413, "upload route applied the small JSON body limit"

    anyio.run(check)


class _RecordingHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data += chunk
        head, rest = data.split(b"\r\n\r\n", 1)
        length = 0
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        body = rest
        while len(body) < length:
            chunk = self.request.recv(65536)
            if not chunk:
                break
            body += chunk
        server = self.server
        assert isinstance(server, _RecordingServer)
        with server.lock:
            server.bodies.append(len(body[:length]))
        self.request.sendall(
            b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )


class _RecordingServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _RecordingHandler)
        self.bodies: list[int] = []
        self.lock = threading.Lock()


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


def _nginx_request(port: int, method: str, path: str, body: bytes, content_type: str) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(method, path, body=body, headers={"Content-Type": content_type})
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def test_nginx_rejects_oversized_json_and_still_proxies_uploads(tmp_path: Path) -> None:
    nginx = shutil.which("nginx")
    assert nginx, "nginx is required to exercise web/nginx.conf"

    upstream = _RecordingServer()
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    listen = _free_port()
    html = tmp_path / "html"
    html.mkdir()
    for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
        (tmp_path / name).mkdir()
    shipped = NGINX.read_text()
    shipped = shipped.replace("listen 80;", f"listen 127.0.0.1:{listen};", 1)
    shipped = shipped.replace("http://api:8000", f"http://127.0.0.1:{upstream.server_address[1]}")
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
    try:
        try:
            _wait_for_port(listen, log_path)
        except AssertionError:
            if process.poll() is not None:
                _out, err = process.communicate()
                raise AssertionError(err.decode() or log_path.read_text()) from None
            raise
        small = _nginx_request(listen, "POST", "/api/threads", b'{"title":"ok"}', "application/json")
        assert small == 204, log_path.read_text()

        probe = _body_of(PROBE_BYTES)
        json_targets = [
            ("POST", "/api/auth/register"),
            ("POST", "/api/auth/login"),
            ("POST", "/api/threads"),
            ("POST", f"/api/threads/{uuid.uuid4()}/messages"),
            ("PUT", "/api/settings/llm"),
        ]
        for method, path in json_targets:
            with upstream.lock:
                before = len(upstream.bodies)
            status = _nginx_request(listen, method, path, probe, "application/json")
            with upstream.lock:
                forwarded = upstream.bodies[before:]
            assert status == 413, f"{method} {path} was proxied with status {status}"
            assert forwarded == [], f"{method} {path} forwarded {forwarded} body bytes"

        boundary = "----raggednginx"
        upload = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="note.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode() + (b"%PDF" + b"B" * PROBE_BYTES) + f"\r\n--{boundary}--\r\n".encode()
        with upstream.lock:
            before = len(upstream.bodies)
        upload_status = _nginx_request(
            listen, "POST", UPLOAD_PATH, upload, f"multipart/form-data; boundary={boundary}"
        )
        with upstream.lock:
            forwarded = upstream.bodies[before:]
        assert upload_status != 413, "document upload was capped with the JSON body limit"
        assert forwarded and forwarded[0] == len(upload)

        statuses: list[int] = []

        def parallel(path: str) -> None:
            statuses.append(_nginx_request(listen, "POST", path, probe, "application/json"))

        workers = [threading.Thread(target=parallel, args=("/api/threads",)) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        assert statuses == [413, 413, 413, 413], statuses
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        upstream.shutdown()
        upstream.server_close()
