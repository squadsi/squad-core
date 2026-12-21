"""
integrations/preview_defaults.py — tech-stack → Coolify build-pack mapping.

Given the `tech_stack` list that enrich_repo detects (["Angular", "TypeScript"],
["ASP.NET Core", "C#"], etc.) + the set of key files that live in the repo
(package.json, Dockerfile, .csproj, ...), produce sensible defaults for a
preview_config row: build_pack, ports_exposes, internal_port, healthcheck_path.

These defaults are only used at auto-provision time. Ops can override any of
them later in the admin panel. Philosophy: prefer Dockerfile when one exists
(exact prod parity), fall back to Nixpacks for well-known frameworks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class PreviewDefaults:
    build_pack: str = "nixpacks"
    ports_exposes: str | None = None
    internal_port: int | None = None
    healthcheck_path: str = "/"
    service_name: str | None = None
    notes: str = ""

    def as_row(self) -> dict:
        return {
            "build_pack": self.build_pack,
            "ports_exposes": self.ports_exposes,
            "internal_port": self.internal_port,
            "healthcheck_path": self.healthcheck_path,
            "service_name": self.service_name,
            "notes": self.notes,
        }


_PORT_BY_FRAMEWORK: list[tuple[re.Pattern, int, str]] = [
    (re.compile(r"angular|ng\b", re.I), 4200, "/"),
    (re.compile(r"next\.?js", re.I), 3000, "/"),
    (re.compile(r"nuxt", re.I), 3000, "/"),
    (re.compile(r"remix", re.I), 3000, "/"),
    (re.compile(r"vite|svelte|vue", re.I), 5173, "/"),
    (re.compile(r"react\b", re.I), 3000, "/"),
    (re.compile(r"asp\.?net|dotnet|\.net\b", re.I), 8080, "/health"),
    (re.compile(r"django", re.I), 8000, "/"),
    (re.compile(r"flask|fastapi", re.I), 8000, "/healthz"),
    (re.compile(r"spring", re.I), 8080, "/actuator/health"),
    (re.compile(r"rails|sinatra", re.I), 3000, "/"),
    (re.compile(r"express|koa|hapi|fastify", re.I), 3000, "/"),
    (re.compile(r"gin|fiber|echo\b", re.I), 8080, "/"),
    (re.compile(r"actix|rocket|axum", re.I), 8080, "/"),
]


def detect(
    *,
    tech_stack: list[str] | None,
    repo_language: str | None = None,
    key_files: dict | None = None,
) -> PreviewDefaults:
    """Return preview defaults for a repo.

    - If a `Dockerfile` is present in the repo → `dockerfile` build pack.
    - Elif a `docker-compose.yml` is present → `dockercompose` build pack.
    - Else → `nixpacks`, with per-framework port + healthcheck guess.
    """
    tech_stack = [str(t) for t in (tech_stack or []) if t]
    tech_str = " ".join(tech_stack).lower()
    lang = (repo_language or "").strip()
    key_files = key_files or {}

    # Normalise key_files to a set of lowercased basenames for lookup.
    present_files = set()
    for path in key_files.keys():
        name = path.split("/")[-1].lower()
        present_files.add(name)

    # Dockerfile beats everything — exact prod parity.
    if "dockerfile" in present_files or any("dockerfile" in f for f in present_files):
        port, hc = _guess_port_from_tech(tech_stack, lang, default_port=8080)
        return PreviewDefaults(
            build_pack="dockerfile",
            ports_exposes=str(port),
            internal_port=port,
            healthcheck_path=hc,
            notes="auto: Dockerfile detected in repo",
        )

    if "docker-compose.yml" in present_files or "docker-compose.yaml" in present_files:
        port, hc = _guess_port_from_tech(tech_stack, lang, default_port=3000)
        return PreviewDefaults(
            build_pack="dockercompose",
            ports_exposes=str(port),
            internal_port=port,
            healthcheck_path=hc,
            notes="auto: docker-compose.yml detected in repo",
        )

    # Nixpacks — detect framework and guess port.
    port, hc = _guess_port_from_tech(tech_stack, lang, default_port=3000)
    return PreviewDefaults(
        build_pack="nixpacks",
        ports_exposes=str(port),
        internal_port=port,
        healthcheck_path=hc,
        notes=f"auto: nixpacks for {lang or 'detected framework'}",
    )


def _guess_port_from_tech(
    tech_stack: list[str],
    language: str,
    *,
    default_port: int,
) -> tuple[int, str]:
    """Return (internal_port, healthcheck_path) based on tech_stack hints.

    Matches tech_stack first (more specific), falls back to language, then
    default_port.
    """
    haystack = " ".join(tech_stack + [language]).lower()
    for rx, port, hc in _PORT_BY_FRAMEWORK:
        if rx.search(haystack):
            return port, hc
    # Lowest-signal fallback — bucket by language family.
    lang = (language or "").lower()
    if "c#" in lang or "f#" in lang:
        return 8080, "/"
    if "python" in lang:
        return 8000, "/"
    if "go" == lang or lang == "go":
        return 8080, "/"
    if "java" in lang or "kotlin" in lang:
        return 8080, "/"
    if "rust" in lang:
        return 8080, "/"
    return default_port, "/"
