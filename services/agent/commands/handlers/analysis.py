"""commands/handlers/analysis.py — /analyze and /build.

`/analyze <text>` runs the read-only discovery pass on demand, PERSISTS
the report (ref code AN-XXXXXX), and sends it back — so it can be reused.
`/build AN-XXXXXX` replays a saved analysis as pre-computed grounding and
runs the normal spec pipeline (card → approve → execute → PR) WITHOUT
re-investigating.

Both are (default off) — when off they
report as unknown commands, so the feature ships dark and flips per-tenant.

Slow work (discovery is 30–90s) runs in a background task; the handler
returns an immediate ack and the result is pushed via `wa_send`, matching
how specs deliver async results.
"""
from __future__ import annotations

import asyncio

from ..context import CommandContext
from ..registry import register_handler
from ..result import CommandResult


def _enabled() -> bool:
    return True


def _user_role(phone: str) -> str:
    """The asker's stored role (drives role-aware rendering). Defaults to
    tech_support — same fallback the orchestrator's _resolve_role uses."""
    try:
        from identity.resolver import get_user
        return ((get_user(phone) or {}).get("role") or "").lower() or "tech_support"
    except Exception:
        return "tech_support"


def _parse_role_override(text: str) -> tuple[str, str]:
    """Pull an optional `--as <role>` off the free text. Returns
    (cleaned_query, role_or_empty). Accepts it anywhere in the string;
    the rest is the query."""
    import re
    m = re.search(r"--as\s+([a-zA-Z_]+)", text or "")
    if not m:
        return (text or "").strip(), ""
    role = m.group(1).strip().lower()
    cleaned = (text[: m.start()] + text[m.end():]).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned, role


def _parse_lang_override(text: str) -> tuple[str, str]:
    """Pull an optional `--lang <code>` off the free text (e.g. `--lang ar`).
    Returns (cleaned_query, lang_or_empty). Empty → auto-detect."""
    import re
    m = re.search(r"--lang\s+([a-zA-Z]{2,5})", text or "")
    if not m:
        return (text or "").strip(), ""
    lang = m.group(1).strip().lower()
    cleaned = (text[: m.start()] + text[m.end():]).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned, lang


def _detect_lang(text: str) -> str:
    """Language of the actual request text, using the >=80% script-proportion
    rule (the same policy as /feature) so /ask and /analyze reply in the
    language the user actually WROTE in. Returns '' when there are no letters
    to judge, so _reply_lang can fall back to the caller's profile language.

    A mostly-English request with a stray Arabic word now stays English (the
    old script-based detector flipped to 'ar' on just 3 Arabic chars)."""
    s = text or ""
    if not any(c.isalpha() for c in s):
        return ""  # no letters → inconclusive; let profile language decide
    try:  # ar/en script rule + Latin languages (tr/es/fr/de)
        from v2 import command_reply as _cr
        if _cr.enabled():
            return _cr.question_lang(s)
    except Exception as e:  # noqa: BLE001 — fall back to the script rule
        import logging
        logging.getLogger("squadcode.commands.analysis").debug(
            "question_lang failed: %s", type(e).__name__)
    try:
        from v2.feature_design_state import reply_language
        return reply_language(s)
    except Exception:
        try:
            from v2.language_layer import detect_language
            return (detect_language(s) or "").strip().lower()
        except Exception:
            return ""


def _lang(phone: str) -> str:
    try:
        from identity.resolver import get_user_lang
        return get_user_lang(phone) or "en"
    except Exception:
        return "en"


def _reply_lang(*, override: str, query: str, phone: str) -> str:
    """Decide the reply language. Priority (highest first):
      1. explicit `--lang` override
      2. language DETECTED from the request text (Arabic msg → 'ar')
      3. the caller's stored profile language
      4. 'en'
    This is why an Arabic request gets an Arabic answer even when the
    user's stored profile is English."""
    if override:
        return override
    detected = _detect_lang(query)
    if detected:
        return detected
    return _lang(phone) or "en"


# A discovery report submitted via the `submit_discovery_report` TOOL stores
# its rich fields (plan/findings/inventory) in structured JSON but leaves
# `raw_text` as a stub like this. spec-gen's grounding reads `raw_text`, so
# when it's a stub we must rebuild the grounding from the structured fields
# — otherwise the planner never sees the analysis's imperative plan and
# turns an actionable request into a research-only (→ dropped) spec.
_RAW_STUB_MARKERS = ("[submit_discovery_report tool call]", "[tool call]")


def _grounding_from_report(report: dict) -> str:
    """Serialize a stored discovery_report dict into an imperative grounding
    text spec-gen can plan from: summary + plan steps WITH files_hint +
    key findings. Faithful to the report (no invention)."""
    if not isinstance(report, dict):
        return ""
    parts: list[str] = []
    summary = (report.get("summary") or "").strip()
    if summary:
        parts.append(summary)

    plan = report.get("plan") or []
    plan_lines: list[str] = []
    for step in plan:
        if not isinstance(step, dict):
            continue
        title = (step.get("title") or "").strip()
        if not title:
            continue
        line = f"- {title}"
        files = [str(f).strip() for f in (step.get("files_hint") or []) if str(f).strip()]
        if files:
            line += f"  (files: {', '.join(files[:6])})"
        why = (step.get("why") or "").strip()
        if why:
            line += f" — {why}"
        plan_lines.append(line)
    if plan_lines:
        parts.append("PROPOSED CHANGES (each is an EDIT to make, not research):\n"
                     + "\n".join(plan_lines))

    findings = report.get("findings") or []
    find_lines: list[str] = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        txt = (f.get("text") or "").strip()
        if not txt:
            continue
        loc = (f.get("file") or "").strip()
        lines = (f.get("lines") or "").strip()
        find_lines.append(f"- {txt}" + (f"  ({loc}{':' + lines if lines else ''})" if loc else ""))
    if find_lines:
        parts.append("EVIDENCE:\n" + "\n".join(find_lines[:12]))

    return "\n\n".join(parts).strip()


def _t(key: str, lang: str, **kw) -> str:
    try:
        from i18n.strings import t
        return t(key, lang, **kw)
    except Exception:
        return ""


def _resolve_phone(ctx: CommandContext) -> str:
    """The caller's conversation key (what the project resolver keys on):
    the session key of the channel (a chat add-on keyed by user id → the
    Squad user id; core channels → the sender handle)."""
    from channels.registry import session_key  # noqa: PLC0415
    return session_key(ctx.channel, ctx.user_id, ctx.channel_user_id)


def _proj_list_for(phone: str, tenant_id: str) -> list[dict]:
    """Build the discovery `projects` arg (same shape the orchestrator
    uses) from the caller's workspace. Reuses the proven resolver."""
    from main import _get_spec_orchestrator
    orch = _get_spec_orchestrator()
    projects = orch._get_user_projects(phone, tenant_id) if orch else {}
    return [
        {
            "id": pid,
            "name": (p or {}).get("name", pid),
            "repos": (p or {}).get("repos", {}),
            "domain_urls": list((p or {}).get("domain_urls") or []),
            "tenant_id": (p or {}).get("tenant_id", "") or "",
            "workspace_id": (p or {}).get("workspace_id", "") or "",
        }
        for pid, p in (projects or {}).items()
    ]


# ──────────────────────────────────────────────────────────────────────
# /analyze
# ──────────────────────────────────────────────────────────────────────

@register_handler(
    name="analyze",
    description="Investigate the codebase for a question — saved for reuse",
    scope="tenant_member",
    freetext=True,
)
async def cmd_analyze(ctx: CommandContext, text: str = "") -> CommandResult:

    query = (text or "").strip()
    # Optional overrides parsed off the free text (cheap, pre-ack-safe):
    #   `--as <role>`   → render for a specific role
    #   `--lang <code>` → force the reply language
    # Empty role → auto-detect from the user's stored role in the bg task.
    query, role_override = _parse_role_override(query)
    query, lang_override = _parse_lang_override(query)
    # Reply language: --lang override → language DETECTED from the request
    # → 'en' on the ack path (the stored-profile fallback needs the resolved
    # phone, so it's applied in the background task). This is why an Arabic
    # request gets an Arabic answer even if the profile is English.
    lang = lang_override or _detect_lang(query) or "en"
    if not query:
        return CommandResult.ok(
            _t("analyze_usage", lang)
            or "Usage: /analyze <what should I investigate?>"
        )

    # ── CRITICAL: Slack slash commands must get a response within 3s or
    # Slack shows "the app did not respond". EVERYTHING slow — Slack
    # user→phone resolution (hits the Slack API), the project DB lookup,
    # and the 30–90s discovery — runs in the background task. The ONLY
    # work before the ack is the cheap flag/empty checks above. (Earlier
    # bug: _resolve_phone + _proj_list_for ran pre-ack and blew the 3s
    # budget → /sq-analyze "did not respond" while /sq-help, which does
    # nothing pre-return, worked fine.)
    channel = ctx.channel
    chat_id = ctx.channel_chat_id or ctx.channel_user_id

    async def _run() -> None:
        nonlocal lang
        from shared import wa_send
        from v2 import command_reply as _cr
        _cr.begin("analyze", channel, chat_id, lang)   # reply here, never in another request
        phone = ""
        try:
            from v2 import analysis_store

            # Resolve identity + projects HERE (off the 3s ack path).
            phone = _resolve_phone(ctx)
            # Refine the reply language now that we have the real user:
            # --lang override → detected-from-message → stored profile → en.
            # (On the ack path we only had override/detection; the profile
            # fallback needs the resolved phone.)
            lang = _reply_lang(override=lang_override, query=query, phone=phone)
            _cr.set_lang(lang)
            proj_list = _proj_list_for(phone, ctx.tenant_id)
            if not proj_list:
                await wa_send(
                    phone or chat_id,
                    _t("no_projects", lang)
                    or "⚠️ You have no projects assigned. Contact your admin.",
                    channel, chat_id,
                )
                return
            workspace_id = (proj_list[0].get("workspace_id") or "")

            async def _hb(msg: str) -> None:
                try:
                    await wa_send(phone, msg, channel, chat_id)
                except Exception:
                    pass
            from v2.agents.deep_analysis import (
                DeepAnalysisAgent,
                render_deep_analysis,
            )
            role = role_override or _user_role(phone)
            report = await DeepAnalysisAgent(
                message=query, projects=proj_list, language=lang,
                caller_role=role, send_heartbeat=_hb, caller="/analyze",
            ).run()
            if not getattr(report, "ok", False):
                await wa_send(
                    phone,
                    _t("analyze_failed", lang)
                    or "⚠️ I couldn't finish the analysis because of a problem on our side — nothing was changed, and it's logged for our team.",
                    channel, chat_id,
                )
                return
            row = analysis_store.create_analysis(
                tenant_id=ctx.tenant_id, phone=phone, channel=channel,
                workspace_id=workspace_id, user_message=query, report=report,
            )
            ref = (row or {}).get("ref_code", "")
            body = render_deep_analysis(
                report, role=role, language=lang, projects=proj_list,
            )

            footer = _t("analyze_saved_footer", lang, ref=ref) if ref else ""
            msg = body + (("\n\n" + footer) if footer else "")
            await wa_send(phone, msg, channel, chat_id)
        except Exception as e:  # noqa: BLE001
            print(f"[analyze] background run failed: {e}", flush=True)
            try:
                await wa_send(
                    phone or chat_id,
                    _t("analyze_failed", lang)
                    or "⚠️ Couldn't complete the analysis — try again.",
                    channel, chat_id,
                )
            except Exception:
                pass

    asyncio.create_task(_run())
    return CommandResult.ok(
        _t("analyze_started", lang)
        or "🔍 Looking into it — I'll send what I find in a moment…"
    )


# ──────────────────────────────────────────────────────────────────────
# /ask — guardrailed Q&A about the workspace
# ──────────────────────────────────────────────────────────────────────

@register_handler(
    name="ask",
    description="Ask a question about your workspace — answered meaningfully, saved for reuse",
    scope="tenant_member",
    freetext=True,
)
async def cmd_ask(ctx: CommandContext, text: str = "") -> CommandResult:
    """Answer a member's QUESTION about the workspace in meaningful natural
    language (in the message's language). Refuses ('No Comment') for
    off-workspace / secret-revealing / high-risk questions. The answer is
    saved as ASK-XXXX and can later be turned into a spec/plan via /build.

    Clone of cmd_analyze's shape (ack-first, background work) using the QA
    engine instead of the deep-analysis engine. /analyze is untouched."""

    query = (text or "").strip()
    # Optional `--lang <code>` override (no role override — a Q&A answer
    # adapts to the question, not the asker).
    query, lang_override = _parse_lang_override(query)
    lang = lang_override or _detect_lang(query) or "en"
    if not query:
        return CommandResult.ok(
            _t("ask_usage", lang)
            or "Usage: /ask <your question about the workspace>"
        )

    channel = ctx.channel
    chat_id = ctx.channel_chat_id or ctx.channel_user_id

    async def _run() -> None:
        nonlocal lang
        from shared import wa_send
        from v2 import command_reply as _cr
        # the answer goes where /ask was issued (top-level, or the
        # thread it was typed in), in the question's language — never into another request's
        # thread (ASK-ZMGHRF, 2026-11-09).
        _cr.begin("ask", channel, chat_id, lang)
        phone = ""
        try:
            from v2 import analysis_store
            from v2.agents.qa import QAAgent, render_qa

            phone = _resolve_phone(ctx)
            lang = _reply_lang(override=lang_override, query=query, phone=phone)
            _cr.set_lang(lang)
            proj_list = _proj_list_for(phone, ctx.tenant_id)
            if not proj_list:
                await wa_send(
                    phone or chat_id,
                    _t("no_projects", lang)
                    or "⚠️ You have no projects assigned. Contact your admin.",
                    channel, chat_id,
                )
                return
            workspace_id = (proj_list[0].get("workspace_id") or "")

            async def _hb(msg: str) -> None:
                try:
                    await wa_send(phone, msg, channel, chat_id)
                except Exception:
                    pass

            report = await QAAgent(
                message=query, projects=proj_list, language=lang,
                send_heartbeat=_hb, caller="/ask",
            ).run()

            body = render_qa(report, language=lang, projects=proj_list)

            # Persist + offer /build ONLY for a real, answerable answer. A
            # refusal ('No Comment') or an engine failure is never saved and
            # never gets a build footer (nothing to build, and we don't want
            # an ASK-ref pointing at a refusal).
            ref = ""
            _answerable = bool(getattr(getattr(report, "qa", None), "answerable", False))
            if getattr(report, "ok", False) and _answerable and (report.qa.answer or "").strip():
                row = analysis_store.create_analysis(
                    tenant_id=ctx.tenant_id, phone=phone, channel=channel,
                    workspace_id=workspace_id, user_message=query,
                    report=report, ref_prefix="ASK-",
                )
                ref = (row or {}).get("ref_code", "")
                # remembered so a later «كمّل» / /build can re-derive the
                # request even when the saved row is not available.
                from v2 import ask_build_handoff as _abh
                _abh.remember_ask(phone, tenant_id=ctx.tenant_id, question=query,
                                  answer=report.qa.answer or "", ref=ref, lang=lang)

            footer = _t("ask_saved_footer", lang, ref=ref) if ref else ""
            msg = body + (("\n\n" + footer) if footer else "")
            await wa_send(phone, msg, channel, chat_id)
        except Exception as e:  # noqa: BLE001
            print(f"[ask] background run failed: {e}", flush=True)
            try:
                await wa_send(
                    phone or chat_id,
                    _t("ask_failed", lang)
                    or "⚠️ Couldn't answer that just now — please try again.",
                    channel, chat_id,
                )
            except Exception:
                pass

    asyncio.create_task(_run())
    return CommandResult.ok(
        _t("ask_started", lang)
        or "💭 Looking into your question — I'll reply in a moment…"
    )


# ──────────────────────────────────────────────────────────────────────
# /build AN-XXXX
# ──────────────────────────────────────────────────────────────────────

@register_handler(
    name="build",
    description="Turn a saved analysis into a PR (e.g. /build AN-XXXX)",
    scope="tenant_member",
)
async def cmd_build(ctx: CommandContext, ref: str) -> CommandResult:

    lang = _lang(ctx.channel_user_id)
    # Ack within Slack's 3s budget; the DB lookup, identity resolution,
    # and the whole spec pipeline run in the background (same reason as
    # /analyze above).
    channel = ctx.channel
    chat_id = ctx.channel_chat_id or ctx.channel_user_id
    from v2 import ask_build_handoff as _abh
    # ask-build-handoff (ASK-CP8VYY 2026-11-24): the bare code out of any copied formatting
    # («_`ASK-CP8VYY`_» was looked up verbatim → "no saved analysis"); the "building" line is
    # sent from the background in the language of the saved request (the ack had no way to
    # know it — Slack ids have no stored language → English), and a missing row is re-derived.
    handoff = _abh.enabled()
    ref_code = _abh.clean_ref(ref) if handoff else ref.upper()

    async def _run() -> None:
        nonlocal lang
        from shared import wa_send
        from v2 import analysis_store
        from v2 import command_reply as _cr
        _cr.begin("build", channel, chat_id, lang)   # only /build's OWN new session may thread it
        phone = ""
        try:
            phone = _resolve_phone(ctx)
            row = analysis_store.get_analysis_by_ref(ref_code if handoff else ref, ctx.tenant_id)
            if not row and handoff:
                await _build_without_row(ctx, ref_code, phone, channel, chat_id)
                return
            if not row:
                await wa_send(
                    phone or chat_id,
                    _t("build_analysis_not_found", lang, ref=ref_code)
                    or f"⚠️ No saved analysis `{ref_code}`. Run /analyze first.",
                    channel, chat_id,
                )
                return
            # /build has no free text — detect the reply language from the
            # ORIGINAL request stored on the analysis (so an Arabic /analyze
            # yields an Arabic build), falling back to the stored profile.
            lang = _reply_lang(
                override="", query=row.get("user_message", "") or "", phone=phone,
            )
            _cr.set_lang(lang)
            if handoff:
                await wa_send(phone or chat_id, _t("build_started", lang, ref=ref_code)
                              or f"📐 Building from {ref_code} — I'll send the plan shortly…",
                              channel, chat_id)
            # Rehydrate the discovery_* grounding keys spec-gen reads
            # (it filters session.data for keys startswith "discovery_").
            report = row.get("discovery_report") or {}
            inventory = []
            for c in (report.get("component_inventory") or []):
                if isinstance(c, dict):
                    inventory.append({
                        "component": c.get("component", ""),
                        "status": c.get("status", ""),
                        "notes": c.get("notes", ""),
                    })
            # Grounding text spec-gen plans from. The stored raw_text is a
            # stub when discovery was submitted via the tool path (its rich
            # plan/findings live in structured fields). In that case rebuild
            # the grounding from those fields so the planner sees the
            # imperative plan — without it, an actionable analysis becomes a
            # research-only (→ dropped → "unactionable") spec.
            _raw = (report.get("raw_text", "") or "").strip()
            if (not _raw) or any(m in _raw for m in _RAW_STUB_MARKERS):
                _rebuilt = _grounding_from_report(report)
                if _rebuilt:
                    _raw = _rebuilt
            build_text = row.get("user_message", "") or ""
            if handoff and _abh.qa_answer(report):
                # an /ask answer: the planner builds from the question AND the saved answer
                _raw = _abh.grounding_with_qa(_raw, build_text, _abh.qa_answer(report))
                _intent = _t("build_from_ask_intent", lang) or ""
                if _intent:
                    build_text = f"{build_text}\n\n{_intent}"
            from v2.validators.coverage_graph import ensure_inventory_ids  # noqa: PLC0415
            prefetched = {
                "discovery_report_raw": _raw,
                "discovery_summary": row.get("discovery_summary", "") or "",
                "discovery_affected_project_ids":
                    list(row.get("discovery_affected_project_ids") or []),
                # system-owned inv_### ids: spec-gen `covers` + the coverage gate key on them
                "discovery_component_inventory": ensure_inventory_ids(inventory),
                "discovery_confidence":
                    float(row.get("discovery_confidence") or 0.0),
                "discovery_finished_at": 0.0,
                "discovery_validator_warnings": "",
                "analysis_ref": ref_code,
                "request_lang": lang,   # the PR / card speak the saved request's language
            }

            from main import _get_spec_orchestrator
            orch = _get_spec_orchestrator()
            if orch is None:
                await wa_send(phone, "⚠️ Build is unavailable right now.",
                              channel, chat_id)
                return
            await orch.handle_build_from_analysis(
                phone=phone,
                text=build_text,
                channel=channel, chat_id=chat_id,
                tenant_id=ctx.tenant_id,
                workspace_id=row.get("workspace_id", "") or "",
                prefetched_discovery=prefetched,
            )
            # handle_build_from_analysis sends the spec card via wa_send.
        except Exception as e:  # noqa: BLE001
            print(f"[build] background run failed: {e}", flush=True)
            try:
                await wa_send(phone or chat_id,
                              "⚠️ Couldn't start the build — please try again.",
                              channel, chat_id)
            except Exception:
                pass

    asyncio.create_task(_run())
    if handoff:
        return CommandResult.ok("", payload={"presented": True})  # the localized line follows
    return CommandResult.ok(
        _t("build_started", lang, ref=ref_code)
        or f"📐 Building from {ref_code} — I'll send the plan shortly…"
    )


async def _build_without_row(ctx: CommandContext, ref_code: str, phone: str,
                             channel: str, chat_id: str) -> None:
    """the saved row for `ref_code` is not available. Squad re-derives the
    request itself — the person's newest saved answer (a mistyped / stale code), else the last
    /ask question+answer it remembers for this person, sent through the normal pipeline. Only
    when there is truly nothing does it ask for the request in one line — never a chore
    (no "run /analyze first")."""
    from shared import wa_send
    from v2 import ask_build_handoff as _abh
    from v2 import command_reply as _cr
    latest = _abh.latest_saved(ctx.tenant_id, phone)
    if latest and latest.get("ref_code"):
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.commands.analysis").info(
            "ask_build.row_missing_use_latest", missing=ref_code, ref=latest["ref_code"])
        await cmd_build(ctx, ref=latest["ref_code"])
        return
    mem = _abh.last_ask(phone, ctx.tenant_id)
    lang = _reply_lang(override="", query=(mem or {}).get("question", ""), phone=phone)
    _cr.set_lang(lang)
    if not mem:
        await wa_send(phone or chat_id, _t("build_need_request", lang, ref=ref_code)
                      or f"📐 I couldn't find {ref_code}. Write what you want built in one line and I'll start right away.",
                      channel, chat_id)
        return
    await wa_send(phone or chat_id, _t("build_rederive", lang, ref=ref_code)
                  or "📐 Building from your question in this chat — I'll send the plan shortly…",
                  channel, chat_id)
    from main import _get_spec_orchestrator
    orch = _get_spec_orchestrator()
    if orch is None:
        return
    question = mem.get("question", "")
    answer = mem.get("answer", "")
    text = question + (("\n\n" + (_t("build_from_ask_intent", lang) or "")) if answer else "")
    prefetched = None
    try:
        pl = _proj_list_for(phone, ctx.tenant_id)
        workspace_id = (pl[0].get("workspace_id") if pl else "") or ""
    except Exception as e:  # noqa: BLE001 — the orchestrator resolves the workspace itself
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.commands.analysis").warning("ask_build.workspace_lookup_failed",
                                                          error=str(e)[:160])
        workspace_id = ""
    if answer:
        prefetched = {
            "discovery_report_raw": _abh.grounding_with_qa("", question, answer),
            "discovery_summary": answer[:600], "discovery_affected_project_ids": [],
            "discovery_component_inventory": [], "discovery_confidence": 0.0,
            "discovery_finished_at": 0.0, "discovery_validator_warnings": "",
            "analysis_ref": ref_code, "request_lang": lang,
        }
    await orch.handle_build_from_analysis(
        phone=phone, text=text, channel=channel, chat_id=chat_id,
        tenant_id=ctx.tenant_id, workspace_id=workspace_id,
        prefetched_discovery=prefetched,
    )
