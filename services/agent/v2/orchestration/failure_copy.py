"""v2/orchestration/failure_copy.py — clear customer copy for failed steps and the
final summary.

Incident 2026-10-21 ~10:55 UTC (Slack, Example-Academy/superagent PR #19,
session 6a34b579): step 5/5 (a docs todo) failed on our own GATE 3, and the
customer got
  * the step message: "⚠️ needs attention / ⚠️ Todo did not fully succeed /
    ❌ Super Agent — this one didn't land — please send it again."
  * the summary: "⚠️ Partly done — 1 pull request ready, 1 couldn't be
    completed." … "❌ Super Agent — this one didn't land on our end — please
    send the task again, and if it keeps failing rephrase it with a bit more
    detail about what should happen."
Problems: resend/rephrase advice for OUR failure, the failure reported in
three places, and counting that mixed PRs with steps.

Rules implemented here:
  * ONE honest reason per failed step (plain words, no internal jargon) + ONE
    "what happens next / what you can do" line. NEVER "send it again" /
    "rephrase it" for an internal failure. No per-step retry reply exists on a
    finished session, so none is offered.
  * The step message shows the ❌ once; the final summary lists each failed
    step ONCE ("❌ *Step 5* — <reason>.") and counts in STEPS:
    "⚠️ Partly done — 4 of 5 steps done, in 1 pull request; step 5 not done."
  * Customer language: these are English source strings; the outbound
    audience/localize layer (v2/customer_outbound.py) renders them in the
    session language and audience level as for every other message.

Flag off → callers keep their legacy copy byte-for-byte.
"""

from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.failure_copy")

CLEAR_REASON: dict[str, str] = {
    "app_token":         "Squad hit a temporary problem while preparing your repositories",
    "heartbeat_stall":   "the work was interrupted mid-run inside Squad",
    "auth_degraded":     "GitHub access dropped partway through, so I stopped before pushing anything",
    "auth":              "GitHub sign-in kept failing for this repository",
    "repo_missing":      "the repository for this step couldn't be found (renamed, deleted or moved?)",
    "clarification_unanswered": "I asked a question about this step and didn't get an answer",
    "clone":             "I couldn't download the repository for this step",
    "build":             "the build kept failing before anything could be pushed",
    "workspace_state":   "the working copy got into a state I couldn't recover from automatically",
    "planner_blocked":   ("I couldn't find a concrete change to make in the code for this part, so I "
                          "stopped rather than guess — this is a Squad-side problem, not your request"),
    "manual_step":       "this is a settings change outside the code, not a code change",
    "executor_no_writes": ("I went through the code but couldn't complete the edits automatically — "
                           "this is a Squad-side problem, not your request"),
    "executor_docs_only": "the change came back as documentation only, without the code edit this step needs",
    "clarification_budget_exhausted": "I couldn't pin down one detail without going in circles, so I paused it",
    "analyzer_empty":    "I couldn't get a clear enough picture of the code to make this change automatically",
    "planner_summary_dirty": "the change was drafted but didn't pass Squad's write-up quality check",
    "analyzer_gate_blocked": "the review wasn't concrete enough to act on safely",
    "stalled":           "this step stalled mid-run inside Squad",
    "unknown":           "it couldn't be completed automatically",
}
NEXT_DEFAULT = "Nothing was changed for it — you can make this change by hand, and it's logged for review."
NEXT_DEFAULT_AR = "ما تغيّر شي بهالخطوة — فيك تعمل هالتعديل يدوياً، وهي مسجّلة للمراجعة."
# verifyfix 2026-11-12: never a generic «do it by hand» — a
# concrete manual action is named only by the manual-steps copy; everything else
# says what happened and that it is logged.
NEXT_PLAIN = "Nothing was changed for this step, and it's logged for review."
NEXT_PLAIN_AR = "ما تغيّر شي بهالخطوة، وهي مسجّلة للمراجعة."
PLANNER_REASON = ("I read the code for this step and stopped without changing anything — what I found and "
                  "what is missing: «{reason}»")


def _plain_next() -> bool:
    return True


def next_default(lang: str = "") -> str:
    ar = (lang or "").lower().startswith("ar")
    if _plain_next():
        return NEXT_PLAIN_AR if ar else NEXT_PLAIN
    return NEXT_DEFAULT_AR if ar else NEXT_DEFAULT
_ADMIN_GH = "Nothing was pushed — an admin can check the Squad GitHub App installation for this repository."
_TELL_ME = "Nothing was changed — tell me that detail in a new message whenever you'd like it done."
CLEAR_NEXT: dict[str, str] = {
    "auth_degraded": _ADMIN_GH,
    "auth": _ADMIN_GH,
    "repo_missing": "Nothing was changed — please check the repository name and access in Squad.",
    "clarification_unanswered": _TELL_ME,
    "clarification_budget_exhausted": _TELL_ME,
    "manual_step": "",
}
_DOCS_FRAMED = ("unknown", "executor_no_writes", "executor_docs_only", "analyzer_empty",
                "stalled", "heartbeat_stall")


def enabled() -> bool:
    return True


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _classify(error_text: str) -> str:
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause  # noqa: PLC0415
    return _classify_failure_cause(error_text or "")


def _manual_text(cause: str, error_text: str) -> Optional[str]:
    """The manual-steps module's own (already resend-free) copy, or None."""
    from v2.orchestration import manual_steps as _manual  # noqa: PLC0415
    if cause == "planner_blocked" and _manual.error_says_noncode(error_text):
        return _manual.NONCODE_BLURB
    if cause == "manual_step":
        return _manual.customer_text(error_text) or None
    return None
# A PR-branch read miss = the reason names the PR AND says what we read was the
# base / a copy without it — or literally asks for the branch to be made available.
_PR_MENTION = re.compile(r"(\bpr\b|pull request|طلب الدمج|طلب السحب|الـ ?PR)", re.I)
_BASE_SIDE = re.compile(
    r"(base (?:version|branch|revision|copy)|default branch|main branch|"
    r"not (?:your|the) (?:open )?(?:pr|pull request)(?:'s)? branch|"
    r"not in the (?:local )?(?:clone|copy|checkout)|copy of the repository i can see|"
    r"الفرع (?:الأساسي|الاساسي|الرئيسي)|النسخة (?:الأساسية|الاساسية))", re.I)
_ASK_BRANCH = re.compile(r"make the (?:pr |pull request )?branch available", re.I)
_REPO_SIDE = re.compile(
    r"(repositor(?:y|ies) (?:is not|isn't|wasn't|was not) (?:available|accessible|cloned)|"
    r"(?:couldn't|could not|cannot|can't) (?:access|open|clone) the repositor|"
    r"no (?:local )?(?:clone|checkout) (?:of|for) (?:the|this) repositor|"
    r"(?:ما قدرت|لم أتمكن من) (?:افتح|أفتح|الوصول|أصل)[^.]{0,20}(?:المستودع|الريبو))", re.I)
HONEST_REASON = {
    "pr_branch": ("I was reading the main branch of the repository instead of your open pull "
                  "request's branch, so the code this fix is about wasn't visible to me — that's "
                  "a Squad-side problem, not your request"),
    "repo_access": ("I couldn't open the repository or branch this step needs — that's "
                    "a Squad-side problem, not your request"),
}
HONEST_REASON_AR = {
    "pr_branch": ("كنت عم اقرأ الفرع الرئيسي بدل فرع الـPR المفتوح، فما شفت الكود يلي بدو التصليح — "
                  "هي مشكلة من جهة Squad، مش من طلبك"),
    "repo_access": "ما قدرت افتح المستودع أو الفرع يلي بتحتاجه هالخطوة — هي مشكلة من جهة Squad، مش من طلبك",
}
HONEST_NEXT = ("Nothing was changed. There's nothing you need to do with the branch — Squad is "
               "fixing this on its side.")
HONEST_NEXT_AR = "ما تغيّر شي. ما في شي لازم تعمله بالفرع — Squad عم يصلّحها من جهته."


def honest_enabled() -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        _log.debug("failure_copy.honest_flag_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def honest_block_kind(error_text: str) -> str:
    """PURE. 'pr_branch' | 'repo_access' | '' for a planner-block reason."""
    t = error_text or ""
    if _ASK_BRANCH.search(t) or (_PR_MENTION.search(t) and _BASE_SIDE.search(t)):
        return "pr_branch"
    if _REPO_SIDE.search(t):
        return "repo_access"
    return ""


def honest_block_copy(error_text: str, lang: str = "") -> Optional[tuple[str, str]]:
    """(reason, next) for a product-side planner block, or None (not one / flag off)."""
    kind = honest_block_kind(error_text)
    if not kind or not honest_enabled():
        return None
    _log.info("failure_copy.honest_block_card", kind=kind)
    if (lang or "").lower().startswith("ar"):
        return HONEST_REASON_AR[kind], HONEST_NEXT_AR
    return HONEST_REASON[kind], HONEST_NEXT


def customer_failure(error_text: str, *, docs: bool = False, lang: str = "") -> tuple[str, str]:
    """(reason, next_step) for a failed step. `reason` is one clause without a
    trailing period; `next_step` one sentence (may be ""). `docs=True` frames
    a documentation todo as "the docs step". Never exposes the raw error.
    2026-11-04: a step whose attempts all wrote nothing says WHY in plain words
    (`lang` = the reader's language; zero_change_replan.customer_reason)."""
    from v2.orchestration import zero_change_replan as _zcr  # noqa: PLC0415
    if _classify(error_text) == "planner_blocked" and (hc := honest_block_copy(error_text, lang)):
        return hc
    if _classify(error_text) == "planner_blocked" and _plain_next() and (pr := _planner_reason(error_text)):
        return PLANNER_REASON.format(reason=pr.rstrip(". ")), next_default()   # the planner's own words
    if _zcr.EXHAUST_PREFIX in (error_text or ""):
        if refused_reason(error_text):   # English source, language layer renders it
            return _zcr.customer_reason(error_text, lang), next_default()
        return _zcr.customer_reason(error_text, lang), next_default(lang)
    cause = _classify(error_text)
    manual = _manual_text(cause, error_text)
    if manual:
        return manual.rstrip(". "), ""
    reason = CLEAR_REASON.get(cause) or CLEAR_REASON["unknown"]
    if docs and cause == "executor_docs_only":
        reason = "Squad's safety check expected a code change and rejected the documentation edit"
    if docs and cause in _DOCS_FRAMED:
        reason = ("the docs step couldn't be completed automatically" if cause == "unknown"
                  else f"the docs step couldn't be completed automatically: {reason}")
    return reason, CLEAR_NEXT.get(cause, next_default())


def _planner_reason(error_text: str) -> str:
    from v2.orchestration import verified_step as _vs  # noqa: PLC0415
    return _vs.planner_reason(error_text)[:300]


def refused_reason(error_text: str) -> bool:
    """An exhausted zero-change step whose writes were REFUSED on our side
: its reason is composed in English."""
    from v2 import tool_refusal as _tr  # noqa: PLC0415
    return bool(_tr.enabled() and _tr.parse_token(error_text))


def scrub(error_text: str) -> str:
    """Flag-on body of spec_pipeline_v2.scrub_error_for_customer."""
    manual = _manual_text(_classify(error_text), error_text)
    if manual:
        return manual
    reason, nxt = customer_failure(error_text)
    return f"{reason}." + (f" {nxt}" if nxt else "")


def cascade_message(cause: str, threshold: int, remaining: int) -> str:
    """Cascade-abort notice (flag on), or "" so the caller keeps legacy copy."""
    if not enabled():
        return ""
    reason = CLEAR_REASON.get(cause) or CLEAR_REASON["unknown"]
    nxt = CLEAR_NEXT.get(cause, "")
    return (f"🛑 Stopped after {threshold} steps in a row failed for the same reason — {reason}.\n\n"
            f"The remaining {remaining} step(s) were skipped; the steps already done are kept."
            + (f" {nxt}" if nxt else ""))


def todo_is_docs(todo: Optional[dict]) -> bool:
    """Is this todo's intent documentation (v2/docs_todo.classify_todo_kind)?
    Reads the flat todo dict and its `data` jsonb. Never raises."""
    try:
        from v2 import docs_todo as _dt  # noqa: PLC0415
        t = dict(todo or {})
        d = t.get("data") if isinstance(t.get("data"), dict) else {}

        def g(k: str):
            return t.get(k) or d.get(k)
        return _dt.classify_todo_kind(
            title=g("title") or g("primary_artifact") or "", description=g("description") or "",
            done_when=g("done_when") or "", todo_type=g("todo_type") or "",
            touches_files_glob=g("touches_files_glob") or [],
        ) == "docs"
    except Exception as e:  # noqa: BLE001
        _log.debug("failure_copy.todo_kind_failed", error=str(e)[:120])
        return False


def step_failure_lines(todo: dict, todo_result: dict, idx: int, total: int, lines: list[str]) -> list[str]:
    """Per-todo message for a failed/partial step: ❌ header (⚠️ when some
    project succeeded), one reason line per failed project, ONE next line.
    `lines` = [legacy header, _desc_, ""] built by the caller."""
    ms_list = todo_result.get("milestones") or []
    any_ok = any(ms.get("ok") for ms in ms_list)
    out = list(lines)
    out[0] = (f"\n⚠️ *Step {idx + 1} of {total} — partly done*" if any_ok
              else f"\n❌ *Step {idx + 1} of {total} — not done*")
    docs = todo_is_docs(todo)
    for ms in ms_list:
        pname = ms.get("project_name") or "?"
        if ms.get("ok"):
            url = ms.get("preview_url") or ms.get("pr_url") or ""
            out.append(f"✅ *{pname}*" + (f" — {url}" if url else ""))
        elif ms.get("no_diff"):
            from v2 import owner_internals as _oi  # noqa: PLC0415 — one plain line
            if _oi.enabled():
                out.append(_oi.no_change_line(pname))
                continue
            from v2.orchestration import verified_step as _vs  # noqa: PLC0415
            out += _vs.step_lines(ms, f"ℹ️ *{pname}* — {ms.get('no_diff_reason') or 'no changes needed'}",
                                  todo_result.get("reader_lang") or "")
    failed = [ms for ms in ms_list if not ms.get("ok") and not ms.get("no_diff")]
    nxt = ""
    for ms in failed:
        reason, n = customer_failure(ms.get("error") or "", docs=docs, lang=todo_result.get("reader_lang") or "")
        out.append(f"{_cap(reason)}." if len(ms_list) <= 1
                   else f"❌ *{ms.get('project_name') or '?'}* — {reason}.")
        nxt = nxt or n
    if not ms_list:
        reason, nxt = customer_failure(todo_result.get("error") or "", docs=docs,
                                       lang=todo_result.get("reader_lang") or "")
        out.append(f"{_cap(reason)}.")
    if nxt:
        out.append(nxt)
    return out


# ── final summary: count in steps ──────────────────────────────────────────

def steps_phrase(nums) -> str:
    """[5] → "step 5"; [3, 5] → "steps 3 and 5"; [1,2,3] → "steps 1–3"."""
    ns = sorted(set(nums))
    if not ns:
        return ""
    if len(ns) == 1:
        return f"step {ns[0]}"
    if len(ns) > 2 and ns == list(range(ns[0], ns[-1] + 1)):
        return f"steps {ns[0]}–{ns[-1]}"
    return "steps " + ", ".join(str(n) for n in ns[:-1]) + f" and {ns[-1]}"


def stamp_steps(completed: list, todo_ids: list) -> None:
    """Finalize: stamp each milestone row with its STEP number (1-based position
    of its todo) + steps_total, so the summary can count in steps."""
    order = [t for t in (todo_ids or []) if t]
    for todo_result in completed or []:
        tid = (todo_result or {}).get("todo_id") or ""
        for ms in (todo_result or {}).get("milestones") or []:
            if isinstance(ms, dict) and tid:
                ms.update(step_fields(tid, order))


def step_fields(todo_id: str, todo_ids: list) -> dict:
    order = [t for t in (todo_ids or []) if t]
    if not todo_id or todo_id not in order:
        return {}
    return {"todo_id": todo_id, "step_no": order.index(todo_id) + 1, "steps_total": len(order)}


def _row_failed(r: dict) -> bool:
    return (not r.get("ok") and not r.get("no_changes") and not r.get("no_diff")
            and not r.get("finalize_pr_blocked_no_base")
            and not r.get("finalize_pr_blocked_deploy_scope") and not r.get("manual_step"))


def summary_steps(results: list) -> Optional[dict]:
    """Steps view of the final results, or None (flag off / rows not stamped)."""
    rows = [r for r in (results or []) if isinstance(r, dict)]
    if not rows or not enabled() or not all(isinstance(r.get("step_no"), int) for r in rows):
        return None
    total = max(int(r.get("steps_total") or 0) for r in rows)
    if total <= 0:
        return None
    by_step: dict[int, list] = {}
    for r in rows:
        by_step.setdefault(int(r["step_no"]), []).append(r)
    failed = sorted(n for n, rs in by_step.items() if any(_row_failed(x) for x in rs))
    done = sum(1 for rs in by_step.values() if all(x.get("ok") or x.get("no_changes") or x.get("no_diff") for x in rs))
    return {"total": total, "done": done, "failed": failed, "rendered": set(), "next": "", "rows": rows}


def summary_header(st: Optional[dict], pr_count: int, fail_count: int, no_base: int,
                   deploy_scope: int, manual: int) -> str:
    """Step-counted header for a non-clean outcome, or "" (caller keeps its own).
    Keeps the "⚠️ Partly done" / "❌ Couldn't finish" prefixes request_status keys on."""
    if not st or not (fail_count or no_base or deploy_scope or manual):
        return ""
    head = f"{st['done']} of {st['total']} steps done"
    not_done = f"{steps_phrase(st['failed'])} not done" if st["failed"] else ""
    if pr_count == 0:
        if not (fail_count or no_base):
            return ""  # all-manual / all-out-of-scope: the legacy ℹ️/🛠 headers are exact
        return f"*❌ Couldn't finish — {head}, no pull request was opened" + (f"; {not_done}" if not_done else "") + ".*"
    tail = [not_done] if not_done else []
    if manual:
        tail.append("a settings change outside the code is left for you")
    if no_base:
        tail.append("one repo still needs a base branch")
    if deploy_scope:
        tail.append("CI/CD / deploy setup is out of scope")
    pw = "1 pull request" if pr_count == 1 else f"{pr_count} pull requests"
    return f"*⚠️ Partly done — {head}, in {pw}" + (f"; {'; '.join(tail)}" if tail else "") + ".*"


def group_line(st: Optional[dict], group: list) -> str:
    """"_Steps 1–4 are in this pull request._" (steps mode) or ""."""
    if not st:
        return ""
    steps = sorted({int(g["step_no"]) for g in group if isinstance(g.get("step_no"), int)})
    if not steps:
        return ""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    if _cs.wants(st.get("lang")):   # a full sentence, localized once
        return _cs.group(_cap(steps_phrase(steps)), len(steps) > 1)
    return f"_{_cap(steps_phrase(steps))} {'is' if len(steps) == 1 else 'are'} in this pull request._"


def render_step_failure(st: Optional[dict], r: dict, singletons: list, lines: list) -> bool:
    """Steps mode: render a failed row's STEP once ("❌ *Step 5* — reason.").
    True = handled (caller skips its legacy line)."""
    if not st or not _row_failed(r) or "preflight_red_v2:" in (r.get("error") or ""):
        return False
    sn = int(r["step_no"])
    if sn not in st["rendered"]:
        st["rendered"].add(sn)
        errs = [x for x in singletons if x.get("step_no") == sn and _row_failed(x)]
        _err = (errs[0] if errs else r).get("error") or ""
        _named_step_failure(st, sn, r, errs or [r], _err, lines)
        return True
    return True


def _named_step_failure(st: dict, sn: int, r: dict, errs: list, err: str, lines: list) -> None:
    """«❌ Step 3 (Backend v1) — <reason>. Steps 1, 2 and 4 of Backend v1 are in pull
    request #426.» — one full English sentence (a card_sentences slot for a non-English
    reader, card-full-i18n); «Nothing was changed» only when the step has no commit."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2.orchestration import card_truth as _ct  # noqa: PLC0415
    lang = st.get("lang") or r.get("reader_lang") or ""
    full = _cs.wants(lang)
    reason, nxt = customer_failure(err, lang="" if full else (r.get("reader_lang") or ""))
    nxt = _ct.commit_aware(nxt, _ct.has_commit(errs))
    projs = sorted({x.get("project_name") or "?" for x in errs})
    tails = [t for t in (_ct.shipped_sentence({**x, "step_no": sn}, st.get("rows")) for x in errs) if t]
    sentence = f"*Step {sn} ({', '.join(projs)})* — {reason}." + "".join(f" {t}" for t in dict.fromkeys(tails))
    lines.append("❌ " + (_cs.slot(sentence) if full else sentence))
    st["next"] = st["next"] or (_cs.slot(nxt) if (full and nxt) else nxt)


def finish_step_failures(st: Optional[dict], lines: list) -> None:
    """ONE "what you can do" line after the failed-step lines."""
    if st and st["rendered"]:
        if st["next"]:
            lines.append(st["next"])
        lines.append("")


__all__ = ["CLEAR_NEXT", "CLEAR_REASON", "NEXT_DEFAULT", "cascade_message", "customer_failure",
           "enabled", "finish_step_failures", "group_line", "refused_reason", "render_step_failure", "scrub",
           "stamp_steps", "step_failure_lines", "step_fields", "steps_phrase", "summary_header",
           "summary_steps", "todo_is_docs"]
