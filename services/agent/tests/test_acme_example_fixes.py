"""Regression tests for the 2026-05-23 Example + Acme incident fixes.

Pins four behaviours surfaced by live failures:

  Bug 1a — confidence threshold default ≤ 0.75
           (Example clar_5e38cfa23d8c2604: a 0.82-confidence Sonnet
           spec with one open clarification was discarded under the
           old 0.85 default).
  Bug 1b — _sentinel_spec writes parsed.error
           (spec_orchestrator reads parsed.error; pre-fix the sentinel
           only wrote parsed.reasoning, so the model's actionable
           question never reached the customer).
  Bug 1c — low_confidence_after_retry → error_spec_needs_clarification
           (classifier routes to the clarification i18n key, not the
           catch-all "couldn't analyze").
  Bug 4  — diff-aware attribution
           (Acme S-7M6XVD: DeepSeek wrote bad C# / Angular; the
           failing files were ones the spec just touched, but the
           customer-facing message said "your project's existing code
           has a C# error". Adding touched_files upgrades the
           attribution to `squadcode_code` and the framing tells the
           customer the executor produced the error, not them).

Bug 5 (heartbeat-aware sweep) is DB-bound — see the resumer.py docstring
for the contract; SQL-level testing belongs in a higher-tier test.
"""
from __future__ import annotations

# ── Bug 1a: confidence threshold default lowered to 0.75 ───────────


def test_confidence_threshold_default_is_075(monkeypatch):
    """Example: 0.82 confidence specs must NOT be rejected by the
    default threshold. 0.75 keeps the "WTF 0.72 sprint-scope"
    rejection bar but accepts honest 0.80-class self-doubt."""
    monkeypatch.delenv("SQ_SPEC_CONFIDENCE_THRESHOLD", raising=False)
    from v2.agents.spec_generator import _confidence_threshold
    assert _confidence_threshold() == 0.75


def test_confidence_threshold_respects_env_override(monkeypatch):
    monkeypatch.setenv("SQ_SPEC_CONFIDENCE_THRESHOLD", "0.6")
    from v2.agents.spec_generator import _confidence_threshold
    assert _confidence_threshold() == 0.6


def test_confidence_threshold_invalid_env_falls_back(monkeypatch):
    """An operator typo (`SQ_SPEC_CONFIDENCE_THRESHOLD=banana`) must
    not crash the resolver — fall back to the 0.75 default."""
    monkeypatch.setenv("SQ_SPEC_CONFIDENCE_THRESHOLD", "not-a-float")
    from v2.agents.spec_generator import _confidence_threshold
    assert _confidence_threshold() == 0.75


# ── Bug 1b: _sentinel_spec writes parsed.error ─────────────────────


def test_sentinel_spec_writes_parsed_error_field():
    """spec_orchestrator's failure path reads `parsed.error` first.
    Pre-fix the sentinel only wrote `reasoning`, so the orchestrator
    fell through to the generic "couldn't analyze" copy. Now the
    sentinel must populate `error` with the human-friendly text."""
    from v2.agents.spec_generator import _sentinel_spec
    projects = [{"id": "p1"}, {"id": "p2"}]
    msg = "do transcript rows carry per-paragraph timestamps?"
    out = _sentinel_spec(projects, intent="test intent", error=msg)
    assert out["error"] == msg, "parsed.error must equal the passed reason"
    assert "spec generation failed:" in out["reasoning"], (
        "reasoning keeps the legacy prefix so ops log lines are unchanged"
    )


def test_sentinel_spec_strips_and_caps_error_text():
    """Whitespace stripped; arbitrarily long model responses capped at
    600 chars so the customer-facing message stays readable."""
    from v2.agents.spec_generator import _sentinel_spec
    big = "  " + ("x" * 1000) + "  "
    out = _sentinel_spec([{"id": "p1"}], intent="i", error=big)
    assert out["error"].startswith("x")
    assert len(out["error"]) == 600


def test_sentinel_spec_empty_error_yields_empty_string():
    """No reason supplied → empty error field; orchestrator's
    `if sentinel_reason:` branch then correctly falls through to the
    classifier-based generic message."""
    from v2.agents.spec_generator import _sentinel_spec
    out = _sentinel_spec([{"id": "p1"}], intent="i", error="")
    assert out["error"] == ""


# ── Bug 1c: error bucket routing ───────────────────────────────────


def test_low_confidence_after_retry_routes_to_clarification():
    """The Example case literally — err='low_confidence_after_retry'
    must NOT bucket into the catch-all `error_spec_failed`."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    bucket = _classify_spec_gen_error("low_confidence_after_retry")
    assert bucket == "error_spec_needs_clarification"


def test_classifier_unknown_error_still_falls_back():
    """Regression — random/unrecognised errors must keep going to
    `error_spec_failed`. Adding the clarification bucket mustn't
    bleed into other failure modes."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    assert _classify_spec_gen_error("some_other_failure") == "error_spec_failed"
    assert _classify_spec_gen_error("") == "error_spec_failed"


def test_classifier_timeout_still_buckets_correctly():
    """Sanity — pre-existing classifications still work."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    assert _classify_spec_gen_error("connection timeout") == "error_spec_timeout"
    assert _classify_spec_gen_error("503 ServiceUnavailable") == "error_spec_busy"


def test_clarification_i18n_strings_exist_in_all_supported_langs():
    """Pre-fix the orchestrator called _localize('spec_failed_prefix', ...)
    but no such key existed in strings.py, so non-English customers
    got the English fallback. Now BOTH the prefix and the
    needs_clarification keys must exist for every supported language."""
    from i18n.strings import STRINGS
    for key in ("spec_failed_prefix", "error_spec_needs_clarification"):
        assert key in STRINGS, f"missing i18n key: {key}"
        # The full set of langs SquadCode supports (mirror of any other
        # error key) — assert this entry has at least the same coverage.
        langs = set(STRINGS["error_spec_failed"].keys())
        missing = langs - set(STRINGS[key].keys())
        assert not missing, f"{key} missing translations: {missing}"


# ── Bug 4: diff-aware attribution ──────────────────────────────────


def test_squadcode_code_attribution_when_touched_file_in_log():
    """The Acme case — CS1061 error in a file SquadCode just
    wrote to. With touched_files supplied, attribution upgrades from
    customer_code to squadcode_code and framing is honest about who
    wrote the bad code."""
    from integrations.build_log_summary import summarize_build_log
    log = (
        "/codebuild/output/src9089039/src/ACA.API/Features/"
        "FunnelsFeatures/Handlers/CreateOptInStepHandler.cs(51,44): "
        "error CS1061: 'IWebsites' does not contain a definition for "
        "'CreatePageAsync'"
    )
    touched = [
        "src/ACA.API/Features/FunnelsFeatures/Handlers/CreateOptInStepHandler.cs",
        "src/ACA.API/Features/FunnelsFeatures/CreateOptInStepCommand.cs",
    ]
    s = summarize_build_log(log, touched_files=touched)
    assert s.attribution == "squadcode_code", (
        f"executor wrote the file but attribution was {s.attribution!r}"
    )
    assert "existing code" not in s.framing.lower(), (
        f"framing must not say 'your existing code' — got: {s.framing!r}"
    )
    assert "my last edit" in s.framing.lower() or "squadcode" in s.framing.lower()
    assert not s.is_customer_owned()


def test_customer_code_attribution_preserved_when_no_touched_files():
    """Backward-compat — pre-Bug-4 callers that don't pass
    touched_files must keep their existing behaviour. customer_code
    attribution stays correct for pre-existing-code failures."""
    from integrations.build_log_summary import summarize_build_log
    log = "src/Foo.cs(10,5): error CS0103: 'BAR' is undefined"
    s = summarize_build_log(log)
    assert s.attribution == "customer_code"
    assert "existing code" in s.framing.lower()


def test_squadcode_code_only_upgrades_when_path_matches():
    """A touched file whose name doesn't appear in the log must NOT
    trigger a false squadcode_code upgrade. Otherwise every spec with
    a long touched_files list would always be blamed on SquadCode."""
    from integrations.build_log_summary import summarize_build_log
    log = "src/Foo.cs(10,5): error CS0103: 'BAR' is undefined"
    # Touched file the executor wrote — but DIFFERENT from the failing one
    touched = ["src/Bar.cs", "src/Baz.cs"]
    s = summarize_build_log(log, touched_files=touched)
    assert s.attribution == "customer_code", (
        "no path overlap should keep classification as customer_code"
    )


def test_squadcode_code_angular_template():
    """Angular case from Acme M8 — NG5002 in a touched file
    routes to squadcode_code with the right framing."""
    from integrations.build_log_summary import summarize_build_log
    log = (
        "Error: src/app/views/admin/main-features/settings/"
        "settings-optin-tab/settings-optin-tab.component.html:387:90 "
        "- error NG5002: Parser Error: Unexpected token ')'"
    )
    touched = [
        "src/app/views/admin/main-features/settings/"
        "settings-optin-tab/settings-optin-tab.component.html",
        "src/app/views/admin/main-features/settings/"
        "settings-optin-tab/settings-optin-tab.component.ts",
    ]
    s = summarize_build_log(log, touched_files=touched)
    assert s.attribution == "squadcode_code"
    assert "angular" in s.framing.lower() or "template" in s.framing.lower()


def test_basename_match_is_case_insensitive():
    """Real log lines sometimes lowercase or uppercase path components.
    The basename comparison must tolerate that."""
    from integrations.build_log_summary import summarize_build_log
    log = "ERROR: SRC/foo.cs(10): error CS0103: missing"
    s = summarize_build_log(log, touched_files=["src/Foo.cs"])
    assert s.attribution == "squadcode_code"


def test_summarize_build_log_handles_empty_touched_files():
    """Empty list ≡ None — must not crash, must not upgrade."""
    from integrations.build_log_summary import summarize_build_log
    log = "src/x.cs(1,1): error CS0103: undefined"
    s = summarize_build_log(log, touched_files=[])
    assert s.attribution == "customer_code"
