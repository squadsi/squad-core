"""Owner output root fix — 2026-11-19 owner report (Alex): the Slack thread of a 3-repo request
(Python agent · .NET back end · Angular front) mixed registers, carried translated shell commands,
«?» service names, glosses and the same warning twice. Fixtures below are anonymized excerpts of
that thread (service names / repos / paths renamed). No network, no DB, no LLM.

Covers: v2/owner_gate (the last check before every owner chat send), owner-one-register,
owner-dnt-names, owner-card-short, contract-base-join.
"""
import pytest

from v2 import owner_gate as og

FLAGS = ()


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    og._RECENT.clear()


TICK = "\x60"
HOLD_AR = (
    "• Pull request يبقى backendapi#452 في حالة مسودة لأن التغيير يعدّل بنية قاعدة البيانات. ما الذي فشل: "
    + TICK + "python3 - <<'E'\np='Api/Controllers/HelperController.cs'\ns=open(p,encoding='utf-8').read()\n"
    "old='''        var result = sessions.Select(s => new\n        {\n " + TICK + " — 0 خطأ(s). "
    "الخطوة التالية: أضف ملف migration المفقود قبل الدمج.\n"
    "• Pull request يبقى portal#256 في حالة مسودة. ما الذي فشل: cd /; cd - >/dev/null; git سجل --oneline -1; "
    "git الفروقات HEAD~2..HEAD --  src/app/helper/helper.component.ts | ذيل -100\n"
)
UNKNOWN_ITEMS = (
    "6. Helper: اعتماد المسودة — " + TICK + "POST /api/helper/sessions/{sessionId}/approve" + TICK + "\n"
    "• شو لازم تعمل: لا تعمل merge لـ PR portal#256 لحتى يخلص هالشي.\n\n"
    "7. Shared API — " + TICK + "GET /sessions" + TICK + "\n"
    "• بين: ? بيخدمه ↔ ? بيناديه\n"
    "• شو المختلف: ? بينادي " + TICK + "GET /sessions" + TICK + "، وما في ولا خدمة بتخدمه.\n"
    "• شو لازم تعمل: وجّه ? لعنوان موجود، أو ضيف " + TICK + "GET /sessions" + TICK + " لـ ?.\n"
)


# ── 1. commands never reach the owner ──────────────────────────────────────────
def test_heredoc_and_translated_git_are_dropped_with_their_sentence():
    out, n = og.strip_commands(HOLD_AR)
    assert n >= 2
    for bad in ("<<'E'", "python3", "git سجل", "git الفروقات", "ذيل -100", "خطأ(s)", "/dev/null", "open("):
        assert bad not in out
    assert "الخطوة التالية: أضف ملف migration المفقود قبل الدمج." in out   # the plain sentence stays
    assert "ما الذي فشل" not in out


def test_harmless_code_spans_stay():
    t = "شو المختلف: " + TICK + "GET /api/helper/sessions" + TICK + " بـ " + TICK + "Api/Controllers/HelperController.cs" + TICK
    assert og.strip_commands(t) == (t, 0)
    en = "3 file(s) changed in this pull request."
    assert og.strip_commands(en) == (en, 0)


# ── 2. «?» service names ───────────────────────────────────────────────────────
def test_unknown_service_item_is_dropped_whole():
    out, n = og.drop_unknown_names(UNKNOWN_ITEMS)
    assert n == 1 and "Shared API" not in out and " ? " not in out
    assert "اعتماد المسودة" in out


def test_question_marks_that_are_questions_stay():
    t = "Voulez-vous continuer ?\nشو رأيك؟\nShould I merge it?"
    assert og.drop_unknown_names(t) == (t, 0)


# ── 3. glosses ─────────────────────────────────────────────────────────────────
def test_machine_translation_glosses_collapse():
    out, n = og.collapse_glosses("• 2. انشر (نشر) Helper Agent قبل الدمج. هناك 11 حالة عدم تطابق مع العقود (العقود).")
    assert n == 2 and "(نشر)" not in out and "(العقود)" not in out and "انشر Helper Agent" in out
    keep = "• الملف (الخادم الخلفي) جاهز."
    assert og.collapse_glosses(keep) == (keep, 0)


# ── 4. English workflow words in Arabic prose ──────────────────────────────────
def test_arabic_workflow_words_become_arabic_but_code_and_links_stay():
    t = ("• شو لازم تعمل: لا تعمل merge لـ PR portal#256 لحتى يخلص هالشي.\n"
         "• 2. اعمل Deploy لـ Backend Core (بعد ما يكون backendapi#452 متعمل له Merge).\n"
         "_الخطوات 7 و8 موجودين في هاد pull request._\n"
         "🔗 <https://github.com/acme/portal/pull/256|PR portal#256> — " + TICK + "git merge" + TICK)
    out, n = og.arabic_terms(t, names=("Backend Core",))
    assert "لا تدمج PR portal#256" in out
    assert "انشر Backend Core" in out and "مدموج" in out
    assert "طلب الدمج هاد" in out
    assert "<https://github.com/acme/portal/pull/256|PR portal#256>" in out and TICK + "git merge" + TICK in out
    assert n >= 4


def test_english_terms_left_alone_in_english_messages():
    t = "Don't merge PR portal#256 yet."
    assert og.arabic_terms(t) == (t, 0)


# ── 5. duplicates: one message and across messages ────────────────────────────
WARN_A = ("⚠️ لم يتم بناء بعض الـendpoints الموعودة في الباك-إند ((GET /sessions)، (GET /sessions/{p})، "
          "(POST /messages)) — إذ إن UI تستدعي مسارات غير موجودة بعد.")
WARN_B = ("⚠️ لم يتم تنفيذ بعض الـendpoints الموعودة في الباك-إند ((GET /sessions)، (GET /sessions/{p})، "
          "(POST /messages)) — إذ إن الواجهة الأمامية تستدعي مسارات غير موجودة بعد، وطلبات الدمج محجوزة.")


def test_same_warning_in_two_wordings_is_sent_once():
    memo = {}
    assert og.repeated_warning(WARN_A, "slack:D1", memo, now=1000) is False
    assert og.repeated_warning(WARN_B, "slack:D1", memo, now=1010) is True
    assert og.repeated_warning(WARN_B, "slack:D2", memo, now=1010) is False      # another chat
    assert og.repeated_warning(WARN_B, "slack:D1", memo, now=1000 + 16 * 60) is False   # window over


def test_non_warning_is_never_suppressed():
    memo = {}
    ok = "✅ صلّحنا (GET /sessions)، (POST /messages)."
    assert not og.repeated_warning(ok, "k", memo, now=1) and not og.repeated_warning(ok, "k", memo, now=2)


def test_duplicate_lines_in_one_message():
    t = "• الخطوة التالية: أضف ملف تغيير قاعدة البيانات قبل الدمج.\n• الخطوة التالية: أضف ملف تغيير قاعدة البيانات قبل الدمج."
    out, n = og.dedupe_lines(t)
    assert n == 1 and out.count("الخطوة التالية") == 1


# ── 6. counts ──────────────────────────────────────────────────────────────────
def test_conflicting_counts_are_reported():
    t = ("⛔ مشاكل بعقود بين الخدمات (13) — صلّحها قبل الدمج\n"
         "طلبات الدمج جاهزة، لكن هناك 11 حالة عدم تطابق مع العقود.")
    assert og.count_conflict(t) == [11, 13]
    assert og.count_conflict("⛔ مشاكل بعقود بين الخدمات (3)") == []


# ── register / English sentences ───────────────────────────────────────────────
MIXED = ("⚠️ انطبّق — راجعه قبل الدمج\n"
         "• ما تأكدنا إنه بيبني — فحص البناء مطفي لهالمساحة.\n"
         "• يبقى طلب الدمج في حالة مسودة لأن التغيير يعدّل بنية قاعدة البيانات، ولا يزال الفحص قيد التنفيذ.\n"
         "• The visitor journey is still running on a local copy of the product.")


def test_off_register_and_english_lines_are_found():
    masked, _ = og._mask(MIXED)
    assert og.off_register_lines(masked, "ar", "levantine") == [2, 3]
    assert 3 in og.off_register_lines(masked, "ar", "msa")


@pytest.mark.asyncio
async def test_register_fix_uses_one_rewrite_and_validates(monkeypatch):
    monkeypatch.setattr(og, "_dialect", lambda: "levantine")
    calls = []

    def rw(lines, label):
        calls.append((list(lines), label))
        return ["• طلب الدمج لسا مسودة لأنه بيغيّر بنية قاعدة البيانات، والفحص لسا شغّال.",
                "• رحلة الزائر لسا عم تشتغل على نسخة محلية."]
    out, fixed, left = await og.fix_register(MIXED, "ar", rewrite=rw)
    assert len(calls) == 1 and "Levantine" in calls[0][1]
    assert fixed == 2 and left == 0 and "still running" not in out and "لا يزال" not in out


@pytest.mark.asyncio
async def test_bad_rewrite_keeps_the_line(monkeypatch):
    monkeypatch.setattr(og, "_dialect", lambda: "levantine")
    t = "• يبقى طلب الدمج PR backendapi#452 في حالة مسودة لأنه لا يمكن دمجه."
    out, fixed, left = await og.fix_register(t, "ar", rewrite=lambda ls, lb: ["• مسودة."])   # dropped the ref
    assert fixed == 0 and left == 1 and out == t


# ── the gate end to end ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_review_cleans_the_evidence_excerpt(monkeypatch):
    monkeypatch.setattr(og, "_dialect", lambda: "levantine")
    msg = HOLD_AR + "\n" + UNKNOWN_ITEMS + "\n• 2. انشر (نشر) Helper Agent قبل دمج backendapi#452."
    out, findings = await og.review(msg, lang="ar", recipient="slack:D1", memo={},
                                    names=("Helper Agent",), rewrite=lambda ls, lb: [])
    for bad in ("git سجل", "<<'E'", "ذيل", "(نشر)", "? بيخدمه", "لا تعمل merge"):
        assert bad not in out
    assert "لا تدمج" in out and "Helper Agent" in out
    kinds = {f.split(":")[0] for f in findings}
    assert {"commands", "unknown_names", "glosses", "en_terms"} <= kinds


@pytest.mark.asyncio
async def test_review_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(og, "strip_commands", boom)
    out, findings = await og.review("⚠️ نص", lang="ar", recipient="k", memo={})
    assert out == "⚠️ نص" and "error" in findings


@pytest.mark.asyncio
async def test_at_send_skips_unknown_channels_and_gates_slack(monkeypatch):
    monkeypatch.setattr(og, "_dialect", lambda: "levantine")

    class P:
        lang = "ar"
        session = {"tenant_id": ""}
    t = "⚠️ في مشكلة بالبناء. ما الذي فشل: " + TICK + "cd /; git log | tail -5" + TICK + "."
    assert await og.at_send(t, P(), recipient="x", channel="epic", chat_id=None) == t
    out = await og.at_send(t, P(), recipient="x", channel="slack", chat_id="D9")
    assert out and "git log" not in out and "في مشكلة بالبناء" in out


# ── owner-card-short ───────────────────────────────────────────────────────
def _item(n, proven=True):
    return {"contract_id": f"c{n}", "label": f"Call {n}", "endpoint": f"GET /x{n}",
            "kind": "mismatch" if proven else "unconfirmed",
            "producer": {"name": "Back", "files": ["Api/X.cs"]}, "consumers": [{"name": "Front", "files": ["a.ts"]}],
            "issues": [{"side": "consumer", "reason": "field_drift", "proven": proven, "tech": f"t{n}",
                        "plain": f"p{n}", "todo": f"do {n}", "fields": {}}], "fields": {}, "impact": "the page breaks",
            "blamed_todo_ids": [], "project_ids": [], "hold_project_ids": [], "shape": {"request": "", "response": ""}}


def test_not_proven_items_are_one_line_on_the_card():
    from v2.contracts import drift_explain as dx
    lines = dx.summary_block({"explain": True, "items": [_item(1, False), _item(2, False)], "level": "technical"})
    assert len(lines) == 1 and "2 cross-service links" in lines[0] and "pull request" in lines[0]
    mixed = "\n".join(dx.summary_block({"explain": True, "items": [_item(1), _item(2, False)], "level": "technical"}))
    assert "Call 1" in mixed and "Call 2" not in mixed and "1 cross-service link couldn't" in mixed


def test_not_proven_items_arabic_one_line():
    from v2.contracts import drift_i18n as di
    out = di.summary_block({"explain": True, "items": [_item(1, False), _item(2, False)], "level": "technical",
                            "lang": "ar"})
    txt = "\n".join(out)
    assert len(out) == 1 and "ما قدر Squad يفحصها" in txt and "Api/X.cs" not in txt


def test_files_line_is_a_count():
    from v2.orchestration import card_truth as ct
    from v2.orchestration import result_card as rc
    line = ct.files_line([{"files_changed": ["a.ts", "b.ts", "c.ts", "d.ts"]}])
    assert line == "📝 4 files changed"
    assert rc._body_line(line, "", True) == "📝 4 ملفات تغيّرت"
    assert rc._body_line("📝 1 file changed", "", True) == "📝 تغيّر ملف واحد"
    assert rc._body_line("📝 7 files changed — a.ts, b.ts, c.ts +4 more", "", True).startswith("📝 7 ملفات تغيّرت — a.ts")


# ── contract-base-join ─────────────────────────────────────────────────────
SVC = ("@Injectable({ providedIn: 'root' })\nexport class HelperService {\n"
       "  private baseUrl = " + TICK + "${environment.apiUrl}api/helper" + TICK + ";\n"
       "  constructor(private http: HttpClient) {}\n"
       "  listSessions(): Observable<any[]> {\n"
       "    return this.http.get<any[]>(" + TICK + "${this.baseUrl}/sessions" + TICK + ");\n  }\n"
       "  rename(id: number, title: string) {\n"
       "    return this.http.put<any>(" + TICK + "${this.baseUrl}/sessions/${id}/title" + TICK + ", { title });\n  }\n}\n")
DIFF = {"src/app/helper/helper.service.ts": "--- a/x\n+++ b/x\n@@ -0,0 +1,12 @@\n"
        + "\n".join("+" + ln for ln in SVC.split("\n"))}


def test_base_field_is_joined_to_the_call():
    from v2.contracts import call_fields as cf
    assert cf.joined_call_paths(DIFF, "GET", "/sessions") == ["/api/helper/sessions"]
    assert cf.joined_call_paths(DIFF, "PUT", "/sessions/{p}/title") == ["/api/helper/sessions/{p}/title"]


def test_joined_call_that_is_served_is_resolved_not_unknown():
    from v2.contracts import route_existence as rx

    class F:
        method = "GET"
        raw_snippet = "this.http.get<any[]>(" + TICK + "${this.baseUrl}/sessions" + TICK + ")"
    out = {}
    assert rx.unresolved_call(F(), "/sessions", [{"path": "/api/helper/sessions"}], "GET /sessions", out, DIFF)
    assert out.get("resolved_base") == ["GET /sessions -> /api/helper/sessions"] and not out.get("unresolved")


def test_more_arabic_terms_from_the_live_rerender():
    t = ("_الخطوات 1 و2 موجودة بهذا pull request._\n"
         "• 3. ادمج agentsvc#57 في main: backendapi#452 فيه قاعدة بيانات migration، فبينشر أولاً.")
    out, n = og.arabic_terms(t)
    assert "بطلب الدمج هاد" in out and "pull request" not in out
    assert "فيه ملف تغيير قاعدة البيانات،" in out and "قاعدة بيانات ملف" not in out
    assert "بطلب الدمج هذا" in og.arabic_terms(t, dialect="msa")[0]


def test_repo_refs_are_never_translated():
    from v2 import language_layer as ll
    prot, rep = ll._protect_code("Merge agentsvc#57 into main before portal#256.")
    assert "agentsvc#57" in rep.values() and "portal#256" in rep.values() and "#57" not in prot


def test_getter_base_is_joined():
    from v2.contracts import call_fields as cf
    svc = ("export class S {\n  private readonly apiUrl = inject(API_URL);\n  private get base(): string {\n"
           "    return " + TICK + "${this.apiUrl}/api/helper" + TICK + ";\n  }\n"
           "  list() { return this.http.get<X[]>(\n      " + TICK + "${this.base}/sessions" + TICK + ",\n      this.h()); }\n}\n")
    d = {"a/helper.service.ts": "--- a/x\n+++ b/x\n@@ -0,0 +1,9 @@\n" + "\n".join("+" + ln for ln in svc.split("\n"))}
    assert cf.joined_call_paths(d, "GET", "/sessions") == ["/api/helper/sessions"]


def test_merge_order_lines_read_as_arabic():
    t = ("*🔀 ترتيب الـ Merge والـ Deploy*\n"
         "• 3. دمج agentsvc#57 في main: backendapi#452 فيه migration لقاعدة البيانات، فبينزل أول.")
    out, _n = og.arabic_terms(t)
    assert "ترتيب الدمج والنشر" in out
    assert "• 3. ادمج agentsvc#57" in out and "فيه ملف تغيير قاعدة البيانات،" in out


def test_term_said_twice_is_said_once():
    out, _n = og.arabic_terms("طلبات الدمج الثلاثة PRs جاهزة. الخطوتان 1 و2 موجودتان في طلب الدمج \u2068pull request\u2069.")
    assert "طلبات الدمج الثلاثة جاهزة" in out and out.count("طلب الدمج") == 1 + out.count("طلبات الدمج") - 1
    assert "في طلب الدمج." in out.replace("\u2068", "").replace("\u2069", "")
