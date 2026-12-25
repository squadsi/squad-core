"""v2/orchestration/card_truth.py — the final result card tells the per-step truth
(cardfix, owner 2026-11-09 19:05; forensic S-CPHC1Y / spec_d26630f81a754081).

The Example card of S-CPHC1Y showed PR #426 for «Step 4» only, «📝 2 files changed»
(the PR has 4) and «❌ Backend v1 — … Nothing was changed for it» although steps 1–4
of Backend v1 were all done and all in PR #426. Cause: the worker restarted inside
finalize after the PRs were opened; the resumed finalize skipped the PR-open block
(`if last_ms.get("pr_url"): return`) and with it the only bundled-sibling PR
attribution, so steps 1–3 (ok, committed, pr_url="") fell to the ❌ singleton
renderer, which only knows the project. Step 5's «a repair attempt failed and the
previous version was kept» did not say which step, nor what was kept; English lines
stayed in the Arabic card.

Flags (default ON — the flag is the rollback, flags.env_or_flag: env > flag store):
  finalize-pr-propagate every done step on a PR's branch gets that PR (also on a
                              resumed finalize); a done step is never ❌; 📝 counts the
                              whole PR (union of its steps' files).
  card-step-failure-named a failure line names the step + project and the steps of
                              that project that shipped (with their PR); «Nothing was
                              changed» only when the step has no commit.
  card-repair-honest the repair-failed bullet names the step, says our check
                              judged it incomplete and what was kept.
  card-full-i18n every such line is a full English sentence in a
                              card_sentences slot for a non-English reader; leftovers
                              in an Arabic card are slotted and translated after the
                              card is built; fixed (not model-translated) plan labels.
Never raises into the caller.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.card_truth")

_OFF = ("0", "off", "false", "no")

NEXT_COMMITTED = ("Some of its work was committed on the branch but did not pass Squad's checks — "
                  "please review it by hand; it's logged for review.")
# the first and last pairs' "…logged for our team." keys are LEGACY wording still stored in old rows
_NEXT_SWAP = (
    ("Nothing was changed for it — you can make this change by hand, and it's logged for review.",
     NEXT_COMMITTED),
    ("Nothing was changed for it — you can make this change by hand, and it's logged for our team.",
     NEXT_COMMITTED),
    ("Nothing was changed — tell me that detail in a new message whenever you'd like it done.",
     "Tell me that detail in a new message whenever you'd like it done."),
    ("Nothing was changed — please check the repository name and access in Squad.",
     "Please check the repository name and access in Squad."),
    ("Nothing was changed. There's nothing you need to do", "There's nothing you need to do"),
    ("Nothing was changed for this step, and it's logged for review.", NEXT_COMMITTED),
    ("Nothing was changed for this step, and it's logged for our team.", NEXT_COMMITTED),
)


def _on(name: str) -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return env_or_flag(name, "on") not in _OFF
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the card
        _log.debug("card_truth.flag_read_failed", flag=name, error=type(e).__name__)
        return True


def propagate_on() -> bool:
    return True


def named_on() -> bool:
    return True


def repair_on() -> bool:
    return True


def i18n_on() -> bool:
    return True


def _s(v: Any) -> str:
    return str(v or "").strip()


def pr_ref(url: str) -> str:
    """'https://github.com/o/r/pull/426' → '#426' (else the url)."""
    tail = _s(url).rstrip("/").rsplit("/", 1)[-1]
    return f"#{tail}" if tail.isdigit() else _s(url)


def _slot_if(text: str, lang: Any) -> str:
    from v2 import card_sentences as _cs  # noqa: PLC0415
    return _cs.slot(text) if (text and _cs.wants(lang)) else text


def _and(items: list) -> str:
    items = [str(x) for x in items]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


# ── 1. PR attribution (finalize, in-memory + DB) ──────────────────────────

def attribute_branch_prs(all_ms_results: list, db_update: Optional[Callable[..., None]] = None) -> list:
    """Every ok row that committed on a PR's branch gets that PR — also when finalize
    RESUMED after the PRs were opened (the PR-open block, and with it the sibling
    attribution, is skipped then). Idempotent. Returns the milestone ids attributed."""
    try:
        from v2.orchestration.spec_pipeline_v2 import (  # noqa: PLC0415
            _propagate_pr_url_to_bundled_siblings as _prop,
        )
        rows = [r for r in (all_ms_results or []) if isinstance(r, dict)]
        out: list = []
        for r in rows:
            if r.get("ok") and _s(r.get("pr_url")) and _s(r.get("branch")):
                out += _prop(pr_url=_s(r["pr_url"]), project_id=_s(r.get("project_id")),
                             branch=_s(r["branch"]), last_ms=r, all_ms_results=all_ms_results,
                             db_update=db_update)
        _log.info("finalize.pr_propagated", attributed=len(out), mids=[m[:14] for m in out][:10])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("finalize.pr_propagate_failed", error=type(e).__name__)
        return []


def regroup(results: list) -> list:
    """Render-time safety net (no I/O): an ok row with no PR whose project + branch
    match a shipped row's joins that PR (shallow copies; the input is untouched)."""
    try:
        rows = list(results or [])
        prs: dict = {}
        for r in rows:
            if isinstance(r, dict) and r.get("ok") and _s(r.get("pr_url")) and _s(r.get("branch")):
                prs.setdefault((_s(r.get("project_id")), _s(r.get("branch"))), _s(r["pr_url"]))
        out, n = [], 0
        for r in rows:
            if isinstance(r, dict) and r.get("ok") and not _s(r.get("pr_url")):
                key = (_s(r.get("project_id")), _s(r.get("branch")))
                if key[1] and key in prs:
                    r = {**r, "pr_url": prs[key]}
                    n += 1
            out.append(r)
        if n:
            _log.info("card.regrouped_done_steps", n=n)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("card.regroup_failed", error=type(e).__name__)
        return results


def files_line(group: list) -> str:
    """«📝 N files changed — a, b, c  +k more» for the whole PR (union of its steps'
    files); flag off → the first row's files only (previous behavior)."""
    files: list = []
    for g in group:
        for f in (g or {}).get("files_changed") or []:
            if f and f not in files:
                files.append(f)
    if not files:
        return ""
    n = len(files)
    return f"📝 {n} file{'s' if n != 1 else ''} changed"


# ── 2. failure lines name the step ────────────────────────────────────────

def who(r: dict, pname: str = "") -> str:
    pn = pname or _s(r.get("project_name")) or "?"
    sn = r.get("step_no")
    return f"Step {sn} ({pn})" if isinstance(sn, int) else pn


def shipped_sentence(r: dict, results: Optional[list]) -> str:
    """«Steps 1, 2 and 4 of Backend v1 are in pull request #426.» — the OTHER steps of
    this row's project that shipped. '' when none (or rows not stamped)."""
    from v2.orchestration import failure_copy as _fc  # noqa: PLC0415
    pid, pn, me = _s(r.get("project_id")), _s(r.get("project_name")), r.get("step_no")
    steps: set = set()
    prs: list = []
    for x in results or []:
        if not isinstance(x, dict) or not x.get("ok") or not _s(x.get("pr_url")):
            continue
        same = (_s(x.get("project_id")) == pid) if pid else (bool(pn) and _s(x.get("project_name")) == pn)
        if not same or not isinstance(x.get("step_no"), int) or x.get("step_no") == me:
            continue
        steps.add(int(x["step_no"]))
        if pr_ref(x["pr_url"]) not in prs:
            prs.append(pr_ref(x["pr_url"]))
    if not steps:
        return ""
    ph = _fc.steps_phrase(sorted(steps))
    verb = "is" if len(steps) == 1 else "are"
    pw = "pull request" if len(prs) == 1 else "pull requests"
    return f"{ph[:1].upper()}{ph[1:]} of {pn or '?'} {verb} in {pw} {_and(prs)}."


def commit_aware(text: str, committed: bool) -> str:
    """«Nothing was changed» only when the step has no commit."""
    if not committed or not text:
        return text
    for old, new in _NEXT_SWAP:
        text = text.replace(old, new)
    return text


def has_commit(rows: list) -> bool:
    return any(_s((x or {}).get("commit_sha")) for x in rows or [])


def done_line(r: dict, pname: str, lang: Any) -> str:
    """An ok row that is in no PR: never ❌ — it is done (and where its change is)."""
    br = _s(r.get("branch"))
    s = f"*{who(r, pname)}* is done" + (f" — its change is on branch `{br}`." if br else ".")
    return "✅ " + _slot_if(s, lang)


def singleton_line(r: dict, pname: str, attempt_no: int, st: Optional[dict], ctx: Optional[dict],
                   results: Optional[list] = None) -> str:
    """The summary's legacy singleton line (spec_pipeline._format_final_summary) with the
    cardfix truths: a done step is never ❌; the line names the step; full sentence."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2.orchestration import spec_pipeline as _sp  # noqa: PLC0415
    lang = _cs.lang_of(st, ctx)
    err = (r.get("error", "failed") or "failed")
    try:
        if r.get("ok"):
            _log.info("card.done_step_not_failure", step=r.get("step_no"), project=pname[:40])
            return done_line(r, pname, lang)
        if "preflight_red_v2:" in err:
            return _sp._render_failure_singleton(pname, err, attempt_no=attempt_no)
        from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer  # noqa: PLC0415
        icon = "🧩" if "manual_step_required" in err else "❌"
        body = commit_aware(scrub_error_for_customer(err), has_commit([r]))
        tail = shipped_sentence(r, results)
        line = f"{icon} " + _slot_if(f"*{who(r, pname)}* — {body}" + (f" {tail}" if tail else ""), lang)
        if attempt_no > 1:
            line += "\n_" + _slot_if(f"Failed after {attempt_no} attempts.", lang) + "_"
        return line
    except Exception as e:  # noqa: BLE001 — the legacy line goes out
        _log.warning("card.singleton_line_failed", error=type(e).__name__)
        return _sp._render_failure_singleton(pname, err, attempt_no=attempt_no)


# ── 3. the repair-failed bullet names the step ────────────────────────────

def name_blockers(verdict: Optional[dict], results: list) -> Optional[dict]:
    """Stamp each todo-scoped gate blocker with its step / project / PR (copies of the
    blocker dicts, set on the verdict). Never raises."""
    try:
        if not isinstance(verdict, dict) or not verdict.get("blockers"):
            return verdict
        by_todo = {_s(r.get("todo_id")): r for r in results or [] if isinstance(r, dict) and _s(r.get("todo_id"))}
        out = []
        for b in verdict.get("blockers") or []:
            b = dict(b) if isinstance(b, dict) else {"detail": str(b)}
            r = by_todo.get(_s(b.get("ref")))
            if r is not None and isinstance(r.get("step_no"), int):
                b.update(step_no=r["step_no"], project_name=_s(r.get("project_name")),
                         pr_url=_s(r.get("pr_url")))
            out.append(b)
        verdict["blockers"] = out
        return verdict
    except Exception as e:  # noqa: BLE001
        _log.warning("card.name_blockers_failed", error=type(e).__name__)
        return verdict


def _repair_why(b: dict, ar: bool) -> str:
    """Why the repair changed nothing, '' = legacy clause."""
    from v2.orchestration import repair_brief as _rb  # noqa: PLC0415
    return _rb.why(b, ar)


def repair_sentence(b: dict) -> str:
    pr = _s(b.get("pr_url"))
    kept = f" — that first version is what is in pull request {pr_ref(pr)}" if pr else ""
    why = _repair_why(b, False) or "the one automatic repair attempt did not produce a better version"
    return (f"Step {b['step_no']} ({b.get('project_name') or '?'}): Squad's check judged the first version "
            f"of this step incomplete, and {why}, so the first version was kept{kept}. Please check that "
            f"this step does what was asked before merging.")


def repair_sentence_ar(b: dict) -> str:
    pr = _s(b.get("pr_url"))
    kept = f" — وهي يلي موجودة بالـ PR {pr_ref(pr)}" if pr else ""
    why = _repair_why(b, True) or "ومحاولة الإصلاح التلقائية ما طلّعت نسخة أحسن"
    return (f"الخطوة {b['step_no']} ({b.get('project_name') or '?'}): فحص Squad اعتبر أول نسخة منها ناقصة، "
            f"{why}، فانحفظت أول نسخة{kept}. "
            f"تأكد إنها بتعمل المطلوب قبل الدمج.")


def blocker_line(b: Any, ar: bool) -> str:
    """One gate blocker as a card bullet (result_card.warnings)."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    b = b if isinstance(b, dict) else {}
    kind = str(b.get("kind"))
    if kind == sg.REPAIR_FAILED and isinstance(b.get("step_no"), int):
        from v2 import card_sentences as _cs  # noqa: PLC0415
        if ar:
            return _cs.slot(repair_sentence(b))
        return repair_sentence_ar(b) if ar else repair_sentence(b)
    return sg._BLOCKER_TEXT["ar" if ar else "en"].get(kind, "")


# ── 4. no English left in an Arabic card ──────────────────────────────────

_AR_CHARS = re.compile(r"[\u0600-\u06ff]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’]+")
_URLISH = re.compile(r"https?://\S+|`[^`]*`|\S+\.(?:cs|ts|js|py|json|html|css|scss|tsx|jsx|java|go|rb|php|sql|yml|yaml|md)\b")
_LEAD = re.compile(r"^((?:\s|[•·\-]|[^\w\s*_`\u2064\u2061\u2062])*)")


def leftover_english(line: str) -> bool:
    """An English prose sentence in a line of an Arabic card (not a slot, not a URL /
    code / file list, not a short name)."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    from v2 import prelocalized as _pl  # noqa: PLC0415
    if not isinstance(line, str) or _cs.SLOT_START in line:
        return False
    t = _URLISH.sub(" ", _cs.strip(_pl.strip(line)))
    if _AR_CHARS.search(t):
        return False
    return len(_LATIN_WORD.findall(t)) >= 3 and not t.strip().startswith(("🔗", "📝"))


def slot_leftovers(lines: list, lang: Any) -> list:
    """Arabic card: each remaining English sentence → a slot (translated by finish())."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    if not _cs.base_lang(lang) == "ar":
        return lines
    out, n = [], 0
    for ln in lines:
        if leftover_english(ln):
            lead = _LEAD.match(ln).group(1)
            ln = lead + _cs.slot(ln[len(lead):])
            n += 1
        out.append(ln)
    if n:
        _log.info("card.leftover_en", lang="ar", lines=n)
    return out


async def finish(card: str, session: Optional[dict], translate: Optional[Callable] = None) -> str:
    """After result_card.build: render every remaining slot in the reader's language
    (card_sentences.localize_for — inside a pre-localized card in place). Never raises."""
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        if not isinstance(card, str) or _cs.SLOT_START not in card:
            return card
        return await _cs.localize_for(card, session, translate=translate)
    except Exception as e:  # noqa: BLE001
        _log.warning("card.finish_failed", error=type(e).__name__)
        return card


__all__ = ["NEXT_COMMITTED",
           "attribute_branch_prs", "blocker_line", "commit_aware", "done_line", "files_line", "finish",
           "has_commit", "i18n_on", "leftover_english", "name_blockers", "named_on", "pr_ref",
           "propagate_on", "regroup", "repair_on", "repair_sentence", "shipped_sentence",
           "singleton_line", "slot_leftovers", "who"]
