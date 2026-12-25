"""v2/orchestration/gate_checks.py — the strict «ready» gate's checks in the success gate (2026-12-22, MCP python-sdk
#156 + pytest #14853 run 5): which of Squad's own checks failed or could not run on a PR, the per-check lines for the
verdict, and the honest wording when they hold the PR («NOT ready», «ready EXCEPT the missing items», «NOT verified»).
Rows written by agent/ci/preflight._ready_gates carry gates=1; older rows are untouched. PURE.
"""
from __future__ import annotations

from typing import Any, Optional

GATE_TESTS, GATE_STATIC, GATE_IMPORT, GATE_ITEMS = ("repo tests", "static checks", "clean-environment import",
                                                    "requested items")
GATE_STEPS = "plan steps"   # every plan step's «Done when» evidence is in the change (v2/step_evidence.py)
GATE_CHECKS = (GATE_TESTS, GATE_STATIC, GATE_IMPORT, GATE_ITEMS, GATE_STEPS)


def gate_problems(rec: Any) -> tuple:
    """(failed, not_run) check names of one finalize build record. A check that could not run is never a pass."""
    r = rec if isinstance(rec, dict) else {}
    if not r.get("gates"):
        return [], []
    failed, nr = [], []
    t = str(r.get("tests") or "")
    if t == "red" or str(r.get("verdict") or "") == "red_tests":
        failed.append(GATE_TESTS)
    elif t in ("unavailable", "not_run"):
        nr.append(GATE_TESTS)
    for key, name in (("static", GATE_STATIC), ("pkg_import", GATE_IMPORT), ("requirements", GATE_ITEMS),
                      ("steps", GATE_STEPS)):
        v = str(r.get(key) or "")
        if v == "red":
            failed.append(name)
        elif v == "not_run":
            nr.append(name)
    return failed, nr


def record_fields(pf: Any) -> dict:
    """The gate fields of a finalize PreflightResult for the success-gate build record ({} = no gate ran)."""
    if not getattr(pf, "gate_lines", None):
        return {}
    return {"gates": 1, "gate_lines": [str(x)[:600] for x in list(pf.gate_lines)[:6]],
            "tests_summary": str(getattr(pf, "tests_summary", "") or "")[:600],
            "tests_new": [str(x)[:200] for x in list(getattr(pf, "tests_new", []) or [])[:20]],
            "requirements": str(getattr(pf, "requirements", "") or "none")[:12],
            "requirements_missing": [str(x)[:200] for x in list(getattr(pf, "requirements_missing", []) or [])[:12]],
            "pkg_import": str(getattr(pf, "pkg_import", "") or "none")[:12],
            "steps": str(getattr(pf, "steps", "") or "none")[:12],
            "steps_missing": [str(x)[:300] for x in list(getattr(pf, "steps_missing", []) or [])[:12]]}


def row_fields(rec: Any, failed: list, not_run: list) -> dict:
    """The per-PR verdict row fields of the gate ({} for an older row)."""
    r = rec if isinstance(rec, dict) else {}
    if not r.get("gates"):
        return {}
    return {"gate_lines": list(r.get("gate_lines") or [])[:6], "gate_failed": failed, "gate_not_run": not_run,
            "missing_items": list(r.get("requirements_missing") or [])[:12],
            **({"missing_steps": list(r.get("steps_missing") or [])[:12]} if r.get("steps_missing") else {})}


def gate_report(verdict: Optional[dict]) -> str:
    """The per-check lines of every PR (which checks ran, which failed, which could not run)."""
    out: list = []
    for p in (verdict or {}).get("prs") or []:
        if isinstance(p, dict):
            out += [str(x) for x in p.get("gate_lines") or [] if str(x).strip()]
    return "\n".join(dict.fromkeys(out))


def only_items_missing(verdict: Optional[dict]) -> list:
    """The missing requested items when they are the ONLY failed check ([] otherwise) → «ready except: …»."""
    rows = [p for p in (verdict or {}).get("prs") or [] if isinstance(p, dict)]
    if not rows or any(p.get("gate_not_run") for p in rows):
        return []
    if any(list(f.get("checks") or []) != [GATE_ITEMS] for f in (verdict or {}).get("failing") or []):
        return []
    return [m for p in rows for m in p.get("missing_items") or []]


def held_message(verdict: Optional[dict], red: bool, red_status: bool, ar: bool) -> str:
    """The card when Squad's own checks hold the PR ('' = not this case). red = a red status (CI_RED /
    RED_AFTER_POSITIVE); red_status = CI_RED exactly (a first verdict, not a regression)."""
    v = verdict or {}
    report = gate_report(v)
    if not report:
        return ""
    urls = "\n".join(f"• {p.get('url')}" for p in v.get("prs") or [] if isinstance(p, dict) and p.get("url"))
    if red and all(set(f.get("checks") or []) <= set(GATE_CHECKS) for f in v.get("failing") or []):
        miss = only_items_missing(v)
        if miss and red_status:         # built, tests / checks fine — only requested items are missing
            head = ("⚠️ جاهز للمراجعة إلا بنود من الطلب ما انعملت (حاول Squad يكمّلها وما زبط):" if ar else
                    "⚠️ Ready for review EXCEPT these requested items, which are still missing (Squad tried to add "
                    "them and could not):")
            return "\n".join([head, "\n".join(f"  – {m}" for m in miss[:10]), urls, report])
        head = ("⚠️ مش جاهز — فحوصات Squad على التغيير فشلت (بعد ما حاول يصلّحها):" if ar else
                "⚠️ NOT ready — Squad's own checks on this change failed (after its repair attempts):")
        return "\n".join([head, urls, report])
    if not red and any(p.get("gate_not_run") for p in v.get("prs") or [] if isinstance(p, dict)):
        head = ("⚠️ مش متأكدين إنه جاهز — في فحوصات ما قدرت تشتغل (وهيدا مش نجاح):" if ar else
                "⚠️ NOT verified — some of Squad's checks could not run (a check that did not run is not a pass):")
        return "\n".join([head, urls, report])
    return ""


__all__ = ["GATE_TESTS", "GATE_STATIC", "GATE_IMPORT", "GATE_ITEMS", "GATE_STEPS", "GATE_CHECKS", "gate_problems", "record_fields",
           "row_fields",
           "gate_report", "only_items_missing", "held_message"]
