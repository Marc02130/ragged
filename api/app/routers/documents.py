from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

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
from app.services.extract import KIND_MIME, UnsupportedFileType

router = APIRouter(tags=["documents"])

STALE_PROCESSING = timedelta(seconds=600)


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
    # Failed rows are outside every quota, so their bytes must not stay on disk.
    _discard_file(doc.file_path)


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


def _counted_usage(session: Session, *where) -> tuple[int, int]:
    count, size = session.execute(
        select(func.count(), func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.status.in_(("processing", "ready")), *where
        )
    ).one()
    return int(count), int(size)


def _reserve_batch(
    session: Session,
    user: User,
    thread: Thread,
    payloads: list[tuple[str, bytes, str]],
) -> list[tuple[Document, bytes, str]]:
    """Record the whole batch as `processing` rows before any file is written.

    The user row is locked before the thread row so every upload by one user
    serializes in the same order, across threads. Both locks are held until the
    single commit that records the reservation, so a concurrent upload sees
    these rows in its totals.
    """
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

    thread_count, thread_size = _counted_usage(session, Document.thread_id == locked_thread.id)
    _, user_size = _counted_usage(session, Document.user_id == locked_user.id)
    batch_size = sum(len(data) for _, data, _ in payloads)
    quota_error: str | None = None
    if thread_count + len(payloads) > settings.MAX_FILES_PER_THREAD:
        quota_error = "Thread file count quota exceeded"
    elif thread_size + batch_size > settings.MAX_TOTAL_SIZE_PER_THREAD:
        quota_error = "Thread size quota exceeded"
    elif user_size + batch_size > settings.MAX_TOTAL_SIZE_PER_USER:
        quota_error = "User size quota exceeded"
    if quota_error is not None:
        session.rollback()
        raise HTTPException(status_code=413, detail=quota_error)

    reserved: list[tuple[Document, bytes, str]] = []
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
        reserved.append((doc, data, kind))
    session.commit()
    return reserved


@router.post(
    "/threads/{thread_id}/documents",
    response_model=list[DocumentOut],
    status_code=status.HTTP_201_CREATED,
)
def upload_documents(
    request: Request,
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

    reserved = _reserve_batch(session, user, thread, payloads)

    created = [doc for doc, _, _ in reserved]
    try:
        for doc, data, kind in reserved:
            files_service.write_bytes(doc.file_path, data)
            try:
                _ingest_one(session, doc, data, kind, user)
            except Exception as exc:  # noqa: BLE001 — per-file failure
                session.rollback()
                doc = session.get(Document, doc.id)
                if doc is not None:
                    _fail_document(session, doc, str(exc))
                    session.commit()
        _refresh_document_count(session, thread)
        session.commit()
    finally:
        for doc in created:
            row = session.get(Document, doc.id)
            if row is not None and row.status == "processing":
                _fail_document(session, row, "ingest interrupted")
        session.commit()

    rows = [session.get(Document, doc.id) for doc in created]
    rows = [row for row in rows if row is not None]
    if rows and all(row.status == "failed" for row in rows):
        detail = rows[0].error_message or "no usable text after dropping junk chunks"
        raise HTTPException(status_code=422, detail=detail)
    return rows


def _ingest_one(
    session: Session, doc: Document, data: bytes, kind: str, user: User
) -> None:
    text = extract_service.extract_text(data, kind)
    if not text.strip():
        _fail_document(session, doc, "empty extract")
        session.commit()
        return
    if len(text) > settings.MAX_CONTENT_CHARS:
        _fail_document(session, doc, "extracted text too large")
        session.commit()
        return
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
        _fail_document(session, doc, "no usable text after dropping junk chunks")
        session.commit()
        return
    if len(pieces) > settings.MAX_CHUNKS_PER_DOCUMENT:
        _fail_document(session, doc, "too many chunks")
        session.commit()
        return
    to_embed = [
        f"[{heading}] {piece}" if heading else piece for piece, heading in labeled
    ]
    vectors = embeddings_service.embed_texts(to_embed, user=user, session=session)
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
    # A stale sweep may have failed this row and released its quota meanwhile;
    # it must not come back as `ready` without a new reservation.
    session.refresh(doc, with_for_update=True)
    if doc.status != "processing":
        relative = doc.file_path
        session.rollback()
        _discard_file(relative)
        return
    doc.content = text
    doc.status = "ready"
    doc.chunk_count = len(pieces)
    doc.embedding_model = settings.EMBEDDING_MODEL
    doc.error_message = None
    doc.updated_at = _now()
    session.commit()
