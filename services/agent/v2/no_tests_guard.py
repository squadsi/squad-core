"""v2/no_tests_guard.py — hard backstop for «Squad never writes tests unless asked» (2026-11-09).

Owner rule (Alex 2026-11-03, v2/test_policy): Squad never writes tests — no test
steps, no test files, no test PRs — unless the user explicitly and directly asks.

2026-11-09 (Acme funnel builder, spec_464cbc589aa74331, acmeAI#40): the
rule still leaked. The milestone planner (a normal request, not a project step) had
no tests rule in its prompt and planned 'AcmeAIService.Tests/FunnelStepGuidanceTests.cs'
in machine_plan.files_to_create with the whole file in executor_brief; the executor
wrote it with a shell heredoc (cat > ... <<'EOF'), which never passes the write_file
guard (test_policy.write_block), and nothing checked the commit. Layers, one flag:

* spec stage — strip_spec_todos: a code todo whose deliverable is tests is dropped.
* plan stage — strip_plan / strip_plan_text: a test file planned in files_to_create /
  files_to_modify and its '━━━ FILE:' block in executor_brief are removed (tests_to_run
  may still RUN existing tests); planner_rule adds the rule to the planner prompt.
* executor — shell_block: a shell command that writes a test file by redirection / tee
  is refused like write_file already is.
* commit — commit_drops / apply_commit_guard: right before 'git commit' every test file
  the step ADDED is removed and every test file it MODIFIED is restored to HEAD — its
  own staged changes only (a customer test the step did not touch is never in the
  staged diff). A .sln the step changed loses the entries of a dropped test .csproj,
  so the build still works; production code always stays.

The ask is decided from the USER's own words for the request (spec user message,
project owner texts): test_policy.explicit_request (incl. «اكتب اختبارات»,
«اختبارات وحدة») OR — conservative, so a real ask is never thrown away — a plain
non-negated mention of test / tests / unit test / تست / تستات (A/B test, test mode,
test payments do not count). A bare «اختبار / اختبارات» is an exam / a try-out in an
academy product and needs the explicit form (owner ruling 2026-11-03 on the funnels
project, whose kickoff said «اختبار» and whose 5 test PRs were unasked). Squad's own briefs never count; a brief's [squad:tests-requested]
mark (decided from the owner's words by initiatives/test_guard) does.

no-tests-guard on (default) | off. Also off when tests-only-on-request off.
Decisions log 'no_tests_guard_decision'; drops log 'no_tests_guard_dropped' (commit),
'no_tests_plan_stripped' (plan), 'no_tests_spec_stripped' (spec). Hooks never raise.
"""
from __future__ import annotations

import json
import os
import re
from typing import Callable, Iterable, Optional

from observability.logging import get_logger
from v2 import test_policy as tp

log = get_logger(__name__)

_OFF = ("off", "false", "0", "no", "disabled")


def on() -> bool:
    return True


# ── did the USER ask? (his own words; conservative) ──────────────────────

# «اختبار / اختبارات» alone is ambiguous in an academy product (an exam, a quiz, «trying
# the funnel») — the 2026-11-03 funnels project said it in its kickoff and the owner ruled
# its 5 test PRs unasked; it counts only through test_policy.explicit_request (a writing
# verb, «اختبارات وحدة / آلية …»). The unambiguous words count as a plain mention.
_MENTION = re.compile(
    r"\b(?:unit[- ]?tests?|tests?|testing|test cases?|xunit|nunit|jest|pytest|vitest)\b|"
    r"(?:ال)?(?:تستات|تيستات|تست|تيست)(?!\w)", re.I)
# a mention that is not test code: A/B test, test mode / payments / data, a student exam
_NOT_CODE = re.compile(
    r"\b(?:a/?b|split|ab|load|usability|user|manual(?:ly)?|placement|entrance|final|online)[ -]"
    r"tests?(?:ing)?\b|\btest[ -](?:mode|payments?|environment|env|data|accounts?|cards?|keys?|"
    r"servers?|users?|orders?|purchases?|tenants?|academ\w*|funnels?|courses?|students?|exams?|"
    r"quiz\w*|questions?|results?|scores?)\b|"
    r"(?:ال)?(?:اختبارات|اختبار)\s+(?:لل?طلاب|للطالب|الطلاب|الطالب|امتحان|كويز|quiz|للدورة|"
    r"للكورس|الدورة|الكورس|نهائي\S*|القبول|المستوى|تحديد|قبول|الأسئلة|اسئلة|أسئلة)", re.I)


def mentions_tests(text: str) -> bool:
    """PURE. A plain, non-negated mention of (code) tests in the user's text."""
    t = tp._NEG.sub(" ", str(text or ""))
    t = _NOT_CODE.sub(" ", t)
    return bool(_MENTION.search(t))


def decide(texts: Iterable[str], task: str = "") -> dict:
    """PURE. {asked, removal, reason}. texts = the user's own words for the request;
    task = Squad's brief (only its machine mark counts, never its prose)."""
    if not on():
        return {"asked": True, "removal": False, "reason": "flag_off"}
    if tp.removal_only(task):
        return {"asked": False, "removal": True, "reason": "removal"}
    if tp.marked(task) is True:
        return {"asked": True, "removal": False, "reason": "mark_on"}
    xs = [str(x) for x in texts or [] if x and str(x).strip()]
    if any(tp.explicit_request(x) for x in xs):
        return {"asked": True, "removal": False, "reason": "explicit"}
    if any(mentions_tests(x) for x in xs):
        return {"asked": True, "removal": False, "reason": "mention"}
    return {"asked": False, "removal": False, "reason": "none" if xs else "no_user_text"}


def user_texts(spec_id: str = "", fallback: str = "") -> list:
    """The user's own words for the request (read-only): the spec's user message and,
    for a project step, the decision-maker's own texts. Never raises; nothing found →
    the fallback (the user message the caller has)."""
    out: list = []
    try:
        if spec_id:
            import db  # noqa: PLC0415
            row = db.fetch_one("SELECT tenant_id, user_message, initiative_id FROM specs "
                               "WHERE id = %s", (spec_id,)) or {}
            msg = str(row.get("user_message") or "")
            iid = str(row.get("initiative_id") or "")
            if iid:
                from initiatives import test_guard  # noqa: PLC0415
                out += test_guard.owner_texts(str(row.get("tenant_id") or ""), iid)
            elif msg:
                out.append(msg)
    except Exception as e:  # noqa: BLE001 — a read never breaks a build
        log.warning("no_tests_guard_texts_failed", spec_id=str(spec_id)[:40], error=str(e)[:200])
    if not out and fallback:
        out.append(str(fallback))
    return out


def _spec_allows(spec_id: str) -> bool:
    """The stored spec keeps tests (repo conventions / a plan-tweak ask — 2026-12-22,
    v2/repo_test_conventions). Never raises."""
    if not spec_id:
        return False
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT analysis FROM specs WHERE id = %s", (spec_id,)) or {}
        return tp.spec_allows_tests(row.get("analysis"))
    except Exception as e:  # noqa: BLE001 — a read never breaks a build
        log.warning("no_tests_guard_policy_read_failed", spec_id=str(spec_id)[:40], error=str(e)[:200])
        return False


def decide_for(spec_id: str = "", task: str = "", fallback: str = "", where: str = "") -> dict:
    """decide() on the looked-up user texts + one decision log line. Never raises."""
    try:
        d = decide(user_texts(spec_id, fallback) if on() else [], task)
        if not d["asked"] and not d["removal"] and tp.marked(task) is not False and _spec_allows(spec_id):
            d = {"asked": True, "removal": False, "reason": "spec_tests_policy"}   # repo conventions / plan tweak
    except Exception as e:  # noqa: BLE001
        log.warning("no_tests_guard_decide_failed", spec_id=str(spec_id)[:40], error=str(e)[:200])
        d = {"asked": False, "removal": False, "reason": "error"}
    log.info("no_tests_guard_decision", where=where, spec_id=str(spec_id)[:40],
             asked=d["asked"], removal=d["removal"], reason=d["reason"])
    return d


# ── spec stage ───────────────────────────────────────────────────────────

def strip_spec_todos(todos: list, asked: bool, get: Optional[Callable] = None) -> tuple:
    """PURE. (kept todos, kept old indexes, dropped titles): code todos whose
    deliverable is tests are dropped. Never drops every todo."""
    if asked or not on() or not isinstance(todos, list):
        return todos, list(range(len(todos or []))), []
    g = get or (lambda t, k: t.get(k))
    kept, kept_idx, dropped = [], [], []
    for i, t in enumerate(todos):
        if isinstance(t, dict):
            title = str(g(t, "title") or "")
            desc = str(g(t, "description") or "")
            files = g(t, "touches_files_glob") or []
            files = [str(f) for f in files] if isinstance(files, list) else []
            first = next((x for x in tp._SENT_SPLIT.split(desc.strip()) if x.strip()), "")
            # the title alone never drops a todo («testing page» can be a product page):
            # its description must open with test work, or every file is a test file
            if tp.is_test_only_step(title, desc, files) and (
                    tp.test_sentence(first) or (files and all(tp.is_test_path(f) for f in files))):
                dropped.append((title or desc)[:120])
                continue
        kept.append(t)
        kept_idx.append(i)
    if not kept or not dropped:
        return todos, list(range(len(todos))), []
    return kept, kept_idx, dropped


# ── plan stage ───────────────────────────────────────────────────────────

PLANNER_RULE = (
    "\n6. TESTS: the user did NOT ask for tests. Never put a test file or test setup "
    "(*Tests*.cs, *.Tests/ projects, *.spec.ts, *.test.*, test_*.py, *_test.*, __tests__, "
    "jest/vitest/karma config) in files_to_create or files_to_modify, and never write a "
    "test-file block in executor_brief. tests_to_run may only RUN the tests that already "
    "exist. Acceptance is met by the production change itself.\n")


def planner_rule(asked: bool) -> str:
    return "" if (asked or not on()) else PLANNER_RULE


_FILE_BLOCK = re.compile(r"━━━\s*FILE:\s*(?P<path>[^━\n]+?)\s*━━━")


def _block_path(raw: str) -> str:
    p = re.sub(r"\s*\([^)]*\)\s*$", "", str(raw or "").strip())
    return p.split()[0] if p.split() else ""


def strip_brief_blocks(brief: str, drop: Iterable[str] = ()) -> tuple:
    """PURE. (executor_brief without the '━━━ FILE: <test path> ━━━' blocks, [paths])."""
    s = str(brief or "")
    marks = list(_FILE_BLOCK.finditer(s))
    if not marks:
        return s, []
    drop = set(drop or ())
    out, gone, pos = [], [], 0
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(s)
        path = _block_path(m.group("path"))
        if path and (path in drop or tp.is_test_path(path)):
            out.append(s[pos:m.start()])
            gone.append(path)
            pos = end
    out.append(s[pos:])
    return "".join(out), gone


def _fpath(f) -> str:
    return str((f.get("path") if isinstance(f, dict) else f) or "").strip()


def strip_plan(plan: dict) -> tuple:
    """PURE. (plan without planned test files, [dropped paths]). A plan whose EVERY
    planned file is a test file is returned unchanged (an emptied plan only re-runs the
    planner; the commit guard still drops the files)."""
    if not isinstance(plan, dict) or not isinstance(plan.get("machine_plan"), dict):
        return plan, []
    mp = plan["machine_plan"]
    buckets = ("files_to_create", "files_to_modify")
    drop = [_fpath(f) for b in buckets for f in mp.get(b) or [] if tp.is_test_path(_fpath(f))]
    keep_n = sum(1 for b in buckets for f in mp.get(b) or []
                 if _fpath(f) and not tp.is_test_path(_fpath(f)))
    if not drop or keep_n == 0:
        return plan, []
    new_mp = dict(mp)
    for b in buckets:
        if isinstance(mp.get(b), list):
            new_mp[b] = [f for f in mp[b] if not tp.is_test_path(_fpath(f))]
    new = dict(plan, machine_plan=new_mp)
    if isinstance(plan.get("executor_brief"), str):
        new["executor_brief"], _ = strip_brief_blocks(plan["executor_brief"], drop)
    return new, sorted(set(drop))


def strip_plan_text(plan_text: str, asked: bool, milestone_id: str = "",
                    spec_id: str = "") -> str:
    """The planner's JSON plan text with planned test files stripped (flag on, tests
    not asked). Non-JSON / nothing to strip → the same text. Never raises."""
    if asked or not on() or not plan_text:
        return plan_text
    try:
        obj = json.loads(plan_text)
        new, dropped = strip_plan(obj)
    except Exception as e:  # noqa: BLE001 — prose plan / odd shape: the commit guard still runs
        log.debug("no_tests_plan_not_json", milestone_id=str(milestone_id)[:24], error=type(e).__name__)
        return plan_text
    if not dropped:
        mp = obj.get("machine_plan") if isinstance(obj, dict) else None
        if isinstance(mp, dict) and any(tp.is_test_path(_fpath(f)) for b in
                                        ("files_to_create", "files_to_modify")
                                        for f in mp.get(b) or []):
            log.warning("no_tests_plan_all_tests_left_for_commit_guard",
                        milestone_id=str(milestone_id)[:24], spec_id=str(spec_id)[:40])
        return plan_text
    log.warning("no_tests_plan_stripped", milestone_id=str(milestone_id)[:24],
                spec_id=str(spec_id)[:40], paths=dropped[:20])
    return json.dumps(new, ensure_ascii=False)


# ── executor: shell writes ───────────────────────────────────────────────

_SHELL_TARGET = re.compile(
    r"(?:^|[\s;&|(])(?:\d?>>?|tee(?:\s+-a)?\s+)\s*['\"]?(?P<p>[^\s'\"<>|;&()]+)")


def shell_test_targets(cmd: str) -> list:
    """PURE. Test files a shell command writes by redirection / tee."""
    out = []
    for m in _SHELL_TARGET.finditer(str(cmd or "")):
        p = m.group("p")
        if p and not p.startswith(("/dev/", "&")) and tp.is_test_path(p):
            out.append(p)
    return sorted(set(out))


def shell_block(cmd: str, bctx: Optional[dict]) -> str:
    """The run_command guard: '' = allowed, else the refusal text."""
    if not on() or not isinstance(bctx, dict) or bctx.get("tests_ok", True) \
            or bctx.get("tests_remove_only"):
        return ""
    hits = shell_test_targets(cmd)
    if not hits:
        return ""
    log.info("no_tests_guard_shell_blocked", paths=hits[:10])
    return (f"⛔ BLOCKED: the user did not ask for tests — this command writes test files "
            f"({', '.join(hits[:3])}). Write the production files only (no test files, no "
            "test setup); existing tests are only run by CI.")


# ── commit stage ─────────────────────────────────────────────────────────

def commit_drops(name_status: str, removal: bool = False) -> list:
    """PURE. From 'git diff --cached --name-status' (the step's own staged changes vs
    HEAD): [{path, status, action}] — 'remove' = a test file the step added / copied /
    renamed into place; 'restore' = a test file it modified (allowed in an owner-
    requested removal step). Deletions are left to the no-deletion guarantee."""
    out: list = []
    for line in str(name_status or "").splitlines():
        parts = [x.strip() for x in line.split("\t")]
        if len(parts) < 2 or not parts[0]:
            continue
        st, path = parts[0][0].upper(), parts[-1]
        if not tp.is_test_path(path):
            continue
        if st in ("A", "C", "R"):
            out.append({"path": path, "status": st, "action": "remove"})
        elif st in ("M", "T") and not removal:
            out.append({"path": path, "status": st, "action": "restore"})
    return out


_SLN_PROJECT = re.compile(
    r'^Project\("\{[0-9A-Fa-f-]+\}"\)\s*=\s*"[^"]*",\s*"(?P<path>[^"]+)",\s*'
    r'"\{(?P<guid>[0-9A-Fa-f-]+)\}"[^\n]*\n(?:(?!^Project\().*\n)*?^EndProject[ \t]*\r?\n?', re.M)


def strip_sln(text: str, csproj_paths: Iterable[str], sln_dir: str = "") -> tuple:
    """PURE. (.sln text without the project entries of the dropped test .csproj files
    and their configuration / nesting lines, [guids removed])."""
    base = (sln_dir or "").replace("\\", "/").strip("/")
    want = set()
    for p in csproj_paths or []:
        q = str(p).replace("\\", "/")
        if base and q.startswith(base + "/"):
            q = q[len(base) + 1:]
        want.add(q.lower())
    guids: list = []

    def _rm(m):
        if m.group("path").replace("\\", "/").lower() in want:
            guids.append(m.group("guid").upper())
            return ""
        return m.group(0)
    s = _SLN_PROJECT.sub(_rm, str(text or ""))
    if guids:
        s = "".join(ln for ln in s.splitlines(keepends=True)
                    if not any(g in ln.upper() for g in guids))
    return s, guids


def _inside(tmpdir: str, rel: str) -> str:
    full = os.path.normpath(os.path.join(tmpdir, rel))
    return full if full.startswith(os.path.normpath(tmpdir) + os.sep) else ""


def apply_commit_guard(tmpdir: str, run: Callable, *, spec_id: str = "", task: str = "",
                       fallback: str = "", decision: Optional[dict] = None) -> list:
    """Right before 'git commit': drop the step's own new / modified test files unless
    the user asked (git in tmpdir via run(argv, cwd=, deadline_seconds=)). Returns the
    dropped [{path, status, action}]. Never raises."""
    if not on():
        return []
    try:
        d = decision or decide_for(spec_id, task, fallback, where="commit")
        if d.get("asked"):
            return []
        ns = run(["git", "diff", "--cached", "--name-status"], cwd=tmpdir, deadline_seconds=60)
        drops = commit_drops(getattr(ns, "stdout", "") or "", removal=bool(d.get("removal")))
        if not drops:
            return []
        for x in drops:
            if x["action"] == "remove":
                run(["git", "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", x["path"]],
                    cwd=tmpdir, deadline_seconds=60)
                full = _inside(tmpdir, x["path"])
                if full and os.path.isfile(full):
                    os.remove(full)
            else:
                run(["git", "checkout", "HEAD", "--", x["path"]], cwd=tmpdir, deadline_seconds=60)
        # the build stays whole: a solution the step changed loses the dropped test projects
        csproj = [x["path"] for x in drops
                  if x["action"] == "remove" and x["path"].lower().endswith(".csproj")]
        sln_fixed: list = []
        if csproj:
            st = run(["git", "diff", "--cached", "--name-only"], cwd=tmpdir, deadline_seconds=60)
            for sln in [p.strip() for p in (getattr(st, "stdout", "") or "").splitlines()
                        if p.strip().lower().endswith(".sln")]:
                full = _inside(tmpdir, sln)
                if not (full and os.path.isfile(full)):
                    continue
                with open(full, encoding="utf-8-sig", errors="replace") as fh:
                    txt = fh.read()
                new, guids = strip_sln(txt, csproj, os.path.dirname(sln))
                if guids:
                    with open(full, "w", encoding="utf-8") as fh:
                        fh.write(new)
                    run(["git", "add", "--", sln], cwd=tmpdir, deadline_seconds=60)
                    sln_fixed.append(sln)
        log.warning("no_tests_guard_dropped", spec_id=str(spec_id)[:40], reason=d.get("reason"),
                    paths=[x["path"] for x in drops][:30],
                    actions=[x["action"] for x in drops][:30], sln_fixed=sln_fixed[:5])
        return drops
    except Exception as e:  # noqa: BLE001 — never break a commit on the guard
        log.warning("no_tests_guard_failed", spec_id=str(spec_id)[:40], error=str(e)[:300])
        return []


# ── one-line hooks for the frozen god-modules (code ratchets) ─────────────

def plan_decision(session: dict, todo: dict, user_message: str = "") -> dict:
    """spec_pipeline._plan_milestone: the decision for this milestone's request."""
    data = (session or {}).get("data") or {}
    spec_id = data.get("spec_id") or (data.get("todo_pipeline_v2") or {}).get("spec_id") or ""
    return decide_for(str(spec_id), str((todo or {}).get("description") or ""),
                      fallback=user_message or "", where="planner")


def strip_result(plan_text: str, result, decision: dict, milestone_id: str = "") -> str:
    """spec_pipeline._plan_milestone, after the plan-files gate: the plan without planned
    test files (result.analysis kept in sync). Never raises."""
    new = strip_plan_text(plan_text, bool((decision or {}).get("asked", True)), milestone_id)
    if new is not plan_text and result is not None:
        try:
            result.analysis = new
        except Exception as e:  # noqa: BLE001
            log.warning("no_tests_plan_result_sync_failed", error=type(e).__name__)
    return new


def spec_strip(kept: list, kept_old: list, user_message: str, get: Optional[Callable] = None) -> tuple:
    """spec_generator._strip_unsolicited_test_todos: (kept, kept_old, n stripped) after the
    test-only code todos leave (conservative ask on the user's message). Never raises."""
    try:
        d = decide([user_message], user_message)
        log.info("no_tests_guard_decision", where="spec_gen", asked=d["asked"], reason=d["reason"])
        k2, idx2, gone = strip_spec_todos(kept, d["asked"], get)
        if not gone:
            return kept, kept_old, 0
        log.warning("no_tests_spec_stripped", titles=gone[:10])
        return k2, [kept_old[j] for j in idx2], len(gone)
    except Exception as e:  # noqa: BLE001 — never break spec generation
        log.warning("no_tests_spec_strip_failed", error=str(e)[:200])
        return kept, kept_old, 0


def commit_step(tmpdir: str, run: Callable, pr_meta: Optional[dict], task: str,
                changed_files: list, meta: Optional[dict] = None) -> list:
    """claude_runner commit path, right before 'git commit': apply_commit_guard on the
    step's staged changes; returns changed_files without the removed test files (the
    dropped paths are recorded in meta['no_tests_guard_dropped']). Never raises."""
    spec_id = str((pr_meta or {}).get("spec_id") or "")
    dropped = apply_commit_guard(tmpdir, run, spec_id=spec_id, task=task or "",
                                 fallback="" if spec_id else (task or ""))
    from v2 import no_setup_guard as _nsg  # noqa: PLC0415 — no unrequested pytest.ini / requirements-dev.txt
    setup = _nsg.commit_step(tmpdir, run, user_texts(spec_id, "" if spec_id else (task or "")))
    dropped = list(dropped or []) + [{"path": p, "status": "A", "action": "remove"} for p in setup]
    if not dropped:
        return changed_files
    gone = {x["path"] for x in dropped if x["action"] == "remove"}
    if isinstance(meta, dict):
        meta["no_tests_guard_dropped"] = [x["path"] for x in dropped]
    return [f for f in changed_files or [] if str(f).replace(tmpdir.rstrip("/") + "/", "") not in gone]
