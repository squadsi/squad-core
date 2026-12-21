"""agent/ci/buildfix_errors.py — buildfix-errors-first (sq-pr159-buildfix, Alex 2026-11-25, acmev1#159).

Why Squad's inline build fixer could not fix three simple C# compile errors on acmev1#159
(spec_3a72efa0cac74afe, 10:36–10:45 quiet re-verify, loop run lr_4cb4106e…):

1. The first build (CodeBuild a927928d, MEDIUM) died with a Roslyn *analyzer* System.OutOfMemoryException in
   ACA.Data (the 29k-line model snapshot) — an infra failure. Only Node builds were retried on a bigger box
   (node_oom_tier_up), so the .NET OOM was handed to the model as «the code fails», which burned fix #1 on
   editing the customer's ACA.Data/Data.csproj instead of code.
2. What the fixer saw was the LAST 4000 chars / 300 log events of an 8,000-line log with 4,089 «warning CS…»
   lines. The real «error CS…» lines were mostly outside that window: iteration 1 parsed 0 errors, iteration 2
   parsed 1 of ~9; FunnelUpsellService.cs «testMode» was never in a must-fix list.
3. A hard 3-iteration cap: the fixer WAS converging (OOM → ~9 errors → 2 errors) when the loop stopped.
4. The prompt said «minimum change» with no per-error guidance: a missing member on a data model
   (CS1061 'ACA_FUN_Funnel' has no 'testMode') must be ADDED to the model (Squad's migration gate adds the
   migration afterwards), not deleted; an undefined local (CS0103) must be declared in scope; an ambiguous type
   (CS0104) must be qualified.

Fixes (all , default on; "off" = previous behaviour):
- error_digest: every distinct compiler error of the FULL build log, repo-relative, put first in the error
  block (warnings never crowd errors out of the fixer's view or the must-fix list).
- oom_next_tier / infra_only: a .NET compiler/analyzer out-of-memory is retried once on the next CodeBuild tier
  and never handed to the model as a code error.
- progress: while the distinct error count strictly falls, the loop gets up to EXTRA_ITERATIONS more tries.
- hints: per-error-kind instructions + «never silence the build» rule.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

EXTRA_ITERATIONS = 3
DIGEST_MAX = 40
_OFF = ("0", "off", "false", "no")

# file(line,col): error CODE: message [project]   (MSBuild / tsc --pretty false / Roslyn)
_ERR_RE = re.compile(
    r"^(?:[^\n]*?/codebuild/output/[^/\s]+/src/)?(?P<file>[^\s:()\[\]]+\.[A-Za-z0-9]{1,6})"
    r"\((?P<line>\d+),(?P<col>\d+)\)[ \t]*:[ \t]*error[ \t]+(?P<code>[A-Z]{2,}\d+)[ \t]*:[ \t]*(?P<msg>[^\n]*?)[ \t]*$",
    re.MULTILINE,
)
_PROJ_SUFFIX_RE = re.compile(r"\s*\[[^\]]*\.(?:cs|fs|vb)proj\]\s*$")
_DOTNET_OOM_RE = re.compile(
    r"error\s*:\s*(?:Process terminated\.\s*)?System\.OutOfMemoryException|"
    r"Core\.targets\(\d+,\d+\):\s*error\s*:\s*(?:Out of memory\.|Process terminated\.)|"
    r"exit(?:ed)? (?:with )?(?:code|status) 137|(?:^|\n)\s*Killed\s*(?:$|\n)", re.I)


def on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unreadable → default on
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.buildfix").debug("buildfix.flag_read_failed", error=type(e).__name__)
        return True


def error_lines(log_text: str) -> list:
    """PURE. Distinct (file, line, col, code, message) compiler errors, repo-relative, in log order."""
    out: list = []
    seen: set = set()
    for m in _ERR_RE.finditer(log_text or ""):
        f = m.group("file").replace("\\", "/")
        while f.startswith("./"):
            f = f[2:]
        if f.startswith("/"):  # absolute non-checkout path (SDK targets, /root/.nuget …) — not repo code
            continue
        key = (f, int(m.group("line")), int(m.group("col")), m.group("code"))
        if key in seen:
            continue
        seen.add(key)
        out.append((*key, _PROJ_SUFFIX_RE.sub("", m.group("msg"))))
    return out


def error_digest(log_text: str, *, max_lines: int = DIGEST_MAX) -> str:
    """PURE. The error-first block put ahead of the log tail; '' when the log has no compiler error lines."""
    errs = error_lines(log_text)
    if not errs:
        return ""
    lines = [f"{f}({ln},{col}): error {code}: {msg[:300]}" for f, ln, col, code, msg in errs[:max_lines]]
    more = len(errs) - len(lines)
    head = f"[errors] {len(errs)} distinct compiler error(s) from the full build log (warnings omitted):"
    return "\n".join([head, *lines] + ([f"[errors] … {more} more"] if more > 0 else []))


def dotnet_oom(text: str) -> bool:
    """PURE. A .NET build that died for memory (Roslyn/analyzer OOM, 137, Killed) — infra, not code."""
    return bool(_DOTNET_OOM_RE.search(text or ""))


def infra_only(text: str) -> bool:
    """PURE. Out-of-memory with no compiler error to fix → the model must not be asked to «fix» it."""
    return dotnet_oom(text) and not error_lines(text)


def error_count(text: str) -> int:
    return len({(f, code, msg) for f, _l, _c, code, msg in error_lines(text)})


def progress(prev_text: str, new_text: str) -> bool:
    """PURE. The fixer is converging: still compiler errors, but strictly fewer distinct ones than before
    (an infra-only previous run counts as «more» — the first real error list is progress)."""
    n_new = error_count(new_text)
    if n_new == 0:
        return False
    return infra_only(prev_text) or n_new < error_count(prev_text)


_MEMBER_RE = re.compile(r"'(?P<type>[\w.<>]+)' does not contain a definition for '(?P<member>\w+)'")
_TS_MEMBER_RE = re.compile(r"Property '(?P<member>\w+)' does not exist on type '(?P<type>[^']+)'")
_NAME_RE = re.compile(r"The name '(?P<name>\w+)' does not exist in the current context|Cannot find name '(?P<ts>\w+)'")
_AMBIG_RE = re.compile(r"'(?P<name>\w+)' is an ambiguous reference between '(?P<a>[\w.]+)' and '(?P<b>[\w.]+)'")


def hints(errors: Iterable) -> str:
    """PURE. Per-error-kind instructions for the fixer prompt (always ends with the «never silence» rules)."""
    out: list = []
    seen: set = set()

    def add(s: str) -> None:
        if s not in seen:
            seen.add(s)
            out.append(f"- {s}")

    for e in errors or []:
        code = str(getattr(e, "code", "") or "")
        msg = str(getattr(e, "message", "") or "")
        m = _MEMBER_RE.search(msg) or _TS_MEMBER_RE.search(msg)
        if code in ("CS1061", "CS0117", "TS2339", "TS2551") and m:
            t, mem = m.group("type"), m.group("member")
            add(f"`{t}` has no member `{mem}` but the change uses it: if the task needs it, ADD `{mem}` to the "
                f"`{t}` class itself (search for `class {t.split('.')[-1]}`; match the style of its other members). "
                f"If `{t}` is a database model, Squad adds the database migration after the build is green — do NOT "
                f"delete the feature's use of `{mem}` and do NOT write the migration by hand.")
            continue
        m = _NAME_RE.search(msg)
        if code in ("CS0103", "TS2304") and m:
            n = m.group("name") or m.group("ts")
            add(f"`{n}` is used where it is not declared: read the WHOLE surrounding method (read_file with "
                f"offset) — it is usually declared in another method/branch/block; declare it (with the value the "
                f"logic needs) in the scope where it is used.")
            continue
        m = _AMBIG_RE.search(msg)
        if code == "CS0104" and m:
            add(f"`{m.group('name')}` is ambiguous ({m.group('a')} vs {m.group('b')}): write the full name of the "
                f"one the surrounding code means at each cited line (or add a `using {m.group('name')} = …;` alias "
                f"at the top of that file). Do not remove either `using`.")
    out.insert(0, "### How to fix these errors")
    out.append("- Large files: use read_file with offset/limit around each cited line — never guess the code.")
    out.append("- NEVER edit generated database files (Migrations/*.Designer.cs, *ModelSnapshot.cs) — Squad reverts it.")
    out.append("- NEVER silence the build: do not edit .csproj/package.json/tsconfig/analyzer or warning settings, "
               "do not add #pragma/@ts-ignore, do not delete the new feature code to make errors disappear.")
    return "\n".join(out) + "\n"


# Generated EF files the fixer must never touch: on acmev1#159 (12:06, iteration 1, «Out of memory.» not yet
# recognised) it emptied three 28,900-line migration Designer files to get the compiler under the memory limit, and
# the self-heal commit abdf03a0 pushed that. Also any edit that deletes most of a file (gutting) is reverted.
_GENERATED_RE = re.compile(r"(?:^|/)Migrations/[^/]+\.Designer\.cs$|ModelSnapshot\.cs$", re.I)
GUT_MIN_LINES = 200


def generated(path: str) -> bool:
    return bool(_GENERATED_RE.search(str(path or "").replace("\\", "/")))


def gutting(added: int, deleted: int, before_lines: int) -> bool:
    """PURE. An edit that removes most of an existing file."""
    return deleted >= GUT_MIN_LINES and deleted > added * 4 and before_lines > 0 and deleted >= before_lines // 2


def protect(cwd: str, fixed: list, *, run=None) -> list:
    """Revert the fixer's edits to generated migration files and gutting edits (git checkout); the rest stays.
    Never raises (on any git trouble the list is returned unchanged)."""
    if not fixed or not on():
        return fixed
    try:
        if run is None:
            from workspace.safe_subprocess import safe_run as run  # noqa: PLC0415
        st = run(["git", "diff", "--numstat", "--", *fixed], cwd=cwd, deadline_seconds=60)
        bad: list = []
        for ln in (getattr(st, "stdout", "") or "").splitlines():
            parts = ln.split("\t")
            if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            add, dele, path = int(parts[0]), int(parts[1]), parts[2]
            if generated(path):
                bad.append(path)
            elif dele >= GUT_MIN_LINES:
                old = run(["git", "show", f"HEAD:{path}"], cwd=cwd, deadline_seconds=60)
                if gutting(add, dele, len((getattr(old, "stdout", "") or "").splitlines())):
                    bad.append(path)
        if not bad:
            return fixed
        run(["git", "checkout", "--", *bad], cwd=cwd, deadline_seconds=60)
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.buildfix").warning("buildfix.reverted_protected", files=bad[:6])
        return [f for f in fixed if f not in bad]
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.buildfix").warning("buildfix.protect_failed", error=type(e).__name__)
        return fixed


class Rounds:
    """The preflight self-heal loop's buildfix-errors-first state (flag read once per loop)."""

    def __init__(self, max_iterations: int):
        self.on = on()
        self.base = self.limit = int(max_iterations)
        self.err_chars = 6000 if self.on else 3000

    def infra(self, text: str) -> bool:
        """Out of memory with no compiler error: stop — never ask the model to «fix» infra."""
        return self.on and infra_only(text)

    def hints(self, errors: Iterable) -> str:
        return ("\n" + hints(errors)) if self.on else ""

    def protect(self, cwd: str, fixed: list) -> list:
        return protect(cwd, fixed) if self.on else fixed

    def converging(self, prev_text: str, new_text: str) -> bool:
        return self.on and progress(prev_text, new_text)

    def extend(self, iteration: int, prev_text: str, new_text: str) -> None:
        """A converging fixer at its last round gets one more (bounded by EXTRA_ITERATIONS)."""
        if iteration == self.limit and self.limit < self.base + EXTRA_ITERATIONS and                 self.converging(prev_text, new_text):
            self.limit += 1
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.buildfix").info("buildfix.converging_more", iteration=iteration,
                                                  before=error_count(prev_text), after=error_count(new_text),
                                                  limit=self.limit)


def oom_next_tier(stack_name: str, compute_type: Optional[str], text: str) -> Optional[str]:
    """PURE (flag read). The next CodeBuild tier for a .NET build that died for memory; None otherwise."""
    if not str(stack_name or "").startswith("dotnet") or not dotnet_oom(text) or not on():
        return None
    from integrations import codebuild  # noqa: PLC0415
    from integrations.build_runner import _NEXT_TIER  # noqa: PLC0415
    return _NEXT_TIER.get(compute_type or codebuild.default_compute_type())
