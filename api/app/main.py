from fastapi import APIRouter, FastAPI, HTTPException
from sqlalchemy import text

from app import db
from app.config import settings
from app.origin import OriginAllowlistMiddleware
from app.routers.auth import router as auth_router
from app.routers.documents import router as documents_router
from app.routers.messages import router as messages_router
from app.routers.settings import router as settings_router
from app.routers.threads import router as threads_router

app = FastAPI(title="RAGged", max_body_size=settings.MAX_JSON_BODY_BYTES)
app.add_middleware(OriginAllowlistMiddleware)

if settings.cors_origin_list:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

api = APIRouter(prefix="/api")
api.include_router(auth_router)
api.include_router(threads_router)
api.include_router(documents_router)
api.include_router(messages_router)
api.include_router(settings_router)


@api.get("/health")
async def health() -> dict[str, str]:
    """Liveness. async, no I/O — does not reflect database or worker capacity."""
    return {"status": "ok"}


@api.get("/ready")
def ready() -> dict[str, str]:
    """Readiness. Fails fast when the pool is exhausted, else sync SELECT 1."""
    if db.pool_exhausted():
        raise HTTPException(status_code=503, detail="database pool exhausted")
    with db.SessionLocal() as session:
        session.execute(text("SELECT 1"))
    return {"status": "ok"}


app.include_router(api)
