"""v2/epics/ingest.py — M0 corpus ingestion for the Epics layer.

Turns a large external brief (a Drive-exported folder / PRD pack) into a
normalized, injection-FENCED document corpus that later stages (deep analysis,
decomposition) read. Dependency-free: .docx is an OOXML zip, so we extract text
from word/document.xml without python-docx; .csv/.md/.txt are read directly.

SECURITY BOUNDARY (per the fable review of EPICS_DESIGN):
Document text is EXTERNAL, UNTRUSTED content. It is stored and passed to LLM
stages wrapped in an explicit fence so a poisoned doc cannot hijack the agent as
*instructions*. This fence is NOT a guarantee about the *output* — a PRD's
content becomes code by design; the real controls are founder-authored docs +
founder approval of the decomposition + human PR review. Never eval/exec doc text.

Pure functions here (parse_*, fence, ingest_dir) — no DB. Persisting the corpus
into epic_documents is a thin caller's job, kept separate so this is unit-testable.
"""
from __future__ import annotations

import csv as _csv
import hashlib
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.epics.ingest")

_SUPPORTED = (".docx", ".csv", ".md", ".txt")
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_FENCE_OPEN = "<<<EPIC_DOC_UNTRUSTED name={name}>>>"
_FENCE_CLOSE = "<<<END_EPIC_DOC name={name}>>>"


def parse_docx(data: bytes) -> str:
    """Extract visible text from a .docx (OOXML zip) without python-docx.
    Reads word/document.xml, joins <w:t> runs, breaks paragraphs on <w:p>.
    Returns '' on a malformed/non-zip payload (never raises)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            with zf.open("word/document.xml") as fh:
                xml = fh.read()
    except (zipfile.BadZipFile, KeyError, OSError) as e:
        _log.debug("epics ingest: not a readable docx zip: %s", type(e).__name__)
        return ""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        _log.debug("epics ingest: docx xml parse failed: %s", e)
        return ""
    lines: list[str] = []
    for para in root.iter(f"{_W_NS}p"):
        runs = [node.text or "" for node in para.iter(f"{_W_NS}t")]
        text = "".join(runs).strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def parse_csv(data: bytes) -> str:
    """Flatten a .csv into a readable text block (one row per line)."""
    try:
        text = data.decode("utf-8", errors="replace")
        rows = list(_csv.reader(io.StringIO(text)))
    except Exception as e:  # noqa: BLE001 — any parse failure → best-effort raw
        _log.debug("epics ingest: csv parse fell back to raw: %s", type(e).__name__)
        return data.decode("utf-8", errors="replace")
    return "\n".join(" | ".join(cell.strip() for cell in row) for row in rows if row)


def parse_bytes(name: str, data: bytes) -> str:
    """Dispatch by extension. Unknown types → best-effort utf-8 decode."""
    ext = os.path.splitext(name)[1].lower()
    if ext == ".docx":
        return parse_docx(data)
    if ext == ".csv":
        return parse_csv(data)
    return data.decode("utf-8", errors="replace")


def fence(name: str, text: str) -> str:
    """Wrap doc text in an explicit untrusted-content fence. Strips any attempt
    to forge our own fence markers out of the doc body first."""
    safe = re.sub(r"<<<(?:END_)?EPIC_DOC[^>]*>>>", "⟪fence-stripped⟫", text or "")
    return f"{_FENCE_OPEN.format(name=name)}\n{safe}\n{_FENCE_CLOSE.format(name=name)}"


def _order_key(name: str) -> tuple:
    """Numeric-prefix aware sort ('00_README' < '01_Blueprint' < '10_AI')."""
    m = re.match(r"\s*(\d+)", os.path.basename(name))
    return (int(m.group(1)) if m else 10_000, os.path.basename(name).lower())


def ingest_dir(path: str) -> list[dict[str, Any]]:
    """Read every supported file in `path` into normalized doc records:
    {name, mime, order_idx, text (fenced), raw_text, sha256, bytes}. Sorted by
    numeric filename prefix so a '00..14' PRD pack keeps its intended order."""
    out: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(path), key=_order_key)
    except OSError as e:
        _log.debug("epics ingest: cannot list dir %s: %s", path, type(e).__name__)
        return out
    for fname in names:
        fpath = os.path.join(path, fname)
        if not os.path.isfile(fpath):
            continue
        if os.path.splitext(fname)[1].lower() not in _SUPPORTED:
            continue
        with open(fpath, "rb") as fh:
            data = fh.read()
        raw = parse_bytes(fname, data)
        out.append({
            "name": fname,
            "mime": _mime_for(fname),
            "text": fence(fname, raw),
            "raw_text": raw,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        })
    for i, rec in enumerate(out):
        rec["order_idx"] = i
    return out


def _mime_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".csv": "text/csv",
        ".md": "text/markdown",
        ".txt": "text/plain",
    }.get(ext, "application/octet-stream")


__all__ = ["parse_docx", "parse_csv", "parse_bytes", "fence", "ingest_dir"]
