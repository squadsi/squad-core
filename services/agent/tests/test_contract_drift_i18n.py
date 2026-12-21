"""contract-drift explanation lines (merge-time RED
alert, per-step note, final summary) in the SESSION language, rendered from
structured facts with localized templates; identifiers verbatim; never run
through the translate / plain-rewrite pipeline again (v2/prelocalized.py).
"""
from __future__ import annotations

import asyncio
import re

import pytest

from v2 import audience as aud
from v2 import language_layer as ll
from v2 import prelocalized as pl
from v2.contracts import drift_explain as dx
from v2.contracts import drift_i18n as di
from v2.contracts import merge_guard as mg


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass


P_SA, P_B2B = "proj_sa", "proj_b2b"
NAMES = {P_SA: "superagent", P_B2B: "b2bService"}
T_B2B, T_SA = "todo_b2b", "todo_sa"
TODO_IDS = [T_B2B, T_SA]
PR_SA = "https://github.com/Example-Academy/superagent/pull/23"
PR_B2B = "https://github.com/Example-Academy/b2bService/pull/44"
PRS = {P_SA: PR_SA, P_B2B: PR_B2B}
EP = "GET /api/short-courses"
POST_EP = "POST /api/courses/{courseId}/generated-content"


def _contract(cid="list_short_courses", method="GET", path="/api/short-courses"):
    return {"id": cid, "type": "http_api", "status": "locked",
            "endpoint": {"path": path, "method": method},
            "producer": {"todo_id": T_B2B, "todo_idx": 0, "project_id": P_B2B},
            "consumers": [{"todo_id": T_SA, "todo_idx": 1, "project_id": P_SA}],
            "response_body": {"type": "array", "items": {"type": "object", "required": ["id", "name"],
                              "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}}


DIFFS = {
    T_SA: {"app/integrations/b2b/client.py": '+LIST = "/api/short-courses"\n+SAVE = "/api/courses/{courseId}/generated-content"\n'},
    T_B2B: {"integrations/urls.py": '+    path("api/short-courses", short_courses_list),\n'},
}

ENV_DETAIL = ("envelope_mismatch GET /api/short-courses: server returns a bare list "
              "(integrations/views.py:42) but the client expects {data,success} "
              "(app/integrations/b2b/client.py:88)")

# one row per template key drift_explain produces (key → (row, method, path))
CASES = {
    "dynamic": ({"reason": "unverifiable", "side": "consumer", "param_only": True}, "GET", "/api/short-courses"),
    "unv_cons": ({"reason": "unverifiable", "side": "consumer", "no_facts": True}, "GET", "/api/short-courses"),
    "unv_cons_nowhere": ({"reason": "unverifiable", "side": "consumer", "no_facts": True}, "GET", "/api/zzz"),
    "unv_prod": ({"reason": "unverifiable", "side": "producer", "no_facts": True}, "GET", "/api/short-courses"),
    "wrong_ep_cons": ({"reason": "wrong_endpoint", "side": "consumer",
                       "emitted_endpoint": ("GET", "/api/shortcourses")}, "GET", "/api/short-courses"),
    "wrong_ep_prod": ({"reason": "wrong_endpoint", "side": "producer",
                       "emitted_endpoint": ("GET", "/api/v2/short-courses")}, "GET", "/api/short-courses"),
    "wrong_ep_none": ({"reason": "wrong_endpoint", "side": "consumer"}, "GET", "/api/short-courses"),
    "field_missing": ({"reason": "field_drift", "side": "producer", "producer_missing": ["name", "price"]},
                      "GET", "/api/short-courses"),
    "field_extra": ({"reason": "field_drift", "side": "consumer", "consumer_undeclared": ["title"],
                     "treaty_fields": ["id", "name"]}, "GET", "/api/short-courses"),
    "no_producer": ({"reason": "no_producer_impl", "side": "producer"}, "GET", "/api/short-courses"),
    "route_not_served": ({"reason": "route_not_served", "side": "producer"}, "GET", "/api/short-courses"),
    "envelope_mismatch": ({"reason": "envelope_mismatch", "detail": ENV_DETAIL}, "GET", "/api/short-courses"),
    "envelope_reads": ({"reason": "envelope_mismatch", "detail": (
        "envelope_mismatch GET /api/short-courses: client reads data,items (app/ui/static/app.js:17) "
        "but the server returns a bare list (integrations/views.py:42)")}, "GET", "/api/short-courses"),
    "request_body_mismatch": ({"reason": "request_body_mismatch", "detail": (
        "request_body_mismatch POST /api/courses/{courseId}/generated-content: server requires "
        "description,info_items (MAS.APII/Controllers/CourseController.cs:51) but the client sends "
        "{title} (app/integrations/b2b/client.py:120)")}, "POST", "/api/courses/{courseId}/generated-content"),
    "request_type": ({"reason": "request_body_mismatch", "detail": (
        "request_body_mismatch POST /api/courses/{courseId}/generated-content: field courseId: server "
        "expects number (MAS.APII/Dto.cs:9) but the client sends boolean (app/x.py:3)")},
        "POST", "/api/courses/{courseId}/generated-content"),
    "request_dropped": ({"reason": "request_body_mismatch", "detail": (
        "request_body_mismatch POST /api/courses/{courseId}/generated-content: the client sends "
        "info_items (app/x.py:30) but the server's request type (MAS.APII/Dto.cs:9) does not declare "
        "it, so the server drops it — the producer change that adds it delivered no diff (its todo "
        "failed)")}, "POST", "/api/courses/{courseId}/generated-content"),
    "wrong_service": ({"reason": "wrong_service", "detail": (
        "wrong_service GET /api/short-courses: client calls GET /api/short-courses on base "
        "'V1_API_URL' (env var) = v1API, which does not serve it; it is served by b2bService "
        "(integrations/views.py:42) - call at app/integrations/b2b/client.py:88")}, "GET", "/api/short-courses"),
    "stale_detail": ({"reason": "stale_contract", "detail": (
        "stale_contract GET /api/short-courses: response server (integrations/views.py:42) and client "
        "(app/x.py:9) both use a bare list; the contract says {data}")}, "GET", "/api/short-courses"),
    "stale_request": ({"reason": "stale_contract", "detail": (
        "stale_contract POST /api/courses/{courseId}/generated-content: request server (Dto.cs:9) and "
        "client (app/x.py:3) agree on {title}; the contract requires description")},
        "POST", "/api/courses/{courseId}/generated-content"),
    "stale_route": ({"reason": "stale_contract", "detail": (
        "stale_contract GET /api/short-courses: producer and consumer (app/x.py:9) both use GET "
        "/api/courses/short; the contract says GET /api/short-courses — the contract is the stale "
        "party (code is consistent); relock it to the built route")}, "GET", "/api/short-courses"),
    "stale": ({"reason": "stale_contract", "emitted_endpoint": ("GET", "/api/courses/short")},
              "GET", "/api/short-courses"),
    "checker_error": ({"reason": "checker_error"}, "GET", "/api/short-courses"),
    "finalize_divergence": ({"reason": "finalize_divergence", "detail": "producer GET /a vs consumer GET /b"},
                            "GET", "/api/short-courses"),
    "producer_unverifiable": ({"reason": "producer_unverifiable"}, "GET", "/api/short-courses"),
    "other": ({"reason": "enforce_crashed"}, "GET", "/api/short-courses"),
}

# identifiers that must survive verbatim in BOTH languages, per case
VERBATIM = {
    "wrong_ep_cons": ["GET /api/shortcourses"], "wrong_ep_prod": ["GET /api/v2/short-courses"],
    "field_missing": ["`name`", "`price`"], "field_extra": ["`title`", "`id`", "`name`"],
    "envelope_mismatch": ["integrations/views.py:42", "app/integrations/b2b/client.py:88", "{data,success}"],
    "envelope_reads": ["`data`", "`items`", "app/ui/static/app.js:17"],
    "request_body_mismatch": ["`description`", "`info_items`", "MAS.APII/Controllers/CourseController.cs:51",
                              "{title}"],
    "request_type": ["`courseId`", "`number`", "`boolean`", "MAS.APII/Dto.cs:9"],
    "request_dropped": ["`info_items`", "app/x.py:30", "MAS.APII/Dto.cs:9"],
    "wrong_service": ["V1_API_URL", "*v1API*", "app/integrations/b2b/client.py:88", "integrations/views.py:42"],
    "stale_detail": ["integrations/views.py:42", "app/x.py:9", "{data}"],
    "stale_request": ["{title}", "`description`", "Dto.cs:9"],
    "stale_route": ["GET /api/courses/short", "app/x.py:9"],
    "stale": ["GET /api/courses/short"],
    "unv_cons": ["app/integrations/b2b/client.py"],
    "finalize_divergence": ["producer GET /a vs consumer GET /b"],
}

_ALLOWED_LATIN = ("merge", "base URL")
_LATIN_RUN = re.compile(r"[A-Za-z']{2,}(?:[\s,;:()/-]+[A-Za-z']{2,}){2,}")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for k in (di.FLAG, mg.FLAG):
        monkeypatch.delenv(k, raising=False)


def _prose(text: str) -> str:
    """Text minus everything that is LEGITIMATELY verbatim (code spans, bold
    names, links, «labels»)."""
    t = re.sub(r"`[^`]*`", " ", text)
    t = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\*[^*\n]+\*", " ", t)
    t = re.sub(r"«[^»]*»", " ", t)
    for w in _ALLOWED_LATIN:
        t = t.replace(w, " ")
    return t


def _assert_arabic(text: str, *, english=()):
    assert re.search(r"[\u0600-\u06FF]", text), text
    leak = _LATIN_RUN.search(_prose(text))
    assert not leak, f"English prose leaked: {leak.group(0)!r} in {text!r}"
    for s in english:
        if s and len(s) > 12:
            assert s not in text, f"English template sentence leaked: {s!r}"


def _build(key):
    row, m, p = CASES[key]
    cid = "list_short_courses" if key == "envelope_mismatch" else "c_" + key
    row = {"contract_id": cid, "treaty_endpoint": (m, p), **row}
    return dx.build(residual=[row], catches=[], contracts=[_contract(cid, m, p)],
                    project_names=NAMES, todo_ids=TODO_IDS, todo_diffs=DIFFS)


def _issue(key):
    items = _build(key)
    assert len(items) == 1 and len(items[0]["issues"]) == 1
    return items[0], items[0]["issues"][0]


def _ctx(keys, level="technical", lang="ar"):
    items = []
    for k in keys:
        items += _build(k)
    return {"items": items, "level": level, "pr_by_project": PRS, "explain": True, "honest": True,
            "lang": lang}


ALL_PROVEN = ["envelope_mismatch", "wrong_ep_cons", "field_missing", "request_body_mismatch", "wrong_service",
              "stale_detail", "no_producer"]


def _plan(keys, project_id=P_SA):
    items = []
    for k in keys:
        items += _build(k)
    compact = mg._compact(items)
    session = {"data": {"contract_verdict": {"spec_id": "spec_x", "verdict": "violated", "items": compact}}}
    return mg.plan(session, PR_SA, project_id)


# ── finalize wiring ───────────────────────────────────────────────────────

def _session(lang):
    return {"id": "s1", "phone": "u", "tenant_id": "t", "channel": "slack",
            "data": {"anchor": {"channel": "slack", "chat_id": "C1", "msg_id": "1.1", "root": "1.1",
                                "lang": lang}}}


def _prepare(monkeypatch, lang):
    from v2 import todo_messages as tm
    notes = []

    async def _att(session, tid, idx, total, note, *, react=True):
        notes.append(note)
        return True
    monkeypatch.setattr(aud, "level_for", lambda *_a, **_k: "technical")
    monkeypatch.setattr(tm, "attention", _att)
    box = {"drift_explained": _ctx(["envelope_mismatch"])["items"]}
    rows = [{"project_id": P_SA, "pr_url": PR_SA}, {"project_id": P_B2B, "pr_url": PR_B2B}]
    ctx = asyncio.run(dx.prepare_finalize(_session(lang), box, rows, TODO_IDS, "spec_x"))
    return ctx, notes
