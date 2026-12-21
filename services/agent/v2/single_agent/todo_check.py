"""Per-todo delivery check for the single agent (honesty, spec_150349b6 2026-12-13).

v2#49: the owner approved 4 todos; the session (which only saw the request + acceptance criteria) delivered 2
(source_url on upload_file_to_bank + the SSRF guard), silently skipped «a longer v1 timeout for uploads» and «the
same URL option for upload_media», every todo was still marked completed and the owner got «✅ خلص».

Now the approved todos go into the task prompt as T1..Tn and the agent ends its reply with a squad-todos block —
one entry per todo: done (with the changed file refs), not_needed (with the existing file that already does it and
why) or not_done (why). Squad then checks every claim against the session's own diff: "done" needs at least one
cited file that the diff really changes; "not_needed" needs a cited file that exists and a reason; a todo with no
entry, or a claim the diff does not back, is NOT done. Any not-done todo → one repair round in the same session;
still missing after it → on_mode marks that todo failed (spec partial_success) and the owner's final lists it in
plain words (v2/todo_delivery.py), never «خلص».
PURE except os.path.exists on the checkouts; never raises.
"""
from __future__ import annotations

import json
import os
import re

from observability.logging import get_logger

_log = get_logger("squadcode.single_agent")

DONE, NOT_NEEDED, NOT_DONE = "done", "not_needed", "not_done"
# sa-fixes2: a step that needs the live server / its logs / the production database /
# deployed config can never be «done» by the session (spec_cbb44665 T1 «confirm deployed config» was marked done while
# the agent's own why said «no runtime values were read») — it is reported «يحتاج تنفيذ يدوي», never repaired.
NEEDS_ACCESS = "needs_access"
_NO_ACCESS_WHY = re.compile(
    r"(?:no|not|never|without)\s+(?:\w+\s+){0,3}(?:runtime|deployed|live|production|prod|server)\s+(?:\w+\s+){0,2}"
    r"(?:values?|config\w*|settings?|logs?|data)?\s*(?:were|was|is|are)?\s*(?:read|available|accessible|checked)|"
    r"(?:could|can)\s*not\s+(?:read|access|reach|check)\s+(?:the\s+)?(?:runtime|deployed|live|production|server|logs?)|"
    r"no\s+access\s+to|لا\s+يوجد\s+وصول|ما\s+في\s+وصول|لم\s+(?:أتمكن|يتم)\s+(?:من\s+)?(?:الوصول|قراءة)", re.I)
_BLOCK = re.compile(r"```squad-todos[^\n]*\n(.*?)```", re.S)
_REF_LINE = re.compile(r"(:\d+(?:-\d+)?)+$")
_OBJ = re.compile(r"\{[^{}]*\}")


def items(todos: list) -> list:
    """[{"id": "T1", "idx", "title", "done_when", "todo_id"}] of the approved todos (order kept)."""
    out = []
    for i, t in enumerate(todos or []):
        d = t.get("data") if isinstance(t.get("data"), dict) else {}
        if not d and isinstance(t.get("data"), str):
            try:
                d = json.loads(t["data"]) or {}
            except ValueError as e:
                _log.debug("todo_check.bad_todo_data", error=str(e)[:80])
                d = {}
        title = str(d.get("title") or t.get("title") or t.get("description") or "").strip()
        dw = str(d.get("done_when") or t.get("acceptance") or "").strip()
        if dw in ("0", "None"):
            dw = ""
        out.append({"id": f"T{i + 1}", "idx": i, "title": title[:300], "done_when": dw[:400],
                    "todo_id": str(t.get("id") or ""),
                    **({"unverified_premise": True} if t.get("unverified_premise") else {})})
    return out


def parse(report: str) -> tuple:
    """({"T1": {"status", "evidence", "why"}}, the report without the block). Last block wins."""
    text = str(report or "")
    found: dict = {}
    for raw in _BLOCK.findall(text):
        try:
            rows = json.loads(raw.strip())
        except ValueError:      # tolerate a trailing comma / one broken entry: read the entries one by one
            rows = []
            for obj in _OBJ.findall(raw):
                try:
                    rows.append(json.loads(re.sub(r",\s*([}\]])", r"\1", obj)))
                except ValueError as e:
                    _log.debug("todo_check.bad_entry", error=str(e)[:80])
        if isinstance(rows, dict):
            rows = rows.get("todos") or []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            st = str(r.get("status") or "").strip().lower().replace("-", "_").replace(" ", "_")
            ev = r.get("evidence") or r.get("files") or []
            found[str(r["id"]).strip().upper()] = {
                "status": st if st in (DONE, NOT_NEEDED, NOT_DONE, NEEDS_ACCESS) else NOT_DONE,
                "evidence": [str(x) for x in (ev if isinstance(ev, list) else [ev])][:12],
                "why": str(r.get("why") or r.get("note") or "")[:400]}
    return found, _BLOCK.sub("", text).strip()


def _changed_paths(diffs: dict) -> set:
    out = set()
    for d, (ns, _df) in (diffs or {}).items():
        for ln in str(ns or "").splitlines():
            p = ln.split("\t")[-1].strip()
            if p:
                out.add(p)
                out.add(f"{d}/{p}")
    return out


def _clean(ref: str) -> str:
    r = str(ref or "").strip().strip("`'\"").removeprefix("./")
    return _REF_LINE.sub("", r).strip()


def _in_diff(ref: str, changed: set) -> bool:
    r = _clean(ref)
    return bool(r) and any(c == r or c.endswith("/" + r) or r.endswith("/" + c) for c in changed)


def _exists(ref: str, repos: list) -> bool:
    r = _clean(ref)
    if not r:
        return False
    for repo in repos or []:
        base = getattr(repo, "path", "") or ""
        cands = [r] + ([r.split("/", 1)[1]] if "/" in r and r.split("/", 1)[0] == getattr(repo, "dir_name", "") else [])
        if any(base and os.path.isfile(os.path.join(base, c)) for c in cands):
            return True
    return False


def _access_on() -> bool:
    try:
        from v2 import followup_context as _fuc  # noqa: PLC0415
        return _fuc.on()
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_check.access_flag_failed", error=type(e).__name__)
        return False


def needs_access(item: dict) -> bool:
    """PURE (+import). The approved step itself needs the live server / logs / prod DB / deployed config."""
    try:
        from v2 import followup_context as _fuc  # noqa: PLC0415
        return _fuc.needs_access(f"{item.get('title') or ''} {item.get('done_when') or ''}")
    except Exception as e:  # noqa: BLE001
        _log.debug("todo_check.needs_access_failed", error=type(e).__name__)
        return False


def verify(todo_items: list, parsed: dict, diffs: dict, repos: list) -> list:
    """PURE (+exists). One verdict per approved todo: {"id", "idx", "title", "status", "evidence", "why"}."""
    changed = _changed_paths(diffs)
    access = _access_on()
    out = []
    for it in todo_items or []:
        p = (parsed or {}).get(it["id"]) or {}
        st, ev, why = p.get("status"), list(p.get("evidence") or []), str(p.get("why") or "")
        if access and (st == NEEDS_ACCESS or (needs_access(it) and st in (DONE, NOT_NEEDED, None))
                       or (st in (DONE, NOT_NEEDED) and _NO_ACCESS_WHY.search(why))):
            st, why = NEEDS_ACCESS, (why if st == NEEDS_ACCESS and why else
                                     "needs the live server / its logs / deployed configuration, which Squad cannot "
                                     "reach" + (f" ({why[:200]})" if why else ""))
        elif st == NEEDS_ACCESS:
            st = NOT_DONE
        if st == NEEDS_ACCESS:
            pass
        elif not p:
            st, why = NOT_DONE, "the session did not report this step"
        elif st == DONE and not any(_in_diff(e, changed) for e in ev):
            st, why = NOT_DONE, "reported done, but none of the cited files is changed: " + ", ".join(ev[:4])
        elif st == NOT_NEEDED and not (why.strip() and any(_exists(e, repos) for e in ev)):
            st, why = NOT_DONE, "reported as not needed without an existing file that already does it"
        out.append({"id": it["id"], "idx": it["idx"], "todo_id": it.get("todo_id", ""), "title": it["title"],
                    "status": st, "evidence": ev[:8], "why": why[:400]})
    return out


def missing(verdicts: list) -> list:
    return [v for v in verdicts or [] if v.get("status") == NOT_DONE]


def manual(verdicts: list) -> list:
    """The approved steps only the owner can do (live server / logs / deployed config) — never done, never repaired."""
    return [v for v in verdicts or [] if v.get("status") == NEEDS_ACCESS]


def attach_tests(verdicts: list, tests: dict) -> list:
    """Every verdict gets the test result of its repo(s) in its evidence: the repo its
    cited files are in, else every repo that ran / could not run tests. Mutates + returns."""
    lines = {d: r.get("line") for d, r in (tests or {}).items() if isinstance(r, dict) and r.get("line")}
    if not lines:
        return verdicts
    for v in verdicts or []:
        cited = {str(e).split("/", 1)[0] for e in v.get("evidence") or [] if "/" in str(e)}
        mine = [ln for d, ln in lines.items() if d in cited] or list(lines.values())
        v["tests"] = mine[:3]
        v["evidence"] = list(v.get("evidence") or []) + [f"tests: {ln}" for ln in mine[:3]
                                                         if f"tests: {ln}" not in (v.get("evidence") or [])]
    return verdicts


__all__ = ["DONE", "NEEDS_ACCESS", "NOT_DONE", "NOT_NEEDED", "attach_tests", "items", "manual", "missing",
           "needs_access", "parse", "verify"]
