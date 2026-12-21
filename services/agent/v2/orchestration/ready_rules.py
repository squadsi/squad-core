"""v2/orchestration/ready_rules.py — a Squad PR that is BUILT and whose checks are GREEN is ready; what only adds
information never keeps it a draft (sq-why-draft, owner 2026-11-24 «مشكلتي إنو لسا بيطلع draft»).

Measured on live, every Squad PR opened 2026-11-22 → 2026-11-24 14:45 UTC (38 PRs, 25 requests, both tenants): 7 left
draft by themselves, 30 were merged by the owner while still a draft. Among the holds the owner saw at merge time:
«the user-journey check is still running» on 14 PRs (the ONLY hold on v1API#466 / superagent#59), «the fix was never
proven by a reproduction» on 5 (v1API#464 / #468 / superagent#60 — build + CI green), and «tests could not run in
Squad's sandbox» on 4 (Studyportal#261 / #262, newpanel#80, acmeapp#149 — Squad's build GREEN). None of those
says the code is broken; each kept a built, green PR a draft.

Here (default on; env > feature_flags row (per tenant) > on; "off" = the previous hold):
  * «journey still running» and «fix not proven by a reproduction» are INFORMATION when the PR's
    own build is green and its repo's CI is green (or the repo has no CI): they leave the draft hold and become ONE
    comment on the PR (info_comment). A failed journey, a red build / CI, a missing migration and every other hard
    blocker still hold, exactly as before.
  * Squad's sandbox build passed but the project's tests could not run there
    ('tests_unavailable', repo without CI): the build is the evidence (green); the PR says the tests could not run.
PURE except info_comment (GitHub). Never raises.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.ready_rules")
_OFF = ("0", "off", "false", "no")
INFO_KINDS = ("journey_running", "fix_unproven", "repro_unproven")
MARK = "<!-- sq:hold-info:{kind} -->"


def _flag(name: str, tenant_id: str = "") -> bool:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        v = env_or_flag(name, "on", tenant_id=tenant_id or None)
    except Exception as e:  # noqa: BLE001 — flag store down → env / default on
        _log.debug("ready_rules.flag_read_failed", flag=name, error=type(e).__name__)
        v = os.getenv(name, "on") or "on"
    return str(v or "on").strip().lower() not in _OFF


def sandbox_green(sandbox: Any, ci_state: Any) -> bool:
    """PURE (+flag). Squad's sandbox verdict is build evidence for a repo without CI ('green', or 'tests_unavailable'
    = the build passed, only the tests could not run)."""
    s = str(sandbox or "").lower()
    if s == "green":
        return True
    return s == "tests_unavailable" and str(ci_state or "") == "none"


def built_green(row: Optional[dict], build: str = "", journey_proof: bool = False) -> bool:
    """PURE (+flag). This PR is built and its checks are green: its gate row says green and its CI is green or absent
    (never pending / red); before the gate ran, Squad's own green build. A journey that built this repo from the PR
    head and passed counts too."""
    r = row if isinstance(row, dict) else {}
    if journey_proof:
        return True
    if r:
        return str(r.get("verdict") or "") == "green" and str(r.get("ci") or "none") in ("green", "none")
    return sandbox_green(build, "none")


def split(rows: list, *, row: Optional[dict], build: str = "", journey_proof: bool = False,
          tenant_id: str = "") -> tuple:
    """PURE (+flag). (holds, infos): the info-only kinds leave the hold when the PR is built and green."""
    rows = [r for r in rows or [] if isinstance(r, dict)]
    if not rows:
        return rows, []
    infos = [r for r in rows if str(r.get("kind") or "") in INFO_KINDS]
    holds = [r for r in rows if str(r.get("kind") or "") not in INFO_KINDS]
    if not infos or not built_green(row, build, journey_proof):
        return rows, []
    return holds, infos


def gate_blockers(blk: list, per_pr: list, tenant_id: str = "") -> tuple:
    """PURE (+flag). success_gate.evaluate: a 'repro_unproven' blocker is information when EVERY PR is green (its
    build / CI) — (blockers that still hold, info rows)."""
    blk = list(blk or [])
    if not blk or not per_pr:
        return blk, []
    if not all(isinstance(p, dict) and p.get("verdict") == "green" and str(p.get("ci") or "none") in ("green", "none")
               for p in per_pr):
        return blk, []
    infos = [b for b in blk if str((b or {}).get("kind") or "") in INFO_KINDS]
    return [b for b in blk if b not in infos], infos


_TEXT = {
    "journey_running": (
        "ℹ️ Squad's user-journey check on a local copy of the product is still running. The build and the checks are "
        "green, so this pull request is ready; the journey result is added here when it ends.",
        "ℹ️ ما زال فحص مسارات المستخدم على نسخة محلية من المنتج جاريًا. البناء والفحوص ناجحة، لذا طلب الدمج هذا جاهز؛ "
        "تُضاف نتيجة المسارات هنا عند انتهائه."),
    "fix_unproven": (
        "ℹ️ Squad could not reproduce the reported problem in a test, so no test proves the fix yet. The build and the "
        "checks are green.",
        "ℹ️ لم يتمكّن Squad من إعادة إنتاج المشكلة المُبلَّغ عنها في اختبار، فلا يوجد اختبار يثبت الإصلاح بعد. البناء "
        "والفحوص ناجحة."),
    "tests_unavailable": (
        "ℹ️ The change builds in Squad's sandbox; the project's own tests could not run there.",
        "ℹ️ يُبنى التعديل في بيئة Squad بنجاح؛ تعذّر تشغيل اختبارات المشروع نفسها هناك."),
}
_TEXT["repro_unproven"] = _TEXT["fix_unproven"]


def info_text(kind: str, lang: str = "en") -> str:
    """PURE. The fixed PR-comment line for an info kind (Arabic PR text is MSA), '' when unknown."""
    t = _TEXT.get(str(kind or ""))
    if not t:
        return ""
    return t[1] if str(lang or "").lower().startswith("ar") else t[0]


def info_comment(pr_url: str, kinds: list, *, lang: str = "en", http: Any = None, hdr: Optional[dict] = None,
                 texts: Optional[dict] = None) -> int:
    """Post each info kind ONCE as a PR comment (hidden marker = idempotent; texts adds / overrides kind → text).
    → comments posted. Never raises."""
    posted = 0
    try:
        import re  # noqa: PLC0415
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str(pr_url or ""))
        texts = dict(texts or {})
        want = [k for k in dict.fromkeys(str(k or "") for k in kinds or []) if texts.get(k) or info_text(k, lang)]
        if not m or not want:
            return 0
        if http is None:
            import httpx as http  # noqa: PLC0415
        if hdr is None:
            from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
            hdr = _prg._gh(m.group(1))
        if not hdr:
            return 0
        pr = http.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", headers=hdr, timeout=20).json()
        if not isinstance(pr, dict) or pr.get("merged") or pr.get("state") == "closed":
            return 0
        url = f"https://api.github.com/repos/{m.group(1)}/issues/{m.group(2)}/comments"
        got = http.get(url + "?per_page=100", headers=hdr, timeout=20).json()
        have = "\n".join(str((c or {}).get("body") or "") for c in (got if isinstance(got, list) else [])
                         if isinstance(c, dict))
        for k in want:
            mark = MARK.format(kind="fix_unproven" if k == "repro_unproven" else k)
            if mark in have:
                continue
            http.post(url, headers=hdr, json={"body": f"{mark}\n{texts.get(k) or info_text(k, lang)}"}, timeout=20)
            have += mark
            posted += 1
    except Exception as e:  # noqa: BLE001
        _log.warning("ready_rules.info_comment_failed", error=type(e).__name__)
    return posted


__all__ = ["INFO_KINDS", "built_green", "gate_blockers", "info_comment",
           "info_text", "sandbox_green", "split"]
