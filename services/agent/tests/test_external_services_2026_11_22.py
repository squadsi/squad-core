"""sq-external (owner 2026-11-22): external services that are NOT repos of the workspace (Example: Orbit).
Fixtures modelled on Example's superagent OrbitClient / settings / .env.example and v1API's OrbitController proxy."""
from __future__ import annotations

import asyncio
import inspect
import json

import pytest

from v2 import external_services as xs
from v2.external_services import discover as d
from v2.external_services import intake as xi
from v2.external_services import registry as xr

FAKE_KEY = "nbd_live_9f8e7d6c5b4a39281706f5e4d3c2b1a0"

SUPERAGENT = {
    "app/integrations/orbit/client.py": '''"""Live client for the Orbit (مدار) practice/test engine.

Every request carries an X-API-Key header that Orbit resolves to one tenant.
"""
import httpx

HEALTH = "/health"
UNIT = "/units/{unit_id}"
TEST_SUBMIT = "/tests/{test_id}/submit"


class OrbitClient:
    def _headers(self):
        return {"Accept": "application/json", "X-API-Key": self._api_key}

    async def get_unit(self, unit_id):
        return await self._request("GET", UNIT.format(unit_id=unit_id), what="unit")

    async def submit(self, test_id, body):
        return await self._request("POST", TEST_SUBMIT.format(test_id=test_id), json=body)
''',
    "app/integrations/v1_auth/client.py": '''"""Client for the v1 passwordless OTP login."""
import httpx


class V1AuthClient:
    pass
''',
    "app/core/config.py": '''from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENT_")
    llm_base_url: str = "https://api.openai.com/v1"
    v1_api_base_url: str = ""
    internal_api_key: str = ""
    orbit_base_url: str = ""  # host only
    orbit_api_key: str = ""  # tenant X-API-Key for Orbit (secret)
''',
    ".env.example": "AGENT_V1_API_BASE_URL=\nAGENT_ORBIT_BASE_URL=\nAGENT_ORBIT_API_KEY=" + FAKE_KEY + "\n",
    "app/integrations/llm/bedrock.py": "import boto3\nc = boto3.client('bedrock-runtime')\n",
    "app/api/routes/orbit.py": "from app.integrations.orbit import OrbitClient\n",
}
V1API = {
    "MAS.APII/Controllers/OrbitController.cs": '''/// <summary>Student-facing proxy for Orbit (مدار). Orbit/Atlas activities.</summary>
[Route("v1/orbit")]
public class OrbitController : Controller { // Orbit/Atlas tests
}''',
    "MAS.Services/Services/SuperAgentClient.cs": '''public class SuperAgentClient {
  private readonly HttpClient _http;
  public Task X() => _http.GetAsync("orbit/health");
}''',
    "MAS.APII/appsettings.json": '{"SuperAgent": {"BaseUrl": "https://agent.example.example"}, '
                                 '"Tap": {"BaseUrl": "https://api.tap.company/v2"}}',
}
PORTAL = {
    "src/environments/environment.prod.ts": "export const environment = { APIURL: 'https://v1.example.example', "
                                            "HOMEURL: 'https://www.example.example' };",
    "src/app/core/services/payment/stripe.service.ts": "import { loadStripe } from '@stripe/stripe-js';\n",
    "src/environments/environment.ts": "export const environment = { googlePlayUrl: 'https://play.google.com/x', "
                                       "managementApiUrl: 'https://mgmt.example.example' };",
}
PROJECTS = [{"name": "superagent", "repo": "Example-Academy/superagent"},
            {"name": "v1API", "repo": "Example-Academy/v1API"},
            {"name": "Studyportal", "repo": "Example-Academy/Studyportal"},
            {"name": "New API Management", "repo": "Example-Academy/newmanagemenetservice"}]


def _cands():
    scans = {"superagent": d.scan(SUPERAGENT, "superagent"), "v1API": d.scan(V1API, "v1API"),
             "Studyportal": d.scan(PORTAL, "Studyportal")}
    return d.merge({k: d.compact_scan(v) for k, v in scans.items()}, PROJECTS)


def _by(cands, name):
    return next((c for c in cands if c["name"] == name), None)


# ── discovery ─────────────────────────────────────────────────────────────────

def test_discovers_orbit_with_everything_the_code_says():
    orbit = _by(_cands(), "Orbit")
    assert orbit and orbit["signals"][:2] == ["client", "setting"]
    assert orbit["aliases"] == ["مدار"] and orbit["what"].startswith("Live client for the Orbit")
    assert orbit["auth"] == {"scheme": "header", "header": "X-API-Key"}
    assert {"orbit_base_url", "AGENT_ORBIT_BASE_URL"} <= {s["key"] for s in orbit["settings"]}
    assert {"orbit_api_key", "AGENT_ORBIT_API_KEY"} <= {s["key"] for s in orbit["secrets"]}
    paths = {(p["method"], p["path"]) for p in orbit["paths"]}
    assert ("GET", "/units/{unit_id}") in paths and ("POST", "/tests/{test_id}/submit") in paths
    assert ("v1API", "MAS.APII/Controllers/OrbitController.cs") in {(m["repo"], m["file"]) for m in orbit["mentions"]}
    assert orbit["maybe_aliases"] == ["Atlas"]


def test_sibling_repos_and_own_domains_are_not_external():
    names = {c["name"].lower() for c in _cands()}
    assert not names & {"v1", "v1auth", "superagent", "super agent", "apiurl", "homeurl", "internal", "google play",
                        "management"}
    assert d.sibling_of("V1Auth", PROJECTS) == "v1API" and d.sibling_of("SuperAgent", PROJECTS) == "superagent"
    assert d.sibling_of("orbit", PROJECTS) == ""
    assert d.doc_names_project("DEPRECATED: client for the New API Management service.",
                               [{"name": "New API Management", "repo": "o/newmanagemenetservice"}]) == "New API Management"


def test_vendors_found_and_merged():
    cands = _cands()
    assert _by(cands, "OpenAI")["hosts"] == ["api.openai.com"]        # llm_base_url default -> vendor
    assert _by(cands, "Amazon Bedrock") and _by(cands, "Stripe")
    tap = _by(cands, "Tap Payments")
    assert tap and tap["settings"][0]["key"] == "Tap:BaseUrl"


def test_secret_values_never_leave_discovery():
    blob = json.dumps(_cands(), ensure_ascii=False) + json.dumps(d.compact_scan(d.scan(SUPERAGENT)), ensure_ascii=False)
    assert FAKE_KEY not in blob


def test_service_name_words():
    assert d.service_name("AGENT_ORBIT_BASE_URL", ["AGENT_"]) == "orbit"
    assert d.service_name("AiService:BaseUrl") == "ai"
    assert d.service_name("B2BAPIURL") == "b2b"


def test_route_truth_facts_carry_the_scan():
    from v2.contracts import route_truth as rt
    facts = rt.extract_facts(dict(SUPERAGENT))
    assert facts["ext"]["clients"][0]["name"] == "Orbit" and json.dumps(facts)   # JSON-safe (child process / cache)


# ── registry ──────────────────────────────────────────────────────────────────

def _doc():
    return xr.merge_discovered(xr.empty(), _cands(), now=1.0)


def test_registry_merge_owner_wins_and_rediscovery_keeps_owner():
    doc = _doc()
    orbit = xr.find(doc, "مدار")
    assert orbit and orbit["status"] == "candidate"
    doc = xr.upsert_owner(doc, "مدار", {"what": "محرك التمارين والاختبارات", "aliases": ["Atlas"],
                                       "openapi_url": "https://orbit.example/openapi.json"}, by="u1")
    doc = xr.merge_discovered(doc, _cands(), now=2.0)
    rec = xr.find(doc, "Atlas")
    assert rec["status"] == "confirmed" and rec["owner"]["what"] == "محرك التمارين والاختبارات"
    assert rec["discovered"]["auth"]["header"] == "X-API-Key"
    assert len([r for r in doc["services"] if r["key"] == rec["key"]]) == 1


def test_section_for_planner_names_service_in_full():
    doc = _doc()
    sec = xr.section(doc, "بدي بمدار يصير في اختبار نهاية الوحدة")
    assert sec.startswith(xr.SECTION_HDR) and "Orbit (مدار)" in sec
    assert "header X-API-Key" in sec and "orbit_base_url" in sec and "GET /units/{unit_id}" in sec
    assert "never invent an endpoint" in sec and FAKE_KEY not in sec
    assert len(sec) <= xr.MAX_SECTION
    assert xr.mentioned(doc, "fix the Orbit unit test page")[0]["name"] == "Orbit"


def test_contract_matcher_and_judge_treat_calls_as_external():
    from v2.contracts import route_truth as rt
    ms = xr.matcher(_doc())
    assert xr.match_base(ms, "AGENT_ORBIT_BASE_URL") == "Orbit" and xr.match_base(ms, "Orbit:BaseUrl") == "Orbit"
    assert xr.match_base(ms, "Payments:BaseUrl") == ""
    ms.append({"name": "Orbit", "keys": {"orbitbaseurl"}, "hosts": set()})
    facts = {"routes": [], "calls": [{"method": "GET", "path": "/units/{id}", "file": "Svc/OrbitClient.cs", "line": 3,
                                      "base": {"key": "Orbit:BaseUrl", "how": "IOptions Orbit:BaseUrl"}}],
             "unresolved": {}, "file_bases": {}}
    before = rt.judge({"v1": facts}, {"v1"})
    assert any(u.get("path") == "/units/{id}" for u in before["unknown"])
    after = rt.judge({"v1": facts}, {"v1"}, externals=[{"name": "Orbit", "keys": {"orbitbaseurl"}, "hosts": set()}])
    assert not any(u.get("path") == "/units/{id}" for u in after["unknown"])
    assert after["external"][0]["host"] == "Orbit"


# ── chat intake ───────────────────────────────────────────────────────────────

ADD_AR = ("ضيف خدمة خارجية اسمها مدار (Orbit)، هي محرك التمارين والاختبارات اللي بيولّد أسئلة الدروس، التوثيق "
          "https://orbit.example.com/openapi.json والمفتاح بالهيدر X-API-Key")


def test_parse_levantine_add_list_remove():
    r = xi.parse(ADD_AR)
    assert r["op"] == "add" and r["name"] == "مدار" and r["aliases"] == ["Orbit"]
    assert r["openapi_url"] == "https://orbit.example.com/openapi.json" and r["header"] == "X-API-Key"
    assert "محرك التمارين" in r["what"] and "http" not in r["what"]
    assert xi.parse("شو الخدمات الخارجية؟") == {"op": "list"}
    assert xi.parse("شيل الخدمة الخارجية Example") == {"op": "remove", "name": "Example"}
    assert xi.parse("add external service Orbit - the practice engine")["name"] == "Orbit"
    assert xi.parse("في خدمة خارجية اسمها أطلس") ["name"] == "أطلس"
    assert xi.parse("بدي صفحة جديدة للاختبارات") is None and xi.parse("/project status") is None


def test_parse_never_keeps_a_secret():
    r = xi.parse("ضيف خدمة خارجية اسمها مدار، المفتاح: " + FAKE_KEY)
    assert r["secret_cut"] and FAKE_KEY not in json.dumps(r, ensure_ascii=False)


class _Store:
    def __init__(self, doc):
        self.doc = doc

    def install(self, mp):
        mp.setattr(xr, "load", lambda *a, **k: json.loads(json.dumps(self.doc)))
        mp.setattr(xr, "save", lambda t, w, doc: setattr(self, "doc", doc) or True)
        mp.setattr(xr, "refresh", lambda *a, **k: None)
        mp.setattr(xi, "_audit", lambda *a, **k: None)


def test_non_owner_refused_list_for_anyone(monkeypatch):
    st = _Store(_doc())
    st.install(monkeypatch)
    assert "بس صاحب المساحة" in xi.handle("t1", {"id": "u2"}, ADD_AR, is_owner=lambda t, u: False)
    lst = xi.handle("t1", {"id": "u2"}, "شو الخدمات الخارجية؟", is_owner=lambda t, u: False)
    assert "Orbit (مدار)" in lst and "🔎" in lst


def test_continue_answer_confirms_without_notes():
    doc = xi.record_answer(_doc(), "orbit", "كمّل")
    rec = xr.find(doc, "Orbit")
    assert rec["status"] == "confirmed" and not rec["owner"].get("what")
    assert xr.find(xi.record_answer(_doc(), "orbit", "لا، هي مش خدمة خارجية"), "Orbit")["status"] == "dismissed"


@pytest.mark.parametrize("text", ["شو الخدمات الخارجية", "list external services", "what external services do we use"])
def test_list_phrases(text):
    assert xi.parse(text) == {"op": "list"}


@pytest.fixture(autouse=True)
def _owner_chat_minimal_off(monkeypatch):
    """sq-minicard (2026-11-22): these tests pin the previous long intake texts (owner-chat-minimal off)."""
