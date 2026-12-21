"""
pdf_ocr.py — OCR fallback for scanned/image-only PDF attachments.

pypdf and pdfminer can only read PDFs that carry a text layer. Scanned
documents yield ~nothing from both engines (live incident 2026-07-19
23:04Z: a SCORM requirements doc arrived as a scan, both engines came
up empty and the customer had to retype the whole document by hand).

This module closes that gap: rasterize the first pages with pypdfium2
and transcribe them with the same vision ladder v2/reasoning/vision.py
uses — Gemini Flash primary / Sonnet on Bedrock fallback, with the
`vision_model` ops flag picking which runs first. Transcription prompt
(verbatim text, reading order), NOT the screenshot-describe prompt.

Kill switch: runtime ops flag `pdf_ocr` — set "off" to disable live
(no redeploy). Default ON: a scanned requirement doc is exactly the
content the customer most wants read, and the page cap bounds cost.

Never raises — every failure path returns "" so the caller falls back
to its honest UNREADABLE-ATTACHMENT marker.
"""
from __future__ import annotations

import base64
import io

from observability.logging import get_logger

log = get_logger("pdf_ocr")

# Rasterization / transcription bounds. A requirements doc is nearly
# always front-loaded; 12 pages at ~144 DPI JPEG is plenty of signal
# while keeping the vision call bounded (~1-2MB of images).
MAX_PAGES = 12
RENDER_SCALE = 2.0          # 72 DPI * 2 = ~144 DPI
JPEG_QUALITY = 80
MAX_DIMENSION_PX = 2000     # long-side cap per page image
MAX_OUTPUT_CHARS = 25_000   # same cap as the text-layer extraction path


def extract_text_via_ocr(pdf_bytes: bytes, user_text: str = "") -> str:
    """Transcribe a scanned PDF via vision models. Returns "" when OCR is
    disabled, the PDF can't be rasterized, or no model produced text."""
    if not pdf_bytes or not _enabled():
        return ""

    images = _rasterize(pdf_bytes)
    if not images:
        return ""

    order = ((_transcribe_sonnet, _transcribe_gemini)
             if _vision_primary() == "sonnet"
             else (_transcribe_gemini, _transcribe_sonnet))
    for _transcriber in order:
        text = _transcriber(images, user_text)
        if text and text.strip():
            result = text.strip()[:MAX_OUTPUT_CHARS]
            log.info("pdf_ocr.transcribed", pages=len(images),
                     chars=len(result), engine=_transcriber.__name__)
            return result

    log.warning("pdf_ocr.no_text", pages=len(images))
    return ""


def _enabled() -> bool:
    """Runtime kill switch — ops flag `pdf_ocr`, default on. Never raises."""
    try:
        from flags import get as _flag_get
        v = str(_flag_get("pdf_ocr", default="on") or "on").strip().lower()
        return v not in ("off", "false", "0", "no")
    except Exception as exc:
        log.warning("pdf_ocr.flag_read_failed", error=str(exc)[:120])
        return True


def _vision_primary() -> str:
    """Reuse vision.py's primary-model choice so ops steers both features
    with the one `vision_model` flag. Never raises."""
    try:
        from v2.reasoning.vision import _vision_primary as _vp
        return _vp()
    except Exception as exc:
        log.warning("pdf_ocr.vision_flag_failed", error=str(exc)[:120])
        return "gemini"


def _rasterize(pdf_bytes: bytes) -> list[bytes]:
    """Render the first MAX_PAGES pages to JPEG bytes. Returns [] on any
    failure (corrupt PDF, missing native lib) — never raises."""
    try:
        import pypdfium2 as pdfium
    except Exception as exc:
        log.warning("pdf_ocr.pdfium_unavailable", error=str(exc)[:120])
        return []

    images: list[bytes] = []
    try:
        pdf = pdfium.PdfDocument(pdf_bytes)
        try:
            page_count = min(len(pdf), MAX_PAGES)
            for i in range(page_count):
                page = pdf[i]
                bitmap = page.render(scale=RENDER_SCALE)
                pil_img = bitmap.to_pil().convert("RGB")
                if max(pil_img.size) > MAX_DIMENSION_PX:
                    ratio = MAX_DIMENSION_PX / max(pil_img.size)
                    pil_img = pil_img.resize(
                        (max(1, int(pil_img.width * ratio)),
                         max(1, int(pil_img.height * ratio))))
                buf = io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=JPEG_QUALITY)
                images.append(buf.getvalue())
            if len(pdf) > MAX_PAGES:
                log.info("pdf_ocr.pages_capped",
                         total=len(pdf), rendered=MAX_PAGES)
        finally:
            pdf.close()
    except Exception as exc:
        log.warning("pdf_ocr.rasterize_failed", error=str(exc)[:120],
                    pages_done=len(images))
        # Partial pages are still useful — fall through with what we have.
    return images


def _build_prompt(page_count: int, user_text: str) -> str:
    context = (f'The customer sent this document with the message: '
               f'"{user_text[:500]}"\n\n' if user_text else "")
    return (f"{context}These are {page_count} scanned page(s) of a document, "
            "in order. Transcribe ALL text exactly as written.\n\n"
            "Rules:\n"
            "- Output ONLY the transcribed text, page by page, in reading "
            "order. No commentary, no summary, no translation.\n"
            "- Keep the original language(s) of the document.\n"
            "- Preserve structure: headings, lists, and tables as plain "
            "text lines.\n"
            "- Write [illegible] for fragments you cannot read.\n"
            "- If a page is a pure image/diagram with no text, write one "
            "line describing it in brackets.")


def _transcribe_gemini(images: list[bytes], user_text: str) -> str | None:
    """Transcribe with Gemini Flash (all pages in one call)."""
    import os
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        return None
    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel("gemini-2.5-flash")
        parts: list = [_build_prompt(len(images), user_text)]
        parts.extend({"mime_type": "image/jpeg", "data": img}
                     for img in images)
        response = model.generate_content(parts)
        return response.text.strip() if response.text else None
    except Exception as exc:
        log.warning("pdf_ocr.gemini_failed", error=str(exc)[:120])
        return None


def _transcribe_sonnet(images: list[bytes], user_text: str) -> str | None:
    """Transcribe with Sonnet via Bedrock (all pages in one call)."""
    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client
        client, model, _ = get_anthropic_client("execution")
        if not client:
            return None
        content: list = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": base64.b64encode(img).decode("ascii"),
                },
            }
            for img in images
        ]
        content.append({"type": "text",
                        "text": _build_prompt(len(images), user_text)})
        response = client.messages.create(
            model=model,
            max_tokens=model_out_limit(model),
            messages=[{"role": "user", "content": content}],
        )
        text = "".join(b.text for b in response.content
                       if getattr(b, "type", "") == "text")
        return text.strip() or None
    except Exception as exc:
        log.warning("pdf_ocr.sonnet_failed", error=str(exc)[:120])
        return None
