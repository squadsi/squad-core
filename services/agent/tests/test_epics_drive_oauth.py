"""test_epics_drive_oauth — per-tenant "Connect Google Drive" OAuth backend.

Proves the consent URL is well-formed (offline + tenant in state + readonly
scope), the code→token and refresh exchanges over a FAKE token endpoint, and the
tenant credential resolution (OAuth token → api_key fallback → nothing) without a
DB or network.
"""
from urllib.parse import parse_qs, urlparse

from v2.epics import drive_oauth as do

_APP = {"client_id": "cid", "client_secret": "sec",
        "redirect_uri": "https://squad/cb"}


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakePost:
    def __init__(self, payload, status=200):
        self._resp = _Resp(status, payload)
        self.calls = []

    def post(self, url, data=None):
        self.calls.append((url, data or {}))
        return self._resp

    def close(self):
        pass


def test_consent_url_is_well_formed():
    url = do.consent_url("tenant-42", app=_APP)
    q = parse_qs(urlparse(url).query)
    assert q["access_type"] == ["offline"]        # guarantees refresh_token
    assert q["state"] == ["tenant-42"]            # tenant carried to callback
    assert q["scope"] == [do.SCOPES]              # read-only only
    assert q["client_id"] == ["cid"]
    assert "drive.readonly" in do.SCOPES and "readonly" in q["scope"][0]


def test_consent_url_empty_without_app():
    assert do.consent_url("t", app={"client_id": "", "redirect_uri": ""}) == ""


def test_exchange_code_returns_tokens():
    fake = _FakePost({"refresh_token": "R", "access_token": "A", "expires_in": 3599})
    out = do.exchange_code("authcode", app=_APP, http=fake)
    assert out["refresh_token"] == "R" and out["access_token"] == "A"
    assert do._TOKEN in fake.calls[0][0]
    assert fake.calls[0][1]["grant_type"] == "authorization_code"


def test_exchange_code_empty_on_missing_secret():
    assert do.exchange_code("code", app={"client_id": "c", "client_secret": ""}) == {}


def test_refresh_access_token():
    fake = _FakePost({"access_token": "fresh"})
    assert do.refresh_access_token("R", app=_APP, http=fake) == "fresh"
    assert fake.calls[0][1]["grant_type"] == "refresh_token"


def test_refresh_returns_empty_on_http_error():
    fake = _FakePost({}, status=400)
    assert do.refresh_access_token("R", app=_APP, http=fake) == ""


def test_token_for_tenant_prefers_oauth(monkeypatch):
    monkeypatch.setattr(do, "_stored_refresh_token", lambda t: "R")
    monkeypatch.setattr(do, "refresh_access_token",
                        lambda rt, app=None, http=None: "ACCESS")
    assert do.token_for_tenant("t1", app=_APP) == {"token": "ACCESS"}


def test_token_for_tenant_falls_back_to_api_key(monkeypatch):
    monkeypatch.setattr(do, "_stored_refresh_token", lambda t: "")
    # global api-key connection present
    import webhooks.integrations as wi
    monkeypatch.setattr(wi, "resolve_project", lambda p, k: ("*", "APIKEY"))
    assert do.token_for_tenant("t1", app=_APP) == {"api_key": "APIKEY"}


def test_token_for_tenant_empty_when_unconnected(monkeypatch):
    monkeypatch.setattr(do, "_stored_refresh_token", lambda t: "")
    import webhooks.integrations as wi
    monkeypatch.setattr(wi, "resolve_project", lambda p, k: (None, None))
    assert do.token_for_tenant("t1", app=_APP) == {}
