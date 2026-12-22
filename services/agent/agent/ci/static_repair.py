"""agent/ci/static_repair.py — Squad repairs the NEW errors the repo's own static checks report (pytest #14853 run 3:
one DeepSeek round on 6 new errors — 5 mypy + 1 ruff E501 — made no progress; the build self-heal prompt had the error
lines but not the code around them, the change that caused them, the errors that were already there, or what the
tool's error codes mean).

repair(...) runs after agent/ci/static_checks.run found new errors on the PR head:

  1. auto-fix   The repo's OWN fixers first (pre-commit fixer hooks such as ruff --fix / ruff-format, or ruff check
                --fix with safe fixes only) on the files with lint / format errors. Kept only when it removes errors.
  2. rounds     Up to SQ_STATIC_REPAIR_ROUNDS (default 3) model rounds on SQ_STATIC_REPAIR_MODEL (default: the
                strongest configured coding model — the priciest tool-capable model of the coding / reasoning stages,
                e.g. deepseek-v4-pro in the DeepSeek preset). Each round gets the exact error list (file:line:code:
                message), the code around every error (±40 lines), the diff that introduced them, the errors that
                already exist on the base (never touched) and what each error code means. The checks re-run after
                every round; a round that does not lower the count is reverted; the loop stops when clean or when a
                round leaves the same error set (no progress).
  3. ignores    A round never "fixes" by silencing: a blanket «# type: ignore» / «# noqa» it adds is removed. A
                targeted «# type: ignore[code]» / «# noqa: CODE» stays only when the repo already uses targeted
                ignores for that code AND the line carries a justification comment; kept ones are reported.

The per-round results («round 1 6→2, round 2 2→0») go to the PR body and the chat (static_checks.summary /
chat_line). The request's cost cap is checked before every round. Never raises.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.static_repair")

AUTOFIX = "auto-fix"
CODING_STAGES = ("execution", "bug_fix", "refactor", "complex_logic", "escalation", "planning", "analysis")
FENCE = "~" * 3
_WINDOW = 40
_WINDOWS_CAP = 26_000
_DIFF_CAP = 14_000
_MYPY_CODE = re.compile(r"\[([a-z][a-z0-9-]*)\]\s*$")
_RUFF_CODE = re.compile(r"^([A-Z]{1,4}\d{2,4})\b")
_LINE = re.compile(r"^(?P<file>[^\s:][^:\n]*?\.[A-Za-z0-9]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>\S.*)$")
_TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore(?P<codes>\[[^\]]*\])?(?P<rest>.*)$")
_NOQA = re.compile(r"#\s*noqa(?::\s*(?P<codes>[A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*))?(?P<rest>.*)$", re.I)

# What the codes mean + the usual minimal fix (mypy: https://mypy.readthedocs.io/en/stable/error_code_list.html,
# ruff: https://docs.astral.sh/ruff/rules/). The model gets only the entries for the codes it has to fix.
MYPY_HINTS = {
    "arg-type": "an argument's type does not match the parameter. Fix the value's type or the signature / overload "
                "that changed; a generic class may need its type parameter (Foo[T]), or a cast(...) at the call "
                "site when the runtime value is right.",
    "assignment": "the assigned value's type does not match the variable's declared type. Widen the declaration or "
                  "convert the value — do not drop the annotation.",
    "return-value": "the returned value does not match the declared return type. Fix the annotation or the value.",
    "misc": "a general typing error (e.g. «Incompatible redefinition», a TypeVar used in the wrong place). Read the "
            "message literally; a redefinition usually means one name defined twice (rename or merge).",
    "attr-defined": "the type has no such attribute. A wrapper / generic type may hide it — annotate the variable "
                    "with the type that has it, or reach it through the right object.",
    "union-attr": "an attribute is used on an Optional / Union member that lacks it. Narrow first (if x is not None, "
                  "isinstance).",
    "comparison-overlap": "an identity / equality check between types mypy thinks can never be equal (e.g. a "
                          "function object vs a wrapper class instance after a type changed). Compare the same kind "
                          "of object, or narrow / cast one side to the type it really has at runtime.",
    "override": "a method signature is incompatible with the base class method. Keep the base signature compatible "
                "(same parameters, compatible return type).",
    "call-overload": "no overload variant matches the call. Add / fix the overload that covers this call, or change "
                     "the call's argument types.",
    "type-var": "a value does not satisfy a TypeVar's bound / constraints. Fix the bound or the value's type.",
    "valid-type": "something used as a type is not a valid type (a variable, a function). Use a real type or alias.",
    "no-any-return": "a function declared to return a concrete type returns Any. Add a cast or annotate the source.",
    "no-untyped-def": "the function lacks annotations under a strict setting. Annotate all parameters and the return.",
    "var-annotated": "mypy needs an annotation for this variable (e.g. an empty list / dict). Add one.",
    "index": "indexing a value whose type does not support it. Narrow or annotate the container type.",
    "operator": "an operator is not supported for these operand types. Fix the operand types.",
    "name-defined": "the name is not defined (missing import, or only imported under TYPE_CHECKING but used at "
                    "runtime). Import it where it is used.",
    "call-arg": "wrong number / names of arguments for the callee. Match the callee's signature.",
    "has-type": "mypy cannot infer the type of a name at this point (often a circular / late definition). Annotate it.",
    "unused-ignore": "a «# type: ignore» comment that is no longer needed. Remove it.",
    "redundant-cast": "a cast to the type the value already has. Remove the cast.",
    "unreachable": "code mypy proves can never run. Fix the narrowing that made it unreachable.",
    "func-returns-value": "the result of a function that returns None is used. Do not use it, or fix the callee.",
    "possibly-undefined": "a name may be unbound on some path. Define it on every path.",
    "import-untyped": "an import of a package without type hints. Follow how the repo already handles that package.",
    "import-not-found": "mypy cannot find the module. Fix the import path.",
    "list-item": "a list item has the wrong type for the list's element type.",
    "dict-item": "a dict entry has the wrong key / value type.",
    "truthy-function": "a function object is used in a boolean context (always true). Call it or compare it.",
    "type-arg": "a generic type is used without its type parameters under a strict setting. Add them (Foo[T]).",
    "no-redef": "a name is defined twice. Rename or remove one definition.",
}
RUFF_HINTS = {
    "E501": "line too long. Wrap it to the repo's line-length: split the expression inside parentheses, put a long "
            "docstring / comment on two lines, or split a long string into adjacent literals. Never add «# noqa».",
    "F401": "an unused import. Remove it (or re-export it via __all__ if the module is a public API).",
    "F811": "a name redefined without being used. Remove the duplicate definition / import.",
    "F841": "a local variable is assigned but never used. Remove it.",
    "TC": "an import is in the wrong place for typing: TC001-TC003 move an import used only in annotations into an "
          "«if TYPE_CHECKING:» block; TC004 means an import inside «if TYPE_CHECKING:» is used at RUNTIME — move it "
          "out of the block.",
    "I001": "the import block is not sorted the way the repo's isort settings want. Re-order it.",
    "UP": "pyupgrade: use the newer syntax the rule names (e.g. X | None, builtin generics).",
    "B": "flake8-bugbear: a likely bug pattern; follow the rule's message.",
    "D": "pydocstyle: the docstring shape the rule names (one-line summary, blank line, mood).",
    "W": "whitespace (trailing whitespace / blank line at end of file). Remove it.",
    "PLC0415": "an import inside a function. Move it to the top unless the repo does lazy imports there on purpose.",
    "RUF": "a ruff-specific rule; follow the message.",
}


# ── config ────────────────────────────────────────────────────────────────────────────────────────────────────
def rounds() -> int:
    """SQ_STATIC_REPAIR_ROUNDS (default 3, 0 = no model rounds, max 8)."""
    try:
        return max(0, min(8, int(os.getenv("SQ_STATIC_REPAIR_ROUNDS", "3") or 3)))
    except ValueError:
        _log.warning("static_repair.bad_rounds_env")
        return 3


def _price(model: str, provider: str) -> tuple:
    try:
        from cost.pricing import price_for_model  # noqa: PLC0415
        p_in, p_out = price_for_model(model, provider)
        return int(p_out or 0), int(p_in or 0)
    except Exception as e:  # noqa: BLE001
        _log.debug("static_repair.price_failed", error=type(e).__name__)
        return 0, 0


def _tools_ok(model: str, provider: str) -> bool:
    try:
        from model_capabilities import lookup  # noqa: PLC0415
        return lookup(model, provider).has("tools") is not False
    except Exception as e:  # noqa: BLE001
        _log.debug("static_repair.caps_failed", error=type(e).__name__)
        return True


def _matches(want: str, model: str, provider: str) -> bool:
    w = (want or "").strip().lower()
    m = (model or "").lower()
    bare = m.split("/", 1)[-1]
    return bool(w) and w in (m, bare, f"{(provider or '').lower()}/{bare}")


def pick_model(chains: dict, want: str = "", *, price: Optional[Callable] = None,
               creds: Optional[Callable] = None, tools_ok: Optional[Callable] = None) -> tuple:
    """PURE (lookups injected). chains = {stage: [(litellm model, provider), ...]} → (model, provider, why).
    want (SQ_STATIC_REPAIR_MODEL) wins when it is configured for some stage; else the strongest configured coding
    model: the first usable entry of each coding / reasoning stage, ranked by price (output, then input), the coding
    stage first on a tie. ("", "", why) = none configured."""
    price = price or _price
    creds = creds or (lambda p: True)
    tools_ok = tools_ok or (lambda m, p: True)
    if want:
        for stage, chain in chains.items():
            for m, p in chain or []:
                if _matches(want, m, p) and creds(p):
                    return m, p, f"SQ_STATIC_REPAIR_MODEL ({stage})"
        _log.warning("static_repair.model_not_configured", want=want[:80])
    cands = []
    for i, stage in enumerate(CODING_STAGES):
        for m, p in chains.get(stage) or []:
            if creds(p):
                if tools_ok(m, p):
                    cands.append((price(m, p), -i, m, p, stage))
                break
    if not cands:
        return "", "", "no coding model configured"
    cands.sort(reverse=True)
    _pr, _i, m, p, stage = cands[0]
    return m, p, f"strongest configured coding model ({stage})"


def repair_model() -> tuple:
    """(litellm model, provider, why) for the repair rounds; ("", "", why) = fall back to the execution stage."""
    try:
        from claude_runner import _provider_creds_present  # noqa: PLC0415
        from v2.stage_models import get_stage_models  # noqa: PLC0415
        own = [(m, p) for m, p in (get_stage_models("static_repair") or []) if _provider_creds_present(p)]
        if own and not os.getenv("SQ_STATIC_REPAIR_MODEL", "").strip():   # the stage's own model (a preset override)
            return own[0][0], own[0][1], "the static_repair stage model"
        chains = {s: list(get_stage_models(s) or []) for s in CODING_STAGES}
        return pick_model(chains, os.getenv("SQ_STATIC_REPAIR_MODEL", "").strip(), creds=_provider_creds_present,
                          tools_ok=_tools_ok)
    except Exception as e:  # noqa: BLE001
        _log.warning("static_repair.model_lookup_failed", error=type(e).__name__)
        return "", "", f"model lookup failed ({type(e).__name__})"


# ── errors ────────────────────────────────────────────────────────────────────────────────────────────────────
def parse_errors(lines: Any) -> list:
    """PURE. [{file, line, col, code, msg, tool, raw}] of compare-report lines («path:line[:col]: message»)."""
    out = []
    for raw in lines or []:
        m = _LINE.match(str(raw or "").strip())
        if not m:
            continue
        msg = m["msg"].strip()
        tool, code = "", ""
        mm = _MYPY_CODE.search(msg)
        if msg.startswith(("error:", "warning:")) or mm:
            tool, code = "mypy", (mm.group(1) if mm else "")
        else:
            rm = _RUFF_CODE.match(msg)
            if rm:
                tool, code = "lint", rm.group(1)
        out.append({"file": m["file"].strip(), "line": int(m["line"]), "col": int(m["col"] or 0), "code": code,
                    "msg": msg, "tool": tool, "raw": str(raw).strip()})
    return out


def key(e: dict) -> str:
    """PURE. The identity of an error without its position (a fix elsewhere in the file shifts line numbers)."""
    msg = re.sub(r"\(\d+ > \d+\)", "(N > N)", str(e.get("msg") or ""))
    msg = re.sub(r"\b(line|col|column) \d+\b", r"\1 N", msg)
    msg = re.sub(r"\s+", " ", msg).strip()[:240]
    return f"{e.get('file')}|{e.get('code')}|{msg}"


def key_set(errors: list) -> list:
    return sorted(key(e) for e in errors or [])


def hints_for(errors: list) -> str:
    """PURE. What each error code in the list means (mypy / ruff docs, condensed)."""
    lines, seen = [], set()
    by_len = sorted(RUFF_HINTS.items(), key=lambda kv: -len(kv[0]))
    for e in errors or []:
        code = str(e.get("code") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        if e.get("tool") == "mypy":
            h = MYPY_HINTS.get(code)
            if h:
                lines.append(f"- mypy [{code}]: {h}")
        else:
            h = RUFF_HINTS.get(code) or next((v for k, v in by_len if code.startswith(k)), "")
            if h:
                lines.append(f"- {code}: {h}")
    return "\n".join(lines)


def load_new(state_dir: str) -> list:
    """The full list of new-error lines the last compare wrote (new.json); [] when missing."""
    try:
        with open(os.path.join(state_dir, "new.json"), encoding="utf-8") as f:
            return list((json.load(f) or {}).get("new") or [])
    except (OSError, ValueError) as e:
        _log.debug("static_repair.new_json_unreadable", error=type(e).__name__)
        return []


def baseline_in(state_dir: str, files: list, limit: int = 40) -> list:
    """Example lines of the errors that ALREADY exist on the base in these files (never to be touched)."""
    try:
        with open(os.path.join(state_dir, "baseline.json"), encoding="utf-8") as f:
            ex = (json.load(f) or {}).get("examples") or {}
    except (OSError, ValueError) as e:
        _log.debug("static_repair.baseline_unreadable", error=type(e).__name__)
        return []
    want = set(files or [])
    out: list = []
    for k, lines in sorted(ex.items()):
        if str(k).split("|", 1)[0] in want:
            out += [str(x) for x in lines or []]
    return out[:limit]


# ── context for the model ─────────────────────────────────────────────────────────────────────────────────────
def code_windows(cwd: str, errors: list, radius: int = _WINDOW, cap: int = _WINDOWS_CAP) -> str:
    """The code around every error (±radius lines, merged per file, numbered), cut at cap chars."""
    by_file: dict = {}
    for e in errors or []:
        by_file.setdefault(e["file"], []).append(int(e.get("line") or 1))
    parts, used = [], 0
    for path, lines in by_file.items():
        try:
            with open(os.path.join(cwd, path), encoding="utf-8", errors="replace") as f:
                src = f.read().splitlines()
        except OSError as e:
            _log.debug("static_repair.window_unreadable", error=type(e).__name__)
            continue
        spans: list = []
        for ln in sorted(set(lines)):
            a, b = max(1, ln - radius), min(len(src), ln + radius)
            if spans and a <= spans[-1][1] + 1:
                spans[-1][1] = max(spans[-1][1], b)
            else:
                spans.append([a, b])
        for a, b in spans:
            body = "\n".join(f"{i:>5}| {src[i - 1]}" for i in range(a, b + 1))
            block = f"--- {path} lines {a}-{b} ---\n{body}\n"
            if used + len(block) > cap:
                parts.append(f"--- {path} lines {a}-{b}: not shown (size budget) — read it with read_file ---\n")
                continue
            parts.append(block)
            used += len(block)
    return "\n".join(parts)


def _git(cwd: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def change_diff(cwd: str, base_sha: str, first: list, cap: int = _DIFF_CAP) -> str:
    """The diff the change made vs the base: the files with errors first, then the rest, cut at cap chars."""
    try:
        names = [n for n in (_git(cwd, "diff", "--name-only", base_sha).stdout or "").splitlines() if n.strip()]
        order = [f for f in dict.fromkeys(first) if f in names] + [f for f in names if f not in first]
        out, used = [], 0
        for f in order:
            d = _git(cwd, "diff", "-U3", base_sha, "--", f).stdout or ""
            if not d:
                continue
            if used + len(d) > cap:
                out.append(f"(diff of {f} not shown — size budget)")
                continue
            out.append(d)
            used += len(d)
        return "\n".join(out)
    except (OSError, subprocess.SubprocessError) as e:
        _log.debug("static_repair.diff_failed", error=type(e).__name__)
        return ""


SYSTEM = ("You fix static-check errors (type checker / linter) in an existing repository, in place, with the "
          "smallest correct edit. You use write_file with old_str/new_str for precise edits (never rewrite a whole "
          "large file), keep runtime behaviour unchanged, keep the change's intent, and never run git.")


def build_prompt(*, errors: list, windows: str, diff: str, baseline: list, hints: str, round_no: int, of: int,
                 history: list, changed: list, original_task: str = "", check_cmd: str = "") -> str:
    """PURE. One repair round's task."""
    errs = "\n".join(f"{i}. {e['file']}:{e['line']}:{e.get('code') or '-'}: {e['msg']}"
                     for i, e in enumerate(errors, 1))
    untouched = sorted({e["file"] for e in errors if e.get("file")} - set(changed or []))
    parts = [
        f"## Static-check repair — round {round_no} of {of}",
        "The repository's OWN checks (its pre-commit / linters / type checker, run exactly as its maintainers run "
        f"them) report {len(errors)} NEW error(s) that this change introduced vs the base branch. Fix every one.",
        f"### New errors (file:line:code:message)\n{errs}",
    ]
    if untouched:
        parts.append("Some errors are in files this change did not edit (" + ", ".join(untouched[:6]) + "): they come "
                     "from a signature / type the change altered. Prefer fixing the source of the change (its "
                     "annotations, overloads, generics) so callers type-check again; edit those files only if the "
                     "new type is right and the call site really needs adapting.")
    if hints:
        parts.append(f"### What these error codes mean (tool docs)\n{hints}")
    if baseline:
        parts.append("### Errors that ALREADY exist on the base branch — do NOT touch them, they are not yours\n"
                     + "\n".join(baseline))
    if history:
        parts.append("### Earlier rounds\n" + "\n".join(history))
    if windows:
        parts.append(f"### The code around each error (current file contents, numbered)\n{windows}")
    if diff:
        parts.append(f"### The diff that introduced them (base → this change)\n{FENCE}diff\n{diff}\n{FENCE}")
    if original_task:
        parts.append(f"### What the change is for\n{original_task[:600]}")
    parts.append(
        "### Rules\n"
        "1. Fix the cause the message names, minimally; keep the change's public API and runtime behaviour.\n"
        "2. Edit with write_file old_str/new_str (read_file first if a window is not enough).\n"
        "3. NEVER silence an error: no blanket «# type: ignore», no «# noqa», no Any-casts that hide a real mismatch. "
        "A blanket ignore is removed automatically and the error comes back.\n"
        "4. Do not reformat unrelated code, do not touch the pre-existing errors above, do not edit config files to "
        "disable a check.\n"
        "5. NEVER undo what the change was asked to do: keep every guard (e.g. «if TYPE_CHECKING:» / «if not "
        "TYPE_CHECKING:»), overload, decorator, generic parameter, test and typing-check assertion the change added "
        "(a targeted «# type: ignore[code]» in a typing test that asserts a type error is part of the test). Fix the "
        "types around them (annotations, casts at the call site, overloads). A round that deletes the change's own "
        "lines is reverted.\n"
        "6. Line-length errors: wrap the line (parentheses, adjacent string literals, a two-line comment)."
        + (f"\n7. You may re-run the checks yourself before you finish (1–3 min) with the bash tool: «{check_cmd}» — "
           "it prints only the errors that are still new." if check_cmd else ""))
    return "\n\n".join(parts)


# ── ignores ───────────────────────────────────────────────────────────────────────────────────────────────────
def repo_ignore_codes(base_dir: str) -> dict:
    """{"type": codes used in targeted «# type: ignore[code]», "noqa": codes used in «# noqa: CODE»} on the base."""
    out: dict = {"type": set(), "noqa": set()}
    try:
        t = _git(base_dir, "grep", "-h", "-o", "-E", r"type:\s*ignore\[[^]]*\]", "--", "*.py", "*.pyi").stdout or ""
        for m in re.finditer(r"\[([^\]]*)\]", t):
            out["type"].update(c.strip() for c in m.group(1).split(",") if c.strip())
        n = _git(base_dir, "grep", "-h", "-o", "-i", "-E", r"noqa:\s*[A-Z]+[0-9]+(\s*,\s*[A-Z]+[0-9]+)*", "--",
                 "*.py", "*.pyi").stdout or ""
        for m in re.finditer(r"noqa:\s*([A-Z0-9 ,]+)", n, re.I):
            out["noqa"].update(c.strip().upper() for c in m.group(1).split(",") if c.strip())
    except (OSError, subprocess.SubprocessError) as e:
        _log.debug("static_repair.ignore_scan_failed", error=type(e).__name__)
    return out


def _justified(rest: str, prev_line: str) -> bool:
    return bool(re.search(r"#\s*\S{3,}", rest or "")) or bool(re.match(r"^\s*#\s*\S{3,}", prev_line or ""))


def judge_ignore(line: str, policy: dict, prev_line: str = "") -> Optional[dict]:
    """PURE. None = no ignore comment on the line; else {kind, codes, allowed, why}."""
    m = _TYPE_IGNORE.search(line or "")
    kind, known = "type", set(policy.get("type") or ())
    if m:
        codes = [c.strip() for c in (m.group("codes") or "").strip("[]").split(",") if c.strip()]
    else:
        m = _NOQA.search(line or "")
        if not m:
            return None
        kind, known = "noqa", set(policy.get("noqa") or ())
        codes = [c.strip().upper() for c in (m.group("codes") or "").split(",") if c.strip()]
    label = "# type: ignore" if kind == "type" else "# noqa"
    if not codes:
        return {"kind": kind, "codes": [], "allowed": False, "why": f"blanket {label}"}
    unknown = [c for c in codes if c not in known]
    if unknown:
        return {"kind": kind, "codes": codes, "allowed": False,
                "why": f"the repo uses no targeted {label} for " + ", ".join(unknown)}
    if not _justified(m.group("rest"), prev_line):
        return {"kind": kind, "codes": codes, "allowed": False, "why": "no justification comment"}
    return {"kind": kind, "codes": codes, "allowed": True, "why": ""}


def strip_ignore(line: str) -> str:
    """PURE. The line without its ignore comment (and the justification after it)."""
    m = _TYPE_IGNORE.search(line) or _NOQA.search(line)
    return line[:m.start()].rstrip() if m else line


def added_lines(cwd: str, snap_sha: str) -> list:
    """[(path, new line number, text)] of the lines added since the snapshot (tracked files)."""
    out = []
    d = _git(cwd, "diff", "-U0", "--no-color", "--no-ext-diff", snap_sha).stdout or ""
    path, n = "", 0
    for ln in d.splitlines():
        if ln.startswith("+++ "):
            path = ln[6:] if ln.startswith("+++ b/") else ""
        elif ln.startswith("@@"):
            m = re.search(r"\+(\d+)", ln)
            n = int(m.group(1)) if m else 0
        elif ln.startswith("+") and path:
            out.append((path, n, ln[1:]))
            n += 1
    return out


def audit_ignores(cwd: str, snap_sha: str, policy: dict) -> tuple:
    """Remove every ignore a round added that the policy does not allow. → (kept, removed) [{file, line, code, why}]."""
    kept, removed, edits = [], [], {}
    for path, n, text in added_lines(cwd, snap_sha):
        try:
            with open(os.path.join(cwd, path), encoding="utf-8", errors="replace") as f:
                src = f.read().splitlines()
        except OSError as e:
            _log.debug("static_repair.audit_unreadable", error=type(e).__name__)
            continue
        j = judge_ignore(text, policy, src[n - 2] if n >= 2 and len(src) >= n - 1 else "")
        if not j:
            continue
        rec = {"file": path, "line": n, "code": ",".join(j["codes"]) or j["kind"], "why": j["why"]}
        if j["allowed"]:
            kept.append(rec)
        else:
            removed.append(rec)
            edits.setdefault(path, []).append(n)
    for path, nums in edits.items():
        p = os.path.join(cwd, path)
        try:
            with open(p, encoding="utf-8") as f:
                lines = f.read().split("\n")
            for n in nums:
                if 1 <= n <= len(lines):
                    lines[n - 1] = strip_ignore(lines[n - 1])
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
        except OSError as e:
            _log.warning("static_repair.strip_ignore_failed", error=type(e).__name__)
    return kept, removed


# ── undo guard ────────────────────────────────────────────────────────────────────────────────────────────────
def _norm(line: str) -> str:
    return re.sub(r"\s+", "", str(line or ""))


def _diff_lines(cwd: str, *rev: str) -> tuple:
    """([(path, text)] removed, [(path, text)] added) of git diff -U0 <rev...> (tracked files)."""
    removed, added, path = [], [], ""
    d = _git(cwd, "diff", "-U0", "--no-color", "--no-ext-diff", *rev).stdout or ""
    for ln in d.splitlines():
        if ln.startswith("--- ") or ln.startswith("+++ "):
            if ln.startswith("+++ "):
                path = ln[6:] if ln.startswith("+++ b/") else path
            elif ln.startswith("--- a/"):
                path = ln[6:]
            continue
        if ln.startswith("-"):
            removed.append((path, ln[1:]))
        elif ln.startswith("+"):
            added.append((path, ln[1:]))
    return removed, added


def undone_lines(removed: list, added: list, change_added: list, error_lines: set) -> list:
    """PURE. The lines the CHANGE added that a repair round deleted without re-adding them in another shape — the round
    «fixed» the errors by undoing what was asked (pytest #14853 run 4: the 5 mypy errors went away because the round
    removed the requested «if not TYPE_CHECKING:» guard around __call__ and the «# type: ignore[operator]» assertion
    of the direct-call typing check). A line moved / re-indented / wrapped into several lines is not undone (its text
    is still in what the round added), nor is a line an error points at (e.g. an unused import the fix deletes).
    removed / added: [(path, text)] of the round; change_added: [(path, text)] the change added vs the base."""
    from difflib import SequenceMatcher  # noqa: PLC0415
    by_file: dict = {}
    raw: dict = {}
    for p, t in added:
        by_file.setdefault(p, []).append(_norm(t))
        raw.setdefault(p, []).append(t.strip())
    joined = {p: "".join(v).replace('""', "").replace("''", "") for p, v in by_file.items()}
    mine = {(p, _norm(t)) for p, t in change_added if _norm(t)}
    out = []
    for p, t in removed:
        n = _norm(t)
        if not n or n.startswith("#") or (p, n) not in mine or (p, n) in error_lines:
            continue
        if n in joined.get(p, "") or n.replace('""', "") in joined.get(p, ""):
            continue                                   # moved / re-indented / wrapped
        s = t.strip()
        code = s.split("#", 1)[0].strip() or s

        def _sim(a: str, c: str = code) -> float:
            return SequenceMatcher(None, c, a.split("#", 1)[0].strip() or a).ratio()
        best = max(raw.get(p) or [""], key=_sim)
        if _sim(best) >= 0.6:                              # the line was edited, not deleted
            had = bool(_TYPE_IGNORE.search(s) or _NOQA.search(s))
            if had and not (_TYPE_IGNORE.search(best) or _NOQA.search(best)) and re.search(r"test|typing", p, re.I):
                out.append(f"{p}: {s[:160]} (a typing-test assertion was removed)")
            continue
        out.append(f"{p}: {s[:160]}")
    return out


# codes whose normal fix DELETES the cited line (an unused import / variable, a duplicate, a stale ignore)
DELETE_OK = ("F401", "F811", "F841", "unused-ignore", "redundant-cast", "no-redef", "unused-awaitable")


def _error_line_texts(cwd: str, errors: list) -> set:
    out = set()
    for e in errors or []:
        if str(e.get("code") or "") not in DELETE_OK:
            continue
        try:
            with open(os.path.join(cwd, e["file"]), encoding="utf-8", errors="replace") as f:
                src = f.read().splitlines()
            if 1 <= int(e.get("line") or 0) <= len(src):
                out.add((e["file"], _norm(src[int(e["line"]) - 1])))
        except (OSError, KeyError, ValueError) as ex:
            _log.debug("static_repair.error_line_unreadable", error=type(ex).__name__)
    return out


# ── snapshot / revert ─────────────────────────────────────────────────────────────────────────────────────────
def _untracked(cwd: str) -> list:
    return [p for p in (_git(cwd, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines() if p]


def snapshot(cwd: str) -> dict:
    """The working tree before a round (a stash commit of the tracked files + the untracked files' bytes)."""
    sha = (_git(cwd, "-c", "user.name=squad", "-c", "user.email=squad@localhost", "stash", "create").stdout or "").strip()         or (_git(cwd, "rev-parse", "HEAD").stdout or "").strip()
    untracked: dict = {}
    for p in _untracked(cwd)[:200]:
        try:
            with open(os.path.join(cwd, p), "rb") as f:
                untracked[p] = f.read(2_000_000)
        except OSError as e:
            _log.debug("static_repair.snapshot_unreadable", error=type(e).__name__)
            continue
    return {"sha": sha, "untracked": untracked}


def changed_since(cwd: str, snap: dict) -> list:
    names = [n for n in (_git(cwd, "diff", "--name-only", snap["sha"]).stdout or "").splitlines() if n]
    new = [p for p in _untracked(cwd) if p not in snap["untracked"]]
    return sorted(set(names + new))


def restore(cwd: str, snap: dict) -> None:
    """The working tree back to the snapshot (a round that did not help leaves nothing behind)."""
    for p in changed_since(cwd, snap):
        if p in snap["untracked"]:
            with open(os.path.join(cwd, p), "wb") as f:
                f.write(snap["untracked"][p])
            continue
        r = _git(cwd, "checkout", snap["sha"], "--", p)
        if r.returncode != 0:      # not in the snapshot: a file the round created
            try:
                os.remove(os.path.join(cwd, p))
            except OSError as e:
                _log.warning("static_repair.restore_remove_failed", error=type(e).__name__)


# ── the loop ──────────────────────────────────────────────────────────────────────────────────────────────────
def _errors_of(prep: dict, output: str) -> list:
    from agent.ci import static_checks as sc  # noqa: PLC0415
    lines = load_new(prep.get("state_dir") or "") or sc.new_error_lines(output)
    errs = parse_errors(lines)
    return errs or [{"file": "", "line": 0, "col": 0, "code": "", "msg": ln, "tool": "", "raw": ln}
                    for ln in sc.new_error_lines(output)[:40]]


def _count(output: str, errs: list) -> int:
    m = re.search(r"SQUAD_STATIC: (\d+) new error", output or "")
    return int(m.group(1)) if m else len(errs)


async def repair(*, cwd: str, prep: dict, command: str, output: str, run_cmd: Callable,
                 fix: Optional[Callable[..., Awaitable[Any]]] = None, budget_ok: Optional[Callable] = None,
                 on_status: Optional[Callable] = None, original_task: str = "", project_id: str = "",
                 max_rounds: Optional[int] = None, timeout: int = 1200) -> dict:
    """The static-check repair. fix(cwd, task, project_id, model_override=, system=, max_rounds=, cost_stage=) ->
    changed files (default ratchet._inline_fix). → {ok, output, rounds, files_changed, ignores, stopped, iterations,
    model}. Never raises."""
    from agent.ci import static_checks as sc  # noqa: PLC0415
    res: dict = {"ok": False, "output": output, "rounds": [], "files_changed": [], "ignores": [], "stopped": "",
                 "iterations": 0, "model": ""}
    loop = asyncio.get_running_loop()

    async def check() -> tuple:
        r = await loop.run_in_executor(None, lambda: run_cmd(cwd, command, timeout))
        return bool(getattr(r, "passed", False)), getattr(r, "error_output", "") or ""

    async def say(msg: str) -> None:
        if on_status:
            try:
                await on_status(msg)
            except Exception as e:  # noqa: BLE001
                _log.debug("static_repair.status_failed", error=type(e).__name__)

    touched: set = set()
    try:
        errs = _errors_of(prep, output)
        n = _count(output, errs)
        # 1) the repo's own auto-fixers, for lint / format errors
        fixers = [h for c in prep.get("checks") or [] for h in (c.get("fixers") or [])]
        lint_files = sorted({e["file"] for e in errs if e.get("tool") != "mypy" and e.get("file")})
        if fixers and lint_files:
            snap = await asyncio.to_thread(snapshot, cwd)
            await loop.run_in_executor(None, lambda: run_cmd(cwd, sc.autofix_command(prep, lint_files), timeout))
            ok, out = await check()
            n2 = 0 if ok else _count(out, _errors_of(prep, out))
            if not sc.not_run_reason(out) and (ok or n2 < n):
                touched.update(await asyncio.to_thread(changed_since, cwd, snap))
                res["rounds"].append({"round": AUTOFIX, "before": n, "after": n2})
                res["output"], n = out, n2
                errs = [] if ok else _errors_of(prep, out)
                await say(f"🧹 Static checks: the repo's own auto-fixers {res['rounds'][-1]['before']}→{n2}")
                if ok:
                    res.update(ok=True, files_changed=sorted(touched))
                    return res
            else:
                await asyncio.to_thread(restore, cwd, snap)
        # 2) model rounds
        limit = rounds() if max_rounds is None else max(0, int(max_rounds))
        if limit <= 0:
            res["stopped"] = "no repair rounds configured"
            return res
        model, provider, why = await asyncio.to_thread(repair_model)
        res["model"] = model or "the execution stage model"
        _log.info("static_repair.model", model=model or "(execution stage)", why=why)
        if fix is None:
            from agent.ci.ratchet import _inline_fix as fix  # noqa: PLC0415
        policy = await asyncio.to_thread(repo_ignore_codes, prep.get("base_dir") or cwd)
        _rm, change_added = await asyncio.to_thread(_diff_lines, cwd, prep.get("base_sha") or "HEAD")
        changed = list(prep.get("files") or [])
        history: list = []
        prev_keys = key_set(errs)
        for i in range(1, limit + 1):
            if budget_ok is not None:
                try:
                    within = bool(await asyncio.to_thread(budget_ok))
                except Exception as e:  # noqa: BLE001
                    _log.debug("static_repair.budget_check_failed", error=type(e).__name__)
                    within = True
                if not within:
                    res["stopped"] = "the request's cost cap is reached"
                    break
            await say(f"🔧 Static checks round {i}/{limit}: fixing {n} new error(s)…")
            real = [e for e in errs if e.get("file")]
            files = [e["file"] for e in real]
            task = build_prompt(
                errors=errs, windows=await asyncio.to_thread(code_windows, cwd, real),
                diff=await asyncio.to_thread(change_diff, cwd, prep.get("base_sha") or "HEAD", files),
                baseline=await asyncio.to_thread(baseline_in, prep.get("state_dir") or "", files),
                hints=hints_for(errs), round_no=i, of=limit, history=history, changed=changed,
                original_task=original_task, check_cmd=command.replace(" 2>&1", ""))
            snap = await asyncio.to_thread(snapshot, cwd)
            err_lines = await asyncio.to_thread(_error_line_texts, cwd, real)
            try:
                await fix(cwd, task, project_id, model_override=(model, provider) if model else None,
                          system=SYSTEM, max_rounds=25, cost_stage="static_repair")
            except Exception as e:  # noqa: BLE001
                _log.warning("static_repair.fix_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
            kept, removed = await asyncio.to_thread(audit_ignores, cwd, snap["sha"], policy)
            r_rm, r_add = await asyncio.to_thread(_diff_lines, cwd, snap["sha"])
            undone = undone_lines(r_rm, r_add, change_added, err_lines)
            res["iterations"] = i
            if undone:                     # «fixed» by undoing the requested change: revert, tell the next round why
                await asyncio.to_thread(restore, cwd, snap)
                res["rounds"].append({"round": i, "before": n, "after": n, "reverted": True, "undid": len(undone)})
                res.setdefault("undone", []).extend(undone[:10])
                history.append(f"- round {i}: REVERTED — your edit deleted lines the change was asked to add (it "
                               "undid the requested behaviour instead of fixing the types): "
                               + "; ".join(undone[:5]) + ". Keep them and fix the types around them.")
                _log.warning("static_repair.undo_rejected", round=i, lines=len(undone))
                continue
            ok, out = await check()
            if sc.not_run_reason(out):
                await asyncio.to_thread(restore, cwd, snap)
                res["stopped"] = "the checks could not re-run"
                res["rounds"].append({"round": i, "before": n, "after": n, "reverted": True})
                break
            new_errs = [] if ok else _errors_of(prep, out)
            n2 = 0 if ok else _count(out, new_errs)
            rec: dict = {"round": i, "before": n, "after": n2}
            if removed:
                rec["ignores_removed"] = len(removed)
            if ok:
                res["rounds"].append(rec)
                touched.update(await asyncio.to_thread(changed_since, cwd, snap))
                res["ignores"] += kept
                res.update(ok=True, output=out)
                break
            if key_set(new_errs) == prev_keys:
                await asyncio.to_thread(restore, cwd, snap)
                rec["reverted"] = True
                res["rounds"].append(rec)
                res["stopped"] = "no progress (the same errors twice)"
                break
            if n2 >= n:
                await asyncio.to_thread(restore, cwd, snap)
                rec["reverted"] = True
                res["rounds"].append(rec)
                history.append(f"- round {i}: your edits changed the errors {n}→{n2} (not fewer) and were REVERTED; "
                               "the errors below are the same as before — try a different fix."
                               + (f" {len(removed)} ignore comment(s) you added were removed." if removed else ""))
                continue
            touched.update(await asyncio.to_thread(changed_since, cwd, snap))
            res["ignores"] += kept
            res["rounds"].append(rec)
            history.append(f"- round {i}: {n}→{n2} — your edits were kept; the errors below are what is left."
                           + (f" {len(removed)} ignore comment(s) you added were removed." if removed else ""))
            errs, n, prev_keys = new_errs, n2, key_set(new_errs)
            res["output"] = out
        else:
            res["stopped"] = res["stopped"] or f"{limit} round(s) used"
        res["files_changed"] = sorted(touched)
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("static_repair.failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        res["stopped"] = f"internal error ({type(e).__name__})"
        res["files_changed"] = sorted(touched)
        return res
    finally:
        _log.info("static_repair.done", ok=res.get("ok"), rounds=sc.rounds_text(res.get("rounds")),
                  stopped=res.get("stopped"), ignores=len(res.get("ignores") or []))


__all__ = ["repair", "rounds", "pick_model", "repair_model", "parse_errors", "key", "key_set", "hints_for",
           "build_prompt", "code_windows", "change_diff", "judge_ignore", "strip_ignore", "audit_ignores",
           "repo_ignore_codes", "snapshot", "restore", "AUTOFIX"]
