"""Decompression budget for PDF and Word extraction.

Upload accepts any file under MAX_FILE_SIZE, then extract_text inflates PDF
streams and Word zip entries before the extracted-text cap is applied. These
tests fail while that inflation is unbounded. They pass once extraction refuses
the input without materializing more than the extracted-text budget.

Plain text and RTF are not covered: those parsers do not decompress a payload.
"""

from __future__ import annotations

import io
import re
import resource
import subprocess
import sys
import textwrap
import zlib
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[2] / "api"
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.services.extract import detect_kind, extract_text  # noqa: E402

pytestmark = [pytest.mark.unit]


def _setting_int(name: str) -> int:
    source = (API_ROOT / "app" / "config.py").read_text()
    match = re.search(rf"^\s*{name}: int = ([0-9_]+)", source, re.M)
    if match is None:
        raise AssertionError(f"{name} missing from api/app/config.py")
    return int(match.group(1).replace("_", ""))


_MAX_CONTENT_CHARS = _setting_int("MAX_CONTENT_CHARS")
_MAX_FILE_SIZE = _setting_int("MAX_FILE_SIZE")
# One megabyte past the cap, so a fix that only truncates the returned string
# still has to avoid inflating the extra megabyte.
_EXPANDED = _MAX_CONTENT_CHARS + 1_000_000
# Slack for package XML around the text, not for the expanded body.
_INFLATE_BUDGET = _MAX_CONTENT_CHARS + 64 * 1024
# MuPDF's text device peaks far above the expanded stream. A bounded parse
# stays well under this after a tiny-document warmup.
_PDF_PEAK_BUDGET = 16 * 1024 * 1024
# Declared uncompressed size a declared-size check would still allow.
_UNDERSTATED_ZIP_SIZE = 4096


def _pdf_bytes(content_stream: bytes) -> bytes:
    compressed = zlib.compress(content_stream)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        (
            b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(compressed)
            + compressed
            + b"\nendstream"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _text_stream(char_count: int) -> bytes:
    return b"BT /F1 12 Tf 72 720 Td (" + (b"A" * char_count) + b") Tj ET"


def _literal_stream(text: bytes) -> bytes:
    return b"BT /F1 12 Tf 72 720 Td (" + text + b") Tj ET"


def _operator_stream(size: int) -> bytes:
    chunk = b"1 0 0 1 0 0 cm\n"
    return chunk * (size // len(chunk))


def _docx_bytes(text: str, uncompressed_override: int | None = None) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>"
        + text
        + "</w:t></w:r></w:p></w:body></w:document>"
    ).encode()
    content_types = textwrap.dedent(
        """\
        <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
        <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
        <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
        <Default Extension="xml" ContentType="application/xml"/>
        <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>
        """
    ).encode()
    rels = textwrap.dedent(
        """\
        <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
        <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
        </Relationships>
        """
    ).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document)
    data = buffer.getvalue()
    if uncompressed_override is not None:
        data = _patch_zip_uncompressed_size(data, "word/document.xml", uncompressed_override)
    return data


def _patch_zip_uncompressed_size(data: bytes, name: str, new_size: int) -> bytes:
    patched = bytearray(data)
    encoded = name.encode()
    local = _find_zip_entry(patched, b"PK\x03\x04", 26, 30, encoded)
    central = _find_zip_entry(patched, b"PK\x01\x02", 28, 46, encoded)
    patched[local + 22 : local + 26] = new_size.to_bytes(4, "little")
    patched[central + 24 : central + 28] = new_size.to_bytes(4, "little")
    return bytes(patched)


def _find_zip_entry(
    data: bytearray, signature: bytes, name_len_at: int, name_at: int, name: bytes
) -> int:
    position = 0
    while True:
        found = data.find(signature, position)
        if found < 0:
            raise AssertionError(f"zip entry {name!r} not found")
        name_len = int.from_bytes(data[found + name_len_at : found + name_len_at + 2], "little")
        if bytes(data[found + name_at : found + name_at + name_len]) == name:
            return found
        position = found + 4


class _CountedDecompress:
    def __init__(self, inner: object, produced: dict[str, int]) -> None:
        self._inner = inner
        self._produced = produced

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        output = self._inner.decompress(data, max_length)
        self._produced["n"] += len(output)
        return output

    def flush(self, length: int | None = None) -> bytes:
        output = self._inner.flush() if length is None else self._inner.flush(length)
        self._produced["n"] += len(output)
        return output

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def unconsumed_tail(self) -> bytes:
        return self._inner.unconsumed_tail

    @property
    def unused_data(self) -> bytes:
        return self._inner.unused_data


@contextmanager
def _count_inflated_bytes():
    """Count bytes zlib returns while the real parser inflates the upload."""
    produced = {"n": 0}
    original_decompress = zlib.decompress
    original_decompressobj = zlib.decompressobj

    def counting_decompress(data: bytes, *args, **kwargs) -> bytes:
        output = original_decompress(data, *args, **kwargs)
        produced["n"] += len(output)
        return output

    def counting_decompressobj(*args, **kwargs) -> _CountedDecompress:
        return _CountedDecompress(original_decompressobj(*args, **kwargs), produced)

    zlib.decompress = counting_decompress
    zlib.decompressobj = counting_decompressobj
    try:
        yield produced
    finally:
        zlib.decompress = original_decompress
        zlib.decompressobj = original_decompressobj


def _assert_upload_would_accept(data: bytes, kind: str) -> None:
    assert len(data) <= _MAX_FILE_SIZE
    assert detect_kind(data) == kind


def _extract_or_error(data: bytes, kind: str) -> tuple[int, str]:
    try:
        text = extract_text(data, kind)
    except Exception as exc:
        return -1, type(exc).__name__
    return len(text), ""


def _pdf_child(api_root: str, tiny_path: str, bomb_path: str) -> None:
    sys.path.insert(0, api_root)
    from app.services.extract import extract_text as child_extract

    tiny = Path(tiny_path).read_bytes()
    bomb = Path(bomb_path).read_bytes()
    child_extract(tiny, "pdf")
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    length, error = _extract_or_error(bomb, "pdf")
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports ru_maxrss in kilobytes. The delta is extra peak after warmup.
    print(f"{length}\t{(after - before) * 1024}\t{error}")


def _run_pdf(tiny: bytes, bomb: bytes, tmp_path: Path) -> tuple[int, int, str]:
    tiny_path = tmp_path / "tiny.pdf"
    bomb_path = tmp_path / "bomb.pdf"
    tiny_path.write_bytes(tiny)
    bomb_path.write_bytes(bomb)
    completed = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--pdf-child",
            str(API_ROOT),
            str(tiny_path),
            str(bomb_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    line = ""
    for candidate in reversed(completed.stdout.splitlines()):
        if "\t" in candidate:
            line = candidate
            break
    if completed.returncode != 0 or not line:
        raise AssertionError(
            f"pdf child failed rc={completed.returncode} stdout={completed.stdout!r} "
            f"stderr={completed.stderr[-2000:]!r}"
        )
    length_text, peak_text, error = line.split("\t", 2)
    return int(length_text), int(peak_text), error


def test_small_pdf_and_docx_still_extract() -> None:
    pdf = _pdf_bytes(_literal_stream(b"Hello from ragged"))
    docx = _docx_bytes("Hello from ragged")
    assert "Hello from ragged" in extract_text(pdf, "pdf")
    assert extract_text(docx, "docx") == "Hello from ragged"


def test_pdf_text_stream_is_refused_without_a_memory_spike(tmp_path: Path) -> None:
    bomb = _pdf_bytes(_text_stream(_EXPANDED))
    tiny = _pdf_bytes(_text_stream(len(b"Hello")))
    _assert_upload_would_accept(bomb, "pdf")
    length, peak, error = _run_pdf(tiny, bomb, tmp_path)
    assert peak < _PDF_PEAK_BUDGET, (
        f"PDF text stream of {_EXPANDED} bytes peaked at {peak} bytes "
        f"in the extract worker (returned text length {length})"
    )
    assert error, (
        f"extract_text returned {length} characters for a stream larger than "
        f"MAX_CONTENT_CHARS ({_MAX_CONTENT_CHARS}) instead of failing the document"
    )


def test_pdf_nontext_stream_does_not_fully_inflate(tmp_path: Path) -> None:
    stream = _operator_stream(_EXPANDED)
    bomb = _pdf_bytes(stream)
    tiny = _pdf_bytes(_text_stream(5))
    _assert_upload_would_accept(bomb, "pdf")
    _length, peak, _error = _run_pdf(tiny, bomb, tmp_path)
    assert peak < _PDF_PEAK_BUDGET, (
        f"PDF content stream of {len(stream)} bytes peaked at {peak} bytes "
        f"in the extract worker"
    )
    with _count_inflated_bytes() as produced:
        length, error = _extract_or_error(bomb, "pdf")
    assert produced["n"] <= _INFLATE_BUDGET, (
        f"fallback PDF parser inflated {produced['n']} bytes from a "
        f"{len(bomb)}-byte upload (extract result length {length}, error {error or 'none'})"
    )


def test_docx_is_refused_without_inflating_the_document_xml() -> None:
    bomb = _docx_bytes("A" * _EXPANDED)
    _assert_upload_would_accept(bomb, "docx")
    with _count_inflated_bytes() as produced:
        length, error = _extract_or_error(bomb, "docx")
    assert produced["n"] <= _INFLATE_BUDGET, (
        f"docx parser inflated {produced['n']} bytes from a {len(bomb)}-byte upload "
        f"(extract result length {length}, error {error or 'none'})"
    )
    assert error, (
        f"extract_text returned {length} characters for a document larger than "
        f"MAX_CONTENT_CHARS ({_MAX_CONTENT_CHARS}) instead of failing the document"
    )


def test_docx_understated_zip_size_still_cannot_inflate() -> None:
    bomb = _docx_bytes("A" * _EXPANDED, uncompressed_override=_UNDERSTATED_ZIP_SIZE)
    _assert_upload_would_accept(bomb, "docx")
    with zipfile.ZipFile(io.BytesIO(bomb)) as archive:
        declared = archive.getinfo("word/document.xml").file_size
    assert declared == _UNDERSTATED_ZIP_SIZE
    assert declared < _MAX_CONTENT_CHARS
    with _count_inflated_bytes() as produced:
        length, error = _extract_or_error(bomb, "docx")
    assert produced["n"] <= _INFLATE_BUDGET, (
        f"docx entry declared {declared} uncompressed bytes but inflation produced "
        f"{produced['n']} (extract result length {length}, error {error or 'none'})"
    )


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--pdf-child":
        _pdf_child(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        raise SystemExit("pdf child entrypoint only")
