"""Rich-text ingest must not peg an ingest worker on a crafted file.

Upload accepts any RTF under MAX_FILE_SIZE. Ingest then calls extract_text,
which decodes the whole file and runs striprtf before the extracted-text cap.
striprtf substitutes hyperlinks with a backtracking regular expression and
this path has no time limit, unlike PDF extraction. These tests fail while
that parse can run without bound. They pass once a file of a few kilobytes
either yields its text or fails the document within a couple of seconds, and
the work has actually stopped, so one account cannot hold an ingest slot.

A normal short RTF, including one small hyperlink, must still extract.

Run:
    pytest tests/unit/test_unit_rtf_extract_timeout.py -o addopts=
"""

from __future__ import annotations

import os
import re
import resource
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[2] / "api"
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg://ragged:placeholder@127.0.0.1:5432/ragged",
)
os.environ.setdefault("JWT_SECRET", "placeholder-secret-placeholder-secret")

from app.services.extract import detect_kind, extract_text  # noqa: E402

pytestmark = [pytest.mark.unit]

# A few kilobytes of this shape keeps today's parser busy far longer than this.
# The bound is the spec: the ingest worker must be free again within it.
_EXTRACT_BUDGET_SECONDS = 2.0
_IDLE_SAMPLE_SECONDS = 0.4
_IDLE_CPU_LIMIT_SECONDS = 0.15
_CHILD_WALL_SECONDS = _EXTRACT_BUDGET_SECONDS + _IDLE_SAMPLE_SECONDS + 1.5
_ADVERSARIAL_SPACES = 4000

_BENIGN_RTF = b"{\\rtf1\\ansi Hello from ragged\\par}"
_BENIGN_LINK_RTF = (
    b"{\\rtf1\\ansi{\\field{\\*\\fldinst{HYPERLINK \"http://example.com\"}}"
    b"{\\fldrslt Click here}\\par}"
)


def _setting_int(name: str) -> int:
    source = (API_ROOT / "app" / "config.py").read_text()
    match = re.search(rf"^\s*{name}: int = ([0-9_]+)", source, re.M)
    if match is None:
        raise AssertionError(f"{name} missing from api/app/config.py")
    return int(match.group(1).replace("_", ""))


_MAX_CONTENT_CHARS = _setting_int("MAX_CONTENT_CHARS")
_MAX_FILE_SIZE = _setting_int("MAX_FILE_SIZE")
_INGEST_MAX_CONCURRENT = _setting_int("INGEST_MAX_CONCURRENT")
_INGEST_MAX_CONCURRENT_PER_USER = _setting_int("INGEST_MAX_CONCURRENT_PER_USER")


def _adversarial_rtf(spaces: int = _ADVERSARIAL_SPACES) -> bytes:
    """RTF magic header plus the field and hyperlink markers striprtf substitutes.

    The padding is spaces inside the hyperlink result group. That is the input
    the hyperlink expression backtracks over, and it stays well under the
    upload cap so the size check does not reject it.
    """
    text = '{\\rtf1{\\field{\\*\\fldinst{HYPERLINK "x"}}{' + (" " * spaces)
    return text.encode("latin-1")


def _cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    child = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime + child.ru_utime + child.ru_stime


def _group_pids(pgid: int) -> list[int]:
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text()
        except OSError:
            continue
        end = raw.rfind(")")
        if end < 0:
            continue
        fields = raw[end + 1 :].split()
        if len(fields) >= 3 and fields[2] == str(pgid):
            found.append(int(entry.name))
    return found


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return
    deadline = time.monotonic() + 5
    while _group_pids(pgid) and time.monotonic() < deadline:
        time.sleep(0.05)


def _run_bounded(mode: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), mode],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=_CHILD_WALL_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        proc.wait(timeout=5)
        pytest.fail(
            f"{mode} did not finish within {_CHILD_WALL_SECONDS:.1f}s; "
            "rich-text parsing is still occupying the worker"
        )
    leftovers = [pid for pid in _group_pids(proc.pid) if pid != proc.pid]
    if leftovers:
        _kill_group(proc.pid)
        pytest.fail(
            f"{mode} returned while extraction processes {leftovers} were still running"
        )
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _extract_like_ingest(data: bytes) -> str:
    """Same call _ingest_document makes after it reads the stored upload."""
    return extract_text(data, detect_kind(data), _MAX_CONTENT_CHARS)


def _child_extract() -> None:
    data = _adversarial_rtf()
    started = time.perf_counter()
    try:
        _extract_like_ingest(data)
        outcome = "ok"
    except Exception as exc:  # noqa: BLE001 — any fast failure frees the worker
        outcome = type(exc).__name__
    elapsed = time.perf_counter() - started
    before = _cpu_seconds()
    time.sleep(_IDLE_SAMPLE_SECONDS)
    idle = _cpu_seconds() - before
    print(f"{outcome}\t{elapsed:.4f}\t{idle:.4f}", flush=True)


def _child_queue() -> None:
    from app.services.ingest_queue import IngestQueue

    payload = _adversarial_rtf()
    queue = IngestQueue(_INGEST_MAX_CONCURRENT, _INGEST_MAX_CONCURRENT_PER_USER)
    released = []

    def burn(_job: object) -> None:
        _extract_like_ingest(payload)

    def other(_job: object) -> None:
        text = _extract_like_ingest(_BENIGN_RTF)
        released.append(text)

    accounts = [uuid.uuid4() for _ in range(max(_INGEST_MAX_CONCURRENT, 1) + 1)]
    holders = accounts[:-1]
    # One running job per account fills the shipped worker cap (one each).
    for user_id in holders[:_INGEST_MAX_CONCURRENT]:
        queue.submit(user_id, [burn])
    queue.submit(accounts[-1], [other])
    deadline = time.monotonic() + _EXTRACT_BUDGET_SECONDS
    while not released and time.monotonic() < deadline:
        time.sleep(0.02)
    if not released:
        print("blocked", flush=True)
        os._exit(1)
    print("released", flush=True)
    queue._executor.shutdown(wait=True, cancel_futures=True)


def test_benign_rtf_still_extracts() -> None:
    hello = _extract_like_ingest(_BENIGN_RTF)
    assert "Hello from ragged" in hello
    linked = _extract_like_ingest(_BENIGN_LINK_RTF)
    assert "Click here" in linked


def test_field_hyperlink_rtf_extract_is_time_bounded() -> None:
    data = _adversarial_rtf()
    assert data.startswith(b"{\\rtf")
    assert len(data) <= _MAX_FILE_SIZE
    assert len(data) < _MAX_CONTENT_CHARS
    assert detect_kind(data) == "rtf"

    completed = _run_bounded("--extract")
    assert completed.returncode == 0, (
        f"extract child rc={completed.returncode} stdout={completed.stdout!r} "
        f"stderr={completed.stderr[-2000:]!r}"
    )
    line = ""
    for candidate in reversed(completed.stdout.splitlines()):
        if "\t" in candidate:
            line = candidate
            break
    assert line, f"extract child produced no result: {completed.stdout!r}"
    outcome, elapsed_text, idle_text = line.split("\t")
    elapsed = float(elapsed_text)
    idle = float(idle_text)
    assert elapsed <= _EXTRACT_BUDGET_SECONDS, (
        f"extract_text on a {len(data)}-byte RTF took {elapsed:.2f}s "
        f"(outcome {outcome}); an ingest worker stays inside the parse"
    )
    assert idle <= _IDLE_CPU_LIMIT_SECONDS, (
        f"extract_text returned ({outcome}) but the process kept burning CPU "
        f"({idle:.2f}s during a {_IDLE_SAMPLE_SECONDS}s pause)"
    )


def test_field_hyperlink_rtf_does_not_block_other_ingest() -> None:
    assert _INGEST_MAX_CONCURRENT_PER_USER >= 1
    assert _INGEST_MAX_CONCURRENT >= 1
    completed = _run_bounded("--queue")
    assert completed.returncode == 0, (
        f"another user's ingest stayed queued behind rich-text parsing "
        f"(rc={completed.returncode} stdout={completed.stdout!r} "
        f"stderr={completed.stderr[-2000:]!r})"
    )
    assert "released" in completed.stdout


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--extract":
        _child_extract()
    elif mode == "--queue":
        _child_queue()
    else:
        raise SystemExit(f"unknown mode {mode!r}")
