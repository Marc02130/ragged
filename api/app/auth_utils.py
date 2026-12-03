from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Response
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.config import settings
from app.models import User, UserSession

_DUMMY_PASSWORD = "dummy-password-not-a-real-login"
DUMMY_HASH = bcrypt.hashpw(
    hashlib.sha256(_DUMMY_PASSWORD.encode()).hexdigest().encode(),
    bcrypt.gensalt(rounds=settings.BCRYPT_ROUNDS),
)


def sha256_hex(password: str) -> bytes:
    return hashlib.sha256(password.encode()).hexdigest().encode()


def hash_password(password: str) -> str:
    hashed = bcrypt.hashpw(sha256_hex(password), bcrypt.gensalt(rounds=settings.BCRYPT_ROUNDS))
    return hashed.decode()


def verify_password(password: str, password_hash: str | None) -> bool:
    hashed = password_hash.encode() if password_hash else DUMMY_HASH
    return bcrypt.checkpw(sha256_hex(password), hashed)


def cookie_kwargs() -> dict:
    return {
        "key": settings.COOKIE_NAME,
        "httponly": True,
        "secure": settings.COOKIE_SECURE,
        "samesite": "lax",
        "path": "/",
    }


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(value=token, max_age=settings.JWT_TTL_SECONDS, **cookie_kwargs())


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(**cookie_kwargs())


def encode_token(
    user: User,
    *,
    session_id: uuid.UUID | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    exp = now + (expires_delta or timedelta(seconds=settings.JWT_TTL_SECONDS))
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "iat": now,
        "exp": exp,
    }
    if session_id is not None:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Return (user_id, session_id). Tokens without a session id are rejected."""
    payload = jwt.decode(
        token,
        settings.JWT_SECRET,
        algorithms=["HS256"],
        options={"require": ["exp", "sub", "sid"]},
    )
    return uuid.UUID(payload["sub"]), uuid.UUID(payload["sid"])


def start_session(db: Session, user: User) -> str:
    """Persist a session row for this sign-in and return a token bound to it."""
    now = datetime.now(timezone.utc)
    ttl = timedelta(seconds=settings.JWT_TTL_SECONDS)
    db.execute(
        delete(UserSession).where(
            UserSession.user_id == user.id, UserSession.expires_at <= now
        )
    )
    row = UserSession(user_id=user.id, expires_at=now + ttl)
    db.add(row)
    db.flush()
    token = encode_token(user, session_id=row.id, expires_delta=ttl)
    db.commit()
    return token


def end_session(db: Session, token: str | None) -> None:
    """Revoke the session behind a correctly signed token, even an expired one."""
    if not token:
        return
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=["HS256"],
            options={"verify_exp": False, "require": ["sid"]},
        )
        session_id = uuid.UUID(payload["sid"])
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, AttributeError):
        return
    db.execute(delete(UserSession).where(UserSession.id == session_id))
    db.commit()
