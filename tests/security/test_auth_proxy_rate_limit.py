"""Sign-in rate limits must follow the browser, not the TLS proxy in front of nginx.

web/Dockerfile serves the site with nginx:1.30-alpine. web/nginx.conf caps
POST /api/auth/login and POST /api/auth/register in one zone, auth_hash, keyed
by $binary_remote_addr. The deployment docs put Caddy, Traefik, or a cloud load
balancer in front of published port 8080. These tests place that proxy at
10.66.0.10 (network 10.66.0.0/24, inside 10.0.0.0/8) and an untrusted peer at
192.0.2.10. Each forwarded client is a distinct X-Forwarded-For value the proxy
sets. The untrusted peer is not a proxy nginx may trust.

They fail while every forwarded client shares the proxy's bucket. A fix that
trusts the proxy address and still rate-limits on the rewritten client address
makes them pass. Trusting a client-supplied forwarded address from 192.0.2.10
must not.

The upstream on api:8000 is only a local responder so an allowed request can be
told apart from nginx's own 429. The limit runs before proxy_pass.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import socket
import subprocess
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tests.paths import NGINX

pytestmark = pytest.mark.security

PROXY_NET = "10.66.0.0/24"
PROXY_GW = "10.66.0.1"
PROXY_ADDR = "10.66.0.10"
OUTSIDER_NET = "192.0.2.0/24"
OUTSIDER_GW = "192.0.2.1"
OUTSIDER_ADDR = "192.0.2.10"
FLOOD = 12
IMAGE_REF = "nginx:1.30-alpine"
CACHE = Path(os.environ.get("NGINX_ROOT", "/tmp/nginx-1.30.9-alpine"))
PREFIX = "/srv/ngx"
CLIENT = Path("/tmp/ragged-auth-rate-client.py")

_CLIENT_SRC = textwrap.dedent(
    """\
    import sys
    import urllib.error
    import urllib.request

    dest, forwarded = sys.argv[1], sys.argv[2]
    req = urllib.request.Request(
        dest,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Forwarded-For": forwarded,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        status = exc.code
    sys.stdout.write(f"{status}\\n{body}")
    """
)


def _run(cmd: list[str], *, check: bool = True, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, check=check, input=input_bytes, capture_output=True)


def _sudo(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return _run(["sudo", *cmd], check=check)


def _ensure_nginx_root() -> Path:
    binary = CACHE / "usr" / "sbin" / "nginx"
    if binary.is_file() and _nginx_version(binary):
        return CACHE
    if CACHE.exists():
        shutil.rmtree(CACHE)
    CACHE.mkdir(parents=True)
    token = _registry_token()
    manifest = _registry_json(
        token,
        f"https://registry-1.docker.io/v2/library/nginx/manifests/{IMAGE_REF.split(':', 1)[1]}",
        "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json",
    )
    digest = _amd64_digest(manifest)
    image = _registry_json(
        token,
        f"https://registry-1.docker.io/v2/library/nginx/manifests/{digest}",
        "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
    )
    for layer in image["layers"]:
        blob = layer["digest"]
        raw = _registry_bytes(token, f"https://registry-1.docker.io/v2/library/nginx/blobs/{blob}")
        _extract_layer(raw, CACHE)
    if not binary.is_file():
        raise RuntimeError(f"{IMAGE_REF} did not contain {binary}")
    version = _nginx_version(binary)
    if version != "1.30.9":
        raise RuntimeError(f"{IMAGE_REF} resolved to nginx/{version}, expected 1.30.9")
    return CACHE


def _nginx_version(binary: Path) -> str:
    if not (CACHE / "lib" / "ld-musl-x86_64.so.1").is_file() and not binary.is_file():
        return ""
    proc = _sudo(
        [
            "chroot",
            str(CACHE if binary.is_relative_to(CACHE) else binary.parents[2]),
            "/usr/sbin/nginx",
            "-v",
        ],
        check=False,
    )
    text = (proc.stderr or proc.stdout or b"").decode()
    marker = "nginx/"
    if marker not in text:
        return ""
    return text.split(marker, 1)[1].split()[0].strip()


def _registry_token() -> str:
    req = urllib.request.Request(
        "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/nginx:pull"
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.load(resp)
    return payload["token"]


def _registry_json(token: str, url: str, accept: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": accept})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _registry_bytes(token: str, url: str) -> bytes:
    # The blob host redirects. curl follows it; urllib keeps the registry token
    # on that hop and the blob host answers 400.
    proc = subprocess.run(
        ["curl", "-fsSL", "-H", f"Authorization: Bearer {token}", url],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode() or f"curl failed for {url}")
    return proc.stdout


def _amd64_digest(index: dict) -> str:
    if "layers" in index and "manifests" not in index:
        return index.get("config", {}).get("digest", "")
    for item in index.get("manifests", []):
        plat = item.get("platform") or {}
        if plat.get("os") == "linux" and plat.get("architecture") == "amd64":
            return item["digest"]
    raise RuntimeError(f"no linux/amd64 manifest for {IMAGE_REF}")


def _extract_layer(blob: bytes, dest: Path) -> None:
    payload = gzip.decompress(blob)
    proc = subprocess.run(["tar", "-C", str(dest), "-xf", "-"], input=payload, check=False, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode() or "tar failed extracting nginx image layer")


def _prepare_root(root: Path) -> None:
    dev = root / "dev"
    dev.mkdir(parents=True, exist_ok=True)
    if not _is_mount(dev):
        _sudo(["mount", "--bind", "/dev", str(dev)])
    hosts = root / "etc" / "hosts"
    text = hosts.read_text() if hosts.exists() else ""
    if " api\n" not in f" {text}\n" and not text.endswith(" api") and "\tapi" not in text:
        hosts.write_text(text + ("" if text.endswith("\n") or text == "" else "\n") + "127.0.0.1 api\n")
    prefix = root / PREFIX.lstrip("/")
    prefix.mkdir(parents=True, exist_ok=True)
    (prefix / "mime.types").write_text("types { text/html html; application/json json; }\n")


def _is_mount(path: Path) -> bool:
    proc = _run(["mountpoint", "-q", str(path)], check=False)
    return proc.returncode == 0


def _write_main_config(root: Path) -> None:
    prefix = root / PREFIX.lstrip("/")
    shutil.copyfile(NGINX, prefix / "ragged.conf")
    (prefix / "nginx.conf").write_text(
        textwrap.dedent(
            f"""\
            worker_processes 1;
            error_log {PREFIX}/error.log info;
            pid {PREFIX}/nginx.pid;
            events {{ worker_connections 128; }}
            http {{
                include {PREFIX}/mime.types;
                default_type application/octet-stream;
                access_log {PREFIX}/access.log;
                include {PREFIX}/ragged.conf;
            }}
            """
        )
    )


def _start_nginx(root: Path) -> int:
    _write_main_config(root)
    log = root / PREFIX.lstrip("/") / "error.log"
    log.write_text("")
    proc = _sudo(
        ["chroot", str(root), "/usr/sbin/nginx", "-p", PREFIX, "-c", f"{PREFIX}/nginx.conf"],
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode()
        if log.exists():
            detail += "\n" + log.read_text()[-2000:]
        raise RuntimeError(detail or "nginx failed to start")
    pid_path = root / PREFIX.lstrip("/") / "nginx.pid"
    for _ in range(50):
        if pid_path.exists() and _port_open(PROXY_GW, 80):
            return int(pid_path.read_text().strip())
        time.sleep(0.05)
    raise RuntimeError(log.read_text()[-2000:] if log.exists() else "nginx did not listen")


def _stop_nginx(root: Path, pid: int | None) -> None:
    if pid:
        _sudo(["kill", str(pid)], check=False)
        for _ in range(50):
            if not Path(f"/proc/{pid}").exists():
                break
            time.sleep(0.05)
    pid_path = root / PREFIX.lstrip("/") / "nginx.pid"
    if pid_path.exists():
        pid_path.unlink()


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


class _Stub:
    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        code = textwrap.dedent(
            """\
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        self.rfile.read(length)
                    body = b'{"detail":"upstream"}'
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, fmt, *args):
                    return

            ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
            """
        )
        self.proc = subprocess.Popen(["python3", "-c", code])
        for _ in range(50):
            if _port_open("127.0.0.1", 8000):
                return
            time.sleep(0.05)
        raise RuntimeError("auth stub did not listen on 127.0.0.1:8000")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _link_ns(name: str, host_link: str, ns_link: str, host_addr: str, ns_addr: str, net: str) -> None:
    _sudo(["ip", "link", "add", host_link, "type", "veth", "peer", "name", ns_link])
    _sudo(["ip", "link", "set", ns_link, "netns", name])
    _sudo(["ip", "addr", "add", f"{host_addr}/{net.split('/')[1]}", "dev", host_link])
    _sudo(["ip", "link", "set", host_link, "up"])
    _sudo(["ip", "netns", "exec", name, "ip", "addr", "add", f"{ns_addr}/{net.split('/')[1]}", "dev", ns_link])
    _sudo(["ip", "netns", "exec", name, "ip", "link", "set", ns_link, "up"])
    _sudo(["ip", "netns", "exec", name, "ip", "link", "set", "lo", "up"])


def _delete_ns(name: str, host_link: str) -> None:
    _sudo(["ip", "netns", "del", name], check=False)
    _sudo(["ip", "link", "del", host_link], check=False)


@pytest.fixture(scope="module")
def proxy_lab():
    if shutil.which("sudo") is None or shutil.which("ip") is None:
        pytest.fail("sudo and iproute2 are required to reach nginx from a proxy address")
    root = _ensure_nginx_root()
    _prepare_root(root)
    CLIENT.write_text(_CLIENT_SRC)
    _delete_ns("ragged-proxy", "rag-prx-h")
    _delete_ns("ragged-out", "rag-out-h")
    _sudo(["ip", "netns", "add", "ragged-proxy"])
    _sudo(["ip", "netns", "add", "ragged-out"])
    _link_ns("ragged-proxy", "rag-prx-h", "rag-prx-n", PROXY_GW, PROXY_ADDR, PROXY_NET)
    _link_ns("ragged-out", "rag-out-h", "rag-out-n", OUTSIDER_GW, OUTSIDER_ADDR, OUTSIDER_NET)
    stub = _Stub()
    stub.start()
    try:
        yield root
    finally:
        stub.stop()
        _delete_ns("ragged-proxy", "rag-prx-h")
        _delete_ns("ragged-out", "rag-out-h")
        dev = root / "dev"
        if _is_mount(dev):
            _sudo(["umount", str(dev)], check=False)


@pytest.fixture
def nginx(proxy_lab: Path):
    pid = _start_nginx(proxy_lab)
    try:
        yield proxy_lab
    finally:
        _stop_nginx(proxy_lab, pid)


def _post(netns: str, url: str, forwarded_for: str) -> tuple[int, str]:
    proc = _sudo(
        ["ip", "netns", "exec", netns, "python3", str(CLIENT), url, forwarded_for],
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).decode())
    status_line, _, body = proc.stdout.decode().partition("\n")
    return int(status_line), body


def _flood(netns: str, url: str, addresses: list[str]) -> list[tuple[int, str]]:
    return [_post(netns, url, address) for address in addresses]


def _assert_limited(responses: list[tuple[int, str]]) -> None:
    status, body = responses[-1]
    assert status == 429, responses
    assert "Too many sign-in attempts" in body


def _assert_allowed(response: tuple[int, str]) -> None:
    status, body = response
    assert status == 401, response
    assert "upstream" in body


def test_login_flood_through_the_proxy_does_not_lock_other_clients(nginx: Path) -> None:
    """One forwarded client can exhaust only its own login and register budget."""
    login = f"http://{PROXY_GW}/api/auth/login"
    register = f"http://{PROXY_GW}/api/auth/register"
    attacker = "198.51.100.10"
    flooded = _flood("ragged-proxy", login, [attacker] * FLOOD)
    _assert_limited(flooded)
    _assert_limited([_post("ragged-proxy", register, attacker)])
    _assert_allowed(_post("ragged-proxy", login, "198.51.100.20"))
    _assert_allowed(_post("ragged-proxy", register, "198.51.100.30"))


def test_register_flood_through_the_proxy_does_not_lock_other_clients(nginx: Path) -> None:
    """Register spends the same per-client budget, and only that client's."""
    login = f"http://{PROXY_GW}/api/auth/login"
    register = f"http://{PROXY_GW}/api/auth/register"
    attacker = "198.51.100.40"
    flooded = _flood("ragged-proxy", register, [attacker] * FLOOD)
    _assert_limited(flooded)
    _assert_limited([_post("ragged-proxy", login, attacker)])
    _assert_allowed(_post("ragged-proxy", login, "198.51.100.50"))
    _assert_allowed(_post("ragged-proxy", register, "198.51.100.60"))


def test_untrusted_peer_cannot_forge_or_escape_the_forwarded_client(nginx: Path) -> None:
    """A peer outside the proxy network cannot mint buckets or spend a client's."""
    outsider_login = f"http://{OUTSIDER_GW}/api/auth/login"
    distinct = [f"203.0.113.{index}" for index in range(1, FLOOD + 1)]
    _assert_limited(_flood("ragged-out", outsider_login, distinct))
    victim = "198.51.100.80"
    _assert_allowed(_post("ragged-proxy", f"http://{PROXY_GW}/api/auth/login", victim))
    _assert_limited(_flood("ragged-out", outsider_login, [victim] * FLOOD))
    _assert_allowed(_post("ragged-proxy", f"http://{PROXY_GW}/api/auth/login", victim))
    _assert_allowed(_post("ragged-proxy", f"http://{PROXY_GW}/api/auth/register", "198.51.100.81"))
