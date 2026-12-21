"""sq-e2e-followalong r14 (acmeapp#135 f28 on aa6561ed): the visitor's BR-1 ui step came with "fields": {} and
passed "controls found" without checking the «رجوع للأكاديمية» button. A ui step bound to a rule / criterion now always
names a control: filled from the visible strings the PR adds (i18n ar.json / en.json, template text), else sent back
for repair, and the walk never passes it empty. journey-rule-ui-controls (default on)."""
from v2.journey import rule_ui, spec, walk

# the PR's own patches (trimmed)
CHANGES = [{"repo": "Acme/acmeapp", "files": [
    {"path": "src/app/views/public/funnel-runner/thank-you-pane/thank-you-pane.component.html", "status": "modified",
     "patch": "@@ -97,5 +97,12 @@\n       </div>\n+\n+    <!-- Back to academy (always visible) -->\n"
              "+    <div class=\"back-to-academy tw-flex\">\n+      <app-button variant=\"secondary\" (clicked)=\"backToAcademy()\">\n"
              "+        {{ 'FUNNEL_RUNNER.BACK_TO_ACADEMY' | translate }}\n+      </app-button>\n+    </div>\n   </div>"},
    {"path": "src/app/views/public/funnel-runner/thank-you-pane/thank-you-pane.component.ts", "status": "modified",
     "patch": "+  backToAcademy(): void {\n+    window.location.href = '/';\n+  }"},
    {"path": "src/assets/i18n/ar.json", "status": "modified",
     "patch": "@@ -144,6 +144,7 @@\n   \"FUNNEL_RUNNER\": {\n+    \"BACK_TO_ACADEMY\": \"رجوع للأكاديمية\",\n     \"DEFAULT_NEXT\": \"التالي\","},
    {"path": "src/assets/i18n/en.json", "status": "modified",
     "patch": "@@ -144,6 +144,7 @@\n   \"FUNNEL_RUNNER\": {\n+    \"BACK_TO_ACADEMY\": \"Back to academy\",\n     \"DEFAULT_NEXT\": \"Next\","},
]}]
GOALS = ["RULE BR-1 (must): يظهر في صفحة الشكر في القمع زر «رجوع للأكاديمية» دائمًا"]
F28_SPEC = {"journeys": [{"id": "visitor-thanks-back-button", "actor": "visitor", "steps": [
    {"kind": "walk", "id": "reach-thanks-page", "start": "/f/{slug}"},
    {"kind": "ui", "id": "BR-1-back-to-academy-button", "page": "/f/{slug}/{thankOrder}", "fields": {}},
    {"kind": "ui", "id": "BR-1-academy-home-opens", "page": "/", "fields": {}},
    {"kind": "ui", "id": "home-page", "page": "/", "fields": {}}]}]}


def test_added_labels_from_the_prs_i18n_and_template():
    labels = rule_ui.added_labels(CHANGES)
    assert {"text": "رجوع للأكاديمية", "lang": "ar", "key": "BACK_TO_ACADEMY", "rendered": True} in labels
    assert {"text": "Back to academy", "lang": "en", "key": "BACK_TO_ACADEMY", "rendered": True} in labels
    assert not any("backToAcademy" in x["text"] or "Back to academy (always" in x["text"] for x in labels)


def test_plain_template_text_and_removed_files():
    ch = [{"files": [{"path": "web/Thanks.tsx", "status": "modified", "patch": "+  <button>Return home</button>"},
                     {"path": "src/locales/ar.json", "status": "removed", "patch": "+  \"X\": \"قديم\""}]}]
    assert [x["text"] for x in rule_ui.added_labels(ch)] == ["Return home"]
    assert rule_ui.added_labels(None) == [] and rule_ui.added_labels([{"files": [{"path": None}]}]) == []


def test_rule_id():
    assert rule_ui.rule_id({"id": "BR-1-back-to-academy-button"}) == "BR-1"
    assert rule_ui.rule_id({"id": "ac2-x"}) == "AC2"
    assert rule_ui.rule_id({"id": "home-page"}) == ""
    assert rule_ui.rule_id({"id": "x", "rule": "BR-3"}) == "BR-3"
    assert rule_ui.rule_id({"id": "BRAND-page"}) == ""


def test_fill_gives_the_f28_rule_steps_the_added_label():
    out = rule_ui.fill(F28_SPEC, rule_ui.added_labels(CHANGES), GOALS)
    st = out["journeys"][0]["steps"]
    assert st[1]["fields"] == {"رجوع للأكاديمية": ["Back to academy"]} and st[1]["fields_any"] is True
    assert st[1]["fields_from"] == "pr_diff"
    assert st[3]["fields"] == {}                  # not rule-bound: untouched
    assert F28_SPEC["journeys"][0]["steps"][1]["fields"] == {}      # input not mutated
    assert rule_ui.problems(out) == []


def test_fill_only_on_pages_the_change_touches():
    ok = (lambda pg, app: spec._page_changed(pg, app, ["/f/:slug", "/f/:slug/:order"]))
    out = rule_ui.fill(F28_SPEC, rule_ui.added_labels(CHANGES), GOALS, page_ok=ok)
    st = out["journeys"][0]["steps"]
    assert st[1]["fields"] == {"رجوع للأكاديمية": ["Back to academy"]}
    assert st[2]["fields"] == {}                  # BR-1 step on "/" (untouched page): not filled → repair / fail
    probs = rule_ui.problems(out, rule_ui.added_labels(CHANGES))
    assert len(probs) == 1 and "BR-1-academy-home-opens" in probs[0] and "«رجوع للأكاديمية»" in probs[0]


def test_model_fields_are_kept():
    s = {"journeys": [{"id": "j", "steps": [{"kind": "ui", "id": "BR-1-x", "page": "/p", "fields": {"title": ["T"]}}]}]}
    assert rule_ui.fill(s, rule_ui.added_labels(CHANGES), GOALS) == s


def test_no_labels_means_repair_problem():
    out = rule_ui.fill(F28_SPEC, [], GOALS)
    probs = rule_ui.problems(out)
    assert len(probs) == 2 and probs[0].startswith("visitor-thanks-back-button/BR-1-back-to-academy-button:")
    assert rule_ui.EMPTY in probs[0]


def test_pick_prefers_rule_text_match():
    labels = [{"text": "التالي", "lang": "ar", "key": "NEXT", "rendered": True},
              {"text": "رجوع للأكاديمية", "lang": "ar", "key": "B", "rendered": False}]
    assert [x["text"] for x in rule_ui.pick(labels, GOALS[0])] == ["رجوع للأكاديمية"]
    assert [x["text"] for x in rule_ui.pick(labels, "nothing in common")] == ["التالي"]


class _Ctx:
    def __init__(self, found):
        self._found = found
        self.calls = []

    def controls(self, page, fields, **kw):
        self.calls.append(fields)
        return {f: {"ok": f in self._found} for f in fields}


def _row():
    return {"actor": "visitor", "ui_missing": []}


def test_walk_never_passes_an_empty_rule_ui_step(monkeypatch):
    monkeypatch.setattr(rule_ui, "enabled", lambda: True)
    ctx = _Ctx(set())
    r = walk.run_step({"kind": "ui", "id": "BR-1-back", "page": "/f/s/1", "fields": {}}, {}, ctx, _row())
    assert r["ok"] is False and rule_ui.EMPTY in r["detail"] and ctx.calls == []
    r = walk.run_step({"kind": "ui", "id": "home", "page": "/", "fields": {}}, {}, _Ctx(set()), _row())
    assert r["ok"] is True                         # not rule-bound: as before


def test_flag_off_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(rule_ui, "enabled", lambda: False)
    r = walk.run_step({"kind": "ui", "id": "BR-1-back", "page": "/f/s/1", "fields": {}}, {}, _Ctx(set()), _row())
    assert r["ok"] is True


def test_walk_any_of_for_diff_filled_fields(monkeypatch):
    monkeypatch.setattr(rule_ui, "enabled", lambda: True)
    st = {"kind": "ui", "id": "BR-1-back", "page": "/f/s/1", "fields_any": True, "fields_from": "pr_diff",
          "fields": {"رجوع للأكاديمية": ["Back to academy"], "التالي": []}}
    r = walk.run_step(st, {}, _Ctx({"رجوع للأكاديمية"}), _row())
    assert r["ok"] is True and "«رجوع للأكاديمية»" in r["detail"]
    r = walk.run_step(st, {}, _Ctx(set()), _row())
    assert r["ok"] is False and "no control" in r["detail"]


def test_derive_fills_and_keeps_the_journey(monkeypatch):
    monkeypatch.setattr(rule_ui, "enabled", lambda: True)
    calls = []

    def llm(system, user):
        calls.append(user)
        return {"journeys": [{"id": "v", "actor": "visitor", "steps": [
            {"kind": "ui", "id": "BR-1-back", "page": "/f/{slug}", "fields": {}}]}]}
    recipe = {"front": {"routes": ["f/:slug"]}}
    out = spec.derive(GOALS, "زيد زر رجوع للأكاديمية", recipe, [], llm=llm, setup_rules=False, strict=False,
                      publish_rule=False, added_labels=rule_ui.added_labels(CHANGES), changed_pages=["/f/:slug"])
    assert out["journeys"][0]["steps"][0]["fields"] == {"رجوع للأكاديمية": ["Back to academy"]}
    assert len(calls) == 1 and "added_labels" in calls[0]


def test_derive_without_labels_sends_back_then_keeps_journey(monkeypatch):
    monkeypatch.setattr(rule_ui, "enabled", lambda: True)
    calls = []

    def llm(system, user):
        calls.append(user)
        return {"journeys": [{"id": "v", "actor": "visitor", "steps": [
            {"kind": "ui", "id": "BR-1-back", "page": "/f/{slug}", "fields": {}}]}]}
    out = spec.derive(GOALS, "x", {"front": {"routes": ["f/:slug"]}}, [], llm=llm, setup_rules=False, strict=False,
                      publish_rule=False)
    assert len(calls) == 2 and rule_ui.EMPTY in calls[1]
    assert out["journeys"] and any(rule_ui.EMPTY in p for p in out["problems"])
