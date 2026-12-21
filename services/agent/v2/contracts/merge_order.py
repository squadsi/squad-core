"""Cross-repo merge order.

When a spec ships PRs to two repos and the CONSUMER PR calls an endpoint the
PRODUCER PR introduces, merging the consumer first ships a client that calls a
route that is not live (2026-10-22 audit D5: superagent#23 merged while
b2bService#44 — the producer of /api/short-courses — was still open).

  * finalize: pairs() finds producer→consumer dependencies (the producer's own
    diff registers the contract route; producer and consumer are different
    projects); the final summary and both PRs get "merge #producer before
    #consumer" (one PR comment each, updated in place by marker);
  * merge time: v2/contracts/merge_guard alerts when the consumer merges while
    its producer PR is still open ("endpoint not live yet"), riding the
    merged_final_state webhook (one post per event, no double posting).
Pure helpers + best-effort I/O; never raises.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.merge_order")

MARKER = __import__("branding").marker("merge-order")   # was <!-- squadcode:merge-order -->


def enabled() -> bool:
    return True


def _lookup(party: dict, mapping: dict) -> dict:
    if not isinstance(party, dict) or not mapping:
        return {}
    tid = party.get("todo_id")
    if tid and tid in mapping:
        return mapping.get(tid) or {}
    try:
        return mapping.get(int(party.get("todo_idx"))) or {}
    except (TypeError, ValueError) as e:
        _log.debug("merge_order.party_idx_unusable", error=str(e)[:80])
        return {}


def _added(diff: dict) -> str:
    return "\n".join(ln[1:] for d in (diff or {}).values() if isinstance(d, str)
                     for ln in d.splitlines() if ln.startswith("+") and not ln.startswith("+++"))


def _introduces(diff: dict, project: dict, method: str, path: str) -> bool:
    """The producer's diff registers the contract route (adapter facts first;
    a static path segment on an added route line as the fallback)."""
    if not diff:
        return False
    try:
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        from .resolve import routes_agree  # noqa: PLC0415
        if any(routes_agree(method, path, (f.method or "").upper(), f.url or "")
               for f in producer_facts_for_diff(diff, project or None)):
            return True
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_order.facts_failed", error=str(e)[:120])
    from .jev_contract import _ROUTE, static_segments  # noqa: PLC0415
    segs = static_segments(path)[:1]
    return bool(segs) and any(segs[0] in ln and _ROUTE.search(ln) for ln in _added(diff).splitlines())


def pairs(contracts: list, todo_diffs: dict, todo_projects: dict) -> list[dict]:
    """[{contract_id, endpoint, producer_pid, consumer_pid}] — the consumer
    project depends on a route the producer project's PR introduces. Pure."""
    out: list[dict] = []
    seen: set = set()
    try:
        for c in contracts or []:
            if not isinstance(c, dict) or not isinstance(c.get("endpoint"), dict):
                continue
            prod = c.get("producer") if isinstance(c.get("producer"), dict) else {}
            ppid = str(prod.get("project_id") or (_lookup(prod, todo_projects) or {}).get("id") or "")
            method = str(c["endpoint"].get("method") or "").upper()
            path = str(c["endpoint"].get("path") or "")
            if not (ppid and method and path):
                continue
            if not _introduces(_lookup(prod, todo_diffs), _lookup(prod, todo_projects), method, path):
                continue
            for cons in c.get("consumers") or []:
                if not isinstance(cons, dict):
                    continue
                cpid = str(cons.get("project_id") or (_lookup(cons, todo_projects) or {}).get("id") or "")
                if not cpid or cpid == ppid or not _lookup(cons, todo_diffs) or (ppid, cpid) in seen:
                    continue
                seen.add((ppid, cpid))
                out.append({"contract_id": str(c.get("id") or ""), "endpoint": f"{method} {path}",
                            "producer_pid": ppid, "consumer_pid": cpid})
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_order.pairs_failed", error=str(e)[:200])
    return out


def pr_label(url: str) -> str:
    m = re.search(r"github\.com/[^/]+/([^/]+)/pull/(\d+)", url or "")
    return f"{m.group(1)}#{m.group(2)}" if m else (url or "")


def resolved(prs: list[dict], pr_by_project: dict) -> list[dict]:
    """Keep the pairs whose two PRs both exist and differ; add their URLs."""
    out = []
    for p in prs or []:
        pu, cu = (pr_by_project or {}).get(p["producer_pid"]), (pr_by_project or {}).get(p["consumer_pid"])
        if pu and cu and pu != cu:
            out.append({**p, "producer_pr": pu, "consumer_pr": cu})
    return out


def summary_block(rows: list[dict], held: Optional[set] = None) -> str:
    """The final-summary lines (technical wording; localized by the outbound layer). held = producer
    PRs whose database change file is missing: never 'merge X first'
    for them — the consumer waits until the producer has its migration."""
    if not rows:
        return ""
    lines = ["*🔀 Merge order*"]
    for r in rows:
        if r["producer_pr"] in (held or set()):
            lines.append(f"• Don't merge {pr_label(r['consumer_pr'])} yet — it calls {r['endpoint']}, which "
                         f"{pr_label(r['producer_pr'])} adds, and {pr_label(r['producer_pr'])} still needs its "
                         f"database change file.")
            continue
        lines.append(f"• Merge {pr_label(r['producer_pr'])} before {pr_label(r['consumer_pr'])} — "
                     f"{pr_label(r['consumer_pr']).split('#')[0]} calls {r['endpoint']}, which "
                     f"{pr_label(r['producer_pr'])} adds. Merged the other way round, that call fails "
                     f"until the server side is live.")
    return "\n".join(lines)


def _msa_on() -> bool:
    try:
        from v2.orchestration import merge_plan as _mp  # noqa: PLC0415 — merge-plan-msa
        return _mp.msa_on()
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_order.msa_flag_failed", error=type(e).__name__)
        return True


def pr_comment_msa(mine: list, held: Optional[set] = None) -> str:
    """the merge-order PR comment of an Arabic request, from fixed Modern Standard Arabic."""
    lines = [MARKER, "### 🔀 Squad: ترتيب الدمج", ""]
    for r in mine:
        a, b = pr_label(r["producer_pr"]), pr_label(r["consumer_pr"])
        if r["producer_pr"] in (held or set()):
            lines.append(f"- **لا تدمج {b} بعد**: يستدعي \x60{r['endpoint']}\x60 الذي يضيفه {a}، وما زال {a} يحتاج إلى "
                         f"ملف تغيير قاعدة البيانات.")
            continue
        lines.append(f"- **ادمج {a} قبل {b}**: يستدعي {b} \x60{r['endpoint']}\x60 الذي يضيفه {a}.")
    lines += ["", "_إذا دُمج طلب الدمج المستدعي أولاً، ينبّه Squad صاحب الطلب: المسار غير متاح بعد._"]
    return "\n".join(lines)


def pr_comment(rows: list[dict], pr_url: str, held: Optional[set] = None, lang: str = "") -> str:
    mine = [r for r in rows if pr_url in (r["producer_pr"], r["consumer_pr"])]
    if not mine:
        return ""
    if str(lang or "").lower().startswith("ar") and _msa_on():
        return pr_comment_msa(mine, held)
    lines = [MARKER, "### 🔀 Squad: merge order", ""]
    for r in mine:
        if r["producer_pr"] in (held or set()):
            lines.append(f"- **Don't merge {pr_label(r['consumer_pr'])} yet**: it calls \x60{r['endpoint']}\x60, "
                         f"which {pr_label(r['producer_pr'])} introduces, and {pr_label(r['producer_pr'])} still "
                         f"needs its database change file.")
            continue
        lines.append(f"- **Merge {pr_label(r['producer_pr'])} before {pr_label(r['consumer_pr'])}**: "
                     f"{pr_label(r['consumer_pr'])} calls `{r['endpoint']}`, which "
                     f"{pr_label(r['producer_pr'])} introduces.")
    lines.append("")
    lines.append("_If the consumer is merged first, Squad alerts the requester: the endpoint is not live yet._")
    return "\n".join(lines)


async def finalize(session: Optional[dict], box: dict, all_ms_results: list, resolve_repo_token,
                   all_projects: Optional[dict] = None) -> str:
    """At the final summary: resolve the pairs to PR URLs, comment on both PRs,
    persist the resolved pairs for the merge-time alert, and return the summary
    block ('' when nothing to say). Never raises."""
    try:
        if not isinstance(box, dict) or not box.get("merge_order"):
            return ""
        pr_by_project: dict = {}
        for r in all_ms_results or []:
            if isinstance(r, dict) and (r.get("pr_url") or "").strip() and r.get("project_id"):
                pr_by_project.setdefault(str(r["project_id"]), r["pr_url"].strip())
        rows = resolved(box["merge_order"], pr_by_project)
        if not rows:
            return ""
        held = _migration_held(session, pr_by_project)
        lang = ""
        try:
            from v2 import closed_note_i18n as _cni  # noqa: PLC0415 — the request's language
            lang = _cni.stored_lang(session) if isinstance(session, dict) else ""
        except Exception as e:  # noqa: BLE001
            _log.debug("merge_order.lang_failed", error=type(e).__name__)
        from . import merge_guard as _mg  # noqa: PLC0415
        await _mg.store_merge_order(session, rows)
        from .drift_explain import post_pr_comment  # noqa: PLC0415
        for url in sorted({u for r in rows for u in (r["producer_pr"], r["consumer_pr"])}):
            pid = next((k for k, v in pr_by_project.items() if v == url), "")
            try:
                if resolve_repo_token is None:
                    break
                repo_full, token = await resolve_repo_token((all_projects or {}).get(pid) or {}, pid)
                await post_pr_comment(repo_full=repo_full, pr_url=url, token=token,
                                      body=pr_comment(rows, url, held, lang), marker=MARKER)
            except Exception as e:  # noqa: BLE001
                _log.warning("merge_order.comment_failed", pr=pr_label(url), error=str(e)[:160])
        _log.info("merge_order.finalize", pairs=[(pr_label(r["producer_pr"]), pr_label(r["consumer_pr"]))
                                                for r in rows])
        return summary_block(rows, held)
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_order.finalize_failed", error=str(e)[:200])
        return ""


def _migration_held(session: Optional[dict], pr_by_project: dict) -> set:
    """PR urls whose request records say the migration is missing / broken. Never raises."""
    try:
        from v2 import migration_integrity as mi  # noqa: PLC0415
        if not mi.enabled():
            return set()
        sid = mi._spec_id_of(session)
        if not sid:
            return set()
        from v2.spec import get_spec  # noqa: PLC0415
        an = (get_spec(sid) or {}).get("analysis") or {}
        return {u for p, u in (pr_by_project or {}).items() if mi.pr_needs_migration(an, p)}
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_order.migration_held_failed", error=type(e).__name__)
        return set()


__all__ = ["MARKER", "enabled", "finalize", "pairs", "pr_comment", "pr_label", "resolved",
           "summary_block"]
