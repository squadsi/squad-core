"""v2/runtime_diag/report.py — what the runtime diagnosis says, to whom (Phase 9).

  compact(rep)            session-storable summary (no raw flows / prompts)
  customer_card(rep,lang) the ONE message the customer gets: the reproduced cause,
                          or a SPECIFIC evidence request (never a guess)
  prompt_block(rep)       spec_gen / planner / executor block: the reproduced root
                          cause + the VERIFIED failing test + the VERIFIED fix
  root_cause(rep)         discovery_root_cause dict (source='reproduced')
  pr_section(rep)         PR body section: before/after evidence, red→green, shots
  pr_section_for(spec_id) the same, read from the spec's session (PR hook)
"""
from __future__ import annotations

import json
import os
from typing import Optional

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.report")

SESSION_KEY = "discovery_runtime_diagnosis"
_FRONT_DEFECT = ("template_scope_missing", "view_not_refreshed", "async_never_settles", "binding_mismatch", "route_param_mismatch",
                 "js_error", "request_never_sent")

_CLASS_AR = {
    "template_scope_missing": "قالب الصفحة عم ينبنى بدون أدوات العرض (المكوّن مش مسجّل بالوحدة اللي بتنحمّل)، فما بيظهر غير العنوان",
    "view_not_refreshed": "البيانات وصلت للصفحة لكن العرض ما عم يتحدّث بعد وصولها",
    "async_never_settles": "البيانات وصلت لكن حالة «التحميل» ما بتنتهي أبداً (التدفق ما بيكتمل)",
    "binding_mismatch": "البيانات وصلت لكن الصفحة عم تقرأ حقل غير الحقل اللي فيه البيانات",
    "route_param_mismatch": "الطلب عم ينبعت برقم غلط/فاضي بدل رقم الصفحة",
    "request_failed": "طلب البيانات عم يفشل",
    "request_never_sent": "طلب البيانات ما عم ينبعت أصلاً",
    "js_error": "في خطأ برمجي بيوقف العرض",
    "data_empty": "الخادم رجّع بيانات فاضية والصفحة عرضت هالشي تماماً",
}
_CONFIRMED = ("fixed_verified", "confirmed_fix_unverified", "partially_fixed")
_CLASS_EN = {
    "template_scope_missing": "the page's template is built without its directives (the component is not declared in a module the app loads), so only the static title shows",
    "view_not_refreshed": "the data reaches the page but the view is never refreshed after it arrives",
    "async_never_settles": "the data arrives but the loading state never ends (the stream never completes)",
    "binding_mismatch": "the data arrives but the page reads a different field than the one holding it",
    "route_param_mismatch": "the request is sent with a wrong/empty id instead of the page's id",
    "request_failed": "the data request fails",
    "request_never_sent": "the data request is never sent",
    "js_error": "a script error stops the rendering",
    "data_empty": "the server returned no data and the page shows exactly that",
}


def compact(rep: dict) -> dict:
    keep = ("outcome", "confirmed", "url", "located_by", "framework", "framework_version", "front",
            "observations", "hypotheses", "root_cause", "mechanism", "why_minimal", "fix_edits", "test_file",
            "diff", "after", "ask", "why", "edits_for_observation", "bisection", "shots", "shot_links",
            "verification_attempts", "mock", "chain", "dry_run", "run_dir", "test_infra", "remaining",
            "confirmed_chain", "fail_stage", "fail_why", "unmapped_paths", "uncertain", "series", "evidence")
    out = {k: rep.get(k) for k in keep if rep.get(k) is not None}
    va = out.get("verification_attempts") or []
    out["verification_attempts"] = [{k: v.get(k) for k in ("red", "green", "infra") if v.get(k) is not None}
                                    for v in va][-3:]
    for c in out.get("chain") or []:
        c.pop("injects", None)
    return json.loads(json.dumps(out, default=str))


def _target(rep: dict) -> dict:
    t = ((rep.get("observations") or {}).get("targets") or [{}])
    return t[-1] if t else {}


def customer_card(rep: dict, lang: str = "ar") -> str:
    o = rep.get("outcome")
    c = rep.get("confirmed") or ""
    url = rep.get("url") or ""
    t = _target(rep)
    ar = (lang or "ar").startswith("ar")
    obs = rep.get("observations") or {}
    stuck = (obs.get("leaf_text_final") or "")[:80].replace("\n", " ")
    if o in _CONFIRMED and c in _FRONT_DEFECT:
        if ar:
            lines = [f"🔬 قبل أي تعديل شغّلت الواجهة بنسخة تجريبية وفتحت {url} — المشكلة ظهرت عندي متل ما وصفتها.",
                     f"• طلب البيانات رجع {t.get('status') or '200'}، والصفحة ضلّت على: «{stuck}»",
                     f"• السبب (مثبت بالتجربة): {_CLASS_AR.get(c, c)}."]
            if o == "fixed_verified":
                lines.append("• جهّزت إصلاحاً صغيراً مع اختبار بيفشل على الكود الحالي وبينجح مع الإصلاح، "
                             "وبعد الإصلاح الصفحة عرضت البيانات. رح يوصلك PR فيه الدليل قبل/بعد.")
            else:
                lines.append("• Squad رح يكمّل على هالسبب بالذات، والإصلاح ما بينعلَم «تم» إلا بعد ما يثبت الاختبار.")
            return "\n".join(lines)
        lines = [f"🔬 Before changing any code I ran the front end in a sandbox and opened {url} — "
                 "the problem reproduced exactly as described.",
                 f"• The data request returned {t.get('status') or '200'}, yet the page stayed on: \"{stuck}\"",
                 f"• Cause (confirmed by the run): {_CLASS_EN.get(c, c)}."]
        if o == "fixed_verified":
            lines.append("• A minimal fix is ready with a test that fails on the current code and passes with "
                         "the fix; with the fix the page renders the data. The PR carries the before/after evidence.")
        else:
            lines.append("• Squad continues on exactly this cause; the fix is not marked done until a test proves it.")
        return "\n".join(lines)
    if o == "data_empty":
        ex = (t.get("bytes") or 0)
        if ar:
            return "\n".join([
                f"🔬 فتحت {url} بنسخة تجريبية: الخادم رجّع {t.get('status') or 200} بس بدون بيانات "
                f"({ex} بايت)، والصفحة عرضت هالشي بالضبط — يعني العرض سليم والمشكلة بالبيانات نفسها.",
                "قبل ما نعدّل أي كود، ابعتلي لو سمحت:"] + [f"• {a}" for a in _ask_ar(rep)])
        return "\n".join([f"🔬 I opened {url} in a sandbox: the server answered {t.get('status') or 200} with NO "
                          "data and the page showed exactly that — the rendering is fine, the data is missing.",
                          "Before any code change, please send:"] + [f"• {a}" for a in rep.get("ask") or []])
    # not reproduced / unconfirmed / not runnable / needs evidence
    if ar:
        seen = []
        if url:
            seen.append(f"فتحت {url} بنسخة تجريبية")
        if t:
            seen.append(f"طلب البيانات رجع {t.get('status')}")
        if o == "not_reproduced":
            seen.append("والصفحة عرضت البيانات عندي")
        elif o == "not_runnable":
            seen = [f"ما قدرت شغّل الواجهة بنسخة تجريبية ({rep.get('why') or ''})"]
        head = "🔬 جرّبت أعيد المشكلة قبل أي تعديل: " + "، ".join(seen) + "." if seen else \
            "🔬 جرّبت أعيد المشكلة قبل أي تعديل وما قدرت أثبت السبب."
        return "\n".join([head, "ما رح خمّن سبب جديد. ساعدني بالدليل التالي:"] +
                         [f"• {a}" for a in _ask_ar(rep)])
    head = "🔬 I tried to reproduce the problem before changing code"
    if o == "not_reproduced":
        head += f": {url} rendered the data in the sandbox."
    elif o == "not_runnable":
        head += f", but could not run the front end ({rep.get('why') or ''})."
    else:
        head += " and could not confirm a cause."
    return "\n".join([head, "I won't guess a new cause. Please send:"] + [f"• {a}" for a in rep.get("ask") or []])


def _ask_ar(rep: dict) -> list:
    out = []
    for a in rep.get("ask") or []:
        al = a.lower()
        if "url" in al:
            out.append("رابط الصفحة بالضبط (من شريط العنوان)")
        elif "har" in al or "response" in al:
            out.append("ملف HAR أو نسخة من رد طلب البيانات (أدوات المطوّر ← Network ← الطلب ← Response)")
        elif "screenshot" in al:
            out.append("لقطة شاشة للصفحة مع الـ Console")
        elif "id" in al:
            out.append("رقم السجل اللي فتحته (الرقم اللي بالرابط)")
        else:
            out.append(a)
    return out or ["رابط الصفحة + نسخة من رد طلب البيانات (Network → Response)"]


def root_cause(rep: dict) -> Optional[dict]:
    if rep.get("outcome") not in _CONFIRMED:
        return None
    edits = rep.get("fix_edits") or []
    chain = rep.get("chain") or []
    leaf = chain[-1] if chain else {}
    ev = []
    for h in rep.get("hypotheses") or []:
        if h.get("cls") == rep.get("confirmed"):
            ev += h.get("evidence") or []
    return {"file": (edits[0]["file"] if edits else leaf.get("file") or ""), "line": int(leaf.get("line") or 0),
            "symbol": leaf.get("name") or "", "divergence": str(rep.get("root_cause") or "")[:600],
            "minimal_fix_target": "; ".join(f"{e['file']}" for e in edits)[:300] or "",
            "confidence": 0.95 if rep.get("outcome") == "fixed_verified" else 0.8, "project_id": "",
            "source": "reproduced", "evidence": ev[:8]}


def prompt_block(rep: Optional[dict]) -> str:
    if not isinstance(rep, dict) or not rep.get("outcome"):
        return ""
    o = rep["outcome"]
    if rep.get("uncertain"):
        return uncertain_block(rep)
    if o not in _CONFIRMED + ("data_empty",):
        return ""
    lines = ["RUNTIME DIAGNOSIS — Squad reproduced this in a sandbox run of the real front end BEFORE any code.",
             f"Page: {rep.get('url')} · confirmed class: {rep.get('confirmed')} · located by: {rep.get('located_by')}"]
    for h in rep.get("hypotheses") or []:
        if h.get("cls") == rep.get("confirmed"):
            lines += ["- " + e for e in (h.get("evidence") or [])[:6]]
        elif h.get("status") == "ruled_out":
            lines.append(f"- ruled out {h.get('cls')}: " + "; ".join(h.get("against") or [])[:200])
    if o == "data_empty":
        lines.append("RULE: the front renders correctly — do NOT change front-end rendering code for this request.")
        return "\n".join(lines)
    if rep.get("root_cause"):
        lines.append("Root cause: " + str(rep["root_cause"])[:1200])
    if o == "fixed_verified":
        tf = rep.get("test_file") or {}
        lines += ["VERIFIED in the sandbox: the test below FAILS on the current code and PASSES with the fix; "
                  "with the fix the page renders the data.",
                  f"Failing test ({tf.get('path')}):", "\x60\x60\x60", str(tf.get("content") or "")[:5000], "\x60\x60\x60",
                  "Minimal fix (diff):", "\x60\x60\x60diff", str(rep.get("diff") or "")[:5000], "\x60\x60\x60",
                  "RULES: implement exactly this fix; add this test ONLY if the customer asked for tests "
                   "(otherwise the sandbox run above is the proof — no test file in the change). " + "Do not change other files or ancestors. If you believe it is wrong, stop and "
                  "say why instead of guessing."]
    elif o == "partially_fixed" and rep.get("diff"):
        lines += ["PARTLY VERIFIED in the sandbox: the fix below made its test go red→green, but the page still "
                  f"shows a problem ({rep.get('remaining') or 'not confirmed'}).",
                  "Verified fix so far (diff):", "\x60\x60\x60diff", str(rep.get("diff") or "")[:5000], "\x60\x60\x60",
                  "RULES: keep this fix" + " (its test only if the customer asked for tests); the remaining "
                                            "problem still needs its own reproduction first."]
    else:
        lines.append("RULES: the cause above is confirmed; the minimal fix — a test that reproduces it only "
                     "if the customer asked for tests.")
        if rep.get("test_infra"):
            lines.append(f"NOTE: the sandbox test run could not finish ({rep['test_infra']}: builder memory cap) — "
                         "the fix is NOT verified; do not report it as fixed until the step's own tests prove it.")
    return "\n".join(lines)[:12000]


def pr_section(rep: Optional[dict]) -> str:
    if isinstance(rep, dict) and rep.get("uncertain"):
        return uncertain_pr_section(rep)
    if not isinstance(rep, dict) or rep.get("outcome") != "fixed_verified":
        return ""
    t = _target(rep)
    obs = rep.get("observations") or {}
    after = rep.get("after") or {}
    va = (rep.get("verification_attempts") or [{}])[-1]
    links = rep.get("shot_links") or {}
    rows = [
        "## 🔬 Reproduced before fixing (Squad runtime diagnosis)",
        "",
        f"Page **{rep.get('url')}** in a sandbox build of this repo, API answered by a route-faithful mock "
        f"of the back end's contract ({((rep.get('mock') or {}).get('target') or [{}])[0].get('source', '')}).",
        "",
        "| | before (current code) | after (this PR) |",
        "|---|---|---|",
        f"| data request | {t.get('status')} at {t.get('t_end')} ms | same |",
        f"| page text | {str(obs.get('leaf_text_final') or '')[:90]!s} | {str(after.get('leaf_text_final') or '')[:90]!s} |",
        f"| test {((rep.get('test_file') or {}).get('path') or '')} | "
        f"{'🔴 fails' if va.get('red') else '?'} | {'🟢 passes' if va.get('green') else '?'} |",
        "",
        f"Confirmed class: **{rep.get('confirmed')}** — " + str(rep.get("root_cause") or "")[:600],
    ]
    if links:
        rows += ["", "Screenshots: " + " · ".join(f"[{k}]({v})" for k, v in links.items() if v)]
    if rep.get("edits_for_observation"):
        rows += ["", "<details><summary>diagnostic-build edits (not part of this PR)</summary>", ""] + [
            f"- {n}" for n in rep["edits_for_observation"]] + ["", "</details>"]
    return "\n".join(rows)


def pr_section_for(spec_id: str) -> str:
    """PR hook: the section from the spec's session data ('' on anything)."""
    if not spec_id:
        return ""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT data FROM v2_sessions WHERE id = %s OR id = "
                        "(SELECT session_id FROM specs WHERE id = %s LIMIT 1) LIMIT 1", (spec_id, spec_id))
            row = cur.fetchone()
        data = (row.get("data") if hasattr(row, "get") else row[0]) if row else None
        if isinstance(data, str):
            data = json.loads(data)
        return pr_section((data or {}).get(SESSION_KEY))
    except Exception:  # noqa: BLE001
        _log.debug("runtime_diag.swallowed", where="report.py:237")
        return ""


def upload_shots(rep: dict, key_prefix: str) -> dict:
    """Screenshots → the goal-run shot store (durable owner links). {} on failure."""
    try:
        from initiatives import goal_run  # noqa: PLC0415
        rec = {"shots": [{"path": k, "file": v} for k, v in (rep.get("shots") or {}).items()
                         if v and os.path.isfile(v)]}
        if (rep.get("after") or {}).get("shot"):
            rec["shots"].append({"path": "after_fixed", "file": rep["after"]["shot"]})
        goal_run._upload_shots(rec, key_prefix)
        return {s["path"]: s.get("link") or "" for s in rec["shots"]}
    except Exception:  # noqa: BLE001
        _log.debug("runtime_diag.swallowed", where="report.py:251")
        return {}


# ── repro loop fix (2026-11-03): one card in the shared layout, never the same ask twice ──

ASK_LINES = {
    "url": ("the exact page URL (from the address bar)", "رابط الصفحة بالضبط (من شريط العنوان)"),
    "screenshot": ("a screenshot of the page plus the browser console", "لقطة شاشة للصفحة مع الـ Console"),
    "har": ("a HAR export or the response of the data request (DevTools → Network → the request → Response)",
            "ملف HAR أو نسخة من رد طلب البيانات (أدوات المطوّر ← Network ← الطلب ← Response)"),
    "steps": ("the exact steps you take before the page gets stuck", "الخطوات اللي بتعملها بالضبط قبل ما تعلق الصفحة"),
    "record_id": ("the record id you opened (the number in the page URL)", "رقم السجل اللي فتحته (الرقم اللي بالرابط)"),
}
_GENERIC_WHY = {
    "needs_evidence": ("I couldn't tell which page shows the problem", "ما قدرت حدّد أي صفحة فيها المشكلة"),
    "not_runnable": ("I couldn't run the front end in a sandbox", "ما قدرت شغّل الواجهة بنسخة تجريبية"),
    "not_reproduced": ("the page showed its data in my sandbox — the problem didn't appear",
                       "الصفحة عرضت بياناتها بالنسخة التجريبية — المشكلة ما ظهرت عندي"),
    "unconfirmed": ("the run didn't single out one cause", "التجربة ما حدّدت سبب واحد"),
    "error": ("the diagnosis itself failed", "التشخيص نفسه فشل"),
}


def why_line(rep: dict, lang: str = "ar") -> str:
    """ONE plain line: why the reproduction did not prove the cause."""
    ar = (lang or "ar").startswith("ar")
    fw = rep.get("fail_why") or {}
    if fw.get("ar" if ar else "en"):
        return fw["ar" if ar else "en"]
    g = _GENERIC_WHY.get(str(rep.get("outcome") or ""), _GENERIC_WHY["unconfirmed"])
    return g[1 if ar else 0]


def layout_card(rep: dict, lang: str = "ar", *, decision: str, ask: Optional[list] = None) -> str:
    """The FINAL diagnosis message in the shared card layout (chat/card_layout).
    decision: proceed (cause reproduced) | proceed_uncertain (not proven, the fix goes on with
    the uncertainty stated) | ask (ONE item the customer has NOT given yet)."""
    from chat import card_layout as cl  # noqa: PLC0415
    ar = (lang or "ar").startswith("ar")
    if decision == "proceed":
        body = customer_card(rep, lang)
        lines = [ln.lstrip("• ").strip() for ln in body.split("\n")[1:] if ln.strip()]
        return cl.compose(cl.Layout(emoji="🔬", title="أثبتت السبب قبل التعديل" if ar else "Cause reproduced first",
                                    lang=lang, what=lines[:3]))
    why = why_line(rep, lang)
    url = rep.get("url") or ((rep.get("unmapped_paths") or [""])[0])
    what = [("جرّبت أعيد المشكلة على " + url if url else "جرّبت أعيد المشكلة بنسخة تجريبية") if ar else
            ("I tried to reproduce it on " + url if url else "I tried to reproduce it in a sandbox"),
            ("ما قدرت أثبت السبب: " if ar else "I couldn't prove the cause: ") + why]
    if decision == "ask":
        items = [ASK_LINES.get(k, (k, k))[1 if ar else 0] for k in (ask or [])][:1]
        return cl.compose(cl.Layout(emoji="🔬", title="ناقصني دليل واحد" if ar else "One piece of evidence missing",
                                    lang=lang, what=what,
                                    sections=[("ابعتلي لو سمحت:" if ar else "Please send:", ["• " + i for i in items])],
                                    rec=("ما رح خمّن سبب جديد قبل هالدليل." if ar
                                         else "I won't guess a new cause before that.")))
    return cl.compose(cl.Layout(emoji="🔬", title="مكمّل على الإصلاح" if ar else "Continuing with the fix",
                                lang=lang, what=what,
                                rec=("مكمّل على الإصلاح بالمعلومات اللي بعتّها، ورح أكتب بالـ PR إنو السبب مش مثبت بالتجربة."
                                     if ar else "I'm continuing the fix with what you sent; the PR will say the cause "
                                                "is not proven by a reproduction.")))


def uncertain_block(rep: Optional[dict]) -> str:
    """spec_gen / planner / executor block for a run that did NOT prove the cause."""
    if not isinstance(rep, dict) or not rep.get("uncertain"):
        return ""
    lines = ["RUNTIME DIAGNOSIS — NOT PROVEN. Squad tried to reproduce this page in a sandbox before any code "
             "and could NOT confirm the cause.",
             f"Why the reproduction failed ({rep.get('fail_stage') or rep.get('outcome')}): {why_line(rep, 'en')}"]
    if rep.get("url") or rep.get("unmapped_paths"):
        lines.append(f"Page the customer gave: {rep.get('url') or rep['unmapped_paths'][0]}")
    lines.append("RULES: do not claim a proven root cause; state this uncertainty in the PR description; keep the "
                 "change minimal and verifiable on that page.")
    return "\n".join(lines)


def uncertain_pr_section(rep: Optional[dict]) -> str:
    if not isinstance(rep, dict) or not rep.get("uncertain"):
        return ""
    page = rep.get("url") or ((rep.get("unmapped_paths") or [""])[0])
    return "\n".join(["## ⚠️ Cause not proven by a reproduction (Squad runtime diagnosis)", "",
                      f"Squad tried to reproduce {('**' + page + '**') if page else 'the page'} in a sandbox before "
                      f"changing code and could not confirm the cause — {why_line(rep, 'en')} "
                      f"(stage: {rep.get('fail_stage') or rep.get('outcome')}).",
                      "", "This PR is a best-effort fix based on the customer's report; verify it on that page."])


__all__ = ["SESSION_KEY", "compact", "customer_card", "prompt_block", "root_cause", "pr_section",
           "pr_section_for", "upload_shots", "layout_card", "why_line", "uncertain_block", "uncertain_pr_section",
           "ASK_LINES"]
