"""v2/prior_attempts.py — the HARD pre-spec repeat step (Phase 8, 2026-10-29).

The incident (Example, tenant b83f, 10-29): one request — «تقرير محتويات الدورة»
— was filed 6 times (S-4BB73Z → S-DZ9J82 → S-91Z44Q → S-ZVYKX1 → S-GVFCRW →
S-KX8JBZ). Every attempt started cold: it never saw that the earlier ones had
shipped PRs (v1API#392-395 / Panel#68-71), that every one ended
completed_unverified with a BLOCKED success gate (Jev false completion / repair
failed), nor what the customer said when they came back («لا يعرض البيانات»,
«جاري التحميل»). Each attempt guessed a new cause and none reproduced the bug.

This module replaces the log-only repeat_area shadow with a step that RUNS
BEFORE discovery/spec_gen on every fresh request:

  1. fetch_priors()      the tenant's specs of the last 14 days (all outcomes)
  2. select_series()     PURE — which priors are the SAME request/area:
                         Arabic-aware similarity (char 3-grams + tokens,
                         v2/text_sim) with tenant-IDF down-weighting of domain
                         words + route/file overlap (request URL path vs prior
                         PR files) + same-requester follow-up window; single-
                         link chaining so a rephrased attempt still joins
  3. enrich()            PRs (merged?), per-PR file summary (recorded at finalize
                         or GitHub /pulls/N/files), gate verdict + blockers,
                         red/green verdict, Jev verdicts, the follow-up text
  4. decide()            PURE — ordinal N, unverified count, force repro-first,
                         stop+ask after >= 2 unverified completions in the area
  5. render_card() / render_prompt_block() / planner_block() / executor_block()

The result is persisted on session.data['discovery_prior_attempts'] (the
discovery_* channel → spec_gen's discovery dict, the planner and the executor
read it from the session) and every run records a memory telemetry event
(v2/memory_health) so Ops sees reads/hits/injections per tenant.
"""
from __future__ import annotations

import contextvars
import math
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger
from v2 import text_sim as ts

_log = get_logger("squadcode.prior_attempts")

SESSION_KEY = "discovery_prior_attempts"
WINDOW_DAYS = 14
# Set by the orchestrator while it processes the customer's ANSWER to a
# repeat-guard stop+ask: the new evidence is in the text, so the step still
# detects + injects but never asks again (no ask loop).
REPEAT_GUARD_ANSWERED: contextvars.ContextVar = contextvars.ContextVar(
    "repeat_guard_answered", default=False)

# Outcomes ---------------------------------------------------------------
# counted = an attempt that actually ran (shipped / failed); not counted =
# the customer rejected the draft / cancelled / expired / nothing needed.
_UNVERIFIED_STATES = frozenset({"completed_unverified", "partial_success"})
_FAILED_STATES = frozenset({"failed", "generation_failed"})
_DONE_STATES = frozenset({"completed"})
_NOT_COUNTED = frozenset({"rejected", "cancelled", "expired", "no_changes_needed",
                          "generating", "pending_approval", "revising"})
_RUNNING = frozenset({"approved", "executing"})

_PR_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")


def enabled(tenant_id: str = "") -> bool:
    """prior-attempts on (default) | shadow (detect + persist + log, no card,
    no stop) | off. Per-tenant flag 'prior_attempts' can switch a tenant off."""
    return mode(tenant_id) != "off"


def mode(tenant_id: str = "") -> str:
    if tenant_id:
        try:
            from flags import is_on  # noqa: PLC0415
            if not is_on("prior_attempts", tenant_id=tenant_id, default=True):
                return "off"
        except Exception as e:  # noqa: BLE001
            _log.debug("prior_attempts.flag_read_failed", error=type(e).__name__)
    return "on"


def exact_on(tenant_id: str = "") -> bool:
    """prior-attempts-exact-state (default on): each PR's state comes from GitHub
    (merged / closed_unmerged / open / draft, +/- counts) — never from the spec-level
    merged_at — and closed-unmerged PRs carry their unmerged commits forward.
    'off' = the previous labels (rollback). Never disables prior attempts itself."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down → default on
        _log.debug("prior_attempts.exact_flag_failed", error=type(e).__name__)
        return True


def followup_window_h() -> float:
    try:
        return max(1.0, float(os.getenv("SQ_FOLLOWUP_WINDOW_H", "48") or 48))
    except ValueError as _swallowed:
        _log.debug("best_effort_swallowed", where="prior_attempts.py:95", error=type(_swallowed).__name__)
        return 48.0


def stop_after_unverified() -> int:
    try:
        return max(1, int(os.getenv("SQ_REPEAT_STOP_AFTER", "2") or 2))
    except ValueError as _swallowed:
        _log.debug("best_effort_swallowed", where="prior_attempts.py:102", error=type(_swallowed).__name__)
        return 2


# The follow-up wrapper written by v2/thread_followup.augment_text — the customer's own
# words are what follows FU_MARK; everything before it is the PARENT request + its PRs.
FU_HEAD = "[Follow-up of request #"
FU_MARK = "The customer replied in the same thread (this is what to fix now):"
_QUOTE_RE = re.compile(r"^\s*(>|&gt;)")
_HOST_RE = re.compile(r"https?://([a-z0-9][a-z0-9.-]*[a-z0-9])", re.I)
_GH_REPO_RE = re.compile(r"github\.com/([^/\s|>]+)/([^/\s|>#?]+)", re.I)
_SKIP_HOSTS = ("github.com", "slack.com", "atlassian.net", "googleusercontent.com", "google.com")
_GENERIC_LABELS = frozenset({"www", "app", "web", "m", "api", "my", "admin", "dev", "staging"})


def own_words(text: Any) -> str:
    """The customer's OWN words of a request: the follow-up/thread wrapper (parent request,
    its PR list) and quoted lines removed. PURE."""
    t = str(text or "")
    if FU_MARK in t:
        t = t.split(FU_MARK)[-1]
        if "OWNER_WORDS>>>" in t:          # owner-words-first layout: the reply is the wrapped span
            head, _, tail = t.partition("OWNER_WORDS>>>")
            extra = tail.split("[end of follow-up context]", 1)[1] if "[end of follow-up context]" in tail else ""
            t = head.replace("<<<OWNER_WORDS", "") + extra   # + anything appended after the wrapper
    elif t.lstrip().startswith(FU_HEAD):
        t = ""                              # wrapper without the reply marker = no own words
    lines = [ln for ln in t.splitlines() if not _QUOTE_RE.match(ln)]
    return "\n".join(lines).strip()


def _host_apps(text: str) -> set:
    out = set()
    for h in _HOST_RE.findall(text or ""):
        h = h.lower().strip(".")
        if any(h == s or h.endswith("." + s) for s in _SKIP_HOSTS):
            continue
        labels = [x for x in h.split(".") if x]
        if len(labels) >= 3 and labels[0] not in _GENERIC_LABELS:
            out.add(labels[0])              # panel.example-academy.test → panel
        elif len(labels) >= 2:
            out.add(labels[-2] if labels[0] in _GENERIC_LABELS or len(labels) == 2 else labels[0])
    return out


def _norm_repo(r: str) -> str:
    return str(r or "").strip().rstrip("/").split("/")[-1].lower().removesuffix(".git")


def targets_of(text: str = "", *, repos: Any = None) -> dict:
    """{repos: {short repo names}, apps: {host app labels}} of a request. PURE."""
    rs = {_norm_repo(x) for x in (repos or []) if _norm_repo(x)}
    rs |= {_norm_repo(m[1]) for m in _GH_REPO_RE.findall(text or "")}
    return {"repos": rs, "apps": _host_apps(text or "")}


def current_targets(text: str, followup: Optional[dict] = None) -> dict:
    """Target of the CURRENT request: repos of the follow-up's PRs (the thread's parent) +
    repo/host URLs in the customer's own words."""
    repos = []
    prs = (followup or {}).get("prs")
    for p in (prs.values() if isinstance(prs, dict) else []):
        m = _PR_RE.search(str((p or {}).get("pr_url") or ""))
        if m:
            repos.append(m.group(2))
    return targets_of(own_words(text), repos=repos)


def prior_targets(spec: dict) -> dict:
    prs = spec.get("_prs") if spec.get("_prs") is not None else _prs_from_analysis(spec)
    repos = [(x.repo if isinstance(x, PR) else str((x or {}).get("repo") or "")) for x in prs or []]
    return targets_of(own_words(spec.get("_raw_user_message") or spec.get("user_message") or ""), repos=repos)


def target_relation(a: dict, b: dict) -> str:
    """same | diff | unknown. diff = both sides name a target and none of them meet."""
    ar, aa = set(a.get("repos") or ()), set(a.get("apps") or ())
    br, ba = set(b.get("repos") or ()), set(b.get("apps") or ())
    if not (ar or aa) or not (br or ba):
        return "unknown"
    if (ar & br) or (aa & ba):
        return "same"
    for apps, repos in ((aa, br), (ba, ar)):        # one side's host vs the other's repo
        for app in apps:
            for repo in repos:
                if app == repo or (len(app) >= 4 and len(repo) >= 4 and (app in repo or repo in app)):
                    return "same"
    return "diff"


# ── data shapes ──────────────────────────────────────────────────────────
@dataclass
class PR:
    url: str
    repo: str
    number: int
    project_id: str = ""
    merged: Optional[bool] = None
    files: list = field(default_factory=list)       # [{"f": path, "a": +, "d": -}]
    summary: str = ""
    # prior-attempts-exact-state (2026-11-16): the PR's own state from GitHub
    state: str = ""                                  # merged | closed_unmerged | open | draft | ""
    additions: Optional[int] = None
    deletions: Optional[int] = None
    unmerged: list = field(default_factory=list)    # [{"sha", "msg"}] commits that never reached main
    unmerged_files: list = field(default_factory=list)   # [{"f", "a", "d"}] files those commits touch
    diff: str = ""                                   # short summary of those commits' added lines


@dataclass
class Attempt:
    spec_id: str
    ref: str
    state: str
    created_at: str
    requester: str = ""
    message: str = ""
    score: float = 0.0
    reasons: list = field(default_factory=list)
    outcome: str = ""             # verified | unverified | failed | not_counted | running
    prs: list = field(default_factory=list)
    gate_status: str = ""
    blockers: list = field(default_factory=list)
    redgreen: str = ""
    jev: list = field(default_factory=list)
    intent: str = ""
    followup: str = ""            # what the customer said when they came back
    followup_ref: str = ""
    acs: list = field(default_factory=list)   # what it promised (approved AC)


@dataclass
class RepeatResult:
    ordinal: int
    attempts: list
    counted: int
    unverified: int
    failed: int
    symptoms: list
    keywords: list
    followup_of: str = ""          # spec_id of the same requester's last attempt (window)
    followup_ref: str = ""
    force_repro: bool = False
    stop_ask: bool = False
    decision: str = "none"         # none | card | stop_ask
    linked: list = field(default_factory=list)  # same-topic / same-thread specs (not repeats, not counted)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


# ── pure: outcome of one prior spec ──────────────────────────────────────
def _analysis(spec: dict) -> dict:
    a = spec.get("analysis")
    if isinstance(a, str):
        try:
            import json  # noqa: PLC0415
            a = json.loads(a)
        except Exception as _swallowed:  # noqa: BLE001
            _log.debug("best_effort_swallowed", where="prior_attempts.py:166", error=type(_swallowed).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


def gate_of(spec: dict) -> tuple:
    """(gate_status, [blocker kinds], redgreen verdict, [jev verdict dicts])."""
    a = _analysis(spec)
    g = a.get("success_gate") if isinstance(a.get("success_gate"), dict) else {}
    blockers = []
    for k, v in a.items():
        if isinstance(k, str) and k.startswith("sg_blocker:") and v is not None:
            kind = (v.get("kind") if isinstance(v, dict) else None) or k.split(":")[1]
            ref = (v.get("ref") if isinstance(v, dict) else "") or ""
            blockers.append(f"{kind}" + (f"({ref})" if ref else ""))
    rg = a.get("redgreen") if isinstance(a.get("redgreen"), dict) else {}
    rgv = []
    for idx, v in sorted(rg.items(), key=lambda kv: str(kv[0])):
        if isinstance(v, dict):
            s = str(v.get("verdict") or "?")
            if v.get("detail"):
                s += f" ({v.get('detail')})"
            if v.get("old_passed") is True and v.get("new_passed") is True:
                s += " old+new both passed"
            rgv.append(f"todo{idx}: {s}")
    jev = [dict(v, ref=k.split(":", 1)[1]) for k, v in a.items()
           if isinstance(k, str) and k.startswith("jev:") and isinstance(v, dict)]
    return str(g.get("status") or ""), sorted(blockers), "; ".join(rgv)[:400], jev


def _prs_from_analysis(spec: dict) -> list:
    """PRs recorded on the spec itself (success_gate.prs + attempt_summary) —
    the fallback when enrich() did not run (no DB / GitHub)."""
    a = _analysis(spec)
    summ = a.get("attempt_summary") if isinstance(a.get("attempt_summary"), dict) else {}
    files = {str((x or {}).get("url")): list((x or {}).get("files") or [])
             for x in (summ.get("prs") or []) if isinstance(x, dict)}
    out, seen = [], set()
    urls = [(x.get("url"), x.get("project_id")) for x in
            ((a.get("success_gate") or {}).get("prs") or []) if isinstance(x, dict)]
    urls += [(u, "") for u in files]
    for url, pid in urls:
        m = _PR_RE.search(str(url or ""))
        if not m or m.group(0) in seen:
            continue
        seen.add(m.group(0))
        out.append(PR(url=str(url), repo=f"{m.group(1)}/{m.group(2)}", number=int(m.group(3)),
                      project_id=str(pid or ""),
                      merged=(None if exact_on() else (True if spec.get("merged_at") else None)),
                      files=files.get(str(url), [])))
    return out


def outcome_of(spec: dict) -> str:
    """verified | unverified | failed | not_counted | running. A 'completed'
    spec only counts as verified when its success gate is positive and no
    blocker stands — Jev false completion / a failed repair make it unverified
    whatever the state column says (the gate is the truth)."""
    st = str(spec.get("state") or "").lower()
    if st in _NOT_COUNTED:
        return "not_counted"
    if st in _RUNNING:
        return "running"
    if st in _FAILED_STATES:
        return "failed"
    gstatus, blockers, _rg, jev = gate_of(spec)
    jev_fc = any(bool(j.get("false_completion")) for j in jev)
    if st in _UNVERIFIED_STATES:
        return "unverified"
    if st in _DONE_STATES:
        a = _analysis(spec)
        g = a.get("success_gate") if isinstance(a.get("success_gate"), dict) else {}
        if blockers or jev_fc or (g and g.get("positive") is not True):
            return "unverified"
        return "verified"
    return "not_counted"


# ── pure: series selection ───────────────────────────────────────────────
def _idf(corpus: list) -> dict:
    """Tenant-local IDF over the prior corpus — a word in most of this tenant's
    specs (دوره in an LMS, report in a BI tool) carries little area meaning."""
    n = max(1, len(corpus))
    df: dict = {}
    for t in corpus:
        for w in t:
            df[w] = df.get(w, 0) + 1
    return {w: math.log((n + 1) / (c + 0.5)) for w, c in df.items()}


def _weighted_overlap(a: set, b: set, idf: dict, default: float) -> float:
    """IDF-weighted Jaccard."""
    if not a or not b:
        return 0.0
    inter = sum(idf.get(w, default) for w in a & b)
    union = sum(idf.get(w, default) for w in a | b)
    return inter / union if union else 0.0


def _parse_ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="prior_attempts.py:270", error=type(_swallowed).__name__)
        return None


def prior_paths(spec: dict) -> set:
    """Route/file segments a prior attempt touched: its message URLs, its PR
    files (recorded attempt summary / enriched), its milestone plan files."""
    segs = ts.path_segments(spec.get("user_message") or "")
    for f in spec.get("_files") or []:
        segs |= ts.path_segments(str(f))
    a = _analysis(spec)
    summ = a.get("attempt_summary") if isinstance(a.get("attempt_summary"), dict) else {}
    for pr in summ.get("prs") or []:
        for f in (pr or {}).get("files") or []:
            segs |= ts.path_segments(str((f or {}).get("f") if isinstance(f, dict) else f))
    return segs


def score_pair(message: str, cur_paths: set, prior: dict, idf: dict, default_idf: float) -> tuple:
    """(score, reasons). score in [0,1]."""
    pm = prior.get("user_message") or ""
    sim = ts.similarity(message, pm)
    wov = _weighted_overlap(ts.tokens(message), ts.tokens(pm), idf, default_idf)
    pov = ts.path_overlap(cur_paths, prior_paths(prior))
    shared_paths = len(cur_paths & prior_paths(prior))
    reasons = []
    # Blend: char-gram similarity alone over-scores long templated texts that
    # share boilerplate (project-step briefs); the tenant-IDF overlap keeps the
    # DOMAIN words decisive. Near-identical text still wins outright.
    score = sim if sim >= 0.85 else 0.5 * sim + 0.5 * wov
    if sim >= 0.45:
        reasons.append(f"text~{sim:.2f}")
    # shared generic folders (lib/features/pages) alone never make a
    # different feature of the same app a repeat — the own words must overlap too.
    route_ok = sim >= 0.3 or wov >= 0.25
    if shared_paths >= 2 and pov >= 0.6 and route_ok:
        score = max(score, 0.5 + 0.4 * pov)
        reasons.append(f"route/files {shared_paths} shared")
    return round(min(1.0, score), 3), reasons + ([f"weighted~{wov:.2f}"] if wov >= 0.35 else [])


def select_series(message: str, priors: list, *, requester: str = "",
                  now: Optional[datetime] = None, cur_paths: Optional[set] = None,
                  cur_targets: Optional[dict] = None,
                  threshold: float = 0.42, chain_threshold: float = 0.55,
                  window_days: int = WINDOW_DAYS) -> list:
    """PURE. The prior specs that are the SAME request/area as message,
    oldest first, each annotated with _score/_reasons. Direct match: score >=
    threshold; same requester inside the follow-up window lowers the bar to
    0.8 x threshold. Chain: a prior that matches an already-selected prior at >=
    chain_threshold joins (a rephrased 3rd attempt is still the series)."""
    now = now or datetime.now(timezone.utc)
    nb = True
    if nb:
        # own words only (wrapper / quoted parent request stripped) on BOTH sides
        cur_t = cur_targets if cur_targets is not None else targets_of(own_words(message))
        message = own_words(message)
        priors = [dict(p, user_message=own_words(p.get("user_message")),
                       _raw_user_message=p.get("_raw_user_message") or p.get("user_message"))
                  for p in priors or []]
        priors = [p for p in priors if target_relation(cur_t, prior_targets(p)) != "diff"]
        if not message:
            return []
    cur_paths = set(cur_paths or set()) | ts.path_segments(message)
    pool = []
    for p in priors or []:
        c = _parse_ts(p.get("created_at"))
        if c is None or (now - c).total_seconds() > window_days * 86400 or c > now:
            continue
        pool.append((c, p))
    pool.sort(key=lambda x: x[0])
    corpus = [ts.tokens(p.get("user_message") or "") for _, p in pool] + [ts.tokens(message)]
    idf = _idf(corpus)
    default_idf = math.log(len(corpus) + 1) if corpus else 1.0
    win_s = followup_window_h() * 3600
    picked: dict = {}
    for c, p in pool:
        sc, why = score_pair(message, cur_paths, p, idf, default_idf)
        same_req = bool(requester) and str(p.get("requester") or p.get("phone") or "") == requester
        bar = threshold * (0.8 if same_req and (now - c).total_seconds() <= win_s else 1.0)
        if sc >= bar:
            q = dict(p)
            q["_score"], q["_reasons"] = sc, why + (["same requester"] if same_req else [])
            q["_direct"] = True
            picked[p.get("id")] = q
    changed = True
    while changed:
        changed = False
        for c, p in pool:
            if p.get("id") in picked:
                continue
            p_paths = ts.path_segments(p.get("user_message") or "")
            for q in list(picked.values()):
                s = ts.similarity(p.get("user_message") or "", q.get("user_message") or "")
                q_paths = prior_paths(q)
                # route chaining only from a DIRECT match (depth 1) and with some
                # text overlap: a shared folder name alone must not drag in a
                # different feature of the same tenant.
                route = (bool(q.get("_direct")) and len(p_paths & q_paths) >= 2
                         and ts.path_overlap(p_paths, q_paths) >= 0.6 and s >= 0.08)
                if nb and target_relation(prior_targets(p), prior_targets(q)) == "diff":
                    continue                # never chain across repos/apps
                if s >= chain_threshold or route:
                    r = dict(p)
                    why = f"chained to {q.get('ref_code') or q.get('id')}" + (" by route/files" if route else "")
                    r["_score"], r["_reasons"] = round(max(s, 0.5 if route else 0) * 0.9, 3), [why]
                    picked[p.get("id")] = r
                    changed = True
                    break
    out = [picked[p.get("id")] for _, p in pool if p.get("id") in picked]
    return out


# ── pure: decision ───────────────────────────────────────────────────────
def decide(message: str, series: list, *, requester: str = "",
           now: Optional[datetime] = None) -> RepeatResult:
    now = now or datetime.now(timezone.utc)
    attempts: list = []
    for i, p in enumerate(series):
        gstatus, blockers, rg, jev = gate_of(p)
        nxt = series[i + 1] if i + 1 < len(series) else None
        a = Attempt(
            spec_id=str(p.get("id") or ""), ref=str(p.get("ref_code") or ""),
            state=str(p.get("state") or ""), created_at=str(p.get("created_at") or "")[:16],
            requester=str(p.get("requester") or p.get("phone") or ""),
            message=(p.get("user_message") or "")[:600], score=float(p.get("_score") or 0.0),
            reasons=list(p.get("_reasons") or []), outcome=outcome_of(p),
            prs=[asdict(x) if isinstance(x, PR) else dict(x)
                 for x in (p.get("_prs") if p.get("_prs") is not None else _prs_from_analysis(p))],
            gate_status=gstatus, blockers=blockers, redgreen=rg,
            jev=[{k: j.get(k) for k in ("ref", "false_completion", "real_work", "fc_p", "saw")
                  if k in j} for j in jev][:4],
            intent=str((_analysis(p).get("intent") or ""))[:300],
            followup=((nxt.get("user_message") or "")[:400] if nxt else (message or "")[:400]),
            followup_ref=(str(nxt.get("ref_code") or "") if nxt else "this request"),
            acs=_acs_of(p),
        )
        attempts.append(a)
    counted = [a for a in attempts if a.outcome in ("verified", "unverified", "failed", "running")]
    unverified = [a for a in counted if a.outcome == "unverified"]
    failed = [a for a in counted if a.outcome == "failed"]
    symptoms = ts.symptom_hits(message)
    kw = set()
    for a in attempts[-4:]:
        kw |= ts.tokens(a.message) & ts.tokens(message)
    followup_of = followup_ref = ""
    if requester:
        win = followup_window_h() * 3600
        for a in reversed(attempts):
            c = _parse_ts(a.created_at)
            if a.requester == requester and a.outcome != "not_counted" and c \
                    and (now - c).total_seconds() <= win:
                followup_of, followup_ref = a.spec_id, a.ref
                break
    r = RepeatResult(
        ordinal=len(counted) + 1, attempts=attempts, counted=len(counted),
        unverified=len(unverified), failed=len(failed), symptoms=symptoms,
        keywords=sorted(kw)[:8], followup_of=followup_of, followup_ref=followup_ref,
    )
    # A prior that was VERIFIED done and no symptom words = most likely a new
    # feature on top of finished work (S-RQEGCE "add an Excel download to the
    # reports section" after S-6BMMEW built the section): inject the history
    # quietly, no customer card, no forced repro. A card + repro-first only when
    # an earlier attempt did not verifiably land, the customer reports a
    # symptom, or the text is near-identical.
    bad = len(unverified) + len(failed)
    strong = any(a.score >= 0.6 and a.outcome != "not_counted" for a in attempts)
    r.force_repro = bool(bad) or bool(symptoms)
    r.stop_ask = len(unverified) >= stop_after_unverified()
    # never block / ask; repro-first only when the customer's OWN words report a symptom
    r.stop_ask = False
    r.force_repro = bool(symptoms)
    if r.stop_ask:
        r.decision = "stop_ask"
    elif counted and (bad or symptoms or strong):
        r.decision = "card"
    elif counted:
        r.decision = "inject"
    else:
        r.decision = "none"
    return r


def _acs_of(p: dict) -> list:
    """The approved acceptance criteria of a prior (requirement-ledger on; [] off)."""
    try:
        from v2 import requirement_ledger as _rl  # noqa: PLC0415
        return _rl._acs(p) if str(p.get("state") or "") in _rl._AC_STATES else []
    except Exception as e:  # noqa: BLE001
        _log.debug("prior_attempts.acs_failed", error=type(e).__name__)
        return []


def _linked_refs(text: str, series: list, *, tenant_id: str, as_of: Any = None,
                 followup: Optional[dict] = None, fetch: Any = None) -> list:
    """Same-topic / same-thread specs regardless of text similarity (ledger rules)."""
    try:
        from v2 import requirement_ledger as _rl  # noqa: PLC0415
        pids = {str((pr or {}).get("project_id") if isinstance(pr, dict) else getattr(pr, "project_id", ""))
                for p in series for pr in (p.get("_prs") or [])} - {""}
        fu = followup or {}
        lspec = {str(fu.get("parent_spec_id"))} if fu.get("parent_spec_id") else set()
        seen = {str(p.get("id")) for p in series}
        rows = (fetch or _rl.fetch_rows)(tenant_id, as_of=as_of)
        ents = _rl.select(text, rows, project_ids=pids, linked_spec_ids=lspec, shown_spec_ids=seen,
                          now=_parse_ts(as_of) if as_of else None)
        return [e["ref"] for e in ents if str(e.get("spec_id")) not in seen]
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.linked_failed", error=type(e).__name__)
        return []


# ── rendering ────────────────────────────────────────────────────────────
_STATE_AR = {"merged": "مدموج", "closed_unmerged": "مسكّر بدون دمج", "open": "مفتوح", "draft": "مسودة مفتوحة"}
_STATE_EN = {"merged": "merged", "closed_unmerged": "closed, NOT merged", "open": "open", "draft": "open draft"}


def _counts(pr: dict) -> str:
    a, d = pr.get("additions"), pr.get("deletions")
    return f" +{a}/-{d}" if isinstance(a, int) and isinstance(d, int) else ""


def _pr_label(pr: dict) -> str:
    repo = str(pr.get("repo") or "").split("/")[-1]
    st = str(pr.get("state") or "")
    if st in _STATE_AR:
        return f"{repo}#{pr.get('number')} {_STATE_AR[st]}"
    m = pr.get("merged")
    tag = " مدموج" if m is True else (" مفتوح" if m is False else "")
    return f"{repo}#{pr.get('number')}{tag}"


def _pr_label_en(pr: dict) -> str:
    repo = str(pr.get("repo") or "").split("/")[-1]
    st = str(pr.get("state") or "")
    if st in _STATE_EN:
        c = _counts(pr)
        return f"{repo}#{pr.get('number')} ({_STATE_EN[st]}{',' + c if c else ''})"
    m = pr.get("merged")
    return f"{repo}#{pr.get('number')}" + (" (merged)" if m is True else " (open)" if m is False else "")


def render_card(r: RepeatResult, lang: str = "ar") -> str:
    """The customer-facing repeat card (posted BEFORE planning). '' when no
    counted prior attempt exists."""
    return ""


def _files_line(pr: dict, cap: int = 8) -> str:
    fs = pr.get("files") or []
    out = []
    for f in fs[:cap]:
        if isinstance(f, dict) and f.get("a") is None and f.get("d") is None and exact_on():
            out.append(str(f.get("f")))   # counts unknown: no «+?/-?» noise
        elif isinstance(f, dict):
            out.append(f"{f.get('f')} (+{f.get('a', '?')}/-{f.get('d', '?')})")
        else:
            out.append(str(f))
    more = f" … +{len(fs) - cap} more" if len(fs) > cap else ""
    return ", ".join(out) + more


def render_prompt_block(r: Optional[RepeatResult], *, max_chars: int = 6000) -> str:
    """The PRIOR_ATTEMPTS block for spec_gen (English for the model; customer
    text quoted verbatim). '' when there is no counted prior attempt."""
    if not r or r.counted < 1:
        return ""
    lines = [
        f"PRIOR_ATTEMPTS — this request is attempt #{r.ordinal} on the SAME area "
        f"({r.counted} earlier attempt(s): {r.unverified} unverified, {r.failed} failed). "
        "This is authoritative history from Squad's own records:",
    ]
    for i, a in enumerate([a for a in r.attempts if a.outcome != "not_counted"], 1):
        lines.append(f"{i}. {a.ref} ({a.created_at} UTC, state={a.state}, outcome={a.outcome})")
        lines.append(f"   request: «{a.message[:300]}»")
        if a.intent:
            lines.append(f"   what it set out to do: {a.intent[:260]}")
        for p in a.prs[:4]:
            fl = _files_line(p)
            lines.append(f"   PR {_pr_label_en(p)}" + (f" — files: {fl}" if fl else "")
                         + (f" — {p.get('summary')[:200]}" if p.get("summary") else ""))
            um = unmerged_lines(p, "      ")
            lines += um
            max_chars += sum(len(x) + 1 for x in um)   # carried-forward work rides on top of the budget
        ver = []
        if a.gate_status:
            ver.append(f"success gate {a.gate_status}")
        if a.blockers:
            ver.append("blockers: " + ", ".join(a.blockers[:4]))
        if a.redgreen:
            ver.append("red/green: " + a.redgreen[:200])
        for j in a.jev[:2]:
            if j.get("false_completion"):
                ver.append(f"Jev false_completion on {j.get('ref')}")
        if ver:
            lines.append("   verification: " + "; ".join(ver))
        if a.acs:
            lines.append("   acceptance it promised: " + " | ".join(f"«{x}»" for x in a.acs))
        if a.followup:
            lines.append(f"   the customer came back ({a.followup_ref}) with: «{a.followup[:300]}»")
    if r.linked:
        lines.append("Linked earlier requests on this topic (not repeats; their owner constraints are in "
                     "STANDING REQUIREMENTS): " + ", ".join(r.linked[:8]))
    keep = unmerged_section(r)   # on top of max_chars, never clipped: finished fixes on closed, unmerged PRs
    if keep:
        lines.append(keep)
    if r.decision == "inject":
        lines[0] = (f"PRIOR_WORK — {r.counted} earlier VERIFIED spec(s) touched this same area. "
                    "Build on them; do not redo or contradict what they shipped:")
        return _clip_keep("\n".join(lines), max_chars, keep)
    if not r.force_repro:
        lines[0] = (f"PRIOR_ATTEMPTS — {r.counted} earlier attempt(s) on this SAME request/area "
                    f"({r.unverified} unverified, {r.failed} failed). Authoritative history from Squad's "
                    "own records — learn from what they shipped and where they stopped; do not redo or "
                    "contradict their changes, and continue from the current state:")
        return _clip_keep("\n".join(lines), max_chars, keep)
    repro = ("a live probe of the real route, the customer's logs, or — only when the customer asked "
             "for tests — a test that is RED on the current main")
    lines += [
        "RULES FOR THIS ATTEMPT:",
        "- The attempts above did NOT fix it for the customer. Do NOT re-apply any of their hypotheses "
        "or re-do their changes; state explicitly what NEW evidence makes this attempt different.",
        f"- REPRODUCE FIRST: the first todo must reproduce the reported symptom ({repro}) and confirm the "
        "root cause before any fix. If it cannot be reproduced, say so and ask — do not guess.",
        "- Keep the change minimal; no unrequested features or new inputs.",
    ]
    if r.symptoms:
        lines.append("- Reported symptom words: " + ", ".join(f"«{s}»" for s in r.symptoms))
    txt = "\n".join(lines)
    if keep:
        return _clip_keep(txt, max_chars, keep)
    return txt if len(txt) <= max_chars else txt[:max_chars - 20] + "\n… (truncated)"


def _clip_keep(txt: str, max_chars: int, keep: str) -> str:
    """PURE. Clip the block to max_chars (a budget that already excludes the protected
    section) but always keep the unmerged-work section whole."""
    if not keep or keep not in txt:
        return txt[:max_chars]
    head, _, rest = txt.partition(keep)
    other = head + rest
    if len(other) <= max_chars:
        return txt
    if len(head) > max_chars:
        return head[:max_chars - 20] + "\n… (truncated)\n" + keep
    return head + keep + rest[:max(0, max_chars - len(head) - 20)] + "\n… (truncated)"


UNMERGED_HEAD = "UNMERGED WORK AVAILABLE"


def unmerged_lines(pr: dict, indent: str = "   ") -> list:
    """PURE. The carry-forward lines of ONE closed, never-merged PR with commits."""
    um = (pr.get("unmerged") or []) if isinstance(pr, dict) else []
    if not um or str(pr.get("state") or "") != "closed_unmerged":
        return []
    cs = ", ".join(f"{c.get('sha')} «{str(c.get('msg') or '')[:90]}»" for c in um[:4])
    out = [f"{indent}UNMERGED WORK on this closed PR (never reached main — reuse it if it still fits: "
           f"cherry-pick or re-apply): commits {cs}"]
    fl = _files_line({"files": pr.get("unmerged_files") or []}, cap=6)
    if fl:
        out.append(f"{indent}  files: {fl}")
    if pr.get("diff"):
        out.append(f"{indent}  diff: {str(pr.get('diff'))[:600]}")
    return out


def unmerged_section(r: Any) -> str:
    """PURE. Finished work on closed, never-merged PRs of NOT-counted attempts
    (cancelled / rejected requests are not repeats, but their commits may hold the
    fix — S-X9K2K1 / v1#100 d06d1b9a, forensic 2026-11-15). '' when none."""
    out: list = []
    for a in (getattr(r, "attempts", None) or []):
        if getattr(a, "outcome", "") != "not_counted":
            continue
        for p in (a.prs or [])[:4]:
            ls = unmerged_lines(p, "   ")
            if ls:
                out.append(f"- {a.ref} ({a.created_at} UTC, state={a.state}): PR {_pr_label_en(p)}")
                out += ls
    if not out:
        return ""
    return "\n".join([UNMERGED_HEAD + " — earlier related requests that were cancelled/rejected left "
                      "finished commits on PRs that were closed without merging:"] + out)[:2200]


def _from_session(session_or_data: Any) -> Optional[dict]:
    d = session_or_data or {}
    if isinstance(d, dict) and "data" in d and isinstance(d.get("data"), dict):
        d = d["data"]
    v = d.get(SESSION_KEY) if isinstance(d, dict) else None
    return v if isinstance(v, dict) and int(v.get("counted") or 0) >= 1 else None


def planner_block(session_or_data: Any) -> str:
    """Planner-context block (from the persisted session record)."""
    v = _from_session(session_or_data)
    if not v:
        return ""
    blk = str(v.get("prompt_block") or "")
    i = blk.find(UNMERGED_HEAD)
    keep = blk[i:].split("\nRULES FOR THIS ATTEMPT")[0] if i >= 0 else ""
    return ("## Prior attempts on this same request (do NOT repeat them)\n" + _clip_keep(blk, 4000, keep)) if blk else ""


def executor_block(session_or_data: Any) -> list:
    """Compact executor brief lines (list of lines for the task parts)."""
    v = _from_session(session_or_data)
    if not v:
        return []
    refs = [f"{a.get('ref')} ({', '.join(_pr_label_en(p) for p in a.get('prs') or []) or 'no PR'}; {a.get('outcome')})"
            for a in (v.get("attempts") or []) if a.get("outcome") != "not_counted"]
    if not v.get("force_repro"):
        return ["## Prior attempts on this same request (history)",
                "Earlier attempts: " + "; ".join(refs[-5:]) + ".",
                "Do not redo their changes; continue from the current state.", ""]
    return ["## Prior attempts (same request — they did NOT fix it)",
            "Earlier attempts: " + "; ".join(refs[-5:]) + ".",
            "Do not redo their changes. Reproduce the reported symptom first and fix the confirmed cause "
            "only; if the plan's premise contradicts what you find in the code, stop and report it.", ""]


def spec_gen_hint(discovery: Optional[dict]) -> str:
    """For spec_generator: the persisted block off the discovery dict."""
    v = _from_session(discovery)
    return str(v.get("prompt_block") or "") if v else ""


# ── I/O ──────────────────────────────────────────────────────────────────
def fetch_priors(tenant_id: str, *, exclude_session: str = "", as_of: Any = None,
                 limit: int = 120) -> list:
    """The tenant's specs of the last WINDOW_DAYS created before as_of (all
    states). RLS: specs is tenant-scoped by the explicit WHERE. Never raises."""
    if not tenant_id:
        return []
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT s.id, s.ref_code, s.session_id, s.tenant_id, s.phone, "
                "COALESCE(NULLIF(s.assignee_user_id,''), s.phone) AS requester, s.channel, "
                "s.user_message, s.state, s.created_at, s.merged_at, s.analysis, s.acceptance_criteria "
                "FROM specs s WHERE s.tenant_id = %s AND s.session_id IS DISTINCT FROM %s "
                "AND s.initiative_id IS NULL "
                "AND s.created_at < COALESCE(%s::timestamptz, now()) "
                "AND s.created_at > COALESCE(%s::timestamptz, now()) - make_interval(days => %s) "
                "ORDER BY s.created_at DESC LIMIT %s",
                (tenant_id, exclude_session or "", as_of, as_of, WINDOW_DAYS, limit))
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.fetch_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return []


def _milestone_prs(spec_id: str) -> list:
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT DISTINCT m.pr_url, m.project_id FROM milestones m JOIN todos t ON t.id = m.todo_id "
                "WHERE t.spec_id = %s AND COALESCE(m.pr_url,'') <> ''", (spec_id,))
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        _log.debug("prior_attempts.ms_failed", error=type(e).__name__)
        return []


def _ws_files(pr_url: str) -> list:
    """files_changed recorded in workspace_memory for this PR (when written)."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute("SELECT files_changed FROM workspace_memory WHERE pr_url = %s "
                        "ORDER BY created_at DESC LIMIT 3", (pr_url,))
            out = []
            for r in cur.fetchall() or []:
                fc = r.get("files_changed") if hasattr(r, "get") else r[0]
                if isinstance(fc, list):
                    out += [str(x) for x in fc]
            return list(dict.fromkeys(out))[:40]
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="prior_attempts.py:636", error=type(_swallowed).__name__)
        return []


async def _github_files(tenant_id: str, repo: str, number: int, timeout: float = 5.0) -> list:
    """[{f,a,d}] from GitHub GET /pulls/N/files (read-only). [] on any failure."""
    try:
        import httpx  # noqa: PLC0415

        from api.github_app import get_token_for_tenant  # noqa: PLC0415
        tok = await get_token_for_tenant(tenant_id, repo) or ""
        if not tok:
            return []
        async with httpx.AsyncClient(timeout=timeout) as cl:
            r = await cl.get(f"https://api.github.com/repos/{repo}/pulls/{number}/files",
                             params={"per_page": 60},
                             headers={"Authorization": f"Bearer {tok}",
                                      "Accept": "application/vnd.github+json"})
            if r.status_code != 200:
                return []
            return [{"f": x.get("filename"), "a": x.get("additions"), "d": x.get("deletions")}
                    for x in (r.json() or []) if isinstance(x, dict)][:60]
    except Exception as e:  # noqa: BLE001
        _log.debug("prior_attempts.gh_files_failed", error=type(e).__name__)
        return []


def pr_state(meta: Any) -> str:
    """PURE. GitHub /pulls/N → merged | closed_unmerged | open | draft | ''."""
    if not isinstance(meta, dict) or not meta.get("state"):
        return ""
    if meta.get("merged") or meta.get("merged_at"):
        return "merged"
    if meta.get("state") == "closed":
        return "closed_unmerged"
    return "draft" if meta.get("draft") else "open"


async def _gh_json(tenant_id: str, repo: str, path: str, params: Optional[dict] = None,
                   timeout: float = 5.0) -> Any:
    """GET https://api.github.com/repos/<repo><path> with the tenant's installation
    token (read-only). None on any failure."""
    try:
        import httpx  # noqa: PLC0415

        from api.github_app import get_token_for_tenant  # noqa: PLC0415
        tok = await get_token_for_tenant(tenant_id, repo) or ""
        if not tok:
            return None
        async with httpx.AsyncClient(timeout=timeout) as cl:
            r = await cl.get(f"https://api.github.com/repos/{repo}{path}", params=params or {},
                             headers={"Authorization": f"Bearer {tok}",
                                      "Accept": "application/vnd.github+json"})
            return r.json() if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        _log.debug("prior_attempts.gh_failed", error=type(e).__name__)
        return None


def _diff_summary(files: list, cap: int = 600) -> str:
    """PURE. A short summary of a commit's added lines per file."""
    parts: list = []
    for f in files or []:
        if not isinstance(f, dict):
            continue
        added = [ln[1:].strip() for ln in str(f.get("patch") or "").splitlines()
                 if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip()]
        if added:
            parts.append(f"{str(f.get('filename') or f.get('f') or '').split('/')[-1]}: "
                         + " | ".join(added[:4])[:180])
    return " ;; ".join(parts)[:cap]


async def apply_exact_state(prs: list, *, tenant_id: str, gh: Any = None, budget: int = 16) -> int:
    """set state / merged / +- counts of each PR from
    GitHub (concurrently, <= budget calls). Returns calls used. Never raises."""
    try:
        gh = gh or _gh_json
        todo = [p for p in prs if isinstance(p, PR) and not p.state][:max(0, budget)]
        if not todo:
            return 0
        import asyncio  # noqa: PLC0415
        metas = await asyncio.gather(*(gh(tenant_id, p.repo, f"/pulls/{p.number}") for p in todo),
                                     return_exceptions=True)
        for p, m in zip(todo, metas):
            st = pr_state(m) if isinstance(m, dict) else ""
            if st:
                p.state, p.merged = st, (st == "merged")
                p.additions = m.get("additions") if isinstance(m.get("additions"), int) else None
                p.deletions = m.get("deletions") if isinstance(m.get("deletions"), int) else None
        return len(todo)
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.exact_state_failed", error=type(e).__name__)
        return 0


async def carry_unmerged(series: list, *, tenant_id: str, gh: Any = None, budget: int = 14) -> int:
    """for every closed, never-merged PR of the series,
    the commits that never reached main (minus the commits of the merged PRs of the
    same repo in the series) + the files they touch + a short diff summary. Never raises."""
    try:
        gh = gh or _gh_json
        prs = [pr for p in series or [] for pr in (p.get("_prs") or []) if isinstance(pr, PR)]
        closed = [pr for pr in prs if pr.state == "closed_unmerged"]
        if not closed:
            return 0
        used = 0
        merged_shas: dict = {}
        for pr in prs:
            if pr.state == "merged" and any(c.repo == pr.repo for c in closed) and used < budget:
                used += 1
                cs = await gh(tenant_id, pr.repo, f"/pulls/{pr.number}/commits", {"per_page": 100}) or []
                merged_shas.setdefault(pr.repo, set()).update(
                    str(c.get("sha") or "")[:8] for c in cs if isinstance(c, dict))
        for pr in closed:
            if used >= budget:
                break
            used += 1
            cs = await gh(tenant_id, pr.repo, f"/pulls/{pr.number}/commits", {"per_page": 100}) or []
            mine = [{"sha": str(c.get("sha") or "")[:8],
                     "msg": str((c.get("commit") or {}).get("message") or "").split("\n")[0][:120]}
                    for c in cs if isinstance(c, dict) and c.get("sha")]
            pr.unmerged = [c for c in mine if c["sha"] not in merged_shas.get(pr.repo, set())][:8]
            files: dict = {}
            diffs: list = []
            for c in pr.unmerged[:3]:
                if used >= budget:
                    break
                used += 1
                full = await gh(tenant_id, pr.repo, f"/commits/{c['sha']}") or {}
                fs = [f for f in (full.get("files") or []) if isinstance(f, dict)]
                for f in fs:
                    e = files.setdefault(f.get("filename"), {"f": f.get("filename"), "a": 0, "d": 0})
                    e["a"] += int(f.get("additions") or 0)
                    e["d"] += int(f.get("deletions") or 0)
                diffs.append(_diff_summary(fs, 300))
            pr.unmerged_files = list(files.values())[:12]
            pr.diff = " ;; ".join(d for d in diffs if d)[:600]
        return used
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.carry_failed", error=type(e).__name__)
        return 0


async def enrich(series: list, *, tenant_id: str, use_github: bool = True,
                 max_github: int = 8, gh: Any = None) -> list:
    """Attach _prs (PR objects with merged flag + files) to each selected prior."""
    budget = max_github
    exact = exact_on(tenant_id)
    for p in series:
        a = _analysis(p)
        summ = a.get("attempt_summary") if isinstance(a.get("attempt_summary"), dict) else {}
        recorded = {str((x or {}).get("url")): x for x in (summ.get("prs") or []) if isinstance(x, dict)}
        urls = [(r.get("pr_url"), r.get("project_id")) for r in _milestone_prs(str(p.get("id")))]
        g = a.get("success_gate") if isinstance(a.get("success_gate"), dict) else {}
        for x in g.get("prs") or []:
            if isinstance(x, dict) and x.get("url"):
                urls.append((x.get("url"), x.get("project_id")))
        prs, seen = [], set()
        for url, pid in urls:
            m = _PR_RE.search(str(url or ""))
            if not m or m.group(0) in seen:
                continue
            seen.add(m.group(0))
            pr = PR(url=str(url), repo=f"{m.group(1)}/{m.group(2)}", number=int(m.group(3)),
                    project_id=str(pid or ""),
                    merged=(None if exact else (True if p.get("merged_at") else None)))
            rec = recorded.get(str(url)) or {}
            pr.files = list(rec.get("files") or []) or [{"f": f} for f in _ws_files(str(url))]
            pr.summary = str(rec.get("summary") or "")[:300]
            if use_github and budget > 0 and (not pr.files or (exact and all(
                    isinstance(f, dict) and f.get("a") is None for f in pr.files))):
                budget -= 1
                pr.files = (await _github_files(tenant_id, pr.repo, pr.number)) or pr.files
            prs.append(pr)
        if exact and use_github:
            await apply_exact_state(prs, tenant_id=tenant_id, gh=gh)
        p["_prs"] = prs
        p["_files"] = [f.get("f") if isinstance(f, dict) else f for pr in prs for f in pr.files]
    return series


def record_attempt_summary(spec_id: str, ms_results: list) -> bool:
    """Finalize hook: persist per-PR file lists so the NEXT attempt reads them
    without GitHub. analysis['attempt_summary'] = {prs:[{url, project_id, files,
    summary}], at}. Never raises."""
    try:
        if not spec_id:
            return False
        prs: dict = {}
        for r in ms_results or []:
            if not isinstance(r, dict):
                continue
            url = str(r.get("pr_url") or "").strip()
            if not url:
                continue
            e = prs.setdefault(url, {"url": url, "project_id": r.get("project_id") or "",
                                     "files": [], "summary": ""})
            for f in r.get("files_changed") or []:
                if f and f not in [x.get("f") for x in e["files"]]:
                    e["files"].append({"f": str(f)})
            if not e["summary"]:
                e["summary"] = str(r.get("customer_summary") or r.get("title") or "")[:300]
        if not prs:
            return False
        from v2.spec import update_spec  # noqa: PLC0415
        update_spec(spec_id, analysis={"attempt_summary": {
            "prs": list(prs.values())[:12], "at": datetime.now(timezone.utc).isoformat()}})
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.summary_failed", error=type(e).__name__)
        return False


def compact(r: RepeatResult, *, card: str, block: str) -> dict:
    d = r.to_dict()
    d["card"] = card
    d["prompt_block"] = block
    d["at"] = datetime.now(timezone.utc).isoformat()
    return d


async def run(*, tenant_id: str, sid: str, text: str, requester: str = "",
              cur_paths: Optional[set] = None, as_of: Any = None, lang: str = "ar",
              use_github: bool = True, followup: Optional[dict] = None) -> tuple:
    """fetch → select → enrich → decide → render. Returns (RepeatResult|None,
    card, prompt_block). Never raises."""
    try:
        now = _parse_ts(as_of) if as_of else datetime.now(timezone.utc)
        priors = fetch_priors(tenant_id, exclude_session=sid, as_of=as_of)
        tg = current_targets(text, followup)
        if tg is not None:
            text = own_words(text)          # the customer's own words only
        # First pass on text only (cheap); enrich candidates + borderline priors
        # sharing route segments so file overlap can pull rephrased attempts in.
        series = select_series(text, priors, requester=requester, now=now, cur_paths=cur_paths,
                               cur_targets=tg)
        cand_ids = {p.get("id") for p in series}
        cur = set(cur_paths or set()) | ts.path_segments(text)
        if cur:
            extra = [p for p in priors if p.get("id") not in cand_ids
                     and ts.similarity(text, p.get("user_message") or "") >= 0.08]
            await enrich(extra[:10], tenant_id=tenant_id, use_github=use_github, max_github=6)
        await enrich([p for p in priors if p.get("id") in cand_ids], tenant_id=tenant_id,
                     use_github=use_github)
        series = select_series(text, priors, requester=requester, now=now, cur_paths=cur_paths,
                               cur_targets=tg)
        await enrich([p for p in series if "_prs" not in p], tenant_id=tenant_id, use_github=use_github)
        if use_github and exact_on(tenant_id):   # closed, never-merged fixes carried forward
            await carry_unmerged(series, tenant_id=tenant_id)
        r = decide(text, series, requester=requester, now=now)
        r.linked = _linked_refs(text, series, tenant_id=tenant_id, as_of=as_of, followup=followup)
        card = render_card(r, lang)
        block = render_prompt_block(r)
        return r, card, block
    except Exception as e:  # noqa: BLE001
        _log.warning("prior_attempts.run_failed", sid=(sid or "")[:12],
                     error=f"{type(e).__name__}: {str(e)[:160]}")
        return None, "", ""
