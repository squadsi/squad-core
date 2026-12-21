"""squad-core defaults must not point at the hosted service's ids (flags cleanup round 2).

* the platform cost bucket is recorded under the install's default tenant;
* no Squad-team bot login is assumed: ops-PR detection is off until the operator names one;
* no hosted tenant id / bot login / CodeBuild journey runner is left in production code.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_platform_tenant_is_the_default_tenant(monkeypatch):
    from cost import context as cc
    monkeypatch.delenv("SQ_DEFAULT_TENANT_ID", raising=False)
    assert cc.platform_tenant_id() == "tenant_default"
    monkeypatch.setenv("SQ_DEFAULT_TENANT_ID", "tenant_acme")
    assert cc.platform_tenant_id() == "tenant_acme"


def test_no_bot_login_by_default(monkeypatch):
    from initiatives import ops_pr
    monkeypatch.delenv("SQ_SQUAD_BOT_LOGIN", raising=False)
    assert ops_pr.bot_logins() == set()
    monkeypatch.setenv("SQ_SQUAD_BOT_LOGIN", "My-Squad[bot], other[bot]")
    assert ops_pr.bot_logins() == {"my-squad[bot]", "other[bot]"}


def test_ops_pr_not_detected_without_a_bot_login(monkeypatch):
    from initiatives import ops_pr
    monkeypatch.delenv("SQ_SQUAD_BOT_LOGIN", raising=False)
    assert "squadcodeai[bot]" not in ops_pr.bot_logins()


def test_github_app_name_has_no_default():
    # every self-hoster creates their own GitHub App; the install link must not point at ours
    src = (ROOT / "api" / "github_app.py").read_text()
    assert 'GITHUB_APP_NAME = os.getenv("GITHUB_APP_NAME", "")' in src


def test_install_link_is_refused_without_an_app_name(monkeypatch):
    import asyncio

    from fastapi import HTTPException

    import api.github_app as ga
    monkeypatch.setattr(ga, "GITHUB_APP_NAME", "")
    try:
        asyncio.run(ga.install_app(request=None))
    except HTTPException as e:
        assert e.status_code == 503
    else:
        raise AssertionError("install_app must refuse without GITHUB_APP_NAME")


def test_discovery_has_no_hosted_internal_tenants():
    from initiatives import discovery
    assert discovery.INTERNAL_TENANTS == ()


def test_no_hosted_ids_in_production_code():
    hosted = re.compile(r"tenant_7a7d587bffbc9085|squadcodeai|SQ_" r"PLATFORM_TENANT_ID|SQ_" r"JOURNEY_CODEBUILD_CAP_MIN")
    hits = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "alembic/")) or "__pycache__" in rel:
            continue
        for i, line in enumerate(p.read_text(errors="ignore").splitlines(), 1):
            if hosted.search(line):
                hits.append(f"{rel}:{i}")
    assert not hits, hits


def test_cloud_journey_runner_is_gone():
    assert not (ROOT / "v2" / "journey" / "remote.py").exists()
    assert not (ROOT / "v2" / "journey" / "cb_driver.py").exists()
