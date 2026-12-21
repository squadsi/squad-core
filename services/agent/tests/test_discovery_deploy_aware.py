"""
test_discovery_deploy_aware.py — discovery must read deploy/config files.

The SCORM incident's clue was in the repo (environment.ts, .github/workflows,
and Squad's own CloudFront comment), but discovery never read the deploy/config
files. This guidance teaches it to, and to report an out-of-repo root cause
honestly instead of forcing a code change.
"""
from __future__ import annotations

from v2.agents.discovery.prompt_builder import (
    DEPLOYMENT_AWARENESS_GUIDANCE,
    build_user_prompt,
)


def _prompt(**kw):
    base = dict(message="scorm iframe shows dashboard", projects=[],
                language="en")
    base.update(kw)
    return build_user_prompt(**base)


def test_guidance_names_deploy_files_and_external_action():
    g = DEPLOYMENT_AWARENESS_GUIDANCE
    assert ".github/workflows" in g and "environment." in g
    assert "CloudFront" in g or "CDN" in g
    assert "external" in g.lower() or "outside the repo" in g.lower()
    # must forbid the dumb-clarify anti-pattern
    assert "already reported" in g


def test_injected_by_default(monkeypatch):
    assert "DEPLOYMENT AWARENESS" in _prompt()


def test_coexists_with_bug_guidance(monkeypatch):
    p = _prompt(scope_class="bug")
    assert "DEPLOYMENT AWARENESS" in p
    assert "SCOPE SIGNAL" in p  # bug-localization still present
