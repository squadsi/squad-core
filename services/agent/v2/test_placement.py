"""v2/test_placement.py — a generated proof test only counts when it really RAN (sq-repro-gate, owner 2026-11-24).

SQ-ca415d2a (Example v1API#468, SCORM percent in the trainee's paths) stayed a draft with «لم يثبت الإصلاح: لم تُظهر
إعادة الإنتاج الخلل». The bug was real (the pre-fix code returned a literal percent = 0 for every SCORM course) and the
fix right, but the reproduce gate wrote its test to MAS.Tests/NewAPIServiceScormProgressTests.cs — a folder that belongs
to NO .csproj (the only test project is MAS.APII/MAS.APII.Tests). dotnet test never compiled the file, ran the repo's
other tests, exited 0 on both revisions → «green→green: repro never reproduced the bug». The retry and the
discriminating retry wrote to the same nowhere, so all three attempts were the same non-run.

This module (filesystem reads only) makes the harness honest:
  * plan(repo, framework)     — the repo's test projects (dotnet: .csproj with a test SDK / xunit / nunit / MSTest
                                reference) and their package references (prompt hint).
  * place(plan, rel)          — a test file outside every test project moves INTO the best test project dir.
  * focused_command(...)      — run ONLY that test (dotnet: the test project + --filter on the class) and print
                                SQUAD-TEST-NOT-RUN + exit 97 when no test was executed.
  * not_run(err, framework)   — a side that did not execute the test (marker, or a compile error) is NO SIGNAL (None),
                                never «passed» and never «bug present».
  * prompt_note(plan)         — where the test must live and which test packages exist.
(default on; "off" = previous behaviour). Never raises.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.test_placement")

_OFF = ("0", "off", "false", "no")
NOT_RUN = "SQUAD-TEST-NOT-RUN"
_SKIP_DIRS = {".git", "bin", "obj", "node_modules", ".vs", "packages", "dist"}
_TEST_PKG = re.compile(r"Microsoft\.NET\.Test\.Sdk|\bxunit\b|\bNUnit\b|MSTest\.Test", re.I)
_PKG_REF = re.compile(r'<PackageReference\s+Include="([^"]+)"', re.I)
_PROJ_REF = re.compile(r'<ProjectReference\s+Include="([^"]+)"', re.I)
_CLASS = re.compile(r"\b(?:public\s+|internal\s+|sealed\s+|static\s+)*class\s+([A-Za-z_]\w*)")
_NS = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)
_CS_ERR = re.compile(r"\berror CS\d{4}\b")


def _norm(p: str) -> str:
    p = (p or "").replace("\\", "/").strip()
    while p.startswith("./") or p.startswith("/"):
        p = p[1:] if p.startswith("/") else p[2:]
    return p


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    except OSError as e:
        _log.debug("test_placement.read_failed", error=type(e).__name__)
        return ""


def plan(repo: str, framework: str, changed: Optional[list] = None) -> dict:
    """{framework, tests: [{csproj, dir, packages, refs}], changed}. Only dotnet is planned (the stack where the
    file's folder decides whether it compiles at all); other frameworks → tests [] (no change). Never raises."""
    out: dict = {"framework": (framework or "").lower(), "tests": [], "changed": [_norm(c) for c in changed or []]}
    if out["framework"] != "dotnet" or not repo or not os.path.isdir(repo):
        return out
    try:
        n = 0
        for root, dirs, files in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for f in sorted(files):
                if not f.endswith(".csproj"):
                    continue
                n += 1
                text = _read(os.path.join(root, f))
                if not _TEST_PKG.search(text):
                    continue
                rel = _norm(os.path.relpath(os.path.join(root, f), repo))
                out["tests"].append({"csproj": rel, "dir": rel.rsplit("/", 1)[0] if "/" in rel else "",
                                     "packages": _PKG_REF.findall(text)[:30],
                                     "refs": [_norm(x).rsplit("/", 1)[-1] for x in _PROJ_REF.findall(text)][:20]})
            if n > 400:
                break
    except Exception as e:  # noqa: BLE001
        _log.debug("test_placement.plan_failed", error=type(e).__name__)
    return out


def _best(p: dict) -> Optional[dict]:
    tests = (p or {}).get("tests") or []
    if not tests:
        return None
    changed_projects = {c.split("/", 1)[0].lower() for c in (p.get("changed") or []) if "/" in c}

    def score(t: dict) -> tuple:
        refs = " ".join(t.get("refs") or []).lower()
        hit = sum(1 for c in changed_projects if c and c in refs)
        return (hit, -len(t.get("dir") or ""))
    return sorted(tests, key=score, reverse=True)[0]


def target_for(p: dict, rel: str) -> Optional[dict]:
    """The test project that compiles rel (rel under its dir), else None."""
    r = _norm(rel)
    for t in (p or {}).get("tests") or []:
        d = t.get("dir") or ""
        if not d or r.startswith(d + "/"):
            return t
    return None


def place(p: dict, rel: str) -> tuple:
    """(rel', test project or None). A dotnet test outside every test project moves into the best one (same file
    name), so it is compiled and run. No test project → (rel, None): the harness cannot run it (no signal)."""
    rel = _norm(rel)
    if (p or {}).get("framework") != "dotnet":
        return rel, None
    t = target_for(p, rel)
    if t:
        return rel, t
    b = _best(p)
    if not b:
        return rel, None
    new = (b["dir"] + "/" if b.get("dir") else "") + rel.rsplit("/", 1)[-1]
    _log.info("test_placement.moved", src=rel[:120], dst=new[:120])
    return new, b


def test_class(content: str) -> str:
    """Namespace-qualified first class name of a C# test file ('' when none)."""
    m = _CLASS.search(content or "")
    if not m:
        return ""
    ns = _NS.search(content or "")
    return (ns.group(1) + "." if ns else "") + m.group(1)


def focused_command(p: dict, test_command: str, target: Optional[dict], content: str) -> str:
    """dotnet: run only the generated test class in its test project and fail with SQUAD-TEST-NOT-RUN (exit 97) when
    the run executed no test. Other stacks / no target → the original command."""
    if (p or {}).get("framework") != "dotnet" or not target:
        return test_command
    cls = test_class(content)
    filt = f' --filter "FullyQualifiedName~{cls}"' if cls else ""
    cmd = f"dotnet test {target['csproj']} -v q{filt}"
    # /bin/sh: keep the real exit code; a run that executed nothing is not a pass
    return (f"o=$({cmd} 2>&1); r=$?; printf '%s\\n' \"$o\" | tail -n 80; "
            f"if printf '%s' \"$o\" | grep -Eq 'Total( tests)?: *[1-9]'; then exit $r; fi; "
            f"echo {NOT_RUN} 1>&2; exit 97")


def not_run(err: str, framework: str = "") -> bool:
    """True = this side never executed the test: the harness marker, or (dotnet) the test file did not compile."""
    e = str(err or "")
    if NOT_RUN in e:
        return True
    return (framework or "").lower() == "dotnet" and bool(_CS_ERR.search(e))


def prompt_note(p: dict) -> str:
    """Where the test must live + which test packages exist (dotnet). '' when nothing to say."""
    if (p or {}).get("framework") != "dotnet":
        return ""
    tests = p.get("tests") or []
    if not tests:
        return ("TEST PLACEMENT: this repository has NO test project; a .cs file outside a test .csproj is never "
                "compiled. Return the test anyway; Squad reports that it could not run it.")
    b = _best(p) or tests[0]
    pk = ", ".join((b.get("packages") or [])[:15]) or "(none listed)"
    return ("TEST PLACEMENT (mandatory): put the test file INSIDE the test project folder `" + (b.get("dir") or ".")
            + "/` (project `" + b["csproj"] + "`) — a .cs file outside a test .csproj is never compiled or run. "
            "Use ONLY packages that project already references: " + pk + ". Give the test class a unique name.")


__all__ = ["NOT_RUN", "plan", "place", "target_for", "test_class", "focused_command", "not_run",
           "prompt_note"]
