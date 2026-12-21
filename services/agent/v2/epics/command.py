"""v2/epics/command.py — parse the `/epic` command (Slack / WhatsApp).

The founder's entry shape (2026-08-12): `/epic <text> <link>` — the text is a free
intro/preamble, the link is a Google Drive folder, a generic URL, or a PRD doc.
This module is the PURE parser + link classifier (no DB, no network) so the
message edge can understand an `/epic` message before any heavy work starts.

  parse_epic_command("intro… https://drive.google.com/drive/folders/ABC")
    → {"intro": "intro…", "link": "https://…/folders/ABC",
       "link_kind": "drive_folder", "folder_id": "ABC"}
"""
from __future__ import annotations

import re
from typing import Any

from v2.epics import drive

# First http(s) link in the text; trailing punctuation trimmed.
_URL_RE = re.compile(r"https?://[^\s<>()\]]+")


def extract_link(text: str) -> str:
    """The first URL in the text ('' if none). Trailing . , ) ] are trimmed."""
    m = _URL_RE.search(text or "")
    if not m:
        return ""
    return m.group(0).rstrip(".,)]}،")  # incl. Arabic comma ،


def classify_link(url: str) -> str:
    """drive_folder | drive_file | url | none. A Drive FOLDER (a shared folder of
    docs — the epic's normal input) is distinguished from a single Drive FILE."""
    if not url:
        return "none"
    low = url.lower()
    if "drive.google.com" in low or "docs.google.com" in low:
        if "/folders/" in low or "folderview" in low:
            return "drive_folder"
        return "drive_file"
    return "url"


def parse_epic_command(remaining_text: str) -> dict[str, Any]:
    """Split an `/epic` payload (already stripped of the command prefix) into its
    intro + link + kind. `intro` is the text with the link removed & trimmed."""
    text = (remaining_text or "").strip()
    link = extract_link(text)
    kind = classify_link(link)
    intro = text.replace(link, "").strip() if link else text
    intro = re.sub(r"\s{2,}", " ", intro).strip(" -–—:،,")
    out: dict[str, Any] = {"intro": intro, "link": link, "link_kind": kind}
    if kind == "drive_folder":
        out["folder_id"] = drive.parse_folder_id(link)
    return out


__all__ = ["extract_link", "classify_link", "parse_epic_command"]
