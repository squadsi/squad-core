"""dotnet_target — point .NET verification at the project that actually changed.

2026-09-11 (spec_d489ce): the behavioral verification (redgreen / reproduce+
verify) ran ``dotnet test MAS.Data/MAS.Data.sln`` while the changed file — a new
controller — lived in a DIFFERENT project, ``MAS.APII`` ("not in that solution").
The test therefore couldn't reference the new code → ``generation_failed`` →
``inconclusive`` → the spec shipped as ``completed_unverified``. Root: the
framework detector (``agent/ci/ratchet.py``, out of SISA scope) picks
``csproj_files[0]`` — the FIRST ``.sln``/``.csproj`` it lists — with no regard for
which project contains the changed files.

This is the IN-SCOPE fix (mirrors the redgreen_framework shim pattern): a pure-ish
post-processor applied inside the ``_detect`` wrappers. Given the repo + the
todo's changed files, it retargets the dotnet ``build``/``test`` command at the
``.sln`` (preferred, so cross-project deps resolve) or ``.csproj`` that actually
contains the changed code. It only ever IMPROVES targeting — when it can't find a
better target it returns the commands unchanged (old behaviour), so it can never
break a case that worked. Never raises.
"""
from __future__ import annotations

import os

_SKIP_DIRS = {".git", "bin", "obj", "node_modules", ".vs", "packages", "dist"}


def _log():
    # Lazy so the module stays import-light (offline unit tests load it by path
    # and must not drag in the logging stack unless a swallow actually fires).
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.dotnet_target")


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/").strip().lstrip("./")


def _walk(repo_path: str):
    """Yield (relpath, kind) for every .sln/.csproj under repo_path (bounded)."""
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            if f.endswith(".csproj") or f.endswith(".sln"):
                rel = _norm(os.path.relpath(os.path.join(root, f), repo_path))
                yield rel, ("sln" if f.endswith(".sln") else "csproj")


def _changed_project(csprojs: list[str], files_changed: list[str]) -> str | None:
    """The .csproj whose directory is an ancestor of the MOST changed files
    (ties → the most specific / deepest dir). None when nothing matches. Pure."""
    changed = [_norm(f) for f in (files_changed or []) if isinstance(f, str) and f.strip()]
    if not changed or not csprojs:
        return None
    best, best_score = None, (0, -1)
    for cs in csprojs:
        cs_dir = cs.rsplit("/", 1)[0] if "/" in cs else ""
        prefix = (cs_dir + "/") if cs_dir else ""
        hits = sum(1 for f in changed if (f.startswith(prefix) if prefix else True))
        if hits == 0:
            continue
        score = (hits, len(cs_dir))  # more files, then deeper (more specific) dir
        if score > best_score:
            best, best_score = cs, score
    return best


def _sln_for(slns: list[str], csproj: str, repo_path: str) -> str | None:
    """A .sln that REFERENCES the changed .csproj (so the whole solution — incl.
    its test project — builds). Prefers the .sln nearest the csproj. None if no
    solution references it. Best-effort file reads; never raises."""
    if not slns or not csproj:
        return None
    cs_base = csproj.rsplit("/", 1)[-1]
    matches: list[str] = []
    for sln in slns:
        try:
            with open(os.path.join(repo_path, sln), encoding="utf-8", errors="ignore") as fh:
                text = fh.read().replace("\\", "/")
        except OSError as e:
            _log().debug("sln read skipped %s: %s", sln, e)
            continue
        if csproj in text or cs_base in text:
            matches.append(sln)
    if not matches:
        return None
    # prefer the solution whose directory is the longest shared prefix with the csproj
    matches.sort(key=lambda s: len(os.path.commonprefix([s, csproj])), reverse=True)
    return matches[0]


def select_target(repo_path: str, files_changed) -> str | None:
    """The best dotnet build/test target (repo-relative) for the changed files:
    the .sln containing the changed .csproj, else the .csproj itself, else None
    (caller keeps the detector's original target). Never raises."""
    try:
        slns, csprojs = [], []
        for rel, kind in _walk(repo_path):
            (slns if kind == "sln" else csprojs).append(rel)
        cs = _changed_project(csprojs, list(files_changed or []))
        if not cs:
            return None
        return _sln_for(slns, cs, repo_path) or cs
    except Exception as e:  # noqa: BLE001
        _log().debug("select_target skipped: %s", e)
        return None


def retarget_dotnet(cmds: dict, repo_path: str, files_changed) -> dict:
    """If ``cmds`` is a dotnet build/test command that does NOT target the project
    containing ``files_changed``, rewrite build_cmd/test_cmd to target the right
    ``.sln``/``.csproj``. Returns ``cmds`` unchanged when not dotnet, no changed
    files, or no better target is found. Never raises.

    Adds ``cmds['retargeted'] = <target>`` when it rewrites (observability)."""
    try:
        if not isinstance(cmds, dict) or (cmds.get("framework") or "") != "dotnet":
            return cmds
        target = select_target(repo_path, files_changed)
        if not target:
            return cmds
        # already pointed at the right place → leave byte-for-byte
        if target in (cmds.get("test_cmd") or "") and target in (cmds.get("build_cmd") or ""):
            return cmds
        out = dict(cmds)
        out["build_cmd"] = f"dotnet build {target} -v q"
        out["test_cmd"] = f"dotnet test {target} -v q"
        out["retargeted"] = target
        return out
    except Exception as e:  # noqa: BLE001
        _log().debug("retarget_dotnet skipped: %s", e)
        return cmds


__all__ = ["select_target", "retarget_dotnet"]
