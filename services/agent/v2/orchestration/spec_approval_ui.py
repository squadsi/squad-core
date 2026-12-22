"""
v2/orchestration/spec_approval_ui.py — Slack/WhatsApp rendering for
the spec approval message.

Produces a text payload that slack_formatter turns into an inline
two-button row at the tail: `✅ Approve All | ❌ Cancel`. Per-todo
approve/revise was attempted in Phase A but the multi-line-action
detector in slack_formatter only catches action lines at the tail of
the message — rendering them in the middle of a multi-todo body
displayed as raw emoji text, not buttons, and trained users to type
`approve todo 2` or react with ✅ emoji (session 1adea72b on
2026-04-20). Dropped until Phase B.3 ships per-todo block-kit
buttons as a separate message.

For now: one global Approve All / Cancel at the tail. Separate
Revise button can be added once the formatter supports a 3-button
row; today it's a 2-button inline form so we use the Revise action
name only via the Cancel position when needed — users can also type
"revise" followed by their feedback.

Project IDs (proj_xxxx) are resolved to their human names via the
projects dict passed in by the orchestrator. Raw IDs were showing
up in the rendered output (complaint on 2026-04-20) because the UI
was joining the list without a lookup table.
"""
from __future__ import annotations

import re
from typing import Optional

_REPOS_LINE = re.compile(r"^\s*(?:repos?|projects?)\s*:[^\n]*\n+", re.I)
_TITLE_MAX = 160


def _request_text(user_message) -> str:
    """The request as the requester wrote it, without the CLI / API «Repos: sandbox» routing line."""
    return " ".join(_REPOS_LINE.sub("", str(user_message or ""), count=1).split())


def _short_intent(user_message) -> str:
    """Fallback intent line from the raw request: shortened at a word
    boundary (the old [:200] slice cut the card's first line mid-word)."""
    from v2.message_split import truncate_at_boundary
    return truncate_at_boundary(_request_text(user_message), 200)


def plan_title(spec: dict, analysis: Optional[dict] = None) -> str:
    """PURE. The plan card's title — always a real short summary of the request (live run #2 sent «Here's my plan
    for.»): the analysis intent without Squad's internals, else the request text itself; ≤ 160 chars, cut at a word
    boundary; never empty."""
    from v2.message_split import truncate_at_boundary  # noqa: PLC0415
    a = analysis if isinstance(analysis, dict) else {}
    raw = str(a.get("intent") or "").strip()
    try:
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        intent = _pco.scrub_internal(raw).strip() if raw else ""
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_card").debug("plan_title.scrub_failed", error=type(e).__name__)
        intent = raw
    req = _request_text((spec or {}).get("user_message"))
    for cand in (intent, req):
        t = truncate_at_boundary(" ".join(str(cand or "").split()), _TITLE_MAX).strip()
        if re.search(r"[^\W\d_]{2,}", t):
            return t
    return "your request" if plan_lang(spec or {}) != "ar" else "طلبك"

# Status icons for the per-todo table. The initial approval message
# stamps every row "⏳ pending"; downstream stage transitions
# (analyzing → planning → executing → done/failed) edit the same
# message in place to update icons. The serial-todo pipeline (next
# commit) will wire the in-place edits; for now everything renders as
# pending which is correct at approval time.
_STATUS_ICON = {
    "pending":     "⏳",
    "investigating":"🔍",
    "analyzing":   "🔎",
    "planning":    "🗺️",
    "executing":   "🔄",
    "completed":   "✅",
    "skipped":     "⏭️",
    "failed":      "❌",
    "cancelled":   "🚫",
}

# Risk → emoji. Three tiers, kept tight so the row fits on one line.
_RISK_ICON = {
    "low":    "🟢",
    "medium": "🟡",
    "high":   "🔴",
}

# 10/10 contract Section 4 — todo_type → icon. Helps the customer see
# at a glance what KIND of work each row represents (build vs cleanup
# vs verify) without reading every title.
_TODO_TYPE_ICON = {
    "code_change":     "🛠️",
    "verification":    "✅",
    "cleanup":         "🧹",
    "migration":       "📦",
    "contract_update": "📡",
    "config_change":   "⚙️",
    "test_update":     "🧪",
}


def _todo_meta(t: dict) -> dict:
    """Pull god-mode fields off a todo row.

    The new spec_gen schema (commit 1306666) emits `title`,
    `risk`, `reference_goal`, `sequence_notes`, `edit_project_ids`
    on every todo and the validator stashes them in `todo.data`
    JSONB so `create_todo` persists them via its `data` column.
    This helper reads them back, falling back to the legacy fields
    when a row predates the new schema.
    """
    data = t.get("data") or {}
    if isinstance(data, str):
        import json as _jd
        try:
            data = _jd.loads(data)
        except Exception:
            data = {}
    desc = (t.get("description") or "").strip()
    title = (data.get("title") or "").strip() or desc[:80]
    # `risk` is CLAMPED to the 3-dot icon map (unknown → medium) for the
    # card renderers; `risk_raw` keeps the generator's actual value —
    # spec_gen's _VALID_RISKS includes "critical", and the clamp was
    # silently downgrading it below every risk>="high" check
    # (_spec_is_sensitive missed the MOST sensitive tier).
    risk_raw = (data.get("risk") or "").strip().lower()
    risk = risk_raw if risk_raw in _RISK_ICON else "medium"
    edit_pids = data.get("edit_project_ids") or t.get("project_ids") or []
    if isinstance(edit_pids, str):
        import json as _jp
        try:
            edit_pids = _jp.loads(edit_pids)
        except Exception:
            edit_pids = []
    ref_pids = t.get("reference_project_ids") or []
    if isinstance(ref_pids, str):
        import json as _jr
        try:
            ref_pids = _jr.loads(ref_pids)
        except Exception:
            ref_pids = []
    # 10/10 contract: todo_type + primary_artifact + done_when are the
    # new canonical fields. done_when is also back-filled from the legacy
    # `acceptance` column so older rows still render correctly.
    todo_type = (data.get("todo_type") or "").strip().lower()
    if todo_type not in _TODO_TYPE_ICON:
        todo_type = "code_change"
    primary_artifact = (data.get("primary_artifact") or "").strip()
    done_when = (
        (data.get("done_when") or "").strip()
        or (t.get("acceptance") or "").strip()
    )
    return {
        "title": title,
        "description": desc,
        "risk": risk,
        "risk_raw": risk_raw,
        "todo_type": todo_type,
        "primary_artifact": primary_artifact,
        "done_when": done_when,
        "reference_goal": (data.get("reference_goal") or "").strip(),
        "sequence_notes": (data.get("sequence_notes") or "").strip(),
        "edit_project_ids": edit_pids,
        "reference_project_ids": ref_pids,
    }


def format_spec_approval_message(
    spec: dict,
    todos: list[dict],
    session_id: str = "",
    projects: Optional[dict] = None,
    nontechnical: bool = False,
) -> str:
    """Produce the user-facing approval message for a spec.

    When `nontechnical` is set, the opener gets the plain-language
    WHAT-brief (`_format_legible_brief`). Per LEGIBLE_APPROVAL_TIERED_
    AUTONOMY_PLAN (2026-08-17): the opener is the only authority on WHAT
    was asked, so they must approve — but only in language they can
    read. A non-technical user clicking a dense technical card is
    consent theater; the brief is outcome-framed and jargon-free.

    Technical openers dispatch on the warm-spec-card flag:
      * on  → `_format_warm_card` — conversational, lighter, keeps all
              the info but reads like a teammate, not a ticket.
      * off → `_format_legacy_card` — the dense god-mode table
              (byte-identical to pre-2026-06 output).

    All three paths end in the SAME three-line tail (`✅ … / 📝 … / ❌ …`,
    blank-line-separated, at the absolute tail) so slack_formatter's
    button detector renders Approve/Revise/Cancel either way. The card
    is English-literal and auto-translated downstream by
    `language_layer.translate_from_english` — do NOT localize it here.

    `projects` is the `{project_id: project_dict}` shape the
    orchestrators pass around for resolving project_ids to names.
    """
    def _render(ts: list[dict]) -> str:
        if nontechnical:
            return _format_legible_brief(spec, ts, projects=projects)
        if _owner_card_on(spec):   # one register, no internals, plain step titles
            return _format_owner_card(spec, ts, projects=projects)
        return _format_warm_card(spec, ts, projects=projects)

    # 2026-10-21 (sid 94ea0801): non-code steps are marked "🛠 Manual step" with
    # exact instructions above the tail; no manual step → the legacy card as-is.
    from v2.orchestration.manual_steps import decorate_approval_card  # noqa: PLC0415
    card = decorate_approval_card(_render, spec, todos, projects=projects, technical=not nontechnical)
    # routefix: "🎯 Will change: <Project> (<org/repo>)"; a
    # guessed target adds "I couldn't find X …; I'm assuming Y" + [That's right] /
    # [Choose another project]. Unchanged when the flag is off.
    from v2 import route_target as _rt  # noqa: PLC0415
    card = _rt.decorate_card(card, todos, projects, _rt.route_for_session(session_id),
                             tenant_id=str((spec or {}).get("tenant_id") or ""))
    if not nontechnical and _owner_card_on(spec):
        card = _owner_route_lines(card, spec)
    return with_size_line(card, spec, todos)


def _owner_card_on(spec: dict) -> bool:
    try:
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        return _pco.on(str((spec or {}).get("tenant_id") or ""))
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_card").debug("owner_card_flag_failed", error=type(e).__name__)
        return False


def _owner_route_lines(card: str, spec: dict) -> str:
    """the routing line «🎯 Will change: …» already names the projects — the «Touches N
    projects: …» line under the header would say it twice; its label is our fixed sentence (one slot)."""
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        lines = (card or "").split("\n")
        if not any(ln.startswith("🎯 ") for ln in lines[:4]):
            return card
        S = _slot_for(spec)
        keep = []
        for i, ln in enumerate(lines):
            if i < 5 and _pco.TOUCHES_RX.fullmatch(_cs.strip(ln).strip()):
                continue
            if i < 4 and ln.startswith("🎯 " + _pco.WILL_CHANGE + " "):
                ln = "🎯 " + S(_pco.WILL_CHANGE) + ln[len("🎯 " + _pco.WILL_CHANGE):]
            keep.append(ln)
        return "\n".join(keep)
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_card").debug("touches_dedupe_failed", error=type(e).__name__)
        return card


def with_size_line(card: str, spec: dict, todos: list[dict]) -> str:
    """Option B: show the build size (S/M/L = 1/2/4 PRs) and PRs left on the plan
    card BEFORE approval, above the button tail. Never breaks the card."""
    try:
        from entitlements import (  # noqa: PLC0415
            available_prs,  # noqa: PLC0415
            card_line,
            size_for_plan,
        )
        from v2.orchestration.manual_steps import insert_before_tail  # noqa: PLC0415
        sz = size_for_plan(todos, spec)
        if not sz.get("steps"):
            return card
        av = available_prs((spec or {}).get("tenant_id") or "")
        if _owner_card_on(spec):
            # «No PR, no charge» came out as «ما في PR، وما في أي رسوم» — a plain honest
            # sentence pair instead, from fixed per-dialect templates for an Arabic reader.
            from v2 import plan_card_owner as _pco  # noqa: PLC0415
            sents = _pco.size_lines(sz, left=av["left"], comped=av["comped"], overage_usd=av["overage_usd"])
            return insert_before_tail(card, " ".join(_slot_for(spec)(x) for x in sents))
        return insert_before_tail(card, card_line(sz, left=av["left"], comped=av["comped"],
                                                  overage_usd=av["overage_usd"]))
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_card").warning("size_line_failed", error=str(e)[:200])
        return card


def _spec_is_sensitive(spec: dict, todos: list[dict]) -> bool:
    """True when the plan's risk warrants a plain 'sensitive' note to the
    opener (and, in a later increment, a technician escalation before
    execution). Checks `analysis.risk_level` (HIGH/CRITICAL) when a
    caller ever supplies it — at spec-APPROVAL time it never exists (the
    planner emits machine_plan.risk_level AFTER approval; the orchestrator's
    analysis_blob has no such key), so the live signal here is spec_gen's
    per-todo risk, read RAW ("high" OR "critical" — _todo_meta's clamped
    copy folds critical→medium for the icon map). Never raises."""
    try:
        analysis = spec.get("analysis") or {}
        if isinstance(analysis, str):
            import json as _j
            analysis = _j.loads(analysis)
        lvl = str((analysis or {}).get("risk_level") or "").strip().upper()
        if lvl in ("HIGH", "CRITICAL"):
            return True
    except Exception:
        pass
    try:
        return any(
            _todo_meta(t).get("risk_raw") in ("high", "critical")
            for t in (todos or [])
        )
    except Exception:
        return False


def _format_legible_brief(
    spec: dict,
    todos: list[dict],
    projects: Optional[dict] = None,
) -> str:
    """Plain-language WHAT-brief for a NON-TECHNICAL opener.

    Renders the SAME plan as an outcome-framed, jargon-free brief the
    opener can actually judge: what they asked (intent), what will
    change in plain words, WHERE it lands (their own app names — kept:
    "the student portal, not the admin panel" is information, not
    jargon; raw proj_ ids are dropped, never leaked), and what they'll
    get. Deliberately DROPS project ids, file paths, confidence %, risk
    dots, and the "todo/milestone/scope" vocabulary — suppress jargon,
    not information. A gentle sensitivity note replaces technical risk
    signalling for high/critical work. English-literal + auto-translated
    downstream; the ✅/📝/❌ tail is kept verbatim so buttons still render.
    """
    analysis = spec.get("analysis") or {}
    if isinstance(analysis, str):
        import json as _j
        try:
            analysis = _j.loads(analysis)
        except Exception:
            analysis = {}

    intent = (analysis.get("intent")
              or _short_intent(spec.get("user_message")) or "").strip()

    lines: list[str] = []
    lines.append(f"Here's what I'll do for you: {intent}")
    lines.append("")

    visible_todos = [
        t for t in (todos or []) if (t.get("description") or "").strip()
    ]
    if not visible_todos:
        lines.append(
            "I didn't find anything to change for this — send me a task "
            "whenever you're ready."
        )
    else:
        lines.append("In plain terms:")
        for t in visible_todos:
            title = (_todo_meta(t).get("title") or "").strip()
            if title:
                lines.append(f"  • {title}")

        # WHERE it lands — the customer's own app names are THEIR words,
        # not jargon; a non-technical opener must be able to tell "this
        # changes the student portal, not the admin panel" (and see when
        # MULTIPLE apps are touched). Human names only: an unnamed
        # project would render its raw proj_ id (jargon) → dropped.
        _where = _affected_project_names(
            analysis if isinstance(analysis, dict) else {},
            visible_todos,
            lambda pid: (((projects or {}).get(pid) or {}).get("name")
                         or "").strip(),
        )
        if _where:
            _apps = (", ".join(_where[:-1]) + " and " + _where[-1]
                     if len(_where) > 1 else _where[0])
            lines.append("")
            lines.append(f"This is in: {_apps}.")

        ac = spec.get("acceptance_criteria") or []
        if isinstance(ac, str):
            import json as _jac
            try:
                ac = _jac.loads(ac)
            except Exception:
                ac = []
        _ac_texts: list[str] = []
        for c in ac:
            if isinstance(c, str) and c.strip():
                _ac_texts.append(c.strip())
            elif isinstance(c, dict) and (c.get("criterion") or "").strip():
                _ac_texts.append(c["criterion"].strip())
        if _ac_texts:
            lines.append("")
            lines.append("You'll get:")
            for _txt in _ac_texts[:6]:
                lines.append(f"  ✓ {_txt}")

        if _spec_is_sensitive(spec, visible_todos):
            lines.append("")
            lines.append(
                "Heads up: this touches something sensitive, so I'll take "
                "extra care before it ships."
            )

    lines.append("")
    lines.append("Does this match what you wanted?")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("✅ Yes, go ahead")
    lines.append("📝 Change something")
    lines.append("❌ Cancel")

    return "\n".join(lines)


def _format_legacy_card(
    spec: dict,
    todos: list[dict],
    projects: Optional[dict] = None,
) -> str:
    """The dense god-mode table renderer (2026-05-05).

    Layout:

        *Spec:* <intent>
        Confidence: 85% · Scope: targeted · Projects: <names>

        *Acceptance:*
          ✓ <criterion 1>
          ✓ <criterion 2>

        *Todos (N):*
          ⏳ 1. 🟡 <title>
              · <project_names>  (ref: <reference_project_names>)
              · _Done when: <acceptance>_
              · _<reference_goal>_         (only if non-empty)
              · _<sequence_notes>_         (only if non-empty)
          ⏳ 2. ...
          ⏳ N. ...

        ---
        ✅ Approve All
        📝 Revise
        ❌ Cancel

    Kept verbatim behind the flag so flag-off output is unchanged.
    """
    analysis = spec.get("analysis") or {}
    if isinstance(analysis, str):
        import json as _j
        try:
            analysis = _j.loads(analysis)
        except Exception:
            analysis = {}

    projects = projects or {}

    def _project_label(pid: str) -> str:
        if not pid:
            return ""
        p = projects.get(pid) or {}
        name = (p.get("name") or "").strip()
        return name or pid

    intent = plan_title(spec, analysis)
    scope = spec.get("scope_hint") or "unknown"
    confidence = float(analysis.get("confidence") or 0) * 100

    # Affected projects: prefer god-mode `projects[].role==edit`, fall
    # back to legacy `per_project_analysis[].affects` for older rows.
    # 2026-06-05 final fallback: derive from todos[*].edit_project_ids
    # when both analysis-level sources are empty. This is the ground
    # truth — every todo's edit_project_ids drives the actual pipeline,
    # so "Projects affected: 0" while the todo rows below name 3 real
    # projects (Acme sprint, session in prod) is contradictory
    # noise. Customer sees "0" while reading 3 named projects right
    # underneath — terrible UX.
    ppa = analysis.get("per_project_analysis") or {}
    god_projects = analysis.get("projects") or {}
    affected_pids: list[str] = []
    if god_projects:
        affected_pids = [
            pid for pid, v in god_projects.items()
            if isinstance(v, dict) and (v.get("role") or "") == "edit"
        ]
    elif ppa:
        affected_pids = [
            pid for pid, v in ppa.items()
            if isinstance(v, dict) and v.get("affects")
        ]
    if not affected_pids:
        # Final fallback — union the per-todo edit_project_ids. Use a
        # dict to preserve first-seen order while deduplicating.
        _seen: dict[str, None] = {}
        for _t in (todos or []):
            for _pid in _todo_meta(_t).get("edit_project_ids") or []:
                if _pid and _pid not in _seen:
                    _seen[_pid] = None
        affected_pids = list(_seen.keys())
    affected_names = [_project_label(p) for p in affected_pids if _project_label(p)]

    lines: list[str] = []
    lines.append(f"*Spec:* {intent}")
    lines.append(
        f"Confidence: {confidence:.0f}% · Scope: {scope} · "
        f"Projects affected: {len(affected_pids)}"
    )
    if affected_names:
        lines.append(f"_{', '.join(affected_names)}_")
    lines.append("")

    ac = spec.get("acceptance_criteria") or []
    if isinstance(ac, str):
        import json as _jac
        try:
            ac = _jac.loads(ac)
        except Exception:
            ac = []
    if ac:
        lines.append("*Acceptance:*")
        for c in ac:
            # acceptance_criteria is the LEGACY plain-string contract
            # (kept for back-compat). The new {criterion, covered_by_
            # todo_titles} object form lives under
            # acceptance_criteria_structured. Tolerate both here in
            # case a caller hands us a mixed list.
            if isinstance(c, str) and c.strip():
                lines.append(f"  ✓ {c.strip()}")
            elif isinstance(c, dict):
                txt = (c.get("criterion") or "").strip()
                if txt:
                    lines.append(f"  ✓ {txt}")
        lines.append("")

    # Visible todo rows — drop blanks so the count matches what the
    # user can read.
    visible_todos = [
        t for t in (todos or [])
        if (t.get("description") or "").strip()
    ]

    if not visible_todos:
        # Spec produced no actionable todos (chat / question / unknown).
        # Show that explicitly instead of an empty table — silent emptiness
        # is the worst possible UX for "did anything happen?"
        lines.append("_No action items in this spec — nothing to execute._")
    else:
        lines.append(f"*Todos ({len(visible_todos)}):*")
        # Initial state-of-progress is read off the row (pending by
        # default; later commits will update rows in place as the
        # serial pipeline advances stages and edit the message).
        for idx, t in enumerate(visible_todos, 1):
            meta = _todo_meta(t)
            state = (t.get("state") or "pending").lower()
            status = _STATUS_ICON.get(state, "⏳")
            risk = _RISK_ICON.get(meta["risk"], "🟡")

            # Row 1: status + index + type + risk + title
            type_icon = _TODO_TYPE_ICON.get(meta["todo_type"], "🛠️")
            lines.append(
                f"  {status} *{idx}.* {type_icon} {risk} {meta['title']}"
            )
            # Row 1b (optional): primary artifact — what this todo
            # concretely touches. Helps customer eyeball which file/
            # component/endpoint is in scope without reading description.
            if meta["primary_artifact"]:
                lines.append(f"      🎯 _{meta['primary_artifact']}_")

            # Row 2: edit projects + (if any) reference projects
            edit_names = [
                _project_label(p) for p in meta["edit_project_ids"]
                if _project_label(p)
            ]
            ref_names = [
                _project_label(p) for p in meta["reference_project_ids"]
                if _project_label(p)
            ]
            edit_label = ", ".join(edit_names) if edit_names else "(no project)"
            row2 = f"      📁 {edit_label}"
            if ref_names:
                row2 += f"  ·  ref: _{', '.join(ref_names)}_"
            lines.append(row2)

            # Row 3 (optional): done_when — observable pass/fail check.
            # 10/10 contract Section 5: `done_when` is the canonical
            # field; `acceptance` is the legacy back-fill.
            done_when = meta["done_when"] or (t.get("acceptance") or "").strip()
            if done_when:
                lines.append(f"      ✓ _Done when:_ {done_when}")

            # Row 4 (optional): reference goal — what the analyzer
            # must extract from the reference project. Surfaced so the
            # user can verify spec_gen captured the right reference
            # signal before approving.
            if meta["reference_goal"]:
                lines.append(f"      🔍 _Reference:_ {meta['reference_goal']}")

            # Row 5 (optional): sequencing note
            if meta["sequence_notes"]:
                lines.append(f"      ➜ _{meta['sequence_notes']}_")

            lines.append("")

    # Tail action buttons — same three-line block the slack_formatter's
    # multi-line action detector turns into clickable buttons.
    lines.append("---")
    lines.append("")
    lines.append("✅ Approve All")
    lines.append("📝 Revise")
    lines.append("❌ Cancel")

    return "\n".join(lines)


def _confidence_sentence(confidence_0_1: float) -> str:
    """Turn the model's 0–1 self-confidence into a plain-language line.

    Replaces the ticket-y `Confidence: 85%`. Thresholds match the spec
    gate's bands: ≥0.80 confident, 0.55–0.79 fairly sure, <0.55 hedge
    (and explicitly invite the customer to double-check)."""
    c = confidence_0_1 or 0.0
    if c >= 0.80:
        return "I'm confident about this."
    if c >= 0.55:
        return "I'm fairly sure about this."
    return "I'm less certain here — please double-check before approving."


def _affected_project_names(
    analysis: dict, todos: list[dict], project_label,
) -> list[str]:
    """Resolve the spec's edited-project display names.

    Same priority as the legacy card: god-mode `projects[].role==edit`
    → legacy `per_project_analysis[].affects` → union of per-todo
    `edit_project_ids` (ground truth). Returns human names only."""
    ppa = analysis.get("per_project_analysis") or {}
    god_projects = analysis.get("projects") or {}
    pids: list[str] = []
    if god_projects:
        pids = [
            pid for pid, v in god_projects.items()
            if isinstance(v, dict) and (v.get("role") or "") == "edit"
        ]
    elif ppa:
        pids = [
            pid for pid, v in ppa.items()
            if isinstance(v, dict) and v.get("affects")
        ]
    if not pids:
        _seen: dict[str, None] = {}
        for _t in (todos or []):
            for _pid in _todo_meta(_t).get("edit_project_ids") or []:
                if _pid and _pid not in _seen:
                    _seen[_pid] = None
        pids = list(_seen.keys())
    return [project_label(p) for p in pids if project_label(p)]


PLAN_HEADER = {"en": "Here's my plan for:", "ar": "هاي خطتي لـ:"}
_AR_CHARS = re.compile(r"[\u0600-\u06FF]")


def plan_lang(spec: dict) -> str:
    """'ar' for an Arabic session / project / request, else 'en'. PURE."""
    for k in ("lang", "language", "session_lang"):
        v = str((spec or {}).get(k) or "").strip().lower()
        if v:
            return "ar" if v.startswith("ar") else "en"
    msg = str((spec or {}).get("user_message") or "")
    letters = [c for c in msg if c.isalpha()]
    if letters and sum(1 for c in letters if _AR_CHARS.match(c)) / len(letters) >= 0.3:
        return "ar"
    return "en"


def plan_header(spec: dict, intent: str) -> str:
    """2026-11-03 (Alex): the plan card's first line in the reader's language. Arabic is
    pre-localized (v2/prelocalized) so the downstream translate never re-writes it; English is
    byte-for-byte the legacy line. progress-localized off = always the English line."""
    if plan_lang(spec) != "ar":
        return f"{PLAN_HEADER['en']} {intent}"
    from v2 import prelocalized  # noqa: PLC0415
    return f"{prelocalized.mark(PLAN_HEADER['ar'])} {intent}"


def _format_warm_card(
    spec: dict,
    todos: list[dict],
    projects: Optional[dict] = None,
) -> str:
    """Warmer, lighter spec card — reads like a teammate, keeps all info.

    Same data as the legacy table (intent, confidence, affected
    projects, per-todo title/type/risk/done_when/reference/sequence,
    acceptance criteria) but framed conversationally and de-jargoned:
      * `Confidence: 85%` → a plain sentence (`_confidence_sentence`)
      * `Scope: targeted` → dropped (internal vocabulary); the work-item
        count carries the scope signal instead
      * per-row risk dots 🟢🟡🔴 → only HIGH-risk surfaces, as a gentle
        ⚠️ heads-up sub-line
      * `primary_artifact` → dropped (often path-like → jargon/leak risk)

    English-literal + auto-translated downstream — no i18n keys. The
    tail keeps the exact three emoji-led action lines for Slack buttons.
    """
    analysis = spec.get("analysis") or {}
    if isinstance(analysis, str):
        import json as _j
        try:
            analysis = _j.loads(analysis)
        except Exception:
            analysis = {}

    projects = projects or {}

    def _project_label(pid: str) -> str:
        if not pid:
            return ""
        p = projects.get(pid) or {}
        return (p.get("name") or "").strip() or pid

    intent = plan_title(spec, analysis)
    confidence = float(analysis.get("confidence") or 0)
    affected_names = _affected_project_names(analysis, todos, _project_label)

    lines: list[str] = []

    # ── Opening — what I understood + how sure I am + what it touches ──
    lines.append(plan_header(spec, intent))
    _opening = _confidence_sentence(confidence)
    if affected_names:
        _n = len(affected_names)
        _proj_word = "project" if _n == 1 else "projects"
        _opening += f" Touches {_n} {_proj_word}: {', '.join(affected_names)}."
    lines.append(_opening)
    lines.append("")

    # ── The work — one warm row per todo, all info kept but light ──
    visible_todos = [
        t for t in (todos or [])
        if (t.get("description") or "").strip()
    ]

    if not visible_todos:
        # No actionable work (chat / question / unknown). Say so plainly
        # rather than show an empty list — silent emptiness is the worst
        # "did anything happen?" UX.
        lines.append(
            "I didn't find anything to build here — send me a task "
            "whenever you're ready."
        )
    else:
        _n = len(visible_todos)
        _thing_word = "thing" if _n == 1 else "things"
        lines.append(f"I'll do {_n} {_thing_word}:")
        for idx, t in enumerate(visible_todos, 1):
            meta = _todo_meta(t)
            type_icon = _TODO_TYPE_ICON.get(meta["todo_type"], "🛠️")

            # Title line: number · type icon · title · — edit projects
            edit_names = [
                _project_label(p) for p in meta["edit_project_ids"]
                if _project_label(p)
            ]
            _title_line = f"  {idx}. {type_icon} {meta['title']}"
            if edit_names:
                _title_line += f" — {', '.join(edit_names)}"
            lines.append(_title_line)

            # High-risk only — a gentle heads-up, not a row of dots.
            if meta["risk"] == "high":
                lines.append("     ⚠️ Heads up: this one's higher-risk.")

            # Done-when — the observable pass/fail check, de-emphasized.
            done_when = meta["done_when"] or (t.get("acceptance") or "").strip()
            if done_when:
                lines.append(f"     Done when: {done_when}")

            # Reference goal — what to borrow from a reference project.
            if meta["reference_goal"]:
                lines.append(f"     ↪ from reference: {meta['reference_goal']}")

            # Sequencing note.
            if meta["sequence_notes"]:
                lines.append(f"     then: {meta['sequence_notes']}")

        # Acceptance criteria — only if they add signal beyond per-todo
        # done_when (avoid repeating the same checks twice).
        ac = spec.get("acceptance_criteria") or []
        if isinstance(ac, str):
            import json as _jac
            try:
                ac = _jac.loads(ac)
            except Exception:
                ac = []
        _ac_texts: list[str] = []
        for c in ac:
            if isinstance(c, str) and c.strip():
                _ac_texts.append(c.strip())
            elif isinstance(c, dict) and (c.get("criterion") or "").strip():
                _ac_texts.append(c["criterion"].strip())
        _has_done_when = any(
            (_todo_meta(t)["done_when"] or (t.get("acceptance") or "").strip())
            for t in visible_todos
        )
        if _ac_texts and not _has_done_when:
            lines.append("")
            lines.append("It's done when:")
            for _txt in _ac_texts:
                lines.append(f"  ✓ {_txt}")

    # ── Tail — warm prose line, then the button block (emoji-led, at the
    # absolute tail, blank-line-separated → slack_formatter renders these
    # three as Approve / Revise / Cancel buttons). Do NOT reorder/strip.
    lines.append("")
    lines.append("Reply ✅ to go, 📝 to tweak, or ❌ to cancel.")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("✅ Looks good — go")
    lines.append("📝 Tweak something")
    lines.append("❌ Cancel")

    return "\n".join(lines)


def _slot_for(spec: dict):
    """A card_sentences slot per sentence for an Arabic reader (rendered once, in her dialect, at send); identity
    for everyone else (the English card, translated downstream as before)."""
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        if plan_lang(spec) == "ar":
            return lambda x: _cs.slot(x) if x else x
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.spec_card").debug("slot_for_failed", error=type(e).__name__)
    return lambda x: x


def _format_owner_card(
    spec: dict,
    todos: list[dict],
    projects: Optional[dict] = None,
) -> str:
    """plan-card-owner (owner 2026-11-25, Acme follow-up plan spec_79a55c5f7c6e454f) — the warm card,
    as one person talking to the owner (v2/plan_card_owner):
      * no internals: the intent / step fields lose routing-doubt and confidence sentences, and there is no
        confidence line;
      * a step title is the outcome sentence — no «Main App:» prefix; the «— Project» tag only when the plan
        touches more than one project;
      * the reference goal joins «Done when» (no «↪ from reference:» label);
      * for an Arabic reader every sentence is a card_sentences slot: our fixed sentences come from per-dialect
        templates and the planner's Arabic slots get the register pass (MSA → her dialect) at send time.
    The tail keeps the exact three emoji-led action lines for the Slack buttons."""
    from v2 import plan_card_owner as _pco  # noqa: PLC0415

    analysis = spec.get("analysis") or {}
    if isinstance(analysis, str):
        import json as _j
        try:
            analysis = _j.loads(analysis)
        except ValueError as e:
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.spec_card").debug("owner_card.analysis_unparsed", error=type(e).__name__)
            analysis = {}
    projects = projects or {}

    def _project_label(pid: str) -> str:
        if not pid:
            return ""
        p = projects.get(pid) or {}
        return (p.get("name") or "").strip() or pid

    S = _slot_for(spec)
    names_all = tuple(str((p or {}).get("name") or "") for p in projects.values() if isinstance(p, dict))
    intent = plan_title(spec, analysis)
    affected_names = _affected_project_names(analysis, todos, _project_label)

    lines: list[str] = [plan_header(spec, S(intent))]
    if affected_names:
        lines.append(S(_pco.touches_line(affected_names)))
    lines.append("")

    visible_todos = [t for t in (todos or []) if (t.get("description") or "").strip()]
    if not visible_todos:
        lines.append(S("I didn't find anything to build here — send me a task whenever you're ready."))
    else:
        lines.append(S(_pco.things_line(len(visible_todos))))
        multi = len(affected_names) > 1
        for idx, t in enumerate(visible_todos, 1):
            meta = _todo_meta(t)
            type_icon = _TODO_TYPE_ICON.get(meta["todo_type"], "🛠️")
            title = _pco.plain_title(_pco.scrub_internal(meta["title"]) or meta["title"], names_all)
            title_line = f"  {idx}. {type_icon} {S(title)}"
            edit_names = [_project_label(p) for p in meta["edit_project_ids"] if _project_label(p)]
            if edit_names and multi:
                title_line += f" — {', '.join(edit_names)}"
            lines.append(title_line)
            if meta["risk"] == "high":
                lines.append(f"     {S(_pco.heads_up(idx))}")
            done_when = _pco.scrub_internal(meta["done_when"] or (t.get("acceptance") or "").strip())
            ref = _pco.scrub_internal(meta["reference_goal"])
            ref_names = [_project_label(p) for p in meta["reference_project_ids"]
                         if _project_label(p) and p not in (meta["edit_project_ids"] or [])]
            joined = [x for x in (done_when, "" if ref_names else ref) if x]
            if len(joined) == 2 and not joined[0].rstrip().endswith((".", "!", "?", "؟", "۔")):
                joined[0] = joined[0].rstrip() + "."
            if not joined and title:   # never a step without its criterion (pytest #14853 run 2: «Done when.»)
                joined = [f"«{title.rstrip('.')}» is in place and its checks pass."]
            if joined:
                lines.append("     " + " ".join([S(_pco.DONE_WHEN)] + [S(x) for x in joined]))
            if ref and ref_names:
                lines.append(f"     {S(_pco.same_as_in(ref_names[0]))} {S(ref)}")
            seq = _pco.scrub_internal(meta["sequence_notes"])
            if seq:
                lines.append(f"     {S(_pco.ORDER)} {S(seq)}")

        ac = spec.get("acceptance_criteria") or []
        if isinstance(ac, str):
            import json as _jac
            try:
                ac = _jac.loads(ac)
            except ValueError as e:
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("squadcode.spec_card").debug("owner_card.acceptance_unparsed", error=type(e).__name__)
                ac = []
        ac_texts: list[str] = []
        for c in ac:
            if isinstance(c, str) and c.strip():
                ac_texts.append(c.strip())
            elif isinstance(c, dict) and (c.get("criterion") or "").strip():
                ac_texts.append(c["criterion"].strip())
        has_done_when = any((_todo_meta(t)["done_when"] or (t.get("acceptance") or "").strip())
                            for t in visible_todos)
        if ac_texts and not has_done_when:
            lines.append("")
            lines.append(S("It's done when:"))
            for txt in ac_texts:
                lines.append(f"  ✓ {S(_pco.scrub_internal(txt) or txt)}")

    lines.append("")
    lines.append(S(_pco.REPLY))
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("✅ Looks good — go")
    lines.append("📝 Tweak something")
    lines.append("❌ Cancel")
    return "\n".join(lines)


def todo_button_value(spec_id: str, todo_id: str) -> str:
    """Canonical value for per-todo buttons (Phase B.3). Kept here
    so the dispatcher + spec_orchestrator can import a single
    source of truth for the format."""
    return f"{spec_id}:{todo_id}"


__all__ = [
    "format_spec_approval_message",
    "todo_button_value",
]
