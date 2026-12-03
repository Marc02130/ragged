"""Bounds on password hashing for login and registration."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from fastapi import HTTPException, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import LoginAttempt

TOO_MANY_ATTEMPTS = "Too many sign-in attempts. Try again later."
_SWEEP_INTERVAL_SECONDS = 60


def _too_many(retry_after: float) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=TOO_MANY_ATTEMPTS,
        headers={"Retry-After": str(max(1, int(retry_after)))},
    )


class _InFlightLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def acquire(self, key: str, limit: int) -> bool:
        with self._lock:
            current = self._counts.get(key, 0)
            if current >= limit:
                return False
            self._counts[key] = current + 1
            return True

    def release(self, key: str) -> None:
        with self._lock:
            remaining = self._counts.get(key, 0) - 1
            if remaining > 0:
                self._counts[key] = remaining
            else:
                self._counts.pop(key, None)


_in_flight = _InFlightLimiter()
_sweep_lock = threading.Lock()
_last_sweep = 0.0


def client_address(request: Request) -> str:
    # The ASGI peer. Reading X-Forwarded-For here would let any client mint new budgets;
    # uvicorn only rewrites the peer from it for proxies in --forwarded-allow-ips.
    return request.client.host if request.client else ""


@contextmanager
def password_hash_slot(request: Request) -> Iterator[None]:
    """Hold one of the client's in-flight password hash slots, or raise 429."""
    key = client_address(request)
    if not _in_flight.acquire(key, settings.AUTH_MAX_INFLIGHT_PER_CLIENT):
        raise _too_many(1)
    try:
        yield
    finally:
        _in_flight.release(key)


def _window_start():
    return func.now() - timedelta(seconds=settings.AUTH_FAILED_LOGIN_WINDOW_SECONDS)


def _sweep_expired(session: Session) -> None:
    global _last_sweep
    now = time.monotonic()
    with _sweep_lock:
        if now - _last_sweep < _SWEEP_INTERVAL_SECONDS:
            return
        _last_sweep = now
    session.execute(
        delete(LoginAttempt)
        .where(LoginAttempt.attempted_at < _window_start())
        .execution_options(synchronize_session=False)
    )


def record_failed_login(session: Session, email: str) -> HTTPException:
    """Record a wrong password for ``email`` and return the error to send.

    Only call this after the password check has failed. Anyone can submit
    failures for any email, so the count must never refuse a password before
    it is checked: past the cap a wrong password gets 429 instead of 401, and
    a correct one still signs in and clears the count.
    """
    _sweep_expired(session)
    session.add(LoginAttempt(email=email))
    session.flush()
    count, oldest_age = session.execute(
        select(
            func.count(),
            func.extract("epoch", func.now() - func.min(LoginAttempt.attempted_at)),
        ).where(LoginAttempt.email == email, LoginAttempt.attempted_at >= _window_start())
    ).one()
    session.commit()
    if count > settings.AUTH_MAX_FAILED_LOGINS:
        return _too_many(settings.AUTH_FAILED_LOGIN_WINDOW_SECONDS - float(oldest_age or 0))
    return HTTPException(status_code=401, detail="Invalid email or password")


def clear_login_attempts(session: Session, email: str) -> None:
    session.execute(
        delete(LoginAttempt)
        .where(LoginAttempt.email == email)
        .execution_options(synchronize_session=False)
    )
    session.commit()
