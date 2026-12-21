"""P1: design-readiness scoring + hard build gates for /feature.

Pure, deterministic functions over a DiscoveryReport + DiscoverySessionState
(both live at kickoff). The SCORE (0-100) is informational — shown to the user
so they watch the design firm up. The GATES are the wall: feature_build_handoff
refuses to enqueue a build while any hard blocker stands.

Everything is computed from VERIFIABLE state (read_files | previewed_files |
atlas_file_paths) — never a fresh "rate this" LLM call. This is what kills the
class of bug where /feature proposed a build while asking a question the code
already answered (e.g. "which LLM provider?").
"""
from __future__ import annotations

import re

# Stack/provider/auth/framework questions the codebase itself answers. Asking
# one is a discovery-grounding failure, not a real product question — so it
# HARD-blocks build until discovery actually reads the config.
_CODE_ANSWERABLE_RE = re.compile(
    r"\b(which|what|should we use|do we use)\b.*\b("
    r"provider|llm|model|framework|library|orm|database|db|"
    r"auth|authentication|language|stack|rest|graphql|grpc|"
    r"endpoint|queue|cache|cloud|hosting)\b",
    re.IGNORECASE,
)


def _project_of(path: str) -> str:
    # state paths carry the project_id as the first path segment.
    return (path or "").split("/", 1)[0]


def _grounded(state) -> set:
    return state.read_files | state.previewed_files | state.atlas_file_paths


def _grounding_breadth(report, state) -> float:
    affected = report.affected_project_ids
    if not affected:
        return 1.0
    grounded_projects = {_project_of(p) for p in _grounded(state)}
    return len(affected & grounded_projects) / len(affected)


def _clarity(report) -> float:
    plan = report.plan or []
    if not plan:
        return 0.0
    have = sum(1 for s in plan if (getattr(s, "acceptance_check", "") or "").strip())
    return have / len(plan)


def _questions_resolved(report) -> float:
    n = len(report.questions or [])
    return 1.0 if n == 0 else max(0.0, 1.0 - 0.34 * n)


def _inventory_evidence(report, state) -> float:
    # Only verdicts that CLAIM existing code need evidence; missing/broken are
    # CREATE/FIX todos with nothing to cite yet, so they don't count against us.
    claims = [c for c in (report.component_inventory or [])
              if c.status in ("complete", "partial")]
    if not claims:
        return 1.0
    grounded = _grounded(state)
    ok = sum(1 for c in claims if any(e in grounded for e in (c.evidence or [])))
    return ok / len(claims)


def score_design(report, state) -> tuple[int, dict]:
    """0-100 design-readiness score + per-dimension breakdown."""
    g = _grounding_breadth(report, state)
    c = _clarity(report)
    q = _questions_resolved(report)
    i = _inventory_evidence(report, state)
    b = max(0.0, min(1.0, float(getattr(report, "confidence", 0.0) or 0.0)))
    total = round(100 * (0.30 * g + 0.20 * c + 0.15 * q + 0.15 * i + 0.20 * b))
    return total, {
        "grounding": round(30 * g),
        "clarity": round(20 * c),
        "questions": round(15 * q),
        "inventory": round(15 * i),
        "buildability": round(20 * b),
        "total": total,
    }


def code_answerable_questions(report) -> list[str]:
    return [
        (getattr(q, "text", "") or "").strip()
        for q in (report.questions or [])
        if _CODE_ANSWERABLE_RE.search(getattr(q, "text", "") or "")
    ]


def gate_design_buildable(report, state) -> tuple[bool, list[str]]:
    """HARD gates that block build handoff. Returns (ok, blockers).

    Blocks only on objective CORRECTNESS failures — building the wrong thing —
    not on open product questions (those are the user's call, taken by typing
    'build'). The three walls:
      HG1  an affected project was never grounded (would build blind)
      HG4  an inventory item marked complete/partial with no grounded evidence
           (spec_gen would SKIP building real work)
      HG5  an open question the code already answers (discovery failed; asking
           instead of reading)
    """
    blockers: list[str] = []
    grounded = _grounded(state)

    # HG1 — affected-project grounding. Softened 2026-06-22: in a multi-project
    # workspace, discovery (bounded tool budget) often flags N projects as
    # affected but only deeply grounds some — and retrying is non-deterministic,
    # so a hard "every affected project must be grounded" wall traps the build
    # with no escape (real case: 4 affected, 3 grounded, Student Portal
    # flagged-not-read → permanent block, re-running didn't help).
    # New rule: hard-block ONLY when ZERO affected projects were grounded (a
    # genuinely blind build). When >=1 is grounded, ungrounded ones are a
    # WARNING (the readiness score already docks grounding; spec-gen still has
    # real grounding to build from).
    affected = report.affected_project_ids
    if affected:
        grounded_projects = {_project_of(p) for p in grounded}
        missing = sorted(affected - grounded_projects)
        any_grounded = bool(affected & grounded_projects)
        if missing and not any_grounded:
            blockers.append({
                "kind": "project",
                "project": ", ".join(missing),
                "tech": ("no affected project was grounded — discovery read "
                         "nothing; re-run /feature before building"),
            })
        # missing but some grounded → soft (score already docks it), not a block

    # HG4 — complete/partial verdicts must be backed by grounded evidence.
    for c in (report.component_inventory or []):
        if c.status in ("complete", "partial") and not any(
            e in grounded for e in (c.evidence or [])
        ):
            blockers.append({
                "kind": "component",
                "component": c.component,
                "status": c.status,
                "tech": (f"inventory '{c.component}' marked {c.status} without "
                         f"grounded evidence — would skip building it"),
            })

    # HG5 — a code-answerable question blocks ONLY when the answer is actually
    # grounded in the code (discovery found a complete/partial component on the
    # same topic). If discovery found nothing (e.g. "no LLM integration"), then
    # "which provider?" is a LEGITIMATE infra decision — do not block; the score
    # already docks it. (Fixes the false-positive where a genuine question was
    # blocked because no provider exists in the workspace yet.)
    for t in code_answerable_questions(report):
        if _question_topic_grounded(t, report, state):
            blockers.append({
                "kind": "question",
                "question": t,
                "tech": (f'question the code already answers: "{t[:80]}" — '
                         "resolve via discovery, don't ask the user"),
            })

    return (len(blockers) == 0, blockers)


def ground_inventory(report, state) -> list[str]:
    """(B) Discovery may NOT assert existence it can't prove.

    Every component marked complete/partial/broken whose evidence isn't grounded
    (no read / previewed / atlas file backing it) is downgraded to 'missing' — so
    it gets BUILT, never silently skipped on an unproven claim. Mutates `report`
    in place; returns the downgraded component names (for logs / spec_gen notes).

    This is what makes the HG4 'unprovable claim' wall rare in practice: instead
    of blocking the user, an unprovable "exists" is treated as "not there yet."
    """
    grounded = _grounded(state)
    downgraded: list[str] = []
    for c in (report.component_inventory or []):
        if c.status in ("complete", "partial", "broken") and not any(
            e in grounded for e in (c.evidence or [])
        ):
            c.status = "missing"
            downgraded.append(c.component)
    return downgraded


def existing_components(report, state) -> list[tuple[str, str]]:
    """(A) Components that genuinely exist AND are proven — status 'complete'
    with grounded evidence. Returns (name, proof_path) pairs so the proposal can
    say "this already exists — here's where" and offer to change it, instead of
    silently skipping. Call AFTER ground_inventory (every 'complete' left is then
    guaranteed grounded)."""
    grounded = _grounded(state)
    out: list[tuple[str, str]] = []
    for c in (report.component_inventory or []):
        if c.status == "complete":
            proof = next((e for e in (c.evidence or []) if e in grounded), "")
            out.append((c.component, proof))
    return out


def partial_components(report, state) -> list[tuple[str, str]]:
    """Components that PARTLY exist and are proven — status 'partial' with
    grounded evidence. Surfaced as "partly built, I'll complete these" so the
    user sees the build EXTENDS what's there instead of restarting. Call AFTER
    ground_inventory (unprovable partials are downgraded to missing first, so
    every 'partial' left here is grounded)."""
    grounded = _grounded(state)
    out: list[tuple[str, str]] = []
    for c in (report.component_inventory or []):
        if c.status == "partial":
            proof = next((e for e in (c.evidence or []) if e in grounded), "")
            out.append((c.component, proof))
    return out


_TOPIC_WORDS = (
    "provider", "llm", "model", "auth", "authentication", "database", "db",
    "orm", "framework", "queue", "cache", "endpoint", "api", "bedrock",
    "openai", "anthropic", "gemini",
)


def _question_topic_grounded(question: str, report, state) -> bool:
    """True if the code plausibly ANSWERS this stack question — i.e. discovery
    grounded a complete/partial component (with real evidence) on the same
    topic. If nothing grounded matches, the question is a legitimate open
    decision and must NOT be hard-blocked."""
    ql = (question or "").lower()
    topics = [w for w in _TOPIC_WORDS if w in ql]
    if not topics:
        return False
    grounded = _grounded(state)
    for c in (report.component_inventory or []):
        if c.status not in ("complete", "partial"):
            continue
        blob = (f"{c.component} {getattr(c, 'notes', '')}").lower()
        if any(tp in blob for tp in topics) and any(
            e in grounded for e in (c.evidence or [])
        ):
            return True
    return False


def readiness_floor() -> int:
    """Soft-warn threshold (score below this warns, never blocks)."""
    return 60


def render_blockers_customer(blockers, lang="en") -> list[str]:
    """Plain-language, CUSTOMER-facing rendering of build blockers.

    Internal pipeline terms (grounded evidence / discovery / inventory /
    re-index) NEVER reach the customer — those live only in the `tech` field
    for logs & audit. Each blocker is restated as something the customer can
    actually understand and act on. Tolerates legacy str blockers."""
    ar = (lang or "").startswith("ar")
    out: list[str] = []
    for blk in (blockers or []):
        if isinstance(blk, str):  # legacy shape — show as-is
            out.append(f"   • {blk}")
            continue
        kind = (blk or {}).get("kind", "")
        if kind == "component":
            name = blk.get("component", "")
            if ar:
                line = (f"«{name}» — ما قدرت أتأكد إذا هاد القسم موجود أصلاً "
                        f"بمشروعك، فما رح أخاطر وأتخطّاه.")
            else:
                line = (f'"{name}" — I couldn\'t confirm whether this part '
                        f"already exists in your project, so I won't risk "
                        f"skipping it.")
        elif kind == "project":
            proj = blk.get("project", "")
            if ar:
                line = f"لسا ما مسحت مشروع «{proj}» كامل."
            else:
                line = f'I haven\'t fully scanned project "{proj}" yet.'
        elif kind == "question":
            if ar:
                line = "سألت شي مشروعك بجاوب عليه — المفروض ألاقيه بنفسي."
            else:
                line = ("I asked something your project already answers — "
                        "I should find that myself.")
        else:
            line = (blk or {}).get("tech", "")
        out.append(f"   • {line}")
    return out


def customer_next_step(lang="en") -> str:
    """The single, jargon-free next action a customer can take to unblock."""
    ar = (lang or "").startswith("ar")
    if ar:
        return ("👉 الخطوة الجاية: ابعت /feature لأعيد فحص مشروعك، وبعدها ابعت "
                "«build» مرة تانية.")
    return ("👉 Next: reply /feature so I can re-scan your project, then send "
            '"build" again.')


def render_readiness(score, breakdown, gate_ok, blockers, lang="en") -> list[str]:
    """Proposal lines: score breakdown + any hard blockers. Pure, localized."""
    ar = (lang or "").startswith("ar")
    b = breakdown or {}
    head = ("🎯 جاهزية التصميم: " if ar else "🎯 Design readiness: ") + f"{score}/100"
    lines = [
        head,
        (f"   Grounding {b.get('grounding', 0)}/30 · "
         f"Clarity {b.get('clarity', 0)}/20 · "
         f"Questions {b.get('questions', 0)}/15 · "
         f"Evidence {b.get('inventory', 0)}/15 · "
         f"Buildability {b.get('buildability', 0)}/20"),
    ]
    if not gate_ok and blockers:
        lines.append("⛔ قبل ما أبني، لازم أتأكد من:" if ar
                     else "⛔ Before I can build, I need to confirm:")
        lines += render_blockers_customer(blockers, lang)
        lines.append(customer_next_step(lang))
    return lines
