"""integrations/build_log_summary.py — extract + classify CodeBuild errors.

When a preflight build fails, CloudWatch holds the actual compiler /
package-manager error lines. Pre-2026-05-19 we forwarded the raw tail
truncated to 300 chars on a single line, which clipped the error after
~160 useful chars and hid attribution from the customer.

This module turns the raw tail into a structured summary:

  summarize_build_log(log_tail) -> BuildLogSummary
    .error_lines  — 2-5 lines distilled from the tail (the meaningful
                    ones — TS/CS/syntax/import/dep errors), each with
                    file:line:col when available
    .attribution  — customer_code | customer_deps | squadcode_infra | unknown
    .framing      — one-sentence customer-friendly intro line
    .action       — short next-step the customer can take
    .raw_excerpt  — verbatim lines around the error (~600 chars) for
                    the appendix block

Hard rules (founder, 2026-05-19):
  - NEVER use "likely" / "probably" / "maybe" — state observed facts only.
    Patterns either match or they don't; we don't guess (per
    feedback_no_hedging_in_errors.md).
  - Customer-side errors must be framed as "your code" / "your project",
    not "we couldn't fix" — so the customer knows it's their job.
  - Squad-side errors must NOT blame the customer.

Behind the build-log-summary flag. When off, callers fall back to
the old truncated-tail behavior so the change is reversible.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# ── Flag ────────────────────────────────────────────────────────────────

def flag_enabled() -> bool:
    """gates the structured summary. Default off
    until we've watched it render the right thing on a few real
    failures."""
    return True


# ── Result type ─────────────────────────────────────────────────────────

@dataclass
class BuildLogSummary:
    """Structured form of a failed-build log tail.

    Field semantics designed so callers can render either:
      * a one-line summary (framing only) for compact messages
      * a multi-line block (framing + error_lines + action) for full
        customer-facing failure summaries

    Attribution kinds:
      customer_code  — error in code the customer authored.
      customer_deps  — package / lockfile / registry issue.
      squadcode_code — error in code Squad's executor JUST wrote
                       (introduced by this spec, NOT pre-existing).
                       Detected by cross-referencing the failing file
                       paths with the spec's touched-files list (see
                       summarize_build_log(touched_files=...)).
      squadcode_infra — build infrastructure (S3, CodeBuild, network).
      unknown        — none of the above matched.
    """
    attribution: str = "unknown"     # customer_code | customer_deps | squadcode_code | squadcode_infra | unknown
    framing: str = ""                # one-sentence intro, customer-readable
    action: str = ""                 # one-sentence next-step
    error_lines: list[str] = field(default_factory=list)  # 2-5 distilled lines
    raw_excerpt: str = ""            # ~600 chars verbatim around the error
    matched_pattern: str = ""        # for logging/tuning — which rule fired

    def is_customer_owned(self) -> bool:
        """True only when the customer is the one who can fix the
        underlying file. Squad-side attributions (infra + the new
        squadcode_code) are NOT customer-owned, even if the matched
        pattern looks like a compile error — because the executor
        introduced the failure, the customer can't fix it by editing
        their own working tree."""
        return self.attribution in ("customer_code", "customer_deps")


# ── Pattern catalog ─────────────────────────────────────────────────────
#
# Order matters: first match wins. Most specific rules go first so a
# generic "Error:" pattern doesn't swallow a precise TS/CS line.

# Compiler diagnostics — TypeScript / C# / Java / Go / Python.
# These almost always point at customer source files.
_CUSTOMER_CODE_PATTERNS: list[tuple[re.Pattern, str]] = [
    # TypeScript: "src/foo.ts(42,5): error TS2339: ..."
    # Or: "error TS2339: ..." on its own line.
    (re.compile(r"error TS\d{2,5}\b"), "typescript"),
    # C#: "src/Foo.cs(42,5): error CS0103: ..."
    (re.compile(r"error CS\d{2,5}\b"), "csharp"),
    # Java javac
    (re.compile(r"^.*\.java:\d+:\s*error:"), "java"),
    # Go: "./foo.go:10:5: undefined: bar"
    (re.compile(r"^\S+\.go:\d+:\d+:\s"), "go"),
    # Python SyntaxError / NameError
    (re.compile(r"^\s*(SyntaxError|NameError|ImportError|IndentationError):", re.MULTILINE), "python"),
    # ESLint failing the build
    (re.compile(r"^\s*\d+:\d+\s+error\s+", re.MULTILINE), "eslint"),
    # Webpack / Angular: "Module not found: Error: Can't resolve './foo'"
    (re.compile(r"Module not found:.*Can't resolve"), "module_not_found"),
    # Angular ng build template parse errors
    (re.compile(r"NG\d{4,5}:"), "angular_template"),
    # Generic syntax errors with line refs
    (re.compile(r"SyntaxError:\s"), "syntax_error"),
]

# Package-manager / dependency-resolution errors — customer's lockfile,
# private registry config, or version pin issue.
_CUSTOMER_DEPS_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"npm ERR! code E404\b|npm ERR!.*404 Not Found"), "npm_404"),
    (re.compile(r"npm ERR! code (ETARGET|ERESOLVE)\b"), "npm_resolve"),
    (re.compile(r"Could not resolve dependency"), "npm_resolve"),
    (re.compile(r"npm ERR! peer dep missing"), "npm_peer"),
    # Only NuGet ERRORS. `warning NU1603/NU1608/NU1701/NU1902` lines are
    # printed by every successful restore of an older .NET solution;
    # matching bare `NU\d{4}:` turned an unrelated build failure into
    # "your project has a NuGet restore problem" (es84, 2026-10-31).
    (re.compile(r"error NU\d{4}\b"), "nuget"),  # NU1101, NU1605 etc.
    (re.compile(r"yarn .*error\b"), "yarn"),
    (re.compile(r"pnpm .*ERR_PNPM_"), "pnpm"),
    (re.compile(r"pip.*ERROR:\s+(Could not find|No matching distribution)"), "pip"),
]

# Checked BEFORE the customer patterns: the build target Squad chose is
# not in the tree it uploaded → Squad's build setup is wrong (wrong /
# overwritten source bundle, stale target detection), never the customer.
_INFRA_FIRST_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bMSB1009\b|\bMSB1003\b|Project file does not exist"), "build_target_missing"),
]

# Infrastructure errors — SquadCode (or AWS) owns these. The customer
# has nothing to fix on their end.
_INFRA_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bAccessDenied\b"), "s3_access"),
    (re.compile(r"DOWNLOAD_SOURCE.*(FAILED|FAULT|CLIENT_ERROR)"), "codebuild_source"),
    (re.compile(r"PROVISIONING.*(FAILED|FAULT|CLIENT_ERROR)"), "codebuild_provisioning"),
    (re.compile(r"Cannot allocate memory|out of memory|FATAL ERROR.*allocation"), "oom"),
    (re.compile(r"\bexit (?:status )?(?:137|134|139|244)\b"), "oom"),
    (re.compile(r"unable to resolve host|temporary failure in name resolution"), "network"),
    (re.compile(r"boto3.*\b(Throttling|ServiceUnavailable|InternalServerError)\b"), "aws_api"),
]


# Lines we always drop from the excerpt because they're noise.
_DROP_LINE_PATTERNS = [
    re.compile(r"^\s*$"),
    re.compile(r"^\[Container\]"),
    re.compile(r"^\s*added \d+ packages in"),
    re.compile(r"^\s*npm WARN deprecated"),
    re.compile(r"^\s*npm notice"),
    re.compile(r"^\s*npm info"),
    re.compile(r"^\s*\d+ packages? from \d+ contributors"),
    re.compile(r"^\s*Determining projects to restore"),
    re.compile(r"^\s*Restored "),
    re.compile(r"^\s*Build started"),
]


# ── Extractor ───────────────────────────────────────────────────────────

def _is_noise(line: str) -> bool:
    return any(p.search(line) for p in _DROP_LINE_PATTERNS)


def _find_signal_lines(log_tail: str, max_lines: int = 5) -> list[str]:
    """Pick up to max_lines lines that look like real error content.

    Strategy: walk lines bottom-up (newest first since CloudWatch tail
    ends with the failure), keep ones matching ANY of our compiler /
    deps / infra patterns OR a generic "error:" / "fatal:" prefix.
    Strip ANSI codes. Cap at max_lines so the message stays Slack-sized.
    """
    if not log_tail:
        return []
    lines = log_tail.splitlines()
    all_patterns = (
        [p for p, _ in _CUSTOMER_CODE_PATTERNS]
        + [p for p, _ in _CUSTOMER_DEPS_PATTERNS]
        + [p for p, _ in _INFRA_PATTERNS]
        + [p for p, _ in _INFRA_FIRST_PATTERNS]
    )
    generic_err = re.compile(r"\b(error|fatal|failed|exception)\b", re.IGNORECASE)
    ansi = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
    picked: list[str] = []
    seen: set[str] = set()
    # Walk bottom-up — the failing line tends to be at the very end of
    # the CloudWatch tail.
    for raw in reversed(lines):
        line = ansi.sub("", raw).rstrip()
        if not line or _is_noise(line):
            continue
        # Strict patterns get priority
        if any(p.search(line) for p in all_patterns) or generic_err.search(line):
            # Dedup adjacent repeats (e.g. webpack re-prints the same
            # error twice per recompile cycle).
            key = re.sub(r"\s+", " ", line).strip()[:200]
            if key in seen:
                continue
            seen.add(key)
            picked.append(line.strip())
            if len(picked) >= max_lines:
                break
    picked.reverse()  # restore chronological order
    return picked


def _file_path_in_tail(log_tail: str, touched_files: list[str]) -> str:
    """Return the first touched-file path that appears verbatim in the
    log tail, or empty string if none. Used to upgrade attribution
    from `customer_code` to `squadcode_code` when the failing file is
    one the spec's executor just wrote to.

    Match is case-insensitive substring against the basename AND the
    last 2 path components (so `Features/.../Foo.cs` matches both
    `Foo.cs` and `Features/X/Foo.cs` references in the log).
    Empty / None touched_files → returns "" (no upgrade).
    """
    if not log_tail or not touched_files:
        return ""
    tail_lc = log_tail.lower()
    for path in touched_files:
        if not path:
            continue
        p = path.replace("\\", "/").strip()
        # Try basename first (most common in compile-error lines).
        basename = p.rsplit("/", 1)[-1].lower()
        if basename and basename in tail_lc:
            return path
        # Then the last 2 path components for disambiguation
        # (e.g. `Handlers/CreateOptInStepHandler.cs`).
        parts = p.split("/")
        if len(parts) >= 2:
            tail2 = ("/".join(parts[-2:])).lower()
            if tail2 and tail2 in tail_lc:
                return path
    return ""


def _classify(log_tail: str, touched_files: list[str] | None = None) -> tuple[str, str]:
    """Return (attribution, matched_pattern_name). First match wins.

    When `touched_files` is supplied AND we match a customer_code
    pattern, cross-reference the failing file path against the
    touched-files list (the files the spec's executor wrote to). A
    hit upgrades the attribution to `squadcode_code` — the executor
    introduced the build break, NOT the pre-existing codebase. This
    is the fix for the Acme 2026-05-23 incident where DeepSeek
    V3.2 wrote uncompilable C# / Angular and the customer was told
    "your project's existing code has a C# error" — observably false
    and violating feedback_no_hedging_in_errors.
    """
    if not log_tail:
        return "unknown", ""
    for rx, name in _INFRA_FIRST_PATTERNS:
        if rx.search(log_tail):
            return "squadcode_infra", name
    for rx, name in _CUSTOMER_CODE_PATTERNS:
        if rx.search(log_tail):
            if _file_path_in_tail(log_tail, touched_files or []):
                return "squadcode_code", name
            return "customer_code", name
    for rx, name in _CUSTOMER_DEPS_PATTERNS:
        if rx.search(log_tail):
            return "customer_deps", name
    for rx, name in _INFRA_PATTERNS:
        if rx.search(log_tail):
            return "squadcode_infra", name
    return "unknown", ""


def _framing_for(attribution: str, matched: str) -> tuple[str, str]:
    """Customer-facing intro + next-step pair. Plain language, no hedging."""
    if attribution == "customer_code":
        kind = {
            "typescript": "TypeScript",
            "csharp": "C#",
            "java": "Java",
            "go": "Go",
            "python": "Python",
            "eslint": "ESLint",
            "module_not_found": "missing-import",
            "angular_template": "Angular template",
            "syntax_error": "syntax",
        }.get(matched, "compile")
        return (
            f"your project's existing code has a {kind} error",
            "Fix the error shown below and re-run the spec.",
        )
    if attribution == "customer_deps":
        kind = {
            "npm_404": "an npm package version that no longer exists in the registry",
            "npm_resolve": "an npm dependency that can't be resolved against your package.json",
            "npm_peer": "an unmet peer dependency in package.json",
            "nuget": "a NuGet package restore problem",
            "yarn": "a Yarn dependency error",
            "pnpm": "a pnpm dependency error",
            "pip": "a pip package that can't be installed",
        }.get(matched, "a dependency-resolution problem")
        return (
            f"your project has {kind}",
            "Update the dependency in your lockfile / package manifest and re-run the spec.",
        )
    if attribution == "squadcode_code":
        # Code SquadCode's executor wrote in THIS spec broke the build.
        # Honest framing — the customer didn't write this, our model
        # did. Per feedback_no_hedging_in_errors, no "likely" / no
        # blaming the customer. State the fact and the next step.
        kind = {
            "typescript": "TypeScript",
            "csharp": "C#",
            "java": "Java",
            "go": "Go",
            "python": "Python",
            "eslint": "ESLint",
            "module_not_found": "missing-import",
            "angular_template": "Angular template",
            "syntax_error": "syntax",
        }.get(matched, "compile")
        return (
            f"my last edit produced a {kind} error and the build "
            f"failed before push — your repo is untouched",
            "Re-run the spec to retry; Squad will use the build "
            "log to fix its own mistake. Reply with extra context if "
            "you want to narrow the change.",
        )
    if attribution == "squadcode_infra":
        kind = {
            "s3_access": "S3 access",
            "codebuild_source": "CodeBuild source-download",
            "codebuild_provisioning": "CodeBuild provisioning",
            "oom": "build-container out-of-memory",
            "network": "network resolution",
            "aws_api": "AWS API",
            "build_target_missing": "build target missing from the uploaded source",
        }.get(matched, "build infrastructure")
        return (
            f"build infrastructure error ({kind}) — Squad is investigating",
            "No customer action needed. Re-run the spec; the root cause is being looked into.",
        )
    return (
        "the build failed but the cause isn't clear from the logs",
        "Re-run the spec. If it fails again, check the error block below for clues.",
    )


def _raw_excerpt(log_tail: str, max_chars: int = 600) -> str:
    """Take the tail end of the log, stripped of obvious noise, capped
    to max_chars. Used as an appendix when error_lines is empty or for
    extra context next to the distilled lines."""
    if not log_tail:
        return ""
    ansi = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
    keep: list[str] = []
    for raw in log_tail.splitlines():
        line = ansi.sub("", raw).rstrip()
        if line and not _is_noise(line):
            keep.append(line)
    text = "\n".join(keep[-30:])  # last ~30 non-noise lines max
    if len(text) > max_chars:
        text = "…\n" + text[-max_chars:]
    return text


# ── Public API ──────────────────────────────────────────────────────────

def summarize_build_log(
    log_tail: str,
    *,
    touched_files: list[str] | None = None,
) -> BuildLogSummary:
    """Turn raw CloudWatch tail into a structured customer summary.

    Always returns a BuildLogSummary — never None, never raises. When
    log_tail is empty / unrecognizable, attribution is `unknown` and
    framing falls back to the generic line.

    `touched_files` (optional, keyword-only): list of repo-relative
    file paths the spec's executor wrote to in this milestone (from
    `git diff --name-only HEAD~1 HEAD` on the pre-push commit). When
    supplied, customer_code attributions are upgraded to squadcode_code
    if the failing file appears in this list — the executor wrote the
    bad code, not the customer. Callers that don't yet thread this
    list through keep the old behaviour (every compile error → blame
    customer), so the change is fully backward-compatible.
    """
    if not log_tail or not isinstance(log_tail, str):
        return BuildLogSummary(
            attribution="unknown",
            framing="the build failed but no log output was captured",
            action="Re-run the spec. If it fails again, contact Squad support.",
        )
    attribution, matched = _classify(log_tail, touched_files=touched_files)
    framing, action = _framing_for(attribution, matched)
    error_lines = _find_signal_lines(log_tail)
    excerpt = _raw_excerpt(log_tail) if not error_lines else ""
    return BuildLogSummary(
        attribution=attribution,
        framing=framing,
        action=action,
        error_lines=error_lines,
        raw_excerpt=excerpt,
        matched_pattern=matched,
    )


# ── Rendering helpers ───────────────────────────────────────────────────

def render_failure_block(
    project_name: str,
    summary: BuildLogSummary,
    *,
    max_chars: int = 1500,
) -> str:
    """Render a Slack/WhatsApp-friendly multi-line failure block.

    Caps total length at max_chars so we don't blow past message-size
    limits on either channel. Slack supports up to 4 KB per message
    block; WhatsApp Cloud API caps body text at 4096 chars. 1500 is
    well within both with room for the surrounding summary."""
    pn = project_name or "?"
    head = f"❌ *{pn}* — {summary.framing}"
    parts: list[str] = [head]
    if summary.error_lines:
        parts.append("")
        parts.append("```")
        body = "\n".join(summary.error_lines)
        # Keep error block bounded so a single very long stack doesn't
        # dominate the message.
        if len(body) > 900:
            body = body[:899] + "…"
        parts.append(body)
        parts.append("```")
    elif summary.raw_excerpt:
        parts.append("")
        parts.append("```")
        parts.append(summary.raw_excerpt)
        parts.append("```")
    if summary.action:
        parts.append("")
        parts.append(f"_{summary.action}_")
    out = "\n".join(parts)
    if len(out) > max_chars:
        out = out[: max_chars - 1] + "…"
    return out
