from __future__ import annotations

import codecs
import io
import json
import os
import re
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

_RTF_TOKEN = re.compile(
    r"\\([a-z]{1,32})(-?\d{1,10})?[ ]?|\\'([0-9a-f]{2})|\\([^a-z])|([{}])|[\r\n]+"
    r"|([^\\{}\r\n]+|.)",
    re.IGNORECASE,
)
_RTF_HYPERLINK = re.compile(r'\s*HYPERLINK\s+"([^"]*)"', re.IGNORECASE)
_RTF_FIELD_INST_MAX = 4096

_WORKER_MEMORY_BYTES = 512 * 1024 * 1024
_WORKER_CPU_SECONDS = 30
_WORKER_TIMEOUT_SECONDS = 60
_WORKER_SLOTS = threading.BoundedSemaphore(2)
_WORKER_LABELS = {"pdf": "PDF", "rtf": "RTF"}
_API_ROOT = Path(__file__).resolve().parents[2]
_WORKER_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from app.services.extract import _extract_worker; "
    "_extract_worker(sys.argv[2], int(sys.argv[3]))"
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
    if kind in _WORKER_LABELS:
        return _extract_in_worker(data, kind, max_chars)
    if kind == "docx":
        return _extract_docx(data, max_chars)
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
# PDF and RTF: parsed in a resource-limited child so no parser can exhaust the API worker


def _extract_in_worker(data: bytes, kind: str, max_chars: int) -> str:
    label = _WORKER_LABELS[kind]
    if not _WORKER_SLOTS.acquire(timeout=_WORKER_TIMEOUT_SECONDS):
        raise ValueError(f"{label} parser is busy; try again later")
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _WORKER_BOOTSTRAP, str(_API_ROOT), kind, str(max_chars)],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_WORKER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DocumentTooLarge(f"{label} took too long to parse") from None
    finally:
        _WORKER_SLOTS.release()
    return _worker_result(completed, label)


def _worker_result(completed: subprocess.CompletedProcess[bytes], label: str) -> str:
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        result = None
    if completed.returncode != 0 or not isinstance(result, dict):
        raise DocumentTooLarge(f"{label} exceeds the parser's memory or time limit")
    if isinstance(result.get("text"), str):
        return result["text"]
    error_type = DocumentTooLarge if result.get("limit") else ValueError
    raise error_type(str(result.get("error") or f"could not read {label}"))


def _extract_worker(kind: str, max_chars: int) -> None:
    _limit_worker_resources()
    data = sys.stdin.buffer.read()
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    # Anything MuPDF or pypdf prints must not corrupt the JSON result.
    os.dup2(2, 1)
    extract = _extract_pdf_bounded if kind == "pdf" else _extract_rtf_bounded
    try:
        result: dict = {"text": extract(data, max_chars)}
    except (DocumentTooLarge, MemoryError) as exc:
        result = {"error": str(exc) or "document exceeds the parser's memory limit", "limit": True}
    except Exception as exc:  # noqa: BLE001 — reported as a per-file failure
        result = {"error": str(exc) or type(exc).__name__}
    json.dump(result, out)
    out.flush()


def _limit_worker_resources() -> None:
    import resource

    limits = (
        (resource.RLIMIT_AS, _WORKER_MEMORY_BYTES),
        (resource.RLIMIT_CPU, _WORKER_CPU_SECONDS),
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
# RTF: striprtf's state machine in one token pass. Its rtf_to_text runs hyperlink
# and font-table regexes over the whole file that backtrack without bound.


def _extract_rtf_bounded(data: bytes, max_chars: int) -> str:
    reader = _RtfTextReader(max_chars)
    reader.feed(data.decode("latin-1"))
    return reader.text()


class _RtfField:
    __slots__ = ("depth", "inst_depth", "inst", "inst_length", "url")

    def __init__(self, depth: int) -> None:
        self.depth = depth
        self.inst_depth: int | None = None
        self.inst: list[str] = []
        self.inst_length = 0
        self.url: str | None = None

    def capture(self, text: str) -> None:
        room = _RTF_FIELD_INST_MAX - self.inst_length
        if room > 0:
            self.inst.append(text[:room])
            self.inst_length += min(room, len(text))

    def finish_instruction(self) -> None:
        match = _RTF_HYPERLINK.match("".join(self.inst))
        self.url = match.group(1) if match else None
        self.inst_depth = None
        self.inst = []


class _RtfTextReader:
    def __init__(self, max_chars: int) -> None:
        from striprtf.striprtf import charset_map, destinations, specialchars

        self._charset_map = charset_map
        self._destinations = destinations
        self._specialchars = specialchars
        self._max_chars = max_chars
        self._out: list[str] = []
        self._length = 0
        self._encoding = "cp1252"
        self._font_encodings: dict[str | None, str] = {}
        self._table_font: str | None = None
        self._default_font: str | None = None
        self._current_font: str | None = None
        self._ignorable = False
        self._in_fonttbl = False
        self._ucskip = 1
        self._curskip = 0
        self._hexes: list[str] = []
        self._stack: list[tuple] = []
        self._fields: list[_RtfField] = []
        self._depth = 0
        self._in_document = False

    def feed(self, text: str) -> None:
        pos, end = 0, len(text)
        while pos < end:
            match = _RTF_TOKEN.match(text, pos)
            pos = match.end()
            word, arg, hex_byte, symbol, brace, chars = match.groups()
            if self._hexes and not hex_byte:
                self._flush_hexes()
            if brace:
                if not self._brace(brace):
                    break
            elif symbol:
                self._symbol(symbol)
            elif word == "bin" and arg and int(arg) > 0:
                self._curskip = 0
                pos += int(arg)
            elif word:
                self._control(word, arg)
            elif hex_byte:
                self._hex(hex_byte)
            elif chars:
                self._chars(chars)
        self._flush_hexes()

    def text(self) -> str:
        return "".join(self._out)

    def _emit(self, text: str) -> None:
        self._length += len(text)
        if self._length > self._max_chars:
            raise DocumentTooLarge("extracted text too large")
        self._out.append(text)

    def _brace(self, brace: str) -> bool:
        self._curskip = 0
        if brace == "{":
            self._depth += 1
            self._in_document = True
            self._stack.append((self._ucskip, self._ignorable, self._in_fonttbl, self._current_font))
            return True
        self._depth -= 1
        if self._stack:
            self._ucskip, self._ignorable, self._in_fonttbl, self._current_font = self._stack.pop()
        else:
            self._ucskip = 0
            self._ignorable = True
        self._close_fields()
        # Text after the outer document group is discarded, as Word and striprtf do.
        return not (self._in_document and self._depth <= 0)

    def _close_fields(self) -> None:
        while self._fields:
            field = self._fields[-1]
            if field.inst_depth is not None and self._depth < field.inst_depth:
                field.finish_instruction()
            if self._depth >= field.depth:
                return
            self._fields.pop()
            if field.url is not None and not self._ignorable:
                self._emit(f'("{field.url}")')

    def _capturing(self) -> _RtfField | None:
        if self._fields and self._fields[-1].inst_depth is not None:
            return self._fields[-1]
        return None

    def _symbol(self, symbol: str) -> None:
        self._curskip = 0
        if symbol in self._specialchars:
            if not self._ignorable:
                self._emit(self._specialchars[symbol])
        elif symbol == "*":
            self._ignorable = True

    def _control(self, word: str, arg: str | None) -> None:
        self._curskip = 0
        self._track_structure(word, arg)
        if word in self._destinations:
            self._ignorable = True
        elif word == "ansicpg":
            self._encoding = self._codec(f"cp{arg}") or "utf8"
        if self._ignorable:
            return
        if word in self._specialchars:
            self._emit(self._specialchars[word])
        elif word == "uc" and arg is not None:
            self._ucskip = max(int(arg), 0)
        elif word == "u":
            self._unicode(arg)
        elif word == "f":
            self._current_font = arg
        elif word == "deff":
            self._default_font = arg

    def _track_structure(self, word: str, arg: str | None) -> None:
        if word == "field":
            self._fields.append(_RtfField(self._depth))
        elif word == "fldinst" and self._fields and self._fields[-1].inst_depth is None:
            self._fields[-1].inst_depth = self._depth
        elif word == "fonttbl":
            self._in_fonttbl = True
        elif self._in_fonttbl and word == "f":
            self._table_font = arg
        elif self._in_fonttbl and word == "fcharset" and arg is not None and self._table_font:
            encoding = self._codec(self._charset_map.get(int(arg), ""))
            if encoding:
                self._font_encodings[self._table_font] = encoding

    def _unicode(self, arg: str | None) -> None:
        if arg is not None:
            code = int(arg)
            if code < 0:
                code += 0x10000
            self._emit(chr(code))
        self._curskip = self._ucskip

    def _hex(self, hex_byte: str) -> None:
        if self._curskip > 0:
            self._curskip -= 1
        elif not self._ignorable:
            self._hexes.append(hex_byte)

    def _chars(self, chars: str) -> None:
        field = self._capturing()
        if field is not None:
            field.capture(chars)
        skip = min(self._curskip, len(chars))
        self._curskip -= skip
        if not self._ignorable and skip < len(chars):
            self._emit(chars[skip:])

    def _flush_hexes(self) -> None:
        if not self._hexes:
            return
        encoding = self._font_encodings.get(self._current_font, self._encoding)
        raw = bytes.fromhex("".join(self._hexes))
        self._hexes = []
        self._emit(raw.decode(encoding))

    @staticmethod
    def _codec(name: str) -> str | None:
        try:
            codecs.lookup(name)
        except LookupError:
            return None
        return name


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
