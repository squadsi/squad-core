"""sq-e2e-followalong r10 (2026-11-19, Alex approved): acmeapp#135 rerun f24 — general fixes, every tenant.
  - a logged-out visitor's page that lands on a shorter address is "the same page" only when the dropped segment is
    the record's FIRST step value; otherwise the front sends new visitors back to the first step (a step guard) —
    said plainly, and the step is checked in the owner's preview (?preview=1); the visual check shoots that address

  - Arabic PR prose: «يبقى مسودة (مسودة)» glosses collapse, «لا يوجد UI للعنصر» → MSA (pr-text-gloss-collapse,
    pr-text-msa-fixups)
Synthetic data only.
"""
from v2 import pr_text_verbatim as pvt
from v2.journey import visual, walk

FIELDS = {"backToAcademy": ["رجوع للأكاديمية"]}


def test_canonical_only_for_the_first_step_value():
    env = {"slug": "s", "checkoutOrder": 0, "thanksOrder": 1}
    firsts = walk.first_values("/f/{slug}/{thanksOrder}", env)
    assert firsts == {"0"}
    assert walk.canonical_redirect("/f/s/1", "http://h/f/s", firsts) == ""
    assert walk.canonical_redirect("/f/s/0", "http://h/f/s", firsts) == "/f/s"
    assert walk.canonical_redirect("/f/s/0", "http://h/f/s") == "/f/s"          # literal /0 (r8) still canonical
    assert walk.first_step_redirect("/f/s/1", "http://h/f/s") == "/f/s"
    assert walk.first_step_redirect("/f/s/1", "http://h/login") == ""
    assert walk.first_values("/f/{slug}/{order}", {"order": 2, "stepOrder": 1, "pageOrder": 3}) == {"1"}
    assert walk.first_values("/f/{slug}/2", {}) is None
    assert walk.preview_address("/f/s/1") == "/f/s/1?preview=1"
    assert walk.preview_address("/f/s/1?x=y") == "/f/s/1?x=y&preview=1"


def _browser(calls, *, preview_ok=True):
    def browser(req):
        calls.append(req)
        if req["op"] == "controls" and "preview=1" in req["page"]:
            if preview_ok:
                return {"found": {"backToAcademy": {"ok": True, "how": "button"}}, "url": "http://h" + req["page"]}
            return {"found": {}, "redirected": "http://h/f/s", "error": "redirected"}
        if req["op"] == "controls":
            return {"found": {}, "redirected": "http://h/f/s", "error": "the owner page redirected to /f/s"}
        if req["op"] == "walk":
            return {"reached": True, "goal_hit": "thankyou", "log": ["#0 thankyou reached"]}
        return {}
    return browser


def test_step_guard_checks_the_later_step_in_the_owner_preview():
    calls = []
    c = walk.Ctx(api_url="http://x", front_url="http://h", browser=_browser(calls), storage=[{"key": "t", "value": "v"}])
    row = walk.run_row({"id": "v", "actor": "visitor", "steps": [
        {"kind": "ui", "id": "BR-1", "page": "/f/{slug}/{thanksOrder}", "fields": FIELDS},
        {"kind": "walk", "id": "w", "start": "/f/{slug}/{thanksOrder}", "goal": ["thankyou"]}]}, None, c,
        inherited={"slug": "s", "checkoutOrder": 0, "thanksOrder": 1})
    assert row["ok"], row
    s0, s1 = row["steps"]
    assert "the front sends new visitors to the first step (/f/s)" in s0["detail"]
    assert "owner's preview /f/s/1?preview=1" in s0["detail"] and "own address" not in s0["detail"]
    assert s0["page"] == "/f/s/1?preview=1"
    pv = [q for q in calls if q["op"] == "controls" and "preview" in q["page"]][0]
    assert pv["storage"] == [{"key": "t", "value": "v"}]                       # checked as the owner
    walk_req = [q for q in calls if q["op"] == "walk"][0]
    assert walk_req["start"] == "/f/s/1?preview=1" and "owner's preview" in s1["detail"]
    # the visual check opens the thank-you step at its preview address, not the first step
    vis = visual.visited_paths([row], "http://h")
    assert "/f/s/1?preview=1" in vis


def test_step_guard_without_preview_is_reported_plainly_not_as_a_failure():
    calls = []
    c = walk.Ctx(api_url="http://x", front_url="http://h", browser=_browser(calls, preview_ok=False))
    row = walk.run_row({"id": "v", "actor": "visitor", "steps": [
        {"kind": "ui", "id": "BR-1", "page": "/f/{slug}/{thanksOrder}", "fields": FIELDS},
        {"kind": "walk", "id": "w", "start": "/f/{slug}/{thanksOrder}", "goal": ["thankyou"]}]}, None, c,
        inherited={"slug": "s", "checkoutOrder": 0, "thanksOrder": 1})
    s0 = row["steps"][0]
    assert s0.get("unreachable") and "the front sends new visitors to the first step (/f/s)" in s0["detail"]
    assert "a product behaviour" in s0["detail"] and "redirected a logged-out visitor" not in s0["detail"]
    assert row["steps"][1].get("unreachable") and not [q for q in calls if q["op"] == "walk"]
    assert not row["ok"] and "first step" in row["reason"]                     # nothing was proven


def test_visual_shoots_the_preview_address(tmp_path):
    app = tmp_path / "src" / "app"
    app.mkdir(parents=True)
    (app / "app.routes.ts").write_text(
        "import { RunnerComponent } from './runner.component';\n"
        "export const routes = [{ path: 'f/:slug/:order', component: RunnerComponent }];\n")
    (app / "runner.component.ts").write_text("@Component({selector: 'app-runner'}) export class RunnerComponent {}\n")
    aff = visual.affected_routes(str(tmp_path), [{"path": "src/app/runner.component.ts", "patch": "+x"}],
                                 visited=["/f/s/1?preview=1", "/f/s"])
    assert [r["path"] for r in aff["routes"]] == ["/f/s/1?preview=1"], aff


def test_arabic_hold_leftovers_and_gloss_collapse():
    s = ('طلب الدمج `acmeapp#135` يبقى مسودة (مسودة) لأن رحلة مستخدم فشلت: لا يوجد UI للعنصر "رجوع للأكاديمية" '
         '(فُتحت على العنوان /f/x (عنوان الصفحة الخاص بهذا السجل))')
    out = pvt.msa_terms(s)
    assert "مسودة (مسودة)" not in out and "يبقى مسودة لأن" in out
    assert "UI" not in out and 'لا يوجد عنصر تحكم في الواجهة لـ "رجوع للأكاديمية"' in out
    assert "(عنوان الصفحة الخاص بهذا السجل)" in out                         # a real parenthesis stays
    assert pvt.msa_terms("قم ببناء الواجهة الأمامية (الأمام النهاية) ونشرها") == "قم ببناء الواجهة الأمامية ونشرها"
    assert pvt.msa_terms("ينتقل إلى الجذر (الجذر) لموقع") == "ينتقل إلى الجذر لموقع"
    assert pvt.msa_terms("في القمع (الصفحة الأولى)") == "في القمع (الصفحة الأولى)"
    assert pvt.msa_terms("`code (الجذر)` الجذر") == "`code (الجذر)` الجذر"
