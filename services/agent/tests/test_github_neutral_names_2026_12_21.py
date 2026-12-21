"""No hosted-product name in what Squad writes to a customer's GitHub repo (live run #2 open item 7): hidden comment
markers are <!-- squad:… --> (legacy <!-- squadcode:… --> still recognised when reading), commits are <type>(squad),
the git identity is neutral, the generated CI workflow file is squad-ci.yml."""
import ast
import os
import re

import branding
from agent.ci import workflow_generator as wg
from v2 import owner_minimal as om
from v2.contracts import drift_explain as dx
from v2.contracts import merge_order as mo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_markers_neutral():
    for m in (om._MARK, mo.MARKER, dx.PR_COMMENT_MARKER):
        assert m.startswith("<!-- squad:") and "squadcode" not in m


def test_legacy_marker_still_found():
    assert branding.has_marker("<!-- squadcode:merge-order -->\n### old", mo.MARKER)
    assert branding.has_marker("<!-- squad:merge-order -->", mo.MARKER)
    assert not branding.has_marker("<!-- squad:owner-updates -->", mo.MARKER)
    assert branding.marker_variants("<!-- other -->") == ("<!-- other -->",)


def test_updates_comment_starts_with_neutral_marker():
    body = om.comment_body([{"at": "2026-12-21 18:00 UTC", "where": "chat", "text": "hi", "h": "x"}], "en")
    assert body.splitlines()[0] == "<!-- squad:owner-updates -->" and "squadcode" not in body.lower()


def test_git_identity_and_workflow_path():
    ident = " ".join(branding.git_identity())
    assert "squadcode" not in ident.lower() and "user.name=Squad" in ident
    assert wg.get_workflow_path() == ".github/workflows/squad-ci.yml"


_GH_WRITE = re.compile(r"squadcode(?:-ai\b|:(?:owner|merge|contract)|\.io)|_squadcode:", re.I)


def test_no_hosted_name_in_written_strings():
    """No string literal outside tests carries a commit scope / marker / comment prefix / link with the hosted name
    (legacy spellings live only in branding.py, for reading)."""
    hits = []
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in ("tests", ".venv", "__pycache__", "alembic", "node_modules")]
        for f in fn:
            if not f.endswith(".py") or f == "branding.py":
                continue
            p = os.path.join(dp, f)
            try:
                tree = ast.parse(open(p, encoding="utf-8").read())
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and _GH_WRITE.search(n.value):
                    if n.value.lstrip().startswith(("\n", "v2/", "\"\"\"")) or len(n.value) > 400:
                        continue   # docstrings / long comments
                    hits.append(f"{os.path.relpath(p, ROOT)}:{n.lineno}")
    assert not hits, hits
