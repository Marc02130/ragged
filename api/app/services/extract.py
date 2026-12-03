from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from collections.abc import Iterable
from pathlib import Path
from xml.parsers import expat

KIND_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "rtf": "application/rtf",
    "txt": "text/plain",
}

# Same value as settings.MAX_CONTENT_CHARS; the upload router passes the configured cap.
DEFAULT_MAX_CHARS = 1_000_000

_ZIP_READ_CHUNK = 16 * 1024
_DOCX_MAX_XML_BYTES = 32 * 1024 * 1024
# libxml2's default nesting limit, which python-docx inherited.
_DOCX_MAX_DEPTH = 256

_PDF_MAX_PAGES = 2000
# A stream may decode past the text cap only when its compression ratio is plausible.
_PDF_MAX_STREAM_RATIO = 100
_PDF_MAX_DECODED_BYTES = 64 * 1024 * 1024
_PDF_SKIP_CHUNK = 1024 * 1024
_PDF_WORKER_MEMORY_BYTES = 512 * 1024 * 1024
_PDF_WORKER_CPU_SECONDS = 30
_PDF_WORKER_TIMEOUT_SECONDS = 60
_PDF_WORKER_SLOTS = threading.BoundedSemaphore(2)
_API_ROOT = Path(__file__).resolve().parents[2]
_PDF_WORKER_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from app.services.extract import _pdf_worker; _pdf_worker(int(sys.argv[2]))"
)


class UnsupportedFileType(ValueError):
    pass


class DocumentTooLarge(ValueError):
    pass


def detect_kind(data: bytes) -> str:
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"{\\rtf"):
        return "rtf"
    if data.startswith(b"PK\x03\x04") and _zip_has_word_document(data):
        return "docx"
    if _looks_like_text(data):
        return "txt"
    raise UnsupportedFileType("Unsupported file type")


def extract_text(data: bytes, kind: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Extract text, raising DocumentTooLarge once it would exceed max_chars."""
    if kind == "pdf":
        return _extract_pdf(data, max_chars)
    if kind == "docx":
        return _extract_docx(data, max_chars)
    if kind == "rtf":
        from striprtf.striprtf import rtf_to_text

        return _within_cap(rtf_to_text(data.decode("latin-1", errors="replace")), max_chars)
    if kind == "txt":
        return _within_cap(_decode_text(data), max_chars)
    raise UnsupportedFileType("Unsupported file type")


def _within_cap(text: str, max_chars: int) -> str:
    if len(text) > max_chars:
        raise DocumentTooLarge("extracted text too large")
    return text


def _zip_has_word_document(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return "word/document.xml" in zf.namelist()
    except zipfile.BadZipFile:
        return False


def _looks_like_text(data: bytes) -> bool:
    if not data:
        return False
    if data.count(b"\x00") / len(data) > 0.01:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        try:
            data.decode("cp1252")
            return True
        except UnicodeDecodeError:
            return False


def _decode_text(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def _join_capped(parts: Iterable[str], max_chars: int) -> str:
    collected: list[str] = []
    length = -1
    for part in parts:
        length += len(part) + 1
        if length > max_chars:
            raise DocumentTooLarge("extracted text too large")
        collected.append(part)
    return "\n".join(collected).strip()


# ---------------------------------------------------------------------------
# PDF: parsed in a resource-limited child so MuPDF cannot exhaust the API worker


def _extract_pdf(data: bytes, max_chars: int) -> str:
    if not _PDF_WORKER_SLOTS.acquire(timeout=_PDF_WORKER_TIMEOUT_SECONDS):
        raise ValueError("PDF parser is busy; try again later")
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _PDF_WORKER_BOOTSTRAP, str(_API_ROOT), str(max_chars)],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_PDF_WORKER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DocumentTooLarge("PDF took too long to parse") from None
    finally:
        _PDF_WORKER_SLOTS.release()
    return _pdf_worker_result(completed)


def _pdf_worker_result(completed: subprocess.CompletedProcess[bytes]) -> str:
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        result = None
    if completed.returncode != 0 or not isinstance(result, dict):
        raise DocumentTooLarge("PDF exceeds the parser's memory or time limit")
    if isinstance(result.get("text"), str):
        return result["text"]
    error_type = DocumentTooLarge if result.get("limit") else ValueError
    raise error_type(str(result.get("error") or "could not read PDF"))


def _pdf_worker(max_chars: int) -> None:
    _limit_worker_resources()
    data = sys.stdin.buffer.read()
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    # Anything MuPDF or pypdf prints must not corrupt the JSON result.
    os.dup2(2, 1)
    try:
        result: dict = {"text": _extract_pdf_bounded(data, max_chars)}
    except (DocumentTooLarge, MemoryError) as exc:
        result = {"error": str(exc) or "PDF exceeds the parser's memory limit", "limit": True}
    except Exception as exc:  # noqa: BLE001 — reported as a per-file failure
        result = {"error": str(exc) or type(exc).__name__}
    json.dump(result, out)
    out.flush()


def _limit_worker_resources() -> None:
    import resource

    limits = (
        (resource.RLIMIT_AS, _PDF_WORKER_MEMORY_BYTES),
        (resource.RLIMIT_CPU, _PDF_WORKER_CPU_SECONDS),
        (resource.RLIMIT_CORE, 0),
    )
    for which, value in limits:
        try:
            resource.setrlimit(which, (value, value))
        except (ValueError, OSError):
            pass


def _extract_pdf_bounded(data: bytes, max_chars: int) -> str:
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise ValueError("PDF is password protected")
        if doc.page_count > _PDF_MAX_PAGES:
            raise DocumentTooLarge("PDF has too many pages")
        _check_pdf_streams(doc, max_chars)
        try:
            text = _join_capped((page.get_text("text") or "" for page in doc), max_chars)
        except DocumentTooLarge:
            raise
        except Exception:  # noqa: BLE001 — fall back to pypdf below
            text = ""
    finally:
        doc.close()
    if text:
        return text
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return _join_capped((page.extract_text() or "" for page in reader.pages), max_chars)


def _check_pdf_streams(doc, max_chars: int) -> None:
    """Refuse the PDF before any stream decodes past its budget.

    Image XObjects are skipped because text extraction never decodes them; a page
    content stream is checked even when its dictionary claims to be an image.
    """
    import pymupdf

    pdf = pymupdf.mupdf.pdf_document_from_fz_document(doc.this)
    content_xrefs = {xref for page in doc for xref in page.get_contents()}
    remaining = _PDF_MAX_DECODED_BYTES
    for xref in range(1, doc.xref_length()):
        if not _is_checked_stream(doc, xref, content_xrefs):
            continue
        allowed = max(max_chars, len(doc.xref_stream_raw(xref)) * _PDF_MAX_STREAM_RATIO)
        decoded = _decoded_length(pdf, xref, min(allowed, remaining) + 1)
        if decoded > allowed:
            raise DocumentTooLarge("PDF stream expands past the decompression limit")
        remaining -= decoded
        if remaining < 0:
            raise DocumentTooLarge("PDF expands past the decompression limit")


def _is_checked_stream(doc, xref: int, content_xrefs: set[int]) -> bool:
    try:
        if not doc.xref_is_stream(xref):
            return False
        if xref in content_xrefs:
            return True
        return doc.xref_get_key(xref, "Subtype") != ("name", "/Image")
    except Exception:  # noqa: BLE001 — an object MuPDF cannot load is never decoded
        return False


def _decoded_length(pdf, xref: int, limit: int) -> int:
    """Decode through MuPDF's own filter chain, discarding output, up to limit bytes."""
    import pymupdf

    mupdf = pymupdf.mupdf
    decoded = 0
    try:
        stream = mupdf.pdf_open_stream_number(pdf, xref)
        while decoded < limit:
            step = mupdf.fz_skip(stream, min(_PDF_SKIP_CHUNK, limit - decoded))
            if step <= 0:
                break
            decoded += step
    except mupdf.FzErrorBase:
        # MuPDF stops decoding a damaged stream at the same point during extraction.
        pass
    return decoded


# ---------------------------------------------------------------------------
# DOCX: stream word/document.xml through expat with byte and text caps

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main "
_W_DOCUMENT = _W_NS + "document"
_W_BODY = _W_NS + "body"
_W_P = _W_NS + "p"
_W_R = _W_NS + "r"
_W_HYPERLINK = _W_NS + "hyperlink"
_W_T = _W_NS + "t"
_W_BR = _W_NS + "br"
_W_TYPE = _W_NS + "type"
_RUN_CHARS = {
    _W_NS + "tab": "\t",
    _W_NS + "ptab": "\t",
    _W_NS + "cr": "\n",
    _W_NS + "noBreakHyphen": "-",
}
# Parent role -> child element name -> child role; mirrors python-docx's
# document.paragraphs / Paragraph.text (body-level w:p, runs directly or in w:hyperlink).
_ROLE_CHILDREN: dict[str | None, dict[str, str]] = {
    "root": {_W_DOCUMENT: "document"},
    "document": {_W_BODY: "body"},
    "body": {_W_P: "p"},
    "p": {_W_R: "r", _W_HYPERLINK: "hyperlink"},
    "hyperlink": {_W_R: "r"},
    "r": {_W_T: "t"},
}


def _extract_docx(data: bytes, max_chars: int) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError("unsupported docx compression")
            if info.file_size > _DOCX_MAX_XML_BYTES:
                raise DocumentTooLarge("docx document XML too large")
            reader = _DocxTextReader(max_chars)
            with archive.open(info) as member:
                reader.feed_stream(member)
    except (KeyError, RuntimeError, zipfile.BadZipFile, expat.ExpatError) as exc:
        raise ValueError(f"could not read docx: {exc}") from None
    return reader.text()


class _DocxTextReader:
    def __init__(self, max_chars: int) -> None:
        self._max_chars = max_chars
        self._length = -1
        self._roles: list[str | None] = []
        self._paragraphs: list[str] = []
        self._current: list[str] = []
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._characters
        parser.StartDoctypeDeclHandler = self._reject_doctype
        self._parser = parser

    def feed_stream(self, member) -> None:
        consumed = 0
        while chunk := member.read(_ZIP_READ_CHUNK):
            consumed += len(chunk)
            if consumed > _DOCX_MAX_XML_BYTES:
                raise DocumentTooLarge("docx document XML too large")
            self._parser.Parse(chunk, False)
        self._parser.Parse(b"", True)

    def text(self) -> str:
        return "\n".join(self._paragraphs).strip()

    def _start(self, name: str, attrs: dict[str, str]) -> None:
        if len(self._roles) >= _DOCX_MAX_DEPTH:
            raise DocumentTooLarge("docx document XML nested too deeply")
        parent = self._roles[-1] if self._roles else "root"
        role = _ROLE_CHILDREN.get(parent, {}).get(name)
        self._roles.append(role)
        if role == "p":
            self._current = []
            self._count(1)
        elif parent == "r" and name in _RUN_CHARS:
            self._append(_RUN_CHARS[name])
        elif parent == "r" and name == _W_BR and attrs.get(_W_TYPE, "textWrapping") == "textWrapping":
            self._append("\n")

    def _end(self, name: str) -> None:
        if self._roles.pop() == "p":
            self._paragraphs.append("".join(self._current))

    def _characters(self, data: str) -> None:
        if self._roles and self._roles[-1] == "t":
            self._append(data)

    def _append(self, data: str) -> None:
        self._count(len(data))
        self._current.append(data)

    def _count(self, size: int) -> None:
        self._length += size
        if self._length > self._max_chars:
            raise DocumentTooLarge("extracted text too large")

    @staticmethod
    def _reject_doctype(*_args) -> None:
        raise ValueError("docx document XML must not declare a DTD")
