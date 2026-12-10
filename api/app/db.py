from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

engine: Engine
usage_engine: Engine
question_engine: Engine
SessionLocal: sessionmaker[Session]
QuestionSessionLocal: sessionmaker[Session]


def configure_engine(url: str | None = None) -> None:
    global engine, usage_engine, question_engine, SessionLocal, QuestionSessionLocal
    engine = create_engine(
        url or settings.DATABASE_URL,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
    )
    # Budget reservations commit on their own connection while the request session
    # still holds one from `engine`; sharing a pool could exhaust it under load.
    usage_engine = create_engine(
        url or settings.DATABASE_URL,
        pool_size=2,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
    )
    # Questions use their own pool, so a burst of them cannot take the connections
    # sign-in, upload, and readiness need from `engine`.
    question_engine = create_engine(
        url or settings.DATABASE_URL,
        pool_size=settings.DB_QUESTION_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    QuestionSessionLocal = sessionmaker(bind=question_engine, autoflush=False, autocommit=False)


configure_engine()


def pool_exhausted() -> bool:
    capacity = settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW
    return engine.pool.checkedout() >= capacity


def release_connection(session: Session) -> None:
    """End the session's transaction so its pooled connection is free during slow work.

    Call before any chat-provider request. Objects still attached to the session are
    expired, and the next query checks out a connection again.
    """
    session.commit()


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def get_question_db() -> Generator[Session, None, None]:
    session = QuestionSessionLocal()
    try:
        yield session
    finally:
        session.close()
