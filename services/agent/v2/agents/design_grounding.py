"""
v2/agents/design_grounding.py — Phase 5.1.

When a spec implies a UI rebuild (scope_hint=sprint with frontend edit
projects + a brand-source reference project), spec_generator delegates
to `extract_design_grounding()` to pull the canonical design tokens
ONCE, structured, and stash them on the spec. Every analyzer for that
spec receives the grounding directly — no per-milestone re-extraction,
guaranteed consistency.

This module is best-effort: if GitHub is unreachable, the brand-source
project lacks token files, or parsing fails, return None. Spec
generation continues without grounding (callers must treat it as an
optional enrichment, not a precondition).

Returned shape (when extraction succeeds):

    {
      "brand_source_pid": "P-WEBSITE",
      "brand_source_name": "Example Website",
      "brand_source_repo": "acme-org/example-website",
      "tokens": {
        "colors": {"primary-color": "#FF5655", "ui-1": "#17161B", ...},
        "fonts": ["Inter", "Almarai"],
      },
      "tailwind": {
        "config_path": "tailwind.config.js",
        "prefix": "tw-",
        "exists": true,
      },
      "tokens_file_paths": ["src/styles/_tokens.scss"],
      "i18n_prefix": "STUDY",          # if discoverable, else ""
      "evidence": [
        {"file": "src/styles/_tokens.scss", "size": 1234},
        ...
      ],
    }
"""
from __future__ import annotations

import re
from typing import Any, Optional

# Reuse existing extraction helpers
from v2.gates import (
    extract_hex_from_token_files,
    extract_token_names_from_styles,
)

_BRAND_SOURCE_NAME_PATTERNS = [
    # Highest priority: explicit design-system / ui-kit project
    re.compile(r"\b(design[-_ ]?system|ui[-_ ]?kit|ui[-_ ]?library|tokens?|theme|brand[-_ ]?kit)\b", re.IGNORECASE),
    # Marketing / public site (canonical brand identity per
    # `feedback_brand_source_priority.md`)
    re.compile(r"\b(website|marketing[-_ ]?site|landing|home|public|www[-_ ]?\w+|root[-_ ]?site)\b", re.IGNORECASE),
]

# Anti-patterns: NEVER use admin panels as brand source.
_BRAND_SOURCE_BLOCKLIST = re.compile(
    r"\b(admin|panel|dashboard|backoffice|control[-_ ]?panel|cms[-_ ]?admin)\b",
    re.IGNORECASE,
)

# Token files to try in priority order.
_CANDIDATE_TOKEN_PATHS = [
    # Most common Angular conventions
    "src/styles/_tokens.scss",
    "src/styles/tokens.scss",
    "src/styles/_variables.scss",
    "src/styles/variables.scss",
    "src/_tokens.scss",
    "src/_variables.scss",
    "src/styles.scss",
    "src/styles/main.scss",
    "src/styles/index.scss",
    "src/styles/_colors.scss",
    "src/styles/colors.scss",
    "src/styles/_palette.scss",
    "src/styles/palette.scss",
    "src/styles/_brand.scss",
    "src/styles/brand.scss",
    "src/app/styles/_tokens.scss",
    "src/app/styles/_variables.scss",
    "src/app/shared/styles/_tokens.scss",
    "src/app/shared/styles/_variables.scss",
    "src/app/shared/scss/_variables.scss",
    "src/assets/scss/_variables.scss",
    "src/assets/scss/_colors.scss",
    "src/assets/scss/styles.scss",
    "src/_theme.scss",
    "src/theme.scss",
    "src/index.css",
    "src/styles.css",
    # Next.js / generic React conventions
    "styles/globals.css",
    "styles/tokens.css",
    "styles/_variables.scss",
    "app/globals.css",
    "app/styles/globals.css",
    # Vite / modern frontends
    "src/main.scss",
    "src/main.css",
    # Tailwind
    "tailwind.config.js",
    "tailwind.config.ts",
    "tailwind.config.cjs",
    "tailwind.config.mjs",
    # Brand kit / design system shapes
    "tokens.json",
    "design-tokens.json",
    "src/tokens.json",
    "design/tokens.json",
]

_TAILWIND_CONFIG_PATHS = (
    "tailwind.config.js", "tailwind.config.ts",
    "tailwind.config.mjs", "tailwind.config.cjs",
)

# Capture `prefix: 'tw-'` (or `'tailwind-'`, etc.) from tailwind.config.
_TAILWIND_PREFIX_RE = re.compile(
    r"""prefix\s*:\s*['"`]([a-zA-Z][\w-]*)['"`]""",
    re.MULTILINE,
)

# Capture font-family declarations from CSS/SCSS (top-level — no nested
# selectors).
_FONT_FAMILY_RE = re.compile(
    r"""font[-_]?family\s*:\s*['"]?([A-Za-z][A-Za-z0-9 _-]+)['"]?""",
    re.IGNORECASE,
)


def _looks_like_frontend(project: dict) -> bool:
    """True if project's languages distribution indicates frontend.
    Falls back to project-name heuristics if `languages` is empty."""
    if not isinstance(project, dict):
        return False
    langs = project.get("languages") or []
    frontend_exts = {".tsx", ".ts", ".jsx", ".js", ".html", ".scss",
                     ".css", ".vue", ".svelte"}
    for entry in langs:
        if not isinstance(entry, dict):
            continue
        ext = (entry.get("ext") or "").lower()
        if ext in frontend_exts:
            return True
    name = (project.get("name") or "").lower()
    return any(k in name for k in (
        "portal", "studyportal", "panel", "dashboard", "frontend",
        "ui", "client", "app", "web", "site",
    ))


def _pick_brand_source(
    parsed_spec: dict,
    projects: list[dict],
) -> Optional[dict]:
    """Pick the brand-source project from the spec's reference projects.

    Priority order (highest first):
      1. Project name matches design-system / ui-kit / tokens / theme.
      2. Project name matches website / marketing / landing.
      3. ANY reference project that's NOT an admin panel and looks
         frontend.

    Returns the project dict or None if no candidate found.
    """
    proj_by_id = {p.get("id"): p for p in (projects or []) if isinstance(p, dict)}
    spec_projects = parsed_spec.get("projects") or {}
    candidates: list[dict] = []
    for pid, entry in spec_projects.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("role") != "reference":
            continue
        proj = proj_by_id.get(pid)
        if not proj:
            continue
        name = proj.get("name") or ""
        if _BRAND_SOURCE_BLOCKLIST.search(name):
            continue
        if not _looks_like_frontend(proj):
            continue
        candidates.append(proj)
    if not candidates:
        return None
    # Try priority patterns in order.
    for pat in _BRAND_SOURCE_NAME_PATTERNS:
        for c in candidates:
            if pat.search(c.get("name") or ""):
                return c
    # Fall back to first frontend reference project.
    return candidates[0]


def _is_ui_rebuild_spec(parsed_spec: dict) -> bool:
    """True if the spec implies a UI rebuild that warrants grounding."""
    if not isinstance(parsed_spec, dict):
        return False
    scope = (parsed_spec.get("scope_hint") or "").lower()
    if scope not in ("targeted", "sprint"):
        return False
    intent = (parsed_spec.get("intent") or "").lower()
    rebuild_markers = (
        "rebuild", "redesign", "replace", "swap", "tokens",
        "design system", "modernize", "refresh", "restyle",
        # Arabic
        "إعادة بناء", "إعادة تصميم", "استبدال", "تصميم", "علامة تجارية",
    )
    if not any(m in intent or m in (parsed_spec.get("intent") or "")
               for m in rebuild_markers):
        # Also check todos
        for t in (parsed_spec.get("todos") or []):
            if not isinstance(t, dict):
                continue
            text = (t.get("description") or "").lower() + " " + (t.get("title") or "").lower()
            if any(m in text or m in (t.get("description") or "")
                   for m in rebuild_markers):
                return True
        return False
    return True


async def _fetch_repo_tree(repo_slug: str, gh_token: str) -> set[str]:
    """List all files in the repo's HEAD tree. Returns lowercased
    paths. Empty set on failure."""
    if not repo_slug or not gh_token:
        return set()
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                f"https://api.github.com/repos/{repo_slug}/git/trees/HEAD?recursive=1",
                headers={
                    "Authorization": f"Bearer {gh_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if r.status_code != 200:
                return set()
            data = r.json()
            return {
                (n.get("path") or "").lower()
                for n in (data.get("tree") or [])
                if n.get("type") == "blob"
            }
    except Exception:
        return set()


async def _fetch_file(repo_slug: str, gh_token: str, path: str) -> str:
    """Read one file's contents from the repo's HEAD. Empty string on
    failure."""
    if not repo_slug or not gh_token or not path:
        return ""
    import httpx  # noqa: PLC0415
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                f"https://api.github.com/repos/{repo_slug}/contents/{path}",
                headers={
                    "Authorization": f"Bearer {gh_token}",
                    "Accept": "application/vnd.github.raw",
                },
            )
            if r.status_code != 200:
                return ""
            return r.text or ""
    except Exception:
        return ""


def _parse_color_tokens_from_scss(content: str) -> dict[str, str]:
    """Pull color tokens from SCSS/CSS/JS content. Returns
    `{name: hex_lowercased}`.

    Recognises four shapes (in priority order):
      1. CSS custom properties:    `--name: #hex;`
      2. SCSS variables:           `$name: #hex;`
      3. JS/TS object keys:        `name: '#hex'` or `name: "#hex"`
         (used by tailwind.config.js theme.colors and similar)
      4. Bare hex literals:        any `#hex` anywhere
         (used as the universe of hex literals appearing in source —
         feeds the `color_hex_list` for the gate's allow-set)

    Customer-visible failure 2026-05-08: brand source had its tokens
    declared as SCSS `$primary: #FF5655` instead of CSS custom
    properties — the original CSS-only regex returned no tokens, the
    planner had nothing to cite, and invented hex values. This
    expanded shape catches all common brand-source authoring styles.
    """
    out: dict[str, str] = {}
    if not content:
        return out
    # Shape 1: CSS custom properties (`:root { --name: #hex; }`)
    css_re = re.compile(
        r"--([a-zA-Z][\w-]*)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;",
    )
    for m in css_re.finditer(content):
        out[m.group(1)] = m.group(2).lower()
    # Shape 2: SCSS variables (`$name: #hex;`)
    scss_re = re.compile(
        r"\$([a-zA-Z][\w-]*)\s*:\s*(#[0-9a-fA-F]{3,8})\s*[;!]",
    )
    for m in scss_re.finditer(content):
        out.setdefault(m.group(1), m.group(2).lower())
    # Shape 3: JS/TS object key with hex value (tailwind.config.js
    # theme.colors, theme.extend.colors, etc.)
    js_re = re.compile(
        r"""['"]?([a-zA-Z][\w-]*)['"]?\s*:\s*['"]?(#[0-9a-fA-F]{3,8})['"]?""",
    )
    for m in js_re.finditer(content):
        out.setdefault(m.group(1), m.group(2).lower())
    return out


_BARE_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")


def _scan_bare_hex_literals(content: str) -> list[str]:
    """Return EVERY hex literal in `content`, lowercased + deduped.

    Used as a fallback when the structured parsers (CSS custom
    properties, SCSS vars, JS object keys) return nothing — a brand
    source might use hex literals inline in component files
    (`color: #FF5655`) without naming them as tokens. We still want
    those values in the allow-set so the planner can cite them.
    """
    if not content:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _BARE_HEX_RE.finditer(content):
        h = m.group(0).lower()
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _parse_fonts_from_scss(content: str) -> list[str]:
    """Pull font family names from CSS content. Dedup, preserve order."""
    if not content:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _FONT_FAMILY_RE.finditer(content):
        name = m.group(1).strip()
        # Normalize: drop quotes, drop trailing fallback (`,sans-serif`)
        name = name.split(",")[0].strip().strip('"').strip("'")
        if name and name.lower() not in seen and len(name) <= 60:
            seen.add(name.lower())
            out.append(name)
    return out[:8]  # cap


def _parse_tailwind_prefix(content: str) -> str:
    """Pull the `prefix:` value from tailwind.config content."""
    if not content:
        return ""
    m = _TAILWIND_PREFIX_RE.search(content)
    return m.group(1) if m else ""


async def extract_design_grounding(
    parsed_spec: dict,
    projects: list[dict],
) -> Optional[dict]:
    """Best-effort: build a `design_grounding` dict from the spec's
    brand-source reference project. Returns None if no extraction was
    possible (no brand source, no GH access, no token files, etc.).

    This function is async because it makes GitHub calls. Caller is
    spec_generator after `_validate_spec_json` succeeds.
    """
    if not _is_ui_rebuild_spec(parsed_spec):
        return None

    brand = _pick_brand_source(parsed_spec, projects)
    if not brand:
        return None

    pid = brand.get("id") or ""
    name = brand.get("name") or ""

    # Resolve repo slug (avoid spec_pipeline import cycle by inlining)
    repo_slug = (
        (brand.get("github_repo_full") or "").strip()
        or (brand.get("repo_full") or "").strip()
    )
    if not repo_slug:
        url = (brand.get("github_url") or brand.get("repo_url") or "").strip()
        if url:
            m = re.search(r"github\.com[:/]([^/\s]+/[^/\s.]+)", url)
            if m:
                repo_slug = m.group(1)
    if not repo_slug:
        return None

    # Resolve GitHub token
    try:
        from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
        gh_token = get_github_token_for_repo(repo_slug) or ""
    except Exception:
        gh_token = ""
    if not gh_token:
        return None

    tree = await _fetch_repo_tree(repo_slug, gh_token)
    if not tree:
        return None

    # Pick first 6 candidate paths that exist in the tree
    matched_paths: list[str] = []
    for p in _CANDIDATE_TOKEN_PATHS:
        if p.lower() in tree:
            matched_paths.append(p)
        if len(matched_paths) >= 6:
            break

    # Fallback: if no canonical token files exist, scan up to 8
    # `.scss` / `.css` / `.tailwind.*` files from the tree for hex
    # literals. Catches brand sources that don't tokenize colors but
    # use hex inline (e.g. component-scoped styles in a marketing
    # site without a design-system file).
    if not matched_paths:
        candidates_in_tree = [
            p for p in tree
            if (p.endswith(".scss") or p.endswith(".css"))
            and "/node_modules/" not in p
            and "/dist/" not in p
            and "/build/" not in p
        ][:8]
        if candidates_in_tree:
            print(
                f"[grounding] no canonical token files in {repo_slug}; "
                f"falling back to scan of {len(candidates_in_tree)} "
                f".scss/.css file(s) for hex literals",
                flush=True,
            )
            matched_paths = candidates_in_tree

    if not matched_paths:
        return None

    # Fetch each in parallel-ish (sequential is fine, files are small)
    contents: dict[str, str] = {}
    for path in matched_paths:
        body = await _fetch_file(repo_slug, gh_token, path)
        if body:
            contents[path] = body

    if not contents:
        return None

    # Parse tokens
    all_colors: dict[str, str] = {}
    all_hex: list[str] = []
    all_fonts: list[str] = []
    tokens_file_paths: list[str] = []
    tw_prefix = ""
    tw_config_path = ""
    evidence = []
    for path, body in contents.items():
        evidence.append({"file": path, "size": len(body)})
        if path in _TAILWIND_CONFIG_PATHS:
            tw_config_path = path
            tw_prefix = _parse_tailwind_prefix(body) or tw_prefix
            # tailwind.config.js often has theme.colors with hex —
            # also run the structured parser on it so we pick up
            # `primary: '#FF5655'`-style entries.
            all_colors.update(_parse_color_tokens_from_scss(body))
            continue
        # SCSS/CSS — extract tokens (CSS custom properties + SCSS vars
        # + JS object keys, all handled by the expanded parser).
        all_colors.update(_parse_color_tokens_from_scss(body))
        all_fonts.extend(
            f for f in _parse_fonts_from_scss(body) if f not in all_fonts
        )
        tokens_file_paths.append(path)

    # Dedup hex via existing helper for sanity
    all_hex = extract_hex_from_token_files(*contents.values())
    all_token_names = extract_token_names_from_styles(*contents.values())

    # Bare-hex fallback: if structured parsers found nothing but the
    # files DO contain hex literals (e.g. inline `color: #FF5655` in
    # a component), still surface those values so the planner has
    # something to cite. Catches brand sources that don't tokenize
    # their colors (Studyportal customer task: brand source had no
    # tokens file at all).
    if not all_hex:
        bare_pool: list[str] = []
        for body in contents.values():
            for h in _scan_bare_hex_literals(body):
                if h not in bare_pool:
                    bare_pool.append(h)
        if bare_pool:
            all_hex = bare_pool[:50]
            print(
                f"[grounding] bare-hex fallback for {repo_slug}: "
                f"{len(all_hex)} literal(s) — no structured tokens found",
                flush=True,
            )

    if not all_colors and not tw_config_path and not all_hex:
        # Nothing useful extracted
        return None

    return {
        "brand_source_pid": pid,
        "brand_source_name": name,
        "brand_source_repo": repo_slug,
        "tokens": {
            "colors": all_colors,
            "color_hex_list": all_hex,
            "names": all_token_names,
            "fonts": all_fonts,
        },
        "tailwind": {
            "config_path": tw_config_path,
            "prefix": tw_prefix,
            "exists": bool(tw_config_path),
        },
        "tokens_file_paths": tokens_file_paths,
        "evidence": evidence,
    }


__all__ = [
    "extract_design_grounding",
    "_is_ui_rebuild_spec",
    "_pick_brand_source",
    "_parse_color_tokens_from_scss",
    "_parse_fonts_from_scss",
    "_parse_tailwind_prefix",
]
