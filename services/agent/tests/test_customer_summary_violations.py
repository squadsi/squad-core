"""test_customer_summary_violations — 2026-05-28.

Pins the deterministic post-generation scanner for `customer_summary`
in `services/agent/v2/orchestration/spec_pipeline.py`:

  - `find_customer_summary_violations(s)` → list of (label, token) tuples
  - planner Layer-2 validator calls it; non-empty → chain-walk

Background:
    The planner prompt's "Customer summary rules" block at line ~2165
    forbids file paths, table/column names, migration filenames, SDK
    CLI commands, SQL types, etc. inside `customer_summary`. The block
    is 250+ lines deep in the prompt. Strong models still violate it.

    Live incident 2026-05-27, spec_5d107c7a7 (Acme / bridgeConfig):
    deepseek-v4-pro emitted —
        "إضافة عمود `bridgeConfig` من نوع `nvarchar(max)` إلى جدول
         `ACA_FUN_Step` لتخزين إعدادات الجسر …
         إنشاء ملف ترحيل جديد `20260602000000_AddStepBridgeConfig.cs`
         … شغّل `dotnet ef migrations add` لتوليد ملف الـ Designer
         ثم `dotnet build` للتحقق."
    Six different forbidden categories in one summary, shipped
    verbatim to a non-technical customer on Slack.

    Layer 1 (prompt rules alone) cannot be the only defense. Layer 2
    (this scanner) catches what the LLM emits and chain-walks to the
    next model in `stage_model_config`.

These tests pin both the detection contract AND the wire-in so a
future "simplification" of either trips this file.
"""
from __future__ import annotations

from pathlib import Path

from v2.orchestration.spec_pipeline import find_customer_summary_violations

# ── 1) The exact 2026-05-27 incident text must be caught ──────────────


_LIVE_INCIDENT_AR = (
    "إضافة عمود `bridgeConfig` من نوع `nvarchar(max)` إلى جدول "
    "`ACA_FUN_Step` لتخزين إعدادات الجسر (Bridge) بصيغة JSON.\n\n"
    "التغييرات:\n"
    "1. تحديث الكيان `ACA_FUN_Step` في "
    "`ACA.Data/Models/ACA_DEF_Funnels.cs` — إضافة الخاصية `bridgeConfig`.\n"
    "2. إنشاء ملف ترحيل جديد "
    "`20260602000000_AddStepBridgeConfig.cs` يضيف العمود.\n\n"
    "بعد التعديل، شغّل `dotnet ef migrations add` لتوليد ملف الـ "
    "Designer ثم `dotnet build` للتحقق."
)


def test_live_incident_text_flagged():
    """The full 2026-05-27 Arabic incident text must produce at least
    one violation per forbidden category that appears in it."""
    hits = find_customer_summary_violations(_LIVE_INCIDENT_AR)
    labels = {lbl for lbl, _ in hits}
    assert hits, "scanner returned no violations for the live incident text"
    assert "file_path" in labels, "missed `ACA.Data/Models/ACA_DEF_Funnels.cs`"
    assert "ef_migration_filename" in labels, (
        "missed `20260602000000_AddStepBridgeConfig.cs`"
    )
    assert "sdk_cli_command" in labels, "missed `dotnet ef migrations add`"
    assert "sql_column_type" in labels, "missed `nvarchar(max)`"
    assert "db_table_name" in labels, "missed `ACA_FUN_Step`"


# ── 2) Per-pattern coverage ──────────────────────────────────────────


def test_file_path_caught():
    hits = find_customer_summary_violations(
        "We updated `src/app/funnel/bridge.component.ts` and ran it."
    )
    assert any(lbl == "file_path" for lbl, _ in hits)


def test_ef_migration_filename_caught():
    hits = find_customer_summary_violations(
        "Generated `20260601123045_AddLeadRate.cs`."
    )
    assert any(lbl == "ef_migration_filename" for lbl, _ in hits)


def test_designer_cs_caught():
    hits = find_customer_summary_violations(
        "Don't forget the `.Designer.cs` companion file."
    )
    assert any(lbl == "ef_designer_file" for lbl, _ in hits)


def test_sdk_cli_caught_dotnet():
    hits = find_customer_summary_violations("Run `dotnet ef migrations add Foo`.")
    assert any(lbl == "sdk_cli_command" for lbl, _ in hits)


def test_sdk_cli_caught_npm():
    hits = find_customer_summary_violations("After this, run `npm install`.")
    assert any(lbl == "sdk_cli_command" for lbl, _ in hits)


def test_sdk_cli_caught_ng_build():
    hits = find_customer_summary_violations("Then `ng build` to verify.")
    assert any(lbl == "sdk_cli_command" for lbl, _ in hits)


def test_sql_type_caught():
    hits = find_customer_summary_violations(
        "Added a column of type nvarchar(max) to the table."
    )
    assert any(lbl == "sql_column_type" for lbl, _ in hits)


def test_db_table_name_caught():
    hits = find_customer_summary_violations(
        "Updated the ACA_FUN_Lead table to add a new column."
    )
    assert any(lbl == "db_table_name" for lbl, _ in hits)


def test_dotted_namespace_caught():
    hits = find_customer_summary_violations(
        "The change lives in ACA.Data.Models.AcaFunnels."
    )
    assert any(lbl == "dotted_namespace" for lbl, _ in hits)


def test_migrations_folder_caught():
    hits = find_customer_summary_violations(
        "Added a new file in Migrations/ as part of the change."
    )
    assert any(lbl == "migrations_folder" for lbl, _ in hits)


# ── 3) Clean summaries must NOT be flagged ───────────────────────────


def test_clean_arabic_summary_passes():
    """A real user-facing Arabic summary (the GOOD example from the
    prompt) must produce zero violations."""
    clean = (
        "أصبح بإمكانك الآن تعيين تقييم رقمي (Rate) لكل عميل محتمل، "
        "يُحفظ تلقائياً ويظهر في صفحة تفاصيل الـ Lead ولوحة إدارة الفانل. "
        "يمكن تحديث التقييم يدوياً أو يحتسبه النظام بناءً على تفاعل العميل."
    )
    hits = find_customer_summary_violations(clean)
    assert hits == [], f"clean summary tripped: {hits!r}"


def test_clean_english_summary_passes():
    """Mirror in English — the prompt's GOOD example."""
    clean = (
        "You can now assign a rating to each lead. The rating is saved "
        "automatically and visible in the lead detail page and the funnel "
        "admin dashboard. Update it manually or let the system score "
        "leads based on their activity."
    )
    hits = find_customer_summary_violations(clean)
    assert hits == [], f"clean summary tripped: {hits!r}"


def test_user_terms_lead_rate_funnel_pass():
    """The user-visible terms `Lead`, `Rate`, `funnel`, `add as student`
    must NOT be flagged — they're product vocabulary, not engineering
    tokens."""
    s = (
        "You can now mark a lead as a customer and add them as a student. "
        "The funnel detail page reflects the new rate automatically."
    )
    assert find_customer_summary_violations(s) == []


def test_empty_input_returns_empty():
    assert find_customer_summary_violations("") == []
    assert find_customer_summary_violations(None) == []  # type: ignore[arg-type]


# ── 4) Reporting cap ─────────────────────────────────────────────────


def test_violation_count_capped_at_12():
    """A pathological summary with 50+ hits caps reporting at 12 to
    keep ops messages bounded."""
    s = " ".join(
        f"updated `src/app/component-{i}.ts` and ran `dotnet build`."
        for i in range(40)
    )
    hits = find_customer_summary_violations(s)
    assert len(hits) == 12


# ── 5) Source-level wiring pin ───────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "v2" / "orchestration" / "spec_pipeline.py"


def test_planner_layer2_calls_scanner():
    """The planner Layer-2 validator next to `_empty_machine_plan`
    MUST call `find_customer_summary_violations` and treat hits as
    a chain-walk trigger (same shape as the empty-plan branch).
    """
    src = PIPELINE.read_text(encoding="utf-8")
    assert "find_customer_summary_violations(" in src, (
        "planner Layer-2 doesn't call find_customer_summary_violations — "
        "engineering changelogs will keep shipping to non-technical customers"
    )
    assert "_customer_summary_bad" in src, (
        "Layer-2 flag missing — chain-walker won't fire on violations"
    )
    # The flag must take the same chain-walk path as `_empty_machine_plan`.
    assert "elif _customer_summary_bad" in src, (
        "Layer-2 violation branch missing in the err_str dispatch — "
        "violations won't trigger chain-walk"
    )
    assert "customer_summary_engineering_changelog" in src, (
        "error code missing — ops can't distinguish this failure from "
        "an empty-plan failure"
    )


# ── 2026-06-12: planner escape-hatch markers must NOT be flagged ───────
# Prod spec_fe4057b9: the planner correctly emitted NO_CHANGES_NEEDED in
# customer_summary (its documented escape hatch), but the db_table_name
# regex (meant for ACA_FUN_Lead) matched the ALL_CAPS_WITH_UNDERSCORES
# marker as a fake table name → the gate rejected a valid no-op plan and
# told the customer "internal naming we don't ship" when there was none.


def test_no_changes_needed_marker_is_not_a_violation():
    from v2.orchestration.spec_pipeline import find_customer_summary_violations
    assert find_customer_summary_violations(
        "NO_CHANGES_NEEDED: this project already handles Stripe correctly."
    ) == [], "the planner's own NO_CHANGES_NEEDED marker must not flag"


def test_ask_user_and_blocked_markers_are_not_violations():
    from v2.orchestration.spec_pipeline import find_customer_summary_violations
    assert find_customer_summary_violations("ASK_USER: which funnel?") == []
    assert find_customer_summary_violations(
        "BLOCKED: the analysis referenced a missing file."
    ) == []


def test_real_table_name_still_flagged_alongside_marker():
    """The fix must NOT blind the gate to real DB table names — only the
    framework's own sentinels are excluded."""
    from v2.orchestration.spec_pipeline import find_customer_summary_violations
    # real table name alone
    hits = find_customer_summary_violations(
        "The ACA_FUN_Lead table now stores the rating."
    )
    assert any(h[1] == "ACA_FUN_Lead" for h in hits)
    # sentinel + real table → only the real table flags
    hits2 = find_customer_summary_violations(
        "NO_CHANGES_NEEDED but also touched ACA_PAY_Order"
    )
    assert [h[1] for h in hits2] == ["ACA_PAY_Order"]
