"""Scanned-PDF OCR fallback (2026-07-20).

Before: a scanned/image-only PDF yielded nothing from pypdf AND pdfminer
→ UNREADABLE marker → honest ask → the customer had to retype the whole
document (live incident 2026-07-19 23:04Z, SCORM requirements scan).

Now: v2/pdf_ocr.py rasterizes the first pages with pypdfium2 and
transcribes them via the vision ladder (Gemini Flash / Sonnet, order
picked by the `vision_model` flag). Kill switch = ops flag `pdf_ocr`.
"""
import io


def _make_blank_pdf() -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_pdfium_dependency_available():
    import PIL  # noqa: F401
    import pypdfium2  # noqa: F401


def test_rasterize_blank_pdf_yields_jpeg_pages():
    from v2.pdf_ocr import _rasterize
    images = _rasterize(_make_blank_pdf())
    assert len(images) == 1
    assert images[0][:3] == b"\xff\xd8\xff"  # JPEG magic


def test_rasterize_garbage_returns_empty_never_raises():
    from v2.pdf_ocr import _rasterize
    assert _rasterize(b"not a pdf at all") == []


def test_flag_off_skips_ocr_entirely(monkeypatch):
    import v2.pdf_ocr as po
    monkeypatch.setattr(po, "_enabled", lambda: False)
    monkeypatch.setattr(
        po, "_rasterize",
        lambda _b: (_ for _ in ()).throw(AssertionError("must not rasterize")))
    assert po.extract_text_via_ocr(b"%PDF-fake") == ""


def test_empty_bytes_short_circuit():
    from v2.pdf_ocr import extract_text_via_ocr
    assert extract_text_via_ocr(b"") == ""


def test_transcriber_order_follows_vision_flag(monkeypatch):
    import v2.pdf_ocr as po
    calls = []
    monkeypatch.setattr(po, "_enabled", lambda: True)
    monkeypatch.setattr(po, "_rasterize", lambda _b: [b"\xff\xd8\xffjpeg"])
    monkeypatch.setattr(po, "_vision_primary", lambda: "sonnet")
    monkeypatch.setattr(
        po, "_transcribe_sonnet",
        lambda imgs, t: calls.append("sonnet") or "transcribed text")
    monkeypatch.setattr(
        po, "_transcribe_gemini",
        lambda imgs, t: calls.append("gemini") or None)
    assert po.extract_text_via_ocr(b"%PDF-fake") == "transcribed text"
    assert calls == ["sonnet"]  # primary succeeded → no fallback call


def test_fallback_engine_runs_when_primary_empty(monkeypatch):
    import v2.pdf_ocr as po
    monkeypatch.setattr(po, "_enabled", lambda: True)
    monkeypatch.setattr(po, "_rasterize", lambda _b: [b"\xff\xd8\xffjpeg"])
    monkeypatch.setattr(po, "_vision_primary", lambda: "gemini")
    monkeypatch.setattr(po, "_transcribe_gemini", lambda imgs, t: None)
    monkeypatch.setattr(po, "_transcribe_sonnet", lambda imgs, t: "from sonnet")
    assert po.extract_text_via_ocr(b"%PDF-fake") == "from sonnet"


def test_output_capped(monkeypatch):
    import v2.pdf_ocr as po
    monkeypatch.setattr(po, "_enabled", lambda: True)
    monkeypatch.setattr(po, "_rasterize", lambda _b: [b"\xff\xd8\xffjpeg"])
    monkeypatch.setattr(po, "_vision_primary", lambda: "gemini")
    monkeypatch.setattr(
        po, "_transcribe_gemini", lambda imgs, t: "x" * 100_000)
    assert len(po.extract_text_via_ocr(b"%PDF-fake")) == po.MAX_OUTPUT_CHARS


def test_handler_wiring_pinned():
    # 2026-10-29: PDF extraction lives in the shared pipeline (v2/attachments)
    # used by every channel; the Slack handler only fetches bytes.
    import inspect

    from v2 import attachments
    src = inspect.getsource(attachments)
    assert "extract_text_via_ocr" in src              # OCR third engine wired
    assert 'engine="ocr"' in src                      # failure log labeled
    assert "UNREADABLE-ATTACHMENT {a.kind}" in src    # honest marker survives
    assert "read by OCR" in src                       # OCR provenance note
