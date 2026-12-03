from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from app.config import settings

log = logging.getLogger(__name__)


class IngestCancelled(Exception):
    pass


class IngestJob:
    def __init__(self, user_id: uuid.UUID, run: Callable[["IngestJob"], None]) -> None:
        self.user_id = user_id
        self._run = run
        self.started = threading.Event()
        self.done = threading.Event()
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def raise_if_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise IngestCancelled()


class IngestBatch:
    """The jobs of one upload request."""

    def __init__(self, jobs: list[IngestJob]) -> None:
        self.jobs = jobs

    @property
    def started(self) -> bool:
        return any(job.started.is_set() for job in self.jobs)

    @property
    def done(self) -> bool:
        return all(job.done.is_set() for job in self.jobs)

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        return all(job.done.wait(max(0.0, deadline - time.monotonic())) for job in self.jobs)

    def cancel(self) -> None:
        for job in self.jobs:
            job.cancel()


class IngestQueue:
    """Bounded ingest runner: at most `max_running` jobs, `max_per_user` per user.

    A free slot goes to the eligible user served least recently (users with
    nothing in flight first), so a backlog on one or many accounts cannot keep
    someone else's upload waiting behind it.
    """

    def __init__(self, max_running: int, max_per_user: int) -> None:
        self.max_running = max_running
        self.max_per_user = max_per_user
        self._lock = threading.Lock()
        self._waiting: dict[uuid.UUID, deque[IngestJob]] = {}
        self._running: dict[uuid.UUID, int] = {}
        self._total_running = 0
        self._served = 0
        self._last_served: dict[uuid.UUID, int] = {}
        self._executor = ThreadPoolExecutor(max_workers=max_running, thread_name_prefix="ingest")

    def submit(
        self, user_id: uuid.UUID, runs: list[Callable[[IngestJob], None]]
    ) -> IngestBatch:
        jobs = [IngestJob(user_id, run) for run in runs]
        if jobs:
            with self._lock:
                self._waiting.setdefault(user_id, deque()).extend(jobs)
                self._dispatch_locked()
        return IngestBatch(jobs)

    def _dispatch_locked(self) -> None:
        while self._total_running < self.max_running:
            job = self._next_runnable_locked()
            if job is None:
                return
            self._total_running += 1
            self._running[job.user_id] = self._running.get(job.user_id, 0) + 1
            job.started.set()
            self._executor.submit(self._execute, job)

    def _next_runnable_locked(self) -> IngestJob | None:
        eligible = [
            user_id
            for user_id in self._waiting
            if self._running.get(user_id, 0) < self.max_per_user
        ]
        if not eligible:
            return None
        user_id = min(eligible, key=lambda u: self._last_served.get(u, 0))
        pending = self._waiting[user_id]
        job = pending.popleft()
        if not pending:
            del self._waiting[user_id]
        self._served += 1
        self._last_served[user_id] = self._served
        return job

    def _execute(self, job: IngestJob) -> None:
        try:
            job._run(job)
        except Exception:  # noqa: BLE001 — a job failure must not kill the runner
            log.exception("ingest job failed")
        finally:
            with self._lock:
                self._total_running -= 1
                remaining = self._running[job.user_id] - 1
                if remaining:
                    self._running[job.user_id] = remaining
                else:
                    del self._running[job.user_id]
                    if job.user_id not in self._waiting:
                        del self._last_served[job.user_id]
                self._dispatch_locked()
            job.done.set()


queue = IngestQueue(settings.INGEST_MAX_CONCURRENT, settings.INGEST_MAX_CONCURRENT_PER_USER)
