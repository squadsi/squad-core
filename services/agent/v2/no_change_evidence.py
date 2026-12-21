"""v2/no_change_evidence.py — deterministic, PIPELINE-side verifier for a
NO_CHANGES_NEEDED claim.

Why this exists (spec_4092b8c, 2026-08-20): the empty-completion guard's
`suspect_no_change` heuristic told a paying customer "marked done but shipped
no code — likely incomplete" about a CORRECT spec — the old admin panel
legitimately needed no edits (the feature already existed) while the sibling
projects shipped. The fix must be GROUNDED: the executing LLM already abuses
NO_CHANGES_NEEDED as an escape hatch (that is why v2/gates.py's
validate_execution_result exists), so a self-asserted "I verified it" flag is
worthless. Instead, THIS module — pipeline code, running after the model has
finished — checks the model's CITED evidence against ground truth on disk:

    NO_CHANGES_NEEDED: <reason> [evidence: path/to/file.ext:L10-40]
    NO_CHANGES_NEEDED: <reason> [evidence: path/to/file.ext:symbolName]

verified=True requires ALL of:
  * the executor made >= 1 real inspection tool call (read/atlas/grep — the
    caller passes the count it already computed for GATE-3's R1 check);
  * the cited path exists INSIDE the live workspace clone (relative only —
    absolute paths, `..` traversal, and build/VCS artifact dirs are rejected);
  * the cited symbol is grep-findable AND identifier-shaped (>= 5 chars),
    OR the cited line range (bounded width) is in-bounds; AND
  * the cited evidence REFERENCES THE TODO: the symbol, or the code inside the
    cited line range, contains a significant token from the todo text. Without
    this a model could "verify" by citing any real file+symbol that has nothing
    to do with the todo (README.md:the, package.json:L1-2) — the exact bypass
    an independent fable review found (2026-08-20). The bar is not "the feature
    exists" (that is the acceptance gate's job) but "the model inspected real
    code about THIS todo", which is materially stronger than prompt compliance.

Anything missing/unparseable/absent/off-topic → verified=False. Default to NOT
verified: a missed real gap (false negative here) merely keeps today's
behaviour; a false positive would hide an uncovered half from the customer.

Pure except the disk reads it is handed (workspace_dir). Never raises.
This file is on DENY_PATHS (observability/self_dev_scope.py): the
self-improvement lane may never edit its own no-op exemption proof.
"""
from __future__ import annotations

import os
import re

_MARKER = "NO_CHANGES_NEEDED:"
_EVID_RE = re.compile(r"\[\s*evidence\s*:\s*([^\]]+?)\s*\]", re.IGNORECASE)
# L10-40 / L10-L40 / L10 / 10-40 (en-dash tolerated; models emit it)
_LINES_RE = re.compile(r"^L?(\d{1,7})(?:\s*[-–]\s*L?(\d{1,7}))?$", re.IGNORECASE)
_MAX_READ_BYTES = 5_000_000  # cap the grep read; a cited file is source code
_MIN_SYMBOL_LEN = 5  # raised from 3: 3-char "ids" match everything (the, ion…)
_MAX_RANGE_LINES = 80  # a citation of L1-L99999 trivially contains any token
# Identifier-shaped symbol: a real code name, not a stopword substring.
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{4,}$")
# Build/VCS/vendor dirs — code the model didn't write, or generated: citing a
# planted file under node_modules/ (which GATE-3 filters out of changed_files)
# must not verify a no-op.
_EXCLUDE_DIRS = (
    ".git/", "node_modules/", "dist/", "build/", "out/", ".next/", "vendor/",
    "__pycache__/", ".venv/", "venv/", "coverage/", ".sq_artifacts/",
    "bin/", "obj/", ".vs/", ".angular/", ".idea/", ".vscode/", ".gradle/",
    "target/", ".cache/", ".nuxt/", ".svelte-kit/",
)
# Todo-token extraction: identifier-shaped words >= 5 chars, minus generic
# action/scaffolding words that appear in every todo (so a token match means
# the SUBJECT matter, not "add"/"update").
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,}")
_TOKEN_STOP = {
    "should", "would", "could", "there", "their", "these", "those", "which",
    "where", "while", "about", "after", "before", "please", "needs", "need",
    "create", "created", "creates", "update", "updated", "updates", "change",
    "changed", "changes", "delete", "remove", "added", "adding", "modify",
    "implement", "implemented", "feature", "features", "project", "projects",
    "panel", "screen", "page", "pages", "button", "field", "fields", "value",
    "values", "system", "using", "based", "return", "returns", "existing",
    "already", "still", "shows", "display", "displays", "appears", "option",
    # code-syntax homographs — appear in ~every source file, so a todo that
    # merely mentions one would make the tie near-vacuous (fable T1 2026-08-20:
    # "import" matched 96% of files, "model"/"table" ~28%).
    "import", "export", "function", "module", "class", "public", "static",
    "string", "number", "object", "interface", "default", "package", "include",
    "require", "const", "async", "await", "print", "console", "component",
}


def _log():
    from observability.logging import get_logger  # noqa: PLC0415 — lazy: keep import-time pure
    return get_logger("no_change_evidence")


def _not_verified(reason: str) -> dict:
    return {"verified": False, "evidence": {}, "reason": reason}


def _significant_tokens(todo_text: str) -> set[str]:
    """Lowercased identifier-shaped tokens (>= 5 chars, non-stopword) naming the
    todo's SUBJECT — the evidence must reference at least one of these so
    'verified' can't be earned by citing an unrelated real file."""
    out: set[str] = set()
    for m in _TOKEN_RE.finditer(todo_text or ""):
        w = m.group(0).lower()
        if w not in _TOKEN_STOP:
            out.add(w)
    return out


def _references_todo(region: str, todo_tokens: set) -> bool:
    """True when the cited code region names the todo's subject. A todo token is
    matched as a substring (lowercased) so camelCase compounds count —
    `certificateIssueDate` references the token `certificate`. No todo context
    (empty token set) → cannot tie evidence to the todo → NOT a reference."""
    if not todo_tokens:
        return False
    low = (region or "").lower()
    return any(t in low for t in todo_tokens)


def _citations(final_text: str) -> list[str]:
    """Evidence citations, marker-line first (the convention), then anywhere
    in the final message (models wrap lines). Deduped, order-preserving."""
    out: list[str] = []
    marker_seen = False
    for ln in final_text.splitlines():
        if ln.strip().startswith(_MARKER):
            marker_seen = True
            out.extend(m.group(1).strip() for m in _EVID_RE.finditer(ln))
    if not marker_seen:
        return []
    for m in _EVID_RE.finditer(final_text):
        c = m.group(1).strip()
        if c not in out:
            out.append(c)
    return [c for i, c in enumerate(out) if c and c not in out[:i]]


def _resolve_in_workspace(workspace_dir: str, cited_path: str):
    """(abs_path, "") when the cited path is a REAL source file inside the
    workspace; (None, reason) otherwise. Rejects absolute paths, `..` traversal,
    build/VCS artifact dirs, and re-checks containment on the realpath so a
    symlink can't escape."""
    p = (cited_path or "").strip().strip("`'\"")
    if not p:
        return None, "empty_path"
    norm = p.replace("\\", "/")
    if norm.startswith("/") or os.path.isabs(p) or re.match(r"^[A-Za-z]:", p):
        return None, "path_not_relative"
    if ".." in norm.split("/"):
        return None, "path_traversal"
    # Segment match, NOT substring/lstrip: `str.lstrip("./")` strips the leading
    # DOT off `.git/…`/`.next/…` (each char is stripped) so those dot-dirs
    # evaded exclusion and `.git/HEAD` — which carries the todo-derived branch
    # ref — became a universal verify key (fable 2026-08-20). Segment match also
    # avoids false-rejecting legit paths like src/building.ts or binder/ that a
    # startswith("bin")/substring test would kill.
    _segs = [s for s in norm.lower().split("/") if s not in ("", ".")]
    _excluded = {d.rstrip("/") for d in _EXCLUDE_DIRS}
    if any(s in _excluded for s in _segs):
        return None, "path_in_artifact_dir"
    full = os.path.join(workspace_dir, p)
    root = os.path.realpath(workspace_dir)
    real = os.path.realpath(full)
    if real != root and not real.startswith(root + os.sep):
        return None, "path_escapes_workspace"
    if not os.path.isfile(full):
        return None, "path_missing"
    return full, ""


def _norm_rel(path: str) -> str:
    p = (path or "").strip().strip("`'\"").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _check_one(workspace_dir: str, citation: str, todo_tokens: set,
               touched: frozenset, tracked: frozenset) -> dict:
    """Verify one `path:spec` citation against disk. Returns the module's
    standard result dict (verified only when EVERY condition holds, INCLUDING
    that the cited evidence references the todo subject AND is PRE-EXISTING code
    — tracked at HEAD and not created/edited by the model this run)."""
    if ":" in citation:
        cited_path, spec = citation.rsplit(":", 1)
        spec = spec.strip()
    else:
        cited_path, spec = citation, ""
    rel_norm = _norm_rel(cited_path)
    # A model can plant a token-bearing file at a path GATE-3's changed-file
    # filter drops (so no_diff still fires) then cite it. Evidence must be code
    # that already existed — reject anything the run touched (fable MF-2)…
    if rel_norm in touched:
        return _not_verified("cited_path_touched_this_run")
    # …and, when the tracked-at-HEAD set is available, require the citation to be
    # a file that existed BEFORE this run. This kills the whole plant class —
    # incl. a plant in a GITIGNORED path that `git status` never reports, the
    # residual fable found (2026-08-20). Empty set (git unavailable) → skip and
    # fall back to the touched + artifact-dir layers (fail-safe).
    if tracked and rel_norm not in tracked:
        return _not_verified("cited_path_not_tracked_at_head")
    full, why = _resolve_in_workspace(workspace_dir, cited_path)
    if full is None:
        return _not_verified(why)
    if not spec:
        # A bare path proves the file exists, not that its CONTENT already
        # implements the todo — demand a symbol or line range.
        return _not_verified("citation_missing_symbol_or_lines")
    try:
        with open(full, "rb") as fh:
            raw = fh.read(_MAX_READ_BYTES)
        text = raw.decode("utf-8", errors="replace")
    except OSError as read_err:
        _log().debug("no_change_evidence.read_failed",
                     error=type(read_err).__name__)
        return _not_verified("cited_file_unreadable")
    rel = cited_path.strip().strip("`'\"")
    lines_m = _LINES_RE.match(spec)
    if lines_m:
        start = int(lines_m.group(1))
        end = int(lines_m.group(2)) if lines_m.group(2) else start
        file_lines = text.split("\n")
        n_lines = len(file_lines)
        if not (1 <= start <= end <= n_lines):
            return _not_verified("lines_out_of_bounds")
        if (end - start) > _MAX_RANGE_LINES:
            return _not_verified("line_range_too_wide")
        region = "\n".join(file_lines[start - 1:end])
        if not _references_todo(region, todo_tokens):
            # in-bounds but the cited code says nothing about this todo →
            # not evidence the feature already exists (the bypass class).
            return _not_verified("lines_unrelated_to_todo")
        return {"verified": True,
                "evidence": {"path": rel, "lines": [start, end],
                             "citation": citation},
                "reason": "verified_lines"}
    symbol = spec
    if not _SYMBOL_RE.match(symbol) or len(symbol) < _MIN_SYMBOL_LEN:
        return _not_verified("symbol_too_short")
    if not re.search(r"\b" + re.escape(symbol) + r"\b", text):
        return _not_verified("symbol_not_found")
    if not _references_todo(symbol, todo_tokens):
        # the symbol exists but names nothing from the todo → a real-but-
        # unrelated identifier (loginUser cited for a certificate todo).
        return _not_verified("symbol_unrelated_to_todo")
    return {"verified": True,
            "evidence": {"path": rel, "symbol": symbol, "citation": citation},
            "reason": "verified_symbol"}


def verify_no_change(final_text, workspace_dir, inspect_calls,
                     todo_text="", touched_paths=(), tracked_paths=()) -> dict:
    """Deterministically verify a NO_CHANGES_NEEDED claim against the live
    workspace clone. Returns {"verified": bool, "evidence": dict, "reason": str}.

    The PIPELINE stamps the result — the model can only supply a citation, which
    this function checks on disk, ties to `todo_text`, and requires to be
    PRE-EXISTING code: not in `touched_paths` (edited this run) and, when
    `tracked_paths` (the HEAD tree) is supplied, present in it (so a planted
    file — even a gitignored one — can't be cited). Never raises."""
    try:
        # bool is an int subclass; anything non-numeric counts as zero reads.
        n_inspect = inspect_calls if isinstance(inspect_calls, (int, float)) else 0
        if n_inspect < 1:
            return _not_verified("no_inspection")
        text = final_text if isinstance(final_text, str) else ""
        if _MARKER not in text:
            return _not_verified("no_marker")
        ws = workspace_dir if isinstance(workspace_dir, str) else ""
        if not ws or not os.path.isdir(ws):
            return _not_verified("workspace_missing")
        todo_tokens = _significant_tokens(todo_text if isinstance(todo_text, str) else "")
        if not todo_tokens:
            # no subject to tie evidence to → cannot ground → NOT verified
            # (default-safe: keeps today's guard behaviour for this row).
            return _not_verified("no_todo_context")
        cites = _citations(text)
        if not cites:
            return _not_verified("no_citation")
        touched = frozenset(_norm_rel(p) for p in (touched_paths or ()) if p)
        tracked = frozenset(_norm_rel(p) for p in (tracked_paths or ()) if p)
        last = _not_verified("no_citation")
        for citation in cites[:5]:  # bounded — a citation spam can't scan disk
            last = _check_one(ws, citation, todo_tokens, touched, tracked)
            if last.get("verified") is True:
                return last
        return last
    except Exception as exc:  # noqa: BLE001 — verifier must never raise
        _log().debug("no_change_evidence.verifier_error",
                     error=type(exc).__name__)
        return _not_verified(f"verifier_error:{type(exc).__name__}")


__all__ = ["verify_no_change"]
