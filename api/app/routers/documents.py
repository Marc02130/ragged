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

router = APIRouter(tags=["documents"])

STALE_PROCESSING = timedelta(seconds=600)
FAST_RESPONSE_SECONDS = 0.2
KEEPALIVE_SECONDS = 0.5
DISCONNECT_POLL_SECONDS = 0.1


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
        doc.status = "failed"
        doc.chunk_count = 0
        doc.error_message = doc.error_message or "ingest timed out"
        session.execute(delete(VectorChunk).where(VectorChunk.document_id == doc.id))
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


def _fail_document(session: Session, doc: Document, message: str) -> None:
    doc.status = "failed"
    doc.chunk_count = 0
    doc.error_message = message
    session.execute(delete(VectorChunk).where(VectorChunk.document_id == doc.id))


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
    try:
        files_service.unlink_if_exists(relative)
    except ValueError:
        pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/threads/{thread_id}/documents",
    response_model=list[DocumentOut],
    responses={202: {"description": "Accepted; documents are still processing"}},
)
def upload_documents(
    request: Request,
    response: Response,
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    thread: Thread = Depends(get_owned_thread),
    session: Session = Depends(get_db),
) -> list[Document]:
    content_length = request.headers.get("content-length")
    if content_length and int(content_length) > settings.MAX_UPLOAD_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Request body too large")
    if not files:
        raise HTTPException(status_code=422, detail="No files uploaded")

    payloads: list[tuple[str, bytes, str]] = []
    for upload in files:
        data = upload.file.read()
        if len(data) > settings.MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail="File too large")
        try:
            kind = extract_service.detect_kind(data)
        except UnsupportedFileType:
            raise HTTPException(status_code=415, detail="Unsupported file type") from None
        payloads.append((files_service.display_name(upload.filename), data, kind))

    locked = session.execute(
        select(Thread)
        .where(Thread.id == thread.id, Thread.user_id == user.id)
        .with_for_update()
    ).scalar_one()

    existing_count = session.scalar(
        select(func.count())
        .select_from(Document)
        .where(
            Document.thread_id == locked.id,
            Document.status.in_(("processing", "ready")),
        )
    ) or 0
    existing_size = session.scalar(
        select(func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.thread_id == locked.id,
            Document.status.in_(("processing", "ready")),
        )
    ) or 0
    user_size = session.scalar(
        select(func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.user_id == user.id,
            Document.status.in_(("processing", "ready")),
        )
    ) or 0
    batch_size = sum(len(data) for _, data, _ in payloads)
    if existing_count + len(payloads) > settings.MAX_FILES_PER_THREAD:
        raise HTTPException(status_code=413, detail="Thread file count quota exceeded")
    if existing_size + batch_size > settings.MAX_TOTAL_SIZE_PER_THREAD:
        raise HTTPException(status_code=413, detail="Thread size quota exceeded")
    if user_size + batch_size > settings.MAX_TOTAL_SIZE_PER_USER:
        raise HTTPException(status_code=413, detail="User size quota exceeded")

    user_id = user.id
    thread_id = locked.id
    doc_ids = _store_uploads(session, user_id, thread_id, payloads)

    ingest = ingest_queue.queue.submit(
        user_id,
        [
            partial(_run_ingest, user_id=user_id, thread_id=thread_id, doc_id=doc_id)
            for doc_id in doc_ids
        ],
    )
    if not ingest.started:
        response.status_code = status.HTTP_202_ACCEPTED
        return _load_documents(session, doc_ids)
    if not ingest.wait(FAST_RESPONSE_SECONDS):
        deadline = time.monotonic() + settings.INGEST_WAIT_SECONDS
        return StreamingResponse(
            _stream_until_settled(request, ingest, doc_ids, deadline),
            media_type="application/json",
        )

    rows = _load_documents(session, doc_ids)
    if rows and all(row.status == "failed" for row in rows):
        detail = rows[0].error_message or "no usable text after dropping junk chunks"
        raise HTTPException(status_code=422, detail=detail)
    return rows


def _store_uploads(
    session: Session,
    user_id: UUID,
    thread_id: UUID,
    payloads: list[tuple[str, bytes, str]],
) -> list[UUID]:
    written: list[str] = []
    try:
        docs: list[Document] = []
        for name, data, kind in payloads:
            relative = files_service.new_relative_path(user_id, thread_id, kind)
            files_service.write_bytes(relative, data)
            written.append(relative)
            doc = Document(
                thread_id=thread_id,
                user_id=user_id,
                file_path=relative,
                file_name=name,
                file_size=len(data),
                file_type=KIND_MIME[kind],
                title=name,
                content=None,
                status="processing",
            )
            session.add(doc)
            docs.append(doc)
        session.flush()
        doc_ids = [doc.id for doc in docs]
        session.commit()
    except Exception:
        session.rollback()
        for relative in written:
            files_service.unlink_if_exists(relative)
        raise
    return doc_ids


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

    data = files_service.read_bytes(relative)
    text = extract_service.extract_text(data, extract_service.detect_kind(data))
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
        vectors.extend(embeddings_service.embed_texts(to_embed[start : start + batch], user=user))
    job.raise_if_cancelled()

    with db.SessionLocal() as session:
        doc = session.get(Document, doc_id, with_for_update=True)
        if doc is None or doc.status != "processing":
            return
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
