"""sq-pr159-behaviour (acmev1#159, owner 2026-11-25): Squad's checkers held the test-payments PRs on
false reds — a stale «symptom STILL reproduces» receipt proven on a head that did not build and on the wrong repo,
a journey step failing «HTTP 204» for an expected 200, and «"$.stripe": []» (no allowed value) failing every answer."""
from __future__ import annotations

import pytest

from v2 import repro_reprove as rr
from v2.journey import walk

V1 = "https://github.com/Acme/acmev1/pull/159"
V2 = "https://github.com/Acme/v2/pull/42"
PRS = [{"url": V1, "project_id": "proj_v1"}, {"url": V2, "project_id": "proj_v2"}]
RED = {"action": "repair", "detail": "red->red: symptom STILL reproduces after the change — fix did not work",
       "new_passed": False, "old_passed": False, "reproved_at": 1795606643.0}


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    monkeypatch.setattr(walk, "_flag", lambda name: __import__("os").getenv(name, "on") not in ("off",))


# ── repro receipt: target PR + staleness ─────────────────────────────────
def test_target_pr_is_the_root_cause_project():
    assert rr.target_pr(PRS, "proj_v2")["url"] == V2
    assert rr.target_pr(PRS, "")["url"] == V1          # unknown root cause → the first, as before
    assert rr.target_pr(PRS, "proj_x")["url"] == V1
    assert rr.target_pr([], "proj_v2") == {}


def test_old_receipt_without_head_is_stale_once_a_green_head_is_known():
    an = {"reproduce_verify": dict(RED)}
    assert rr.stale_red(an, {V1: "fba74992ca49"}, V1) is True
    assert rr.stale_red(an, {}, V1) is False            # nothing green to prove on → keep the receipt


def test_receipt_on_the_same_head_is_not_stale():
    an = {"reproduce_verify": {**RED, "pr": V1, "head": "fba74992ca49"}}
    assert rr.stale_red(an, {V1: "fba74992ca49d1"}, V1) is False
    assert rr.stale_red(an, {V1: "0123456789ab"}, V1) is True


def test_receipt_on_another_pr_than_the_root_cause_is_stale():
    an = {"reproduce_verify": {**RED, "pr": V1, "head": "fba74992ca49"}}
    assert rr.stale_red(an, {V1: "fba74992ca49", V2: "e08d5213b0ad"}, V2) is True
    assert rr.stale_red(an, {V1: "fba74992ca49"}, V2) is False   # root PR not green → no proof possible there


@pytest.mark.parametrize("rv", [
    {"action": "skip", "detail": "red->red infra", "new_passed": False},
    {"action": "verified", "new_passed": True},
    {"action": "repair", "detail": "green->green", "new_passed": True},
])
def test_only_a_red_repair_receipt_can_be_stale(rv):
    assert rr.stale_red({"reproduce_verify": rv}, {V1: "fba74992ca49"}, V1) is False


def test_root_project_reads_the_diagnosed_root_cause():
    assert rr.root_project({"data": {"discovery_root_cause": {"project_id": "proj_v2"}}}) == "proj_v2"
    assert rr.root_project({}) == ""
    assert rr.root_project(None) == ""


# ── journey expectations ─────────────────────────────────────────────────
def test_empty_allowed_list_means_the_answer_has_the_field():
    assert walk._match({"stripe": True}, {"$.stripe": []}) is True
    assert walk._match({"paypal": True}, {"$.stripe": []}) is False
    assert walk._match({"paypal": True}, {"!$.stripe": []}) is True
    assert walk._match({"stripe": False}, {"!$.stripe": []}) is False


def test_non_empty_expectations_unchanged():
    assert walk._match({"stripe": True}, {"$.stripe": [True]}) is True
    assert walk._match({"stripe": True}, {"$.stripe": [False]}) is False


def test_204_answers_a_bare_200_step():
    step = {"expect": {"status": [200]}}
    assert walk._expect_status(step, 204) is True
    assert walk._expect_status(step, 200) is True
    assert walk._expect_status(step, 404) is False


@pytest.mark.parametrize("step", [
    {"expect": {"status": [200], "$.total": [0]}},           # an answer field to check → needs a body
    {"expect": {"status": [200]}, "save": {"id": "$.id"}},    # something to save → needs a body
    {"expect": {"status": [200, 400]}},                       # a refusal is accepted too → exact statuses
    {"expect": {"status": [201]}},
])
def test_204_does_not_pass_steps_that_need_an_answer(step):
    assert walk._expect_status(step, 204) is False


# ── a read-only dotnet-ef check that timed out runs once on the bigger box ──
from types import SimpleNamespace  # noqa: E402

from integrations import build_offload as bo  # noqa: E402

EF_CMD = "dotnet ef migrations has-pending-model-changes --project ACA.Data --startup-project ACA.API"


@pytest.mark.parametrize("cmd,ok", [
    (EF_CMD, True),
    ("cd x && dotnet ef migrations list", True),
    ("dotnet ef migrations add Foo --project ACA.Data", False),               # writes files
    ("dotnet ef migrations script A B --idempotent -o out.sql", False),        # writes files
    ("dotnet build ACA.API", False),
])
def test_ef_readonly(cmd, ok):
    assert bo.ef_readonly(cmd) is ok


def _res(timed_out=True, rc=-15):
    return SimpleNamespace(returncode=rc, stdout="Build started...", stderr="", timed_out=timed_out)


def test_ef_timeout_not_offloaded_when_flag_off_or_not_timed_out(monkeypatch, tmp_path):
    monkeypatch.setattr(bo, "enabled", lambda *_a, **_k: True)
    called = []
    runner = lambda *a, **k: called.append(1) or {"ok": True, "returncode": 0}  # noqa: E731
    monkeypatch.setattr(bo, "ef_timeout_on", lambda *_a, **_k: False)
    r1 = _res()
    assert bo.maybe_offload(EF_CMD, str(tmp_path), r1, tenant_id="t", runner=runner) is r1
    monkeypatch.setattr(bo, "ef_timeout_on", lambda *_a, **_k: True)
    r2 = _res(timed_out=False, rc=1)
    assert bo.maybe_offload(EF_CMD, str(tmp_path), r2, tenant_id="t", runner=runner) is r2
    r3 = _res()
    assert bo.maybe_offload("dotnet ef migrations add X", str(tmp_path), r3, tenant_id="t", runner=runner) is r3
    assert called == []


def test_run_script_installs_the_ef_cli_for_ef_commands(tmp_path):
    s = bo.run_script(EF_CMD, {}, [], str(tmp_path))
    assert "dotnet tool install --global dotnet-ef" in s and "$HOME/.dotnet/tools" in s
    assert "dotnet-ef" not in bo.run_script("dotnet build", {}, [], str(tmp_path))


# ── no changed path → the EF project holding the model snapshot, not the first EF csproj ──
def _csproj(path, ef=True, web=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    sdk = "Microsoft.NET.Sdk.Web" if web else "Microsoft.NET.Sdk"
    ref = '<PackageReference Include="Microsoft.EntityFrameworkCore" Version="8.0.0" />' if ef else ""
    path.write_text(f'<Project Sdk="{sdk}"><ItemGroup>{ref}</ItemGroup></Project>')


def test_changed_entity_still_wins(tmp_path):
    from v2 import migration_autogen as ma
    _csproj(tmp_path / "A" / "A.csproj")
    _csproj(tmp_path / "B" / "B.csproj")
    (tmp_path / "B" / "Migrations").mkdir(parents=True)
    (tmp_path / "B" / "Migrations" / "XModelSnapshot.cs").write_text("//")
    assert ma.resolve_ef_projects(str(tmp_path), ["A/Models/Order.cs"])[0] == "A/A.csproj"


# ── a page whose own data call goes to a back end the local copy does not run ──
def test_unserved_api_calls_keeps_only_api_calls():
    blocked = ["https://api2.acme.test/api/statics/products?from_date=x", "https://www.google-analytics.com/g/collect",
               "https://fonts.googleapis.com/css2?family=x", "https://cdn.example.com/lib.js", "https://js.stripe.com/v3/",
               "http://localhost:9000/v1/payments/x", "https://example.com/logo.png"]
    assert walk.unserved_api_calls(blocked) == ["https://api2.acme.test/api/statics/products?from_date=x",
                                                "http://localhost:9000/v1/payments/x"]
    assert walk.unserved_api_calls(None) == []


class _Ctx:
    def __init__(self, found):
        self._found = found

    def controls(self, page, fields, **kw):
        return self._found


def _ui_step():
    return {"kind": "ui", "id": "BR-3-report-filter", "page": "/admin/dashboard/reports",
            "fields": {"test_filter": ["إخفاء التجريبي", "Hide test"]}}


def test_missing_control_behind_an_unserved_api_is_not_checkable(monkeypatch):
    monkeypatch.setattr(walk._rule_ui, "empty_reason", lambda s: "")
    row = {"actor": "owner", "ui_missing": []}
    found = {"test_filter": {"ok": False}, "_unserved": ["https://api2.acme.test/api/statics/products"]}
    r = walk.run_step(_ui_step(), {}, _Ctx(found), row)
    assert r["ok"] is True and r["unreachable"] is True and "not checkable here" in r["detail"]
    assert "api2.acme.test" in r["detail"] and row["ui_missing"] == []


def test_missing_control_without_unserved_api_still_fails(monkeypatch):
    monkeypatch.setattr(walk._rule_ui, "empty_reason", lambda s: "")
    row = {"actor": "owner", "ui_missing": []}
    r = walk.run_step(_ui_step(), {}, _Ctx({"test_filter": {"ok": False}}), row)
    assert r["ok"] is False and "no control" in r["detail"]


def test_found_control_with_unserved_api_passes(monkeypatch):
    monkeypatch.setattr(walk._rule_ui, "empty_reason", lambda s: "")
    row = {"actor": "owner", "ui_missing": []}
    found = {"test_filter": {"ok": True}, "_unserved": ["https://api2.x/api/a"]}
    r = walk.run_step(_ui_step(), {}, _Ctx(found), row)
    assert r["ok"] is True and not r.get("unreachable")


def test_ctx_controls_reads_the_drivers_unserved_calls(monkeypatch):
    # the front's static server answered the v2 call with its index.html (SPA fallback): the driver lists it
    calls = {"blocked": [], "unserved": ["http://127.0.0.1:4300/api/statics/products?page=1"], "found": {}}
    ctx = walk.Ctx.__new__(walk.Ctx)
    ctx._controls, ctx.preview_pages, ctx.guarded_pages = {}, {}, {}
    ctx.browser = lambda req: dict(calls)
    ctx.url_of = lambda app: "http://127.0.0.1:4300"
    ctx.storage_for = lambda actor: []
    res = walk.Ctx.controls(ctx, "/admin/dashboard/reports", {"إخفاء التجريبي": []})
    assert res.get("_unserved") == ["http://127.0.0.1:4300/api/statics/products?page=1"]


def test_vendor_driver_matches_the_browser_service_copy():
    import pathlib
    here = pathlib.Path(__file__).resolve().parents[1]
    vendor = (here / "v2" / "journey" / "journey_flow.vendor").read_text()
    assert "sqj_unserved" in vendor and "unserved=" in vendor
    src = here.parent / "browser" / "journey_flow.py"
    if src.exists():
        assert src.read_text() == vendor


def test_typed_guess_respects_a_route_hint():
    from v2.journey import publish as pub
    assert pub._typed_guess("academyId", "string", "x", "funnel") is None
