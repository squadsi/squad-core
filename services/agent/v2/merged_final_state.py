"""v2/merged_final_state.py — the request's FINAL status once its PR(s) merge.

Owner decision (2026-10-21): Squad's responsibility ends at merge.
Technical teams only merge what they intend to go live, so a merged PR IS the
end of the request. No deploy detection, no live probes, no ratings, no extra
GitHub permissions — only the GitHub App `pull_request` webhook we already get.

On `pull_request` action=closed (api/github_app.py webhook):
  * PR → v2 session via the PR records we already write: milestones.pr_url
    (incl. bundled-sibling attribution), v2_sessions.pr_url, and as a
    fallback milestones.pr_branch for squadcode/* branches.
  * merged=true and EVERY PR the session delivered is now merged →
      - technical reader (any role except tech_support, v2/audience):
        reaction 🟣 on the customer's original message (swapped from ✅) +
        one threaded line "🟣 Merged — PR #N (by @x)" (all PRs if several).
      - tech_support: reaction ✅ + one threaded line "✅ Done and live" in
        the session language (ar: "✅ خلص وصار شغّال").
      Session closed as terminal (state completed, data.merge_final.final =
      "merged"); an executing spec of the session → completed.
    Not all merged yet → recorded silently (no progress spam).
  * merged=false (closed without merge) → reaction ⚠️; technical readers get
    one line "⚠️ PR #N انسكّر بلا merge"; tech_support gets no text. Never
    claims done.
  * Idempotent: each (PR id, action, merged) is recorded in
    v2_sessions.data.merge_final.seen under SELECT … FOR UPDATE before
    anything is posted — webhook replays / redeliveries never post twice.

Contract guard (v2/contracts/merge_guard, contract-merge-alert /
contract-merge-order): a merged PR whose latest contract verdict is RED, or
a consumer PR merged before its producer PR, gets ONE alert in the same thread
— folded into the final-state line when the merge also completes the request
(never two posts); a merged GitHub revert PR leaves a receipt.

(default on).
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger

_log = get_logger("squadcode.merged_final_state")


DONE_LIVE = {
    "en": "✅ Done and live",
    "ar": "✅ خلص وصار شغّال",
    "tr": "✅ Tamamlandı ve yayında",
    "es": "✅ Listo y en producción",
    "fr": "✅ Terminé et en ligne",
    "de": "✅ Erledigt und live",
    "pt": "✅ Concluído e no ar",
}
CLOSED_UNMERGED = {
    "en": "⚠️ PR {pr} was closed without merge",
    "ar": "⚠️ PR {pr} انسكّر بلا merge",
}


def enabled() -> bool:
    return True


def dedupe_on(tenant_id: str = "") -> bool:
    """owner-msg-dedupe (default on; owner 2026-11-25 04:01 / 04:04: «✅ اندمج acmeapp#153» twice — once
    with the warning, once without — and «✅ اندمج acmev1#156» twice: a same-PR follow-up and its parent request
    are two sessions in ONE thread, each posted its own line). ONE line per merged PR per thread, the warning folded
    in; "off" = one line per session as before."""
    return True


def thread_key(session: Optional[dict]) -> str:
    """PURE. Where the session's lines land: channel + chat + thread root (the session id when it has no anchor)."""
    from v2 import request_anchor as _ra  # noqa: PLC0415
    s = session or {}
    a = _ra.anchor_of(s) or {}
    root = str(a.get("root") or s.get("thread_ts") or "")
    if not root:
        return f"session:{s.get('id') or ''}"
    return f"{(s.get('channel') or a.get('channel') or '').lower()}:{s.get('chat_id') or a.get('chat_id') or ''}:{root}"


# ── pure helpers ─────────────────────────────────────────────────────────

def norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _data(row: Optional[dict]) -> dict:
    d = (row or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("merged_final.bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def event_key(pr: dict, action: str) -> str:
    pid = pr.get("id") or pr.get("node_id") or norm_url(pr.get("html_url") or "")
    return f"{pid}:{action}:{'merged' if pr.get('merged') else 'unmerged'}"


def pr_label(rec: dict, multi_repo: bool) -> str:
    n = rec.get("number")
    if multi_repo and rec.get("repo"):
        return f"{rec['repo'].split('/')[-1]}#{n}"
    return f"PR #{n}"


def merged_line(records: list[dict], lang: str = "en") -> str:
    """'🟣 Merged — PR #27 (by @alice)' / '🟣 Merged — PR #27, PR #28 (by @a, @b)'.
    lang='ar': '🟣 انعمل merge — PR #27 (من @alice)'."""
    recs = sorted(records, key=lambda r: (r.get("repo") or "", int(r.get("number") or 0)))
    multi_repo = len({r.get("repo") for r in recs}) > 1
    labels = ", ".join(pr_label(r, multi_repo) for r in recs)
    by = []
    for r in recs:
        b = (r.get("merged_by") or "").strip()
        if b and f"@{b}" not in by:
            by.append(f"@{b}")
    if (lang or "en")[:2].lower() == "ar":
        return f"🟣 انعمل merge — {labels}" + (f" (من {', '.join(by)})" if by else "")
    return f"🟣 Merged — {labels}" + (f" (by {', '.join(by)})" if by else "")


def done_live_line(lang: str) -> str:
    return DONE_LIVE.get((lang or "en")[:2].lower(), DONE_LIVE["en"])


def closed_line(lang: str, number) -> str:
    tpl = CLOSED_UNMERGED.get((lang or "en")[:2].lower(), CLOSED_UNMERGED["en"])
    return tpl.format(pr=f"#{number}")


def decide(merge_final: dict, session_prs: list[str], key: str, url: str,
           rec: dict) -> tuple[str, dict]:
    """Pure transition. Returns (decision, new merge_final).
    decision ∈ duplicate | wait | final_merged | closed_unmerged | noop."""
    mf = json.loads(json.dumps(merge_final or {}))
    seen = list(mf.get("seen") or [])
    if key in seen:
        return "duplicate", mf
    seen.append(key)
    mf["seen"] = seen[-50:]
    prs = dict(mf.get("prs") or {})
    u = norm_url(url)
    prs[u] = {**(prs.get(u) or {}), **rec}
    mf["prs"] = prs
    if not rec.get("merged"):
        return "closed_unmerged", mf
    if mf.get("final") == "merged":
        return "noop", mf
    if rec.get("into_parent"):   # merged into another open PR's branch ≠ merged
        return "into_parent", mf
    wanted = {norm_url(p) for p in session_prs if p} | {u}
    pending = [p for p in wanted if not (prs.get(p) or {}).get("merged") or (prs.get(p) or {}).get("into_parent")]
    if pending:
        return "wait", mf
    mf["final"] = "merged"
    return "final_merged", mf


# ── DB ───────────────────────────────────────────────────────────────────

def sessions_for_pr(url: str, branch: str) -> list[str]:
    import db
    u = norm_url(url)
    rows = db.fetch_all(
        "SELECT DISTINCT session_id FROM milestones "
        "WHERE lower(rtrim(pr_url, '/')) = %s AND session_id IS NOT NULL AND session_id <> '' "
        "UNION SELECT id FROM v2_sessions WHERE lower(rtrim(pr_url, '/')) = %s",
        (u, u))
    ids = [r["session_id"] for r in rows if r.get("session_id")]
    if not ids and branch and __import__("branding").is_own_branch(branch):
        rows = db.fetch_all(
            "SELECT DISTINCT session_id FROM milestones WHERE pr_branch = %s "
            "AND session_id IS NOT NULL AND session_id <> ''", (branch,))
        ids = [r["session_id"] for r in rows if r.get("session_id")]
    return sorted(set(ids))


def session_pr_urls(session_id: str) -> list[str]:
    import db
    rows = db.fetch_all(
        "SELECT DISTINCT pr_url FROM milestones WHERE session_id = %s AND pr_url <> '' "
        "UNION SELECT pr_url FROM v2_sessions WHERE id = %s AND pr_url IS NOT NULL AND pr_url <> ''",
        (session_id, session_id))
    return sorted({norm_url(r["pr_url"]) for r in rows if r.get("pr_url")})


def claim(session_id: str, key: str, url: str, rec: dict,
          session_prs: list[str]) -> tuple[str, Optional[dict]]:
    """Record the event under a row lock; close the session when final.
    The record is committed BEFORE anything is posted (at-most-once)."""
    import db
    from v2.states import SESSION_TERMINAL
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM v2_sessions WHERE id = %s FOR UPDATE", (session_id,))
        row = cur.fetchone()
        if not row:
            return "no_session", None
        row = dict(row)
        decision, mf = decide(_data(row).get("merge_final") or {}, session_prs, key, url, rec)
        if decision == "duplicate":
            return decision, row
        if decision == "final_merged":
            import datetime as _dt
            mf["final_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        cur.execute(
            "UPDATE v2_sessions SET data = jsonb_set(COALESCE(data, '{}'::jsonb), "
            "'{merge_final}', %s::jsonb), updated_at = NOW() WHERE id = %s",
            (json.dumps(mf), session_id))
        if decision == "final_merged":
            if (row.get("state") or "") not in SESSION_TERMINAL:
                cur.execute(
                    "UPDATE v2_sessions SET state = 'completed', "
                    "completed_at = COALESCE(completed_at, NOW()) WHERE id = %s",
                    (session_id,))
                row["state"] = "completed"
            cur.execute(
                "UPDATE specs SET state = 'completed', updated_at = NOW() "
                "WHERE session_id = %s AND state = 'executing'", (session_id,))
        row["data"] = {**_data(row), "merge_final": mf}
        return decision, row


# ── delivery ─────────────────────────────────────────────────────────────

async def _post(session: dict, text: str) -> None:
    import shared
    from v2 import request_anchor as _ra
    phone = session.get("phone") or ""
    channel = (session.get("channel") or "web").lower()
    chat_id = session.get("chat_id") or None
    if (os.getenv("LOCAL_SHADOW_MODE", "") or "").strip().lower() == "true":
        _log.info("merged_final.shadow_would_send", channel=channel, **text_meta(text))
        return
    import channels as _channels
    if not _channels.capability(channel, "person_chat"):
        await shared.wa_send(phone, text, channel, chat_id)
        return
    a = _ra.anchor_of(session) or {}
    reply_to = a.get("root") or a.get("msg_id") or None
    # Deterministic, pre-localized line straight to the channel (no LLM
    # rewrite / status classification) — threaded under the original message.
    await shared._wa_send_raw(phone, text, channel, chat_id, reply_to=reply_to, session=session)


async def _react(session: dict, status: str) -> bool:
    from v2 import request_anchor as _ra
    from v2 import request_status as _rs
    a = _ra.anchor_of(session)
    if not a:
        return False
    return await _rs.set_status(
        a, status, recipient=session.get("phone") or "",
        channel=session.get("channel") or "", chat_id=session.get("chat_id"),
        session_id=session.get("id"), force=True)


async def deliver(decision: str, session: dict, rec: dict,
                  alert: Optional[dict] = None) -> Optional[str]:
    """Reaction + one threaded line for a claimed decision. Returns the text
    posted (or '' for reaction-only). `alert` (merge_guard.on_merged) is
    folded into the SAME post — or posted alone on a merge that does not
    complete the request."""
    from v2 import audience as _aud
    from v2 import request_anchor as _ra
    from v2 import request_status as _rs
    from v2.customer_outbound import session_lang
    level = await asyncio.to_thread(
        _aud.level_for, session.get("phone") or "", session.get("tenant_id") or None)
    technical = level != _aud.NON_TECHNICAL
    lang = session_lang(session, _ra.anchor_of(session))
    if alert and alert.get("plan") and decision != "closed_unmerged":
        from v2.contracts import merge_guard as _mg  # noqa: PLC0415
        from v2.orchestration import result_settle as _rset  # noqa: PLC0415
        warn = _mg.render(alert["plan"], alert.get("pr") or "", lang, technical=technical,
                          team_told=bool(alert.get("approvers")), dialect=_rset._dialect(session))
        if warn:
            head = ""
            if decision == "final_merged" and technical:
                prs = list(((_data(session).get("merge_final") or {}).get("prs") or {}).values())
                head = merged_line([p for p in prs if p.get("merged")] or [rec],
                                   lang) + "\n\n"
            await _react(session, _rs.ATTENTION)   # merged, but NOT fine — never "done"
            await _post(session, head + warn)
            return head + warn
    if decision == "final_merged":
        if technical:
            prs = list(((_data(session).get("merge_final") or {}).get("prs") or {}).values())
            text = merged_line([p for p in prs if p.get("merged")] or [rec], lang)
            await _react(session, _rs.MERGED)
        else:
            text = done_live_line(lang)
            await _react(session, _rs.DONE)
        if rec.get("via_parent"):   # merged through the PR it was merged into
            from v2.orchestration import stacked_prs as _stk  # noqa: PLC0415
            text = _stk.text(_stk.VIA_PARENT, lang, child=_stk.label(rec.get("url")),
                             parent=_stk.label(rec.get("via_parent")), real=rec.get("real_base") or "") + "\n" + text
        await _post(session, text)
        return text
    if decision == "into_parent":   # «its changes are now inside #parent — merge #parent», never «done»
        from v2.orchestration import stacked_prs as _stk  # noqa: PLC0415
        text = _stk.text(_stk.INTO_PARENT, lang, child=_stk.label(rec.get("url")),
                         parent=_stk.label(rec.get("into_parent")), real=rec.get("real_base") or "the main branch")
        await _post(session, text)
        return text
    if decision == "closed_unmerged":
        await _react(session, _rs.ATTENTION)
        if technical:
            text = closed_line(lang, rec.get("number"))
            await _post(session, text)
            return text
        return ""
    return None


def minimal_on(session: Optional[dict]) -> bool:
    """owner-chat-minimal for the session's tenant (v2/owner_minimal)."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    return _om.enabled(str((session or {}).get("tenant_id") or ""))


async def deliver_minimal(decision: str, session: dict, url: str, alert: Optional[dict] = None) -> str:
    """ONE short line per merged PR of the request («✅ اندمج sso#56»), whether or not it is
    the request's last PR. A merge-guard alert goes to the PR; the chat line only says there is one."""
    from v2 import owner_minimal as _om  # noqa: PLC0415
    from v2 import request_anchor as _ra
    from v2 import request_status as _rs
    from v2.customer_outbound import session_lang
    lang, dialect = _om.lang_dialect(session, session_lang(session, _ra.anchor_of(session)))
    text = _om.merged_line(url, lang, dialect)
    if alert and alert.get("plan"):
        from v2.contracts import merge_guard as _mg  # noqa: PLC0415
        thread = _mg.thread_on(str(session.get("tenant_id") or ""))
        warn = _mg.render(alert["plan"], alert.get("pr") or "", lang, technical=True,
                          team_told=bool(alert.get("approvers")), dialect=dialect, on_pr=thread)
        if warn:
            await _om.divert_session(session, warn, "merge_alert")
            # the requester's plain line (what was merged before what), in her dialect
            text += "\n" + ((_mg.owner_line(alert["plan"], lang, dialect) if thread else "")
                            or _om.alert_line(lang, dialect))
            await _react(session, _rs.ATTENTION)
    elif decision == "final_merged":
        await _react(session, _rs.MERGED)
    with _om.allow(_om.MERGED):
        await _post(session, text)
    return text


# ── stacked PRs ─────

def _session_row(session_id: str) -> Optional[dict]:
    import db
    row = db.fetch_one("SELECT * FROM v2_sessions WHERE id = %s", (session_id,))
    return dict(row) if row else None


def sessions_inside(parent_url: str) -> list[str]:
    """Sessions whose PR was merged INTO parent_url's branch (merge_final.prs.*.into_parent)."""
    import db
    rows = db.fetch_all(
        "SELECT id FROM v2_sessions WHERE updated_at > NOW() - interval '90 days' "
        "AND data->'merge_final'->'prs' IS NOT NULL AND (data->'merge_final'->'prs')::text ILIKE %s",
        (f'%"into_parent": "{(parent_url or "").strip()}"%',))
    return [r["id"] for r in rows or [] if r.get("id")]


async def _tell(session_id: str, tpl: dict, **kw) -> None:
    from v2 import request_anchor as _ra
    from v2.customer_outbound import session_lang
    from v2.orchestration import stacked_prs as _stk  # noqa: PLC0415
    s = await asyncio.to_thread(_session_row, session_id)
    if s:
        text = _stk.text(tpl, session_lang(s, _ra.anchor_of(s)), **kw)
        from v2 import owner_minimal as _om  # noqa: PLC0415 — retarget notes live on the PR
        if await _om.divert_session(s, text, "stacked_pr"):
            return
        await _post(s, text)


async def _stacked(payload: dict, url: str) -> dict:
    """A merged PR: (1) retarget its open Squad children to the real base and tell their
    requests; (2) the requests whose PR was merged into THIS PR's branch are merged now;
    (3) → {into_parent, real_base} when THIS PR was merged into another open PR's branch.
    Never raises."""
    extra: dict = {"url": url}
    try:
        from v2.orchestration import stacked_prs as _stk  # noqa: PLC0415
        if not _stk.enabled():
            return extra
        for k in await asyncio.to_thread(_stk.retarget_children, payload):
            for sid in await asyncio.to_thread(sessions_for_pr, k["child_url"], ""):
                await _tell(sid, _stk.RETARGETED, child=_stk.label(k["child_url"]), base=k["to"],
                            parent=_stk.label(k["parent_url"]))
        pr = payload.get("pull_request") or {}
        real = str((pr.get("base") or {}).get("ref") or "")
        for sid in await asyncio.to_thread(sessions_inside, url):
            row = await asyncio.to_thread(_session_row, sid) or {}
            for cu, crec in ((_data(row).get("merge_final") or {}).get("prs") or {}).items():
                if norm_url(crec.get("into_parent")) != norm_url(url):
                    continue
                prs = await asyncio.to_thread(session_pr_urls, sid)
                rec = {**crec, "into_parent": "", "via_parent": url, "real_base": real, "url": cu}
                decision, session = await asyncio.to_thread(claim, sid, f"{event_key(pr, 'closed')}:via:{cu}",
                                                            cu, rec, prs)
                if session and decision == "final_merged":
                    await deliver(decision, session, rec)
        par = await asyncio.to_thread(_stk.open_parent, payload)
        if par:
            extra.update(into_parent=par["url"], real_base=par.get("real") or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("merged_final.stacked_failed", error=type(e).__name__)
    return extra


async def handle_pull_request(payload: dict, *, signed: bool = True) -> list[dict]:
    """Entry point from the GitHub App webhook. Never raises."""
    out: list[dict] = []
    try:
        if (payload or {}).get("action") != "closed":
            return out
        if not signed:
            _log.warning("merged_final.unsigned_ignored")
            return out
        pr = payload.get("pull_request") or {}
        url = pr.get("html_url") or ""
        if not url:
            return out
        repo = (payload.get("repository") or {}).get("full_name") or ""
        if pr.get("merged"):
            from v2.contracts import merge_guard as _mg  # noqa: PLC0415
            await asyncio.to_thread(_mg.note_revert, payload)   # revert PR → receipt
        rec = {
            "number": pr.get("number") or payload.get("number"),
            "repo": repo,
            "merged": bool(pr.get("merged")),
            "merged_by": ((pr.get("merged_by") or {}).get("login") or "") if pr.get("merged") else "",
            "at": pr.get("merged_at") or pr.get("closed_at") or "",
        }
        if not pr.get("merged"):
            # 2026-11-02: the owner closed a confirmed env-run step's PR himself → that IS
            # his «done without merge» (initiatives/no_merge.on_pr_closed)
            from initiatives import no_merge as _nm  # noqa: PLC0415
            await _nm.on_pr_closed(url, ((payload.get("sender") or {}).get("login") or ""))
        if pr.get("merged"):
            rec.update(await _stacked(payload, url))   # stacked-pr-retarget (children retargeted + told)
        key = event_key(pr, "closed")
        branch = (pr.get("head") or {}).get("ref") or ""
        sids = await asyncio.to_thread(sessions_for_pr, url, branch)
        claimed: list = []
        alerted: set = set()      # one merge-guard alert per PR pair across these sessions
        for sid in sids:
            try:
                prs = await asyncio.to_thread(session_pr_urls, sid)
                decision, session = await asyncio.to_thread(claim, sid, key, url, rec, prs)
                alert = None
                if session and rec["merged"] and decision != "duplicate":
                    from v2.contracts import merge_guard as _mg  # noqa: PLC0415
                    _tok = _mg.EVENT_SEEN.set(alerted)
                    try:
                        alert = await _mg.on_merged(session, url, rec)
                    finally:
                        _mg.EVENT_SEEN.reset(_tok)
                from initiatives import bounds_modify as _bm  # noqa: PLC0415 — our janitor's close
                if session and decision == "closed_unmerged" and _bm.closed_by_squad(payload):
                    decision = "closed_by_squad"
                claimed.append((sid, decision, session, alert))
            except Exception as e:  # noqa: BLE001
                _log.warning("merged_final.session_failed", session_id=sid[:12], error=str(e)[:200])
        # sessions sharing ONE thread (a same-PR follow-up + its parent) post ONE line per PR;
        # the session carrying the merge-guard alert goes first so the warning is folded into that one line
        if dedupe_on():
            claimed.sort(key=lambda c: 0 if c[3] else 1)
        posted: dict = {}
        for sid, decision, session, alert in claimed:
            try:
                text = None
                dd = bool(session) and dedupe_on(str((session or {}).get("tenant_id") or ""))
                tk = thread_key(session) if dd else ""
                will = bool(session) and (
                    (rec["merged"] and decision in ("wait", "final_merged") and minimal_on(session))
                    or decision in ("final_merged", "closed_unmerged", "into_parent") or bool(alert))
                if will and dd and tk in posted:   # redeliveries are already dropped by each session's claim
                    _log.info("merged_final.line_deduped", session_id=sid[:12], pr=f"{repo}#{rec['number']}",
                              decision=decision, first=str(posted.get(tk) or "")[:12])
                    will = False
                    if decision == "final_merged" and session:   # its request is complete: the status still moves
                        from v2 import request_status as _rs  # noqa: PLC0415
                        await _react(session, _rs.MERGED)
                if will and session and rec["merged"] and decision in ("wait", "final_merged") and minimal_on(session):
                    text = await deliver_minimal(decision, session, url, alert)
                elif will and session:
                    text = await deliver(decision, session, rec, alert)
                if will and dd:
                    posted[tk] = sid
                _log.info("merged_final.event", session_id=sid[:12], pr=f"{repo}#{rec['number']}",
                          merged=rec["merged"], decision=decision, posted_len=len(text or ""))
                out.append({"session_id": sid, "decision": decision, "text": text})
            except Exception as e:  # noqa: BLE001
                _log.warning("merged_final.session_failed", session_id=sid[:12], error=str(e)[:200])
        if not sids:
            _log.info("merged_final.no_session", pr=f"{repo}#{rec['number']}", merged=rec["merged"])
    except Exception as e:  # noqa: BLE001
        _log.warning("merged_final.failed", error=str(e)[:200])
    return out
