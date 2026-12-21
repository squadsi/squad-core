"""workspace/docs_llm.py — the LLM calls behind the workspace docs (docshaiku 2026-11-11).

The workspace REASONING.md (indexer/skill_generator.generate_workspace_reasoning_md)
and AGENTS.md (workspace/workspace_updater.regenerate_workspace_files) were two
Sonnet calls at the stage's full output ceiling, regenerated after every project
index — ~90% of the "analysis" stage's output tokens, billed under the same
stage name as spec analysis (cost audit 2026-11-10).

workspace-docs-haiku (default "on"; "off" in the flag store = the legacy
Sonnet call, no restart):
  1. Haiku 5.5 writes the doc with an output cap (SQ_WORKSPACE_DOCS_MAX_TOKENS).
  2. Every REQUIRED section is checked (heading present + real body). Sections
     Haiku dropped — or lost to the cap — are written by the stage's normal
     chain (Sonnet) with a prompt for THOSE sections only, and spliced in at
     their place. Haiku failing outright → one full Sonnet call (same cap).
Every call (Haiku, the section fallback, the legacy path, flag on or off) is
recorded as costs.stage = "workspace_docs" with metadata caller / doc /
docs_tier / workspace_id, so the spend is attributable and never mixed with
spec analysis.

Pure helpers (find_sections, missing_sections, splice) are unit-tested; generate()
never raises — "" means "use the caller's template fallback", as before.
"""
from __future__ import annotations

import os
import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("workspace.docs_llm")

CAP_FLAG = "SQ_WORKSPACE_DOCS_MAX_TOKENS"
MODEL_ENV = "SQ_WORKSPACE_DOCS_MODEL"          # optional "litellm_model|provider" override
COST_STAGE = "workspace_docs"
DEFAULT_MAX_TOKENS = 12000
DEFAULT_HAIKU_MODEL = ("bedrock/global.anthropic.claude-haiku-5-5", "bedrock_anthropic_classic")
_MIN_DOC_CHARS = 200            # the callers' own "LLM returned too short" bar
_MIN_SECTION_CHARS = 60         # a heading with less body than this is not a section
_OFF = {"off", "false", "0", "no", "disabled"}

# (title as the prompt asks for it, regex on the normalised heading text)
REASONING_SECTIONS: tuple[tuple[str, str], ...] = (
    ("System Architecture", r"architecture"),
    ("Project Boundaries", r"boundar"),
    ("Investigation Rules", r"investigat"),
    ("Common Mistakes to Avoid", r"mistake|pitfall"),
    ("Cross-Project Tasks", r"cross[- ]?project|multi[- ]?project|dependency order"),
)
AGENTS_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Project-Specific Workflows", r"workflow"),
    ("Build Commands Table", r"build command|build table|^build\b"),
    ("Cross-Project Rules", r"cross[- ]?project|multi[- ]?project"),
    ("Rules", r"^(general |core |operating |agent |global )?rules\b"),
)

# Sections that must cover EVERY project ("For EACH project ..." in the prompt). The
# offline A/B (2026-11-11, 3 workspaces) found Haiku keeps every section but can skip
# projects inside them (REASONING.md Project Boundaries: 2/6 and 3/4 project names vs
# Sonnet 6/6, 4/4) → such a section counts as missing and goes to the Sonnet fallback.
PER_PROJECT = frozenset({"Project Boundaries", "Project-Specific Workflows"})
# Haiku-only formatting nudge: one sub-heading per project, so the downstream reader
# (initiatives/vibe.py packs ≤1500 chars per markdown section) sees each project's part
# — the shape Sonnet writes unprompted.
HAIKU_FORMAT = ("\n\nFormatting: in every per-project section give EACH project listed above its own "
                "'#### <exact project name>' sub-heading — cover every project, never skip or merge them.")

_HEADING = re.compile(r"^\s{0,3}(#{1,4})\s+(.+?)\s*#*\s*$")


# ── flags ──────────────────────────────────────────────────────────────────

def _flag(name: str, default: str) -> str:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return env_or_flag(name, default)
    except Exception as e:  # noqa: BLE001 — a flag read never breaks doc generation
        _log.debug("workspace_docs.flag_read_failed", flag=name, error=type(e).__name__)
        return default


def haiku_on() -> bool:
    """On by flag AND only with a configured Haiku model (squad-core: no hidden default)."""
    return bool(haiku_model()[0])


def max_tokens() -> int:
    raw = _flag(CAP_FLAG, str(DEFAULT_MAX_TOKENS))
    try:
        return max(1000, min(64000, int(str(raw).strip())))
    except (TypeError, ValueError):
        _log.warning("workspace_docs.bad_cap", raw=str(raw)[:20])
        return DEFAULT_MAX_TOKENS


def haiku_model() -> tuple[str, str]:
    """(litellm_model, provider): env override, else the Haiku 5.5 row of the
    'metadata' chain (same provider id), else the default."""
    raw = (os.getenv(MODEL_ENV, "") or "").strip()
    if raw:
        m, _, p = raw.partition("|")
        return m.strip(), (p.strip() or DEFAULT_HAIKU_MODEL[1])
    try:
        from v2.stage_models import get_stage_models  # noqa: PLC0415
        for m, p in get_stage_models("metadata") or []:
            if "haiku-5-5" in str(m):
                return str(m), str(p)
    except Exception as e:  # noqa: BLE001
        _log.debug("workspace_docs.stage_models_failed", error=str(e)[:120])
    return ("", "")   # squad-core: no hidden default model — haiku_on() is False without one


# ── pure section helpers ───────────────────────────────────────────────────

def _norm(heading: str) -> str:
    h = re.sub(r"[*_\x60]", "", heading or "").strip().lower()
    return re.sub(r"^(section\s+)?\d+[.):]?\s*", "", h).strip()


def find_sections(text: str, required: tuple[tuple[str, str], ...]) -> dict:
    """PURE. {title: (start, end, body_chars)} for every required section found.
    A section spans from its heading to the next heading of the same or a
    higher level (sub-headings belong to it). Each heading is claimed once, in
    the order of `required`; the first matching heading wins."""
    text = text or ""
    heads = []                                   # (offset, level, norm)
    off = 0
    for ln in text.splitlines(keepends=True):
        m = _HEADING.match(ln.rstrip("\n"))
        if m:
            heads.append((off, len(m.group(1)), _norm(m.group(2))))
        off += len(ln)
    out: dict = {}
    claimed: set = set()
    for title, rx in required:
        pat = re.compile(rx, re.IGNORECASE)
        for i, (start, level, norm) in enumerate(heads):
            if i in claimed or not pat.search(norm):
                continue
            end = len(text)
            for s2, l2, _n2 in heads[i + 1:]:
                if l2 <= level:
                    end = s2
                    break
            body = text[start:end].split("\n", 1)
            chars = len(re.sub(r"\s+", "", body[1] if len(body) > 1 else ""))
            claimed.add(i)
            out[title] = (start, end, chars)
            break
    return out


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def missing_sections(text: str, required: tuple[tuple[str, str], ...],
                     project_names: tuple | list = ()) -> list:
    """PURE. Required titles that are absent, have no real body, or — for a
    PER_PROJECT section — leave out a project name (case/punctuation-blind)."""
    found = find_sections(text, required)
    names = [k for k in (_key(n) for n in project_names or ()) if k]
    out = []
    for t, _rx in required:
        if t not in found or found[t][2] < _MIN_SECTION_CHARS:
            out.append(t)
        elif t in PER_PROJECT and names:
            body = _key(text[found[t][0]:found[t][1]])
            if any(n not in body for n in names):
                out.append(t)
    return out


def splice(base: str, extra: str, required: tuple[tuple[str, str], ...],
           titles: list, *, replace: bool = False) -> tuple[str, list]:
    """PURE. Insert the `titles` sections taken from `extra` into `base`, each
    right after the closest preceding required section present in `base` (or
    before the first one). A same-named section already in `base` is replaced
    when it is an empty stub — or always with replace=True (a section that failed
    the project-coverage check). Returns (text, titles actually spliced)."""
    base = base or ""
    if base and not base.endswith("\n"):
        base += "\n"
    order = [t for t, _ in required]
    have = find_sections(base, required)
    got = find_sections(extra or "", required)
    inserts = []                                  # (cut_start, cut_end, text)
    done = []
    for t in titles:
        if t not in got or got[t][2] < _MIN_SECTION_CHARS:
            continue
        block = (extra or "")[got[t][0]:got[t][1]].rstrip() + "\n\n"
        if t in have:
            if not (replace or have[t][2] < _MIN_SECTION_CHARS):
                continue                          # a real section stays unless told to replace
            inserts.append((have[t][0], have[t][1], block))
        else:
            prev = [have[p] for p in order[:order.index(t)]
                    if p in have and have[p][2] >= _MIN_SECTION_CHARS]
            if prev:
                at = prev[-1][1]
            else:
                firsts = [v[0] for v in have.values()]
                at = min(firsts) if firsts else len(base)
            inserts.append((at, at, block))
        done.append(t)
    out = base
    for start, end, block in sorted(inserts, key=lambda x: (x[0], x[1]), reverse=True):
        lead = "" if start == 0 or out[start - 1:start] == "\n" else "\n"
        out = out[:start] + lead + block + out[end:]
    return out, done


def sections_only_prompt(prompt: str, titles: list) -> str:
    return (prompt + "\n\n---\nIMPORTANT — output ONLY these section(s), complete, each under a "
            "'### N. <Title>' heading with the same numbering as above, nothing else: "
            + "; ".join(titles) + ".")


# ── the calls ──────────────────────────────────────────────────────────────

def _quick(prompt: str, *, model_pin: Optional[tuple[str, str]], cap: int) -> str:
    from claude_runner import quick_llm  # noqa: PLC0415
    return quick_llm(messages=[{"role": "user", "content": prompt}], task_type="analysis",
                     max_tokens=cap, cost_stage=COST_STAGE, model_pin=model_pin) or ""


def _legacy_cap() -> int:
    from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
    model, _ = _get_litellm_model("analysis")
    return model_out_limit(model)


def generate(doc: str, prompt: str, required: tuple[tuple[str, str], ...], *,
             workspace_id: str = "", project_names: tuple | list = (),
             call: Optional[Callable[..., str]] = None) -> str:
    """The doc body from the LLM, or "" (the caller uses its template fallback).
    `call(prompt, model_pin=..., cap=...)` is injectable for tests. Never raises."""
    from cost import context as _cc  # noqa: PLC0415
    call = call or _quick

    def _run(tier: str, p: str, pin, cap: int) -> str:
        tags = (("caller", f"workspace_docs.{doc}"), ("doc", doc), ("docs_tier", tier),
                ("workspace_id", workspace_id or ""))
        with _cc.scope(stage=COST_STAGE, tags=tags):
            return call(p, model_pin=pin, cap=cap) or ""

    try:
        if not haiku_on():
            text = _run("legacy", prompt, None, _legacy_cap())
            _log.info("workspace_docs.generated", doc=doc, tier="legacy", chars=len(text))
            return text
        cap = max_tokens()
        text = _run("haiku", prompt + HAIKU_FORMAT, haiku_model(), cap)
        if len(text.strip()) <= _MIN_DOC_CHARS:
            full = _run("sonnet_full", prompt, None, cap)
            _log.info("workspace_docs.generated", doc=doc, tier="sonnet_full",
                      reason="haiku_empty", chars=len(full))
            return full
        miss = missing_sections(text, required, project_names)
        if not miss:
            _log.info("workspace_docs.generated", doc=doc, tier="haiku", chars=len(text))
            return text
        extra = _run("sonnet_sections", sections_only_prompt(prompt, miss), None, cap)
        merged, done = splice(text, extra, required, miss, replace=True)
        _log.info("workspace_docs.generated", doc=doc, tier="haiku+sonnet_sections",
                  missing=miss, spliced=done, chars=len(merged))
        return merged
    except Exception as e:  # noqa: BLE001 — never break workspace regeneration
        _log.warning("workspace_docs.generate_failed", doc=doc,
                     error=f"{type(e).__name__}: {str(e)[:160]}")
        return ""


# ── prompts (moved verbatim from their callers, so the offline A/B and the
#    product use the same text) ──────────────────────────────────────────────

def agents_prompt(ws_name: str, proj_desc: str) -> str:
    return (
        f"Generate an AGENTS.md operating manual for the '{ws_name}' workspace.\n\n"
        f"## Projects\n{proj_desc}\n\n"
        "## Required Sections:\n\n"
        "### 1. Project-Specific Workflows\n"
        "For EACH project, list the correct investigation steps based on its ACTUAL framework:\n"
        "- Angular/React/Vue: routes → components → services → templates\n"
        "- ASP.NET/.NET: Controllers/ → Interfaces/ → Services/ → Models/\n"
        "- Django: urls.py → views.py → models.py → serializers.py\n"
        "- FastAPI/Flask: routes → handlers → models → schemas\n"
        "- Next.js: pages/ → components/ → API routes\n"
        "Include the correct build command for each project.\n\n"
        "### 2. Build Commands Table\n"
        "| Project | Restore | Build |\n"
        "Use the ACTUAL restore and build commands from the project data above.\n\n"
        "### 3. Cross-Project Rules\n"
        "Backend projects execute FIRST (API must exist before frontend calls it).\n"
        "List the specific backend and frontend project names.\n\n"
        "### 4. Rules\n"
        "- Only edit files from the approved plan\n"
        "- Build after every edit\n"
        "- Never commit build artifacts\n"
        "- Backend before frontend\n"
        "- If stuck > 3 min, report the issue\n\n"
        "Write in markdown. Be specific to THIS workspace — use actual project names and frameworks."
    )


def reasoning_prompt(workspace_name: str, project_desc: str) -> str:
    return (
        f"You are documenting the architecture of '{workspace_name}' for an AI coding agent.\n\n"
        f"## Projects\n{project_desc}\n\n"
        "Generate a REASONING.md file with these EXACT sections. "
        "Be specific to THIS workspace — no generic advice.\n\n"
        "## Required Sections:\n\n"
        "### 1. System Architecture\n"
        "How do these projects connect? What is the data flow? "
        "Which project is the source of truth for business logic?\n\n"
        "### 2. Project Boundaries\n"
        "For EACH project: what it owns, what it does NOT own. "
        "Be explicit about what goes WHERE.\n\n"
        "### 3. Investigation Rules\n"
        "When a bug/task comes in, which project should the agent check FIRST? "
        "What is the priority order? Give concrete examples.\n\n"
        "### 4. Common Mistakes to Avoid\n"
        "Based on the project roles, what mistakes would an AI agent likely make? "
        "E.g., putting admin features in the wrong project, "
        "creating new endpoints when they already exist, etc.\n\n"
        "### 5. Cross-Project Tasks\n"
        "When a task affects multiple projects, what is the dependency order? "
        "Which project changes first? Why?\n\n"
        "Write in markdown. Be concise. No generic advice like 'read files carefully' — "
        "the agent already knows that. Only workspace-specific knowledge."
    )


__all__ = ["AGENTS_SECTIONS", "COST_STAGE", "REASONING_SECTIONS", "agents_prompt",
           "find_sections", "generate", "haiku_model", "haiku_on", "max_tokens",
           "missing_sections", "reasoning_prompt", "sections_only_prompt", "splice"]
