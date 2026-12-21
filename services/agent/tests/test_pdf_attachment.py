"""Slack PDF attachments: text layer extracted into the task (2026-07-19).

Before: application/pdf either fell into the `fsize < 100_000` catch-all
(binary pulled through `.text` as mojibake) or became a bare filename
note — the customer's requirement doc never reached spec-gen.
"""
import io


def _make_pdf_bytes(text: str) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_pypdf_dependency_available():
    from pypdf import PdfReader, PdfWriter  # noqa: F401


def test_blank_pdf_extracts_empty_and_falls_to_note():
    # A text-less (scanned-style) PDF yields no text → the handler's
    # fallback note path. Pin the extraction contract pypdf gives us.
    from pypdf import PdfReader
    data = _make_pdf_bytes("")
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join((pg.extract_text() or "") for pg in reader.pages).strip()
    assert text == ""


