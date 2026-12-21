"""test_epics_drive — Squad-pulls-the-Drive capability (v2/epics/drive.py).

Proves the pure helpers (folder-id parsing, Google-native export targets, safe
names) and the list/download/fetch orchestration against a FAKE Drive transport
(no network): Google Docs get exported to .docx, uploaded files stream as-is,
subfolders are skipped, and the downloaded dir feeds ingest.ingest_dir cleanly.
"""
import io
import zipfile

from v2.epics import drive
from v2.epics.ingest import ingest_dir

_GDOC = "application/vnd.google-apps.document"
_GSHEET = "application/vnd.google-apps.spreadsheet"
_FOLDER = "application/vnd.google-apps.folder"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _docx_bytes(text: str) -> bytes:
    doc = ('<?xml version="1.0"?><w:document '
           'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc)
    return buf.getvalue()


class _Resp:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload or {}
        self.content = content

    def json(self):
        return self._payload


class _FakeClient:
    """Fake httpx.Client: routes /files (list), /export, /files/<id> (media)."""
    def __init__(self, files, blobs):
        self.files = files          # list of {id,name,mimeType}
        self.blobs = blobs          # id -> bytes
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params or {}, headers or {}))
        if url.endswith("/files"):
            return _Resp(payload={"files": self.files})
        if url.endswith("/export"):
            fid = url.split("/files/")[1].split("/export")[0]
            return _Resp(content=self.blobs.get(fid, b""))
        if "/files/" in url:
            fid = url.split("/files/")[1]
            return _Resp(content=self.blobs.get(fid, b""))
        return _Resp(status=404)

    def close(self):
        pass


def test_parse_folder_id_variants():
    fid = "1CGaV_awGraziPD6kVB1EotM5sVGE3Zlg"
    assert drive.parse_folder_id(f"https://drive.google.com/drive/folders/{fid}") == fid
    assert drive.parse_folder_id(f"https://drive.google.com/open?id={fid}") == fid
    assert drive.parse_folder_id(f"/folders/{fid}?usp=sharing") == fid
    assert drive.parse_folder_id(fid) == fid
    assert drive.parse_folder_id("") == ""
    assert drive.parse_folder_id("not a link") == ""


def test_export_target_only_for_google_native():
    assert drive.export_target(_GDOC)[1] == ".docx"
    assert drive.export_target(_GSHEET)[1] == ".csv"
    assert drive.export_target(_DOCX) is None  # uploaded docx downloads as-is


def test_safe_name_appends_export_ext_and_sanitizes():
    assert drive.safe_name("01 Blueprint", _GDOC) == "01 Blueprint.docx"
    assert drive.safe_name("a/b*c", _GSHEET) == "a_b_c.csv"
    assert drive.safe_name("14_Checklist.csv", "text/csv") == "14_Checklist.csv"


def test_auth_prefers_token_then_api_key():
    p, h = {}, {}
    drive._auth(p, h, {"token": "T", "api_key": "K"})
    assert h["Authorization"] == "Bearer T" and "key" not in p
    p, h = {}, {}
    drive._auth(p, h, {"token": "", "api_key": "K"})
    assert p["key"] == "K" and "Authorization" not in h


def test_list_folder_skips_subfolders():
    files = [
        {"id": "d1", "name": "01_Blueprint", "mimeType": _GDOC},
        {"id": "sub", "name": "nested", "mimeType": _FOLDER},
        {"id": "c1", "name": "14_Checklist.csv", "mimeType": "text/csv"},
    ]
    got = drive.list_folder("F", creds={"api_key": "K"},
                            http=_FakeClient(files, {}))
    names = [f["name"] for f in got]
    assert names == ["01_Blueprint", "14_Checklist.csv"]  # folder skipped


def test_download_file_export_vs_media_paths():
    fake = _FakeClient([], {"d1": b"DOCX", "u1": b"RAW"})
    # google-native → hits /export
    assert drive.download_file("d1", _GDOC, creds={"api_key": "K"}, http=fake) == b"DOCX"
    assert any(u.endswith("/export") for u, _, _ in fake.calls)
    # uploaded → hits alt=media
    assert drive.download_file("u1", "text/csv", creds={"api_key": "K"}, http=fake) == b"RAW"
    assert any(p.get("alt") == "media" for _, p, _ in fake.calls)


def test_fetch_folder_to_dir_then_ingest(tmp_path):
    files = [
        {"id": "d0", "name": "00_README", "mimeType": _GDOC},
        {"id": "d1", "name": "01_Blueprint", "mimeType": _GDOC},
        {"id": "c9", "name": "09_Checklist.csv", "mimeType": "text/csv"},
    ]
    blobs = {
        "d0": _docx_bytes("Readme body"),
        "d1": _docx_bytes("Blueprint body"),
        "c9": b"area,done\nfoundation,no\n",
    }
    fake = _FakeClient(files, blobs)
    res = drive.fetch_folder_to_dir(
        "https://drive.google.com/drive/folders/ABC123XYZ90",
        str(tmp_path), creds={"api_key": "K"}, http=fake)
    assert res["folder_id"] == "ABC123XYZ90"
    assert set(res["saved"]) == {"00_README.docx", "01_Blueprint.docx", "09_Checklist.csv"}
    assert res["errors"] == 0
    # the downloaded dir must ingest cleanly, in numeric order, fenced
    docs = ingest_dir(str(tmp_path))
    assert [d["name"] for d in docs] == \
        ["00_README.docx", "01_Blueprint.docx", "09_Checklist.csv"]
    assert "Blueprint body" in docs[1]["raw_text"]


def test_fetch_folder_bad_url_is_error_not_raise(tmp_path):
    res = drive.fetch_folder_to_dir("nonsense", str(tmp_path),
                                    creds={"api_key": "K"}, http=_FakeClient([], {}))
    assert res["folder_id"] == "" and res["errors"] == 1


def test_resolve_creds_uses_existing_panel_connection(monkeypatch):
    # The Google Drive api_key already connected in the customer panel (stored
    # under external_key='default') is what an epic uses — no OAuth app needed.
    import webhooks.integrations as wi
    calls = []

    def fake_resolve(platform, ext_key):
        calls.append(ext_key)
        return ("*", "PANEL_KEY") if ext_key == "default" else (None, None)

    monkeypatch.setattr(wi, "resolve_project", fake_resolve)
    assert drive.resolve_creds("tenant-9") == {"api_key": "PANEL_KEY"}
    assert "default" in calls  # fell back to the panel's stored connection


def test_resolve_creds_empty_when_nothing_connected(monkeypatch):
    import webhooks.integrations as wi
    monkeypatch.setattr(wi, "resolve_project", lambda p, k: (None, None))
    monkeypatch.delenv("GOOGLE_DRIVE_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_DRIVE_API_KEY", raising=False)
    assert drive.resolve_creds("t") == {}
