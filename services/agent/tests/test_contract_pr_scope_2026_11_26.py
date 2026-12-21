"""sq-contracts-noise (2026-11-26, owner 05:22: «ليه لحد الان بيطلعلي رسائل غبية وغريبة بكل PR»).
acmev1#159, v2#42 and acmeapp#156 all carried the same grey «تعذّر التحقق من funnel.service.ts» with an
English body and a 231-row "already in the code" dump. contract-pr-scoped (default on; off = before).
"""
from __future__ import annotations

import re

import pytest

from v2.contracts import base_url as bu
from v2.contracts import clear_verdict as cv
from v2.contracts import pr_scope as ps
from v2.contracts import route_truth as rt
from v2.contracts import typescript as ts


@pytest.fixture(autouse=True)
def _on(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_ROUTE_TRUTH_CACHE", str(tmp_path))


APP = "Acme/acmeapp"
V1 = "Acme/acmev1"
V2 = "Acme/v2"

FUNNEL = (
    "import { environment } from 'src/environments/environment';\n"   # 1
    "export const CREATE_FUNNEL_V1 = '/v1/funnels';\n"                 # 2
    "export class FunnelService {\n"                                   # 3
    "  private base = `${environment.API}${CREATE_FUNNEL_V1}`;\n"   # 4
    "  constructor(private http: HttpClient) {}\n"                     # 5
    "  a(p) { return this.http.post<number>(`${this.base}/from-template`, p); }\n"   # 6
    "  b(p) { return this.http.post<number>(`${this.base}/from-template`, p); }\n"   # 7
    "  c(u) { return this.http.get<any>(u); }\n"                       # 8
    "}\n")
ENV = "export const environment = {\n  API: 'https://v1.acme.test',\n  API2: 'https://v2.acme.test',\n};\n"


def test_added_lines_from_patch():
    assert ps.added_lines("@@ -1,3 +1,4 @@\n a\n+b\n c\n-d\n+e\n") == {2, 4}
    assert ps.added_lines("") == set()


def test_runtime_segments_match_and_all_runtime_paths_are_not_judged():
    assert ps.wild_match("/v2/api/{p}/pricing/{p}/{p}", "/v2/api/course/pricing/{academyid}/{courseid}")
    assert not ps.wild_match("/v2/api/{p}/pricing/{p}", "/v2/api/course/prices/{id}")
    assert ps.all_dynamic("/v2/{p}") and ps.all_dynamic("/v1/{p}{p}")
    assert not ps.all_dynamic("/v2/api/{p}/pricing")
    routes = [{"method": "ANY", "path": "/v2/api/course/pricing/{academyid}/{courseid}"}]
    assert rt._served_methods("/v2/api/{p}/pricing/{p}/{p}", routes) == {"ANY"}


def test_two_identical_calls_on_two_lines_are_not_a_runtime_url():
    assert rt._unmatched_sites([6, 7, 8], {6, 7}) == [8]
    assert rt._unmatched_sites([604, 608], {604, 608}) == []
    facts = rt.extract_facts({"src/app/services/funnel.service.ts": FUNNEL,
                              "src/environments/environment.ts": ENV})
    assert facts["unresolved_lines"].get("src/app/services/funnel.service.ts") == [8]
    assert facts["unresolved"].get("src/app/services/funnel.service.ts") == 1


def _facts(calls=None, routes=None, unres=None, lines=None):
    return {"routes": routes or [], "calls": calls or [], "unresolved": unres or {},
            "unresolved_lines": lines or {}, "file_bases": {}, "config_urls": [], "n_files": 3}


def _world(app_lines, added):
    v1_routes = [{"method": "POST", "path": "/v1/funnels/from-template", "file": "F.cs"}]
    call = {"method": "POST", "path": "/v1/funnels/from-template", "file": "src/f.ts", "line": 6,
            "base": {"url": "https://v1.acme.test", "how": "environment.API"}}
    repos = {APP: _facts([call], unres={"src/f.ts": 1}, lines={"src/f.ts": app_lines}),
             V1: _facts(routes=v1_routes), V2: _facts()}
    names = {APP: "Acme Main App", V1: "Acme Backend V1", V2: "Acme Python Backend V2"}
    changed = {APP: {"src/f.ts"}, V1: {"F.cs"}, V2: {"x.py"}}
    base_calls = {APP: [call], V1: [], V2: []}
    return rt.judge(repos, {APP, V1, V2}, names, changed, {V1: v1_routes}, base_calls,
                    added={APP: {"src/f.ts": added}})


def test_a_runtime_url_the_pr_did_not_add_never_makes_the_check_grey():
    res = _world([120], {6, 7})                     # the dynamic call is on line 120; the PR added 6-7
    assert res["verdict"] == rt.VERIFIED and not res["unknown"]
    assert any(p.get("calls") for p in res["preexisting"])
    for repo in (APP, V1, V2):
        mine = ps.for_repo(res, repo)
        assert mine["verdict"] == rt.VERIFIED and mine.get("no_cross")
        assert ps.title("holds", mine, "ar") == "لا تغيير في الاستدعاءات بين الخدمات"


def test_a_runtime_url_the_pr_added_is_named_only_on_that_pr():
    res = _world([7], {6, 7})
    assert res["verdict"] == rt.UNKNOWN and res["unknown"][0]["line"] == 7
    assert ps.for_repo(res, APP)["verdict"] == rt.UNKNOWN
    assert ps.for_repo(res, V1)["verdict"] == rt.VERIFIED      # v1#159 does not carry the app's unknown
    assert ps.for_repo(res, V2)["verdict"] == rt.VERIFIED


_EN_WORD = re.compile(r"\b[A-Za-z]{3,}\b")


def _no_english(text: str) -> bool:
    prose = re.sub(r"`[^`]*`", "", text).replace("Squad", "")
    return not _EN_WORD.search(prose)


def test_check_text_is_msa_short_and_never_dumps_preexisting_rows():
    res = _world([7], {6, 7})
    res["preexisting"] = ([{"kind": "mismatch", "consumer": APP, "producer": V2, "file": "a.ts", "line": i,
                            "method": "GET", "path": f"/v2/x{i}", "why": "route not served"} for i in range(30)]
                          + [{"kind": "unknown", "repo": APP, "file": "b.ts", "why": "no base address found"}])
    mine = ps.for_repo(res, APP)
    body = ps.summary("unverified", mine, "ar")
    assert _no_english(body) and _no_english(ps.title("unverified", mine, "ar"))
    assert "Route check" not in body and "Already in the code" not in body and "/v2/x" not in body
    assert body.count("\n") <= 4 and "(30)" in body              # one count line, never the list
    assert "src/f.ts:7" in body
    ok = ps.summary("holds", ps.for_repo(_world([120], {6, 7}), V1), "ar")
    assert ok == "لا يغيّر هذا الطلب أي استدعاء بين خدمات المشروع."


def test_a_base_member_of_another_service_file_never_roots_this_files_calls():
    study = ("import { environment } from 'src/environments/environment';\n"
             "export class StudyService {\n  apiUrl = environment.API;\n"
             "  constructor(private http: HttpClient) {}\n"
             "  n(c) { return this.http.get<any>(`${this.apiUrl}/v1/study/nextlecture?courseId=${c}`); }\n}\n")
    snap = ("export class SnapchatCapiService {\n  private API_URL = 'https://tr.snapchat.com/v2/conversion';\n"
            "  constructor(private http: HttpClient) {}\n  s(p) { return this.http.post(this.API_URL, p); }\n}\n")
    files = {"src/app/study.service.ts": study, "src/app/pixels/snapchat-capi.service.ts": snap,
             "src/environments/environment.ts": ENV}
    d = rt._pseudo_diff(files, (".ts",))
    urls = [f.url for f in ts.extract_consumer_facts(d) if f.file_path.endswith("study.service.ts")]
    assert urls and all(not u.startswith("/v2/conversion") for u in urls)
    assert set(bu.shared_base_files(files)) == {"src/environments/environment.ts"}



def test_a_front_prs_broken_call_is_not_the_back_end_prs_failure():
    res = {"verdict": rt.VIOLATED, "checked": 3, "unknown": [], "preexisting": [], "violations": [
        {"consumer": "o/panel", "producer": "o/v1", "file": "a.ts", "line": 3, "method": "GET", "path": "/v1/x",
         "why": "route not served"}]}
    assert ps.for_repo(res, "o/v1")["verdict"] == rt.VERIFIED
    assert ps.for_repo(res, "o/panel")["verdict"] == rt.VIOLATED
    res["violations"][0]["why"] = "route not served (served before this PR)"
    assert ps.for_repo(res, "o/v1")["verdict"] == rt.VIOLATED


def test_a_url_getter_and_a_local_url_resolve_to_route_and_base():
    from v2.contracts import route_targets as tg
    auth = ("import { environment } from 'src/environments/environment';\n"
            "export const TWOFACTOR_CHECK_LOGIN_SOURCE = '/account/2facheck';\n"
            "export class AuthService {\n    baseUrl = environment.baseUrl;\n"
            "    private get twofactorCheckUrl(): string {\n"
            "        return this.baseUrl.replace(/\\/$/, '') + TWOFACTOR_CHECK_LOGIN_SOURCE;\n    }\n"
            "    constructor(private http: HttpClient) {}\n"
            "    login2fa(body: any) {\n"
            "        return this.http.post(this.twofactorCheckUrl, body, { withCredentials: true });\n    }\n}\n")
    metas = ("import { environment } from 'src/environments/environment';\n"
             "export const COURSE_CARD_BY_LINK = '/v1/card/{linkName}';\n"
             "export const r = (route) => {\n    const name = route.x;\n"
             "    const baseUrl = environment.baseUrl.replace(/\\/$/, '');\n"
             "    const url = `${baseUrl}${COURSE_CARD_BY_LINK.replace('{linkName}', encodeURIComponent(name))}`;\n"
             "    return inject(HttpClient).get(url).pipe(x);\n};\n")
    env = "export const environment = {\n  baseUrl: 'https://v1.brand-q.com/',\n};\n"
    facts = rt.extract_facts({"src/app/auth.service.ts": auth, "src/app/metas.ts": metas,
                              "src/environments/environment.prod.ts": env})
    got = {(c["method"], c["path"], (c.get("base") or {}).get("url")) for c in facts["calls"]}
    assert ("POST", "/account/2facheck", "https://v1.brand-q.com/") in got
    assert ("GET", "/v1/card/{linkName}", "https://v1.brand-q.com/") in got
    assert not facts["unresolved"].get("src/app/auth.service.ts")
    assert tg._bare_arg_def("return this.http.get(nope)", "const nope = a;\nconst nope = b;\n") == ""


def test_a_route_verdict_status_in_arabic_stays_re_checkable():
    from v2.contracts import recheck as rc
    red = {"statuses": [{"context": "squadcode/contract-compliance", "state": "failure",
                         "description": ps.title("violated", {}, "ar")}]}
    assert not rc._legacy_blocks(red)
    red["statuses"][0]["description"] = "Contract drift: 2 residual endpoint drift after repair."
    assert rc._legacy_blocks(red)


def test_an_unreadable_repo_is_named_as_squads_miss_never_as_the_prs_call():
    res = {"verdict": rt.UNKNOWN, "checked": 0, "violations": [], "preexisting": [],
           "unknown": [{"repo": "o/Studyportal", "why": "source not readable"}]}
    mine = ps.for_repo(res, "o/Studyportal")
    t, body = ps.title("unverified", mine, "ar"), ps.summary("unverified", mine, "ar")
    assert "Studyportal" in t and "ليس هذا خللًا في الطلب" in t and body.startswith(t[:20])
    assert "1 استدعاءات" not in t and "أضافها هذا الطلب" not in body
    assert ps.title("unverified", {"unknown": [{"why": "no PR head to check"}]}, "ar") == "تعذّر التحقق من استدعاء واحد"
