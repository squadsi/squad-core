"""sq-card-1121b (owner 2026-11-21, spec_19c9cbc8 superagent#58 + v1API#461): (1) the journey writer put a ui step on
«/» for a back-end + agent-only change → journey 0/1; a ui step is allowed only on pages the change touches or that call a
changed route — else API-only. (2) An MSA How-to-use bullet passed both register passes: «رح » matched inside «يقترح »."""
import asyncio

import pytest

from v2 import owner_gate as og
from v2.journey import spec as js
from v2.journey import ui_scope as us

BULLET = ("• إذا لم توجد دورة مطابقة تمامًا يقترح أقرب الدورات الموجودة والخطوة التالية. "
          "ولا يقول «لا توجد دورات» إلا إذا كانت القائمة فارغة.")

REAL = {"journeys": [{"id": "owner-advisor-learning-path", "actor": "owner", "title": "t", "steps": [
    {"id": "BR-1-list-options", "kind": "api", "method": "GET", "path": "/api/advisor/options", "auth": True,
     "expect": {"status": [200]}},
    {"id": "BR-1-draft", "kind": "api", "method": "PUT", "path": "/api/advisor/sessions/{sessionId}/draft",
     "ui": {"page": "/", "fields": {"courses": ["course"]}}, "expect": {"status": [200]}},
    {"id": "BR-2-show-all-courses", "kind": "ui", "page": "/", "fields": {"course": [], "دورة": []}}]},
    {"id": "visitor", "actor": "visitor", "title": "v", "steps": [{"id": "w", "kind": "walk", "start": "/f/x", "goal": ["checkout"]}]}]}


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in (js.UI_SCOPE_FLAG, og.WORDS_FLAG, og.REGISTER_FLAG):
        monkeypatch.setenv(f, "on")


def _kinds(spec):
    return [(j["id"], [(s["kind"], s["id"], bool(s.get("ui"))) for s in j["steps"]]) for j in spec["journeys"]]


def _changes(*files, repo="Org/v1API"):
    return [{"repo": repo, "files": [{"path": f, "status": "modified"} for f in files]}]


RECIPE = {"front": {"repo": "acmeapp"}, "repos": {"acmeapp": {"kind": "front"}, "v1API": {"kind": "back"}}}
