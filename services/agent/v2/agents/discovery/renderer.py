"""Customer-facing chat renderer for the Discovery report.

Plain text + minimal markdown so it renders identically in
WhatsApp, Slack, Telegram. Arabic-aware section headers; English
fallback.
"""
from __future__ import annotations

from .models import DiscoveryReport


def render_report(
    report: DiscoveryReport,
    *,
    language: str = "en",
    spec_ref: str = "",
) -> str:
    if not report.ok:
        return _t(
            f"❌ Discovery failed safely: {report.error or 'unknown error'}",
            f"❌ فشل الاستكشاف بشكل آمن: {report.error or 'سبب غير معروف'}",
            language,
        )

    out: list[str] = []
    title = _t("Discovery", "نتيجة الاستكشاف", language)
    header_prefix = f"🆔 {spec_ref} · " if spec_ref else ""
    out.append(f"*{header_prefix}{title}*")
    out.append("")
    out.append(report.summary.strip())
    out.append("")

    affected = [p for p in report.per_project_analysis if p.affects]
    untouched = [p for p in report.per_project_analysis if not p.affects]

    if affected:
        out.append(_t(
            f"📌 Affected projects ({len(affected)}):",
            f"📌 المشاريع المعنيّة ({len(affected)}):",
            language,
        ))
        for p in affected[:8]:
            line = f"  • `{p.project_id}`"
            tail = (p.summary or p.why or "").strip()
            if tail:
                line += f" — {tail}"
            out.append(line)
        out.append("")

    if untouched:
        label = _t(
            f"⚪️ Not touched ({len(untouched)}):",
            f"⚪️ غير معنيّة ({len(untouched)}):",
            language,
        )
        ids = ", ".join(f"`{p.project_id}`" for p in untouched[:8])
        out.append(f"{label} {ids}")
        out.append("")

    if report.findings:
        out.append(_t("📁 Evidence:", "📁 الأدلة:", language))
        for f in report.findings[:8]:
            line = f"  • {f.text.strip()}"
            if f.file:
                where = f.file
                if f.lines:
                    where = f"{f.file}:{f.lines}"
                line += f"  _({where})_"
            out.append(line)
        out.append("")

    if report.plan:
        out.append(_t(
            f"📋 Plan ({len(report.plan)} steps):",
            f"📋 الخطة ({len(report.plan)} خطوة):",
            language,
        ))
        for i, step in enumerate(report.plan, 1):
            out.append(f"  {i}. {step.title.strip()}")
            if step.why:
                out.append(f"     _{step.why.strip()}_")
            if step.acceptance_check:
                out.append(f"     ✓ {step.acceptance_check.strip()}")
        out.append("")

    if report.questions:
        out.append(_t(
            "❓ Blocking questions:",
            "❓ أسئلة لازمة:",
            language,
        ))
        for q in report.questions[:3]:
            out.append(f"  • {q.text.strip()}")
        out.append("")

    if report.risks:
        out.append(_t("⚠️ Risks:", "⚠️ مخاطر:", language))
        for r in report.risks[:5]:
            out.append(f"  • [{r.severity}] {r.text.strip()}")
        out.append("")

    if report.unknowns:
        out.append(_t("❔ Unknowns:", "❔ غير معروف:", language))
        for u in report.unknowns[:5]:
            out.append(f"  • {u.text.strip()}")
        out.append("")

    out.append(_t(
        "Reply: confirm, refine, redirect, ask, or `/cancel`.",
        "أجبني: أكّد، عدّل، أعد التوجيه، اسأل، أو `/cancel`.",
        language,
    ))
    return "\n".join(out)


def _t(en: str, ar: str, language: str) -> str:
    return ar if (language or "").startswith("ar") else en
