"""Tests for integrations/build_log_summary.summarize_build_log.

Covers attribution classification + error-line extraction + framing for
each major error category. Pure module — no DB / no boto / no network.
"""
from __future__ import annotations

from integrations.build_log_summary import (
    flag_enabled,
    render_failure_block,
    summarize_build_log,
)


def test_flag_on(monkeypatch):
    assert flag_enabled() is True


# ── Empty / edge cases ──────────────────────────────────────────────────

def test_empty_log_returns_unknown():
    s = summarize_build_log("")
    assert s.attribution == "unknown"
    assert s.error_lines == []
    assert "no log output" in s.framing


def test_none_log_returns_unknown():
    s = summarize_build_log(None)  # type: ignore[arg-type]
    assert s.attribution == "unknown"


# ── TypeScript ──────────────────────────────────────────────────────────

def test_typescript_error_classified_as_customer_code():
    log = """
[Container] /codebuild/output/src1234/src/app:
> ng build --configuration production

src/app/student.component.ts(42,5): error TS2339: Property 'id' does not exist on type 'never'. Did you mean 'ID'?
src/app/student.component.ts(43,5): error TS2339: Property 'name' does not exist on type 'never'.

Error: Build failed with 2 errors
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_code"
    assert s.matched_pattern == "typescript"
    assert "TypeScript" in s.framing
    assert "your project's existing code" in s.framing
    assert any("TS2339" in line for line in s.error_lines)
    assert any("student.component.ts" in line for line in s.error_lines)


# ── C# ──────────────────────────────────────────────────────────────────

def test_csharp_error_classified_as_customer_code():
    log = """
Restoring packages...
Build started 5/19/2026...
src/Api/Services/UserService.cs(15,12): error CS0103: The name 'foo' does not exist in the current context [Api.csproj]
Build FAILED.
1 Error(s)
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_code"
    assert s.matched_pattern == "csharp"
    assert "C#" in s.framing
    assert any("CS0103" in line for line in s.error_lines)


# ── Module not found ────────────────────────────────────────────────────

def test_module_not_found_is_customer_code():
    log = """
ERROR in ./src/main.ts
Module not found: Error: Can't resolve './app/missing' in '/codebuild/output/src1/src'
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_code"
    assert s.matched_pattern == "module_not_found"
    assert "missing-import" in s.framing or "missing import" in s.framing.lower()


# ── Angular template ────────────────────────────────────────────────────

def test_angular_template_error_is_customer_code():
    log = """
src/app/foo.component.html:5:3 - error NG8001: 'app-bar' is not a known element.
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_code"
    assert s.matched_pattern == "angular_template"


# ── Deps: npm 404 ───────────────────────────────────────────────────────

def test_npm_404_is_customer_deps():
    log = """
npm ERR! code E404
npm ERR! 404 Not Found - GET https://registry.npmjs.org/internal-pkg-doesnt-exist - Not found
npm ERR! 404 'internal-pkg-doesnt-exist@^1.0.0' is not in this registry.
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_deps"
    assert s.matched_pattern == "npm_404"
    assert "registry" in s.framing


# ── Deps: ERESOLVE ──────────────────────────────────────────────────────

def test_npm_eresolve_is_customer_deps():
    log = """
npm ERR! code ERESOLVE
npm ERR! ERESOLVE could not resolve
npm ERR! While resolving: my-app@1.0.0
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_deps"
    assert s.matched_pattern == "npm_resolve"


# ── Deps: NuGet ─────────────────────────────────────────────────────────

def test_nuget_error_is_customer_deps():
    log = """
error NU1101: Unable to find package SomePackage. No packages exist with this id in source(s): nuget.org
"""
    s = summarize_build_log(log)
    assert s.attribution == "customer_deps"
    assert s.matched_pattern == "nuget"


# ── Infra: OOM ──────────────────────────────────────────────────────────

def test_oom_exit_244_is_squadcode_infra():
    log = """
[Container] running build...
FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory
Command exited with exit status 244
"""
    s = summarize_build_log(log)
    assert s.attribution == "squadcode_infra"
    assert s.matched_pattern == "oom"
    assert "Squad is investigating" in s.framing
    assert "No customer action needed" in s.action


# ── Infra: AccessDenied ─────────────────────────────────────────────────

def test_access_denied_is_squadcode_infra():
    log = """
[DOWNLOAD_SOURCE] AccessDenied: Access Denied
DOWNLOAD_SOURCE FAILED
"""
    s = summarize_build_log(log)
    assert s.attribution == "squadcode_infra"
    # Either s3_access or codebuild_source matches first — both are
    # infra and that's the contract.
    assert s.matched_pattern in ("s3_access", "codebuild_source")


# ── Generic fallback ────────────────────────────────────────────────────

def test_unknown_error_falls_back_gracefully():
    log = """
Something obscure happened.
Build failed.
"""
    s = summarize_build_log(log)
    assert s.attribution == "unknown"
    # Should still pick up SOME line (the "Build failed" is matched
    # by the generic-error regex inside _find_signal_lines).
    assert len(s.error_lines) >= 1


# ── Line extraction ─────────────────────────────────────────────────────

def test_error_lines_capped_at_five():
    # 10 TS errors → cap to 5
    log = "\n".join(
        f"src/foo{i}.ts(1,1): error TS2339: Property '{i}' does not exist."
        for i in range(10)
    )
    s = summarize_build_log(log)
    assert len(s.error_lines) <= 5


def test_dedup_repeated_errors():
    log = "\n".join([
        "src/app/foo.ts(1,1): error TS2339: Property 'x' does not exist.",
    ] * 10)
    s = summarize_build_log(log)
    # 10 identical lines → 1 after dedup.
    assert len(s.error_lines) == 1


def test_noise_lines_dropped_from_error_lines():
    log = """
[Container] starting...
npm WARN deprecated foo@1.0.0
added 1234 packages in 30s
src/app/real.ts(42,3): error TS2304: Cannot find name 'Bar'.
"""
    s = summarize_build_log(log)
    # The signal line is picked up; noise lines aren't.
    joined = "\n".join(s.error_lines)
    assert "TS2304" in joined
    assert "npm WARN" not in joined
    assert "added 1234 packages" not in joined


# ── Renderer ────────────────────────────────────────────────────────────

def test_render_includes_framing_and_error_lines():
    log = "src/app/foo.ts(1,1): error TS2339: Property 'x' does not exist."
    s = summarize_build_log(log)
    out = render_failure_block("MyProject", s)
    assert "MyProject" in out
    assert "TypeScript" in out
    assert "TS2339" in out
    assert "Fix the error" in out


def test_render_caps_total_length():
    log = "src/app/foo.ts(1,1): error TS2339: " + ("x" * 10000)
    s = summarize_build_log(log)
    out = render_failure_block("MyProject", s, max_chars=500)
    assert len(out) <= 500


def test_render_infra_does_not_blame_customer():
    log = "FATAL ERROR: Reached heap limit Allocation failed\nexit status 137"
    s = summarize_build_log(log)
    out = render_failure_block("MyProject", s)
    # Infra failures must NOT say "your code" / "your project".
    assert "your code" not in out.lower()
    assert "your project" not in out.lower()
    assert "investigating" in out.lower()
