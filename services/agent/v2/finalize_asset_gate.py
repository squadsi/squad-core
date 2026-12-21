"""Finalize compile-gate — Increment 1: referenced-asset existence (static).

2026-08-04 incident (spec_e40d0ac4 → newpanel #29, partial_success): the
generated Angular component `ticketingsystem.component.ts` declared
`templateUrl: './ticketingsystem.component.html'` and
`styleUrl: './ticketingsystem.component.scss'` but NEITHER file was written —
`ng build` failed NG2008 and the whole app bundle broke, yet the spec finalized
and opened a PR. Nothing gated non-compiling output.

A plain `tsc --noEmit` does NOT catch this (templateUrl/styleUrl are resolved by
the Angular compiler, not TypeScript), so this cheap STATIC check is a genuine
complement to a future full typecheck/build gate: for every component that
references a local template/style asset, that asset MUST exist. Pure, fast, no
build, no deps — it would have caught this bug at finalize.

Shadow-first:
in shadow it LOGS would-block components so we can size the catch rate + FP
before turning it into an internal re-do at finalize. Never raises.

Design: workspace/COMPILE_GATE_DESIGN_2026-08-04.md
"""
from __future__ import annotations

import posixpath
import re

from observability.logging import get_logger

_log = get_logger("squadcode.compile_gate")

# `templateUrl: './x.component.html'` and `styleUrl: '...'` / `styleUrls: ['...']`
_TEMPLATE_URL_RE = re.compile(r"""templateUrl\s*:\s*['"]([^'"]+)['"]""")
_STYLE_URL_RE = re.compile(r"""styleUrls?\s*:\s*(\[[^\]]*\]|['"][^'"]+['"])""")
_STR_RE = re.compile(r"""['"]([^'"]+)['"]""")


def _referenced_assets(ts_content: str) -> list[str]:
    """Relative asset paths a component's decorator points at (template + styles)."""
    refs: list[str] = []
    for m in _TEMPLATE_URL_RE.finditer(ts_content):
        refs.append(m.group(1))
    for m in _STYLE_URL_RE.finditer(ts_content):
        refs.extend(_STR_RE.findall(m.group(1)))
    # Only LOCAL relative refs (skip bare module specifiers / absolutes).
    return [r for r in refs if r.startswith(".") or r.startswith("/")]


def find_missing_asset_refs(ts_path: str, ts_content: str, exists) -> list[str]:
    """Return the referenced template/style assets that DON'T exist, resolved
    relative to the .ts file's directory. `exists(path) -> bool` is the caller's
    resolver (checkout disk or the finalized file set). Pure; never raises."""
    try:
        base = posixpath.dirname(ts_path)
        missing = []
        for ref in _referenced_assets(ts_content):
            resolved = posixpath.normpath(
                ref if ref.startswith("/") else posixpath.join(base, ref))
            if not exists(resolved):
                missing.append(resolved)
        return missing
    except Exception as e:
        _log.debug("asset ref scan failed for %s: %s", ts_path, e)
        return []


def scan(ts_files, exists) -> list[dict]:
    """`ts_files` = iterable of (path, content). Returns one violation dict per
    component missing a referenced asset: {file, missing:[...]}. Pure."""
    out = []
    for path, content in ts_files:
        if not path or not content or not path.endswith(".ts"):
            continue
        miss = find_missing_asset_refs(path, content, exists)
        if miss:
            out.append({"file": path, "missing": miss})
    return out


def measure(ts_files, exists, *, tenant_id: str = "", spec_id: str = "") -> dict | None:
    """SHADOW: log components whose referenced template/style assets are missing
    (the NG2008 class). Returns {violations:[...], state} or None when off /
    clean. Never raises. (enforce-mode blocking is wired at the finalize call
    site, not here.)"""
    from observability.logging import get_logger
    log = get_logger("squadcode.compile_gate")
    try:
        violations = scan(ts_files, exists)
        if not violations:
            return None
        log.warning(
            "compile_gate %s (referenced-asset): %s component(s) reference "
            "missing template/style assets — would NOT compile | spec=%s | %s",
            "enforce", len(violations), (spec_id or "")[:16],
            "; ".join(f"{v['file']}→{v['missing']}" for v in violations[:5]),
        )
        return {"violations": violations, "state": "enforce"}
    except Exception as e:
        log.debug("compile_gate measure failed: %s", e)
        return None
