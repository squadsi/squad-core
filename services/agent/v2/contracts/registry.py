"""Language → adapter lookup for contract verification.

The verifier orchestrator (Phase 5/6) calls `adapter_for_language()`
to pick the right extractor for each project. Adapters share a
uniform interface — see typescript.py for the canonical shape:

    detect_framework(project_files) → str
    verify_producer(contract, diff_files) → list[Verdict]
    verify_consumer(contract, diff_files) → list[Verdict]
    extract_producer_facts(diff_files) → list[ExtractedHttpFact]
    extract_consumer_facts(diff_files) → list[ExtractedHttpFact]

Adding a new language is one line in `_ADAPTERS` + a new module that
implements the contract above. Phase 8 adds Python, Go, etc.
"""

from __future__ import annotations

from observability.logging import get_logger

from . import csharp, go, java, php, python, ruby, typescript

_log = get_logger("squadcode.contract_registry")

# Map language strings the way `projects.settings.languages` stores
# them. Lowercase keys; aliases as separate entries.
_ADAPTERS = {
    "typescript": typescript,
    "ts": typescript,
    "tsx": typescript,
    "javascript": typescript,
    "js": typescript,
    "jsx": typescript,
    "angular": typescript,
    "react": typescript,
    "nextjs": typescript,
    "node": typescript,
    "nestjs": typescript,
    "express": typescript,

    "csharp": csharp,
    "c#": csharp,
    "cs": csharp,
    "dotnet": csharp,
    ".net": csharp,
    "aspnet": csharp,
    "asp.net": csharp,

    "python": python,
    "py": python,
    "fastapi": python,
    "django": python,
    "flask": python,
    "starlette": python,

    "go": go,
    "golang": go,
    "gin": go,
    "echo": go,
    "chi": go,
    "fiber": go,

    "java": java,
    "kotlin": java,
    "kt": java,
    "kts": java,
    "spring": java,
    "spring-boot": java,
    "springboot": java,
    "quarkus": java,
    "micronaut": java,
    "ktor": java,
    "jaxrs": java,

    "ruby": ruby,
    "rb": ruby,
    "rails": ruby,
    "sinatra": ruby,

    "php": php,
    "laravel": php,
    "symfony": php,
    "slim": php,
}


def adapter_for_language(language: str):
    """Return the adapter module for `language`, or None if no
    adapter is registered. Case-insensitive."""
    if not language:
        return None
    return _ADAPTERS.get(language.strip().lower())


# File extension → adapter. The GROUND TRUTH for a diff's language is the
# changed files themselves — not `projects.settings.languages`, which is
# empty on every real project row (2026-07-22 incident: adapter_for_project
# returned None for every project → the entire AST contract-verification
# stack silently no-op'd `checked=[]`, so route drift shipped unchecked).
_EXT_ADAPTERS = {
    "cs": csharp,
    "ts": typescript, "tsx": typescript, "js": typescript, "jsx": typescript,
    "mjs": typescript, "cjs": typescript,
    "py": python,
    "go": go,
    "java": java, "kt": java, "kts": java,
    "rb": ruby,
    "php": php,
}


def adapter_for_files(filenames) -> object | None:
    """Resolve the adapter from the diff's actual file extensions — the
    reliable path when project language metadata is absent. Picks the adapter
    for the most common recognized extension (ties broken deterministically by
    extension name). Returns None only when no file maps to a known adapter.
    Never raises.

    NOTE: single-adapter — a multi-language diff loses the minority languages.
    `adapters_for_files` (below) groups by language; new fact-extraction paths
    should prefer it so a `foo.cs` + `bar.ts` diff verifies BOTH sides
    (risk #1, 2026-07-22)."""
    try:
        counts: dict[str, int] = {}
        for name in (filenames or []):
            ext = str(name).rsplit(".", 1)[-1].lower() if "." in str(name) else ""
            if ext in _EXT_ADAPTERS:
                counts[ext] = counts.get(ext, 0) + 1
        if not counts:
            return None
        best_ext = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        return _EXT_ADAPTERS[best_ext]
    except Exception as e:
        _log.debug("adapter_for_files_failed", error=str(e))
        return None


def adapters_for_files(filenames) -> "list[tuple[object, list[str]]]":
    """Group files by language and return [(adapter, files_for_that_adapter)]
    for EVERY recognized language in the diff — so a multi-language diff
    (backend.cs + generated-client.ts + infra.py) has each side extracted by
    its own adapter, never dropped (risk #1). Deterministic order (by adapter
    module name). Files with unknown extensions are ignored. Never raises."""
    try:
        by_adapter: dict[object, list[str]] = {}
        for name in (filenames or []):
            n = str(name)
            ext = n.rsplit(".", 1)[-1].lower() if "." in n else ""
            adapter = _EXT_ADAPTERS.get(ext)
            if adapter is not None:
                by_adapter.setdefault(adapter, []).append(n)
        return sorted(by_adapter.items(), key=lambda kv: getattr(kv[0], "__name__", ""))
    except Exception as e:
        _log.debug("adapters_for_files_failed", error=str(e))
        return []


def adapter_for_project(project: dict):
    """Pick the adapter for a project record. Reads
    `project.settings.languages[0]` (the primary language). Falls
    back to None when languages is empty or unrecognized — callers
    must SKIP verification cleanly in that case (shadow-mode style
    rather than fail-closed)."""
    if not isinstance(project, dict):
        return None
    settings = project.get("settings") or {}
    if not isinstance(settings, dict):
        return None
    langs = settings.get("languages") or []
    if not isinstance(langs, list) or not langs:
        # Some projects record languages at the top level instead
        langs = project.get("languages") or []
    for lang in langs:
        if isinstance(lang, str):
            adapter = adapter_for_language(lang)
            if adapter is not None:
                return adapter
        elif isinstance(lang, dict):
            # Atlas-shape: {extension: ".ts", count: 42}
            ext = (lang.get("extension") or "").lstrip(".")
            adapter = adapter_for_language(ext)
            if adapter is not None:
                return adapter
    return None


def producer_facts_for_diff(diff: dict, project: dict | None = None) -> list:
    """Producer facts for a diff, FILES FIRST: every language present in the
    diff is extracted by its own adapter (a `.cs` + `.ts` todo keeps both
    sides); the project's declared language is only the fallback when no file
    maps to an adapter. Pre-2026-09-06 callers took the project's language
    first, so a backend row tagged `javascript` ran the TS adapter over C#
    and saw NO routes — enforcement silently off. Never raises."""
    facts: list = []
    try:
        groups = adapters_for_files((diff or {}).keys())
        if groups:
            for adapter, files in groups:
                sub = {f: diff[f] for f in files if f in diff}
                try:
                    facts.extend(adapter.extract_producer_facts(sub) or [])
                except Exception as e:  # noqa: BLE001
                    _log.debug("producer_facts_adapter_failed",
                               adapter=getattr(adapter, "__name__", "?"), error=str(e))
            return facts
        adapter = adapter_for_project(project or {})
        if adapter is not None:
            return list(adapter.extract_producer_facts(diff or {}) or [])
    except Exception as e:  # noqa: BLE001
        _log.debug("producer_facts_for_diff_failed", error=str(e))
    return facts


def _consumer_kwargs(adapter, spec_id: str, project: dict | None) -> dict:
    """`{"workspace_roots": [...]}` when this adapter can use them and a durable
    checkout exists for (spec, project), else `{}`.

    Without it `base_url.bases_from_workspace` had NO caller, so a consumer
    whose `environment.ts` is not in this todo's diff had an unknown API base
    and the doubled `${apiUrl}/api/x` shipped a GREEN 404 (2026-09-06 round-2
    critic, S-1 case h). Never raises."""
    try:
        import inspect  # noqa: PLC0415
        if "workspace_roots" not in inspect.signature(
                adapter.extract_consumer_facts).parameters:
            return {}
        pid = str((project or {}).get("id") or "")
        if not (spec_id and pid):
            return {}
        from v2.contracts.base_url import roots_for  # noqa: PLC0415
        roots = roots_for(str(spec_id), pid)
        return {"workspace_roots": roots} if roots else {}
    except Exception as e:  # noqa: BLE001
        _log.debug("consumer_workspace_roots_skipped", error=str(e)[:120])
        return {}


def consumer_facts_for_diff(diff: dict, project: dict | None = None,
                            spec_id: str = "") -> list:
    """Consumer facts for a diff, FILES FIRST (see `producer_facts_for_diff`).

    With `spec_id`, an adapter that supports it also reads the project's
    durable checkout for the API base declarations the diff does not carry."""
    facts: list = []
    try:
        groups = adapters_for_files((diff or {}).keys())
        if groups:
            for adapter, files in groups:
                sub = {f: diff[f] for f in files if f in diff}
                try:
                    facts.extend(adapter.extract_consumer_facts(
                        sub, **_consumer_kwargs(adapter, spec_id, project)) or [])
                except Exception as e:  # noqa: BLE001
                    _log.debug("consumer_facts_adapter_failed",
                               adapter=getattr(adapter, "__name__", "?"), error=str(e))
            return facts
        adapter = adapter_for_project(project or {})
        if adapter is not None:
            return list(adapter.extract_consumer_facts(
                diff or {}, **_consumer_kwargs(adapter, spec_id, project)) or [])
    except Exception as e:  # noqa: BLE001
        _log.debug("consumer_facts_for_diff_failed", error=str(e))
    return facts


def supported_languages() -> list[str]:
    """List of language strings the registry knows about. Used by
    the operator UI to show 'shadow mode' badges for projects that
    can't be enforced strictly yet."""
    return sorted(set(_ADAPTERS.keys()))


__all__ = [
    "adapter_for_files",
    "adapter_for_language",
    "adapter_for_project",
    "adapters_for_files",
    "supported_languages",
]
