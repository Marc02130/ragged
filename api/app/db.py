from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

engine: Engine
usage_engine: Engine
SessionLocal: sessionmaker[Session]


def configure_engine(url: str | None = None) -> None:
    global engine, usage_engine, SessionLocal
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
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


configure_engine()


def pool_exhausted() -> bool:
    capacity = settings.DB_POOL_SIZE + settings.DB_MAX_OVERFLOW
    return engine.pool.checkedout() >= capacity


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
