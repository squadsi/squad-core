"""Jev evidence must target the producer SERVICE (contract-engine follow-up #3).

The P4 control run had 3 false confirmations on wrong_service cases: the cited
line called the right path on the wrong host. The cited call's base must bind
(P2 service_bind / config bind) to the contract's producer project, else abstain.
"""
from __future__ import annotations

import asyncio

import pytest

from v2 import jev
from v2.contracts import jev_contract as jc
from v2.contracts import jev_target as jt

pytestmark = pytest.mark.unit

EP = "/api/courses/{courseId}/generated-content"
CONTRACT = {"id": "save_content", "type": "http_api",
            "endpoint": {"method": "POST", "path": EP},
            "producer": {"project_id": "p_v1", "todo_id": "t_v1", "todo_idx": 0},
            "consumers": [{"project_id": "p_agent", "todo_id": "t_agent", "todo_idx": 1}]}
V1 = {"id": "p_v1", "name": "v1API"}
B2B = {"id": "p_b2b", "name": "b2bService"}
AGENT = {"id": "p_agent", "name": "superagent"}
CATALOG = [V1, B2B, AGENT]
TODO_PROJECTS = {"t_v1": V1, 0: V1, "t_agent": AGENT, 1: AGENT}

CONFIG = ("from pydantic_settings import BaseSettings\n\n\nclass Settings(BaseSettings):\n"
          "    b2b_api_base_url: str = 'https://b2b.acme.test'\n"
          "    v1_api_base_url: str = 'https://v1api.acme.test'\n\n\nsettings = Settings()\n")


def _client(base_expr: str) -> str:
    return ("import httpx\n\nfrom app.config import settings\n\n"
            "SAVE_COURSE_CONTENT = '/api/courses/{courseId}/generated-content'\n\n\n"
            "async def save(course_id, description):\n"
            f"    url = {base_expr} + SAVE_COURSE_CONTENT.replace('{{courseId}}', str(course_id))\n"
            "    async with httpx.AsyncClient() as client:\n"
            "        return (await client.post(url, json={'description': description})).json()\n")


def _texts(client: str) -> dict:
    return {"app/client.py": client, "@ctx/app/config.py": CONFIG}


CALL_LINE = 11


def test_right_service_is_accepted():
    ok, why = jt.cited_target("app/client.py", CALL_LINE, _texts(_client("settings.v1_api_base_url")),
                              consumer=AGENT, producer=V1, catalog=CATALOG)
    assert ok, why
    assert "producer" in why


def test_right_path_wrong_host_is_rejected():
    ok, why = jt.cited_target("app/client.py", CALL_LINE, _texts(_client("settings.b2b_api_base_url")),
                              consumer=AGENT, producer=V1, catalog=CATALOG)
    assert not ok and "b2bService" in why


def test_unknown_host_is_rejected():
    ok, why = jt.cited_target("app/client.py", CALL_LINE, _texts(_client("'https://api.unknown-vendor.io'")),
                              consumer=AGENT, producer=V1, catalog=CATALOG)
    assert not ok and "unresolved" in why


def test_no_base_or_no_producer_is_rejected():
    rel = ("import requests\n\n\ndef save(cid, body):\n"
           "    return requests.post('/api/courses/%s/generated-content' % cid, json=body)\n")
    ok, why = jt.cited_target("app/client.py", 5, {"app/client.py": rel}, consumer=AGENT, producer=V1,
                              catalog=CATALOG)
    assert not ok
    ok, why = jt.cited_target("app/client.py", CALL_LINE, _texts(_client("settings.v1_api_base_url")),
                              consumer=AGENT, producer=None, catalog=CATALOG)
    assert not ok and "producer project unknown" in why


def test_typescript_environment_member():
    env = "export const environment = {\n  lmsApiUrl: 'https://lms.example.com',\n  forumApiUrl: 'https://forum.example.com',\n};\n"
    lms, forum, web = {"id": "p_lms", "name": "lms"}, {"id": "p_forum", "name": "forum"}, {"id": "p_web", "name": "web"}
    bt = chr(96)
    for member, producer, want in (("lmsApiUrl", lms, True), ("forumApiUrl", lms, False)):
        svc = ("import { environment } from '../environments/environment';\n"
               "export class LessonsService {\n  constructor(private http: HttpClient) {}\n"
               "  get(id: string) {\n    return this.http.get(" + bt + "$" + "{environment." + member + "}/api/lessons/$" + "{id}" + bt + ");\n  }\n}\n")
        texts = {"src/app/lessons.service.ts": svc, "@ctx/src/environments/environment.ts": env}
        ok, why = jt.cited_target("src/app/lessons.service.ts", 5, texts, consumer=web, producer=producer,
                                  catalog=[lms, forum, web])
        assert ok is want, why


def _box():
    row = {"contract_id": "save_content", "side": "consumer", "party_key": "t_agent",
           "reason": "unverifiable", "no_facts": True, "treaty_endpoint": ("POST", EP)}
    return {"enforce_result": {"resolved": False, "residual": [row], "attempted": 0},
            "audit_catches": [], "finalize_diverged": False}


def _diff(path, body):
    lines = body.splitlines()
    return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
            + "".join(f"+{x}\n" for x in lines))


@pytest.fixture
def jev_says_call_line(monkeypatch):
    def _ask_full(state, questions, **kw):
        crit = questions["line"]["criteria"]
        key = next(k for k, v in crit.items() if v == "app/client.py:%d" % CALL_LINE)
        return {"answers": {"calls": {"noul": 0.97}, "line": {"choice": key, "confidence": 0.99}},
                "usage": {"input_tokens": 10, "output_tokens": 2}, "model": "jev-test"}
    monkeypatch.setattr(jev, "enabled", lambda: True)
    monkeypatch.setattr(jev, "ask_full", _ask_full)
