"""Strict-ish parser for the LLM's Discovery JSON output.

Parsing is tolerant (code-fence stripping, list-or-dict
per_project_analysis). Validation is strict — see report_validator.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .models import (
    ComponentInventoryItem,
    DiscoveryFinding,
    DiscoveryQuestion,
    DiscoveryReport,
    DiscoveryRisk,
    DiscoveryStep,
    DiscoveryUnknown,
    ProjectInvolvement,
)

_COMPONENT_STATUSES = {"missing", "partial", "broken", "complete"}

# Match a fenced JSON block anywhere in the text — handles both
# prose-prefixed outputs and fence-only outputs. Real model outputs
# (session 46fdfb17) start with prose like "I must emit..." then a
# fenced JSON block; the old `_strip_fences` only stripped fences
# when they were at offset zero, which dropped the whole report.
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_BARE_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)

# DeepSeek's native tool-call markup (DSML) — when DeepSeek-v4-pro is
# routed through litellm's openai-compatible adapter, it sometimes
# emits its NATIVE tool-call format as plain TEXT in the response body
# instead of using the OpenAI-style structured `tool_calls` field.
# Real failure mode (2026-05-27 spec_3ff67b00 / S-PPQ3N6 incident):
# discovery's final round asked for the DiscoveryReport JSON, DeepSeek
# emitted DSML markup invoking `read_file` as text, the parser saw
# non-JSON garbage, and the report came back empty with confidence=1.0
# (validator default), findings=0, inventory=[] — leading spec_gen to
# scope='unknown' and a wasteful force-work retry.
#
# Format example:
#   <｜｜DSML｜｜tool_calls>
#   <｜｜DSML｜｜invoke name="read_file">
#   <｜｜DSML｜｜parameter name="file_path" string="true">path/to.cs</｜｜DSML｜｜parameter>
#   </｜｜DSML｜｜invoke>
#   </｜｜DSML｜｜tool_calls>
#
# The pipe characters are U+FF5C (FULLWIDTH VERTICAL LINE), not ASCII |.
_DSML_TOOL_CALL_RE = re.compile(
    r"<｜｜DSML｜｜tool_calls>"
    r".*?"
    r"<｜｜DSML｜｜invoke name=\"([^\"]+)\">"
    r".*?"
    r"</｜｜DSML｜｜tool_calls>",
    re.DOTALL,
)


def _detect_dsml_leak(raw: str) -> str | None:
    """Detect DeepSeek's native DSML tool-call markup leaking as text.

    Returns the invoked tool name when DSML is present, else None.
    The tool name is for telemetry; the caller treats any non-None
    return as "model emitted a tool call as text instead of the
    requested JSON report".
    """
    if not raw or "DSML" not in raw:
        return None
    m = _DSML_TOOL_CALL_RE.search(raw)
    if m:
        return m.group(1)
    return None


def _strip_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _repair_truncated_json(text: str) -> str | None:
    """Best-effort repair of a JSON object truncated mid-token.

    Real failure mode this targets (2026-05-26 spec_0dc2c4cc incident):
    the discovery LLM emits a giant JSON payload, the response hits
    `max_tokens` mid-string, leaving something like:

        {"per_project_analysis": {"proj_X": {"affects": true,
         "why": "Primary owner...", "summary": "Has ~80% of the data lay

    The closing quotes / braces never arrive → `json.loads` rejects
    the whole document → discovery returns an empty report → spec_gen
    runs blind on vague todos.

    This repair walks the text tracking bracket depth, finds the LAST
    fully-closed inner structure (the most recent `}` or `]` that
    happened while still inside the root), truncates there, then
    closes whatever brackets are still open. Result: a smaller but
    well-formed JSON containing every COMPLETE per-project entry the
    model managed to emit before truncation. The validator's existing
    summary-derivation path ([[report_validator]] lines 87-95) then
    synthesizes `summary` from `per_project_analysis[].why`.

    Returns the repaired JSON string, or None when repair is
    impossible (no inner structure ever closed; not a JSON object
    start). NEVER raises.

    Caveats:
      - String content with unescaped braces/brackets is rare in
        well-trained model output but possible. The repair handles
        escapes (\\\") and quoted strings, so brackets inside strings
        don't move the depth counter.
      - If the model truncates in the MIDDLE of the first per-project
        entry (before any inner close), no recovery is possible —
        last_safe_close stays -1 and we return None. That falls
        through to the existing "no JSON object found" error path.
    """
    text = (text or "").strip()
    if not text or not text.startswith("{"):
        return None

    depth = 0
    in_string = False
    escape = False
    last_safe_close = -1  # position of the last `}`/`]` that left depth >= 1

    for i, ch in enumerate(text):
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{" or ch == "[":
            depth += 1
        elif ch == "}" or ch == "]":
            depth -= 1
            if depth >= 1:
                last_safe_close = i

    if depth == 0 and not in_string:
        return text  # already balanced — the caller should retry json.loads anyway
    if last_safe_close == -1:
        return None  # nothing recoverable; truncated before any inner close

    candidate = text[: last_safe_close + 1]
    # Trim trailing comma left by the cut, plus any whitespace.
    candidate = candidate.rstrip()
    while candidate.endswith(","):
        candidate = candidate[:-1].rstrip()

    # Walk the candidate to compute its remaining open stack, then
    # append the matching closers. Independent pass — don't trust the
    # forward-pass `depth` since we cut text after it.
    stack: list[str] = []
    in_string = False
    escape = False
    for ch in candidate:
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch == "}" or ch == "]":
            if stack:
                stack.pop()
    while stack:
        candidate += stack.pop()
    return candidate


def _extract_json(raw: str) -> tuple[dict[str, Any] | None, str]:
    """Pull a JSON object out of an LLM response that may be wrapped in
    prose, fenced anywhere in the text, or already pure JSON.

    Returns (parsed_dict, error_string). Tries strategies in order:
      1. Strip leading/trailing fences (the old behaviour).
      2. Find a fenced JSON block anywhere in the text.
      3. Greedy match the largest `{...}` substring.
      4. Truncation repair — close unterminated strings + open
         brackets, retry parse. Recovers reports where the model hit
         max_tokens mid-payload.
    """
    text = _strip_fences(raw)
    if not text:
        return None, "empty discovery response"
    # 1. Pure JSON.
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data, ""
    except Exception:
        pass
    # 2. Fenced JSON block anywhere in the text.
    fenced = _FENCED_JSON_RE.search(raw or "")
    if fenced:
        try:
            data = json.loads(fenced.group(1))
            if isinstance(data, dict):
                return data, ""
        except Exception:
            pass
    # 3. Greedy curly-brace span (last resort).
    bare = _BARE_JSON_RE.search(raw or "")
    bare_err = ""
    if bare:
        try:
            data = json.loads(bare.group(0))
            if isinstance(data, dict):
                return data, ""
        except Exception as exc:  # noqa: BLE001
            bare_err = str(exc)
    # 4. Truncation repair — applied to the largest candidate we have
    # so far (bare > text). Don't blame "could not parse" until the
    # repair path also fails: a truncated report with one complete
    # per_project entry is enough for the validator to derive summary.
    repair_source = bare.group(0) if bare else text
    repaired = _repair_truncated_json(repair_source)
    if repaired:
        try:
            data = json.loads(repaired)
            if isinstance(data, dict):
                return data, "truncated JSON repaired"
        except Exception:
            pass
    if bare_err:
        return None, f"could not parse discovery JSON: {bare_err}"
    return None, "no JSON object found in discovery response"


def parse_discovery_report(raw: str) -> DiscoveryReport:
    data, err = _extract_json(raw)
    if data is None:
        # Before giving up, check if the model leaked DeepSeek's native
        # tool-call markup (DSML) as text. That's a model-side bug
        # surfaced through litellm's openai-compatible adapter — not
        # the same as "model genuinely failed to produce a report."
        # Surface a SPECIFIC error so ops + the validator know what
        # happened, instead of the generic "no JSON object found"
        # message that's been masking the issue.
        leaked_tool = _detect_dsml_leak(raw or "")
        if leaked_tool:
            err = (
                f"dsml_tool_call_leaked: model emitted DeepSeek native "
                f"tool-call markup as text (invoked='{leaked_tool}') "
                f"instead of the requested DiscoveryReport JSON. The "
                f"openai-compatible adapter does not translate DSML "
                f"to OpenAI tool_calls — discovery received empty data."
            )
        return DiscoveryReport(raw_text=raw, error=err)

    report = DiscoveryReport(
        summary=str(data.get("summary") or "").strip(),
        confidence=_float(data.get("confidence"), 0.0),
        raw_text=raw,
    )

    ppa = data.get("per_project_analysis") or {}
    if isinstance(ppa, dict):
        for pid, entry in ppa.items():
            if isinstance(entry, dict):
                report.per_project_analysis.append(ProjectInvolvement(
                    project_id=str(pid).strip(),
                    affects=bool(entry.get("affects")),
                    why=str(entry.get("why") or "").strip(),
                    summary=str(entry.get("summary") or "").strip(),
                ))
    elif isinstance(ppa, list):
        for entry in ppa:
            if isinstance(entry, dict):
                report.per_project_analysis.append(ProjectInvolvement(
                    project_id=str(entry.get("project_id") or "").strip(),
                    affects=bool(entry.get("affects")),
                    why=str(entry.get("why") or "").strip(),
                    summary=str(entry.get("summary") or "").strip(),
                ))

    for item in data.get("component_inventory") or []:
        if isinstance(item, dict):
            status = str(item.get("status") or "missing").strip().lower()
            if status not in _COMPONENT_STATUSES:
                status = "missing"
            ev = item.get("evidence") or []
            if not isinstance(ev, list):
                ev = []
            component = str(item.get("component") or "").strip()
            if not component:
                continue
            _clean_ev = [str(x).strip() for x in ev if str(x).strip()]
            # project_id: prefer the model's explicit field, else derive from
            # the first evidence path `<project_id>/<repo>/<path>`.
            _pid = str(item.get("project_id") or "").strip()
            if not _pid and _clean_ev:
                _first = _clean_ev[0].lstrip("/")
                _pid = _first.split("/", 1)[0] if "/" in _first else ""
            report.component_inventory.append(ComponentInventoryItem(
                component=component,
                status=status,  # type: ignore[arg-type]
                evidence=_clean_ev,
                notes=str(item.get("notes") or "").strip(),
                project_id=_pid,
            ))

    for item in data.get("findings") or []:
        if isinstance(item, dict):
            report.findings.append(DiscoveryFinding(
                text=str(item.get("text") or "").strip(),
                file=str(item.get("file") or "").strip(),
                lines=str(item.get("lines") or "").strip(),
            ))

    for item in data.get("plan") or []:
        if isinstance(item, dict):
            files = item.get("files_hint") or []
            if not isinstance(files, list):
                files = []
            report.plan.append(DiscoveryStep(
                title=str(item.get("title") or "").strip(),
                why=str(item.get("why") or "").strip(),
                files_hint=[str(x).strip() for x in files if str(x).strip()],
                acceptance_check=str(item.get("acceptance_check") or "").strip(),
            ))

    for item in data.get("questions") or []:
        if isinstance(item, dict):
            report.questions.append(DiscoveryQuestion(
                text=str(item.get("text") or "").strip(),
                why_needed=str(item.get("why_needed") or "").strip(),
            ))

    for item in data.get("risks") or []:
        if isinstance(item, dict):
            sev = str(item.get("severity") or "medium").lower()
            if sev not in {"low", "medium", "high"}:
                sev = "medium"
            report.risks.append(DiscoveryRisk(
                text=str(item.get("text") or "").strip(),
                severity=sev,  # type: ignore[arg-type]
            ))

    for item in data.get("unknowns") or []:
        if isinstance(item, dict):
            report.unknowns.append(DiscoveryUnknown(
                text=str(item.get("text") or "").strip(),
            ))

    return report


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except Exception:
        return default
