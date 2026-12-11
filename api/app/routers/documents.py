from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from functools import partial
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from app import db
from app.config import settings
from app.db import get_db
from app.deps import get_current_user, get_owned_thread
from app.models import Document, Thread, User, VectorChunk
from app.schemas import DocumentOut
from app.services import chunk as chunk_service
from app.services import classify
from app.services import embeddings as embeddings_service
from app.services import extract as extract_service
from app.services import files as files_service
from app.services import ingest_queue
from app.services.extract import KIND_MIME, UnsupportedFileType
from app.services.ingest_queue import IngestBatch, IngestCancelled, IngestJob
from app.upload_guard import UploadLimitedRoute

router = APIRouter(tags=["documents"], route_class=UploadLimitedRoute)

STALE_PROCESSING = timedelta(seconds=600)
FAST_RESPONSE_SECONDS = 0.2
KEEPALIVE_SECONDS = 0.5
DISCONNECT_POLL_SECONDS = 0.1
# Serializes every reservation and ingest commit on the host, so the global
# totals read under it stay current until that transaction commits.
_GLOBAL_STORAGE_LOCK = sql_text(
    "SELECT pg_advisory_xact_lock(hashtextextended('ragged:global-document-storage', 0))"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mark_stale_failed(session: Session, thread: Thread) -> None:
    cutoff = _now() - STALE_PROCESSING
    rows = session.scalars(
        select(Document).where(
            Document.thread_id == thread.id,
            Document.status == "processing",
            Document.updated_at < cutoff,
        )
    ).all()
    for doc in rows:
        _fail_document(session, doc, doc.error_message or "ingest timed out")
    if rows:
        session.commit()


def _refresh_document_count(session: Session, thread: Thread) -> None:
    thread.document_count = session.scalar(
        select(func.count())
        .select_from(Document)
        .where(Document.thread_id == thread.id, Document.status == "ready")
    ) or 0
    thread.last_activity_at = _now()
    thread.updated_at = _now()


def _discard_file(relative: str) -> None:
    try:
        files_service.unlink_if_exists(relative)
    except ValueError:
        pass


def _fail_document(session: Session, doc: Document, message: str) -> None:
    doc.status = "failed"
    doc.chunk_count = 0
    doc.error_message = message
    session.execute(delete(VectorChunk).where(VectorChunk.document_id == doc.id))
    # The row keeps its quota slot. Drop the stored bytes.
    _discard_file(doc.file_path)


def _stored_usage(session: Session, thread_id: UUID, user_id: UUID) -> tuple[int, int, int]:
    """Every row counts, failed included: its file_size stays reserved until the row is deleted."""
    thread_count, thread_size = session.execute(
        select(func.count(), func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.thread_id == thread_id
        )
    ).one()
    user_size = session.scalar(
        select(func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.user_id == user_id
        )
    )
    return thread_count or 0, thread_size or 0, user_size or 0


def _lock_global_storage(session: Session) -> None:
    """Take before any row lock; released by the transaction's commit or rollback."""
    session.execute(_GLOBAL_STORAGE_LOCK)


def _global_upload_usage(session: Session) -> tuple[int, int]:
    count, size = session.execute(
        select(func.count(), func.coalesce(func.sum(Document.file_size), 0)).select_from(Document)
    ).one()
    return count or 0, size or 0


def _embedding_bytes() -> int:
    return settings.EMBEDDING_DIM * 4


def _global_derived_bytes(session: Session) -> int:
    content_bytes = session.scalar(
        select(func.coalesce(func.sum(func.octet_length(Document.content)), 0))
    )
    chunk_bytes, chunk_count = session.execute(
        select(
            func.coalesce(func.sum(func.octet_length(VectorChunk.content)), 0),
            func.count(),
        ).select_from(VectorChunk)
    ).one()
    return (content_bytes or 0) + (chunk_bytes or 0) + (chunk_count or 0) * _embedding_bytes()


def _global_quota_error(session: Session, file_count: int, batch_size: int) -> str | None:
    global_count, global_size = _global_upload_usage(session)
    if global_count + file_count > settings.MAX_GLOBAL_FILE_COUNT:
        return "Global file count quota exceeded"
    if global_size + batch_size > settings.MAX_GLOBAL_UPLOAD_BYTES:
        return "Global upload size quota exceeded"
    if _global_derived_bytes(session) >= settings.MAX_GLOBAL_DERIVED_BYTES:
        return "Global derived storage quota exceeded"
    return None


def _write_reserved(session: Session, doc_id: UUID, data: bytes) -> bool:
    """Write bytes only while holding the reserved row, so a concurrent delete cannot orphan them."""
    doc = session.scalars(
        select(Document).where(Document.id == doc_id).with_for_update()
    ).one_or_none()
    if doc is None or doc.status != "processing":
        session.commit()
        return False
    files_service.write_bytes(doc.file_path, data)
    session.commit()
    return True


@router.get("/threads/{thread_id}/documents", response_model=list[DocumentOut])
def list_documents(
    thread: Thread = Depends(get_owned_thread),
    session: Session = Depends(get_db),
) -> list[Document]:
    _mark_stale_failed(session, thread)
    return list(
        session.scalars(
            select(Document)
            .where(Document.thread_id == thread.id)
            .order_by(Document.created_at)
        )
    )


@router.get("/threads/{thread_id}/documents/{doc_id}", response_model=DocumentOut)
def get_document(
    doc_id: UUID,
    thread: Thread = Depends(get_owned_thread),
    session: Session = Depends(get_db),
) -> Document:
    _mark_stale_failed(session, thread)
    doc = session.get(Document, doc_id)
    if doc is None or doc.thread_id != thread.id or doc.user_id != thread.user_id:
        raise HTTPException(status_code=404, detail="Document not found")
    return doc


@router.delete("/threads/{thread_id}/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(
    doc_id: UUID,
    thread: Thread = Depends(get_owned_thread),
    session: Session = Depends(get_db),
) -> Response:
    doc = session.get(Document, doc_id)
    if doc is None or doc.thread_id != thread.id or doc.user_id != thread.user_id:
        raise HTTPException(status_code=404, detail="Document not found")
    relative = doc.file_path
    session.delete(doc)
    _refresh_document_count(session, thread)
    session.commit()
    _discard_file(relative)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _reserve_batch(
    session: Session,
    user: User,
    thread: Thread,
    payloads: list[tuple[str, bytes, str]],
) -> list[tuple[UUID, bytes, str]]:
    """Record the whole batch as processing rows before any file is written.

    The user row is locked before the thread row so every upload by one user
    serializes in the same order, across threads. Both locks are held until the
    single commit that records the reservation. Every existing row counts,
    failed included, so a failed ingest keeps its slot until the user deletes it.
    The host-wide storage lock comes first, so the global totals cannot change
    between the check and that commit.
    """
    _lock_global_storage(session)
    locked_user = session.execute(
        select(User).where(User.id == user.id).with_for_update()
    ).scalar_one_or_none()
    locked_thread = session.execute(
        select(Thread)
        .where(Thread.id == thread.id, Thread.user_id == user.id)
        .with_for_update()
    ).scalar_one_or_none()
    if locked_user is None or locked_thread is None:
        session.rollback()
        raise HTTPException(status_code=404, detail="Thread not found")

    existing_count, existing_size, user_size = _stored_usage(
        session, locked_thread.id, locked_user.id
    )
    batch_size = sum(len(data) for _, data, _ in payloads)
    quota_error: str | None = None
    if existing_count + len(payloads) > settings.MAX_FILES_PER_THREAD:
        quota_error = "Thread file count quota exceeded"
    elif existing_size + batch_size > settings.MAX_TOTAL_SIZE_PER_THREAD:
        quota_error = "Thread size quota exceeded"
    elif user_size + batch_size > settings.MAX_TOTAL_SIZE_PER_USER:
        quota_error = "User size quota exceeded"
    else:
        quota_error = _global_quota_error(session, len(payloads), batch_size)
    if quota_error is not None:
        session.rollback()
        raise HTTPException(status_code=413, detail=quota_error)

    created: list[tuple[UUID, bytes, str]] = []
    for name, data, kind in payloads:
        doc = Document(
            thread_id=locked_thread.id,
            user_id=locked_user.id,
            file_path=files_service.new_relative_path(locked_user.id, locked_thread.id, kind),
            file_name=name,
            file_size=len(data),
            file_type=KIND_MIME[kind],
            title=name,
            content=None,
            status="processing",
        )
        session.add(doc)
        session.flush()
        created.append((doc.id, data, kind))
    session.commit()
    return created


@router.post(
    "/threads/{thread_id}/documents",
    response_model=list[DocumentOut],
    responses={202: {"description": "Accepted; documents are still processing"}},
    max_body_size=settings.MAX_UPLOAD_BODY_BYTES,
)
def upload_documents(
    request: Request,
    response: Response,
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    thread: Thread = Depends(get_owned_thread),
    session: Session = Depends(get_db),
) -> list[Document]:
    if not files:
        raise HTTPException(status_code=422, detail="No files uploaded")

    payloads: list[tuple[str, bytes, str]] = []
    for upload in files:
        if upload.size is not None and upload.size > settings.MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail="File too large")
        data = upload.file.read(settings.MAX_FILE_SIZE + 1)
        if len(data) > settings.MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail="File too large")
        try:
            kind = extract_service.detect_kind(data)
        except UnsupportedFileType:
            raise HTTPException(status_code=415, detail="Unsupported file type") from None
        payloads.append((files_service.display_name(upload.filename), data, kind))

    reserved = _reserve_batch(session, user, thread, payloads)
    created_ids = [doc_id for doc_id, _, _ in reserved]
    stored: list[UUID] = []
    for doc_id, data, _kind in reserved:
        try:
            if _write_reserved(session, doc_id, data):
                stored.append(doc_id)
        except Exception as exc:  # noqa: BLE001 — per-file failure before ingest
            session.rollback()
            doc = session.get(Document, doc_id)
            if doc is not None and doc.status == "processing":
                _fail_document(session, doc, str(exc))
                session.commit()

    if stored:
        user_id = user.id
        thread_id = thread.id
        ingest = ingest_queue.queue.submit(
            user_id,
            [
                partial(_run_ingest, user_id=user_id, thread_id=thread_id, doc_id=doc_id)
                for doc_id in stored
            ],
        )
        if not ingest.started:
            response.status_code = status.HTTP_202_ACCEPTED
            return _load_documents(session, created_ids)
        if not ingest.wait(FAST_RESPONSE_SECONDS):
            deadline = time.monotonic() + settings.INGEST_WAIT_SECONDS
            return StreamingResponse(
                _stream_until_settled(request, ingest, created_ids, deadline),
                media_type="application/json",
            )

    rows = _load_documents(session, created_ids)
    if rows and all(row.status == "failed" for row in rows):
        detail = rows[0].error_message or "no usable text after dropping junk chunks"
        raise HTTPException(status_code=422, detail=detail)
    return rows


async def _stream_until_settled(
    request: Request, ingest: IngestBatch, doc_ids: list[UUID], deadline: float
) -> AsyncIterator[bytes]:
    """Hold the response open for a running ingest, then send the documents.

    Leading whitespace is valid JSON. Writing it is what exposes a client that
    went away without a FIN reaching us; any early end cancels the ingest.
    """
    finished = False
    try:
        while not ingest.done and time.monotonic() < deadline:
            yield b" "
            next_ping = min(deadline, time.monotonic() + KEEPALIVE_SECONDS)
            if await _disconnected_before(request, ingest, next_ping):
                return
        body = await run_in_threadpool(_documents_json, doc_ids)
        finished = True
        yield body
    finally:
        if not finished:
            ingest.cancel()


async def _disconnected_before(request: Request, ingest: IngestBatch, until: float) -> bool:
    while not ingest.done:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return False
        if await _client_disconnected(request, min(remaining, DISCONNECT_POLL_SECONDS)):
            return True
    return False


def _documents_json(doc_ids: list[UUID]) -> bytes:
    with db.SessionLocal() as session:
        rows = _load_documents(session, doc_ids)
        payload = [DocumentOut.model_validate(row).model_dump(mode="json") for row in rows]
    return json.dumps(payload).encode()


async def _client_disconnected(request: Request, wait: float) -> bool:
    # Request.is_disconnected() never reports through BaseHTTPMiddleware (its
    # receive runs in a task group that swallows an immediately-cancelled
    # read), so wait on receive() for a bounded time instead.
    with anyio.move_on_after(wait):
        message = await request.receive()
        return message["type"] == "http.disconnect"
    return False


def _load_documents(session: Session, doc_ids: list[UUID]) -> list[Document]:
    found = {
        row.id: row
        for row in session.scalars(
            select(Document)
            .where(Document.id.in_(doc_ids))
            .execution_options(populate_existing=True)
        )
    }
    return [found[doc_id] for doc_id in doc_ids if doc_id in found]


def _run_ingest(job: IngestJob, *, user_id: UUID, thread_id: UUID, doc_id: UUID) -> None:
    reason = "ingest interrupted"
    try:
        job.raise_if_cancelled()
        _ingest_document(job, doc_id, user_id)
    except IngestCancelled:
        reason = "upload cancelled"
    except Exception as exc:  # noqa: BLE001 — per-file failure
        reason = str(exc)
    _finish_ingest(thread_id, doc_id, reason)


def _finish_ingest(thread_id: UUID, doc_id: UUID, reason: str) -> None:
    """Fail the document if it never reached ready, then recount the thread."""
    with db.SessionLocal() as session:
        doc = session.get(Document, doc_id, with_for_update=True)
        if doc is not None and doc.status == "processing":
            _fail_document(session, doc, reason)
        thread = session.get(Thread, thread_id)
        if thread is not None:
            _refresh_document_count(session, thread)
        session.commit()


def _ingest_document(job: IngestJob, doc_id: UUID, user_id: UUID) -> None:
    # No database connection is held while extracting, chunking, or embedding.
    with db.SessionLocal() as session:
        doc = session.get(Document, doc_id)
        if doc is None or doc.status != "processing":
            return
        relative = doc.file_path
        user = session.get(User, user_id)
        if user is None:
            raise ValueError("user not found")
        session.expunge(user)

    data = files_service.read_bytes(relative)
    text = extract_service.extract_text(
        data, extract_service.detect_kind(data), settings.MAX_CONTENT_CHARS
    )
    if not text.strip():
        raise ValueError("empty extract")
    if len(text) > settings.MAX_CONTENT_CHARS:
        raise ValueError("extracted text too large")
    labeled = chunk_service.split_with_headings(
        text, chunk_size=settings.CHUNK_SIZE, overlap=settings.CHUNK_OVERLAP
    )
    labeled = [
        (piece, heading)
        for piece, heading in labeled
        if not classify.is_junk_chunk(piece, heading)
    ]
    pieces = [piece for piece, _heading in labeled]
    if not pieces:
        raise ValueError("no usable text after dropping junk chunks")
    if len(pieces) > settings.MAX_CHUNKS_PER_DOCUMENT:
        raise ValueError("too many chunks")
    to_embed = [
        f"[{heading}] {piece}" if heading else piece for piece, heading in labeled
    ]
    vectors: list[list[float]] = []
    batch = embeddings_service.EMBED_BATCH
    for start in range(0, len(to_embed), batch):
        job.raise_if_cancelled()
        vectors.extend(
            embeddings_service.embed_texts(to_embed[start : start + batch], user=user)
        )
    job.raise_if_cancelled()
    derived_size = (
        len(text.encode("utf-8"))
        + sum(len(piece.encode("utf-8")) for piece in pieces)
        + len(pieces) * _embedding_bytes()
    )

    with db.SessionLocal() as session:
        _lock_global_storage(session)
        doc = session.get(Document, doc_id, with_for_update=True)
        if doc is None or doc.status != "processing":
            session.rollback()
            _discard_file(relative)
            return
        if _global_derived_bytes(session) + derived_size > settings.MAX_GLOBAL_DERIVED_BYTES:
            session.rollback()
            raise ValueError("Global derived storage quota exceeded")
        for index, ((piece, heading), vector) in enumerate(zip(labeled, vectors, strict=True)):
            role = classify.classify_chunk(piece, heading)
            meta: dict = {"role": role}
            if heading:
                meta["heading"] = heading
            session.add(
                VectorChunk(
                    document_id=doc.id,
                    thread_id=doc.thread_id,
                    user_id=doc.user_id,
                    content=piece,
                    embedding=vector,
                    embedding_model=settings.EMBEDDING_MODEL,
                    chunk_index=index,
                    extra=meta,
                )
            )
        doc.content = text
        doc.status = "ready"
        doc.chunk_count = len(pieces)
        doc.embedding_model = settings.EMBEDDING_MODEL
        doc.error_message = None
        doc.updated_at = _now()
        session.commit()
