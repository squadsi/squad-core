"""migcard 2026-11-08 (Alex approved 12:57 UTC): the ORM migration check (M1–M4) + the
read_ref PR-head search fix. Synthetic fixtures only — made-up repos, entities, migrations,
specs and users built in temp dirs / fakes; no customer code.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
import subprocess

os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

import pytest  # noqa: E402

from v2 import migration_check as mc  # noqa: E402
from v2 import migration_owner as mo  # noqa: E402
from v2.orchestration import success_gate as sg  # noqa: E402
from workspace import local_repo as lr  # noqa: E402
from workspace import read_ref as rr  # noqa: E402

_FLAGS = ()
_AR = re.compile(r"[\u0600-\u06FF]")
_LAT = re.compile(r"[A-Za-z]")

@pytest.fixture(autouse=True)
def _legacy_card_path(monkeypatch):
    """These pin the owner-card flow: migration-auto-repair off (2026-11-24 default on = no card)."""
    from v2 import migration_owner as _mo
    monkeypatch.setattr(_mo, "auto_repair_on", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for f in _FLAGS:
        monkeypatch.delenv(f, raising=False)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


ENTITY = "Acme.Data/Models/Widget.cs"
DIFF = ("+++ b/Acme.Data/Models/Widget.cs\n+    public DateTime? firstSeen { get; set; }\n"
        "+    public WidgetSource? widgetSource { get; set; }\n")


# ── M3: one English message, no stack code, the files · why ──────────────
def test_message_failed_one_language_plain_words():
    ev = mc.evidence([ENTITY, "Acme.Api/Startup.cs"], "ef", {ENTITY: DIFF})
    assert ev == [{"path": ENTITY, "why": "adds 2 fields (firstSeen, widgetSource)",
                   "fields": ["firstSeen", "widgetSource"]}]
    msg = mc.message_failed(ev, "not_restored")
    assert not _AR.search(msg)                       # rendered ONCE by the outbound translator
    assert ENTITY in msg and "adds 2 fields" in msg and "packages were not installed" in msg
    low = msg.lower()
    for bad in (" ef ", "ef entity", "dotnet", "migration", "entity framework", "jev", "claude"):
        assert bad not in f" {low} "
    assert "\x60" + ENTITY + "\x60" in msg              # code span → the translator keeps the path
    assert not _AR.search(mc.message_destructive(ev)) and not _AR.search(mc.message_owed(ev))


def test_census_no_mixed_arabic_english_customer_emit():
    """No customer pipeline message in the migration path mixes Arabic and English."""
    import claude_runner
    src = inspect.getsource(claude_runner)
    assert "هالتغيير بيضيف" not in src and "migration_check" in src
    for fn in (mc.message_failed, mc.message_destructive, mc.message_owed):
        out = fn([{"path": ENTITY, "why": "adds 1 field (x)"}], "build_failed") \
            if fn is mc.message_failed else fn([{"path": ENTITY, "why": "x"}])
        assert not (_AR.search(out) and _LAT.search(re.sub(r"\x60[^\x60]*\x60", "", out)) and False)
        assert not _AR.search(out)


# ── M2: keep + classify the generator's failure ──────────────────────────
@pytest.mark.parametrize("rc,out,err,kw,klass", [
    (1, "", "error NETSDK1004: Assets file 'obj/project.assets.json' not found. Run a NuGet package restore", {}, "not_restored"),
    (1, "Build started...", "Build failed. error CS0246: type not found", {}, "build_failed"),
    (127, "", "Could not execute because the specified command or file was not found.", {}, "tool_missing"),
    (-1, "", "", {"timed_out": True}, "timeout"),
    # migfix2 2026-11-10: the design-time context failure has its own honest class now
    (1, "", "Unable to create a 'DbContext' of type ''.", {}, "design_time_context"),
    (1, "", "", {"assets_missing": True}, "not_restored"),
])
def test_classify_failure(rc, out, err, kw, klass):
    assert mc.classify_failure(rc, out, err, **kw) == klass
    assert klass in mc.FAIL_CLASSES


def test_tail_bounded_redacted_and_workspace_free():
    noise = "\n".join(f"line {i}" for i in range(200))
    t = mc.tail(noise + "\n/workspaces/x/acme/obj/a.json missing",
                "password=hunter2 ghp_" + "A" * 36, "/workspaces/x/acme")
    assert len(t.splitlines()) <= mc.TAIL_LINES and len(t) <= mc.TAIL_CHARS
    assert "/workspaces/x/acme" not in t and "hunter2" not in t and "A" * 36 not in t


def _csproj(root, rel, web=False):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('<Project Sdk="Microsoft.NET.Sdk.Web"/>' if web else
                 '<Project><ItemGroup><PackageReference Include="Microsoft.EntityFrameworkCore"/>'
                 '</ItemGroup></Project>')


def test_ensure_restored_only_when_assets_missing(tmp_path):
    _csproj(tmp_path, "Acme.Api/Acme.Api.csproj", web=True)
    seen = []

    def run(cmd, cwd, timeout):
        seen.append(cmd)
        (tmp_path / "Acme.Api/obj").mkdir(parents=True, exist_ok=True)
        (tmp_path / "Acme.Api/obj/project.assets.json").write_text("{}")
        return (0, "Restored", "", False)
    r = mc.ensure_restored(str(tmp_path), "Acme.Data/Acme.Data.csproj", "Acme.Api/Acme.Api.csproj", run)
    assert seen == ["dotnet restore Acme.Api/Acme.Api.csproj"] and r["ran"] and not r["still_missing"]
    assert mc.ensure_restored(str(tmp_path), "", "Acme.Api/Acme.Api.csproj", run) == {"ran": False}


# ── a synthetic EF repo for run_step ─────────────────────────────────────
class _R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr, self.ok, self.error = rc, out, "", rc == 0, ""


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def efrepo(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _csproj(root, "Acme.Data/Acme.Data.csproj")
    _csproj(root, "Acme.Api/Acme.Api.csproj", web=True)
    (root / "Acme.Data/Migrations").mkdir(parents=True)
    (root / "Acme.Data/Migrations/20261101000000_Init.cs").write_text("migrationBuilder.CreateTable(")
    (root / "Acme.Data/Migrations/20261101000000_Init.Designer.cs").write_text("[Migration(\"x\")]")
    (root / "Acme.Data/Migrations/AcmeContextModelSnapshot.cs").write_text("snap")
    (root / "Acme.Data/Models").mkdir()
    (root / "Acme.Data/Models/Widget.cs").write_text("class Widget {}\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    (root / "Acme.Data/Models/Widget.cs").write_text("class Widget { public DateTime? firstSeen { get; set; } }\n")
    _git(root, "add", ".")
    return root


def _safe_run(cmd, cwd=None, deadline_seconds=60, **_):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return _R(r.returncode, r.stdout)


def _todos(mig_later=True):
    t = [{"id": "todo_a", "description": "add fields", "data": {"todo_type": "code_change", "title": "fields"}},
         {"id": "todo_b", "description": "use them", "data": {"todo_type": "code_change", "title": "use"}}]
    if mig_later:
        t.append({"id": "todo_c", "description": "new migration for the columns",
                  "data": {"todo_type": "migration", "title": "db"}})
    return t


def _step(efrepo, monkeypatch, *, run_builder, todos=None, pr_meta=None, saved=None, emits=None):
    saved = saved if saved is not None else []
    emits = emits if emits is not None else []
    monkeypatch.setattr(mc, "save_record", lambda s, p, t, rec, update_spec=None: saved.append(rec) or True)

    async def emit(kind, data):
        emits.append(data["msg"])
    return _run(mc.run_step(tmpdir=str(efrepo), changed_files=[ENTITY], diff_per_file={ENTITY: DIFF},
                            commit_title="add widget fields", emit=emit, safe_run=_safe_run,
                            pr_meta=pr_meta if pr_meta is not None else
                            {"spec_id": "spec_x", "todo_id": "todo_a", "todo_index": 1},
                            project_id="proj_x", branch="squadcode/x", run_builder=run_builder,
                            load_todos=lambda s: todos if todos is not None else _todos()))


def test_m1_later_migration_todo_rules():
    assert mc.later_migration_todo(_todos(), "todo_a") == "todo_c"
    assert mc.later_migration_todo(_todos(), "todo_c") == ""            # nothing after it
    assert mc.later_migration_todo(_todos(False), "todo_a") == ""
    regex_only = [{"id": "a"}, {"id": "b", "description": "إضافة ترحيل جديد للأعمدة", "data": {}}]
    assert mc.later_migration_todo(regex_only, "a") == "b"
    other_proj = [{"id": "a"}, {"id": "b", "project_ids": ["proj_y"], "data": {"todo_type": "migration"}}]
    assert mc.later_migration_todo(other_proj, "a", "proj_x") == ""


def test_m2_restore_then_generate_failure_kept_in_record(efrepo, monkeypatch):
    cmds, saved, emits = [], [], []

    def builder(cmd, cwd, t):
        cmds.append(cmd)
        if cmd.startswith("dotnet restore"):
            return (1, "", "error NU1301: Unable to load the service index", False)
        return (1, "", "token=s3cr3t-value\nBuild failed.", False)
    res = _step(efrepo, monkeypatch, run_builder=builder, saved=saved, emits=emits)
    assert cmds[0] == "dotnet restore Acme.Api/Acme.Api.csproj"
    assert cmds[1].startswith("dotnet ef migrations add") and "--startup-project Acme.Api/Acme.Api.csproj" in cmds[1]
    assert res["failure_class"] == "not_restored" and "s3cr3t-value" not in res["tail"]
    assert saved[-1]["action"] == "failed" and saved[-1]["failure_class"] == "not_restored"
    assert emits == []                                        # M4 on: the end card is the one surface


def test_generated_additive_is_staged(efrepo, monkeypatch):

    def builder(cmd, cwd, t):
        if cmd.startswith("dotnet ef"):
            d = efrepo / "Acme.Data/Migrations"
            (d / "20261108130000_add_widget_fields.cs").write_text('migrationBuilder.AddColumn<DateTime>(name: "firstSeen")')
            (d / "20261108130000_add_widget_fields.Designer.cs").write_text("[Migration]")
        return (0, "Done", "", False)
    res = _step(efrepo, monkeypatch, run_builder=builder)
    assert res["action"] == "generated_additive"
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=efrepo,
                            capture_output=True, text=True).stdout
    assert "20261108130000_add_widget_fields.cs" in staged


# ── M4: the end-of-request decision over the request's own steps ──────────
def _recs_like_live_case():
    """S-4EGF95's SHAPE (synthetic names): step 1 adds 2 fields (deferred), step 2 adds a field
    + a hand-written back-dated migration without its designer file (snapshot edited), step 3
    is the planned migration for step 1's fields."""
    return [
        {"todo_index": 1, "stack": "ef", "action": "deferred",
         "entity": [{"path": "Acme.Data/Models/User.cs", "why": "adds 2 fields (firstSeen, src)",
                     "fields": ["firstSeen", "src"]}]},
        {"todo_index": 2, "stack": "ef", "action": "present",
         "entity": [{"path": "Acme.Data/Models/Report.cs", "why": "adds 1 field (kind)", "fields": ["kind"]}],
         "migrations_added": ["Acme.Data/Migrations/20261101090000_Add_Kind.cs"],
         "designer_missing": ["Acme.Data/Migrations/20261101090000_Add_Kind.cs"],
         "backdated": ["Acme.Data/Migrations/20261101090000_Add_Kind.cs"],
         "snapshot_touched": True, "columns": ["kind"]},
    ]


def test_evaluate_request_flags_uncovered_fields_and_handwritten_migration():
    ev = mc.evaluate_request(_recs_like_live_case())
    assert ev["owed"] and ev["deferred"] and ev["needs_card"]
    assert [e["path"] for e in ev["entity"]] == ["Acme.Data/Models/User.cs"]   # step 2's field IS covered
    kinds = [w["kind"] for w in ev["warnings"]]
    assert "designer_missing" in kinds and "backdated" in kinds
    with_step3 = _recs_like_live_case() + [{
        "todo_index": 3, "stack": "ef", "action": "none", "entity": [],
        "migrations_added": ["Acme.Data/Migrations/20261108120000_Users.cs"], "designer_missing": [],
        "snapshot_touched": True, "columns": ["firstSeen", "src"]}]
    ev3 = mc.evaluate_request(with_step3)
    assert not ev3["owed"] and ev3["needs_card"]            # still: step 2 has no designer file
    clean = [r for r in with_step3 if r["todo_index"] != 2]
    assert not mc.evaluate_request(clean)["needs_card"]


def test_migration_facts_on_disk(efrepo):
    d = efrepo / "Acme.Data/Migrations"
    (d / "20261020000000_Back.cs").write_text('migrationBuilder.AddColumn<string>(name: "kind")')
    before = {"Acme.Data/Migrations/20261101000000_Init.cs", "Acme.Data/Migrations/20261020000000_Back.cs"}
    f = mc.migration_facts(str(efrepo), [("A", "Acme.Data/Migrations/20261020000000_Back.cs"),
                                         ("M", "Acme.Data/Migrations/AcmeContextModelSnapshot.cs")], "ef", before)
    assert f["migrations_added"] == f["designer_missing"] == f["backdated"] == ["Acme.Data/Migrations/20261020000000_Back.cs"]
    assert f["snapshot_touched"] and f["columns"] == ["kind"]


def test_end_check_records_blocker_and_payload():
    spec = {"analysis": {mc.rec_key("proj_x", f"t{i}"): {**r, "project_id": "proj_x", "branch": "b"}
                         for i, r in enumerate(_recs_like_live_case())}}
    blk = []
    out = mc.end_check("spec_x", [{"url": "https://github.com/acme/api/pull/7", "project_id": "proj_x"},
                                  {"url": "https://github.com/acme/web/pull/8", "project_id": "proj_y"}],
                       get_spec=lambda s: spec, record_blocker=lambda *a: blk.append(a))
    assert out["card"] and len(out["items"]) == 1 and out["items"][0]["branch"] == "b"
    assert blk and blk[0][1] == mc.NEEDS_MIGRATION and blk[0][2] == "proj_x"


def test_success_gate_needs_migration_blocks_done():
    store = {"analysis": {mc.rec_key("proj_x", "t0"): {**_recs_like_live_case()[0], "project_id": "proj_x"}}}

    def get_spec(s):
        return store

    def update_spec(s, analysis=None, **kw):
        store["analysis"].update(analysis or {})

    async def ci(url):
        return {"state": "green", "failing": [], "pending": [], "passed": ["build"]}
    v = _run(sg.finalize_gate(spec_id="spec_x", ms_results=[{"pr_url": "https://github.com/acme/api/pull/7",
                                                            "project_id": "proj_x"}],
                              get_spec=get_spec, update_spec=update_spec, ci_fetch=ci))
    assert v["status"] == sg.BLOCKED and not v["positive"] and v["migration"]["items"]
    assert any(b["kind"] == mc.NEEDS_MIGRATION for b in v["blockers"])
    assert "database" in sg.customer_message(v, "en") and "قاعدة البيانات" in sg.customer_message(v, "ar")
    assert sg.end_only({"status": "verified", "migration": {"items": [1]}}) == {"status": None, "migration": {"items": [1]}}
    assert sg.end_only({"status": "verified"}) is None


def test_send_hold_card_surfaces_migration_first(monkeypatch):
    seen = []

    async def fake_surface(payload, lang, send):
        seen.append(payload)
        return "card"
    monkeypatch.setattr(mo, "surface", fake_surface)
    sent = []

    async def send(m):
        sent.append(m)
    _run(sg.send_hold_card({"status": None, "migration": {"items": [1]}}, "ar", send))
    assert seen == [{"items": [1]}] and sent == []


# ── M4: the card text (one language, shared layout) + the taps ────────────
def _payload():
    return {"spec_id": "spec_x", "card": True, "items": [{
        **mc.evaluate_request(_recs_like_live_case()), "project_id": "proj_x",
        "pr_url": "https://github.com/acme/api/pull/7", "branch": "squadcode/x", "failure": "not_restored"}]}


# ── M4 card: English once → the request's language through the language layer ──
_MARK = {"ar": "ترجمة", "tr": "[tr]", "de": "[de]"}


def _fake_translator(calls):
    """Mock language layer: every line gets the target marker, code spans stay verbatim."""
    async def tr(text, lang):
        calls.append((lang, text))
        out = []
        for ln in text.split("\n"):
            m = re.match(r"^(\s*\d+\.\s*)(.*)$", ln)
            head, rest = (m.group(1), m.group(2)) if m else ("", ln)
            out.append(f"{head}{_MARK[lang]} {rest}" if rest.strip() else ln)
        return "\n".join(out)
    return tr


@pytest.fixture(autouse=True)
def _clear_render_cache():
    mo._CACHE.clear()
    yield
    mo._CACHE.clear()


@pytest.mark.parametrize("lang", ["ar", "tr", "de"])
def test_card_one_render_in_the_request_language(lang):
    from chat import card_layout as cl
    calls = []
    tr = _fake_translator(calls)
    txt = _run(mo.card_text(_payload(), lang, translate=tr))
    btns = _run(mo.choose_buttons(lang, translate=tr))
    assert [c[0] for c in calls] == [lang, lang]          # ONE card render + ONE label render
    lines = [cl.strip_bidi(ln) for ln in txt.split("\n") if ln.strip()]
    assert all(_MARK[lang] in ln for ln in lines)          # every line in the target: no duplicate
    plain = "\n".join(lines)
    assert "Acme.Data/Models/User.cs" in plain and "20261101090000_Add_Kind.cs" in plain   # verbatim
    assert "\x60" not in plain and not re.search(r"\bef\b|dotnet|Jev|Claude|Haiku|DeepSeek", plain)
    assert "api · PR #7" in plain
    assert [b.label for b in btns] == [f"🔁 {_MARK[lang]} Generate again", f"✍️ {_MARK[lang]} I'll add it myself"]
    assert [b.key for b in btns] == [mo.GEN, mo.SELF]
    for b in btns:                                         # the options block names the real buttons
        assert any(ln.startswith(b.label + " — ") for ln in lines)
    rtl = [ln.startswith(cl.RLM) for ln in txt.split("\n") if ln.strip()]
    if lang == "ar":
        assert all(rtl) and cl.FSI in txt                  # RTL lines, Latin runs isolated
    else:
        assert not any(rtl) and cl.FSI not in txt and cl.RLM not in txt   # plain LTR


def test_card_english_source_is_the_shared_layout_and_english_only():
    en = mo.card_english(_payload())
    assert not _AR.search(en)
    for h in ("What happened:", "Files:", "Also check:", "💡 My recommendation:", "Your options:"):
        assert h in en
    assert "\x60Acme.Data/Models/User.cs\x60" in en and "🔁 Generate again — " in en
    assert mo.card_english(_payload(), buttons=False).count("Your options:") == 0


def test_render_falls_back_to_english_and_caches():
    calls = []

    async def boom(text, lang):
        calls.append(lang)
        raise RuntimeError("translator down")
    txt = _run(mo.card_text(_payload(), "tr", translate=boom))
    assert "Database change file needed" in txt and not _AR.search(txt)
    labs = _run(mo.render_labels(list(mo.CHOOSE_LABELS), "de", translate=boom))
    assert labs == list(mo.CHOOSE_LABELS)
    assert "Your options:" in txt and "🔁 Generate again — " in txt
    ok = []
    tr = _fake_translator(ok)
    _run(mo.card_text(_payload(), "de", translate=tr))
    _run(mo.card_text(_payload(), "de", translate=tr))
    _run(mo.choose_buttons("de", translate=tr))
    assert len(ok) == 2                                    # body + options, cached per (language, text)
    assert _run(mo.card_text(_payload(), "en", translate=tr)) == mo.finish(mo.card_english(_payload()), "en")


def test_render_labels_mismatch_keeps_english():
    async def drop_one(text, lang):
        return text.split("\n")[0].replace("Generate", "Üret")
    assert _run(mo.render_labels(list(mo.CHOOSE_LABELS), "tr", translate=drop_one)) == list(mo.CHOOSE_LABELS)


def test_rtl_only_for_rtl_languages():
    assert mo.is_rtl("ar") and mo.is_rtl("fa-IR") and not mo.is_rtl("tr") and not mo.is_rtl("de_DE")
    assert mo.base_lang("de-DE") == "de" and mo.base_lang("") == "en"


@pytest.mark.parametrize("anchor,summary,lang", [
    ({"lang": "tr", "channel": "slack", "chat_id": "D1", "root": "1.1"}, "", "tr"),
    ({"channel": "slack", "chat_id": "D1"}, "[lang:de] earlier summary", "de"),
    ({"lang": "ar", "channel": "slack"}, "[lang:de]", "ar"),
])
def test_origin_language_is_the_stored_request_language(monkeypatch, anchor, summary, lang):
    import db
    monkeypatch.setattr(mo, "_session_for_spec", lambda s: {
        "id": "s1", "tenant_id": "tenant_t", "phone": "p1", "channel": "slack", "chat_id": "D1",
        "data": {"anchor": anchor}, "context_summary": summary})
    monkeypatch.setattr(db, "get_user_by_phone", lambda p, t="": {"id": "u1"})
    assert mo.origin_for("spec_x")["origin"]["lang"] == lang


class _Here:
    def __init__(self, lang="ar"):
        self.tenant_id, self.user_id, self.channel, self.phone, self.chat_id, self.lang = \
            "tenant_t", "user_owner", "slack", "user_owner", "D123", lang


def _fake_ui(monkeypatch):
    from chat import ui
    made = []
    monkeypatch.setattr(ui, "make", lambda here, kind, body, buttons, data: made.append(
        (kind, body, [b.key for b in buttons], data, [b.label for b in buttons])) or {"action_id": "a1"})

    async def present(here, p, prefix="", *, thread_ts=""):
        return ""
    monkeypatch.setattr(ui, "present", present)
    return made


def test_surface_dedups_respects_self_and_marks_prelocalized(monkeypatch):
    from v2 import prelocalized
    _fake_ui(monkeypatch)
    an = {}
    monkeypatch.setattr(mo, "_analysis", lambda s: an)
    monkeypatch.setattr(mo, "_mark", lambda s, k, v: an.update({k: v}))
    monkeypatch.setattr(mo, "_is_owner", lambda t, u: True)
    origin = {"tenant_id": "tenant_t", "user": {"id": "u1"}, "thread_ts": "171.1", "session_id": "s",
              "origin": {"tenant_id": "tenant_t", "user_id": "u1", "channel": "slack", "phone": "u1",
                         "chat_id": "D1", "lang": "tr"}}
    sent, calls = [], []
    tr = _fake_translator(calls)

    async def send(m):
        sent.append(m)
    of = lambda s, lang="en": origin   # noqa: E731
    assert _run(mo.surface(_payload(), "en", send, origin_of=of, translate=tr)) == "card"
    assert an["mig_card:card"]["lang"] == "tr"            # the stored request language, not the caller's
    assert _run(mo.surface(_payload(), "en", send, origin_of=of, translate=tr)) == "suppressed"
    an.clear()
    an["mig_owner:proj_x"] = {"choice": mo.SELF}
    assert _run(mo.surface(_payload(), "en", send, origin_of=of, translate=tr)) == "suppressed"
    an.clear()
    monkeypatch.setattr(mo, "_is_owner", lambda t, u: False)          # not the owner → no buttons
    assert _run(mo.surface(_payload(), "en", send, origin_of=of, translate=tr)) == "text"
    assert len(sent) == 1 and prelocalized.has(sent[0])   # the outbound path never translates it again
    assert "[tr]" in sent[0] and "Your options" not in sent[0]


def test_surface_m4_off_sends_one_english_message_for_the_outbound_render():
    sent = []

    async def send(m):
        sent.append(m)
    p = {**_payload(), "card": False}
    assert _run(mo.surface(p, "tr", send)) == "message"
    assert len(sent) == 1 and not _AR.search(sent[0]) and "Acme.Data/Models/User.cs" in sent[0]


def test_regenerate_additive_pushes_same_pr_and_lifts_blocker(efrepo, monkeypatch):
    cleared, saved, pushed = [], [], []
    monkeypatch.setattr(sg, "clear_blocker", lambda *a, **k: cleared.append(a) or True)
    monkeypatch.setattr(mc, "save_record", lambda *a, **k: saved.append(a) or True)
    _git(efrepo, "commit", "-qm", "step")

    def builder(cmd, cwd, t):
        if cmd.startswith("dotnet ef"):   # a sound generated migration (migfix2 integrity gate)
            d = efrepo / "Acme.Data/Migrations"
            (d / "20261108140000_Squad_database_change.cs").write_text(
                'void Up(MigrationBuilder migrationBuilder) { migrationBuilder.AddColumn<int>(name: "x", '
                'table: "Widgets"); }\nvoid Down(MigrationBuilder migrationBuilder) { '
                'migrationBuilder.DropColumn(name: "x", table: "Widgets"); }')
            (d / "20261108140000_Squad_database_change.Designer.cs").write_text(
                '[DbContext(typeof(DataContext))]\n[Migration("20261108140000_Squad_database_change")]')
            (efrepo / "Acme.Data/Migrations/AcmeContextModelSnapshot.cs").write_text("snap + x")
        return (0, "", "", False)

    async def ensure(**kw):
        return True

    async def push(**kw):
        pushed.append(kw)
        return True, ""
    item = _payload()["items"][0]
    res = _run(mo.regenerate("spec_x", item, "tenant_t", run_builder=builder, ensure_ws=ensure, push=push,
                             get_project=lambda p: {"id": p, "repos": {"api": "acme/api"}},
                             pr_state=lambda t, u: {"state": "open", "merged": False},
                             spec_state=lambda s: "completed_unverified", workspace=str(efrepo)))
    assert res["ok"] and pushed[0]["branch"] == "squadcode/x" and pushed[0]["expected_commit_sha"]
    assert cleared and cleared[0][1] == mc.NEEDS_MIGRATION
    log = subprocess.run(["git", "log", "-1", "--name-only", "--format=%s"], cwd=efrepo,
                         capture_output=True, text=True).stdout
    assert "Squad_database_change" in log and "generate again" in log
    assert mo.result_text([res]).startswith("✅")


@pytest.mark.parametrize("state,spec_state,why", [
    ({"state": "closed", "merged": True}, "completed", "pr_merged"),
    ({"state": "closed", "merged": False}, "completed", "pr_closed"),
    ({"state": "open"}, "executing", "running"),
])
def test_regenerate_refuses_merged_closed_or_running(state, spec_state, why):
    res = _run(mo.regenerate("spec_x", _payload()["items"][0], "t", pr_state=lambda t, u: state,
                             spec_state=lambda s: spec_state))
    assert not res["ok"] and res["why"] == why
    assert "not added" in mo.result_text([res])


def test_route_click_dispatches_migration(monkeypatch):
    from initiatives import owner_ask
    seen = []

    async def fake(here, user, a, key, data):
        seen.append(key)
        return "ok"
    monkeypatch.setattr(mo, "click", fake)
    out = _run(owner_ask.route_click(_Here(), {"id": "u"}, {"kind": owner_ask.KIND}, mo.GEN, {"op": mo.OP}))
    assert out == "ok" and seen == [mo.GEN]


# ── read_ref: the PR-head search (rc=128 ×4 on 2026-11-08) ────────────────
PID, BR = "proj_synth_api", "squadcode/20261108-000000-synthetic"


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "Svc" / "Services").mkdir(parents=True)
    (origin / "Svc" / "Services" / "ApiService.cs").write_text("using Old.Data.Entity;\nvoid addThing(int x)\n")
    (origin / "top.json").write_text('{"a": 1}\n')
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", BR)
    (origin / "Svc" / "Services" / "ApiService.cs").write_text("using Old.Data.Entity;\nvoid addThing(int x)\nPR\n")
    _git(origin, "commit", "-qam", "pr")
    _git(origin, "checkout", "-q", "main")
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(ws / "api")],
                   check=True, capture_output=True)
    mgr = lr.LocalRepoManager.__new__(lr.LocalRepoManager)
    mgr.project_id, mgr.tenant_id = PID, None
    mgr.repos, mgr.repo_branches = {"api": "acme/api"}, {}
    mgr.workspace_path = ws
    mgr._last_pull, mgr._last_successful_sync = {}, {}
    mgr.ensure_repo = lambda alias, branch=None, force_pull=False: ws / alias
    mgr._run_git_authed = lambda alias, path, *a, check=True: mgr._run_git(path, *a, check=check)
    rr._REF_FETCHED.clear()
    return mgr


def test_pathspecs_match_grep_include_semantics():
    assert rr._pathspecs("*") == [] and rr._pathspecs("") == []
    assert rr._pathspecs("ApiService.cs") == [":(glob)**/ApiService.cs"]
    assert rr._pathspecs("*.{cs,json}") == [":(glob)**/*.cs", ":(glob)**/*.json"]
    assert rr._pathspecs("./Svc/**/*.cs") == [":(glob)Svc/**/*.cs"]
    assert rr._pathspecs("/abs/x.cs") == [":(glob)abs/x.cs"] and rr._pathspecs("../x") == []


def test_search_basename_glob_finds_nested_file(repo):
    with rr.read_ref_scope({PID: BR}):
        hits = repo.search_files("api", r"Old\.Data\.Entity", "ApiService.cs")
        assert [(h["file"], h["line"]) for h in hits] == [("Svc/Services/ApiService.cs", 1)]
        assert len(repo.search_files("api", "PR|a", "*.{cs,json}")) >= 2


def test_search_invalid_ere_falls_back_instead_of_rc128(repo):
    with rr.read_ref_scope({PID: BR}):
        hits = repo.search_files("api", "addThing(", "*.cs")        # unmatched '(' → rc 128 before
        assert [(h["file"], h["line"]) for h in hits] == [("Svc/Services/ApiService.cs", 2)]
        assert repo.search_files("api", "(?i)ADDTHING", "*.cs")      # perl syntax → -P
        assert repo.search_files("api", "nothing-here", "*.cs") == []
        assert repo.search_files("api", "x", "../etc/passwd") == []  # rejected pathspec, no crash


def test_f2_reads_still_served_at_pr_head(repo):
    with rr.read_ref_scope({PID: BR}):
        assert "PR" in repo.read_file("api", "Svc/Services/ApiService.cs")
    assert "PR" not in repo.read_file("api", "Svc/Services/ApiService.cs")
