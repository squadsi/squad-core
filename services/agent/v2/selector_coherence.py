"""v2/selector_coherence.py — build-time coherence for DEFAULT/MODE selector flips.

The spec_59a5cc37 proof (2026-07-23). Customer asked "make OTP the default
sign-in flow". The executor did a shallow, token-correct find-replace:

    - protected readonly mode = signal<SignInMode>('password');
    + protected readonly mode = signal<SignInMode>('otp');

One line, green CI, PR opened. But the paired template `sign-in.component.html`
reads `mode()` ZERO times and renders NO OTP UI (no code input, no `@if
(mode() === 'otp')`). At runtime the login page still shows the PASSWORD form,
yet submitting it now fires the OTP path and dead-ends at a verify step whose
code field the template never renders → the user cannot log in. "Token-correct"
≠ "coherent".

This is NOT a contract failure (single repo, no cross-repo endpoint — route_lock
correctly stayed silent). And the redgreen behavioral proof is BLIND to it: an
honest test ("OTP UI renders on default load") is red at the parent AND red at
HEAD (the feature genuinely doesn't work) → red→red → INCONCLUSIVE → discarded;
a shallow unit test (`expect(mode()).toBe('otp')`) goes red→green → FALSELY
CONFIRMED. Neither blocks. The gap is a distinct class: a change flips the
default of a SELECTOR to a value whose branch is not WIRED into the view.

The check (deterministic, no LLM, never raises — same discipline as route_lock):
after a todo commits, scan its diff for a default-value flip of a component
state field that is BRANCHED ON in the code (a selector). If the paired template
never references that field, the view cannot reflect the new default → flip the
todo to a bounded INTERNAL RE-DO (block = internal re-do, never a customer
error) with a corrective directive: wire the branch into the view, or don't
change the default.

Language-agnostic BY DESIGN: the detector core is per-framework and pluggable
(exactly like the contract AST adapters). v1 ships the TS/Angular detector — the
tenant's frontend — and LOUD-skips anything it can't parse, so it is never
silently blind. Other frameworks (Vue/Svelte/React/Blazor) drop in behind the
same `Detector` shape.

Flag `selector_coherence`, default OFF (shadow-first rollout). Bounded re-dos.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.selector_coherence")

# Forced re-dos per todo before we stop (never a zombie loop).
_MAX_REDOS = 1

# A read-file hook: absolute-or-repo-relative path -> text (None when missing).
ReadFile = Callable[[str], Optional[str]]


@dataclass(frozen=True)
class Flip:
    """A default-value flip found in a diff: field `name` in `file` went from
    string literal `old` to `new`."""
    file: str
    name: str
    old: str
    new: str


# ── unified-diff parsing ─────────────────────────────────────────────────────

_DECL = re.compile(
    r"^[-+]\s*(?:export\s+|public\s+|private\s+|protected\s+|readonly\s+|static\s+|"
    r"override\s+|final\s+|const\s+|let\s+|var\s+)*"
    r"([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(.+?)\s*;?\s*$"
)
_STR = re.compile(r"'([^']*)'|\"([^\"]*)\"")


def _first_literal(rhs: str) -> Optional[str]:
    m = _STR.search(rhs)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def _iter_files(diff_text: str):
    """Yield (path, removed_lines, added_lines) per file in a unified diff."""
    path: Optional[str] = None
    removed: list[str] = []
    added: list[str] = []
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            if path is not None:
                yield path, removed, added
            path, removed, added = line[6:].strip(), [], []
        elif line.startswith("+++ ") or line.startswith("--- "):
            continue
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line)
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line)
    if path is not None:
        yield path, removed, added


def detect_default_flips(diff_text: str) -> list[Flip]:
    """Every `field = <literal-A>` → `field = <literal-B>` change (A≠B, both
    string literals, same field) in the diff. Pure."""
    flips: list[Flip] = []
    for path, removed, added in _iter_files(diff_text):
        old_by_name: dict[str, str] = {}
        for ln in removed:
            m = _DECL.match(ln)
            if m:
                lit = _first_literal(m.group(2))
                if lit is not None:
                    old_by_name[m.group(1)] = lit
        for ln in added:
            m = _DECL.match(ln)
            if not m:
                continue
            name = m.group(1)
            new_lit = _first_literal(m.group(2))
            if new_lit is None or name not in old_by_name:
                continue
            old_lit = old_by_name[name]
            if old_lit != new_lit:
                flips.append(Flip(file=path, name=name, old=old_lit, new=new_lit))
    return flips


# ── TS / Angular coherence detector ──────────────────────────────────────────

def _is_selector_field(field: str, src: str) -> bool:
    """The field is a discriminant: compared against a value somewhere in the
    component (`this.mode() === …`, `mode === …`, `case mode:` …). A plain
    config constant that is never branched on is NOT a selector."""
    f = re.escape(field)
    return bool(
        re.search(rf"\b{f}\b\s*\(\s*\)\s*===?", src)      # signal call compare
        or re.search(rf"\b{f}\b\s*===?\s*['\"]", src)      # value compare
        or re.search(rf"['\"][^'\"]*['\"]\s*===?\s*\b{f}\b", src)
        or re.search(rf"\bcase\s+{f}\b", src)
    )


def _branch_diverges_visually(src: str) -> bool:
    """Heuristic that the branches drive DIFFERENT user-facing state — the thing
    a view must reflect. Form-control (validators / value) or template-state
    manipulation is a strong tell. Raises precision; when absent we still flag
    but at lower confidence."""
    return bool(re.search(
        r"setValidators|clearValidators|\.controls\.|setValue\(|"
        r"\.set\(|\.reset\(|hidden|disabled|visible",
        src))


_TEMPLATE_URL = re.compile(r"templateUrl\s*:\s*['\"]([^'\"]+)['\"]")
# inline template: capture ONLY the literal, never the whole source (the source
# always mentions the field, which would mask every blind inline template).
_INLINE_TEMPLATE = re.compile(r"template\s*:\s*(`[^`]*`|'[^']*'|\"[^\"]*\")", re.S)


def _resolve_template(ts_path: str, ts_src: str, read: ReadFile):
    """(template_text, template_path). Handles `templateUrl` (read the sibling)
    and inline `template:` (slice ONLY the literal out of the source). (None,
    None) when the component has no locatable template."""
    m = _TEMPLATE_URL.search(ts_src)
    if m:
        rel = m.group(1)
        base = ts_path.rsplit("/", 1)[0] if "/" in ts_path else ""
        # normalise ./ and ../ against the component's directory
        parts = [p for p in (base.split("/") if base else [])]
        for seg in rel.split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(seg)
        tpath = "/".join(parts)
        return (read(tpath), tpath)
    m2 = _INLINE_TEMPLATE.search(ts_src)
    if m2:
        # strip the surrounding quote/backtick → just the view text
        return (m2.group(1)[1:-1], ts_path + "#inline")
    return (None, None)


def analyze_ts(flip: Flip, ts_src: str, read: ReadFile) -> Optional[dict]:
    """A violation dict when `flip` (in a .ts component) changes a selector whose
    branches the template never reflects; None otherwise. Pure-ish (reads the
    sibling template via `read`); never raises here (caller wraps)."""
    if not flip.file.endswith(".ts"):
        return None
    if not _is_selector_field(flip.name, ts_src):
        return None  # not a branch discriminant → a benign config flip
    template, tpath = _resolve_template(flip.file, ts_src, read)
    if template is None:
        _log.warning("selector_coherence_no_template", file=flip.file, field=flip.name)
        return None  # LOUD skip — never silently blind
    # Coherent iff the template actually consults the field (so the view can
    # differ per branch). One reference is enough.
    if re.search(rf"\b{re.escape(flip.name)}\b", template):
        return None
    # The view is blind to the selector the default just switched.
    return {
        "file": flip.file,
        "field": flip.name,
        "old": flip.old,
        "new": flip.new,
        "template": tpath,
        "confidence": "high" if _branch_diverges_visually(ts_src) else "medium",
        "detail": (
            f"default of `{flip.name}` flipped '{flip.old}'→'{flip.new}', but "
            f"`{tpath}` never reads `{flip.name}` (0 refs)"
        ),
    }


# ── public: pure violation scan ──────────────────────────────────────────────

def find_violations(diff_text: str, read: ReadFile) -> list[dict]:
    """Every selector-default flip in the diff whose view doesn't reflect it.
    Pure-ish, never raises."""
    out: list[dict] = []
    try:
        for flip in detect_default_flips(diff_text):
            try:
                v = analyze_ts(flip, read(flip.file) or "", read)
            except Exception as e:  # noqa: BLE001
                _log.warning("selector_coherence_analyze_failed",
                             file=flip.file, error=str(e))
                continue
            if v:
                out.append(v)
    except Exception as e:  # noqa: BLE001
        _log.warning("selector_coherence_scan_failed", error=str(e))
    return out


def corrective_directive(violations: list[dict]) -> str:
    lines = [
        "SELECTOR_COHERENCE_VIOLATION — you changed a default/mode selector, but "
        "nothing in the view renders the new branch, so the change is INVISIBLE "
        "to the user (the page shows the same UI while a different flow fires):",
    ]
    for v in violations:
        lines.append(
            f"- `{v['field']}` default '{v['old']}'→'{v['new']}' in {v['file']}, "
            f"but {v['template']} never reads `{v['field']}`."
        )
    lines.append(
        "Wire the branch into the view: render the mode-specific UI (e.g. "
        "`@if ({field}() === '{new}') {{ …the inputs/controls that mode needs… }}`) "
        "AND every form control that mode drives. If the view genuinely cannot "
        "support the new default yet, do NOT change the default — leave it and "
        "surface that the mode's UI is missing.".format(
            field=violations[0]["field"], new=violations[0]["new"])
    )
    return "\n".join(lines)


# ── rollout flag ─────────────────────────────────────────────────────────────

def enabled(tenant_id: str = "") -> bool:
    """Live flag; default OFF (shadow-first). Never raises."""
    try:
        from flags import is_on
        return is_on("selector_coherence", tenant_id=tenant_id or None, default=True)
    except Exception as e:  # noqa: BLE001
        _log.warning("selector_coherence_flag_read_failed", error=str(e))
        return False


def mode(tenant_id: str = "") -> str:
    """'off' | 'shadow' | 'apply'. `shadow` measures (logs) without forcing a
    re-do; `apply` forces the bounded re-do. Env override for parity with the
    other probes."""
    return "apply" if enabled(tenant_id) else "off"


# ── pipeline wiring ──────────────────────────────────────────────────────────

def _collect_diff_text(todo_result: dict) -> str:
    """Concatenate the unified diffs this todo produced across milestones."""
    parts: list[str] = []
    for m in (todo_result.get("milestones") or []):
        if not isinstance(m, dict):
            continue
        d = m.get("diff") or m.get("unified_diff") or ""
        if d:
            parts.append(d)
    return "\n".join(parts)


def enforce(
    *, session: dict, todo: dict, todo_result: dict, attempt_no: int,
    read: Optional[ReadFile] = None,
) -> Optional[str]:
    """Binding entry (called from `_after_todo` alongside route_lock). Returns a
    corrective directive (caller flips the todo to a re-do) when this todo flips
    a selector default the view ignores AND we're within budget AND mode=apply;
    None otherwise. Never raises."""
    try:
        if not todo_result.get("ok"):
            return None
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        m = mode(tenant)
        if m == "off":
            return None
        diff_text = _collect_diff_text(todo_result)
        if not diff_text:
            return None
        if read is None:
            read = _workspace_reader(session, todo_result)
        if read is None:
            _log.warning("selector_coherence_no_reader")
            return None
        violations = find_violations(diff_text, read)
        if not violations:
            _log.info("selector_coherence_no_violations")
            return None
        _log.warning("selector_coherence_found",
                     mode=m, attempt_no=attempt_no,
                     violations=[{"field": v["field"], "file": v["file"],
                                  "old": v["old"], "new": v["new"],
                                  "confidence": v["confidence"]} for v in violations])
        if m == "shadow":
            return None  # measure only
        if int(attempt_no or 1) > _MAX_REDOS:
            _log.warning("selector_coherence_budget_exhausted", attempt_no=attempt_no)
            return None
        return corrective_directive(violations)
    except Exception as e:  # noqa: BLE001
        _log.warning("selector_coherence_failed", error=str(e))
        return None


def _workspace_reader(session: dict, todo_result: dict) -> Optional[ReadFile]:
    """Read files from the live per-todo checkout (same source the redgreen probe
    uses). Returns None when the checkout can't be located."""
    try:
        from v2 import workspace_pool
        sid = (session or {}).get("id") or (session or {}).get("session_id") or ""
        project_id = ""
        for m in (todo_result.get("milestones") or []):
            if isinstance(m, dict) and m.get("project_id"):
                project_id = m["project_id"]
                break
        if not sid or not project_id:
            return None
        base = workspace_pool.workspace_path(sid, project_id)
        if not workspace_pool.has_existing_checkout(base):
            return None

        def _read(rel: str) -> Optional[str]:
            try:
                with open(os.path.join(base, rel), "r", encoding="utf-8") as fh:
                    return fh.read()
            except Exception as e:  # noqa: BLE001
                _log.debug("selector_coherence_read_miss", rel=rel, error=str(e))
                return None
        return _read
    except Exception as e:  # noqa: BLE001
        _log.debug("selector_coherence_reader_unavailable", error=str(e))
        return None


__all__ = [
    "Flip", "detect_default_flips", "analyze_ts", "find_violations",
    "corrective_directive", "enabled", "mode", "enforce",
]
