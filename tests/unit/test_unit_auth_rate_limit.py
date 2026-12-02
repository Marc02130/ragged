"""Login and registration must stop hashing passwords after a small burst.

The published stack listens on port 8080 and proxies ``/api/`` with no request
limit. ``POST /api/auth/login`` and ``POST /api/auth/register`` run bcrypt at
the configured cost on every call. These tests are the missing limit:

- A client address may drive at most 8 password hashes (login and registration
  combined) for requests that are in flight together. The rest are HTTP 429
  and must not call bcrypt, and a rejected registration must not insert a user.
- Eight failed logins for one email (any mix of letter case, from any client
  addresses) lock that email. The next attempt is HTTP 429, does not call
  bcrypt, and does not set a session cookie, even when the password is the one
  stored for the account. Unknown emails keep the dummy hash on attempts that
  are still inside this budget.
- ``X-Forwarded-For`` does not grant another budget. The client address is the
  TCP peer the application sees.
- nginx, loading ``web/nginx.conf`` unchanged, applies the same burst in front
  of the proxy: at most 8 of 12 immediate posts to each auth path are
  forwarded, and the rest are HTTP 429. A different ``X-Forwarded-For`` on each
  request does not raise that number.

Logout and ``GET /api/auth/me`` do not hash passwords. There is no password
change or reset route.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tests.paths import NGINX, ROOT

pytestmark = pytest.mark.unit

BURST = 8
ATTEMPTS = 12
PLACEHOLDER_PASSWORD = "placeholder-password"
OTHER_PLACEHOLDER = "placeholder-other-pw"
_IP_LOCK = threading.Lock()
_IP_SEQ = 20


def _email(tag: str) -> str:
    return f"{tag}-{uuid.uuid4().hex[:12]}@example.com"


def _next_ip() -> str:
    global _IP_SEQ
    with _IP_LOCK:
        _IP_SEQ += 1
        octet = _IP_SEQ
    if octet > 250:
        raise RuntimeError("exhausted the documentation addresses reserved for these tests")
    return f"203.0.113.{octet}"


def _client(app, ip: str) -> TestClient:
    return TestClient(app, client=(ip, 50000))


class _Probe:
    """Count bcrypt calls the auth routes actually make, and run the real hash."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, hold: bool) -> None:
        from app import auth_utils

        self.hold = hold
        self.calls: list[tuple[str, bytes | None]] = []
        self.durations: list[float] = []
        self.release = threading.Event()
        self._lock = threading.Lock()
        self._real_check = auth_utils.bcrypt.checkpw
        self._real_hash = auth_utils.bcrypt.hashpw
        monkeypatch.setattr(auth_utils.bcrypt, "checkpw", self.checkpw)
        monkeypatch.setattr(auth_utils.bcrypt, "hashpw", self.hashpw)

    def _record(self, kind: str, hashed: bytes | None) -> None:
        with self._lock:
            self.calls.append((kind, hashed))

    def checkpw(self, password: bytes, hashed: bytes) -> bool:
        self._record("checkpw", hashed)
        if self.hold:
            self.release.wait(3)
        started = time.perf_counter()
        try:
            return self._real_check(password, hashed)
        finally:
            with self._lock:
                self.durations.append(time.perf_counter() - started)

    def hashpw(self, password: bytes, salt: bytes) -> bytes:
        self._record("hashpw", None)
        if self.hold:
            self.release.wait(3)
        started = time.perf_counter()
        try:
            return self._real_hash(password, salt)
        finally:
            with self._lock:
                self.durations.append(time.perf_counter() - started)

    def finish_burst(self) -> None:
        deadline = time.perf_counter() + 2
        last = -1
        stable_at = time.perf_counter()
        while time.perf_counter() < deadline:
            with self._lock:
                current = len(self.calls)
            if current != last:
                last = current
                stable_at = time.perf_counter()
            elif current >= ATTEMPTS or (current and time.perf_counter() - stable_at >= 0.4):
                break
            time.sleep(0.02)
        self.release.set()


def _burst(app, ip: str, jobs: list[tuple[str, dict, dict | None]], probe: _Probe):
    client = _client(app, ip)

    def send(job: tuple[str, dict, dict | None]):
        path, body, headers = job
        return client.post(path, json=body, headers=headers or {})

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(send, job) for job in jobs]
        probe.finish_burst()
        return [future.result(timeout=30) for future in futures]


def _user_count(prefix: str) -> int:
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models import User

    with SessionLocal() as session:
        return int(
            session.scalar(
                select(func.count()).select_from(User).where(User.email.like(f"{prefix}%"))
            )
            or 0
        )


def test_parallel_login_hashes_only_a_small_burst(client, monkeypatch) -> None:
    probe = _Probe(monkeypatch, hold=True)
    ip = _next_ip()
    jobs = [
        (
            "/api/auth/login",
            {"email": _email("login"), "password": OTHER_PLACEHOLDER},
            {"X-Forwarded-For": f"198.51.100.{index}"},
        )
        for index in range(ATTEMPTS)
    ]
    responses = _burst(client.app, ip, jobs, probe)
    codes = [response.status_code for response in responses]
    check_calls = [item for item in probe.calls if item[0] == "checkpw"]

    assert len(check_calls) <= BURST, codes
    assert len(check_calls) >= 1
    assert max(probe.durations) > 0.05
    assert any(code == 429 for code in codes)
    assert any(code == 401 for code in codes)
    assert all(code in (401, 429) for code in codes)


def test_parallel_register_does_not_create_users_past_the_burst(client, monkeypatch) -> None:
    probe = _Probe(monkeypatch, hold=True)
    ip = _next_ip()
    tag = f"reg-{uuid.uuid4().hex[:8]}"
    emails = [_email(tag) for _ in range(ATTEMPTS)]
    jobs = [
        ("/api/auth/register", {"email": email, "password": PLACEHOLDER_PASSWORD}, None)
        for email in emails
    ]
    responses = _burst(client.app, ip, jobs, probe)
    codes = [response.status_code for response in responses]
    created = _user_count(tag)
    hash_calls = [item for item in probe.calls if item[0] == "hashpw"]

    assert len(hash_calls) <= BURST, codes
    assert created <= BURST
    assert created == sum(code == 201 for code in codes)
    assert any(code == 429 for code in codes)
    assert any(code == 201 for code in codes)
    for email, response in zip(emails, responses):
        if response.status_code == 429:
            assert _user_count(email) == 0
            cookie = response.headers.get("set-cookie", "")
            assert "ragged_session=" not in cookie.lower()


def test_login_and_register_share_one_ip_burst(client, monkeypatch) -> None:
    probe = _Probe(monkeypatch, hold=True)
    ip = _next_ip()
    jobs: list[tuple[str, dict, dict | None]] = []
    for _ in range(ATTEMPTS // 2):
        jobs.append(
            (
                "/api/auth/login",
                {"email": _email("mix"), "password": OTHER_PLACEHOLDER},
                None,
            )
        )
        jobs.append(
            (
                "/api/auth/register",
                {"email": _email("mixreg"), "password": PLACEHOLDER_PASSWORD},
                None,
            )
        )
    responses = _burst(client.app, ip, jobs, probe)
    codes = [response.status_code for response in responses]

    assert len(probe.calls) <= BURST, codes
    assert any(code == 429 for code in codes)


def test_email_locks_before_another_password_check(client, monkeypatch) -> None:
    from app import auth_utils

    probe = _Probe(monkeypatch, hold=False)
    email = _email("lock").upper()
    owner = _client(client.app, _next_ip())
    created = owner.post(
        "/api/auth/register",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )
    assert created.status_code == 201
    probe.calls.clear()
    probe.durations.clear()

    for _ in range(BURST):
        response = _client(client.app, _next_ip()).post(
            "/api/auth/login",
            json={"email": email, "password": OTHER_PLACEHOLDER},
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid email or password"

    guess = _client(client.app, _next_ip()).post(
        "/api/auth/login",
        json={"email": email.lower(), "password": PLACEHOLDER_PASSWORD},
    )
    assert len(probe.calls) <= BURST
    assert probe.calls
    assert probe.calls[0][1] != auth_utils.DUMMY_HASH
    assert guess.status_code == 429
    assert "ragged_session=" not in guess.headers.get("set-cookie", "").lower()
    me = _client(client.app, _next_ip()).get("/api/auth/me")
    assert me.status_code == 401


def test_unknown_email_keeps_dummy_hash_then_stops(client, monkeypatch) -> None:
    from app import auth_utils

    probe = _Probe(monkeypatch, hold=False)
    email = _email("missing")
    first = _client(client.app, _next_ip()).post(
        "/api/auth/login",
        json={"email": email, "password": OTHER_PLACEHOLDER},
    )
    assert first.status_code == 401
    assert first.json()["detail"] == "Invalid email or password"
    assert probe.calls[0] == ("checkpw", auth_utils.DUMMY_HASH)

    for _ in range(BURST - 1):
        response = _client(client.app, _next_ip()).post(
            "/api/auth/login",
            json={"email": email, "password": OTHER_PLACEHOLDER},
        )
        assert response.status_code == 401

    blocked = _client(client.app, _next_ip()).post(
        "/api/auth/login",
        json={"email": email, "password": OTHER_PLACEHOLDER},
    )
    assert len([item for item in probe.calls if item[0] == "checkpw"]) <= BURST
    assert blocked.status_code == 429


def test_successful_login_still_sets_a_session_cookie(client) -> None:
    ip_client = _client(client.app, _next_ip())
    email = _email("session")
    registered = ip_client.post(
        "/api/auth/register",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )
    assert registered.status_code == 201
    ip_client.post("/api/auth/logout")
    logged_in = ip_client.post(
        "/api/auth/login",
        json={"email": email, "password": PLACEHOLDER_PASSWORD},
    )
    assert logged_in.status_code == 200
    cookie = logged_in.headers.get("set-cookie", "")
    assert "ragged_session=" in cookie.lower()
    assert "httponly" in cookie.lower()
    me = ip_client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == email


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True


class _Upstream(BaseHTTPRequestHandler):
    paths: list[str] = []
    lock = threading.Lock()
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        with self.lock:
            self.paths.append(self.path)
        body = b'{"detail":"upstream"}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        return


def _as_root(argv: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    if os.geteuid() != 0:
        argv = ["sudo", *argv]
    return subprocess.run(argv, **kwargs)


_API_HOST_LINE = "127.0.0.1 api # ragged-auth-rate-limit-test"


def _ensure_api_host() -> bool:
    hosts = Path("/etc/hosts")
    text = hosts.read_text()
    if any(line.split()[:2] == ["127.0.0.1", "api"] for line in text.splitlines() if line.strip()):
        return False
    _as_root(
        ["tee", "-a", str(hosts)],
        input=_API_HOST_LINE + "\n",
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return True


def _drop_api_host() -> None:
    hosts = Path("/etc/hosts")
    kept = [line for line in hosts.read_text().splitlines() if line.strip() != _API_HOST_LINE]
    _as_root(
        ["tee", str(hosts)],
        input="\n".join(kept) + "\n",
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )


def _nginx_burst(path: str, tmp_path: Path) -> None:
    binary = shutil.which("nginx")
    assert binary, "nginx is required so web/nginx.conf is executed, not only read"

    added_host = _ensure_api_host()
    _Upstream.paths = []
    server = _Server(("127.0.0.1", 8000), _Upstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conf: Path | None = None
    proc: subprocess.Popen[bytes] | None = None
    prefix = tmp_path / "nginx"
    prefix.mkdir()
    error_log = prefix / "error.log"
    conf = prefix / "nginx.conf"
    conf.write_text(
        "\n".join(
            [
                "daemon off;",
                "worker_processes 1;",
                f"error_log {error_log};",
                f"pid {prefix / 'nginx.pid'};",
                "events { worker_connections 128; }",
                "http {",
                f"  access_log {prefix / 'access.log'};",
                f"  include {NGINX};",
                "}",
                "",
            ]
        )
    )
    command = [binary, "-p", str(prefix), "-c", str(conf)]
    if os.geteuid() != 0:
        command = ["sudo", *command]
    try:
        proc = subprocess.Popen(command)
        deadline = time.perf_counter() + 5
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                detail = error_log.read_text() if error_log.exists() else ""
                raise AssertionError(f"nginx exited {proc.returncode}: {detail}")
            try:
                with socket.create_connection(("127.0.0.1", 80), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError(error_log.read_text() if error_log.exists() else "nginx did not listen")

        def post(index: int) -> int:
            payload = json.dumps(
                {"email": f"edge-{index}@example.com", "password": PLACEHOLDER_PASSWORD}
            ).encode()
            sock = socket.create_connection(("127.0.0.1", 80), timeout=5)
            request = (
                f"POST {path} HTTP/1.1\r\n"
                "Host: localhost\r\n"
                f"X-Forwarded-For: 198.51.100.{index}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode() + payload
            sock.sendall(request)
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            sock.close()
            status = data.split(b"\r\n", 1)[0].split()[1]
            return int(status)

        with ThreadPoolExecutor(max_workers=ATTEMPTS) as pool:
            codes = list(pool.map(post, range(ATTEMPTS)))
        forwarded = len(_Upstream.paths)
        log = error_log.read_text() if error_log.exists() else ""
        assert 1 <= forwarded <= BURST, (codes, _Upstream.paths, log)
        assert any(code == 429 for code in codes), (codes, log)
        assert all(code in (401, 429) for code in codes), (codes, log)
        assert all(seen.startswith("/api/auth/") for seen in _Upstream.paths)
    finally:
        if proc is not None and conf is not None:
            quit_cmd = [binary, "-p", str(prefix), "-c", str(conf), "-s", "quit"]
            if os.geteuid() != 0:
                quit_cmd = ["sudo", *quit_cmd]
            subprocess.run(quit_cmd, check=False, timeout=5)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if added_host:
            _drop_api_host()


def test_nginx_login_burst_is_rejected_before_the_upstream(tmp_path) -> None:
    _nginx_burst("/api/auth/login", tmp_path)


def test_nginx_register_burst_is_rejected_before_the_upstream(tmp_path) -> None:
    _nginx_burst("/api/auth/register", tmp_path)


def test_repo_layout_points_at_this_nginx_config() -> None:
    """The file the edge test loads is the one the web image copies into nginx."""
    dockerfile = (ROOT / "web" / "Dockerfile").read_text()
    assert "nginx:1.27" in dockerfile
    assert "COPY nginx.conf /etc/nginx/conf.d/default.conf" in dockerfile
    compose = (ROOT / "docker-compose.yml").read_text()
    assert '"8080:80"' in compose
