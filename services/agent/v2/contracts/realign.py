"""Consumer→contract auto-realign (P3-corrective, 2026-06-28).

When a consumer todo's staged diff calls a DIFFERENT method/path than the
locked contract requires — the GET↔POST drift that caused the
`/v1/filterCourses` 404/405 cascade — this module produces a SURGICAL,
minimal patch that conforms the call to the contract. It runs at the
per-todo commit gate, AFTER staging but BEFORE `git commit`, so:

  * No PR is ever opened carrying the divergent call.
  * The task NEVER fails — we adjust the call during the run, we do not
    block the commit ("adjust during the run, never fail").

Design constraints (reviewer-pinned):
  * Per-todo, PRE-commit, PRE-PR. No finalize re-execution, no double-PR
    risk — the danger zone the corrective realign was warned away from.
  * CONSERVATIVE. Only acts on an UNAMBIGUOUS method-drift (a call to the
    SAME path with the WRONG method) or a single lone divergent call.
    Ambiguity → no-op (better to ship a shadow-logged miss than to
    mangle an unrelated call).
  * The LLM returns a minimal {old,new} substring patch; the patch is
    applied DETERMINISTICALLY (unique-substring replace). No whole-file
    rewrite, no agentic loop, no second model turn.
  * Bounded: one shot per contract. Pure helpers NEVER raise; the
    orchestrator catches per-target.
  * Shadow by default (SQ_CONTRACT_REALIGN). Shadow logs the planned
    patch WITHOUT writing; `apply` writes + re-stages.

LLM-free and IO-free by construction: the orchestrator takes callbacks
(`llm_call`, `read_file`, `write_file`, `git_add`), so the planning +
patching logic is unit-testable and claude_runner owns litellm + git.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

# OpenAI-shape tool the focused completion is asked to call. Mirrors the
# SUBMIT_METADATA_TOOL convention used elsewhere in the runner.
REALIGN_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_realign",
        "description": (
            "Return the MINIMAL edit that makes one HTTP client call "
            "conform to the locked API contract."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "old": {
                    "type": "string",
                    "description": (
                        "The EXACT substring currently in the file to "
                        "replace — copied VERBATIM including whitespace. "
                        "Must occur exactly once in the file."
                    ),
                },
                "new": {
                    "type": "string",
                    "description": (
                        "The replacement that calls the contract's exact "
                        "method+path, restructuring parameters as needed "
                        "(GET/DELETE carry data in the query string; "
                        "POST/PUT/PATCH carry it in the request body)."
                    ),
                },
                "note": {
                    "type": "string",
                    "description": "One short line describing the change.",
                },
            },
            "required": ["old", "new"],
        },
    },
}


def _norm_path(p: str) -> str:
    """Normalize a URL/path for comparison ONLY (never for editing):
    drop scheme+host, query, and fragment; collapse a trailing slash;
    lowercase. Conservative + total — never raises."""
    if not p or not isinstance(p, str):
        return ""
    s = p.strip()
    # strip scheme://host
    if "://" in s:
        s = s.split("://", 1)[1]
        s = s[s.find("/"):] if "/" in s else "/"
    # strip query / fragment
    for sep in ("?", "#"):
        if sep in s:
            s = s.split(sep, 1)[0]
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    if not s.startswith("/"):
        s = "/" + s
    return s.lower()


def _paths_match(a: str, b: str, equiv: Optional[Callable[[str, str], bool]]) -> bool:
    """Path equivalence: prefer the adapter's tested predicate (handles
    `{param}` segments); fall back to normalized string equality."""
    if equiv is not None:
        try:
            if equiv(a, b):
                return True
        except Exception:
            pass
    return _norm_path(a) == _norm_path(b)


def _last_segment(p: str) -> str:
    """Last meaningful (non-param) path segment, lowercased. Total."""
    try:
        segs = [
            s for s in _norm_path(p).strip("/").split("/")
            if s and not (s.startswith("{") or s.startswith(":"))
        ]
        return segs[-1] if segs else ""
    except Exception:
        return ""


def _paths_related(a: str, b: str) -> bool:
    """Conservative relatedness for the lone-call branch: the two paths name
    the SAME resource — EQUAL last segment only. The old substring rule
    (`filter` in `filters`) paired a contract `POST /v1/courses/filter` with
    a correct, DIFFERENT `GET /v1/courses/filters` call and, in apply mode,
    rewrote it (2026-09-06 refutation). An unrelated call (`/v1/auth/login`
    vs `/v1/filterCourses`) is never mistaken for the contract's drifted call."""
    la, lb = _last_segment(a), _last_segment(b)
    if not la or not lb:
        return False
    return la == lb


_METHOD_NEAR_PATH_WINDOW = 240


def file_already_conforms(file_text: str, method: str, path: str) -> bool:
    """True when the CURRENT file text already contains the contract path
    with the contract method adjacent (`.post(` / `method: 'POST'` /
    `PostAsync(` / `HttpMethod.Post` / `@Post(` within a short window) — i.e.
    the correct call exists (possibly on an unchanged context line the diff-
    only extractor cannot see) and realign must NOT re-point another call
    onto it (2026-09-06 refutation). Pure; never raises."""
    try:
        text = file_text or ""
        m = (method or "").strip()
        p = _norm_path(path).strip("/")
        if not text or not m or not p:
            return False
        low = text.lower()
        needles = {p.lower(), "/" + p.lower()}
        verb = m.lower()
        verb_pat = re.compile(
            r"(\.\s*" + verb + r"\s*[(<]"                      # .post( / .post<T>(
            r"|method\s*[:=]\s*['\"`]" + verb + r"['\"`]"       # method: 'POST'
            r"|\b" + verb + r"(?:asjson|fromjson)?async\s*[(<]"  # PostAsync( / PostAsJsonAsync(
            r"|httpmethod\." + verb + r"\b"                    # HttpMethod.Post
            r"|@" + verb + r"\s*\()", re.IGNORECASE)
        for needle in needles:
            start = 0
            while True:
                i = low.find(needle, start)
                if i < 0:
                    break
                window = low[max(0, i - _METHOD_NEAR_PATH_WINDOW): i + len(needle) + _METHOD_NEAR_PATH_WINDOW]
                if verb_pat.search(window):
                    return True
                start = i + len(needle)
        return False
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.contract_realign").warning(
            "realign_conformance_scan_failed", error=str(e)[:120])
        return False


def find_drift(
    expected_method: str,
    expected_path: str,
    facts: list,
    *,
    paths_equivalent: Optional[Callable[[str, str], bool]] = None,
) -> Optional[Any]:
    """Return the single consumer HTTP fact that drifted from the
    contract, or None when the drift is not unambiguous.

    `facts` are ExtractedHttpFact-like (attrs: method, url). Drift =
      1) a call to an EQUIVALENT path but a DIFFERENT method (the classic
         GET↔POST). If exactly one such fact → that is the target.
      2) else, if there is exactly ONE consumer call total and it matches
         neither method nor path → that lone wrong call is the target.
    Anything else (no facts, several equally-plausible candidates) → None.
    Never raises."""
    try:
        em = (expected_method or "").upper()
        if not em or not expected_path or not facts:
            return None

        def _m(f) -> str:
            return (getattr(f, "method", "") or "").upper()

        def _u(f) -> str:
            return getattr(f, "url", "") or ""

        # An exact match already exists → no divergence to fix here.
        for f in facts:
            if _m(f) == em and _paths_match(_u(f), expected_path, paths_equivalent):
                return None

        # 1) same path, wrong method — the precise drift class.
        same_path = [
            f for f in facts
            if _paths_match(_u(f), expected_path, paths_equivalent) and _m(f) != em
        ]
        if len(same_path) == 1:
            return same_path[0]
        if len(same_path) > 1:
            return None  # ambiguous — don't guess

        # 2) a single lone call whose path is RELATED to the contract path
        #    (shared resource segment) but drifted → the wrong call. The
        #    relatedness guard refuses an unrelated lone call so we never
        #    re-point a call that was never meant for this contract.
        if len(facts) == 1 and _paths_related(_u(facts[0]), expected_path):
            return facts[0]

        return None
    except Exception:
        return None


def resolve_adapter(diff_files: dict, project: dict):
    """The adapter realign extracts with — FILES FIRST (the staged diff's
    extensions), the project's declared language only as the fallback. The
    old `adapter_for_project`-only lookup was None on every real project row
    (empty settings.languages), so the apply-mode path was dead while the
    verdict it reacted to came from the files adapter (2026-09-06 refutation).
    Never raises."""
    try:
        from v2.contracts.registry import adapter_for_files, adapter_for_project  # noqa: PLC0415
        return adapter_for_files((diff_files or {}).keys()) or adapter_for_project(project or {})
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.contract_realign").warning(
            "realign_adapter_resolve_failed", error=str(e)[:120])
        return None


def realign_targets(
    *,
    contracts: list,
    verdicts: list,
    diff_files: dict,
    adapter: Any,
    project_id: str = "",
) -> list:
    """Pair each FAILED consumer verdict with the drifted call + the
    contract's expected endpoint. Returns target dicts:
        {contract_id, method, path, fact}
    Only consumer-role `endpoint_called` failures are eligible (producer
    divergence is handled by contract reconciliation at finalize, not by
    rewriting the producer). Never raises."""
    try:
        failed_ids = {
            v.get("contract_id")
            for v in (verdicts or [])
            if v.get("role") == "consumer"
            and v.get("check") == "endpoint_called"
            and not v.get("passed")
            and not v.get("advisory")
        }
        if not failed_ids:
            return []
        extract = getattr(adapter, "extract_consumer_facts", None)
        if extract is None:
            return []
        facts = extract(diff_files) or []
        if not facts:
            return []
        equiv = getattr(adapter, "_http_paths_equivalent", None)
        targets = []
        for c in (contracts or []):
            if not isinstance(c, dict):
                continue
            cid = c.get("id")
            if cid not in failed_ids:
                continue
            ep = c.get("endpoint") or {}
            method = (ep.get("method") or "").upper()
            path = ep.get("path") or ""
            if not method or not path:
                continue
            fact = find_drift(method, path, facts, paths_equivalent=equiv)
            if fact is None:
                continue
            targets.append(
                {"contract_id": cid, "method": method, "path": path, "fact": fact}
            )
        return targets
    except Exception:
        return []


def build_messages(method: str, path: str, fact: Any, file_text: str) -> list:
    """Focused, single-call prompt: conform exactly ONE call. Pure."""
    snippet = getattr(fact, "raw_snippet", "") or ""
    fpath = getattr(fact, "file_path", "") or ""
    system = (
        "You conform ONE HTTP client call to a locked API contract. The "
        "contract is the source of truth: the call MUST use the contract's "
        "exact HTTP method and path. Change the method and/or path and "
        "restructure the parameters accordingly — GET and DELETE carry "
        "data in the query string; POST, PUT and PATCH carry it in the "
        "request body. Change NOTHING unrelated. Return your edit ONLY via "
        "the submit_realign tool as a minimal {old,new} substring patch; "
        "`old` must be copied VERBATIM from the file and must occur exactly "
        "once."
    )
    user = (
        f"Contract requires this call to be exactly: {method} {path}\n\n"
        f"The divergent call (seen in the diff):\n{snippet}\n\n"
        f"File `{fpath}` current contents:\n```\n{(file_text or '')[:8000]}\n```\n\n"
        "Return the minimal patch via submit_realign."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def apply_patch(file_text: str, old: str, new: str) -> Optional[str]:
    """Deterministic, surgical apply: replace `old`→`new` ONLY when `old`
    occurs exactly once. Returns the new text, or None when the patch is
    empty, a no-op, or not uniquely locatable (→ caller leaves the file
    untouched). Pure, never raises."""
    try:
        if not old or not isinstance(old, str) or not isinstance(new, str):
            return None
        if old == new:
            return None
        if file_text.count(old) != 1:
            return None
        return file_text.replace(old, new, 1)
    except Exception:
        return None


def run_realign(
    targets: list,
    *,
    read_file: Callable[[str], Optional[str]],
    write_file: Callable[[str, str], None],
    git_add: Callable[[str], None],
    llm_call: Callable[[list], Optional[dict]],
    apply: bool,
    log: Optional[Callable[[dict], None]] = None,
) -> list:
    """Orchestrate the realign for each target via callbacks. For each:
    read file → LLM minimal patch → deterministic apply → (apply) write +
    git add. Returns a record per target. Never raises to the caller."""
    records = []
    for t in (targets or []):
        fact = t.get("fact")
        rel = getattr(fact, "file_path", "") or ""
        rec = {
            "contract_id": t.get("contract_id"),
            "method": t.get("method"),
            "path": t.get("path"),
            "file": rel,
            "applied": False,
            "status": "",
        }
        try:
            file_text = read_file(rel) if rel else None
            if not file_text:
                rec["status"] = "file-unreadable"
                records.append(rec)
                if log:
                    log(rec)
                continue
            if file_already_conforms(file_text, t.get("method") or "", t.get("path") or ""):
                # The correct call is already in the file (a context line the
                # diff-only verdict could not see) — the paired "drift" is a
                # different, legitimate call. Never rewrite it.
                rec["status"] = "already-conforms"
                records.append(rec)
                if log:
                    log(rec)
                continue
            args = llm_call(build_messages(t.get("method"), t.get("path"), fact, file_text))
            if not isinstance(args, dict):
                rec["status"] = "no-llm-patch"
                records.append(rec)
                if log:
                    log(rec)
                continue
            old = args.get("old") or ""
            new = args.get("new") or ""
            patched = apply_patch(file_text, old, new)
            if patched is None:
                rec["status"] = "patch-not-unique-or-noop"
                rec["old_preview"] = old[:80]
                records.append(rec)
                if log:
                    log(rec)
                continue
            rec["old_preview"] = old[:120]
            rec["new_preview"] = new[:120]
            rec["note"] = (args.get("note") or "")[:160]
            if apply:
                write_file(rel, patched)
                git_add(rel)
                rec["applied"] = True
                rec["status"] = "applied"
            else:
                rec["status"] = "shadow-planned"
        except Exception as e:  # noqa: BLE001
            rec["status"] = f"error:{type(e).__name__}"
        records.append(rec)
        if log:
            log(rec)
    return records


__all__ = [
    "REALIGN_TOOL",
    "file_already_conforms",
    "find_drift",
    "realign_targets",
    "build_messages",
    "apply_patch",
    "run_realign",
]
