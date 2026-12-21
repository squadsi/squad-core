"""sq-e2e-followalong r12 (2026-11-19, Alex approved): acmeapp#135 rerun f25 on ed8c521f - general fixes, every tenant.
  - a visitor walk from a record's first step that gets stuck, when a later step of the same journey opens the
    record's later step directly, went through the earlier steps (a checkout the local copy cannot pay) - not
    counted, said plainly; the later step is the check
  - the visual check shoots a page the front sends back to the first step once more in the owner's preview, and an
    owner-preview address is shot logged in
  - Arabic PR prose: «…» labels stay verbatim, «(CI يعمل», «فحص إصدار تحقق», «migrations»
Synthetic data only.
"""
import asyncio

from v2 import pr_text_verbatim as pvt
from v2.journey import visual, walk

FIELDS = {"backToAcademy": ["Back"]}
ENV = {"slug": "s", "checkoutOrder": 0, "thanksOrder": 1}


def _browser(calls, *, preview_ok=True):
    def browser(req):
        calls.append(req)
        if req["op"] == "controls" and "preview=1" in req["page"]:
            if preview_ok:
                return {"found": {"backToAcademy": {"ok": True, "how": "button"}}}
            return {"found": {}, "redirected": "http://h/f/s", "error": "redirected"}
        if req["op"] == "controls":
            return {"found": {}, "redirected": "http://h/f/s", "error": "redirected"}
        if req["op"] == "walk" and "preview=1" in req["start"]:
            return {"reached": True, "goal_hit": "home", "log": ["#0 click «Back»"]}
        if req["op"] == "walk":
            return {"reached": False, "result": "stuck", "log": ["#0 click «Pay»", "#1 nothing happened"]}
        return {}
    return browser


def _journey():
    return {"id": "v", "actor": "visitor", "steps": [
        {"kind": "walk", "id": "BR-1-reach", "start": "/f/{slug}", "goal": ["thank"]},
        {"kind": "ui", "id": "BR-1", "page": "/f/{slug}/{thanksOrder}", "fields": FIELDS},
        {"kind": "walk", "id": "BR-1-back", "start": "/f/{slug}/{thanksOrder}", "goal": ["home"]}]}


def test_walk_through_earlier_steps_is_not_counted_when_the_later_step_is_checked():
    calls = []
    c = walk.Ctx(api_url="http://x", front_url="http://h", browser=_browser(calls), storage=[{"k": "v"}])
    row = walk.run_row(_journey(), None, c, inherited=ENV)
    assert row["ok"], row
    s0, s1, s2 = row["steps"]
    assert s0.get("unreachable") and "walk from /f/s not counted" in s0["detail"]
    assert "reaches /f/s/1 only by finishing the steps before it" in s0["detail"] and "«Pay»" in s0["detail"]
    assert s1["ok"] and s1["page"] == "/f/s/1?preview=1" and s2["ok"] and not s2.get("unreachable")


def test_a_real_stuck_walk_still_fails():
    calls = []
    c = walk.Ctx(api_url="http://x", front_url="http://h", browser=_browser(calls))
    j = {"id": "v", "actor": "visitor", "steps": [{"kind": "walk", "id": "w", "start": "/f/{slug}", "goal": ["x"]},
                                                  {"kind": "ui", "id": "u", "page": "/about", "fields": FIELDS}]}
    row = walk.run_row(j, None, c, inherited=ENV)
    assert not row["ok"] and row["failed_step"] == "w" and row["reason"].startswith("stuck")
    assert walk.later_step_page("/f/s", [{"kind": "ui", "page": "/f/{slug}/{nope}"}], ENV) == ""
    assert walk.later_step_page("/", [{"kind": "ui", "page": "/f/s/1"}], ENV) == ""
    assert walk.later_step_page("/f/s", [{"kind": "api", "path": "/f/s/1"}], ENV) == ""


class _Runner:
    def __init__(self):
        self.reqs = []

    def browser(self, req):
        self.reqs.append(req)
        return {"shots": [{"path": p["path"], "viewport": "desktop", "file": "a.png"} for p in req["pages"]]}


def test_visual_preview_retry_for_a_first_step_redirect():
    r = _Runner()
    req = {"op": "shots", "pages": [{"path": "/f/s/1", "auth": False}, {"path": "/f/s/0", "auth": False}],
           "storage": [{"k": "v"}]}
    res = {"shots": [{"path": "/f/s/1", "viewport": "desktop", "redirected": "http://h/f/s"},
                     {"path": "/f/s/0", "viewport": "desktop", "redirected": "http://h/f/s"}]}
    out = asyncio.run(walk.preview_retry(r, req, res))
    assert r.reqs[0]["pages"] == [{"path": "/f/s/1?preview=1", "auth": True}]       # /0 is its own address
    got = {s["path"]: s for s in out["shots"]}
    assert got["/f/s/1"]["preview"] == "/f/s/1?preview=1" and not got["/f/s/1"].get("redirected")
    assert got["/f/s/0"]["redirected"]
    assert asyncio.run(walk.preview_retry(r, {**req, "storage": []}, res)) == res        # no owner login: as was


def test_visual_preview_address_is_shot_logged_in(tmp_path):
    app = tmp_path / "src" / "app"
    app.mkdir(parents=True)
    (app / "app.routes.ts").write_text(
        "import { RunnerComponent } from './runner.component';\n"
        "export const routes = [{ path: 'f/:slug/:order', component: RunnerComponent }];\n")
    (app / "runner.component.ts").write_text("@Component({selector: 'app-runner'}) export class RunnerComponent {}\n")
    aff = visual.affected_routes(str(tmp_path), [{"path": "src/app/runner.component.ts", "patch": "+x"}],
                                 visited=["/f/s/1?preview=1"])
    assert aff["routes"][0]["path"] == "/f/s/1?preview=1" and aff["routes"][0]["auth"] is True


def test_labels_stay_verbatim_and_msa_leftovers():
    en = "stuck: #0 click «Got it» → #1 click «Hide»"
    assert pvt.restore_quotes(en, "متوقف: #0 النقر على «فهمت it» ← #1 النقر على «إخفاء»") == \
        "متوقف: #0 النقر على «Got it» ← #1 النقر على «Hide»"
    assert pvt.restore_quotes(en, "متوقف «فقط واحد»") == "متوقف «فقط واحد»"              # counts differ: as is
    out = pvt.msa_terms("فحص **إصدار تحقق** معطّل (CI يعمل فقط على main) ولا حاجة إلى migrations")
    assert "فحص البناء معطّل" in out and "(التكامل المستمر يعمل" in out
    assert "ملفات تغيير قاعدة البيانات" in out and "migrations" not in out


def test_translate_keeps_labels(monkeypatch):
    async def tr(en, lang):
        return "متوقف: النقر على «فهمت - فهمت it» ثم «إخفاء»"
    out = asyncio.run(pvt.translate_verbatim("stuck: click «فهمت - Got it» then «Hide»", "ar", translate=tr))
    assert "«فهمت - Got it»" in out and "«Hide»" in out


def test_ui_step_finds_a_button_or_link_by_its_text_and_vendor_in_sync():
    # r12 f26: «رجوع للأكاديمية» is a <button>; the ui check looked at form controls only. Proven in headless
    # chromium on a synthetic page: email → name (input); backToAcademy → action «رجوع للأكاديمية» (button);
    # a hidden button and an absent field stay "no rendered control".
    import pathlib
    here = pathlib.Path(__file__).resolve().parents[1]
    vend = (here / "v2/journey/journey_flow.vendor").read_text()
    assert "action «" in vend and "a[href]" in vend and "only when no form control matched" in vend
    br = here.parent / "browser" / "journey_flow.py"
    if br.exists():
        assert br.read_text() == vend
