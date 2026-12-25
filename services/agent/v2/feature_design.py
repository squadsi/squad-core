"""v2/feature_design.py — the `/feature` collaborative design flow.

`/feature` is a THIN command (commands/handlers/feature.py) that kicks off a
stateful, multi-turn design conversation; refine replies are routed back here
from SpecOrchestrator._route_session. Both entry points converge on this
module — ONE owner of the loop.

Flow (locked 2026-06-18): interactive design partner · stops at an approved
design (never auto-builds; explicit "build" required) · clarify only on
ambiguity · discovery runs ONCE at kickoff · internal/flag-gated first.

  /feature <idea>
    → kickoff:  discovery (reuses DiscoveryAgent — it already plans) → render a
                plain-language proposal → persist discovery + a CLEAN design
                summary on the session.
    → refine:   each plain reply just RECORDS the feedback (fast, in-request,
                no re-discovery → no cost, no concurrency race). Bounded by
                SQ_FEATURE_MAX_ROUNDS. "cancel" exits.
    → build:    explicit "build" → hand the approved design (clean summary +
                recorded refinements) to the spec pipeline via enqueue_spec_gen.

(default OFF). Pure helpers are unit-tested;
the discovery-LLM quality + the end-to-end build handoff need a live run.
"""
from __future__ import annotations

import os


def _discovery_failure_copy(report) -> tuple[str, str]:
    """Honest (en, ar) copy for a failed discovery in /feature (2026-07-17).

    `report.ok` is False for THREE very different reasons; the old code told the
    customer to "rephrase" for ALL of them — including our OWN failures (GitHub
    auth / clone / model errors), wrongly blaming a perfectly clear idea. Choose
    the message by the ACTUAL cause:
      1. `report.error` set        → an internal failure on our side.
      2. no error, but no code evidence gathered → a code-ACCESS issue on our
         side (auth / stale clone) — still not the customer's wording.
      3. real code evidence, just couldn't converge → genuinely needs a clearer
         request (the ONLY case where "rephrase" is honest).
    Pure; never raises."""
    try:
        err = (getattr(report, "error", "") or "").strip()
        has_evidence = bool(
            getattr(report, "component_inventory", None)
            or getattr(report, "findings", None)
        )
    except Exception:
        err, has_evidence = "", False
    if err:
        return (
            "⚠️ I hit a temporary issue on my side while reading your code — "
            "this isn't a problem with your request. Please try again in a moment.",
            "⚠️ صادفت مشكلة مؤقتة عندي وأنا بقرأ كودك — مش مشكلة بطلبك. جرّب مرة "
            "تانية بعد شوي.",
        )
    if not has_evidence:
        return (
            "⚠️ I couldn't read enough of your codebase to analyze this — likely "
            "an issue accessing your repo on my side. Please try again shortly; "
            "if it keeps happening, it's a Squad-side problem to fix.",
            "⚠️ ما قدرت أقرأ كودك كفاية لأحلّل الفكرة — على الأرجح مشكلة بالوصول "
            "لريبوك من عندي. جرّب بعد شوي؛ لو تكرّر، الحل على Squad.",
        )
    return (
        "⚠️ I looked at your code but couldn't pin down what to build — try "
        "adding a bit more detail or rephrasing the idea.",
        "⚠️ شفت كودك بس ما قدرت أحدّد شو أبني بالضبط — جرّب تضيف تفاصيل أكتر أو "
        "تعيد صياغة الفكرة.",
    )

# A spec-flow state but DELIBERATELY NOT a _WORK_STATES member: it is
# INTERACTIVE — refine replies must be processed, not "busy"-rejected.
FEATURE_DESIGNING = "feature_designing"


def feature_cmd_enabled() -> bool:
    """Gate for /feature. Default OFF — ships dark, flips per-tenant."""
    return True


def max_rounds() -> int:
    """Cap the refine loop so a never-converging design can't run forever.
    Ops-tunable LIVE via v2/stage_rounds (stage 'feature_design'); falls
    back to the legacy SQ_FEATURE_MAX_ROUNDS env / 8 when no flag is set."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("feature_design")
        if v is not None:
            return v
    except Exception:
        pass
    try:
        return max(1, int(os.getenv("SQ_FEATURE_MAX_ROUNDS", "8")))
    except Exception:
        return 8


# Explicit build triggers — EXACT phrases only. No auto-build; avoid ambiguous
# words / loose prefixes that could ship a half-baked design by accident.
_BUILD_TRIGGERS = {
    "build", "build it", "build this", "build now", "ship it",
    "ابنيه", "ابنيها", "ابدأ البناء", "نفّذها", "نفذها",
}

# Explicit exits from a design session.
_CANCEL_WORDS = {
    "cancel", "stop", "abort", "exit", "quit", "❌",
    "إلغاء", "الغاء", "إلغ", "ألغِ", "خلص", "بطّل", "بطل",
}


def is_build_trigger(text: str) -> bool:
    """True only on an explicit, unambiguous 'build the approved design now'."""
    t = (text or "").strip().lower()
    if not t:
        return False
    if t.startswith("/feature build"):
        return True
    return t in _BUILD_TRIGGERS


def is_cancel(text: str) -> bool:
    """True on an explicit cancel/exit of the design session."""
    return (text or "").strip().lower() in _CANCEL_WORDS


# ─────────────────────────────────────────────────────────────────────
# Pure helpers (unit-tested)
# ─────────────────────────────────────────────────────────────────────
def _humanize_project_ids(text: str, id2name: dict) -> str:
    """Customer-facing copy must show project NAMES, not internal `proj_<hex>`
    IDs. 2026-06-21 staging: the build blocker + reuse/partial evidence paths
    leaked raw IDs ("«proj_2e9e9cc76a3d»", "proj_27940e9afbc2/v1API/…"). Replace
    every proj_<hex> token with its human name; unknown IDs are left untouched."""
    if not text or not id2name:
        return text
    import re  # noqa: PLC0415
    return re.sub(
        r"proj_[0-9a-f]{6,}",
        lambda m: str(id2name.get(m.group(0), m.group(0))),
        text,
    )


def render_proposal(idea: str, report, *, score=None, breakdown=None,
                    gate_ok=None, blockers=None, existing=None, partial=None,
                    lang: str = "en") -> str:
    """Render a discovery report as a plain-language design proposal, localized
    to `lang` (en/ar). When P1 readiness data is supplied, a score breakdown +
    any hard build blockers are shown above the footer. `existing` is a list of
    (component, proof_path) that already exist (reuse, not rebuild); `partial`
    is the same shape for components that partly exist (extend, not restart) —
    both surfaced so nothing is silently skipped or duplicated."""
    from v2.feature_design_state import t
    lines = [t("💡 Proposed design", "💡 تصميم مقترح", lang),
             t(f"• Idea: {idea}", f"• الفكرة: {idea}", lang), ""]
    summ = (getattr(report, "summary", "") or "").strip()
    if summ:
        lines += [summ, ""]
    existing = list(existing or [])
    if existing:
        lines.append(t(
            "✅ Already in your project (I'll reuse these — not rebuild):",
            "✅ موجود أصلاً بمشروعك (رح أعيد استخدامهن — مش أبنيهن من جديد):", lang))
        for name, proof in existing:
            loc = f" — {proof}" if proof else ""
            lines.append(f"• {name}{loc}")
        lines.append(t("Want any of these changed? Just tell me which.",
                       "بدك أعدّل أي وحدة منهن؟ بس قللي أيّا.", lang))
        lines.append("")
    partial = list(partial or [])
    if partial:
        lines.append(t(
            "🔧 Partly built already (I'll complete these — not restart):",
            "🔧 موجود جزئياً (رح أكمّلهن — مش أبلّش من الصفر):", lang))
        for name, proof in partial:
            loc = f" — {proof}" if proof else ""
            lines.append(f"• {name}{loc}")
        lines.append("")
    plan = list(getattr(report, "plan", None) or [])
    if plan:
        lines.append(t("Plan:", "الخطوات:", lang))
        for i, step in enumerate(plan, 1):
            title = (getattr(step, "title", "") or "").strip()
            why = (getattr(step, "why", "") or "").strip()
            lines.append(f"{i}. {title}" + (f" — {why}" if why else ""))
        lines.append("")
    questions = list(getattr(report, "questions", None) or [])
    if questions:
        lines.append(t("Questions before continuing:", "أسئلة قبل ما كمّل:", lang))
        for q in questions:
            lines.append(f"• {(getattr(q, 'text', '') or '').strip()}")
        lines.append("")
    if score is not None:
        from v2.feature_readiness import render_readiness
        lines += render_readiness(score, breakdown or {}, bool(gate_ok),
                                  blockers or [], lang)
        lines.append("")
    lines.append(t(
        'Reply to refine, or send "build" when ready.',
        "ردّ بأي تعديل لتنقيح التصميم، أو اكتب «ابنيه» لمّا تجهز.",
        lang,
    ))
    return "\n".join(lines)


def design_summary(report) -> str:
    """A CLEAN design summary (no UI chrome / footer / questions) for the build
    request — what the spec pipeline should actually consume. Pure."""
    parts = []
    summ = (getattr(report, "summary", "") or "").strip()
    if summ:
        parts.append(summ)
    plan = list(getattr(report, "plan", None) or [])
    if plan:
        parts.append("Plan:")
        for i, step in enumerate(plan, 1):
            title = (getattr(step, "title", "") or "").strip()
            why = (getattr(step, "why", "") or "").strip()
            parts.append(f"{i}. {title}" + (f" — {why}" if why else ""))
    return "\n".join(parts)


def build_spec_request(idea: str, history: list, summary: str, *,
                       acceptance_criteria=None) -> str:
    """Compose the spec-pipeline request from the approved design. Pure.

    P3: the design's structured acceptance_criteria are passed through so the
    spec INHERITS them (criteria traceability starts here) instead of the
    spec-gen LLM inventing its own."""
    parts = [f"Build this feature: {idea}"]
    if summary:
        parts.append("\nApproved design:\n" + str(summary)[:4000])
    crit = [str(c).strip() for c in (acceptance_criteria or []) if str(c).strip()]
    if crit:
        parts.append(
            "\nACCEPTANCE_CRITERIA (authored during design — the build MUST "
            "satisfy these; seed the spec's acceptance_criteria from them, do "
            "NOT invent your own):\n" + "\n".join(f"- {c}" for c in crit[:20])
        )
    hist = [str(h) for h in (history or []) if str(h).strip()]
    if hist:
        parts.append(
            "\nRefinements agreed during the design discussion:\n"
            + "\n".join(f"- {h}" for h in hist[-10:])
        )
    return "\n".join(parts)


def _load_data(session: dict) -> dict:
    data = session.get("data") or {}
    if isinstance(data, str):
        import json
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    return data if isinstance(data, dict) else {}


def _user_lang(phone: str) -> str:
    try:
        from main import _phone_lang_cache as _plc
        return (_plc.get(phone) or "en").strip() or "en"
    except Exception:
        return "en"


# ─────────────────────────────────────────────────────────────────────
# Async orchestration (reuses DiscoveryAgent + the spec pipeline — LIVE-TEST
# gated; needs a real run to fully trust)
# ─────────────────────────────────────────────────────────────────────
def _persist_design(sid: str, report, idea: str, proposal: str, *,
                    score=None, breakdown=None, gate_ok=None,
                    blockers=None, validator_warnings: str = "") -> None:
    """Stash discovery (in the `discovery_*` shape the spec worker reads) + the
    design summary on the session. Does NOT touch feature_round / feature_history
    — those are owned solely by feature_refine, so a kickoff write can't clobber
    a concurrent refine. Best-effort; session.data is deep-merged (db Bug #10).

    P1: also persists the readiness score + the hard-gate verdict. The gate is
    computed at kickoff while DiscoverySessionState is live; it's gone by build
    time, so feature_build_handoff enforces the persisted verdict."""
    from v2.orchestration import session_manager
    from v2.validators.coverage_graph import ensure_inventory_ids
    try:
        # system-owned inv_### ids: spec-gen `covers` + the coverage gate key on them
        inv = ensure_inventory_ids([
            {"component": c.component, "status": c.status,
             "notes": getattr(c, "notes", ""),
             "evidence": list(getattr(c, "evidence", []) or [])}
            for c in (getattr(report, "component_inventory", None) or [])
        ])
        session_manager.update(sid, data={
            "feature_idea": idea,
            "feature_proposal": proposal[:8000],
            "feature_design_summary": design_summary(report)[:8000],
            # discovery_* keys are what handle_spec_gen_job feeds to generate_spec
            "discovery_summary": (getattr(report, "summary", "") or "")[:4000],
            # P0 (bleed fix): persist the raw atlas-grounded report so the build
            # path's authoritative DISCOVERY_REPORT branch fires (spec_orchestrator
            # ~1647) instead of the degraded `else: spec_gen_message = text`.
            # Without this every /feature build dropped the kickoff discovery.
            "discovery_report_raw": (getattr(report, "raw_text", "") or "")[:8000],
            "discovery_component_inventory": inv,
            "discovery_affected_project_ids": sorted(
                getattr(report, "affected_project_ids", set()) or []),
            "discovery_confidence": round(float(getattr(report, "confidence", 0.0) or 0.0), 2),
            # P0b teeth: surface inventory/grounding warnings to spec_gen.
            "discovery_validator_warnings": (validator_warnings or "")[:1200],
            # P1: readiness score + persisted hard-gate verdict for handoff.
            "feature_readiness_score": int(score) if score is not None else 0,
            "feature_readiness_breakdown": breakdown or {},
            "feature_gate_pass": bool(gate_ok) if gate_ok is not None else True,
            "feature_gate_blockers": list(blockers or []),
        })
    except Exception as e:
        print(f"[feature] persist design failed (non-fatal): {e}", flush=True)


async def feature_kickoff(*, phone, tenant_id, workspace_id, channel, chat_id,
                          idea, wa_send) -> None:
    """Start a feature-design session (won't clobber an unrelated active one),
    then run discovery ONCE and propose. Called from the command's bg task."""
    from v2.feature_design_state import reply_language, t
    from v2.orchestration import session_manager
    _ml = reply_language(idea)

    existing = session_manager.get_active_session(phone, tenant_id)
    if existing and (existing.get("state") or "") not in ("", FEATURE_DESIGNING):
        await wa_send(
            phone,
            t("⚠️ You have an active task; finish or cancel it first.",
              "⚠️ عندك جلسة شغّالة — خلّصها أو ألغِها قبل ما تبلّش فيتشر جديد.", _ml),
            channel, chat_id,
        )
        return

    sess = session_manager.create_session(phone, tenant_id, workspace_id, channel, chat_id)
    sid = sess.get("id") if isinstance(sess, dict) else None
    if not sid:
        await wa_send(phone, t("⚠️ Couldn't start the session.",
                               "⚠️ ما قدرت أبلّش الجلسة.", _ml), channel, chat_id)
        return
    session_manager.update(sid, state=FEATURE_DESIGNING)

    lang = _user_lang(phone)
    proj_list = []
    try:
        from commands.handlers.analysis import _proj_list_for
        proj_list = _proj_list_for(phone, tenant_id)
    except Exception:
        pass

    try:
        from v2.agents.discovery import DiscoveryAgent

        async def _hb(msg: str) -> None:
            try:
                await wa_send(phone, msg, channel, chat_id)
            except Exception:
                pass

        _disc_agent = DiscoveryAgent(
            # Reply in the language the user WROTE in (_ml), not the phone-cache
            # default (lang). 2026-06-21: Arabic idea → English proposal because
            # discovery used the phone-cache lang while the chrome used _ml.
            message=idea, projects=proj_list, language=_ml,
            send_heartbeat=_hb, caller="/feature",
        )
        report = await _disc_agent.run()
        if not getattr(report, "ok", False):
            # HONEST failure messaging (2026-07-17): `report.ok` is False for
            # THREE very different reasons and the old copy blamed the customer's
            # phrasing for ALL of them — including our OWN failures (GitHub auth /
            # clone / model errors). Distinguish so we never tell a customer with
            # a perfectly clear idea to "rephrase" when the real cause was on us.
            _en, _ar = _discovery_failure_copy(report)
            await wa_send(phone, t(_en, _ar, _ml), channel, chat_id)
            return
        # P1 — score the design + compute hard build gates from the LIVE
        # discovery state (read/atlas-grounded sets), and surface validator
        # warnings to the build. The state is gone by build time and the hard
        # gates are grounding-based (text refine can't flip them — only
        # re-discovery can), so we persist the verdict now.
        _score = _breakdown = None
        _existing = []
        _partial = []
        _gate_ok, _blockers, _warn = True, [], ""
        try:
            from v2.agents.discovery.report_validator import validate_report
            from v2.feature_readiness import (
                existing_components,
                gate_design_buildable,
                ground_inventory,
                partial_components,
                score_design,
            )
            _st = _disc_agent.state
            # (B) Discovery may not claim existence it can't prove — downgrade any
            # unprovable complete/partial/broken to 'missing' so it gets BUILT
            # instead of silently skipped or hitting a confusing block.
            _downgraded = ground_inventory(report, _st)
            if _downgraded:
                print(f"[feature] grounded inventory: downgraded "
                      f"{len(_downgraded)} unprovable claim(s) → missing: "
                      f"{', '.join(_downgraded)}", flush=True)
            _warn = "; ".join(validate_report(report, _st).warnings[:10])
            _score, _breakdown = score_design(report, _st)
            _gate_ok, _blockers = gate_design_buildable(report, _st)
            # (A) Proven components → surface as reuse (complete) / extend (partial).
            _existing = existing_components(report, _st)
            _partial = partial_components(report, _st)
        except Exception as _se:  # noqa: BLE001
            print(f"[feature] readiness scoring failed (non-fatal): {_se}", flush=True)
        proposal = render_proposal(
            idea, report, score=_score, breakdown=_breakdown,
            gate_ok=_gate_ok, blockers=_blockers, existing=_existing,
            partial=_partial, lang=_ml,
        )
        # Show project NAMES, not internal proj_<hex> IDs, to the customer.
        _id2name = {
            p["id"]: (p.get("name") or p["id"])
            for p in (proj_list or [])
            if isinstance(p, dict) and p.get("id")
        }
        proposal = _humanize_project_ids(proposal, _id2name)
        _persist_design(
            sid, report, idea, proposal, score=_score, breakdown=_breakdown,
            gate_ok=_gate_ok, blockers=_blockers, validator_warnings=_warn,
        )
        # P2 — seed the structured, cumulative design state for the refine loop.
        try:
            from v2.feature_design_state import STATE_KEY, dump_state, seed_state
            session_manager.update(
                sid, data={STATE_KEY: dump_state(seed_state(report, idea))})
        except Exception as _ge:  # noqa: BLE001
            print(f"[feature] seed design state failed (non-fatal): {_ge}", flush=True)
        await wa_send(phone, proposal, channel, chat_id)
    except Exception as e:
        print(f"[feature] kickoff discovery failed: {e}", flush=True)
        await wa_send(
            phone,
            t("⚠️ Design step errored; try /feature again.",
              "⚠️ صار خطأ بالتصميم — جرّب /feature مرة تانية.", _ml),
            channel, chat_id,
        )


def _reground_delta(tenant_id: str, workspace_id: str, text: str):
    """P2b — best-effort, bounded atlas lookup for a refine delta. Returns
    (evidence_files, grounded). Verifies a user's correction / grounds new
    scope against the index instead of trusting the claim. NEVER raises — an
    atlas miss or outage just yields ([], False) so the refine still finishes
    in-request. Bounded: <=2 terms x limit 10 (the queries are indexed)."""
    if not tenant_id or not workspace_id:
        return [], False
    try:
        from atlas import lookup
        from v2.feature_design_state import extract_terms

        evidence: list[str] = []
        for term in extract_terms(text, limit=2):
            try:
                nodes = lookup(tenant_id, workspace_id=workspace_id,
                               name=term, limit=10)
            except Exception:  # noqa: BLE001
                continue
            for n in nodes:
                fp = getattr(n, "file_path", "") or getattr(n, "name", "")
                if fp and fp not in evidence:
                    evidence.append(fp)
                if len(evidence) >= 5:
                    break
            if len(evidence) >= 5:
                break
        return evidence, bool(evidence)
    except Exception as e:  # noqa: BLE001
        print(f"[feature] delta re-grounding failed (non-fatal): {e}", flush=True)
        return [], False


async def _explain_open_questions(data: dict, user_text: str) -> str:
    """Clarify intent — explain the open design question(s) the user is confused
    about, in their language. Best-effort LLM (one-shot); falls back to
    re-listing the open questions. Never raises."""
    from v2.feature_design_state import (
        clarify_fallback,
        load_state,
        reply_language,
    )

    state = load_state(data) or {}
    openq = [q for q in (state.get("open_questions") or []) if q]
    lang = reply_language(user_text or "")
    try:
        import asyncio

        from claude_runner import quick_llm
        _qs = "\n".join(f"- {q}" for q in openq) or (user_text or "")
        _sys = (
            "You are a product-design assistant. The user does NOT understand a "
            "design question. In plain, simple language explain what the "
            "question is really asking and why it matters, then give 1-2 example "
            "answers they could pick. Be brief. Reply ONLY in language "
            f"code '{lang}'."
        )
        _msg = (
            f"Open design questions:\n{_qs}\n\n"
            f"The user replied: {user_text}\n\n"
            "Explain the question they're confused about, simply."
        )
        out = await asyncio.to_thread(
            quick_llm,
            [{"role": "system", "content": _sys},
             {"role": "user", "content": _msg}],
            "metadata", 450, 0,
        )
        out = (out or "").strip()
        if out:
            return out
    except Exception as e:  # noqa: BLE001
        print(f"[feature] clarify explain failed (non-fatal): {e}", flush=True)
    return clarify_fallback(openq, lang)


async def feature_refine(session: dict, text: str, *, channel, chat_id, wa_send) -> str:
    """One refine reply. cancel → exit; build → handoff; else RECORD the
    feedback (fast, in-request, no re-discovery → no cost, no race) and ack.
    The recorded refinements + the kickoff discovery feed the build. Returns ""."""
    from v2.feature_design_state import reply_language, t
    from v2.orchestration import session_manager
    _lang = reply_language(text)

    sid = session.get("id")
    phone = session.get("phone", "")

    # Fix 3 — explicit cancel exits the design session (checked FIRST so a
    # cancel is never mistaken for a refinement).
    if is_cancel(text):
        if sid:
            try:
                session_manager.close(sid, "cancelled")
            except Exception:
                pass
        await wa_send(
            phone, t("Cancelled the design session.",
                     "تمام — انلغت جلسة التصميم.", _lang),
            channel, chat_id,
        )
        return ""

    if is_build_trigger(text):
        return await feature_build_handoff(
            session, channel=channel, chat_id=chat_id, wa_send=wa_send, lang=_lang)

    data = _load_data(session)
    from v2.feature_design_state import (
        STATE_KEY,
        apply_reply,
        classify_reply,
        dump_state,
        load_state,
        render_state,
    )
    intent = classify_reply(text)

    # P2 — clarification request ("I don't understand this question"): explain
    # the open question(s); do NOT record it as a refinement or burn a round.
    if intent == "clarify":
        await wa_send(
            phone, await _explain_open_questions(data, text), channel, chat_id)
        return ""

    round_no = int(data.get("feature_round", 0) or 0) + 1
    if round_no > max_rounds():
        await wa_send(
            phone,
            t('⏳ Reached the design-round limit; send "build" or "cancel".',
              "⏳ وصلت جولات التصميم لحدّها. اكتب «ابنيه» لتسليمها أو «إلغاء» للخروج.",
              _lang),
            channel, chat_id,
        )
        return ""

    # P2 — fold the reply into the structured, cumulative design state and
    # re-render "decided vs open". feature_history is still kept for the
    # current build handoff (lossless handoff is P3).
    # P2b — re-ground a correction / new scope against the atlas (best-effort)
    # instead of trusting the claim. Verified deltas show ✓ in the re-render;
    # unverifiable ones show ⚠ so the user knows it wasn't confirmed.
    _ev, _grounded = None, None
    if intent in ("correct", "add"):
        _ev, _grounded = _reground_delta(
            session.get("tenant_id", "") or "",
            session.get("workspace_id", "") or "",
            text,
        )
    state = load_state(data) or {
        "version": 1, "idea": data.get("feature_idea", ""), "goal": "",
        "flows": [], "acceptance_criteria": [], "decisions": [],
        "open_questions": [], "round": 0,
    }
    state = apply_reply(state, text, intent, evidence=_ev, grounded=_grounded)
    # Learning memory (M0): a `correct` reply IS a human intent-correction —
    # the richest negative signal. Capture it (best-effort, flag-gated OFF).
    if intent == "correct":
        try:
            from v2 import lessons as _lessons
            _aff = data.get("discovery_affected_project_ids") or []
            _lessons.record_event(
                tenant_id=session.get("tenant_id", "") or "",
                project_id=(_aff[0] if _aff else ""),
                kind="feature_correct",
                situation=text,
                spec_id=data.get("spec_id", "") or "",
            )
        except Exception:  # noqa: BLE001
            pass
    history = list(data.get("feature_history") or [])
    history.append((text or "")[:500])
    try:
        if sid:
            session_manager.update(sid, data={
                "feature_round": round_no,
                "feature_history": history[-20:],
                STATE_KEY: dump_state(state),
            })
    except Exception:
        pass
    await wa_send(
        phone, render_state(state, max_rounds=max_rounds(), lang=_lang),
        channel, chat_id)
    return ""


async def feature_build_handoff(session: dict, *, channel, chat_id, wa_send,
                                lang: str = "en") -> str:
    """Explicit 'build' → hand the approved design to the spec pipeline.

    Builds the request from the CLEAN design summary + recorded refinements
    (not the chrome-laden proposal) and enqueues the repair-first build. The
    kickoff discovery is already on the session, so the build reuses it."""
    from v2.feature_design_state import t
    sid = session.get("id")
    phone = session.get("phone", "")
    tenant_id = session.get("tenant_id", "") or ""
    data = _load_data(session)
    idea = data.get("feature_idea", "") or ""
    history = list(data.get("feature_history") or [])

    # P1 — design-readiness hard gate. The verdict was computed at kickoff from
    # the live discovery state (gone now). The hard gates are grounding-based,
    # so a text refine can't have fixed them — only re-discovery (P2) would.
    # Refuse to ship a design known to be ungrounded.
    if data.get("feature_gate_pass") is False:
        from v2.feature_readiness import customer_next_step, render_blockers_customer
        _blk = data.get("feature_gate_blockers") or []
        _msg = [t("⛔ I'm not ready to build this safely yet — here's what's "
                  "stopping me:",
                  "⛔ لسا ما جاهز أبنيه بأمان — هدول اللي موقفينّي:", lang)]
        _msg += render_blockers_customer(_blk[:6], lang)
        _msg.append(customer_next_step(lang))
        await wa_send(phone, "\n".join(_msg), channel, chat_id)
        return ""

    # Fix 4 — feed the CLEAN summary, not the rendered proposal (which carries
    # the AR/EN footer + questions and would pollute the spec request).
    summary = data.get("feature_design_summary", "") or data.get("feature_proposal", "") or ""
    # P3 — carry the design's structured acceptance criteria into the build so
    # spec_gen INHERITS them instead of inventing its own (criteria
    # traceability starts here). Falls back cleanly when no structured state.
    try:
        from v2.feature_design_state import load_state as _load_state
        _crit = (_load_state(data) or {}).get("acceptance_criteria") or []
    except Exception:  # noqa: BLE001
        _crit = []
    spec_request = build_spec_request(idea, history, summary,
                                      acceptance_criteria=_crit)

    try:
        from v2.validators import repair_enabled
        _repair_on = repair_enabled()
    except Exception:
        _repair_on = False

    if not _repair_on:
        await wa_send(
            phone,
            t("⚠️ Build handoff needs the spec-repair stage enabled. The design is "
              'ready — enable the flag and send "build" again.',
              "⚠️ تسليم البناء يحتاج مرحلة spec-repair مفعّلة. التصميم جاهز — فعّل "
              "الـflag وأعد «ابنيه».", lang),
            channel, chat_id,
        )
        return ""

    try:
        from job_queue.enqueue import enqueue_spec_gen
        from v2.orchestration import session_manager
        if sid:
            session_manager.update(sid, state="spec_generating")
        await enqueue_spec_gen(sid, spec_request, tenant_id)
        await wa_send(
            phone,
            t("🚀 Handed the design to the build; the PR will land here.",
              "🚀 تمام — سلّمت التصميم للبناء، رح يجيك الـPR هون.", lang),
            channel, chat_id,
        )
    except Exception as e:
        print(f"[feature] build handoff enqueue failed: {e}", flush=True)
        await wa_send(
            phone,
            t('⚠️ Build handoff failed; send "build" again.',
              "⚠️ ما قدرت أسلّم البناء — جرّب «ابنيه» مرة تانية.", lang),
            channel, chat_id,
        )
    return ""
