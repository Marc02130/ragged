"""Bounds on how much file data the API buffers for uploads.

Request bodies are read before any dependency runs, so the limits here apply
from the first body byte: a process admits only a few upload bodies at once,
and every multipart part is cut off at MAX_FILE_SIZE as it streams in.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import anyio
import python_multipart as multipart
from fastapi import HTTPException, status
from fastapi.params import File
from fastapi.routing import APIRoute
from python_multipart.multipart import parse_options_header
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

SLOT_POLL_SECONDS = 0.05


class _UploadSlots:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_use = 0

    def try_acquire(self, limit: int) -> bool:
        with self._lock:
            if self._in_use >= limit:
                return False
            self._in_use += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._in_use -= 1


_slots = _UploadSlots()


def _busy() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Too many uploads in progress. Try again shortly.",
        headers={"Retry-After": "5"},
    )


def _file_too_large() -> HTTPException:
    return HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="File too large")


async def _acquire_slot() -> None:
    deadline = time.monotonic() + settings.UPLOAD_SLOT_WAIT_SECONDS
    while not _slots.try_acquire(settings.MAX_CONCURRENT_UPLOADS):
        if time.monotonic() >= deadline:
            raise _busy()
        await anyio.sleep(SLOT_POLL_SECONDS)


class _PartSizeLimit:
    """Parses the multipart stream alongside the app's parser and counts each part's bytes."""

    def __init__(self, content_type: str, limit: int) -> None:
        self._limit = limit
        self._part_bytes = 0
        self._too_large = False
        _, params = parse_options_header(content_type)
        boundary = params.get(b"boundary")
        self._parser = (
            multipart.MultipartParser(
                boundary,
                {"on_part_begin": self._on_part_begin, "on_part_data": self._on_part_data},
            )
            if boundary
            else None
        )

    def _on_part_begin(self) -> None:
        self._part_bytes = 0

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        self._part_bytes += end - start
        if self._part_bytes > self._limit:
            self._too_large = True

    def feed(self, chunk: bytes) -> None:
        if self._parser is None or not chunk:
            return
        try:
            self._parser.write(chunk)
        except multipart.exceptions.FormParserError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="There was an error parsing the body",
            ) from None
        if self._too_large:
            raise _file_too_large()


def _content_type(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-type":
            return value.decode("latin-1")
    return ""


async def _with_upload_limits(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
        await app(scope, receive, send)
        return
    await _acquire_slot()
    held = True

    def release() -> None:
        nonlocal held
        if held:
            held = False
            _slots.release()

    # A rejected Content-Type (for example a boundary longer than the parser
    # allows) must not keep the slot. Otherwise a few bad requests fill the cap
    # until the process restarts.
    try:
        limit = _PartSizeLimit(_content_type(scope), settings.MAX_FILE_SIZE)

        async def limited_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                limit.feed(message.get("body", b""))
            return message

        # The handler has returned, and dropped the file data, once the response starts.
        async def releasing_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                release()
            await send(message)

        await app(scope, limited_receive, releasing_send)
    except multipart.exceptions.FormParserError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="There was an error parsing the body",
        ) from None
    finally:
        release()


def _accepts_files(route: APIRoute) -> bool:
    return any(isinstance(param.field_info, File) for param in route.dependant.body_params)


class UploadLimitedRoute(APIRoute):
    """Applies the upload limits to every route on the router that takes a file."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._limits_uploads = _accepts_files(self)

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._limits_uploads:
            await _with_upload_limits(super().handle, scope, receive, send)
        else:
            await super().handle(scope, receive, send)
