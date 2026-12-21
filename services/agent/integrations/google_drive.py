"""
integrations/google_drive.py — Google Drive file resolver for Squad agents.

Supports:
- Parsing Drive file/folder URLs
- Listing public folder contents (requires GOOGLE_DRIVE_API_KEY)
- Downloading public files (no auth required for publicly shared files)

Environment variables:
    GOOGLE_DRIVE_API_KEY — Google Cloud API key with Drive API enabled.
                           Required for folder listing. Not needed for single file downloads.
"""
import os
import re
from pathlib import Path

DRIVE_API_KEY = os.getenv("GOOGLE_DRIVE_API_KEY", "")
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"


def _get_api_key() -> str:
    """
    Resolve the Google Drive API key.
    Priority: env var → database (set via Integrations UI).
    """
    if DRIVE_API_KEY:
        return DRIVE_API_KEY
    try:
        from webhooks.integrations import get_all
        integrations = get_all()
        drive_cfg = integrations.get("google_drive", {}).get("default", {})
        return drive_cfg.get("api_key", "") or drive_cfg.get("secret", "")
    except Exception:
        return ""

# MIME types considered video
VIDEO_MIME_TYPES = {
    "video/mp4", "video/webm", "video/quicktime", "video/x-msvideo",
    "video/x-matroska", "video/avi", "video/mov",
}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v"}


def parse_drive_url(url: str) -> tuple[str, str]:
    """
    Parse a Google Drive URL into (type, id).

    Returns:
        ("folder", folder_id)  — for /drive/folders/... URLs
        ("file",   file_id)    — for /file/d/..., /d/..., or ?id=... URLs
        ("unknown", "")        — if URL is not recognized
    """
    # Folder
    m = re.search(r"/drive/folders/([a-zA-Z0-9_-]+)", url)
    if m:
        return ("folder", m.group(1))

    # File via /file/d/{id}
    m = re.search(r"/file/d/([a-zA-Z0-9_-]+)", url)
    if m:
        return ("file", m.group(1))

    # File via ?id= or &id=
    m = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", url)
    if m:
        return ("file", m.group(1))

    # Shortened /d/{id}/
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    if m:
        return ("file", m.group(1))

    return ("unknown", "")


def list_folder(folder_id: str, api_key: str = "") -> list[dict]:
    """
    List files inside a public Google Drive folder.

    Requires an API key with the Drive API enabled.

    Args:
        folder_id: The Drive folder ID
        api_key: Google API key (falls back to GOOGLE_DRIVE_API_KEY env var)

    Returns:
        List of {id, name, mimeType, size} dicts
    """
    import httpx

    key = api_key or _get_api_key()
    if not key:
        raise ValueError(
            "Google Drive API key is not configured. "
            "Add it via the Integrations page in the dashboard, "
            "or set GOOGLE_DRIVE_API_KEY in .env."
        )

    params = {
        "q": f"'{folder_id}' in parents and trashed=false",
        "fields": "files(id,name,mimeType,size)",
        "pageSize": "100",
        "key": key,
    }

    resp = httpx.get(f"{DRIVE_API_BASE}/files", params=params, timeout=30)
    if resp.status_code == 403:
        raise PermissionError(
            "Drive API returned 403. "
            "Make sure the folder is shared as 'Anyone with the link' "
            "and that the API key has Drive API enabled."
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Drive API error {resp.status_code}: {resp.text[:400]}")

    files = resp.json().get("files", [])
    return files


def get_file_metadata(file_id: str, api_key: str = "") -> dict:
    """Get metadata for a single file (name, mimeType, size)."""
    import httpx

    key = api_key or _get_api_key()
    if not key:
        return {}

    params = {"fields": "id,name,mimeType,size", "key": key}
    resp = httpx.get(f"{DRIVE_API_BASE}/files/{file_id}", params=params, timeout=15)
    if resp.status_code == 200:
        return resp.json()
    return {}


def download_file(file_id: str, dest_path: Path) -> Path:
    """
    Download a publicly shared Google Drive file to dest_path.

    Works for files shared as "Anyone with the link can view".
    Handles Google's large-file confirmation bypass automatically.

    Args:
        file_id: The Drive file ID
        dest_path: Local path to write the file to

    Returns:
        The path where the file was written
    """
    import httpx

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Use the usercontent domain with confirm=t — bypasses the virus scan warning
    download_url = (
        f"https://drive.usercontent.google.com/download"
        f"?id={file_id}&export=download&authuser=0&confirm=t"
    )

    with httpx.stream("GET", download_url, follow_redirects=True, timeout=600) as resp:
        if resp.status_code == 404:
            raise FileNotFoundError(
                f"Drive file {file_id} not found or not publicly accessible."
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Download failed: HTTP {resp.status_code}")

        content_type = resp.headers.get("content-type", "")

        # If we get HTML back, the file is not public or requires sign-in
        if "text/html" in content_type and "video" not in content_type:
            # Try the classic uc?export=download URL as fallback
            pass  # fall through to fallback below
        else:
            with open(dest_path, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    f.write(chunk)
            return dest_path

    # Fallback: classic URL
    fallback_url = f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t"
    with httpx.stream("GET", fallback_url, follow_redirects=True, timeout=600) as resp:
        if resp.status_code != 200:
            raise RuntimeError(
                f"Could not download file {file_id}. "
                f"Make sure it is shared as 'Anyone with the link can view'. "
                f"HTTP {resp.status_code}"
            )
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)

    return dest_path


def resolve_and_download(
    drive_url: str,
    dest_dir: Path,
    api_key: str = "",
    prefer_video: bool = True,
) -> list[dict]:
    """
    Full pipeline: parse URL → list (if folder) → download file(s).

    Args:
        drive_url:    Google Drive URL (file or folder)
        dest_dir:     Local directory to download into
        api_key:      Google API key (for folder listing)
        prefer_video: If folder, download only video files (default True)

    Returns:
        List of {file_id, name, local_path, size_bytes} for each downloaded file
    """
    dest_dir = Path(dest_dir)
    url_type, resource_id = parse_drive_url(drive_url)

    if url_type == "unknown":
        raise ValueError(f"Cannot parse Google Drive URL: {drive_url}")

    files_to_download: list[dict] = []

    if url_type == "file":
        meta = get_file_metadata(resource_id, api_key)
        name = meta.get("name", f"drive_file_{resource_id}")
        files_to_download.append({"id": resource_id, "name": name,
                                   "mimeType": meta.get("mimeType", "")})

    elif url_type == "folder":
        all_files = list_folder(resource_id, api_key)
        if prefer_video:
            video_files = [
                f for f in all_files
                if f.get("mimeType", "") in VIDEO_MIME_TYPES
                or Path(f.get("name", "")).suffix.lower() in VIDEO_EXTENSIONS
            ]
            files_to_download = video_files if video_files else all_files
        else:
            files_to_download = all_files

    results = []
    for file_meta in files_to_download:
        fid = file_meta["id"]
        fname = file_meta.get("name", fid)
        local_path = dest_dir / fname
        print(f"[google_drive] Downloading {fname} ({fid}) → {local_path}")
        download_file(fid, local_path)
        results.append({
            "file_id": fid,
            "name": fname,
            "local_path": str(local_path),
            "size_bytes": local_path.stat().st_size,
        })
        print(f"[google_drive] Done: {fname} ({local_path.stat().st_size / 1024:.0f} KB)")

    return results
