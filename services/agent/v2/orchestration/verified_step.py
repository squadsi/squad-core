"""v2/orchestration/verified_step.py — a step that CHECKED the code and found
nothing to change is a first-class outcome, not a failure (verifyfix, owner
2026-11-12 08:11 UTC; forensic ~/projects/sq-tools/out/forensic-verify-step-2026-11-12.md).

Case S-BXS7JH.M2 (Example, 2026-11-12 08:01): a verify step's planner read the
backend, concluded «NO_CHANGES_NEEDED: …» as the FIRST LINE of customer_summary —
exactly where the prompt and both repair directives tell it to — and was refused
9 times: `_detect_planner_marker` only reads the RAW first line (`{` for a
submit_plan call), the spec-wide gap guard refused the «fuzzy» no-change, the
repair loop got the same answer twice and asked again, the outer retry re-ran the
whole cycle 3x, and the card said «you can make this change by hand».

Pieces here (each its own flag, default ON, rollback = «off» row in the flag store):

  planner-nochange-marker augment_marker: `_detect_planner_marker` also
      reads `NO_CHANGES_NEEDED:` anchored on the first line of the submit_plan
      customer_summary / executor_brief — accepted ONLY when the plan cites
      file:line evidence AND every cited file was really read in THIS planning
      run (the read ledger below, fed by the engine's tool results — a pipeline
      fact, not model self-report). A plan that admits it did not read part of
      the target is accepted only on a check step (→ partial, ⚠️ line) — never
      on a change step (S-BYA5ST.M2 stays refused).
  step-verified-outcome the accepted check is stored on the milestone
      (data.verification: files + lines checked, the planner's finding, what
      could not be checked and why) and rendered as ✅ «checked — no change
      needed» (+ «⚠️ couldn't check X because …»), full English sentences slotted
      for the reader's language (v2/card_sentences). Fix 4 (a check step reads
      the project that OWNS the page/code first, fixes a gap in the same step)
      rides start_planning() under this flag too.
  planner-same-answer-stop repair_attempts / empty_plan_error /
      same_answer_stop(): once the planner gives the same no-op answer twice
      (same kind + same cited files), stop the repair loop AND the outer retry,
      and surface the planner's own reason (failure_copy shows it).

Never raises into the pipeline: every public function degrades to the legacy
behaviour on any error.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.verified_step")
_OFF = ("off", "0", "false", "no")

SAME_TOKEN = "planner_same_answer"
REASON_TOKEN = "planner_reason:"


def _on(flag: str, tenant_id: str = "") -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return env_or_flag(flag, "on", tenant_id=tenant_id or None) not in _OFF
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.flag_read_failed", flag=flag, error=type(e).__name__)
        return True


def marker_on(tenant_id: str = "") -> bool:
    return True


def outcome_on(tenant_id: str = "") -> bool:
    return True


def same_on(tenant_id: str = "") -> bool:
    return True


# ── the read ledger: what THIS planning run really opened ────────────────────

_LEDGER: contextvars.ContextVar = contextvars.ContextVar("sq_verify_ledger", default=None)

_READ_TOOLS = {"read_file": "", "read_full_file": "", "read_file_preview": "",
               "read_project_repo_file": "project"}
_FAIL_RE = re.compile(r"(^\s*(error|\[error)|file not found|no such file|does not exist|unknown project|"
                      r"not found in|could not read|cannot read|path is outside)", re.I)


def new_ledger(milestone: Optional[dict] = None, todo: Optional[dict] = None,
               project: Optional[dict] = None, owner: Optional[dict] = None) -> dict:
    m = milestone or {}
    return {"milestone_id": str(m.get("id") or ""), "tenant_id": str(m.get("tenant_id") or ""),
            "project_id": str(m.get("project_id") or (project or {}).get("id") or ""),
            "project_name": str((project or {}).get("name") or ""),
            "todo": dict(todo or {}), "owner": owner or {},
            "reads": [], "failed": [], "answers": [], "seen": set(), "accepted": None, "same": None}


def begin(milestone: Optional[dict] = None, todo: Optional[dict] = None,
          project: Optional[dict] = None, owner: Optional[dict] = None) -> dict:
    led = new_ledger(milestone, todo, project, owner)
    _LEDGER.set(led)
    return led


def current() -> Optional[dict]:
    return _LEDGER.get()


def _arg(args: Any, *names: str) -> str:
    if not isinstance(args, dict):
        return ""
    for n in names:
        v = args.get(n)
        if v:
            return str(v)
    return ""


def _norm(p: str) -> str:
    p = str(p or "").strip().strip("`'\"").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def record(tool_results) -> None:
    """Engine hook (planner_read_first.round_exposure): note every file read of
    the round — successful reads and failed ones with their error. No-op without
    a ledger (any non-planning run). Never raises."""
    led = _LEDGER.get()
    if led is None:
        return
    try:
        for tr in tool_results or []:
            name = getattr(tr, "name", "") or getattr(tr, "tool_name", "") or ""
            if name not in _READ_TOOLS:
                continue
            args = getattr(tr, "args", None) or {}
            path = _arg(args, "file_path", "path", "file")
            if not path:
                continue
            proj = _arg(args, "project") if _READ_TOOLS[name] else ""
            res = getattr(tr, "result", "")
            res = res if isinstance(res, str) else str(res)
            head = res[:240]
            entry = {"path": _norm(path), "project": proj, "tool": name,
                     "start": _arg(args, "start_line"), "end": _arg(args, "end_line")}
            if not res.strip() or _FAIL_RE.search(head):
                entry["error"] = head.strip()[:160] or "empty result"
                led["failed"].append(entry)
            else:
                led["reads"].append(entry)
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.record_failed", error=type(e).__name__)


def _same_file(cited: str, read: str) -> bool:
    c, r = _norm(cited).lower(), _norm(read).lower()
    if not c or not r:
        return False
    if c == r or r.endswith("/" + c) or c.endswith("/" + r):
        return True
    return "/" not in c and c == r.rsplit("/", 1)[-1]


# ── the anchored marker + its evidence ───────────────────────────────────────

_EXT = (r"cs|cshtml|razor|ts|tsx|js|jsx|mjs|py|java|kt|kts|go|rb|php|html|htm|vue|svelte|json|ya?ml|xml|"
        r"sql|css|scss|sass|less|md|dart|swift|cpp|rs|config|csproj|props|gradle|sh|toml|ini")
_FILE_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:" + _EXT + r"))(?![\w-])", re.I)
_LINE_RE = re.compile(
    r"(?::|#L|\bL(?=\d)|\blines?\b\.?|~|السطر|الأسطر|سطر|أسطر)\s*~?\s*(\d{1,6})(?:\s*[-–—]\s*~?(\d{1,6}))?",
    re.I)
_UNCHECKED_RE = re.compile(
    r"(not among the repos|not (?:available|accessible) (?:to|from|here|in)|cannot be (?:verified|checked|inspected)|"
    r"could(?:n't| not) (?:verify|check|inspect|read|open|see)|did(?:n't| not) (?:read|check|open|inspect)|"
    r"(?:was|were|is|are) not (?:read|checked|opened|inspected)|\bunread\b|not inspected|"
    r"غير متاح|غير متوفر|لم (?:نتمكن|أتمكن|أقرأ|نقرأ|أفحص|نفحص|أتحقق|نتحقق)|لم يتم (?:فحص|التحقق|قراءة)|"
    r"لا يمكن (?:التحقق|فحص)|"
    r"ما قدرت|ما قدرنا)", re.I)


def parse_plan(plan_text: str) -> Optional[dict]:
    t = (plan_text or "").strip()
    if not t or "{" not in t:
        return None
    try:
        from v2.orchestration.spec_pipeline import _parse_plan_json  # noqa: PLC0415
        obj = _parse_plan_json(t)
        if isinstance(obj, dict):
            return obj
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.parse_fallback", error=type(e).__name__)
    try:
        obj = json.loads(t[t.index("{"): t.rindex("}") + 1])
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError) as e:
        log.debug("verified_step.plan_not_json", error=type(e).__name__)
        return None


def _first_line(text: Any) -> str:
    for ln in str(text or "").splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def anchored_no_change(plan_obj: Any) -> str:
    """PURE. The planner's finding after an anchored `NO_CHANGES_NEEDED:` on the first
    non-empty line of customer_summary / executor_brief, or ''."""
    if not isinstance(plan_obj, dict):
        return ""
    for k in ("customer_summary", "executor_brief"):
        body = str(plan_obj.get(k) or "").strip()
        if _first_line(body).upper().startswith("NO_CHANGES_NEEDED"):
            body = body[len("NO_CHANGES_NEEDED"):].lstrip(" :\t")
            return body.strip() or "no change needed"
    return ""


def plan_is_empty(plan_obj: Any) -> bool:
    if not isinstance(plan_obj, dict):
        return False
    mp = plan_obj.get("machine_plan") or {}
    if not isinstance(mp, dict):
        return True
    return not any(isinstance(mp.get(b), list) and mp.get(b)
                   for b in ("files_to_modify", "files_to_create", "files_to_delete"))


def _prose(plan_obj: dict) -> str:
    return "\n".join(str(plan_obj.get(k) or "") for k in ("executor_brief", "customer_summary", "verification_evidence"))


def citations(text: str) -> list[dict]:
    """PURE. [{file, lines}] — every file token followed (before the next file
    token, within 120 chars) by a line reference: `:12`, `L12-40`, `line 77`,
    `lines 9200-9258`, `~9416`, `السطر 12`."""
    text = text or ""
    out: list[dict] = []
    ms = list(_FILE_RE.finditer(text))
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        lm = _LINE_RE.search(text[m.end(): min(end, m.end() + 120)])
        if not lm:
            continue
        a, b = lm.group(1), lm.group(2)
        lines = f"{a}–{b}" if b else a
        f = _norm(m.group(1))
        if not any(_same_file(x["file"], f) and x["lines"] == lines for x in out):
            out.append({"file": f, "lines": lines})
    return out


def mentioned_files(text: str) -> list[str]:
    return list(dict.fromkeys(_norm(m.group(1)) for m in _FILE_RE.finditer(text or "")))


def unchecked_sentences(text: str) -> list[str]:
    """PURE. The planner's own sentences that admit something was NOT checked."""
    out: list[str] = []
    for s in re.split(r"(?<=[.!؟?])\s+|\n+", text or ""):
        s = s.strip()
        if s and _UNCHECKED_RE.search(s) and s not in out:
            out.append(s[:300])
    return out


_CHECK_RE = re.compile(
    r"(\bverif(?:y|ies|ied|ication)\b|\bcheck(?:s|ing)?\b|\bconfirm\b|\bmake sure\b|"
    r"\bif (?:a |any )?(?:gap|missing|needed)\b|\bonly if needed\b|التحقق|تحقق|التأكد|تأكد|للتأكد|إن وجد|ان وجد|"
    r"إذا لزم|عند الحاجة)", re.I)


def _todo_get(todo: Optional[dict], key: str) -> Any:
    t = dict(todo or {})
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    return t.get(key) or d.get(key)


def is_check_step(todo: Optional[dict]) -> bool:
    """PURE. A verify / conditional step: todo_type verification, a converted
    «check and adapt only if needed» step, or its title / text says verify /
    check / confirm / «if a gap exists» / التحقق / التأكد."""
    if str(_todo_get(todo, "todo_type") or "").strip().lower() == "verification" or _todo_get(todo, "conditional_check"):
        return True
    text = " ".join(str(_todo_get(todo, k) or "") for k in ("title", "description", "done_when"))
    return bool(_CHECK_RE.search(text[:2000]))


def _project_hits(entries: list, owner: dict) -> list:
    names = {str(owner.get(k) or "").lower() for k in ("id", "name")}
    names |= {str(a).lower() for a in (owner.get("aliases") or [])}
    names.discard("")
    return [e for e in entries or [] if str(e.get("project") or "").lower() in names]


def _plain_failure(err: str, project: str) -> str:
    e = (err or "").lower()
    if "unknown project" in e:
        return (f"the {project} repository couldn't be opened from this step" if project
                else "that repository couldn't be opened from this step")
    if "not found" in e or "no such file" in e or "does not exist" in e:
        return "the file wasn't found on the branch I read"
    return "reading it failed inside Squad"


def evaluate(plan_obj: Any, led: Optional[dict]) -> dict:
    """PURE (given the ledger). {accepted, kind, reason, finding, checked,
    unchecked, why_not}. kind = verified | partial."""
    res: dict = {"accepted": False, "why_not": ""}
    finding = anchored_no_change(plan_obj)
    if not finding:
        return {**res, "why_not": "no_anchored_marker"}
    if not plan_is_empty(plan_obj):
        return {**res, "why_not": "plan_has_files"}
    if led is None:
        return {**res, "why_not": "no_read_ledger"}
    prose = _prose(plan_obj)
    cites = citations(prose)
    if not cites:
        return {**res, "why_not": "no_file_line_evidence"}
    reads = led.get("reads") or []
    unread = [c for c in cites if not any(_same_file(c["file"], r["path"]) for r in reads)]
    if unread:
        return {**res, "why_not": "cited_files_not_read:" + ",".join(c["file"] for c in unread)[:200]}
    checked = []
    for c in cites:
        r = next((r for r in reads if _same_file(c["file"], r["path"])), {})
        checked.append({"file": r.get("path") or c["file"], "lines": c["lines"], "project": r.get("project") or ""})
    check_step = is_check_step(led.get("todo"))
    unchecked: list[dict] = []
    groups: dict = {}   # failed reads never recovered by a later read of the same file, per project + reason
    for f in led.get("failed") or []:
        if any(_same_file(f["path"], r["path"]) for r in reads):
            continue
        why = _plain_failure(f.get("error", ""), f.get("project", ""))
        groups.setdefault((f.get("project") or "", why), []).append(f["path"].rsplit("/", 1)[-1])
    for (proj, why), names in groups.items():
        names = list(dict.fromkeys(names))
        files = ", ".join(f"`{n}`" for n in names[:4])
        what = (f"the {proj} files ({files})" if proj else (f"`{names[0]}`" if len(names) == 1 else files))
        unchecked.append({"what": what, "why": why, "source": "read_failed", "project": proj})
    owner = led.get("owner") or {}
    if check_step and owner.get("name") and not owner.get("is_current") and not _project_hits(reads, owner):
        fails = _project_hits(led.get("failed") or [], owner)
        why = (_plain_failure(fails[0].get("error", ""), owner["name"]) if fails
               else f"its files in {owner['name']} weren't opened in this step")
        keys = {str(owner.get("name") or "").lower(), *(str(a).lower() for a in owner.get("aliases") or [])}
        if not any(u.get("project", "").lower() in keys for u in unchecked):
            art = str(owner.get("artifact") or "the page")
            what = art if owner["name"].lower() in art.lower() else f"{art} in {owner['name']}"
            unchecked.append({"what": what, "why": why, "source": "owner_not_read", "project": owner["name"]})
    admitted = unchecked_sentences(prose)
    if admitted and not unchecked:
        unchecked.append({"what": "", "why": admitted[0], "source": "planner_said"})
    if unchecked and not check_step:
        return {**res, "why_not": "change_step_admits_unchecked", "admitted": admitted[:2]}
    res.update({"accepted": True, "kind": "partial" if unchecked else "verified", "reason": finding[:500],
                "finding": finding[:700], "checked": checked[:8], "unchecked": unchecked[:4],
                "check_step": check_step})
    return res


def augment_marker(out: dict, plan_text: str) -> dict:
    """`_detect_planner_marker` tail. Records the planner's answer (same-answer
    stop) and, when no raw marker fired, honours an anchored + evidenced
    NO_CHANGES_NEEDED in the structured prose. Never raises; flag off → `out`."""
    try:
        led = _LEDGER.get()
        obj = parse_plan(plan_text) if (plan_text and "{" in plan_text) else None
        if led is not None and obj is not None:
            _note_answer(led, plan_text, obj, out)
        if any(out.get(k) for k in ("no_diff", "ask_user", "blocked")) or obj is None:
            return out
        if not anchored_no_change(obj) or not marker_on((led or {}).get("tenant_id", "")):
            return out
        ev = evaluate(obj, led)
        if not ev["accepted"]:
            log.info("planner_nochange_marker_refused", milestone_id=str((led or {}).get("milestone_id", ""))[:24],
                     why=str(ev.get("why_not", ""))[:200])
            return out
        led["accepted"] = ev
        log.info("planner_nochange_marker_accepted", milestone_id=str(led.get("milestone_id", ""))[:24],
                 kind=ev["kind"], checked=len(ev["checked"]), unchecked=len(ev["unchecked"]))
        return {**out, "no_diff": True, "no_diff_reason": ev["reason"]}
    except Exception as e:  # noqa: BLE001
        log.warning("verified_step.augment_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return out


# ── same answer twice → stop ─────────────────────────────────────────────────

def answer_key(plan_obj: Any, out: Optional[dict] = None) -> Optional[str]:
    """PURE. A no-op answer's identity: its kind + the files it names. None for a
    plan that lists file changes (not a repeatable no-op)."""
    if not isinstance(plan_obj, dict) or not plan_is_empty(plan_obj):
        return None
    out = out or {}
    cs = _first_line(plan_obj.get("customer_summary")).upper()
    if out.get("blocked") or cs.startswith("BLOCKED"):
        kind = "blocked"
    elif out.get("ask_user") or cs.startswith("ASK_USER"):
        kind = "ask"
    elif anchored_no_change(plan_obj) or out.get("no_diff"):
        kind = "no_change"
    else:
        kind = "empty"
    files = sorted({f.lower().rsplit("/", 1)[-1] for f in mentioned_files(_prose(plan_obj))})
    return kind + "|" + ",".join(files)


def _note_answer(led: dict, plan_text: str, obj: dict, out: dict) -> None:
    h = hashlib.sha1(plan_text.encode("utf-8", "ignore")).hexdigest()[:16]
    if h in led["seen"]:
        return
    led["seen"].add(h)
    key = answer_key(obj, out)
    reason = "" if key is None else (anchored_no_change(obj) or _first_line(obj.get("customer_summary"))
                                     or _first_line(obj.get("executor_brief")))
    led["answers"].append({"key": key, "reason": str(reason)[:400]})


def _repeated(led: Optional[dict]) -> Optional[dict]:
    a = (led or {}).get("answers") or []
    if len(a) >= 2 and a[-1]["key"] and a[-1]["key"] == a[-2]["key"]:
        return a[-1]
    return None


def repair_attempts(n: int):
    """Drop-in for `range(1, n + 1)` in the empty-plan repair loop: stops early
    once the planner gave the same answer twice in a row."""
    for i in range(1, int(n) + 1):
        led = _LEDGER.get()
        rep = _repeated(led)
        if rep and same_on((led or {}).get("tenant_id", "")):
            led["same"] = rep
            log.info("planner_same_answer_stop", milestone_id=str(led.get("milestone_id", ""))[:24],
                     where="repair", attempt=i, key=str(rep["key"])[:120])
            return
        yield i


def _last_answer(led: Optional[dict]) -> Optional[dict]:
    for a in reversed((led or {}).get("answers") or []):
        if a.get("key"):
            return a
    return None


def empty_plan_error(milestone_id: str, default: str) -> str:
    """LAYER2 error text. Flag on: carries the planner's own reason (so the card
    says what is missing) and the same-answer token when this answer repeats one
    already given (in this run, or in the previous attempt of this step)."""
    try:
        led = _LEDGER.get()
        tenant = (led or {}).get("tenant_id", "")
        last = _last_answer(led)
        if not last:
            return default
        same = bool((led or {}).get("same"))
        prev = _load_prev_answer(milestone_id)
        if prev and prev.get("key") == last["key"]:
            same = True
        _store_answer(milestone_id, last)
        head = "planner_emitted_empty_plan: "
        tag = (SAME_TOKEN + "; ") if same else ""
        if tag:
            log.info("planner_same_answer_stop", milestone_id=str(milestone_id)[:24], where="attempt",
                     key=str(last["key"])[:120])
        reason = " ".join(str(last.get("reason") or "").split())[:300]
        rest = default[len(head):] if default.startswith(head) else default
        return f"{head}{tag}{REASON_TOKEN} {reason} || {rest}"
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.empty_plan_error_failed", error=type(e).__name__)
        return default


def _load_prev_answer(milestone_id: str) -> Optional[dict]:
    if not milestone_id:
        return None
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT data->'planner_last_answer' AS a FROM milestones WHERE id = %s",
                           (milestone_id,)) or {}
        a = row.get("a")
        a = json.loads(a) if isinstance(a, str) else a
        return a if isinstance(a, dict) else None
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.prev_answer_failed", error=type(e).__name__)
        return None


def _store_answer(milestone_id: str, ans: dict) -> None:
    if not milestone_id:
        return
    try:
        import db  # noqa: PLC0415
        db.execute("UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                   (json.dumps({"planner_last_answer": {"key": ans.get("key"),
                                                        "reason": str(ans.get("reason") or "")[:400]}},
                               ensure_ascii=False), milestone_id))
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.store_answer_failed", error=type(e).__name__)


def same_answer_stop(todo_result: Any) -> bool:
    """True when a step failed on a repeated planner answer — retrying the whole
    step would only get the same answer again (outer retry stop)."""
    try:
        if not isinstance(todo_result, dict) or todo_result.get("ok"):
            return False
        errs = [str(todo_result.get("error") or "")] + [
            str(m.get("error") or "") for m in todo_result.get("milestones") or [] if isinstance(m, dict)]
        if any(SAME_TOKEN in e for e in errs):
            log.info("planner_same_answer_stop", where="retry", todo_id=str(todo_result.get("todo_id") or "")[:24])
            return True
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.same_stop_failed", error=type(e).__name__)
    return False


def attempts_now(cur: int, todo_result: Any, max_attempts: int) -> int:
    """Serial-path twin of same_answer_stop: a repeated answer counts as exhausted."""
    return max_attempts if same_answer_stop(todo_result) else cur


def planner_reason(error_text: str) -> str:
    """The planner's own reason carried by empty_plan_error, or ''."""
    t = error_text or ""
    if REASON_TOKEN not in t:
        return ""
    return t.split(REASON_TOKEN, 1)[1].split(" || ", 1)[0].strip()


# ── planning start: the ledger + the check-step directive (fix 4) ────────────

CHECK_DIRECTIVE = (
    "## This step is a CHECK — read the real code before you conclude\n"
    "- Open the files that implement {artifact} in the project that OWNS them{owner}. Every project of this "
    "workspace is readable: use list_project_repos / search_project_repo / read_project_repo_file for a "
    "project other than this one (read-only).\n"
    "- If what you read already meets the step: call submit_plan with an EMPTY machine_plan, put "
    "`NO_CHANGES_NEEDED: <what you checked and found>` as the FIRST LINE of customer_summary, and cite every "
    "file you read as `path:line-line` in executor_brief.\n"
    "- If you find a gap in a file of THIS project, plan the fix in this same step (list the files).\n"
    "- If the gap is in another project, or you could not open something, say exactly which file and what "
    "is missing — never guess."
)


def owner_of(todo: Optional[dict], catalog: list, current_id: str) -> dict:
    """PURE. The workspace project the step's artifact names (a project name or
    repo alias in its primary artifact / title / text — longest match), or {}."""
    art = str(_todo_get(todo, "primary_artifact") or "")
    text = (art + " " + " ".join(str(_todo_get(todo, k) or "") for k in ("title", "description", "done_when"))).lower()
    best = None
    for p in catalog or []:
        keys = [str(p.get("name") or "").lower()] + [str(a).lower() for a in (p.get("repos") or {})]
        for k in (k for k in keys if len(k) >= 3):
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text) and (best is None or len(k) > best[0]):
                best = (len(k), p)
    if not best:
        return {}
    p = best[1]
    return {"id": p.get("id"), "name": p.get("name"), "aliases": list((p.get("repos") or {}).keys()),
            "artifact": art[:160], "is_current": str(p.get("id")) == str(current_id)}


def start_planning(milestone: dict, todo: dict, project: Optional[dict]) -> list:
    """Called once at the start of `_plan_milestone`: opens this run's read ledger
    and returns extra planner-context parts (the check-step directive). Never raises."""
    try:
        tenant = str((milestone or {}).get("tenant_id") or (project or {}).get("tenant_id") or "")
        cur = str((milestone or {}).get("project_id") or (project or {}).get("id") or "")
        owner: dict = {}
        parts: list = []
        if is_check_step(todo):
            try:
                from initiatives import cross_repo  # noqa: PLC0415
                cat = cross_repo.catalog(tenant, cur) + [{"id": cur, "name": (project or {}).get("name") or ""}]
                owner = owner_of(todo, cat, cur)
            except Exception as e:  # noqa: BLE001
                log.debug("verified_step.owner_failed", error=type(e).__name__)
            art = str(_todo_get(todo, "primary_artifact") or "what this step is about")
            own = f" (here: {owner['name']})" if owner.get("name") else ""
            parts.append(CHECK_DIRECTIVE.format(artifact=art[:200], owner=own))
        begin(milestone, todo, project, owner)
        return parts
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.start_failed", error=type(e).__name__)
        return []


def plan_fields(no_diff: bool) -> dict:
    """Extra keys for `_plan_milestone`'s result: the accepted verification."""
    led = _LEDGER.get()
    ev = (led or {}).get("accepted")
    if not no_diff or not ev or not outcome_on((led or {}).get("tenant_id", "")):
        return {}
    return {"verification": {k: ev.get(k) for k in ("kind", "finding", "checked", "unchecked", "check_step")}}


def persist(milestone_id: str, plan_result: Any) -> dict:
    """v2 no_diff branch: store data.verification on the milestone and return it
    for the step result. {} when there is none."""
    v = (plan_result or {}).get("verification") if isinstance(plan_result, dict) else None
    if not v or not milestone_id:
        return {}
    try:
        import db  # noqa: PLC0415
        db.execute("UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                   (json.dumps({"verification": v}, ensure_ascii=False), milestone_id))
    except Exception as e:  # noqa: BLE001
        log.warning("verified_step.persist_failed", milestone_id=str(milestone_id)[:24], error=type(e).__name__)
    return {"verification": v}


# ── customer copy ────────────────────────────────────────────────────────────

def verification_of(r: Any) -> Optional[dict]:
    if not isinstance(r, dict):
        return None
    v = r.get("verification")
    if isinstance(v, dict) and v.get("kind"):
        return v
    mid = str(r.get("milestone_id") or "")
    if not mid or not (r.get("no_diff") or r.get("no_changes")):
        return None
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT data->'verification' AS v FROM milestones WHERE id = %s", (mid,)) or {}
        v = row.get("v")
        v = json.loads(v) if isinstance(v, str) else v
        return v if isinstance(v, dict) and v.get("kind") else None
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.lookup_failed", error=type(e).__name__)
        return None


def _files_sentence(checked: list) -> str:
    items = []
    for c in checked or []:
        f, ln = str(c.get("file") or ""), str(c.get("lines") or "")
        if f:
            items.append(f"`{f}`" + ((f" (lines {ln})" if "–" in ln else f" (line {ln})") if ln else ""))
    if not items:
        return ""
    joined = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
    return f"I checked {joined}."


def _unchecked_sentence(u: dict) -> str:
    what, why = str(u.get("what") or "").strip(), str(u.get("why") or "").strip().rstrip(".")
    if u.get("source") == "planner_said" or not what:
        return f"⚠️ Part of this couldn't be checked: {why}."
    return f"⚠️ I couldn't check {what} because {why}."


def verified_lines(v: dict, label: str, lang: str = "") -> list:
    """The ✅ lines of a verified step: head, the files checked, the finding (the
    planner's customer_summary — already in the reader's language), the ⚠️ lines.
    English sentences are slotted for a non-English reader (card_sentences)."""
    from v2 import card_sentences as _cs  # noqa: PLC0415
    full = _cs.wants(lang)

    def s(en: str) -> str:
        return _cs.slot(en) if full else en
    out = ["✅ " + s(f"{label} — checked, no change was needed.")]
    fs = _files_sentence(v.get("checked") or [])
    if fs:
        out.append(s(fs))
    finding = " ".join(str(v.get("finding") or "").split())
    if finding:
        out.append("🔎 " + finding[:600])
    out += [s(_unchecked_sentence(u)) for u in v.get("unchecked") or [] if isinstance(u, dict)]
    return out


def card_line(r: dict, st: Optional[dict], legacy: str) -> str:
    """Final card: the no-change row of a verified step, or the legacy line."""
    try:
        v = verification_of(r)
        if not v:
            return legacy
        pname = r.get("project_name") or "?"
        sn = r.get("step_no")
        label = f"*Step {sn} ({pname})*" if isinstance(sn, int) else f"*{pname}*"
        return "\n".join(verified_lines(v, label, (st or {}).get("lang") or r.get("reader_lang") or ""))
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.card_line_failed", error=type(e).__name__)
        return legacy


def step_lines(ms: dict, legacy: str, lang: str = "") -> list:
    """Per-step message: the no-change milestone's lines (legacy line otherwise)."""
    try:
        v = verification_of(ms)
        if not v:
            return [legacy]
        return ["   " + x for x in verified_lines(v, f"*{ms.get('project_name') or '?'}*",
                                                  lang or ms.get("reader_lang") or "")]
    except Exception as e:  # noqa: BLE001
        log.debug("verified_step.step_lines_failed", error=type(e).__name__)
        return [legacy]


__all__ = ["anchored_no_change", "attempts_now", "augment_marker", "begin", "card_line", "citations",
           "empty_plan_error", "evaluate", "is_check_step", "owner_of", "persist", "plan_fields",
           "planner_reason", "record", "repair_attempts", "same_answer_stop", "start_planning",
           "step_lines", "unchecked_sentences", "verified_lines"]
