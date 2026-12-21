"""tools.first_run github-install: bind an installation of the operator's own App."""
from __future__ import annotations

import pytest

from tools import first_run

_ITEMS = [
    {"id": 11, "account": {"login": "acme", "type": "Organization"}, "repository_selection": "selected"},
    {"id": 22, "account": {"login": "me", "type": "User"}, "repository_selection": "all"},
]


@pytest.fixture
def saved(monkeypatch):
    calls = []
    import api.github_app as ga

    monkeypatch.setattr(ga, "_save_installation", lambda tid, inst: calls.append((tid, inst)))
    monkeypatch.setattr(first_run, "_app_installations", lambda: list(_ITEMS))
    monkeypatch.delenv("SQ_DEFAULT_TENANT_ID", raising=False)
    return calls


def test_list_only_binds_nothing(saved, capsys):
    assert first_run.main(["github-install"]) == 0
    out = capsys.readouterr()
    assert "11  acme (Organization)" in out.out and "22  me (User)" in out.out
    assert "--installation-id" in out.err
    assert saved == []


def test_bind_listed_installation(saved, capsys):
    assert first_run.main(["github-install", "--installation-id", "11"]) == 0
    assert len(saved) == 1
    tid, inst = saved[0]
    assert tid == "tenant_default"
    assert inst["installation_id"] == 11 and inst["account_login"] == "acme"
    assert inst["account_type"] == "Organization" and inst["installed_at"]


def test_unknown_installation_refused(saved, capsys):
    assert first_run.main(["github-install", "--installation-id", "99"]) == 2
    assert saved == []
    assert "not an installation of this App" in capsys.readouterr().err


def test_app_not_configured(monkeypatch, capsys):
    def boom():
        raise RuntimeError("GitHub answered 401: bad credentials")

    monkeypatch.setattr(first_run, "_app_installations", boom)
    assert first_run.main(["github-install", "--installation-id", "11"]) == 2
    assert "GITHUB_APP_PRIVATE_KEY_FILE" in capsys.readouterr().err
