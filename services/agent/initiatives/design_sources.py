"""initiatives/design_sources.py — which files ARE the parent product's design system.

Owner audit 2026-10-29 (Acme Funnels forensics §2.6–§2.7, §4): b27dc183 injected
a DESIGN SYSTEM block into every Funnels Front step, but its "Source" list was the
first three alphabetical atlas hits per repo — Main App theme.service.ts + the
accordion component, V1's public website themes (wwwroot/theme1-3.html), and Funnels
Front ITSELF. It never named tokens.css, admin-colors.generated.css (the file whose
absence in funnelsfront#7 left every dashboard button transparent), tailwind.config.js
or the DS docs (MD_files/agents/tokens.md, ds-components.md).

resolve(repo, files, contents) — PURE, from the code index of ONE parent repo:

  stylesheets   what the app REALLY loads: angular.json build "styles" (or the global
                CSS imports of a Vite/React entry), the design-system ones first
  tokens        token files (design-system/ | tokens*.css|scss)
  generated     generated colour / theme files (*.generated.css, *colors*.css in the
                design-system dir) — and which root attribute they need
                (:root[data-platform="dashboard"])
  tailwind      tailwind.config.* (+ its prefix)
  components    the shared UI dir with the most components (src/app/shared/ui) and
                its selectors — from the DS sheet (ds-components.md) when there is one
  docs          the DS docs agents follow (MD_files/agents/*.md, docs/design-system*)
  shell         the app shell / layout (header, sidebar, layout components of the
                app frame — never page-editor sidebars or feature panels)
  font / dir    index.html: the font family, <html lang dir>
  skipped       what looked like design but is not (theme services, accordions,
                website theme pages) — said on the card, never used

A repo counts as a design-system source only with tokens / generated colours / a DS
stylesheet or ≥ 5 shared components. The owner can correct the list on the plan card
(✏️ «مصادر التصميم: + path, - path»), stored in charter_json.design_sources.
"""
from __future__ import annotations

import json
import os
import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

STATE_KEY = "design_sources"
_DS_DIR = re.compile(r"(^|/)(design-system|design_system|designsystem|ds|design-tokens|tokens|"
                     r"foundations?)(/|$)", re.I)
_TOKEN_FILE = re.compile(r"(^|/)[^/]*tokens?[^/]*\.(css|scss)$", re.I)
_GENERATED = re.compile(r"\.generated\.(css|scss)$|(^|/)[^/]*colou?rs?[^/]*\.(css|scss)$", re.I)
_TAILWIND = re.compile(r"(^|/)tailwind\.config\.(js|ts|cjs|mjs)$", re.I)
_DOC = re.compile(r"((^|/)md_files/agents/[^/]+\.md$|(^|/)docs?/[^/]*design[-_ ]?system[^/]*\.md$|"
                  r"(^|/)design-system/[^/]*\.md$|(^|/)[^/]*(ds-components|design-tokens|"
                  r"tokens)\.md$)", re.I)
_SHARED_UI = re.compile(r"^(.*?(?:^|/)(?:shared|common|core|lib)/(?:ui|components|design-system))"
                        r"/", re.I)
_COMPONENT = re.compile(r"\.component\.ts$|(^|/)[A-Z][A-Za-z0-9]+\.(tsx|jsx|vue)$")
_SHELL = re.compile(r"(^|/)(app-)?(layout|layouts|main-layout|admin-layout|dashboard-layout|"
                    r"app-shell|shell|header|nav-header|navbar|topbar|sidebar|side-nav|sidenav|"
                    r"app-sidebar)[^/]*\.component\.(ts|html)$", re.I)
_NOT_SHELL = re.compile(r"(page-edit|linktree|study|course|sidebar-templates|carousel|loading|builder|/panels?/|"
                        r"ticket|learn|student|preview|editor|blocks?-|/site/|/dialogs?/|search)",
                        re.I)
_SKIP = re.compile(r"(theme\.service|accordion|(^|/)wwwroot/theme\d*\.html|/themes?/[^/]+\.html$)",
                   re.I)
_VENDOR = re.compile(r"(node_modules|bootstrap|font-?awesome|line-awesome|flaticon|animate\.|"
                     r"simple-line-icons|tippy|material|primeng|vendor)", re.I)
MIN_COMPONENTS = 5


# ── PURE ─────────────────────────────────────────────────────────────────

def angular_styles(angular_json: str) -> list:
    """The build "styles" of the first application project (strings or {input})."""
    if not angular_json:
        return []
    try:
        ng = json.loads(angular_json)
        for proj in (ng.get("projects") or {}).values():
            opts = ((proj.get("architect") or proj.get("targets") or {}).get("build") or {}).get(
                "options") or {}
            out = []
            for s in opts.get("styles") or []:
                p = s.get("input") if isinstance(s, dict) else s
                if isinstance(p, str):
                    out.append(p.lstrip("./"))
            if out:
                return out
    except (ValueError, AttributeError, TypeError) as e:
        log.debug("design_sources_angular_json_unparsed", error=type(e).__name__)
    m = re.search(r'"styles"\s*:\s*\[(.*?)\]', angular_json, re.S)
    return [x.lstrip("./") for x in re.findall(r'"([^"]+\.(?:css|scss|sass|less))"', m.group(1))] \
        if m else []


def entry_imports(contents: dict) -> list:
    """Global stylesheets a React / Vite app imports in its entry (main.tsx …)."""
    out = []
    for p, txt in (contents or {}).items():
        if re.search(r"(^|/)src/(main|index)\.(t|j)sx?$", p):
            out += [m.lstrip("./") for m in re.findall(r"import\s+['\"]([^'\"]+\.(?:css|scss))['\"]",
                                                       txt or "")]
    return out


def selectors_from_sheet(md: str) -> list:
    """Selectors listed in a DS components sheet (a table row per selector)."""
    sel = re.findall(r"\x60((?:app|ds)-[a-z0-9-]+)", md or "")
    if re.search(r"\[dsButton\]", md or ""):
        sel.append("dsButton")
    return list(dict.fromkeys(sel))


def selector_of(path: str) -> str:
    base = os.path.basename(path)
    m = re.match(r"(.+)\.component\.ts$", base)
    return f"app-{m.group(1)}" if m else re.sub(r"\.(tsx|jsx|vue)$", "", base)


def html_facts(index_html: str) -> dict:
    h = index_html or ""
    tag = re.search(r"<html([^>]*)>", h, re.I)
    attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag.group(1))) if tag else {}
    fam = re.search(r"fonts\.googleapis\.com/css2?\?family=([A-Za-z+]+)", h)
    return {"lang": attrs.get("lang") or "", "dir": attrs.get("dir") or "",
            "root_attrs": {k: v for k, v in attrs.items() if k.startswith("data-")},
            "font": fam.group(1).replace("+", " ") if fam else ""}


def resolve(repo: str, files: Iterable[str], contents: Optional[dict] = None) -> dict:
    """The design system of ONE repo from its index (paths + a few contents). PURE."""
    files = sorted({f for f in files or [] if f})
    contents = contents or {}
    styles = angular_styles(contents.get("angular.json") or next(
        (v for k, v in contents.items() if k.endswith("/angular.json")), "")) or \
        entry_imports(contents)
    ds_styles = [s for s in styles if not _VENDOR.search(s)]
    tokens = list(dict.fromkeys(
        [s for s in ds_styles if _TOKEN_FILE.search(s) or (_DS_DIR.search(s) and
                                                            not _GENERATED.search(s))] +
        [f for f in files if (_TOKEN_FILE.search(f) or (_DS_DIR.search(f) and
                                                        f.endswith((".css", ".scss"))))
         and not _GENERATED.search(f) and not _SKIP.search(f) and "/views/" not in f]))[:8]
    generated = list(dict.fromkeys(
        [s for s in ds_styles if _GENERATED.search(s)] +
        [f for f in files if _GENERATED.search(f) and (_DS_DIR.search(f) or ".generated." in f)
         and "/views/" not in f]))[:6]
    root_attr = ""
    for g in generated:
        m = re.search(r":root\[([\w-]+)=\"?([\w-]+)\"?\]", contents.get(g) or "")
        if m:
            root_attr = f'{m.group(1)}="{m.group(2)}"'
            break
    tailwind = [f for f in files if _TAILWIND.search(f)][:2]
    tw_prefix = ""
    for t in tailwind:
        m = re.search(r"prefix\s*:\s*['\"]([\w-]+)['\"]", contents.get(t) or "")
        if m:
            tw_prefix = m.group(1)
    groups: dict = {}
    for f in files:
        m = _SHARED_UI.match(f)
        if m and _COMPONENT.search(f) and not re.search(r"\.(spec|test|stories)\.", f):
            groups.setdefault(m.group(1), []).append(f)
    comp_dir = max(groups, key=lambda k: len(groups[k]), default="")
    comp_files = groups.get(comp_dir, [])
    docs = [f for f in files if _DOC.search(f)]
    docs.sort(key=lambda f: (not re.search(r"md_files/agents/(tokens|ds-components)", f, re.I),
                             not re.search(r"md_files/agents/", f, re.I), f))
    sheet = next((contents.get(d) for d in docs if re.search(r"ds-components", d, re.I)
                  and contents.get(d)), "")
    selectors = selectors_from_sheet(sheet) or [selector_of(f) for f in comp_files]
    shell = [f for f in files if _SHELL.search(f) and not _NOT_SHELL.search(f)
             and f.endswith(".ts")]
    shell.sort(key=lambda f: (not re.search(r"/(global|layout|layouts|shell)/", f), len(f)))
    hf = html_facts(contents.get("src/index.html") or contents.get("index.html") or "")
    skipped = [f for f in files if _SKIP.search(f)][:6]
    has = bool(tokens or generated or len(comp_files) >= MIN_COMPONENTS)
    return {"repo": repo, "has_design_system": has, "stylesheets": ds_styles[:12],
            "tokens": tokens, "generated": generated, "root_attr": root_attr,
            "tailwind": tailwind, "tailwind_prefix": tw_prefix, "components_dir": comp_dir,
            "components_count": len(comp_files), "selectors": selectors[:80],
            "docs": docs[:6], "shell": shell[:4],
            "shell_selectors": [selector_of(f) for f in shell[:4]], "font": hf["font"],
            "lang": hf["lang"], "dir": hf["dir"], "root_attrs": hf["root_attrs"],
            "skipped": skipped}


def apply_correction(src: dict, corr: dict) -> dict:
    """The owner's ✏️ correction ({add: [paths], remove: [paths]}) on a resolved
    source. PURE."""
    if not corr:
        return src
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in src.items()}
    rm = {p.strip().lstrip("./") for p in corr.get("remove") or []}
    for k in ("stylesheets", "tokens", "generated", "tailwind", "docs", "shell"):
        out[k] = [p for p in out.get(k) or [] if p not in rm]
    for p in corr.get("add") or []:
        p = p.strip().lstrip("./")
        k = ("generated" if _GENERATED.search(p) else "tailwind" if _TAILWIND.search(p) else
             "docs" if p.endswith(".md") else "shell" if _SHELL.search(p) else
             "tokens" if p.endswith((".css", ".scss")) else "")
        if k and p not in out[k]:
            out[k].append(p)
        elif not k:
            out["components_dir"] = p.rstrip("/")
    out["corrected"] = True
    return out


_CORR_RX = re.compile(r"(?:مصادر (?:ال)?تصميم|design[- ]sources?)\s*[:：]\s*(.+)", re.I | re.S)


def parse_correction(note: str) -> dict:
    """«مصادر التصميم: + src/x.css, - src/y.css» / «design sources: …». PURE."""
    m = _CORR_RX.search(note or "")
    if not m:
        return {}
    add, rm = [], []
    for part in re.split(r"[,،\n]+", m.group(1)):
        p = part.strip()
        if not p:
            continue
        if p.startswith(("-", "−", "شيل ", "remove ")):
            rm.append(re.sub(r"^(-|−|شيل |remove )\s*", "", p))
        else:
            add.append(re.sub(r"^(\+|ضيف |add )\s*", "", p))
    return {"add": add, "remove": rm}


def lines(src: dict, lang: str) -> list:
    """The resolved list, short (plan card / prompt). PURE."""
    ar = (lang or "en").startswith("ar")
    out = []
    tok = src.get("tokens") or []
    main = [t for t in tok if not os.path.basename(t).startswith("_")][:3]
    partials = len(tok) - len(main)
    loads = list(dict.fromkeys(main + (src.get("generated") or [])))
    if loads:
        out.append(("ملفات التوكنز والألوان: " if ar else "tokens + colours: ") + ", ".join(loads)
                   + ((f" (+{partials} ملف scss أساسي)" if ar else f" (+{partials} scss partials)")
                      if partials > 0 else ""))
    if src.get("root_attr"):
        out.append((f"بدها على الجذر {src['root_attr']}" if ar else
                    f"needs {src['root_attr']} on the root element"))
    if src.get("tailwind"):
        out.append("tailwind: " + ", ".join(src["tailwind"]) +
                   (f" (prefix {src['tailwind_prefix']})" if src.get("tailwind_prefix") else ""))
    if src.get("components_dir"):
        sel = ", ".join(x for x in src.get("selectors") or [] if x in _KEY_SELECTORS) or \
            ", ".join((src.get("selectors") or [])[:6])
        out.append((f"المكوّنات المشتركة: {src['components_dir']} ({src.get('components_count')}"
                    f" مكوّن: {sel} …)" if ar else
                    f"shared components: {src['components_dir']} ({src.get('components_count')}: "
                    f"{sel} …)"))
    if src.get("docs"):
        out.append(("دليل النظام: " if ar else "DS docs: ") + ", ".join(src["docs"][:3]))
    if src.get("shell"):
        out.append(("هيكل التطبيق (هيدر/سايدبار): " if ar else "app shell (header / sidebar): ")
                   + ", ".join(src["shell"][:3]))
    if src.get("font") or src.get("dir"):
        out.append((f"الخط {src.get('font') or '?'}، الاتجاه {src.get('dir') or '?'}" if ar else
                    f"font {src.get('font') or '?'}, direction {src.get('dir') or '?'}"))
    return out


_KEY_SELECTORS = ("dsButton", "app-form-field", "app-modal", "app-page-header", "app-table",
                  "app-toast-host", "ds-icon", "app-card", "app-empty-state")


def card_lines(srcs: list, lang: str) -> list:
    """🎨 on the plan card — the owner sees (and can correct) the real list. PURE."""
    ar = (lang or "en").startswith("ar")
    if not srcs:
        return []
    out = ["🎨 " + ("مصادر نظام التصميم (للقراءة فقط):" if ar else
                    "Design-system sources (read-only):")]
    for s in srcs:
        out.append(f" ▸ {s['repo']}:")
        out += [f"   • {ln}" for ln in lines(s, lang)]
        if s.get("skipped"):
            out.append("   " + ("(ما اعتمدنا: " if ar else "(not used: ")
                       + ", ".join(os.path.basename(x) for x in s["skipped"][:3]) + ")")
    out.append(" " + ("إذا في شي غلط: ✏️ عدّل واكتب «مصادر التصميم: + مسار، - مسار»" if ar else
                      "Something wrong? ✏️ Edit and write «design sources: + path, - path»"))
    return out


# ── DB (never raise) ─────────────────────────────────────────────────────

def _cursor(tenant_id: str):
    from atlas.db import tenant_cursor  # noqa: PLC0415
    return tenant_cursor(tenant_id)


def repo_index(tenant_id: str, project_id: str) -> tuple:
    """(files, contents) of one repo from the atlas + code index (read-only)."""
    files, contents = [], {}
    with _cursor(tenant_id) as cur:
        cur.execute("SET LOCAL statement_timeout = '6s'")
        cur.execute("SELECT DISTINCT file_path FROM project_atlas WHERE tenant_id = %s AND "
                    "project_id = %s AND kind = 'file' LIMIT 20000", (tenant_id, project_id))
        files = [r["file_path"] for r in cur.fetchall() or []]
        cur.execute(
            "SELECT file_path, LEFT(content, 30000) AS content FROM code_index WHERE "
            "project_id = %s AND (file_path ~* %s) LIMIT 300",
            (project_id, r"(^|/)(angular\.json|tailwind\.config\.(js|ts|cjs|mjs)|index\.html)$"
                         r"|(^|/)md_files/agents/|(^|/)design-system/[^/]+\.(css|scss|md)$"
                         r"|(^|/)src/(main|index)\.(t|j)sx?$"))
        contents = {r["file_path"]: r["content"] or "" for r in cur.fetchall() or []}
    files = sorted(set(files) | set(contents))
    return files, contents


def resolve_for(tenant_id: str, iid: str, req: list, *, ini: Optional[dict] = None) -> list:
    """Resolved design-system sources of the parent repos the decision names (else
    any linked repo that has one), never the project's own UI repo. Owner corrections
    applied. Never raises."""
    try:
        from initiatives import design_inherit as di  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        if ini is None:
            try:
                ini = store.get(tenant_id, iid) or {}
            except Exception as e:   # corrections are optional — the sources still resolve
                log.warning("design_sources_ini_read_failed", initiative_id=iid,
                            error=str(e)[:160])
                ini = {}
        linked = store.initiative_repos(tenant_id, iid, role=None)
        names = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        repos = [{"project_id": r["project_id"], "name": names.get(r["project_id"]) or
                  r.get("repo_name") or r["project_id"]} for r in linked]
        text = " ".join(f"{d.get('title')} {d.get('outcome') or ''}" for d in req)
        named = set(di.mentioned_repos([r["name"] for r in repos], text))
        cand = [r for r in repos if r["name"] in named] or repos
        corr = ((ini.get("charter_json") or {}).get(STATE_KEY) or {}) if isinstance(
            ini.get("charter_json"), dict) else {}
        out = []
        for r in cand[:6]:
            files, contents = repo_index(tenant_id, r["project_id"])
            src = resolve(r["name"], files, contents)
            src = apply_correction(src, corr.get(r["name"]) or corr.get("*") or {})
            src["project_id"] = r["project_id"]
            from initiatives import design_check  # noqa: PLC0415
            src["vars_needed"] = design_check.needed_vars(contents, src)
            if src["has_design_system"]:
                out.append(src)
        return out[:3]
    except Exception as e:
        log.warning("design_sources_resolve_failed", initiative_id=iid, error=str(e)[:300])
        return []


def save_correction(tenant_id: str, iid: str, corr: dict, repo: str = "*") -> None:
    from initiatives import store  # noqa: PLC0415
    ini = store.get(tenant_id, iid) or {}
    cur = dict(((ini.get("charter_json") or {}).get(STATE_KEY) or {}))
    prev = cur.get(repo) or {}
    cur[repo] = {"add": list(dict.fromkeys((prev.get("add") or []) + corr.get("add", []))),
                 "remove": list(dict.fromkeys((prev.get("remove") or []) +
                                              corr.get("remove", [])))}
    store.save_charter_key(tenant_id, iid, STATE_KEY, cur)
