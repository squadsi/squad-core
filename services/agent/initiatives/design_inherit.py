"""initiatives/design_inherit.py — a project that extends a parent product inherits
the parent's design system (2026-10-28, Alex / Acme Funnels).

Incident: the charter said "the design system is copied from Main App and
Backend V1" (decision #151, active), yet goal 1 shipped Funnels Front with a
placeholder styles.scss ("Design tokens are added in a later step"). The
decision was injected into every plan prompt, but (a) after the replans the
design milestone silently disappeared (validate_plan has no coverage check of
binding decisions), (b) no spec of goal 1 mentioned the design system, and (c)
the greenfield design import only runs for kind=new + CONTEXT repos, while this
project is a continuation whose parent repos are all 'target'.

This module closes the chain, decision -> plan -> check-in -> step specs:

  requirement(tenant, iid)       active decisions that demand a design system
  sources(tenant, iid, req)      the parent repos (any role) that own one + their
                                 design-system / theme files (atlas facts)
  block(tenant, iid)             the prompt block for plan / check-in / step specs
  plan_problems / spec_problems  PURE validators: the plan must carry the design
                                 system, the first UI milestone must start with a
                                 design-system step

Read-only, never raises. Gated only by an ACTIVE design decision (no env flag).
"""
from __future__ import annotations

import re
import time
from typing import Any

from observability.logging import get_logger

log = get_logger(__name__)

# A decision that demands the parent's look (EN / AR). Not a bare "تصميم" (that
# also names feature-design decisions).
DESIGN_DECISION_RX = re.compile(
    r"(design[-_ ]?system|design[-_ ]?tokens?|\bui[-_ ]?kit\b|look[-_ ]and[-_ ]feel|"
    r"\btheme\b|style ?guide|brand(?:ing)? (?:guide|colou?rs)|"
    r"نظام (?:ال)?تصميم|الهوية البصرية|(?:ال)?ثيم|دليل (?:ال)?ستايل)", re.I)

# What a plan / step says when it carries the design system.
DESIGN_WORK_RX = re.compile(
    r"(design[-_ ]?system|design[-_ ]?tokens?|\btheme\b|colou?r palette|"
    r"نظام (?:ال)?تصميم|(?:ال)?ثيم|الألوان|ألوان|الخطوط|هوية)", re.I)

_BACK_REPO_RX = re.compile(r"(back|\bapi\b|server|service|auth|\bsso\b|worker|\bv[12]\b)", re.I)
_FRONT_REPO_RX = re.compile(r"(front|\bui\b|\bweb\b|angular|react|\bvue\b|client|portal|"
                            r"dashboard|\bsite\b|landing|main app|\bapp\b)", re.I)
_UI_BRIEF_RX = re.compile(
    r"(\bangular\b|\breact\b|\bvue\b|svelte|next\.?js|\bcomponents?\b|\bpages?\b|\bscreens?\b|"
    r"\bforms?\b|\bbuttons?\b|stylesheet|\bscss\b|\bcss\b|tailwind|\bhtml\b|\btemplates?\b|"
    r"صفح[ةه]|واجه[ةه]|شاش[ةه]|زر\b|نموذج)", re.I)

_TTL_S = 600.0
_cache: dict = {}
MAX_SOURCES = 3
MAX_REPOS = 8


# -- pure helpers ----------------------------------------------------------

def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+|[\u0600-\u06ff]+", (text or "").lower()))


def design_decisions(decisions: list) -> list:
    """The ACTIVE decisions (the caller filters) that demand a design system,
    newest first, at most 3. Pure."""
    out = [d for d in decisions or [] if DESIGN_DECISION_RX.search(str(d.get("title") or ""))
           or DESIGN_DECISION_RX.search(str(d.get("outcome") or "")[:400])]
    out.sort(key=lambda d: -int(d.get("id") or 0))
    return out[:3]


def mentioned_repos(names: list, text: str) -> list:
    """Repo names the text refers to ("Main App" -> "Acme Main App"): every
    DISTINCTIVE word of the name (words shared by most repo names, like the
    company, are dropped) is in the text. Pure."""
    toks = {n: _words(n) for n in names}
    common = set()
    if names:
        allw = set().union(*toks.values())
        common = {w for w in allw if sum(w in t for t in toks.values()) > max(1, len(names) // 2)}
    tw = _words(text)
    return [n for n, t in toks.items() if (t - common) and (t - common) <= tw]


def is_ui_spec(repo: str, title: str = "", brief: str = "") -> bool:
    """Does this step build UI? The repo name first (a backend name never), then
    the words of the step. Pure."""
    repo = repo or ""
    if repo:
        if _BACK_REPO_RX.search(repo) and not _FRONT_REPO_RX.search(repo):
            return False
        if _FRONT_REPO_RX.search(repo):
            return True
    return bool(_UI_BRIEF_RX.search(f"{title}\n{brief}"))


def _mentions_design(*parts: Any) -> bool:
    return bool(DESIGN_WORK_RX.search(" ".join(str(p or "") for p in parts)))


def spec_problems(specs: list, *, label: str = "milestone") -> list:
    """PURE: a milestone that builds UI must carry a design-system step before its
    first UI step. [] = fine."""
    specs = specs or []
    ui = [i for i, s in enumerate(specs)
          if is_ui_spec(s.get("repo") or "", s.get("title") or "", s.get("brief") or "")]
    if not ui:
        return []
    ds = [i for i, s in enumerate(specs)
          if _mentions_design(s.get("title")) or (i in ui and _mentions_design(s.get("brief")))]
    if not ds:
        return [f"{label}: builds UI but has no design-system step — the decision-maker decided "
                "the parent product's design system is reused; add a step that imports its "
                "tokens / theme / fonts / RTL into the UI repo BEFORE the first page step, and "
                "mention it in every UI step"]
    if min(ds) > min(ui):
        return [f"{label}: the design-system step must come before the first UI step "
                f"('{specs[min(ui)].get('title')}')"]
    return []


def plan_problems(plan: dict) -> list:
    """PURE: with a design decision active the plan must (1) carry the design
    system somewhere and (2) put a design-system step into the first detailed
    milestone when that milestone builds UI. [] = fine."""
    from initiatives import plan as pl  # noqa: PLC0415
    ms = pl.milestones(plan or {})
    if not ms:
        return []
    blob = " ".join(f"{m.get('title')} {m.get('outcome')} {' '.join(m.get('acceptance') or [])} "
                    f"{' '.join(str(s.get('title')) for s in m.get('specs') or [])}" for m in ms)
    errs: list = []
    if not _mentions_design(blob):
        errs.append("the plan never mentions the design system, but an ACTIVE decision says the "
                    "new UI reuses the parent product's design system — add it (a milestone, or "
                    "a design-system step inside the first milestone that builds UI)")
    first = next((m for m in ms if m.get("specs")), None)
    if first:
        errs += spec_problems(first.get("specs") or [], label=f"milestone {first['n']}")
    return errs


def render(req: list, srcs: list) -> str:
    """PURE: the DESIGN SYSTEM prompt block. '' without a requirement. srcs = resolved
    design-system sources (initiatives/design_sources.py — 2026-10-29: the REAL files:
    tokens, generated colours, tailwind, shared components, DS docs, app shell)."""
    if not req:
        return ""
    ids = ", ".join(f"#{d.get('id')}" for d in req)
    said = " / ".join(str(d.get("title") or "")[:160] for d in req[:2])
    if srcs:
        from initiatives import design_sources as ds  # noqa: PLC0415
        where = "; ".join(f"{s['repo']} — " + " · ".join(ds.lines(s, "en")) for s in srcs)
        need = [x for s in srcs for x in (s.get("tokens") or [])[:1] + (s.get("generated") or [])]
        src = (f"Source (parent product, READ-ONLY — never modify it): {where}. Load EVERY one of "
               f"these stylesheets exactly like the parent does ({', '.join(need)}) — a missing "
               "generated colour file leaves every button unstyled; use the shared components "
               "(form fields, modal, page header, buttons) instead of hand-rolled ones, put the "
               "pages inside the parent's app shell, and write every UI string in the product's "
               "language.")
    else:
        src = ("Source: the parent product's repo named in the decision (read its design-system "
               "/ theme files from its code map; it stays READ-ONLY).")
    return ("DESIGN SYSTEM (binding — decision " + ids + f": «{said}»). The new UI must look "
            "and behave like the parent product, never generic. " + src + " Reuse its tokens "
            "(colors, typography + fonts, spacing, radius, shadows), its theme / Tailwind or "
            "SCSS config, its RTL / Arabic handling and the look of its shared components "
            "(buttons, form fields, cards, tables; hover / disabled / error states): copy or "
            "import them into THIS repo as files, wire them into the global styles and use "
            "them in every UI step. Never invent a palette; a placeholder stylesheet means the "
            "step is NOT done. The first milestone that builds UI starts with a design-system "
            "step.")


# -- DB-backed (read-only) --------------------------------------------------

def requirement(tenant_id: str, initiative_id: str) -> list:
    """Active design decisions of the project. [] when none / on error."""
    try:
        from initiatives import memory  # noqa: PLC0415
        return design_decisions(memory.active_decisions(tenant_id, initiative_id))
    except Exception as e:
        log.warning("design_inherit_requirement_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return []


def sources(tenant_id: str, initiative_id: str, req: list) -> list:
    """The parent's REAL design-system files (initiatives/design_sources.py) — the repos
    the decision names first, never the first alphabetical atlas hits. Never raises."""
    from initiatives import design_sources as ds  # noqa: PLC0415
    return ds.resolve_for(tenant_id, initiative_id, req)


def legacy_sources(tenant_id: str, initiative_id: str, req: list) -> list:
    """(pre-2026-10-29) [{name, lines, named}] from the kickoff atlas facts."""
    try:
        from initiatives import kickoff_context as kc  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        linked = store.initiative_repos(tenant_id, initiative_id, role=None)
        names = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        repos = [{"project_id": r["project_id"],
                  "name": names.get(r["project_id"]) or r.get("repo_name") or r["project_id"]}
                 for r in linked][:MAX_REPOS]
        text = " ".join(f"{d.get('title')} {d.get('outcome') or ''}" for d in req)
        named = set(mentioned_repos([r["name"] for r in repos], text))
        found = []
        for r in repos:
            lines = [ln for ln in kc.code_facts(tenant_id, r) if "design-system" in ln]
            if lines:
                found.append({"name": r["name"], "lines": lines[:2], "named": r["name"] in named})
        found.sort(key=lambda x: (not x["named"], x["name"]))
        return found[:MAX_SOURCES]
    except Exception as e:
        log.warning("design_inherit_sources_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return []


def block(tenant_id: str, initiative_id: str) -> dict:
    """{'block', 'decision_ids', 'sources'} — cached 10 min, never raises."""
    key = (tenant_id, initiative_id)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _TTL_S:
        return hit[1]
    out: dict = {"block": "", "decision_ids": [], "sources": []}
    req = requirement(tenant_id, initiative_id)
    if req:
        srcs = sources(tenant_id, initiative_id, req)
        out = {"block": render(req, srcs), "decision_ids": [int(d["id"]) for d in req],
               "sources": [s["repo"] for s in srcs], "resolved": srcs, "req": req}
        log.info("project_design_inherit", tenant_id=tenant_id, initiative_id=initiative_id,
                 decision_ids=out["decision_ids"], sources=out["sources"])
    _cache[key] = (time.time(), out)
    return out


def spec_block(tenant_id: str, initiative_id: str, es: dict) -> str:
    """The block for ONE step's brief — only UI steps, only with an active design decision."""
    if not is_ui_spec(es.get("repo") or "", es.get("title") or "", es.get("brief") or ""):
        return ""
    b = block(tenant_id, initiative_id)
    # 2026-10-30: the step's own repo gets its DESIGN.md (vibe block) — when that repo is
    # itself one of the parent sources, drop it here so each repo is described ONCE.
    from indexer import design_md  # noqa: PLC0415
    keep = design_md.dedupe_sources(tenant_id, es.get("repo") or "", b.get("resolved") or [])
    if keep is not None and b.get("req"):
        return render(b["req"], keep) + ("" if keep else " The design system of the repo this step edits "
                                          "is its DESIGN.md (in the project vibe block) — follow it.")
    return b.get("block") or ""


def clear_cache() -> None:
    _cache.clear()
