"""Role-aware renderer for the Deep Analysis report.

ONE deep report → three views, selected by the asker's role bucket. The
analysis itself never changes by role (the engine always runs full depth);
only the presentation does.

Plain text + minimal markdown so it renders the same on WhatsApp / Slack /
Telegram. English + Arabic headers (mirrors discovery's _t pattern).

Buckets (roles are free-form strings in this codebase — no enum — so map
conservatively and DEFAULT to `plain`, the safest least-jargon view):
  technical → developers/ops: full engineering detail, file:line, contracts,
              call paths, edit targets, risks.
  business  → owners/PMs: impact, what it unblocks, effort/risk in plain
              terms. NO file paths or code jargon.
  plain     → everyone else / unknown: "what exists, what's missing, what
              it'd take," minimal jargon.
"""
from __future__ import annotations

from typing import Any, Optional

from .models import DeepAnalysisReport
from .safety import sanitize_text

# Conservative role→bucket map. Unknown/empty → "plain".
_TECHNICAL_ROLES = {
    "developer", "tech_support", "admin", "owner", "super_admin", "engineer",
    "tech_lead", "cto",
}
_BUSINESS_ROLES = {
    "business", "product_manager", "pm", "product", "founder", "ceo",
    "marketing", "sales",
}


def _role_bucket(role: str) -> str:
    r = (role or "").strip().lower()
    if r in _TECHNICAL_ROLES:
        return "technical"
    if r in _BUSINESS_ROLES:
        return "business"
    return "plain"


def _t(en: str, ar: str, language: str) -> str:
    return ar if (language or "en").lower().startswith("ar") else en


def _id_to_name(projects: Optional[list[dict[str, Any]]]) -> dict[str, str]:
    """Map internal project/workspace ids → public names from the caller's
    project list (the same `proj_list` the handler already has)."""
    m: dict[str, str] = {}
    for p in (projects or []):
        if not isinstance(p, dict):
            continue
        name = (p.get("name") or "").strip()
        if not name:
            continue
        for key in ("id", "workspace_id"):
            val = (p.get(key) or "").strip()
            if val:
                m[val] = name
    return m


def render_deep_analysis(
    report: DeepAnalysisReport,
    *,
    role: str = "",
    language: str = "en",
    projects: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Render the deep report for the reader's role. `role` is the raw
    stored role string; it's bucketed here.

    SAFETY CHOKEPOINT (2026-06-15): every returned string is piped through
    `sanitize_text` — masks secrets for ALL roles, and rewrites internal
    ids (proj_/ws_/…) to PUBLIC project names (from `projects`). No render
    path bypasses this; add new fields freely above, they're covered here.
    """
    id_map = _id_to_name(projects)
    if not report.ok:
        msg = _t(
            f"❌ Analysis failed safely: {report.error or 'unknown error'}",
            f"❌ فشل التحليل بشكل آمن: {report.error or 'سبب غير معروف'}",
            language,
        )
        return sanitize_text(msg, id_map)
    bucket = _role_bucket(role)
    if bucket == "technical":
        body = _render_technical(report, language, id_map)
    elif bucket == "business":
        body = _render_business(report, language, id_map)
    else:
        body = _render_plain(report, language)
    return sanitize_text(body, id_map)


def _proj_label(project_id: str, id_map: dict[str, str]) -> str:
    """Public name for a project id (never the raw id). Falls back to a
    neutral label if unmapped — sanitize_text would also catch a leak, but
    rendering the name directly keeps the output clean."""
    name = (id_map or {}).get(project_id)
    return name if (name and name != project_id) else "a project"


def _maybe_name(value: str, id_map: dict[str, str]) -> str:
    """If `value` is a known project/workspace id, return its public name;
    otherwise return it unchanged (it's a free-form label like a service
    name). The sanitize chokepoint is the final backstop for any raw id
    that slips through here."""
    v = (value or "").strip()
    return (id_map or {}).get(v, v)


# ── technical: full engineering detail ────────────────────────────────
def _render_technical(report: DeepAnalysisReport, language: str,
                      id_map: dict[str, str]) -> str:
    core = report.core
    tech = report.technical
    out: list[str] = []
    out.append(_t("*🔬 Technical analysis*", "*🔬 تحليل تقني*", language))
    out.append("")
    out.append(core.summary.strip())
    out.append("")

    affected = [p for p in core.per_project_analysis if p.affects]
    if affected:
        out.append(_t(f"📌 Affected projects ({len(affected)}):",
                      f"📌 المشاريع المعنيّة ({len(affected)}):", language))
        for p in affected[:8]:
            tail = (p.summary or p.why or "").strip()
            label = _proj_label(p.project_id, id_map)
            out.append(f"  • *{label}*" + (f" — {tail}" if tail else ""))
        out.append("")

    if tech.architecture_notes:
        out.append(_t("🏗️ Architecture:", "🏗️ البنية:", language))
        for a in tech.architecture_notes[:8]:
            out.append(f"  • {a.strip()}")
        out.append("")

    if tech.contracts:
        out.append(_t("📡 Contracts:", "📡 العقود:", language))
        for c in tech.contracts[:10]:
            line = "  • "
            if c.producer or c.consumer:
                # producer/consumer are often project ids — show the name.
                prod = _maybe_name(c.producer, id_map) or "?"
                cons = _maybe_name(c.consumer, id_map) or "?"
                line += f"{prod} → {cons}"
            if c.kind:
                line += f" [{c.kind}]"
            if c.detail:
                line += f" {c.detail}"
            out.append(line)
        out.append("")

    if tech.call_paths:
        out.append(_t("🔀 Call paths:", "🔀 مسارات التنفيذ:", language))
        for cp in tech.call_paths[:6]:
            out.append(f"  • {cp.summary.strip()}")
            if cp.steps:
                out.append("     " + " → ".join(s.strip() for s in cp.steps[:8]))
        out.append("")

    if tech.dead_or_legacy:
        out.append(_t("🪦 Dead / legacy:", "🪦 كود قديم/ميت:", language))
        for d in tech.dead_or_legacy[:8]:
            out.append(f"  • {d.strip()}")
        out.append("")

    if tech.edit_targets:
        out.append(_t("🎯 Edit targets:", "🎯 نقاط التعديل:", language))
        for e in tech.edit_targets[:12]:
            where = e.path + (f":{e.lines}" if e.lines else "")
            sym = f" `{e.symbol}`" if e.symbol else ""
            out.append(f"  • {where}{sym}" + (f" — {e.why.strip()}" if e.why else ""))
        out.append("")

    if core.findings:
        out.append(_t("📁 Evidence:", "📁 الأدلة:", language))
        for f in core.findings[:8]:
            line = f"  • {f.text.strip()}"
            if f.file:
                line += f"  _({f.file}{':' + f.lines if f.lines else ''})_"
            out.append(line)
        out.append("")

    if tech.security_surface:
        out.append(_t("🔐 Security surface:", "🔐 سطح الأمان:", language))
        for s in tech.security_surface[:8]:
            out.append(f"  • {s.strip()}")
        out.append("")

    if tech.performance_notes:
        out.append(_t("⚡ Performance:", "⚡ الأداء:", language))
        for p in tech.performance_notes[:8]:
            out.append(f"  • {p.strip()}")
        out.append("")

    if core.risks:
        out.append(_t("⚠️ Risks:", "⚠️ مخاطر:", language))
        for r in core.risks[:6]:
            out.append(f"  • [{r.severity}] {r.text.strip()}")
        out.append("")

    if core.unknowns:
        out.append(_t("❔ Unknowns:", "❔ غير معروف:", language))
        for u in core.unknowns[:5]:
            out.append(f"  • {u.text.strip()}")
        out.append("")

    return "\n".join(out).rstrip()


# ── business: impact / effort / risk, no code jargon ──────────────────
def _render_business(report: DeepAnalysisReport, language: str,
                     id_map: dict[str, str]) -> str:
    core = report.core
    out: list[str] = []
    out.append(_t("*📊 Analysis*", "*📊 التحليل*", language))
    out.append("")
    out.append(core.summary.strip())
    out.append("")

    affected = [p for p in core.per_project_analysis if p.affects]
    if affected:
        # Count only — the business view never shows project identifiers.
        out.append(_t(f"🧩 Areas involved: {len(affected)}",
                      f"🧩 الأجزاء المعنيّة: {len(affected)}", language))
        out.append("")

    # "What it would take" — plan titles only, no files.
    if core.plan:
        out.append(_t("🛠️ What it would take:", "🛠️ ما الذي يتطلبه:", language))
        for i, step in enumerate(core.plan[:8], 1):
            out.append(f"  {i}. {step.title.strip()}")
        out.append("")

    # High-level risk only — no code locations.
    high_med = [r for r in core.risks if r.severity in ("high", "medium")]
    if high_med:
        out.append(_t("⚠️ Things to watch:", "⚠️ نقاط للانتباه:", language))
        for r in high_med[:5]:
            out.append(f"  • {r.text.strip()}")
        out.append("")

    if core.questions:
        out.append(_t("❓ Need from you:", "❓ المطلوب منك:", language))
        for q in core.questions[:3]:
            out.append(f"  • {q.text.strip()}")
        out.append("")

    return "\n".join(out).rstrip()


# ── plain: what exists / what's missing / what it'd take ───────────────
def _render_plain(report: DeepAnalysisReport, language: str) -> str:
    core = report.core
    out: list[str] = []
    out.append(_t("*🔍 Analysis*", "*🔍 التحليل*", language))
    out.append("")
    out.append(core.summary.strip())
    out.append("")

    if core.component_inventory:
        present = [c for c in core.component_inventory if c.status in ("complete", "partial")]
        missing = [c for c in core.component_inventory if c.status in ("missing", "broken")]
        if present:
            out.append(_t("✅ Already there:", "✅ موجود بالفعل:", language))
            for c in present[:8]:
                out.append(f"  • {c.component.strip()}")
            out.append("")
        if missing:
            out.append(_t("🚧 Missing / needs work:", "🚧 ناقص / يحتاج عمل:", language))
            for c in missing[:8]:
                out.append(f"  • {c.component.strip()}")
            out.append("")

    if core.plan:
        out.append(_t("🛠️ What it would take:", "🛠️ ما الذي يتطلبه:", language))
        for i, step in enumerate(core.plan[:8], 1):
            out.append(f"  {i}. {step.title.strip()}")
        out.append("")

    if core.questions:
        out.append(_t("❓ Need from you:", "❓ المطلوب منك:", language))
        for q in core.questions[:3]:
            out.append(f"  • {q.text.strip()}")
        out.append("")

    return "\n".join(out).rstrip()
