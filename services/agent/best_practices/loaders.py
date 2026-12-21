"""
best_practices/loaders.py — framework best-practices + project vibe-context
loaders.

Neutral (deps: os / datetime / workspace.store — none from Core) so the API
edge can load best-practices/vibe content without importing Core. Moved here
from v2.orchestration.spec_pipeline (which now re-exports them for its own
analyzer/planner call sites).
"""

import os
import time
from typing import Optional

# Curated best-practices markdown lives in this package directory.
_BEST_PRACTICES_DIR = os.path.dirname(os.path.abspath(__file__))

# ── P4 (R8 cost fix): per-project vibe memo ──────────────────────────────────
# The per-project vibe is STABLE across a spec's todos, yet every todo re-loads
# it (run_per_todo_* rebuilds _build_analyzer_context per todo; each
# run_claude_code re-loads under P1). A short-TTL, key-CORRECT memo collapses the
# ~7× redundant reload on a multi-repo/multi-todo spec. Key = (tenant_id, pid,
# cap) so it can NEVER serve another project/tenant/cap; the TTL bounds staleness
# (vibe changes only on a background re-index). /
# `vibe_spec_cache`, default ON since 2026-11-09 (row = rollback); key also carries the indexed commit(s).
_VIBE_MEMO: dict = {}
_VIBE_MEMO_TTL_S = 300.0
_VIBE_MEMO_MAX = 256


def vibe_sha_shadow(tenant_id: str, project_id: str, atlas_sha_stale: bool) -> None:
    """graft-adoption Phase 0 (SHADOW, no behavior change): measure whether the
    vibe file's wall-clock age-stamp (the only staleness signal vibe has today —
    `_load_project_vibe_context` age-note) AGREES with the atlas's SHA-precise
    staleness for this project. High disagreement ⇒ binding vibe freshness to
    `last_indexed_sha` (the flagship graft steal) is worth building; low ⇒ cut it.
    Flag `vibe_sha_staleness` / vibe-sha-staleness, default OFF. Never raises."""
    return


def _vibe_memo_on(tenant_id: str = "") -> bool:
    """(on|off) global override; else per-tenant flag
    `vibe_spec_cache`, default ON (2026-11-09). Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("vibe_spec_cache", tenant_id=(tenant_id or None),
                     default=True)  # 2026-11-09: default ON, row = rollback
    except Exception as _memo_flag_err:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("loaders").debug(
            "vibe_memo_flag_read_failed", error=str(_memo_flag_err)[:100])
        return False


def _detect_framework_for_best_practices(project: dict) -> str:
    """Map a project dict to a best-practices markdown filename (sans
    extension). Returns "" when no curated practices exist for the
    project's stack — in which case only the project's own CLAUDE.md
    is loaded.

    Looks at (in order): `tech_stack`, `languages`, `framework`,
    `name`. First match wins. The check is substring-based and
    case-insensitive — the indexer's tech_stack values aren't
    perfectly normalized, so this needs to be tolerant.
    """
    if not isinstance(project, dict):
        return ""
    haystack_parts: list[str] = []
    for k in ("tech_stack", "languages", "framework", "name"):
        v = project.get(k)
        if isinstance(v, str):
            haystack_parts.append(v)
        elif isinstance(v, list):
            haystack_parts.extend(str(x) for x in v if x)
    # Also pull from data JSONB which is where indexer enrichments land.
    data = project.get("data")
    if isinstance(data, dict):
        for k in ("tech_stack", "framework", "languages"):
            v = data.get(k)
            if isinstance(v, str):
                haystack_parts.append(v)
            elif isinstance(v, list):
                haystack_parts.extend(str(x) for x in v if x)
    haystack = " ".join(haystack_parts).lower()

    # Order matters — more specific first. A Next.js project will
    # contain "react" too; we want next.js practices in that case.
    # Each pattern is a tuple of (substrings, return_key) — first
    # tuple where ANY of its substrings match wins.
    patterns: list[tuple[tuple[str, ...], str]] = [
        (("next.js", "nextjs", "next/"), "nextjs"),
        (("angular",),                   "angular"),
        (("fastapi",),                   "python-fastapi"),
        (("asp.net", "dotnet", ".net ", " .net", "c#"), "dotnet"),
        (("react",),                     "react"),
    ]
    for needles, key in patterns:
        if any(n in haystack for n in needles):
            return key
    return ""


def _load_framework_best_practices(framework_key: str) -> str:
    """Read the curated best-practices markdown for a framework. Files
    live in `services/agent/best_practices/<framework>.md`. Empty
    string when no matching file exists.
    """
    if not framework_key:
        return ""
    path = os.path.join(_BEST_PRACTICES_DIR, f"{framework_key}.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, FileNotFoundError):
        return ""


def _load_project_vibe_context(
    project: dict,
    tenant_id: str,
    *,
    max_chars_per_file: int = 20000,
    design: Optional[bool] = None,
    consumer: str = "",
    spec_message: Optional[str] = None,
) -> str:
    """Stitch the analyzer's framework-and-project context block.

    Three layers, loaded in this order so project-specific overrides
    win over generic best practices:

      1. `services/agent/best_practices/<framework>.md` — curated
         do/don't rules per framework (Angular, .NET, React, …).
         Repo-versioned, edited via PR, framework-detected from the
         project's tech_stack / languages / name.
      2. The project's `CLAUDE.md` — auto-generated by the indexer
         and editable per-project from the admin panel.
      3. The project's `AGENTS.md` — agent-specific instructions
         maintained alongside CLAUDE.md.

    Returns empty string when (a) `tenant_id` is missing, or (b) no
    project ID, OR (c) zero curated practices AND zero vibe content
    found. The graceful empty return matters — analyzer/planner call
    sites pass legacy/test sessions without tenant_id and they must
    still work.

    Each file capped at `max_chars_per_file` (default 20K) to keep
    the prompt budget bounded.
    """
    if not tenant_id:
        return ""
    pid = (project or {}).get("id") or ""
    if not pid:
        return ""
    pname = project.get("name") or pid

    # P4 memo: same (tenant, project, cap) within the TTL → reuse (see top).
    if spec_message is not None and design is None:  # spec-gen: DESIGN.md only when the spec touches this repo
        from indexer.design_md import want_for_spec  # noqa: PLC0415
        design = want_for_spec(spec_message, project)
    _memo_on = _vibe_memo_on(tenant_id)
    _memo_key: tuple = (tenant_id, pid, int(max_chars_per_file), design is not False)
    if _memo_on:
        # 2026-11-09 (memo default ON): key on the indexed commit(s) too, so an
        # atlas re-index mid-spec can never serve a block whose freshness label
        # was computed against the OLD commit (one indexed query; {} on failure).
        try:
            from indexer import vibe_stamp as _vst_k  # noqa: PLC0415
            _memo_key += (tuple(sorted((_vst_k.current_shas(pid) or {}).items())),)
        except Exception as _vk_err:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("loaders").debug("vibe_memo_sha_key_failed", error=str(_vk_err)[:100])
    if _memo_on:
        _hit = _VIBE_MEMO.get(_memo_key)
        if _hit is not None and (time.monotonic() - _hit[0]) < _VIBE_MEMO_TTL_S:
            if "— DESIGN.md (" in _hit[1] or "— DESIGN.md\n" in _hit[1]:
                from observability import brain_metrics as _bm0  # noqa: PLC0415
                _bm0.hit("design", "inject", tenant_id=tenant_id, stage=consumer, detail={"memo": True})
            return _hit[1]

    sections: list[str] = []

    # Layer 1: framework best practices (repo-versioned, curated).
    framework = _detect_framework_for_best_practices(project)
    if framework:
        bp = _load_framework_best_practices(framework)
        if bp:
            if len(bp) > max_chars_per_file:
                bp = bp[:max_chars_per_file] + "\n\n[...truncated]"
            sections.append(
                f"### Framework best practices — {framework}\n"
                f"_Curated Squad rules for {framework} projects. "
                f"The project's CLAUDE.md below may override any of these._\n\n"
                + bp
            )

    # Layer 2 + 3: project's own CLAUDE.md and AGENTS.md.
    try:
        from workspace.store import read_file as _store_read  # noqa: PLC0415
        from workspace.store import read_file_meta as _store_meta  # noqa: PLC0415
    except Exception:
        _store_read = None
        _store_meta = None
    if _store_read is not None:
        from datetime import datetime, timezone  # noqa: PLC0415

        from indexer import vibe_stamp as _vst  # noqa: PLC0415 — commit-precise freshness
        _shas_now = _vst.current_shas(pid)
        # DESIGN.md: only for the project of the step being built and only when it is a
        # front end (the file exists only for front repos); capped; design-md gates it.
        from indexer import design_md as _dmd  # noqa: PLC0415
        _dblk = _dmd.section(tenant_id, project, want=design, shas_now=_shas_now, store_read=_store_read,
                             consumer=consumer)
        if _dblk:
            sections.insert(0, _dblk)
        for fname in ("CLAUDE.md", "AGENTS.md", "SKILLS.md"):
            try:
                content = (_store_read(tenant_id, "project", pid, fname) or "").strip()
            except Exception:
                content = ""
            if not content:
                continue
            if len(content) > max_chars_per_file:
                content = content[:max_chars_per_file] + "\n\n[...truncated]"
            # Age stamp — lets the LLM weight vibe vs Atlas correctly.
            # Vibe files are static (generated at onboarding); Atlas
            # refreshes daily. When the gap is large the LLM should
            # prefer Atlas-grounded facts over vibe assertions.
            age_note = ""
            _fr, _fr_note = _vst.freshness(content, _shas_now)
            if _fr != "unknown":
                age_note = f" ({_fr_note}{' — fresh' if _fr == 'fresh' else ' — prefer Atlas facts'})"
            elif _store_meta is not None:
                try:
                    mt = _store_meta(tenant_id, "project", pid, fname)
                    if mt:
                        days = (datetime.now(timezone.utc) - mt).days
                        if days > 30:
                            age_note = f" (updated {days}d ago — likely STALE vs Atlas)"
                        elif days > 7:
                            age_note = f" (updated {days}d ago)"
                        else:
                            age_note = f" (updated {days}d ago — fresh)"
                except Exception:
                    pass
            sections.append(f"### {pname} — {fname}{age_note}\n{content}")

    from observability import brain_metrics as _bm  # noqa: PLC0415
    _bm.hit("vibe", "inject" if sections else "miss", tenant_id=tenant_id, ok=bool(sections))
    if not sections:
        result = ""
    else:
        result = (
            "## Project vibe context (framework rules + CLAUDE.md / AGENTS.md)\n"
            "Read this BEFORE proposing file paths or framework choices. "
            "Layer 1 below is the curated rule set for this project's "
            "framework; layer 2 is the project's own CLAUDE.md which can "
            "override any framework rule. Do NOT invent paths; match the "
            "project's existing patterns.\n\n"
            + "\n\n".join(sections)
        )
    # P4 memo store (both empty + non-empty results; key is tenant/pid/cap).
    if _memo_on:
        if len(_VIBE_MEMO) >= _VIBE_MEMO_MAX:
            _VIBE_MEMO.clear()
        _VIBE_MEMO[_memo_key] = (time.monotonic(), result)
    return result
