"""addons/slack/files.py — fetch the bytes of files attached to a Slack message.

The adapter side of attachments: core (v2/attachments.py) validates, stores
and hands files to the pipeline; a channel add-on only fetches raw bytes.
"""
from __future__ import annotations

import base64

import httpx

from observability.logging import get_logger
from v2.attachments import _HTML_EXT, MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, _ext, _looks_html, classify

log = get_logger("squadcode.attachments")   # the attachments event stream


async def fetch_slack_files(files: list, bot_token: str, *, client=None) -> list:
    """Slack event.files -> raw dicts for /message 'files'. Never raises.

    * file_access == "check_file_info" / no URL -> files.info.
    * Follows Slack's 302 to its file store.
    * A text/html answer for a non-HTML file is Slack's sign-in page = the
      token lacks files:read -> error 'no_access' (logged as
      slack.files_read_scope_missing).
    """
    out = []
    own = client is None
    c = client or httpx.AsyncClient(timeout=30, follow_redirects=True)
    auth = {"Authorization": f"Bearer {bot_token}"}
    try:
        total = 0
        for i, f in enumerate(files or []):
            name = f.get("name") or f.get("title") or "file"
            mime = f.get("mimetype") or ""
            size = int(f.get("size") or 0)
            base = {"name": name, "mime": mime, "size": size}
            if i >= MAX_FILES:
                out.append({**base, "error": "too_many"})
                continue
            if f.get("mode") in ("tombstone", "hidden_by_limit"):
                out.append({**base, "error": "hidden_by_limit"})
                continue
            if f.get("is_external") or f.get("mode") == "external":
                out.append({**base, "error": "external_file"})
                continue
            url = f.get("url_private_download") or f.get("url_private") or ""
            if (f.get("file_access") == "check_file_info" or not url) and f.get("id"):
                try:
                    r = await c.get("https://slack.com/api/files.info", params={"file": f["id"]}, headers=auth)
                    j = r.json()
                except Exception as e:  # noqa: BLE001
                    log.warning("slack.files_info_request_failed", error=type(e).__name__)
                    j = {"ok": False, "error": "request_failed"}
                if not j.get("ok"):
                    err = str(j.get("error") or "")
                    log.warning("slack.files_info_failed", error=err, needed=j.get("needed"))
                    out.append({**base, "error": "no_access" if err in ("missing_scope", "not_allowed_token_type",
                                                                         "file_not_found") else "download_failed"})
                    continue
                fi = j.get("file") or {}
                name, mime = fi.get("name") or name, fi.get("mimetype") or mime
                size = int(fi.get("size") or size)
                base = {"name": name, "mime": mime, "size": size}
                url = fi.get("url_private_download") or fi.get("url_private") or ""
            if not url:
                out.append({**base, "error": "download_failed"})
                continue
            if size > MAX_FILE_BYTES:
                out.append({**base, "error": "too_large"})
                continue
            if total + size > MAX_TOTAL_BYTES:
                out.append({**base, "error": "total_too_large"})
                continue
            try:
                r = await c.get(url, headers=auth)
            except Exception as e:  # noqa: BLE001
                log.warning("slack.file_download_failed", kind=classify(name, mime), error=type(e).__name__)
                out.append({**base, "error": "download_failed"})
                continue
            ctype = (r.headers.get("content-type") or "").lower()
            if r.status_code in (401, 403):
                out.append({**base, "error": "no_access", "http": r.status_code})
                continue
            if r.status_code != 200:
                log.warning("slack.file_download_failed", kind=classify(name, mime), http=r.status_code)
                out.append({**base, "error": "download_failed", "http": r.status_code})
                continue
            if _ext(name) not in _HTML_EXT and ("text/html" in ctype or _looks_html(r.content)):
                log.warning("slack.files_read_scope_missing", kind=classify(name, mime),
                            detail="url_private answered with the Slack sign-in page (bot token lacks files:read)")
                out.append({**base, "error": "no_access", "http": r.status_code})
                continue
            data = r.content
            if len(data) > MAX_FILE_BYTES:
                out.append({**base, "error": "too_large"})
                continue
            total += len(data)
            out.append({**base, "size": len(data), "data_b64": base64.b64encode(data).decode()})
    finally:
        if own:
            await c.aclose()
    return out
