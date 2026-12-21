"""v2/hunter/benchmark.py — M0 recall/FP measurement for the bug-hunter.

Runs the scan (Squad's own LLM) against REAL bugfix commits and scores it against
ground truth, so the M0 gate ("is recall/FP good enough to enable /hunter?") is
answered with numbers, not vibes. Method = the validated spike, automated:

  ground truth = the function(s) the fix actually changed (AST enclosing-symbol
                 of each changed parent-side line — precise, not the whole file);
  recall       = did the SCAN localize one of those symbols;
  FP surface   = scanned symbols that are NOT ground truth AND survive triage
                 (a proxy for how much slop reaches the expensive prove stage).

Ground-truth extraction is pure + deterministic (no model); the scan/triage are
injected (Squad's `_llm_json` in prod). Everything is best-effort; a bad commit
is skipped, never fatal.
"""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from observability.logging import get_logger
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = get_logger("squadcode.hunter.benchmark")


def _git(repo: str, *args, timeout: int = 60) -> str:
    try:
        r = _scrubbed_run(["git", *args], cwd=repo, capture_output=True,
                           text=True, timeout=timeout)
        return r.stdout
    except Exception as e:  # noqa: BLE001
        _log.warning("hunter_bench_git_failed", args=str(args)[:80], error=str(e)[:120])
        return ""


def _changed_parent_lines(file_chunk: str) -> set:
    """Parent-side line numbers a file's hunks touched (from `@@ -a,b +c,d @@`)."""
    lines: set = set()
    for m in re.finditer(r"^@@ -(\d+)(?:,(\d+))? ", file_chunk, re.M):
        a, b = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(a, a + max(b, 1)))
    return lines


def ground_truth_symbols(repo: str, sha: str, path_prefix: str = "src") -> set:
    """PRECISE: the function(s) CONTAINING the fix's changed lines, via the parent
    file's AST (innermost enclosing def per changed line)."""
    show = _git(repo, "show", sha, "--", path_prefix)
    truth: set = set()
    for chunk in re.split(r"^diff --git ", show, flags=re.M)[1:]:
        mpath = re.search(r"a/(\S+\.py)", chunk)
        if not mpath:
            continue
        changed = _changed_parent_lines(chunk)
        if not changed:
            continue
        src = _git(repo, "show", f"{sha}^:{mpath.group(1)}")
        try:
            tree = ast.parse(src)
        except Exception as _e:  # noqa: BLE001
            _log.debug("hunter_bench_parse_skip", path=mpath.group(1), error=str(_e)[:80])
            continue
        funcs = [(n.name, n.lineno, getattr(n, "end_lineno", n.lineno))
                 for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for ln in changed:
            enc = [(nm, s, e) for nm, s, e in funcs if s <= ln <= e]
            if enc:
                truth.add(min(enc, key=lambda t: t[2] - t[1])[0])
    return truth


def scan_recall(candidates: set, truth: set) -> bool:
    """Hit when any scanned symbol matches a ground-truth symbol (exact/suffix)."""
    return any(c == t or c.endswith(t) or t.endswith(c)
               for c in candidates for t in truth)


def focused_source(repo: str, sha: str, symbols: set, path_prefix: str = "src") -> str:
    """The source of the given functions in the BUGGY parent — for the
    detection-ceiling test (measures: given perfect localization, can the scan
    spot the bug?). Diagnostic only: it uses the ground-truth symbols."""
    show = _git(repo, "show", sha, "--", path_prefix)
    out = []
    for chunk in re.split(r"^diff --git ", show, flags=re.M)[1:]:
        mpath = re.search(r"a/(\S+\.py)", chunk)
        if not mpath:
            continue
        src = _git(repo, "show", f"{sha}^:{mpath.group(1)}")
        try:
            tree = ast.parse(src)
        except Exception as _e:  # noqa: BLE001
            _log.debug("hunter_focused_parse_skip", path=mpath.group(1), error=str(_e)[:80])
            continue
        lines = src.splitlines()
        for n in ast.walk(tree):
            if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name in symbols):
                s, e = n.lineno, getattr(n, "end_lineno", n.lineno)
                out.append(f"# {mpath.group(1)} :: {n.name}\n"
                           + "\n".join(lines[s - 1:e]))
    return "\n\n".join(out)


def pr_changed_functions(repo: str, base_sha: str, head_sha: str) -> str:
    """The HEAD source of every function a PR (base..head) changed — the
    high-recall scan input for `/hunter pr` (diff-oriented). Maps each changed
    HEAD line to its enclosing def in the head file. Never raises → ''."""
    try:
        diff = _git(repo, "diff", f"{base_sha}..{head_sha}", "--", "*.py")
        blocks = []
        for chunk in re.split(r"^diff --git ", diff, flags=re.M)[1:]:
            mpath = re.search(r"b/(\S+\.py)", chunk)
            if not mpath:
                continue
            head_lines = set()
            for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? ", chunk, re.M):
                a, b = int(m.group(1)), int(m.group(2) or 1)
                head_lines.update(range(a, a + max(b, 1)))
            src = _git(repo, "show", f"{head_sha}:{mpath.group(1)}")
            try:
                tree = ast.parse(src)
            except Exception as _e:  # noqa: BLE001
                _log.debug("pr_parse_skip", path=mpath.group(1), error=str(_e)[:80])
                continue
            lines = src.splitlines()
            seen = set()
            for n in ast.walk(tree):
                if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                s, e = n.lineno, getattr(n, "end_lineno", n.lineno)
                if any(s <= ln <= e for ln in head_lines) and n.name not in seen:
                    seen.add(n.name)
                    blocks.append(f"# {mpath.group(1)} :: {n.name}\n"
                                  + "\n".join(lines[s - 1:e]))
        return "\n\n".join(blocks)
    except Exception as _e:  # noqa: BLE001
        _log.warning("pr_changed_functions_failed", error=str(_e)[:120])
        return ""


@dataclass
class BenchResult:
    n: int = 0
    recall_hits: int = 0
    fp_symbols: int = 0        # scanned-but-not-truth (survived triage)
    skipped: int = 0
    cases: list = field(default_factory=list)

    @property
    def recall(self) -> float:
        return self.recall_hits / self.n if self.n else 0.0


# scan(repo_path, sha) -> list[str] scanned symbols on the buggy parent
ScanCase = Callable[[str, str], Awaitable[list]]


async def run_benchmark(repo: str, shas: list, scan_case: ScanCase,
                        path_prefix: str = "src") -> BenchResult:
    """Score `scan_case` over real bugfix `shas`. Never raises."""
    res = BenchResult()
    for sha in shas:
        gt = ground_truth_symbols(repo, sha, path_prefix)
        if not gt:
            res.skipped += 1
            continue
        try:
            scanned = set(await scan_case(repo, sha))
        except Exception as e:  # noqa: BLE001
            _log.warning("hunter_bench_scan_failed", sha=sha[:10], error=str(e)[:120])
            res.skipped += 1
            continue
        hit = scan_recall(scanned, gt)
        fp = len({s for s in scanned if not scan_recall({s}, gt)})
        res.n += 1
        res.recall_hits += int(hit)
        res.fp_symbols += fp
        res.cases.append({"sha": sha, "truth": sorted(gt),
                          "scanned": sorted(scanned), "hit": hit, "fp": fp})
    _log.info("hunter_benchmark", n=res.n, recall=round(res.recall, 3),
              fp_symbols=res.fp_symbols, skipped=res.skipped)
    return res


# A curated seed of real, single-function bugfix commits in pallets/click — each
# validated to have precise ground truth (used by the spike). The admin trigger
# clones click and runs the scan over these.
CLICK_SEED_COMMITS = [
    "07c909f", "762c97e", "82f377c", "7d05a59",
    "0551bf5", "a09c1c6", "b7e5fd4", "32ae2ac",
]

__all__ = ["ground_truth_symbols", "scan_recall", "focused_source",
           "pr_changed_functions", "run_benchmark", "BenchResult",
           "CLICK_SEED_COMMITS"]
