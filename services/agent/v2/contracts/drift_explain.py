"""v2/contracts/drift_explain.py — say WHAT differs, WHERE, and WHAT TO DO for
every cross-project contract that is still broken (or unconfirmed) at finalize.

Incident 2026-10-21 14:02 UTC (Example, session 5aa67b8e, spec_2a27145c):
the treaty repair ran out of budget with 2 residual rows (`list_short_courses`,
`save_course_content` — both "the Super Agent change has no call Squad can match to
the agreed endpoint"). The owner got one vague line ("couldn't fully verify that
every service agrees on the shared API … please check both sides line up"), a RED
GitHub check that only said "Contract UNVERIFIED … not a proven violation", and
step 4 — the step that left the drift — still showed ✅ done. Nobody could tell
which endpoint, which side, which file, or what to do.

This module turns the residual drift rows + audit catches the engine ALREADY has
into one explanation per contract:

  * the endpoint (`GET /api/short-courses`) and both sides (project + step);
  * what differs, per side — missing call / route, wrong endpoint, response
    fields missing / undeclared (field-level diff when the engine has it), plus
    the agreed request / response shape so the reader can check by hand;
  * the files on each side (the ones that mention the endpoint first);
  * the consequence if merged as-is and the concrete next step, ending in
    "don't merge <PR> until …".

Rendered for the reader: technical (full detail) or tech_support (plain, no
field names / paths / endpoints). English source — the outbound audience /
localize layer renders the session language, and channel_markup the Slack /
WhatsApp / Telegram markup, as for every other message.

Flags (default on):
  the explanation (summary block, per-step
                                    note, PR comment, richer RED check text).
  the step that left the drift is ⚠️ needs
                                    attention (reaction + summary), the summary
                                    never says "Done", and every PR involved is
                                    "don't merge yet" (PRs stay open: the partial
                                    work is useful).

Pure renderers + small best-effort async wiring. Never raises into finalize.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Optional

from observability.logging import get_logger
from v2 import card_sentences as _cs
from v2.contracts import card_v2 as _cv2
from v2.contracts import party_scope as _party_scope
from v2.contracts import verdict as _v3

_log = get_logger("squadcode.contracts.drift_explain")

_OFF = ("0", "off", "false", "no")


def one_post_on() -> bool:
    """card-one-post (default on, 2026-11-18): ONE card per request — no per-step
    contract notes (the step keeps its ⚠️ reaction), the card lists the top
    CARD_TOP contract problems + "N more in the pull request", one language
    and one dialect. Off = legacy (per-step notes + the full list)."""
    return True


CARD_TOP = 3


def card_items(items: list) -> tuple:
    """(shown, hidden_count): proven problems first, at most CARD_TOP shown."""
    items = list(items or [])
    if not one_post_on() or len(items) <= CARD_TOP:
        return items, 0
    return items[:CARD_TOP], len(items) - CARD_TOP


def explain_enabled() -> bool:
    return True


def status_honest_enabled() -> bool:
    return True


# Reasons that PROVE a mismatch — ONE taxonomy (v2/contracts/verdict.py). The
# legacy constant stays for flag-off; the live set is `_proven()`.
_PROVEN = _v3.LEGACY_EXPLAIN_PROVEN


def _proven() -> frozenset:
    return _v3.explain_proven_reasons()


def _neutral_only(items) -> bool:
    """Tri-state: every item is UNKNOWN (no proven mismatch) → render as a
    neutral note, never ⚠️/⛔ "don't merge"."""
    return bool(items) and not any(
        (i or {}).get("kind") == "mismatch" for i in items)


def split_neutral(items) -> tuple:
    """(not-proven items, proven items) — everything is proven when the tri-state is off."""
    items = [i for i in (items or []) if isinstance(i, dict)]
    return ([i for i in items if i.get("kind") != "mismatch"],
            [i for i in items if i.get("kind") == "mismatch"])


def _actionable(items) -> list:
    """Items that warrant ⚠️ / ⛔ (all of them when the tri-state is off)."""
    return [i for i in (items or []) if (i or {}).get("kind") == "mismatch"]
PR_COMMENT_MARKER = __import__("branding").marker("contract-drift")   # was <!-- squadcode:contract-drift -->


# ── small pure helpers ─────────────────────────────────────────────────────

def _ep_tuple(row: dict) -> tuple[str, str]:
    """(METHOD, path) of a drift row / catch, from whichever key carries it."""
    for k in ("treaty_endpoint", "endpoint"):
        v = row.get(k)
        if isinstance(v, (list, tuple)) and len(v) >= 2 and (v[0] or v[1]):
            return str(v[0] or "").upper(), str(v[1] or "")
        if isinstance(v, str) and v.strip():
            parts = v.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isalpha():
                return parts[0].upper(), parts[1]
            return "", v.strip()
    return "", ""


def _ep_label(method: str, path: str) -> str:
    return f"{method} {path}".strip()


def _emitted(row: dict) -> str:
    v = row.get("emitted_endpoint")
    if isinstance(v, (list, tuple)):
        return " ".join(str(x) for x in v if x).strip()
    return str(v or "").strip()


def humanize(contract_id: str) -> str:
    s = re.sub(r"[_\-]+", " ", str(contract_id or "")).strip()
    return (s[:1].upper() + s[1:]) if s else "Shared API"


def _fields(v) -> list[str]:
    if isinstance(v, (list, tuple, set)):
        return [str(x) for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [x.strip() for x in v.split(",") if x.strip()]
    return []


def _code_list(names: list[str], cap: int = 6) -> str:
    shown = [f"`{n}`" for n in names[:cap]]
    more = f" +{len(names) - cap} more" if len(names) > cap else ""
    return ", ".join(shown) + more


def shape_text(schema: Any, depth: int = 0) -> str:
    """Compact JSON-schema rendering: `list of {id: integer, name?: string}`."""
    if not isinstance(schema, dict):
        return "any"
    t = schema.get("type")
    if isinstance(t, list):
        base = [x for x in t if x != "null"]
        s = "|".join(str(x) for x in base) or "any"
        return s + ("|null" if "null" in t else "")
    props = schema.get("properties")
    if t == "array":
        return "list of " + shape_text(schema.get("items"), depth + 1)
    if t == "object" or isinstance(props, dict):
        if depth >= 3 or not isinstance(props, dict) or not props:
            return "object"
        req = {str(r) for r in (schema.get("required") or [])}
        items = [f"{k}{'' if k in req else '?'}: {shape_text(v, depth + 1)}"
                 for k, v in list(props.items())[:8]]
        more = ", …" if len(props) > 8 else ""
        return "{" + ", ".join(items) + more + "}"
    return str(t or "any")


def _static_segments(path: str) -> list[str]:
    return [s for s in str(path or "").split("/")
            if s and s[0] not in "{:<$"]


def mentions(files: dict, path: str) -> list[str]:
    """Files whose text mentions the endpoint, best first: the full path
    literal (template kept) > every static segment on one line > the last
    static segment. Pure; [] when nothing matches."""
    if not isinstance(files, dict) or not path:
        return []
    segs = [s.lower() for s in _static_segments(path)]
    last = segs[-1] if segs else ""
    scored: list[tuple[int, str]] = []
    for name, text in files.items():
        t = str(text or "")
        low = t.lower()
        score = 0
        if path.lower() in low:
            score = 3
        elif segs and any(all(s in ln for s in segs) for ln in low.splitlines()):
            score = 2
        elif last and last in low:
            score = 1
        if score:
            scored.append((score, str(name)))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [n for _s, n in scored]


def pr_label(url: str) -> str:
    m = re.search(r"github\.com/[^/]+/([^/]+)/pull/(\d+)", url or "")
    return f"{m.group(1)}#{m.group(2)}" if m else (url or "")


def _pr_link(url: str) -> str:
    lab = pr_label(url)
    return f"[{lab}]({url})" if url and lab != url else (url or "")


_FIELD_KEYS = ("response_missing", "response_extra")


def field_impact_on() -> bool:
    """contract-field-impact (default on): a field-only difference is not called
    "fails to load / fails to save" — the call goes through, only those fields are absent."""
    return True


def field_only_names(fields: Optional[dict], issues: Optional[list] = None) -> list[str]:
    """The response fields of an item whose ONLY differences are response fields
    (missing from the answer / read but never sent); [] when any other kind of issue
    (route, address, request body, envelope …) is present or the flag is off."""
    if not field_impact_on() or not isinstance(fields, dict):
        return []
    if any(k not in _FIELD_KEYS and v for k, v in fields.items()):
        return []
    for i in issues or []:
        if isinstance(i, dict) and not (i.get("fields") and set(i["fields"]) <= set(_FIELD_KEYS)):
            return []
    out: list[str] = []
    for k in _FIELD_KEYS:
        out += [x for x in (fields.get(k) or []) if x not in out]
    return out


def _impact(method: str, label: str, proven: bool, field_names: Optional[list] = None) -> str:
    """Consequence of merging as-is (plain enough for both audiences)."""
    may = "will" if proven else "may"
    low = label.lower()
    if field_names:
        return (f"“{low}” still answers, but {_code_list(list(field_names), cap=3)} {may} be "
                f"missing from that answer — whatever on the page uses it shows empty")
    if method == "GET":
        return f"“{low}” {may} fail to load"
    if method in ("POST", "PUT", "PATCH"):
        return f"saving (“{low}”) {may} fail"
    if method == "DELETE":
        return f"deleting (“{low}”) {may} fail"
    return f"“{low}” {may} not work"


# ── build ──────────────────────────────────────────────────────────────────

def _pkey(p: dict) -> str:
    if not isinstance(p, dict):
        return ""
    if p.get("todo_id"):
        return str(p["todo_id"])
    if p.get("todo_idx") is not None:
        return f"idx:{p.get('todo_idx')}"
    return ""


def _diff_for(todo_diffs: dict, p: dict) -> dict:
    if not isinstance(todo_diffs, dict) or not isinstance(p, dict):
        return {}
    keys = [p.get("todo_id"), p.get("todo_idx")]
    if str(p.get("todo_idx", "")).isdigit():
        keys.append(int(p["todo_idx"]))
    for k in keys:
        if k not in (None, "") and isinstance(todo_diffs.get(k), dict):
            return todo_diffs[k]
    return {}


def _side(p: dict, *, project_names: dict, todo_ids: list, todo_diffs: dict,
          path: str) -> dict:
    p = p if isinstance(p, dict) else {}
    pid = str(p.get("project_id") or "")
    tid = str(p.get("todo_id") or "")
    step = None
    if tid and tid in (todo_ids or []):
        step = list(todo_ids).index(tid) + 1
    elif str(p.get("todo_idx", "")).isdigit():
        step = int(p["todo_idx"]) + 1
    diff = _diff_for(todo_diffs, p)
    hits = mentions(diff, path)
    files = hits + [str(f) for f in diff.keys() if f not in hits]
    return {"project_id": pid, "name": (project_names or {}).get(pid) or pid or "?",
            "todo_id": tid, "step": step, "party_key": _pkey(p),
            "files": files[:4], "mentions": hits[:3]}


def _row_side(row: dict) -> str:
    side = _cv2.check_side(row)   # row side, else its check's (wrong_service → consumer)
    if side:
        return side
    return "consumer" if (row.get("consumer_party") or row.get("consumer_project")) else "producer"


def _issue(row: dict, prod: dict, cons: dict, ep: str) -> dict:
    """One differing point of one contract: technical + plain text + the fix."""
    reason = str(row.get("reason") or "")
    side = _row_side(row)
    pn, cn = prod.get("name") or "the server", cons.get("name") or "the client"
    me = cons if side == "consumer" else prod
    where = ", ".join(f"`{f}`" for f in me.get("mentions") or [])
    out = {"side": side, "reason": reason, "proven": reason in _proven(),
           "tech": "", "plain": "", "todo": "", "fields": {}}
    dynamic = reason == "unverifiable" and (row.get("param_only") or not row.get("no_facts"))
    if dynamic:
        name = me.get("name")
        out["tech"] = (f"*{name}* builds the route dynamically, so Squad couldn't confirm "
                       f"it is exactly `{ep}`")
        out["plain"] = "Squad couldn't confirm the two parts of the system use the same address"
        out["todo"] = f"check by hand that *{name}* uses exactly `{ep}`"
    elif reason == "unverifiable" and side == "consumer":
        hint = (f" — the path appears in {where}, but only through a variable/helper, "
                f"so Squad couldn't trace an actual request to *{pn}*") if where else (
            " — the request may be missing, or built in a way Squad can't trace")
        out["tech"] = f"*{cn}*'s change has no call Squad can match to `{ep}` on *{pn}*{hint}"
        out["plain"] = f"Squad couldn't confirm that {cn} actually connects to {pn} for this"
        out["todo"] = (f"in *{cn}*" + (f" ({where})" if where else "")
                       + f", make sure it sends `{ep}` to *{pn}* and reads the agreed response")
    elif reason == "unverifiable":
        hint = (f" — the path appears in {where}, but not as a route registration Squad "
                f"could read") if where else ""
        out["tech"] = f"*{pn}*'s change has no route Squad can match to `{ep}`{hint}"
        out["plain"] = f"Squad couldn't confirm that {pn} actually offers this"
        out["todo"] = f"make sure *{pn}* serves exactly `{ep}`"
    elif reason == "wrong_endpoint" and side == "consumer":
        got = _emitted(row) or "a different endpoint"
        out["tech"] = f"*{cn}* calls `{got}`, but *{pn}* serves `{ep}`"
        out["plain"] = f"{cn} asks {pn} at the wrong address"
        out["todo"] = f"change *{cn}* to call `{ep}`"
    elif reason == "wrong_endpoint":
        got = _emitted(row) or "a different endpoint"
        out["tech"] = (f"*{pn}* serves `{got}`, but the agreed endpoint (what *{cn}* "
                       f"calls) is `{ep}`")
        out["plain"] = f"{pn} answers at a different address than {cn} uses"
        out["todo"] = f"change *{pn}* to serve `{ep}`"
    elif reason == "field_drift" and (row.get("producer_missing")
                                      or (side == "producer" and not row.get("consumer_undeclared"))):
        miss = _fields(row.get("producer_missing"))
        out["fields"] = {"response_missing": miss}
        out["tech"] = (f"*{pn}*'s response for `{ep}` is missing "
                       + (_code_list(miss) if miss else "agreed field(s)"))
        out["plain"] = f"{pn} doesn't send back all the information {cn} needs"
        out["todo"] = (f"add {_code_list(miss)} to *{pn}*'s `{ep}` response" if miss
                       else f"return the agreed response from *{pn}*")
    elif reason == "field_drift":
        extra = _fields(row.get("consumer_undeclared"))
        agreed = _fields(row.get("treaty_fields") or row.get("registered_fields"))
        out["fields"] = {"response_extra": extra}
        out["tech"] = (f"*{cn}* reads " + (_code_list(extra) if extra else "field(s)")
                       + f" from the `{ep}` response, which *{pn}* doesn't send"
                       + (f" (agreed: {_code_list(agreed)})" if agreed else ""))
        out["plain"] = f"{cn} expects information that {pn} doesn't send"
        out["todo"] = (f"make *{cn}* read only the agreed fields"
                       + (f" ({_code_list(agreed)})" if agreed else "")
                       + f", or add them to *{pn}*")
    elif reason in ("no_producer_impl", "no_registered_producer"):
        out["tech"] = (f"no change in *{pn}* serves `{ep}` — *{cn}* would call an "
                       f"endpoint that doesn't exist")
        out["plain"] = f"{cn} relies on something {pn} doesn't offer yet"
        out["todo"] = f"add `{ep}` to *{pn}* before merging *{cn}*"
    elif reason == "route_not_served":
        out["tech"] = f"*{cn}* calls `{ep}`, which no service serves"
        out["plain"] = f"{cn} calls an address nothing answers"
        out["todo"] = f"point *{cn}* at an endpoint that exists, or add `{ep}` to *{pn}*"
    elif reason in ("envelope_mismatch", "request_body_mismatch", "wrong_service"):
        _p2_issue(out, reason, str(row.get("detail") or ""), pn, cn, ep)
    elif reason == "stale_contract" and not _emitted(row) and row.get("detail"):
        out["tech"] = (f"*{pn}* and *{cn}* agree with each other, but the contract for `{ep}` "
                       f"is out of date ({str(row.get('detail'))[:200]})")
        out["plain"] = "both parts agree with each other, but the agreed plan is out of date"
        out["todo"] = "relock the contract to what both sides do (the code is consistent)"
    elif reason == "stale_contract":
        got = _emitted(row) or "the same endpoint"
        out["tech"] = (f"*{pn}* and *{cn}* agree with each other on `{got}`, but the "
                       f"contract still says `{ep}` — the contract is out of date")
        out["plain"] = "both parts agree with each other, but the agreed plan is out of date"
        out["todo"] = f"update the contract to `{got}` (the code is consistent)"
    elif reason == "checker_error":
        out["tech"] = f"the automatic check for `{ep}` hit an internal error"
        out["plain"] = "Squad couldn't run the automatic check for this link"
        out["todo"] = f"check both sides of `{ep}` by hand"
    elif reason == "finalize_divergence":
        det = str(row.get("detail") or "").strip()
        out["tech"] = (f"the two sides use different endpoints for `{ep}`"
                       + (f" ({det[:160]})" if det else ""))
        out["plain"] = "the two parts of the system use different addresses"
        out["todo"] = f"make both sides use exactly `{ep}`"
    elif reason == "producer_unverifiable":
        out["tech"] = f"Squad couldn't look up which routes *{pn}* serves, so `{ep}` is unconfirmed"
        out["plain"] = "Squad couldn't confirm this link"
        out["todo"] = f"check that *{pn}* serves `{ep}`"
    else:
        out["tech"] = (f"the contract check didn't pass for `{ep}`"
                       + (f" ({reason})" if reason else ""))
        out["plain"] = "Squad couldn't confirm this link"
        out["todo"] = f"check both sides of `{ep}` by hand"
    return out


def drop_unattributed(rows: list, cmap: dict) -> list:
    """A route_not_served row with NO contract and NO known caller project names
    nobody on either side ("Shared API — ? calls GET /sessions"): it is an
    unresolved route (UNKNOWN / info), never a blocker card item
. Pure."""
    try:
        from v2.contracts import route_existence as _rx  # noqa: PLC0415
        if not _rx.unresolved_enabled():
            return rows
    except Exception as _swallowed:  # noqa: BLE001
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.drift_explain").debug("best_effort_default", error=type(_swallowed).__name__)
        return rows
    keep, dropped = [], []
    for r in rows or []:
        cid = str(r.get("contract_id") or "")
        if (r.get("reason") == "route_not_served" and not (cid and cid in (cmap or {}))
                and not (r.get("consumer_project") or r.get("consumer_party") or r.get("party_key"))):
            dropped.append(_ep_label(*_ep_tuple(r)))
            continue
        keep.append(r)
    if dropped:
        _log.info("drift_explain.unattributed_info", n=len(dropped), endpoints=dropped[:8])
    return keep


def build(*, residual: list | None, catches: list | None, contracts: list | None,
          project_names: dict | None, todo_ids: list | None,
          todo_diffs: dict | None) -> list[dict]:
    """One explanation per contract that is still broken / unconfirmed. Pure.
    Never raises (returns what it could build)."""
    out: list[dict] = []
    try:
        cmap = {str(c["id"]): c for c in (contracts or [])
                if isinstance(c, dict) and c.get("id")}
        rows = [r for r in list(residual or []) + list(catches or []) if isinstance(r, dict)]
        rows = _party_scope.drop_covered_rows(rows, contracts, todo_diffs)   # contract-party-pr-scope
        rows = drop_unattributed(rows, cmap)   # "? ↔ ?" is unknown, not a blocker
        by_key: dict[str, list] = {}
        for r in rows:
            key = str(r.get("contract_id") or "") or _ep_label(*_ep_tuple(r))
            if key:
                by_key.setdefault(key, []).append(r)
        for key, group in by_key.items():
            item = _build_one(key, group, cmap.get(key) or {}, project_names or {},
                              list(todo_ids or []), todo_diffs or {})
            if item:
                out.append(item)
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_explain.build_failed", error=str(e)[:200])
    return _cv2.proven_first(out)   # proven problems first


def _build_one(key: str, group: list, c: dict, names: dict, todo_ids: list,
               todo_diffs: dict) -> Optional[dict]:
    from v2.contracts import drift_i18n as _di  # noqa: PLC0415
    ep_raw = c.get("endpoint") if isinstance(c.get("endpoint"), dict) else {}
    method = str(ep_raw.get("method") or "").upper()
    path = str(ep_raw.get("path") or "")
    if not (method and path):
        method, path = _ep_tuple(group[0])
    ep = _ep_label(method, path) or key
    kw = {"project_names": names, "todo_ids": todo_ids, "todo_diffs": todo_diffs, "path": path}
    prod = _side(c.get("producer") if isinstance(c.get("producer"), dict) else {}, **kw)
    conss = [_side(x, **kw) for x in (c.get("consumers") or []) if isinstance(x, dict)] \
        or [_side({"project_id": str(group[0].get("consumer_project") or "")}, **kw)]   # never "? calls"
    issues, blamed, seen = [], [], set()
    for r in group:
        pk = str(r.get("party_key") or r.get("consumer_party") or "")
        cons = next((x for x in conss if pk and x["party_key"] == pk), conss[0])
        iss = _issue(r, prod, cons, ep)
        iss["facts"] = _di.facts(r, prod, cons, ep)   # structured fields
        sig = (iss["side"], iss["reason"], iss["tech"])
        if sig in seen:
            continue
        seen.add(sig)
        issues.append(iss)
        who = cons if iss["side"] == "consumer" else prod
        if who.get("todo_id") and who["todo_id"] not in blamed:
            blamed.append(who["todo_id"])
    if not issues:
        return None
    proven = any(i["proven"] for i in issues)
    label = humanize(key if c else "")
    fields: dict = {}
    for i in issues:
        for k, v in (i.get("fields") or {}).items():
            fields.setdefault(k, [])
            fields[k] += [x for x in v if x not in fields[k]]
    for k in ("request_missing", "request_extra", "type_mismatch"):
        for r in group:   # forward-compatible: a row that already carries a field diff
            if r.get(k):
                fields.setdefault(k, []).extend(r[k] if isinstance(r[k], list) else [r[k]])
    return {
        "contract_id": key, "label": label, "method": method, "path": path,
        "endpoint": ep, "kind": "mismatch" if proven else "unconfirmed",
        "producer": prod, "consumers": conss, "issues": issues, "fields": fields,
        "shape": {"request": shape_text(c["request_body"]) if c.get("request_body") else "",
                  "response": shape_text(c["response_body"]) if c.get("response_body") else ""},
        "impact": _impact(method, label, proven, field_only_names(fields, issues)),
        "field_only": field_only_names(fields, issues), "blamed_todo_ids": blamed,
        "hold_project_ids": _cv2.hold_ids(prod, conss, blamed),   # the PR(s) that must change
        # the side(s) that left the drift first — their PR is the one to hold
        "project_ids": _uniq([s.get("project_id") for s in [prod] + conss
                              if s.get("todo_id") in blamed]
                             + [s.get("project_id") for s in [prod] + conss]),
    }


# ── renderers ──────────────────────────────────────────────────────────────

def noun(items: list) -> str:
    n = len(items or [])
    proven = bool(items) and all(i.get("kind") == "mismatch" for i in items)
    if proven:
        return "1 contract mismatch" if n == 1 else f"{n} contract mismatches"
    return "1 cross-service contract problem" if n == 1 else f"{n} cross-service contract problems"


def _prs_for(item: dict, pr_by_project: dict) -> list[str]:
    urls: list[str] = []
    for pid in _cv2.pr_ids(item):
        u = (pr_by_project or {}).get(pid)
        if u and u not in urls:
            urls.append(u)
    return urls


def _steps_txt(sides: list[dict]) -> str:
    s = sorted({x["step"] for x in sides if isinstance(x.get("step"), int)})
    if not s:
        return ""
    return ("step " if len(s) == 1 else "steps ") + ", ".join(str(n) for n in s)


def _uniq(xs) -> list:
    return list(dict.fromkeys(x for x in xs if x))


def render_item(i: int, item: dict, *, level: str, pr_by_project: dict) -> list[str]:
    """Lines for ONE contract: what differs, where, what to do."""
    prod, conss = item["producer"], item["consumers"]
    neutral = item.get("kind") != "mismatch"
    if level == "non_technical":
        what = "; ".join(_uniq(x["plain"] for x in item["issues"]))
        steps = _steps_txt([prod] + conss)
        if neutral:
            return [f"*{i}. {item['label']}* — {what}.",
                    "Not a proven problem — worth a quick check"
                    + (f" ({steps})" if steps else "") + ".", ""]
        return [f"*{i}. {item['label']}* — {what}.",
                f"If published as-is, {item['impact']}.",
                "What to do: ask your developer to fix this"
                + (f" ({steps})" if steps else "") + " before publishing these changes.", ""]
    cons_names = ", ".join(f"*{c['name']}*" + (f" (step {c['step']})" if c.get("step") else "")
                           for c in conss)
    lines = [f"*{i}. {item['label']}* — `{item['endpoint']}`",
             f"• Between: *{prod['name']}*" + (f" (step {prod['step']})" if prod.get("step") else "")
             + f" serves it ↔ {cons_names} calls it"]
    for iss in item["issues"]:
        lines.append(f"• What differs: {iss['tech']}.")
    f = item.get("fields") or {}
    for key, lab in (("request_missing", "request is missing"),
                     ("request_extra", "request sends unknown"),
                     ("response_missing", "response is missing"),
                     ("response_extra", "client reads unknown")):
        if f.get(key):
            lines.append(f"• Field diff — {lab}: {_code_list([str(x) for x in f[key]])}")
    for tm in f.get("type_mismatch") or []:
        if isinstance(tm, dict):
            lines.append(f"• Field diff — `{tm.get('field')}`: agreed {tm.get('expected')}, "
                         f"sent {tm.get('got')}")
    shp = item.get("shape") or {}
    agreed = "; ".join(x for x in (
        f"request body = {shp['request']}" if shp.get("request") else "",
        f"response = {shp['response']}" if shp.get("response") else "") if x)
    if agreed:
        lines.append(f"• Agreed: {agreed}")
    files = [f"{s['name']} — " + ", ".join(f"`{x}`" for x in s["files"][:3])
             for s in [prod] + conss if s.get("files")]
    if files and not (neutral and one_post_on()):   # the manual-check line names them
        lines.append("• Files: " + "; ".join(files))
    todo = "; ".join(_uniq(x.get("todo") for x in item["issues"]))
    if neutral:
        lines.append(f"• Not a proven problem — worth a manual check: {todo}.")
        lines.append("")
        return lines
    lines.append(f"• If merged as-is: {item['impact']}.")
    prs = _prs_for(item, pr_by_project)
    dont = (" Don't merge " + " / ".join(_pr_link(u) for u in prs) + " until then.") if prs else ""
    lines.append(f"• What to do: {todo}." + dont)
    lines.append("")
    return lines


def summary_block(ctx: Optional[dict]) -> list[str]:
    """The "contract problems" block of the final summary (or [])."""
    if not ctx or not ctx.get("explain") or not ctx.get("items"):
        return []
    if ctx.get("lang"):   # session language, from structured facts
        from v2.contracts import drift_i18n as _di  # noqa: PLC0415
        return _di.summary_block(ctx)
    items, level = ctx["items"], ctx.get("level") or "technical"
    tail = ""
    neutral, proven = split_neutral(items)
    if neutral:
        n = len(neutral)
        tail = (f"ℹ️ {n} cross-service link{'s' if n != 1 else ''} couldn't be checked automatically — "
                f"not a proven problem. The contract check comment on the pull request lists "
                f"{'them' if n != 1 else 'it'}.")
        if not proven:
            return [tail]
        items = proven
    if _neutral_only(items):
        n = len(items)
        head = (f"*ℹ️ {_v3.NEUTRAL_TITLE}: {n} cross-service link{'s' if n != 1 else ''} "
                f"couldn't be checked automatically — not a proven problem*")
    elif level == "non_technical":
        head = f"*⚠️ Before publishing: {len(items)} part(s) of this change don't line up yet*"
    else:
        nn = noun(items)
        head = f"*⛔ {nn[:1].upper()}{nn[1:]} — fix before merging*"
    out = [head]
    shown, more = card_items(items)
    for n, it in enumerate(shown, 1):
        out += render_item(n, it, level=level, pr_by_project=ctx.get("pr_by_project") or {})
    if more:
        out.append(f"…and {more} more in the pull request (the contract check comment lists every one).")
    if tail:
        out.append(tail)
    return out


def card_block(ctx: Optional[dict]) -> list[str]:
    """summary_block for the final CARD: one post, one valid link per channel (card_v2)."""
    return _cv2.card_block(summary_block(ctx))


def render_todo_note(items: list, todo_id: str, *, step_label: str, level: str,
                     pr_by_project: dict) -> str:
    """Follow-up under the step's own message: why it is ⚠️, not ✅."""
    mine = [it for it in _actionable(items) if todo_id in (it.get("blamed_todo_ids") or [])]
    if not mine:
        return ""
    plain = level == "non_technical"
    lines = [f"⚠️ *{step_label} — needs attention:* this step's change doesn't line up "
             f"with another part of the system yet."]
    prs: list[str] = []
    for n, it in enumerate(mine, 1):
        if plain:
            lines.append(f"{n}. {it['label']}: " + "; ".join(_uniq(x["plain"] for x in it["issues"]))
                         + f" — if published as-is, {it['impact']}.")
        else:
            lines.append(f"{n}. `{it['endpoint']}` ({it['producer']['name']}): "
                         + "; ".join(_uniq(x["tech"] for x in it["issues"])) + ".")
            todo = "; ".join(_uniq(x.get("todo") for x in it["issues"]))
            if todo:
                lines.append(f"   → {todo}.")
        prs += [u for u in _prs_for(it, pr_by_project) if u not in prs]
    if plain:
        lines.append("Please ask your developer to check this before publishing.")
    elif prs:
        lines.append("⛔ Don't merge " + " / ".join(_pr_link(u) for u in prs)
                     + " until this is fixed (details in the summary).")
    return "\n".join(lines)


_CHAT_BOLD = re.compile(r"(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])")


def render_pr_comment(items: list, *, pr_by_project: dict, spec_ref: str = "") -> str:
    """Markdown PR comment (technical): the RED check's full explanation."""
    lines = [PR_COMMENT_MARKER,
             f"### ⛔ Squad contract check: {noun(items)} — don't merge yet", ""]
    for n, it in enumerate(items, 1):
        lines += [ln.replace("• ", "- ") for ln in render_item(
            n, it, level="technical", pr_by_project=pr_by_project)]
    lines.append(f"_The `{__import__('branding').STATUS_CONTEXT}` check stays red until both sides "
                 "match the agreed contract." + (f" Ref {spec_ref}." if spec_ref else "") + "_")
    return _CHAT_BOLD.sub(r"**\1**", "\n".join(lines))   # chat *x* → GitHub **x**


_SHORT = {
    ("consumer", "unverifiable"): "client call not found",
    ("producer", "unverifiable"): "route not found",
    ("producer", "no_producer_impl"): "not built by the server",
    ("producer", "no_registered_producer"): "no server serves it",
    ("producer", "route_not_served"): "route not served",
    ("producer", "finalize_divergence"): "endpoints diverge",
    ("producer", "producer_unverifiable"): "server routes unavailable",
    ("producer", "enforce_crashed"): "check crashed",
    ("producer", "checker_error"): "check error",
    ("producer", "envelope_mismatch"): "response envelope differs",
    ("producer", "request_body_mismatch"): "request body differs",
    ("producer", "wrong_service"): "client calls the wrong service",
    ("producer", "stale_contract"): "contract out of date",
    ("consumer", "stale_contract"): "contract out of date",
}


def _p2_issue(out: dict, reason: str, det: str, pn: str, cn: str, ep: str) -> None:
    """Customer text for the P2 proofs (both code sides resolved)."""
    det = det.split(": ", 1)[1] if ": " in det else det
    if reason == "envelope_mismatch":
        out["tech"] = f"*{pn}* and *{cn}* disagree on the response shape of `{ep}`: {det[:220]}"
        out["plain"] = f"{cn} expects the answer packaged differently than {pn} sends it"
        out["todo"] = f"make *{cn}* read the shape *{pn}* returns (or return the agreed shape)"
    elif reason == "request_body_mismatch":
        out["tech"] = f"the request body *{cn}* sends to `{ep}` doesn't match *{pn}*: {det[:220]}"
        out["plain"] = f"{cn} sends {pn} information in a form it doesn't accept"
        out["todo"] = f"send exactly the fields *{pn}* requires for `{ep}`"
    else:
        out["tech"] = f"*{cn}* sends `{ep}` to the wrong service: {det[:220]}"
        out["plain"] = f"{cn} asks the wrong system for this"
        out["todo"] = f"point *{cn}*'s call for `{ep}` at *{pn}*'s base URL"


def _short_reason(r: dict) -> str:
    reason = str(r.get("reason") or "")
    side = _row_side(r)
    if reason == "unverifiable" and (r.get("param_only") or not r.get("no_facts")):
        return "route not resolvable"
    if reason == "wrong_endpoint":
        got = _emitted(r)
        if not got:
            return "wrong endpoint"
        return f"client calls {got}" if side == "consumer" else f"server serves {got}"
    if reason == "field_drift":
        miss, extra = _fields(r.get("producer_missing")), _fields(r.get("consumer_undeclared"))
        if miss:
            return "response missing " + ",".join(miss[:3])
        if extra:
            return "client reads unknown " + ",".join(extra[:3])
        return "field mismatch"
    human = _SHORT.get((side, reason)) or _SHORT.get(("producer", reason)) or ""
    if reason in _proven():   # developers grep the engine's reason code — keep it
        return f"{human} [{reason}]" if human else reason
    return human or reason or "unconfirmed"


def status_description(verdict: str, rows: list) -> str:
    """≤140-char commit-status text naming endpoint + what differs, or "" when
    no row carries an endpoint (the caller keeps the legacy wording)."""
    try:
        groups: dict[str, list] = {}   # short reason → endpoints (shared reasons compress)
        eps: set = set()
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            ep = _ep_label(*_ep_tuple(r))
            if not ep:
                continue
            eps.add(ep)
            s = _short_reason(r)
            if ep not in groups.setdefault(s, []):
                groups[s].append(ep)
        if not groups:
            return ""
        _rs = {str((r or {}).get("reason") or "") for r in rows or [] if isinstance(r, dict)}
        if verdict == "unverified":
            head = f"{_v3.NEUTRAL_HEAD} ({len(eps)}), not a proven break: "
        elif _rs & _proven() == {"stale_contract"}:
            head = f"Contract out of date ({len(eps)}), code agrees - relock: "
        else:
            head = ("Contract UNVERIFIED" if verdict == "unverified" else "Contract drift") \
                + f" ({len(eps)}): "
        body = ""
        for reason, v in groups.items():
            part = f"{reason}: {', '.join(v)}"
            cand = f"{body}; {part}" if body else part
            if len(head) + len(cand) > 140:
                if not body:
                    body = cand[:140 - len(head) - 1] + "…"
                elif len(head) + len(body) + 3 <= 140:
                    body += "; …"
                break
            body = cand
        return (head + body)[:140]
    except Exception as e:  # noqa: BLE001
        _log.debug("drift_explain.status_description_failed", error=str(e)[:120])
        return ""


# ── finalize wiring (best-effort) ──────────────────────────────────────────

def attach(box: dict, *, contracts, todo_diffs, all_projects, todo_ids) -> None:
    """After the finalize contract verdict: store the explanation on the
    verdict box (read by the PR-head re-post / PR comment and the summary).
    No-op when the treaty holds or both flags are off. Never raises."""
    try:
        if not isinstance(box, dict):
            return
        from v2.contracts import contract_status as _cs  # noqa: PLC0415
        er = box.get("enforce_result") or {}
        catches = box.get("audit_catches") or []
        if _cs.contract_verdict(er, catches, bool(box.get("finalize_diverged"))) == "holds":
            return
        names = {str(pid): str((p or {}).get("name") or pid)
                 for pid, p in (all_projects or {}).items() if isinstance(p, dict)}
        residual = list(er.get("residual") or []) if er.get("resolved") is False else []
        box["drift_explained"] = build(residual=residual, catches=catches, contracts=contracts,
                                       project_names=names, todo_ids=list(todo_ids or []),
                                       todo_diffs=todo_diffs)
        _log.info("drift_explain.attached", n=len(box["drift_explained"]),
                  contracts=[x["contract_id"] for x in box["drift_explained"]][:6])
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_explain.attach_failed", error=str(e)[:200])


async def prepare_finalize(session: dict, box: dict, all_ms_results: list,
                           todo_ids: list, spec_id: str = "") -> Optional[dict]:
    """Right before the final summary: build the render ctx, mark every step
    that left drift ⚠️ needs attention (its reaction) and post the per-step
    note under its message. Returns the ctx for _format_final_summary, or
    None. Never raises."""
    try:
        items = list((box or {}).get("drift_explained") or [])
        ex, honest = True, True
        if not items or not (ex or honest) or not isinstance(session, dict):
            return _card_lang_ctx(session)   # the card still knows its reader
        from v2 import audience as _aud  # noqa: PLC0415
        from v2 import todo_messages as _tm  # noqa: PLC0415
        level = await asyncio.to_thread(_aud.level_for, str(session.get("phone") or ""),
                                        session.get("tenant_id") or None)
        pr_by_project: dict = {}
        for r in all_ms_results or []:
            if isinstance(r, dict) and (r.get("pr_url") or "").strip() and r.get("project_id"):
                pr_by_project.setdefault(str(r["project_id"]), r["pr_url"].strip())
        order = [str(t) for t in (todo_ids or []) if t]
        # Tri-state: only a PROVEN mismatch marks a step ⚠️; UNKNOWN stays a
        # neutral note in the summary.
        blamed = [t for t in _uniq(t for it in _actionable(items)
                                   for t in it.get("blamed_todo_ids") or [])
                  if t in order]
        from v2.contracts import drift_i18n as _di  # noqa: PLC0415
        ctx = {"items": items, "level": level, "pr_by_project": pr_by_project,
               "explain": ex, "honest": honest, "lang": _di.session_lang(session),
               "card_lang": _di.session_lang(session),
               "attention_steps": sorted(order.index(t) + 1 for t in blamed) if honest else []}
        if lang_ar_dialect_mismatch(ctx["lang"], session):
            ctx["ar_templates_off"] = True   # one dialect per card: render via the layer
        for tid in blamed:
            idx = order.index(tid)
            if one_post_on():   # the card carries the list; the step keeps its ⚠️ reaction
                await _tm.attention(session, tid, idx, len(order), "", react=honest)
                continue
            note = (_di.todo_note(items, tid, idx=idx, total=len(order), level=level,
                                  pr_by_project=pr_by_project, lang=ctx["lang"]) if ctx["lang"] else
                    render_todo_note(items, tid, step_label=_tm.step_label(idx, len(order), "en"),
                                     level=level, pr_by_project=pr_by_project)) if ex else ""
            await _tm.attention(session, tid, idx, len(order), note, react=honest)
        _log.info("drift_explain.finalize_ctx", n=len(items), attention=ctx["attention_steps"],
                  level=level, spec=(spec_id or "")[:14])
        return ctx
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_explain.prepare_failed", error=str(e)[:200])
        return None


def lang_ar_dialect_mismatch(lang: str, session: Optional[dict]) -> bool:
    """The fixed Arabic contract templates are Levantine; a reader whose stored
    dialect (SQ_AR_DIALECT) is anything else gets the block through the language
    layer in THEIR dialect, so one card never mixes Fusha and Levantine."""
    try:
        if not one_post_on() or str(lang or "")[:2] != "ar" or not isinstance(session, dict):
            return False
        from v2 import translate_polish as _tp  # noqa: PLC0415
        d = _tp.stored_dialect(user_id=str(session.get("phone") or ""),
                               tenant_id=str(session.get("tenant_id") or ""))
        return bool(d) and d != _tp.CARD_DEFAULT_DIALECT   # none stored → the card's fixed (Levantine) lines
    except Exception as _swallowed:  # noqa: BLE001
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.drift_explain").debug("best_effort_default", error=type(_swallowed).__name__)
        return False


def _card_lang_ctx(session) -> Optional[dict]:
    """No drift: a ctx that only carries the reader's language (or None)."""
    if not isinstance(session, dict):
        return None
    from v2.contracts import drift_i18n as _di  # noqa: PLC0415
    lang = _di.session_lang(session)
    return {"items": [], "card_lang": lang} if _cs.wants(lang) else None


plan_label = _cs.plan_label   # the label above the planner's customer_summary (spec_pipeline)


async def localize_card(msg: str, session: Optional[dict]) -> str:
    """The final card's sentence slots → the reader's language (card_sentences)."""
    return await _cs.localize_for(msg, session)


def adjust_steps(st: Optional[dict], ctx: Optional[dict]) -> Optional[dict]:
    """Steps view: a step that left drift is not 'done' — it needs attention."""
    if st and _cs.wants((ctx or {}).get("card_lang")):
        st = {**st, "lang": ctx["card_lang"]}   # failure_copy.group_line renders a full sentence
    if not st or not ctx or not ctx.get("honest"):
        return st
    att = [n for n in ctx.get("attention_steps") or [] if n not in (st.get("failed") or [])]
    if not att:
        return st
    st = dict(st)
    st["attention"] = att
    st["done"] = max(0, int(st.get("done") or 0) - len(att))
    return st


def adjust_header(header: str, st: Optional[dict], pr_count: int, ctx: Optional[dict]) -> str:
    """Never "Done" while contract drift remains: "<N PRs> ready — but NOT safe
    to merge yet: 2 cross-service contract problems." Partly-done headers keep
    their prefix (request_status keys on it) and gain the attention + not-safe
    tail."""
    if not ctx or not ctx.get("honest") or not _actionable(ctx.get("items")) or pr_count <= 0:
        return header
    from v2.orchestration.failure_copy import steps_phrase  # noqa: PLC0415
    nn = _cv2.header_noun(ctx["items"], noun(_actionable(ctx["items"])), _actionable(ctx["items"]))
    att = (st or {}).get("attention") or []
    att_txt = (f"{steps_phrase(att)} need{'s' if len(att) == 1 else ''} attention") if att else ""
    if _cs.wants(ctx.get("card_lang")):   # full sentences, localized once
        return _cs.header(header, st, pr_count, nn, att_txt)
    h = (header or "").strip()
    if h.startswith("*⚠️ Partly done") or h.startswith("*❌ Couldn't finish"):
        core = (h[:-1] if h.endswith("*") else h).rstrip(".")
        return core + (f"; {att_txt}" if att_txt else "") + f". NOT safe to merge yet: {nn}.*"
    pw = "1 pull request is" if pr_count == 1 else f"{pr_count} pull requests are"
    steps = ""
    if st and st.get("total"):
        steps = (f" _{st['done']} of {st['total']} steps done"
                 + (f"; {att_txt}" if att_txt else "") + "._")
    return f"*⚠️ Your {pw} ready — but NOT safe to merge yet: {nn}.*" + steps


def review_line(pr_url: str, group: list, ctx: Optional[dict]) -> str:
    """The PR block's link line: "don't merge yet" for a PR on either side of a
    drifted contract (the partial work stays open and reviewable)."""
    if not ctx or not ctx.get("honest") or not _actionable(ctx.get("items")):
        return ""
    pids = {str((g or {}).get("project_id") or "") for g in group or []}
    nums = [str(n) for n, it in enumerate(ctx["items"], 1)
            if pids & set(_cv2.pr_ids(it)) and it in _actionable(ctx["items"])]
    if not nums:
        return ""
    if _cs.wants(ctx.get("card_lang")):
        return _cs.review(pr_url, nums, bool(ctx.get("explain")))
    ref = (f" — see contract problem{'s' if len(nums) > 1 else ''} {', '.join(nums)} below"
           if ctx.get("explain") else "")
    return f"🔗 Review (⛔ don't merge yet{ref}): {pr_url}"


async def post_pr_comment(*, repo_full: str, pr_url: str, token: str, body: str,
                          marker: str = PR_COMMENT_MARKER) -> bool:
    """Create, or update in place (by marker), the contract-drift comment on a
    PR (or another Squad comment keyed by its own marker). Best-effort; never raises."""
    m = re.search(r"/pull/(\d+)", pr_url or "")
    if not (m and repo_full and token and body):
        return False
    try:
        import httpx  # noqa: PLC0415
        api = f"https://api.github.com/repos/{repo_full}/issues/{m.group(1)}/comments"
        hdr = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        async with httpx.AsyncClient(timeout=15) as client:
            existing = None
            r = await client.get(api, headers=hdr, params={"per_page": 100})
            if r.status_code == 200 and isinstance(r.json(), list):
                _has = __import__("branding").has_marker      # also the legacy <!-- squadcode:… --> comment
                existing = next((c for c in r.json()
                                 if _has(str((c or {}).get("body") or ""), marker)), None)
            if existing and existing.get("url"):
                r2 = await client.patch(existing["url"], headers=hdr, json={"body": body[:60000]})
            else:
                r2 = await client.post(api, headers=hdr, json={"body": body[:60000]})
        ok = 200 <= r2.status_code < 300
        _log.info("drift_explain.pr_comment", repo=repo_full, pr=m.group(1), ok=ok,
                  updated=bool(existing))
        return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_explain.pr_comment_failed", error=str(e)[:160])
        return False


async def comment_on_pr(*, verdict: dict, project_id: str, pr_url: str, spec_id: str,
                        resolve_repo_token) -> bool:
    """PR-head hook: post the full explanation on a PR that is a party of a
    drifted contract. Never raises."""
    try:
        items = _actionable((verdict or {}).get("drift_explained") or [])
        if not (items and pr_url):
            return False      # tri-state: a neutral (UNKNOWN) check gets no PR comment
        if not any(project_id in (it.get("project_ids") or []) for it in items):
            return False
        repo_full, token = await resolve_repo_token(project_id)
        body = render_pr_comment(items, pr_by_project={project_id: pr_url},
                                 spec_ref=(spec_id or "")[:14])
        return await post_pr_comment(repo_full=repo_full, pr_url=pr_url, token=token, body=body)
    except Exception as e:  # noqa: BLE001
        _log.warning("drift_explain.comment_on_pr_failed", error=str(e)[:160])
        return False


__all__ = ["PR_COMMENT_MARKER", "adjust_header", "adjust_steps", "attach", "build",
           "card_block", "comment_on_pr", "explain_enabled", "humanize", "localize_card", "mentions", "noun",
           "post_pr_comment", "pr_label", "prepare_finalize", "render_item",
           "render_pr_comment", "render_todo_note", "review_line", "shape_text",
           "status_description", "status_honest_enabled", "summary_block"]
