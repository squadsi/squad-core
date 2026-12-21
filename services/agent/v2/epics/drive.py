"""v2/epics/drive.py — Squad pulls a customer's Google Drive folder itself.

The founder's product correction (2026-08-12): an Epic's source is a Drive folder
the CUSTOMER shares — Squad must download + organize the files on its own, not ask
for a zip. This module is that capability: Drive folder URL → list files (Drive API
v3) → download each (exporting Google-native Docs/Sheets to docx/csv, streaming
uploaded files as-is) → a local dir that `ingest.ingest_dir` then fences + orders.

Auth (customer chooses how they share):
  • GOOGLE_DRIVE_TOKEN  — a bearer access token (service-account / OAuth). Best for
    PRIVATE folders shared with Squad's service-account email. Preferred.
  • GOOGLE_DRIVE_API_KEY — for "anyone with the link" PUBLIC folders. Fallback.
No google-auth dependency: we speak the Drive REST API directly over httpx. The
service-account → token exchange (JWT sign) is a thin auth helper's job, kept out
of here so this stays testable and dependency-light.

Pure helpers (parse_folder_id, export_target, safe_name) are unit-tested; the
network functions take an injectable `http` client so they can be tested with a
fake transport.
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.epics.drive")

_API = "https://www.googleapis.com/drive/v3"

# Google-native types must be EXPORTED (they have no bytes to download directly).
# Map each to the concrete format ingest.py understands.
_EXPORT_TARGET = {
    "application/vnd.google-apps.document":
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
}
_FOLDER_MIME = "application/vnd.google-apps.folder"


def parse_folder_id(url_or_id: str) -> str:
    """Extract a Drive folder id from any of: a bare id, /folders/<id>,
    ?id=<id>, or /drive/folders/<id>?usp=sharing. Returns '' if none found."""
    s = (url_or_id or "").strip()
    if not s:
        return ""
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    # a bare id (no slashes/spaces, plausibly Drive-shaped)
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", s):
        return s
    return ""


def export_target(mime: str) -> Optional[tuple]:
    """(export_mime, ext) for a Google-native type, else None (download as-is)."""
    return _EXPORT_TARGET.get(mime)


def safe_name(name: str, mime: str) -> str:
    """A filesystem-safe name; append the export extension for Google-native docs
    so ingest.py dispatches on the right parser."""
    base = re.sub(r"[^\w.\- ]", "_", (name or "file").strip()) or "file"
    tgt = export_target(mime)
    if tgt and not base.lower().endswith(tgt[1]):
        base += tgt[1]
    return base


def _creds() -> dict:
    """Resolve Drive credentials from env. token wins over api_key."""
    return {
        "token": (os.getenv("GOOGLE_DRIVE_TOKEN") or "").strip(),
        "api_key": (os.getenv("GOOGLE_DRIVE_API_KEY") or "").strip(),
    }


def resolve_creds(tenant_id: str = "", *, http: Any = None) -> dict:
    """The creds an epic actually uses — reads the EXISTING customer 'Google Drive'
    integration first (the one already in the customer panel: Settings →
    Integrations → Google Drive, stored as an API key). Order:
      1. per-tenant stored key  (integrations external_key=tenant:<id>, future),
      2. the global 'default' key already connected in the panel today,
      3. an OAuth refresh_token if one was stored (private folders — optional),
      4. env fallback (local/dev).
    Returns {"api_key": ...} or {"token": ...}; {} if nothing is connected."""
    try:
        from webhooks.integrations import resolve_project
        for ext_key in (f"tenant:{tenant_id}" if tenant_id else "", "default"):
            if not ext_key:
                continue
            _pid, secret = resolve_project("google_drive", ext_key)
            if secret:
                return {"api_key": secret}
    except Exception as e:  # noqa: BLE001
        _log.debug("drive resolve_creds store lookup skipped: %s", type(e).__name__)
    # optional OAuth (private folders) — dormant unless a refresh_token is stored
    try:
        from v2.epics.drive_oauth import token_for_tenant
        oc = token_for_tenant(tenant_id, http=http)
        if oc:
            return oc
    except Exception as e:  # noqa: BLE001
        _log.debug("drive resolve_creds oauth skipped: %s", type(e).__name__)
    env = _creds()
    if env.get("token"):
        return {"token": env["token"]}
    if env.get("api_key"):
        return {"api_key": env["api_key"]}
    return {}


def _auth(params: dict, headers: dict, creds: dict) -> None:
    """Apply whichever credential is present (token header / api_key query)."""
    if creds.get("token"):
        headers["Authorization"] = f"Bearer {creds['token']}"
    elif creds.get("api_key"):
        params["key"] = creds["api_key"]


def list_folder(folder_id: str, *, creds: Optional[dict] = None,
                http: Any = None) -> list[dict]:
    """List non-trashed files directly under a folder (paginated). Returns
    [{id,name,mimeType}]. Folders themselves are skipped (v1 = flat). Never
    raises — returns [] on any transport/credential error (logged)."""
    import httpx
    creds = creds if creds is not None else _creds()
    client = http or httpx.Client(timeout=30.0)
    out: list[dict] = []
    page: Optional[str] = None
    try:
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed=false",
                "fields": "files(id,name,mimeType),nextPageToken",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            headers: dict = {}
            _auth(params, headers, creds)
            if page:
                params["pageToken"] = page
            r = client.get(f"{_API}/files", params=params, headers=headers)
            if r.status_code != 200:
                _log.warning("drive list_folder http %s", r.status_code)
                break
            data = r.json()
            for f in data.get("files", []):
                if f.get("mimeType") != _FOLDER_MIME:
                    out.append(f)
            page = data.get("nextPageToken")
            if not page:
                break
    except Exception as e:  # noqa: BLE001
        _log.warning("drive list_folder failed: %s", type(e).__name__)
    finally:
        if http is None:
            client.close()
    return out


def download_file(file_id: str, mime: str, *, creds: Optional[dict] = None,
                  http: Any = None) -> bytes:
    """Download one file's bytes: export() for Google-native types, alt=media
    otherwise. Returns b'' on error (logged)."""
    import httpx
    creds = creds if creds is not None else _creds()
    client = http or httpx.Client(timeout=60.0)
    try:
        tgt = export_target(mime)
        headers = {}
        if tgt:
            params = {"mimeType": tgt[0]}
            _auth(params, headers, creds)
            url = f"{_API}/files/{file_id}/export"
        else:
            params = {"alt": "media", "supportsAllDrives": "true"}
            _auth(params, headers, creds)
            url = f"{_API}/files/{file_id}"
        r = client.get(url, params=params, headers=headers)
        if r.status_code != 200:
            _log.warning("drive download %s http %s", file_id, r.status_code)
            return b""
        return r.content
    except Exception as e:  # noqa: BLE001
        _log.warning("drive download failed: %s", type(e).__name__)
        return b""
    finally:
        if http is None:
            client.close()


def fetch_folder_to_dir(url_or_id: str, dest_dir: str, *,
                        creds: Optional[dict] = None, http: Any = None) -> dict:
    """Full front-of-ingest: parse the folder id, list it, download every file
    into dest_dir with safe names. Returns {folder_id, saved:[names], skipped,
    errors}. Caller then runs ingest.ingest_dir(dest_dir). Never raises."""
    out = {"folder_id": "", "saved": [], "skipped": 0, "errors": 0}
    fid = parse_folder_id(url_or_id)
    if not fid:
        out["errors"] = 1
        _log.warning("drive fetch: no folder id in %r", (url_or_id or "")[:80])
        return out
    out["folder_id"] = fid
    os.makedirs(dest_dir, exist_ok=True)
    for f in list_folder(fid, creds=creds, http=http):
        name = safe_name(f.get("name", "file"), f.get("mimeType", ""))
        data = download_file(f.get("id", ""), f.get("mimeType", ""),
                             creds=creds, http=http)
        if not data:
            out["errors"] += 1
            continue
        with open(os.path.join(dest_dir, name), "wb") as fh:
            fh.write(data)
        out["saved"].append(name)
    return out


__all__ = ["parse_folder_id", "export_target", "safe_name", "resolve_creds",
           "list_folder", "download_file", "fetch_folder_to_dir"]
