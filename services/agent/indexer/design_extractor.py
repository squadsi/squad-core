"""Deterministic design-system extractor → DESIGN.md (auto-generated at index).

Grounded BY CONSTRUCTION: pulls the REAL tokens from a project's own style
sources (tailwind config, CSS custom properties, SCSS variables, package.json)
— no LLM, no invention, so it can't hallucinate a design system. The output is
injected into the per-todo vibe context (best_practices.loaders) so generated UI
matches THIS project's look — not a generic default or a foreign library brand.

Returns "" for non-frontend projects (no styles / no frontend framework) so the
indexer simply skips writing DESIGN.md for them.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

from security.secret_redactor import redacted_output

_SKIP_DIRS = {
    "node_modules", "dist", "build", ".git", ".venv", "__pycache__",
    ".next", "coverage", "vendor", "out", ".angular", ".cache",
}
_STYLE_EXT = {".css", ".scss", ".sass", ".less"}
_STYLE_NAME_HINTS = ("tailwind.config", "theme", "tokens", "variables", "_variables",
                     "globals", "styles", "colors", "palette", "design")

_CSS_VAR_RE = re.compile(r"--([a-zA-Z][\w-]*)\s*:\s*([^;{}]+);")
_SCSS_VAR_RE = re.compile(r"\$([a-zA-Z][\w-]*)\s*:\s*([^;{}!\n]+)")
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_FONT_RE = re.compile(r"font-family\s*:\s*([^;{}]+);", re.I)

_MAX_FILES = 60
_MAX_BYTES = 60_000
_COLORY = ("color", "bg", "background", "primary", "secondary", "accent",
           "brand", "surface", "border", "text", "fg", "muted", "ring")


def _candidate_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fn in filenames:
            low = fn.lower()
            ext = os.path.splitext(low)[1]
            if ext in _STYLE_EXT or any(h in low for h in _STYLE_NAME_HINTS) \
                    or low == "package.json":
                out.append(Path(dirpath) / fn)
        if len(out) > 400:
            break
    # styles + configs first, bounded
    out.sort(key=lambda p: (p.name != "package.json", len(str(p))))
    return out[:_MAX_FILES]


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:_MAX_BYTES]
    except Exception:
        return ""


def _detect_stack(pkg_text: str) -> tuple[str, list[str]]:
    framework, libs = "", []
    try:
        deps = {}
        pkg = json.loads(pkg_text or "{}")
        deps.update(pkg.get("dependencies") or {})
        deps.update(pkg.get("devDependencies") or {})
    except Exception:
        deps = {}
    names = " ".join(deps.keys()).lower()
    for key, label in (("@angular/core", "Angular"), ("next", "Next.js"),
                       ("react", "React"), ("vue", "Vue"), ("svelte", "Svelte")):
        if key in deps:
            framework = label
            break
    for key, label in (("tailwindcss", "TailwindCSS"), ("@angular/material", "Angular Material"),
                       ("bootstrap", "Bootstrap"), ("@mui/material", "MUI"),
                       ("@radix-ui", "Radix/shadcn"), ("styled-components", "styled-components"),
                       ("@chakra-ui", "Chakra"), ("antd", "Ant Design"), ("primeng", "PrimeNG")):
        if key in names:
            libs.append(label)
    return framework, libs


@redacted_output
def build_design_md(proj_dir, project_name: str = "") -> str:
    """Extract the project's design tokens into a grounded DESIGN.md. Empty
    string when the project has no frontend styling to ground against."""
    root = Path(proj_dir)
    if not root.exists():
        return ""
    css_vars: dict[str, str] = {}
    scss_vars: dict[str, str] = {}
    fonts: list[str] = []
    colors: Counter = Counter()
    sources: list[str] = []
    framework, libs = "", []

    for p in _candidate_files(root):
        text = _read(p)
        if not text:
            continue
        rel = str(p.relative_to(root)) if root in p.parents or p.parent == root else p.name
        if p.name == "package.json":
            fw, lb = _detect_stack(text)
            framework = framework or fw
            for x in lb:
                if x not in libs:
                    libs.append(x)
            continue
        touched = False
        for name, val in _CSS_VAR_RE.findall(text)[:200]:
            v = val.strip()
            if name not in css_vars:
                css_vars[name] = v
                touched = True
        for name, val in _SCSS_VAR_RE.findall(text)[:200]:
            v = val.strip()
            if name not in scss_vars:
                scss_vars[name] = v
                touched = True
        for fam in _FONT_RE.findall(text)[:20]:
            f = " ".join(fam.split())[:80]
            if f and f not in fonts:
                fonts.append(f)
                touched = True
        for hexc in _HEX_RE.findall(text):
            colors[hexc.lower()] += 1
            touched = True
        if touched:
            sources.append(rel)

    if not (framework or libs or css_vars or scss_vars or colors):
        return ""  # not a frontend project — skip DESIGN.md

    def _is_color_token(name: str, val: str) -> bool:
        return any(k in name.lower() for k in _COLORY) or bool(_HEX_RE.search(val)) \
            or val.strip().startswith(("rgb", "hsl"))

    all_vars = {**scss_vars, **css_vars}
    color_tokens = {k: v for k, v in all_vars.items() if _is_color_token(k, v)}
    other_tokens = {k: v for k, v in all_vars.items() if k not in color_tokens}

    L = [
        f"# DESIGN.md — {project_name or 'project'} design system",
        "",
        "> Auto-generated at index from THIS project's own style sources "
        "(grounded, not invented). When building or changing UI, MATCH this "
        "system — its tokens, fonts, and component conventions. Do NOT import a "
        "different library's colors or brand; borrow only PATTERNS, re-skinned "
        "with the tokens below.",
        "",
    ]
    if framework or libs:
        L += ["## Framework & UI",
              f"- Framework: {framework or 'unknown'}",
              f"- UI libraries: {', '.join(libs) if libs else '—'}", ""]
    if color_tokens:
        L.append("## Color tokens")
        for k, v in list(color_tokens.items())[:40]:
            L.append(f"- `{k}`: {v[:60]}")
        L.append("")
    if colors:
        L.append("## Most-used colors")
        for hexc, n in colors.most_common(12):
            L.append(f"- `{hexc}` ({n}×)")
        L.append("")
    if fonts:
        L += ["## Typography"] + [f"- {f}" for f in fonts[:8]] + [""]
    if other_tokens:
        L.append("## Other tokens (spacing / radius / sizing)")
        for k, v in list(other_tokens.items())[:30]:
            L.append(f"- `{k}`: {v[:60]}")
        L.append("")
    if sources:
        uniq = list(dict.fromkeys(sources))[:15]
        L += ["## Sources", "_Tokens above were extracted from:_",
              "".join(f"\n- `{s}`" for s in uniq), ""]
    return "\n".join(L).strip() + "\n"
