"""initiatives/discovery.py — the DISCOVERY stage of a project (2026-10-31).

Owner (Alex, 2026-10-31), after the Acme Funnels forensics (§5.1: wrong
problem framing at kickoff — 2-3 kickoff questions, then straight to
architecture and plan; no product understanding, no market look, no
product-level gap against what already exists, no phasing):

    big / ambiguous project  ->  Discovery  ->  Product Brief  ->  approved
                             ->  Architecture + Plan for PHASE 1 ONLY (citing the
                                 brief's acceptance criteria) -> build -> demo ->
                                 the next phase only on the owner's confirmation

Where it sits: right after the project sheet is approved (store.decide_charter).
A project the classifier calls big (new product area, "like X" / named
competitors, vague scope, several repos, a new build) gets status 'discovery'
(alembic 108) instead of going on to the inventory / the plan; the path it
would have taken is kept (state.deferred) and taken when the brief is approved
or Discovery is skipped. Small tasks never enter it; "/project ... --quick" or
the «⏭️ تخطّى الاستكشاف» button skip it.

The stage, one job step at a time (durable job "initiative.discovery",
initiatives/discovery_flow.py):
  intent     what the sheet + kickoff already say (LLM extraction); the slots
             still missing (who is the user, the job to be done, must-haves,
             references) become ONE card each (question_queue — one at a time)
  research   named competitors + 2-3 found ones (Brave search), their pages
             (web_fetch, SSRF-guarded), a feature matrix with sources
             (initiatives/discovery_research.py)
  inventory  per matrix feature, what already exists in the linked repos at
             PRODUCT level (screens / APIs / data, works · partial · missing,
             evidence paths) from Squad's own code index (start_check.atlas_rows)
  brief      the Product Brief (schema below, validated, versioned) + its key
             decisions as cards (1️⃣ / 2️⃣ / 3️⃣ / ✏️ / ❓) + the brief card
             (✅ اعتمد / ✏️ عدّل / ❓ سؤال) with a link to the full brief in the
             portal (Brief tab: matrix, gap, phases, wireframes)

Gates: the plan is never drafted / approved while Discovery is open
(gates.draft_plan, gates.approve), a project-step claim refuses while the
project is in 'discovery' (gate_guard.CLAIM_BLOCKED_SQL) and the brief card is
a PROPOSED decision (every open decision already blocks steps and PRs).

Cost guard: every LLM call runs in project_scope(stage "discovery") (costs rows),
Brave queries are counted (SQ_DISCOVERY_BRAVE_MICROS each); before each step
the spent total is compared with the cap (SQ_DISCOVERY_BUDGET_CENTS, default
300 = 3 USD) — over it, research stops and the brief is written from what is
known (said on the brief). Cost per step is kept on the state + logged.

Flag project-discovery off | shadow | on (feature_flags tenant > env):
default ON for every tenant since 2026-11-09 (flagship3, Alex 11:22 — was: internal
tenants on, everyone else shadow); rollback per tenant = a feature_flags row
(shadow / off), globally = env. The cost cap SQ_DISCOVERY_BUDGET_CENTS stays 300.

This module = flag, classifier, state, brief schema, gap, plan binding, cost
guard (PURE helpers are unit-tested: tests/test_project_discovery_2026_10_31.py).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from initiatives import defect_brief
from observability.logging import get_logger

log = get_logger(__name__)

MODES = ("off", "shadow", "on")
# tenants Discovery is on for by default (none in squad-core: the hosted service listed its own here)
INTERNAL_TENANTS: tuple = ()
JOB = "initiative.discovery"
STATUS = "discovery"
SUBJECT = "discovery"           # decision_log.subject_kind of every Discovery card
BRIEF_DTYPE = "scope_change"    # the brief approval (business, A = the owner)
BRIEF_SOURCE = "discovery:brief"
PHASE_SOURCE = "discovery:phase"
INTENT_SLOTS = ("users", "job", "must_haves", "references")
OPEN_STAGES = ("intent", "research", "inventory", "brief", "decisions", "review")
DONE_STAGES = ("approved", "skipped")
QUICK_RX = re.compile(r"(?:^|\s)(--quick|—quick|#quick)(?=\s|$)", re.I)
SKIP_WORDS_RX = re.compile(r"(تخط[ىّي]+\s*الاستكشاف|بلا\s*استكشاف|skip\s+discovery|no\s+discovery)",
                           re.I)
STATE_KEY = "discovery"         # charter_json key


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, "") or default))
    except ValueError as e:
        log.warning("discovery_env_bad_number", name=name, error=str(e)[:80])
        return default


# ── flag ────────────────────────────────────────────────────────────────

def _norm(raw) -> str:
    v = str(raw or "").strip().lower()
    if v in MODES:
        return v
    if v in ("true", "1", "yes", "enabled"):
        return "on"
    if v in ("false", "0", "no", "disabled"):
        return "off"
    return ""


def internal_tenants() -> tuple:
    extra = [x.strip() for x in (os.getenv("SQ_PROJECT_DISCOVERY_TENANTS", "") or "").split(",")
             if x.strip()]
    return INTERNAL_TENANTS + tuple(extra)


DEFAULT_MODE = "on"   # flagship3 2026-11-09: customer tenants too


def mode(tenant_id: str = "") -> str:
    """off | shadow | on. feature_flags (tenant > global) → internal tenants on →
    → on (DEFAULT_MODE). Never raises."""
    resolved = ""
    if tenant_id:
        try:
            resolved = _norm("")
        except Exception as e:  # noqa: BLE001 — flag store down → defaults
            log.debug("discovery_flag_read_failed", error=str(e)[:120])
    if resolved:
        return resolved
    if tenant_id and tenant_id in internal_tenants():
        return "on"
    return _norm("") or DEFAULT_MODE


def is_on(tenant_id: str) -> bool:
    return mode(tenant_id) == "on"


# ── classifier (PURE) ───────────────────────────────────────────────────

KNOWN_PRODUCTS = (
    "clickfunnels", "gohighlevel", "highlevel", "calendly", "cal.com", "acuity", "shopify",
    "notion", "trello", "jira", "salesforce", "hubspot", "teachable", "kajabi", "thinkific",
    "zapier", "mailchimp", "typeform", "airtable", "canva", "figma", "zoom", "udemy",
    "moodle", "wordpress", "wix", "webflow", "intercom", "zendesk", "monday.com", "asana",
    "systeme.io", "kartra", "leadpages", "unbounce", "podia", "skool", "gumroad", "substack",
    "odoo", "zoho", "freshdesk", "pipedrive", "activecampaign", "convertkit", "simplybook",
    "setmore", "booksy", "doodle", "eventbrite", "coursera", "google classroom",
)
_LIKE_RX = re.compile(
    r"(\blike\s+[A-Z0-9][\w.\-]+|\bsimilar\s+to\b|\bclone\s+of\b|\balternative\s+to\b|"
    r"\bsame\s+as\b|\binspired\s+by\b|(?:^|\s)(?:مثل|متل|زي|زيّ|شبه|على\s+غرار|"
    r"شبيه|نسخة\s+من|بديل)\s+(?!ما(?:\s|$)|ما\b)\S+)", re.I)   # «متل ما قلت» = "as I said"
_AREA_RX = re.compile(
    r"\b(platform|system|builder|marketplace|crm|module|portal|dashboard|suite|engine|"
    r"saas|application|funnels?|booking|scheduling|lms|automation|"
    r"workflow|e-?commerce|store|billing)\b|(منص[ةه]|نظام|منشئ|سوق|بوابة|تطبيق|لوحة|"
    r"حجوزات|حجز|مواعيد|متجر|أتمتة|فانل|قمع)", re.I)
_VAGUE_RX = re.compile(
    r"\b(full|complete|end[- ]to[- ]end|everything|all[- ]in[- ]one|whole|entire|from scratch|"
    r"etc)\b|(كامل|متكامل|كل\s*شي|كلشي|من\s*الصفر|الخ|إلخ|وهيك)", re.I)
_SMALL_RX = re.compile(
    r"\b(fix|bug|typo|rename|colou?r|label|tooltip|padding|margin|button|copy|"
    r"one field|a field|hotfix|minor|tweak|bump|upgrade|refactor)\b|"
    r"(صل[ّ]?ح|خطأ|غلط|غي[ّ]?ر\s+(?:لون|نص|اسم)|زر|لون|حقل|بسيط|تعديل\s+بسيط)", re.I)


def has_quick(text: str) -> bool:
    s = text or ""
    return bool(QUICK_RX.search(s) or SKIP_WORDS_RX.search(s))


def strip_quick(text: str) -> tuple:
    """('text without the --quick flag', quick?). PURE."""
    s = text or ""
    q = bool(QUICK_RX.search(s))
    return ((" ".join(QUICK_RX.sub(" ", s).split()) if "\n" not in s
             else QUICK_RX.sub(" ", s).strip()) if q else s), q


def named_products(text: str) -> list:
    low = (text or "").lower()
    out: list = []
    for p in KNOWN_PRODUCTS:
        if re.search(r"(?<![\w.])" + re.escape(p) + r"(?![\w])", low) and p not in out:
            out.append(p)
    # a product named right after "like" (capitalised word)
    for m in re.finditer(r"\b(?:like|similar to|alternative to|clone of)\s+([A-Z][\w.\-]{2,30})",
                         text or ""):
        w = m.group(1).lower().rstrip(".")
        if w not in out and w not in ("the", "this", "that", "our", "your"):
            out.append(w)
    return out


def classify(texts: Iterable[str], *, repos: int = 0, kind: str = "") -> dict:
    """Is this project big / ambiguous enough for Discovery? PURE.
    {run, score, reasons, quick, products, threshold}."""
    text = "\n".join(t for t in texts if t)
    out: dict = {"run": False, "score": 0, "reasons": [], "quick": False, "products": [],
                 "threshold": 3}
    if has_quick(text):
        out.update(quick=True, reasons=["quick"])
        return out
    score, reasons = 0, []
    prods = named_products(text)
    out["products"] = prods
    if prods or _LIKE_RX.search(text):
        score += 2
        reasons.append("competitor_reference")
    if _AREA_RX.search(text):
        score += 1
        reasons.append("new_product_area")
    words = len(re.findall(r"\w+", text))
    if _VAGUE_RX.search(text) or (words < 30 and not re.search(r"\d", text)):
        score += 1
        reasons.append("vague_scope")
    if _VAGUE_RX.search(text) and _AREA_RX.search(text):
        score += 1          # "a complete X platform" / "نظام متكامل" — a whole product
        reasons.append("whole_product")
    if repos >= 2:
        score += 1
        reasons.append("multi_repo")
    if kind == "new":
        score += 1
        reasons.append("new_build")
    if _SMALL_RX.search(text) and not prods:
        score -= 3
        reasons.append("small_task")
    out.update(score=score, reasons=reasons, run=score >= 3)
    return out


# ── state (charter_json.discovery) ──────────────────────────────────────

def state_of(ini: Optional[dict]) -> dict:
    cj = (ini or {}).get("charter_json") or {}
    st = cj.get(STATE_KEY) if isinstance(cj, dict) else None
    return dict(st) if isinstance(st, dict) else {}


def is_open(st: dict) -> bool:
    """Discovery is running / waiting (the plan and the build must wait)."""
    return bool(st) and st.get("required") is True and st.get("stage") not in DONE_STAGES


def blocks_plan(ini: Optional[dict]) -> bool:
    """PURE on the row: the plan may not be drafted / approved."""
    if (ini or {}).get("status") == STATUS:
        return True
    return is_open(state_of(ini))


def _db():
    import db  # noqa: PLC0415
    return db


def save_state(tenant_id: str, iid: str, st: dict) -> None:
    from initiatives import store  # noqa: PLC0415
    st = dict(st)
    st["updated_at"] = now_iso()
    store.save_charter_key(tenant_id, iid, STATE_KEY, st)


def load(tenant_id: str, iid: str) -> tuple:
    from initiatives import store  # noqa: PLC0415
    ini = store.get(tenant_id, iid) or {}
    return ini, state_of(ini)


def current_brief(st: dict) -> dict:
    briefs = st.get("briefs") or []
    return dict(briefs[-1]) if briefs else {}


def approved_brief(st: dict) -> dict:
    v = st.get("approved_version")
    for b in reversed(st.get("briefs") or []):
        if v and b.get("version") == v:
            return dict(b)
    return {}


def kickoff_texts(ini: dict) -> list:
    """The request in the customer's words: name, goal, the sheet, the kickoff turns."""
    cj = ini.get("charter_json") or {}
    versions = cj.get("versions") or []
    ch = versions[-1] if versions else {}
    ks = cj.get("kickoff") or {}
    out = [ini.get("name") or "", ini.get("goal") or "", ini.get("description") or "",
           str(ch.get("goal") or ""), " ".join(str(x) for x in ch.get("scope_in") or []),
           " ".join(str(x) for x in ch.get("scope_out") or [])]
    out += [str(t.get("text") or "") for t in ks.get("turns") or [] if t.get("role") == "user"][:6]
    return [x for x in out if x and x.strip()]


def project_lang(ini: dict) -> str:
    try:
        from initiatives.architecture import project_lang as _pl  # noqa: PLC0415
        return _pl(ini) or "en"
    except Exception as e:   # noqa: BLE001
        log.debug("discovery_lang_failed", error=str(e)[:120])
        return ((ini.get("charter_json") or {}).get("kickoff") or {}).get("lang") or "en"


def portal_link(iid: str) -> str:
    base = __import__("branding").admin_url()
    return f"{base}/projects/{iid}#brief"


# ── brief schema (PURE) ─────────────────────────────────────────────────

STATUS_VALUES = ("works", "partial", "missing")
MATRIX_VALUES = ("yes", "partial", "no", "unknown")
_MEASURE_RX = re.compile(r"\d|%|٪|\bseconds?\b|\bminutes?\b|ثاني|دقيق|خلال|within|under|less than|"
                         r"at least|≤|<|>|≥", re.I)


def _s(v: Any, n: int = 600) -> str:
    return " ".join(str(v or "").split())[:n]


def _strs(v: Any, n: int = 12, w: int = 300) -> list:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [_s(x, w) for x in v if _s(x, w)][:n]


def _int(v: Any, default: int) -> int:
    s = str(v).strip() if v is not None else ""
    return int(s) if s.lstrip("-").isdigit() else default


def normalize_brief(raw: Any) -> dict:
    """LLM JSON → the brief shape (missing parts empty). PURE."""
    b = raw if isinstance(raw, dict) else {}
    phases = []
    for i, p in enumerate(b.get("phases") or []):
        if not isinstance(p, dict):
            continue
        n = _int(p.get("n"), i + 1)
        acs = []
        for a in p.get("acceptance") or []:
            if isinstance(a, str):
                a = {"text": a}
            if not isinstance(a, dict) or not _s(a.get("text")):
                continue
            acs.append({"id": f"P{n}-AC{len(acs) + 1}", "text": _s(a.get("text"), 300),
                        "measure": _s(a.get("measure"), 200)})
        phases.append({"n": n, "name": _s(p.get("name"), 60) or ("MVP" if n == 1 else f"v{n}"),
                       "goal": _s(p.get("goal"), 400), "scope": _strs(p.get("scope"), 12),
                       "acceptance": acs[:8]})
    phases.sort(key=lambda p: p["n"])
    decisions = []
    for d in b.get("decisions") or []:
        if not isinstance(d, dict) or not _s(d.get("question")):
            continue
        opts = _strs(d.get("options"), 3, 160)
        rec = max(0, min(len(opts) - 1, _int(d.get("recommended"), 0))) if opts else 0
        decisions.append({"key": f"d{len(decisions) + 1}", "question": _s(d.get("question"), 240),
                          "options": opts, "recommended": rec, "why": _s(d.get("why"), 400),
                          "chosen": _s(d.get("chosen"), 300)})
    screens = []
    for s in b.get("screens") or []:
        if isinstance(s, dict) and _s(s.get("name")):
            screens.append({"name": _s(s.get("name"), 60), "purpose": _s(s.get("purpose"), 200),
                            "blocks": _strs(s.get("blocks"), 10, 80)})
    return {"title": _s(b.get("title"), 120), "problem": _s(b.get("problem"), 800),
            "target_users": _strs(b.get("target_users"), 6), "jobs": _strs(b.get("jobs"), 6),
            "recommended_scope": _strs(b.get("recommended_scope"), 12),
            "non_goals": _strs(b.get("non_goals"), 10), "risks": _strs(b.get("risks"), 6),
            "decisions": decisions[:4], "phases": phases[:3], "screens": screens[:5]}


def validate_brief(b: dict, *, defect_texts: Optional[list] = None) -> list:
    """The brief's problems ([] = valid). PURE. defect_texts (the owner's words; set only
    in defect mode, initiatives/defect_brief.py): no numbers forced, none invented."""
    errs = []
    if not b.get("problem"):
        errs.append("problem is empty")
    if not b.get("target_users"):
        errs.append("no target users")
    if not b.get("non_goals"):
        errs.append("no explicit non-goals")
    phases = b.get("phases") or []
    if not phases or phases[0].get("n") != 1:
        errs.append("phase 1 (MVP) is missing")
    for p in phases:
        acs = p.get("acceptance") or []
        # defect mode: one owner symptom per criterion — a phase may honestly have ONE
        if len(acs) < (1 if defect_texts is not None else 2):
            errs.append(f"phase {p.get('n')} needs at least {1 if defect_texts is not None else 2} acceptance criteria")
        for a in acs:
            if defect_texts is not None:
                errs += defect_brief.ac_problems(a, defect_texts)
            elif not (a.get("measure") or _MEASURE_RX.search(a.get("text") or "")):
                errs.append(f"{a.get('id')} is not measurable (add a number / time / measure)")
        if not p.get("scope"):
            errs.append(f"phase {p.get('n')} has no scope")
    if phases and not b.get("screens"):
        errs.append("no main screens for phase 1")
    for d in b.get("decisions") or []:
        if len(d.get("options") or []) < 2:
            errs.append(f"decision '{(d.get('question') or '')[:40]}' needs 2-3 options")
    return errs


def acceptance_ids(brief: dict, phase: int) -> list:
    for p in (brief or {}).get("phases") or []:
        if p.get("n") == phase:
            return [a["id"] for a in p.get("acceptance") or []]
    return []


def phase_of(brief: dict, n: int) -> dict:
    return next((p for p in (brief or {}).get("phases") or [] if p.get("n") == n), {})


# ── gap (PURE): matrix × inventory ──────────────────────────────────────

def gap(matrix: list, inventory: list) -> list:
    """[{feature, status, repos, evidence, competitors_with}] — what exists vs
    what the market has. PURE."""
    inv = {str(i.get("feature") or "").lower(): i for i in inventory or []}
    out = []
    for f in matrix or []:
        name = str(f.get("feature") or "")
        i = inv.get(name.lower()) or {}
        have = sum(1 for v in (f.get("competitors") or {}).values() if v in ("yes", "partial"))
        out.append({"feature": name, "status": i.get("status") or "missing",
                    "repos": [r.get("name") for r in i.get("repos") or []][:3],
                    "evidence": list(i.get("evidence") or [])[:4], "competitors_with": have})
    return out


def gap_counts(rows: list) -> dict:
    c = {s: 0 for s in STATUS_VALUES}
    for r in rows or []:
        c[r.get("status") if r.get("status") in c else "missing"] += 1
    return c


# ── plan binding (PURE) ─────────────────────────────────────────────────

def plan_block(ini: dict) -> str:
    """The approved brief for the planner: build ONLY the current phase; every
    milestone's acceptance cites the brief's criteria ids. '' = no brief."""
    st = state_of(ini)
    b = approved_brief(st)
    if not b:
        return ""
    brief = b.get("brief") or {}
    n = int(st.get("phase") or 1)
    p = phase_of(brief, n)
    if not p:
        return ""
    later = [f"phase {x['n']} ({x['name']}): " + "; ".join(x.get("scope") or [])
             for x in brief.get("phases") or [] if x.get("n") != n]
    acs = "\n".join(f"- [{a['id']}] {a['text']}" + (f" (measure: {a['measure']})"
                                                     if a.get("measure") else "")
                    for a in p.get("acceptance") or [])
    chosen = [f"- {d['question']} -> {d.get('chosen') or d['options'][d['recommended']]}"
              for d in brief.get("decisions") or [] if d.get("options")]
    return "\n".join(x for x in (
        f"APPROVED PRODUCT BRIEF v{b.get('version')} (binding). Plan ONLY phase {n} "
        f"«{p.get('name')}»: {p.get('goal')}",
        "Phase scope:\n" + "\n".join(f"- {s}" for s in p.get("scope") or []),
        "Acceptance criteria of this phase — EVERY one must be cited by its id in the "
        "acceptance of at least one milestone, e.g. 'a visitor books a free slot in under "
        "1 minute [P1-AC1]':\n" + acs,
        ("Product decisions (binding):\n" + "\n".join(chosen)) if chosen else "",
        ("NOT in this phase (do not plan it): " + " | ".join(later)) if later else "",
        ("Explicit non-goals: " + "; ".join(brief.get("non_goals") or []))
        if brief.get("non_goals") else "",
    ) if x)


def plan_problems(plan: dict, ac_ids: list) -> list:
    """Every acceptance criterion of the phase is cited by a milestone. PURE."""
    if not ac_ids:
        return []
    text = " ".join(" ".join(str(a) for a in (m.get("acceptance") or [])) + " "
                    + str(m.get("outcome") or "")
                    for f in (plan or {}).get("features") or []
                    for m in f.get("milestones") or [])
    missing = [a for a in ac_ids if a not in text]
    if not missing:
        return []
    return [f"the approved brief's acceptance criteria {', '.join(missing)} are not cited by "
            "any milestone's acceptance — cite each id, e.g. '... [P1-AC1]'"]


def plan_checks(ini: dict) -> list:
    st = state_of(ini)
    b = approved_brief(st)
    return acceptance_ids(b.get("brief") or {}, int(st.get("phase") or 1)) if b else []


# ── cost guard ──────────────────────────────────────────────────────────

def budget_cents() -> int:
    return _env_int("SQ_DISCOVERY_BUDGET_CENTS", 300)


def brave_micros() -> int:
    return _env_int("SQ_DISCOVERY_BRAVE_MICROS", 5000)   # 0.005 USD / query


def llm_micros(tenant_id: str, iid: str) -> int:
    try:
        row = _db().fetch_one(
            "SELECT COALESCE(SUM(COALESCE(amount_micros, COALESCE(amount_cents, 0)::bigint * "
            "10000)), 0) AS m FROM costs WHERE initiative_id = %s AND (tenant_id = %s OR "
            "tenant_id IS NULL) AND project_stage = 'discovery'", (iid, tenant_id)) or {}
        return int(row.get("m") or 0)
    except Exception as e:  # noqa: BLE001
        log.debug("discovery_cost_read_failed", error=str(e)[:160])
        return 0


def spent_micros(tenant_id: str, iid: str, st: Optional[dict] = None) -> int:
    """LLM (costs rows, project_stage 'discovery') + Brave queries."""
    q = int(((st or {}).get("cost") or {}).get("brave_queries") or 0)
    return llm_micros(tenant_id, iid) + q * brave_micros()


def over_budget(micros: int, cap_cents: Optional[int] = None) -> bool:
    cap = budget_cents() if cap_cents is None else cap_cents
    return cap > 0 and micros >= cap * 10000


def usd(micros: int) -> str:
    return "$" + f"{(micros or 0) / 1_000_000:.2f}"


def note_cost(st: dict, stage: str, before: int, after: int) -> dict:
    """Record the cost of one step on the state (PURE)."""
    c = dict(st.get("cost") or {})
    by = dict(c.get("by_stage") or {})
    by[stage] = int(by.get(stage) or 0) + max(0, after - before)
    c.update(by_stage=by, total_micros=after)
    st["cost"] = c
    return st
