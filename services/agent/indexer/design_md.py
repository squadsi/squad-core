"""indexer/design_md.py — DESIGN.md of a FRONT-END repo, built from its clone at
the indexed commit (2026-10-30, Phase 8B §5 follow-up).

Before: design_extractor.build_design_md(proj_dir) scanned the project-FILES dir
(~/.squadcode/projects/<pid> — CLAUDE.md / README.md live there, never the code),
so it always returned "" and no project ever had a DESIGN.md. Generated UI never
saw the product's tokens, the generated colour file and the root attribute it
needs, the shared UI library or the app shell (Funnels Front forensics 10-29:
every dashboard button transparent).

Now the WORKER builds it right after an index pass, on the clone it just indexed
(or the design sweep clones it), and stores it like the other vibe files
(workspace_files scope=project, stamped "built_from=repo@sha").

Resolution REUSES the Phase-4 resolver (initiatives/design_sources.resolve —
tokens, generated colour files + root attribute, tailwind + prefix, shared-UI dir
+ selectors, DS docs, app shell, font / dir); this module only feeds it the
clone's file list + contents and adds what a repo's own DESIGN.md needs on top:
the global stylesheet ORDER (angular.json / Vite entry / Next layout), token
values, fonts, RTL handling, i18n languages, the component list with selectors
and the "use these, never hand-roll" rules — every item with its file path.

Backend-only repos (no front framework) get NO DESIGN.md.

Prompt use (best_practices.loaders): only for the project of the step being
built, only when that repo is a front end; capped (SQ_DESIGN_MD_CAP, 4000 chars).
design-md on | shadow (build + store + count, never inject) | off.
Never raises.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from observability.logging import get_logger
from security.secret_redactor import redacted_output

_log = get_logger("squadcode.design_md")

FILE = "DESIGN.md"
BT = chr(96)
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_SKIP_DIRS = re.compile(r"(^|/)(node_modules|dist|build|out|coverage|vendor|bower_components|\.git|"
                        r"\.angular|\.next|\.nuxt|\.cache|www|platforms|plugins)/")
_FRONT_DEPS = (("@angular/core", "Angular"), ("next", "Next.js"), ("nuxt", "Nuxt"),
               ("react-native", "React Native"), ("expo", "React Native"), ("react", "React"),
               ("vue", "Vue"), ("svelte", "Svelte"), ("@ionic/core", "Ionic"))
_FRONT_CFG = re.compile(r"(^|/)(angular\.json|vite\.config\.(js|ts|mjs|cjs)|next\.config\.(js|ts|mjs)|"
                        r"nuxt\.config\.(js|ts)|svelte\.config\.js|vue\.config\.js)$")
_UI_LIBS = (("tailwindcss", "Tailwind CSS"), ("@angular/material", "Angular Material"),
            ("bootstrap", "Bootstrap"), ("ngx-bootstrap", "ngx-bootstrap"), ("@ng-bootstrap", "ng-bootstrap"),
            ("@mui/material", "MUI"), ("@radix-ui", "Radix/shadcn"), ("styled-components", "styled-components"),
            ("@chakra-ui", "Chakra"), ("antd", "Ant Design"), ("primeng", "PrimeNG"),
            ("ng-zorro-antd", "NG-ZORRO"), ("vuetify", "Vuetify"), ("@ionic/angular", "Ionic"))
_I18N_LIBS = (("@ngx-translate/core", "ngx-translate"), ("@jsverse/transloco", "Transloco"),
              ("@ngneat/transloco", "Transloco"), ("@angular/localize", "Angular i18n"),
              ("next-intl", "next-intl"), ("next-i18next", "next-i18next"), ("react-i18next", "react-i18next"),
              ("i18next", "i18next"), ("react-intl", "react-intl"), ("vue-i18n", "vue-i18n"))
_I18N_FILE = re.compile(r"(^|/)(i18n|locales?|lang|langs|translations?|messages)/"
                        r"(?P<l>[a-z]{2}(?:[-_][A-Za-z]{2})?)(\.json|\.ts|\.js|\.ya?ml|\.po|/)", re.I)
_CSS_VAR = re.compile(r"--([a-zA-Z][\w-]*)\s*:\s*([^;{}]+);")
_SCSS_VAR = re.compile(r"^\s*\$([a-zA-Z][\w-]*)\s*:\s*([^;{}!\n]+)", re.M)
_SELECTOR_BLOCK = re.compile(r"([^{}]+)\{([^{}]*)\}")
_FONT_FAMILY = re.compile(r"font-family\s*:\s*([^;{}]+);", re.I)
_GFONT = re.compile(r"fonts\.googleapis\.com/css2?\?family=([^\"'&)\s]+)")
_COMP_SELECTOR = re.compile(r"selector\s*:\s*['\"\x60]([^'\"\x60]+)['\"\x60]")
_READ_RX = re.compile(
    r"(^|/)(angular\.json|project\.json|package\.json|index\.html|tailwind\.config\.(js|ts|cjs|mjs)|"
    r"vite\.config\.(js|ts|mjs|cjs)|next\.config\.(js|ts|mjs)|nuxt\.config\.(js|ts))$"
    r"|(^|/)src/(main|index)\.(t|j)sx?$|(^|/)(src/)?app/layout\.(t|j)sx?$|(^|/)(src/)?pages/_app\.(t|j)sx?$"
    r"|(^|/)md_files/agents/[^/]+\.md$|(^|/)design-system/[^/]+\.(css|scss|md)$"
    r"|(^|/)src/(styles?|global|globals|main|app)\.(s?css|sass|less)$", re.I)
_MAX_READ = 120_000
_MAX_FILES = 40_000
_VENDOR_EXTRA = re.compile(r"(bower_components|icon_fonts|(^|/)node_modules/|/dist/|\.min\.(css|js)$|(^|/)assets/js/|"
                           r"dragula|select2|slick|fullcalendar|dropzone|perfect-scrollbar|typicons|feather|"
                           r"entypo|picons|weather-icons|themify|intro\.?js|video-?js|noty)", re.I)
_ICON_FONT = re.compile(r"(awesome|icons?\b|icomoon|feather|typicons|entypo|flaticon|themify|picons|glyph|"
                        r"material symbols|ionicons|eightyshades|ligature)", re.I)
_GENERIC_FONTS = {"inherit", "initial", "sans-serif", "serif", "monospace", "system-ui", "ui-monospace",
                  "ui-sans-serif", "-apple-system", "blinkmacsystemfont", "cursive", "fantasy", "unset"}
_UI_DIR_NAMES = {"components", "shared", "common", "ui", "widgets", "dialogs", "elements", "layout", "layouts"}
_KEY_SEL = ("dsButton", "app-form-field", "app-modal", "app-page-header", "app-table", "app-toast-host",
            "ds-icon", "app-card", "app-empty-state", "app-button", "app-input", "app-select", "app-dialog")


# -- config -------------------------------------------------------------------

def mode() -> str:
    """on | shadow | off."""
    return "on"


def cap() -> int:
    try:
        return max(800, int(os.getenv("SQ_DESIGN_MD_CAP", "4000") or 4000))
    except ValueError:
        _log.warning("design_md_cap_invalid")
        return 4000


def state_root() -> str:
    return os.getenv("SQ_DESIGN_MD_STATE_DIR", "/workspaces/.sq-design-md") or "/workspaces/.sq-design-md"


def _state_path(project_id: str, repo: str) -> str:
    return os.path.join(state_root(), _SAFE.sub("_", project_id or "_"), _SAFE.sub("_", repo or "_") + ".json")


def read_state(project_id: str, repo: str) -> dict:
    """{sha, kind: front|backend|failed, chars, at, summary} of the last build. {} when none."""
    try:
        with open(_state_path(project_id, repo), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, ValueError) as e:
        _log.debug("design_md_state_read_failed", error=type(e).__name__)
        return {}


def write_state(project_id: str, repo: str, **kv) -> None:
    try:
        p = _state_path(project_id, repo)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({**kv, "at": time.time()}, fh)
        os.replace(tmp, p)
    except OSError as e:
        _log.debug("design_md_state_write_failed", error=type(e).__name__)


# -- reading a clone ------------------------------------------------------------

def _git(root: str, *args: str, timeout: int = 60):
    from workspace.child_env import scrubbed_run  # noqa: PLC0415
    return scrubbed_run(["git", *args], cwd=root, capture_output=True, text=True,  # noqa: S603,S607
                        timeout=timeout)


def list_files(clone) -> list[str]:
    """Tracked files of the clone (git ls-files; os.walk fallback), vendored dirs dropped."""
    root = str(clone)
    out: list[str] = []
    try:
        r = _git(root, "ls-files", "-z")
        if r.returncode == 0:
            out = [f for f in (r.stdout or "").split("\0") if f]
    except Exception as e:  # noqa: BLE001 — fall back to a walk
        _log.debug("design_md_ls_files_failed", error=type(e).__name__)
    if not out:
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if not _SKIP_DIRS.search(f"/{d}/")]
            rel = os.path.relpath(dp, root)
            out += [f if rel == "." else os.path.join(rel, f) for f in fn]
            if len(out) > _MAX_FILES:
                break
    return [f for f in out if not _SKIP_DIRS.search("/" + f)][:_MAX_FILES]


def _read(root: str, rel: str, limit: int = _MAX_READ) -> str:
    try:
        p = Path(root) / rel
        if not p.is_file() or p.stat().st_size > 4_000_000:
            return ""
        return p.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError as e:
        _log.debug("design_md_read_file_failed", error=type(e).__name__)
        return ""


def read_contents(clone, files: list[str]) -> dict:
    """The contents the resolver + this module need (configs, entries, DS files)."""
    from initiatives import design_sources as ds  # noqa: PLC0415
    root = str(clone)
    want = [f for f in files if _READ_RX.search(f) and f.count("/") <= 6]
    contents = {f: _read(root, f) for f in want[:400]}
    ng = contents.get("angular.json") or next((v for k, v in contents.items() if k.endswith("/angular.json")), "")
    fset = set(files)
    for s in ds.angular_styles(ng) + ds.entry_imports(contents):
        s = s.lstrip("./")
        if s in fset and s not in contents:
            contents[s] = _read(root, s)
    for f in files:
        if f in contents or "/views/" in f or len(contents) > 700:
            continue
        if f.endswith((".css", ".scss")) and (ds._TOKEN_FILE.search(f) or ds._GENERATED.search(f)):
            contents[f] = _read(root, f)
    return contents


# -- PURE extraction --------------------------------------------------------------

def _pkg(contents: dict) -> tuple[dict, str]:
    """(deps, path) of the shallowest package.json naming a front framework, else the root one."""
    best, best_path = {}, ""
    for p in sorted((k for k in contents if k.endswith("package.json")), key=lambda k: (k.count("/"), k)):
        try:
            pkg = json.loads(contents.get(p) or "{}")
        except ValueError as e:
            _log.debug("design_md_package_json_unparsed", path=p, error=type(e).__name__)
            continue
        if not isinstance(pkg, dict):
            continue
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        if any(k in deps for k, _ in _FRONT_DEPS):
            return deps, p
        if not best_path:
            best, best_path = deps, p
    return best, best_path


def detect_front(files: list[str], contents: dict) -> dict:
    """{front, framework, ui_libs, i18n_lib, package, versions}. PURE."""
    deps, path = _pkg(contents)
    fw = next((label for k, label in _FRONT_DEPS if k in deps), "")
    if not fw:
        cfg = next((f for f in files if _FRONT_CFG.search(f) and f.count("/") <= 2), "")
        fw = ("Angular" if cfg.endswith("angular.json") else "Next.js" if "next.config" in cfg else
              "Nuxt" if "nuxt.config" in cfg else "Svelte" if "svelte.config" in cfg else
              "Vue" if "vue.config" in cfg else "Vite" if cfg else "")
    names = " ".join(deps)
    libs = [label for k, label in _UI_LIBS if k in names]
    i18n_lib = next((label for k, label in _I18N_LIBS if k in deps), "")
    return {"front": bool(fw), "framework": fw, "ui_libs": libs, "i18n_lib": i18n_lib, "package": path,
            "versions": {k: str(deps.get(k))[:12] for k in ("@angular/core", "react", "next", "vue",
                                                           "tailwindcss") if k in deps}}


def stylesheet_order(contents: dict) -> dict:
    """{source, order:[{path, vendor}]} — what the app loads globally, in order. PURE."""
    from initiatives import design_sources as ds  # noqa: PLC0415
    ng_key = "angular.json" if "angular.json" in contents else next(
        (k for k in contents if k.endswith("/angular.json")), "")
    order, src = [], ""
    if ng_key:
        order, src = ds.angular_styles(contents.get(ng_key) or ""), f"{ng_key} → build.options.styles"
    if not order:
        imp = ds.entry_imports(contents)
        if imp:
            ent = next((k for k in contents if re.search(r"(^|/)src/(main|index)\.(t|j)sx?$", k)), "entry")
            order, src = imp, f"{ent} (imports)"
    if not order:
        for k, txt in contents.items():
            if re.search(r"(^|/)(src/)?(app/layout|pages/_app)\.(t|j)sx?$", k):
                imp = re.findall(r"import\s+['\"]([^'\"]+\.(?:css|scss))['\"]", txt or "")
                if imp:
                    order, src = imp, f"{k} (imports)"
                    break
    return {"source": src, "order": [{"path": p, "vendor": is_vendor(p)} for p in order[:40]]}


def css_tokens(text: str) -> dict:
    """{scope_selector: {var: value}} for CSS custom properties; SCSS $vars under '$'. PURE."""
    out: dict = {}
    for sel, body in _SELECTOR_BLOCK.findall(text or ""):
        vs = _CSS_VAR.findall(body)
        if vs:
            sel = sel.split("*/")[-1]
            sel = "\n".join(x for x in sel.splitlines() if not x.strip().startswith("//"))
            key = " ".join(sel.split())[-80:] or ":root"
            d = out.setdefault(key, {})
            for k, v in vs:
                d.setdefault(k, " ".join(v.split())[:60])
    sv = _SCSS_VAR.findall(text or "")
    if sv:
        out["$"] = {k: " ".join(v.split())[:60] for k, v in sv[:300]}
    return out


def is_vendor(path: str) -> bool:
    from initiatives import design_sources as ds  # noqa: PLC0415
    return bool(ds._VENDOR.search(path or "") or _VENDOR_EXTRA.search(path or ""))


def _group_of(name: str) -> str:
    parts = name.split("-")
    n = 2 if parts[0] in ("color", "colour") or len(parts[0]) <= 3 else 1
    if len(parts) > n + 1 and parts[n - 1] in ("color", "colour"):
        n += 1
    return "-".join(parts[:n]) if len(parts) > n else name


def namespaces(vars_: dict) -> list[str]:
    """The top var prefixes ('--ds-', '--color-') of a token set. PURE."""
    c: dict = {}
    for k in vars_:
        p = k.split("-")[0]
        c[p] = c.get(p, 0) + 1
    return [f"--{p}-" for p, _ in sorted(c.items(), key=lambda x: -x[1])[:3]]


def _token_groups(vars_: dict, per: int = 4) -> list[str]:
    groups: dict = {}
    for k, v in vars_.items():
        groups.setdefault(_group_of(k), []).append((k, v))
    out = []
    for g, items in sorted(groups.items(), key=lambda x: -len(x[1]))[:10]:
        ex = ", ".join(f"--{k}: {v}" for k, v in items[:per])
        out.append(f"{_p('--' + g + ('-*' if len(items) > 1 or items[0][0] != g else ''))} ({len(items)}): {ex}")
    return out


def fonts(contents: dict, src: dict, tw_text: str, token_files: Optional[list] = None) -> list[dict]:
    """[{family, where}] the app declares (index.html Google Fonts, token/global CSS, tailwind). PURE."""
    seen, out = set(), []

    def add(fam: str, where: str) -> None:
        fam = fam.replace("+", " ").split(":")[0].strip().strip("'\"")
        if fam and fam.lower() not in seen and not fam.startswith(("var(", "$")) and len(fam) < 60 \
                and fam.lower() not in _GENERIC_FONTS and not _ICON_FONT.search(fam) and not is_vendor(where):
            seen.add(fam.lower())
            out.append({"family": fam, "where": where})

    def from_css(k: str, txt: str, decls: bool) -> None:
        for fam in _GFONT.findall(txt or ""):
            add(fam, k)
        for name, val in _CSS_VAR.findall(txt or ""):
            v = val.strip()
            if "font" in name and not re.match(r"^[\d.]", v) and not v.startswith("var(") \
                    and not re.search(r"\d(px|rem|em)\b", v) and not re.match(r"^\d{3}$", v):
                add(v.split(",")[0], k)
        if decls:
            for decl in _FONT_FAMILY.findall(txt or "")[:6]:
                first = decl.split(",")[0]
                if "var(" not in first and "$" not in first:
                    add(first, k)

    token_files = token_files or []
    for k in token_files:  # the design system's own font tokens first
        from_css(k, contents.get(k) or "", False)
    m = re.search(r"fontFamily\s*:\s*\{(.*?)\}", tw_text or "", re.S)
    if m:
        for fam in re.findall(r"\[\s*['\"]([^'\"]+)['\"]", m.group(1)):
            add(fam, (src.get("tailwind") or ["tailwind"])[0])
    for k in ("src/index.html", "index.html", "public/index.html"):
        for fam in _GFONT.findall(contents.get(k) or ""):
            for f in fam.split("|"):
                add(f, k)
    if not out:  # nothing declared by the DS → what the global stylesheets use
        for k, txt in contents.items():
            if k.endswith((".css", ".scss")) and not is_vendor(k):
                from_css(k, txt, True)
    return out[:5]


def i18n(files: list[str], lib: str) -> dict:
    langs: dict = {}
    for f in files:
        m = _I18N_FILE.search(f)
        if m:
            lang = m.group("l").lower().replace("_", "-")
            langs.setdefault(lang, f if not m.group(0).endswith("/") else f[: m.end() - 1])
    return {"lib": lib, "languages": sorted(langs), "files": [langs[k] for k in sorted(langs)][:8]}


def tailwind_facts(text: str, path: str, prefix: str) -> dict:
    t = text or ""
    dark = re.search(r"darkMode\s*:\s*\[?\s*['\"]([\w-]+)['\"]", t)
    important = re.search(r"important\s*:\s*(true|['\"][^'\"]+['\"])", t)
    plugins = re.findall(r"require\(\s*['\"]([^'\"]+)['\"]\s*\)", t)
    ext = re.search(r"extend\s*:\s*\{", t)
    ext_keys: list = []
    if ext:
        depth, i, buf = 1, ext.end(), ""
        while i < len(t) and depth:
            ch = t[i]
            depth += (ch == "{") - (ch == "}")
            if depth == 1:
                buf += ch
            i += 1
        ext_keys = list(dict.fromkeys(re.findall(r"(?:^|[,{\s])([A-Za-z]+)\s*:", buf)))[:12]
    colors: list = []
    cm = re.search(r"colors\s*:\s*\{", t)
    if cm:
        depth, i, buf = 1, cm.end(), ""
        while i < len(t) and depth:
            ch = t[i]
            depth += (ch == "{") - (ch == "}")
            if depth == 1:
                buf += ch
            i += 1
        colors = list(dict.fromkeys(re.findall(r"(?:^|[,{\s])['\"]?([A-Za-z][\w-]*)['\"]?\s*:", buf)))[:12]
    return {"path": path, "prefix": prefix, "dark_mode": dark.group(1) if dark else "", "colors": colors,
            "important": important.group(1) if important else "", "plugins": plugins[:6],
            "extend": ext_keys, "uses_css_vars": len(re.findall(r"var\(--", t))}


def components(files: list[str], comp_dir: str, read) -> list[dict]:
    """[{name, selector, path}] of the shared UI dir (selector read from the .ts, else the file name)."""
    from initiatives import design_sources as ds  # noqa: PLC0415
    out = []
    for f in sorted(files):
        if not comp_dir or not f.startswith(comp_dir + "/") or not ds._COMPONENT.search(f) \
                or re.search(r"\.(spec|test|stories)\.", f):
            continue
        sel = ""
        if f.endswith(".ts"):
            m = _COMP_SELECTOR.search(read(f) or "")
            sel = m.group(1) if m else ""
        name = re.sub(r"\.component\.ts$|\.(tsx|jsx|vue)$", "", os.path.basename(f))
        out.append({"name": name, "selector": sel or ds.selector_of(f), "path": f})
    return out


def directives(files: list[str], comp_dir: str, read) -> list[dict]:
    out = []
    for f in sorted(files):
        if comp_dir and f.startswith(comp_dir + "/") and f.endswith(".directive.ts") and ".spec." not in f:
            m = _COMP_SELECTOR.search(read(f) or "")
            if m:
                out.append({"name": os.path.basename(f)[: -len(".directive.ts")], "selector": m.group(1), "path": f})
    return out[:30]


_HAND_ROLL = (  # (raw element, words a replacement selector contains)
    ("<button>", ("dsbutton", "app-button", "ds-button")),
    ("<input>/<select>/<textarea>", ("form-field", "app-input", "app-select", "ds-input", "app-field")),
    ("hand-made dialog / overlay markup", ("app-modal", "app-dialog", "ds-modal", "ds-dialog")),
    ("a hand-made <table>", ("app-table", "ds-table", "data-table")),
    ("a bare <h1> page title", ("page-header",)),
    ("custom toasts / alerts", ("toast", "app-alert", "ds-alert")),
    ("custom empty states", ("empty-state",)),
    ("inline svg / ad-hoc icons", ("ds-icon", "app-icon")),
)


def hand_roll_rules(selectors: list[str]) -> list[str]:
    out = []
    simple = [s for s in selectors if not re.search(r"[\s,\[]", s) or s.startswith("[")]
    simple.sort(key=lambda s: (s not in _KEY_SEL, len(s)))
    low = [(s.strip("[]"), s.lower()) for s in simple]
    for raw, words in _HAND_ROLL:
        hit = [s for s, sl in low if any(w in sl for w in words)]
        if hit:
            out.append(", ".join(_p(x) for x in list(dict.fromkeys(hit))[:3]) + f" — never {raw}")
    return out


def extract(repo: str, files: list[str], contents: dict, read=None) -> dict:
    """All facts of ONE repo (Phase-4 resolver + extras). PURE apart from read (path → text)."""
    from initiatives import design_sources as ds  # noqa: PLC0415
    read = read or (lambda p: contents.get(p) or "")
    fr = detect_front(files, contents)
    if not fr["front"]:
        return {"repo": repo, **fr}
    src = ds.resolve(repo, files, contents)
    tw_path = (src.get("tailwind") or [""])[0]
    tw_text = contents.get(tw_path) or (read(tw_path) if tw_path else "")
    tok_files = list(dict.fromkeys((src.get("tokens") or []) + (src.get("generated") or [])))
    tokens = {f: css_tokens(contents.get(f) or read(f)) for f in tok_files[:10]}
    styles = stylesheet_order(contents)
    global_tokens = False
    if not any(len(v) for sc in tokens.values() for k, v in sc.items() if k != "$"):
        # no token file → the CSS variables of the app's own global stylesheets ARE its tokens
        for o in styles["order"]:
            if not o["vendor"]:
                t = css_tokens(contents.get(o["path"]) or read(o["path"]))
                if any(v for k, v in t.items() if k != "$"):
                    tokens[o["path"]] = t
                    global_tokens = True
    comp_dir = src.get("components_dir") or ""
    ui_dirs: list = []
    if int(src.get("components_count") or 0) < 5:
        # no shared-UI library (Phase-4 threshold) → the app's reusable component dirs
        cnt: dict = {}
        for f in files:
            if ds._COMPONENT.search(f) and not re.search(r"\.(spec|test|stories)\.", f):
                parts = f.split("/")
                for i in range(len(parts) - 1, 0, -1):
                    if parts[i - 1].lower() in _UI_DIR_NAMES and len(parts) - i <= 3:
                        d = "/".join(parts[:i])
                        cnt[d] = cnt.get(d, 0) + 1
                        break
        ui_dirs = sorted(((d, n) for d, n in cnt.items() if n >= 5), key=lambda x: -x[1])[:3]
        if ui_dirs:
            comp_dir = ui_dirs[0][0]
    comps = components(files, comp_dir, read)
    dirs = directives(files, comp_dir, read)
    sel_all = list(dict.fromkeys([s for s in src.get("selectors") or [] if s] + [c["selector"] for c in comps]
                                 + [d["selector"] for d in dirs]))
    groups: dict = {}
    for f in files:
        m = ds._SHARED_UI.match(f)
        if m and ds._COMPONENT.search(f) and not re.search(r"\.(spec|test|stories)\.", f):
            groups[m.group(1)] = groups.get(m.group(1), 0) + 1
    other_dirs = sorted(((d, n) for d, n in groups.items() if d != src.get("components_dir") and n >= 3),
                        key=lambda x: -x[1])[:4]
    root_attr_where = []
    if src.get("root_attr"):
        name = src["root_attr"].split("=")[0]
        root_attr_where = [k for k, txt in contents.items()
                           if name in (txt or "") and not k.endswith((".css", ".scss", ".md"))]
    ns = namespaces({k: 1 for sc in tokens.values() for s_, vs in sc.items() if s_ != "$" for k in vs})
    return {"repo": repo, **fr, "src": src, "styles": styles, "components_dir": comp_dir, "ui_dirs": ui_dirs,
            "tokens": tokens, "global_tokens": global_tokens, "token_ns": ns,
            "fonts": fonts(contents, src, tw_text, list(tokens)),
            "i18n": i18n(files, fr["i18n_lib"]),
            "tailwind": tailwind_facts(tw_text, tw_path, src.get("tailwind_prefix") or "") if tw_path else {},
            "components": comps, "directives": dirs, "selectors": sel_all,
            "other_component_dirs": other_dirs, "root_attr_where": root_attr_where[:3],
            "rules_hand_roll": hand_roll_rules(sel_all)}


def extra_facts(clone, facts: dict) -> dict:
    """Facts that need a search over the clone: where the direction and the root attribute are set."""
    if not facts.get("front"):
        return facts
    root = str(clone)
    pats = {"dir_set": r"(documentElement\.dir|setAttribute\(\s*['\"]dir['\"]|\.dir\s*=\s*['\"](rtl|ltr)['\"]|"
                       r"dir=\"(rtl|ltr)\"|rtl\.css)",
            "vars_runtime": r"setProperty\(\s*['\"\x60]--"}
    if "Angular Material" in (facts.get("ui_libs") or []):
        pats["uses_material"] = r"<mat-"
    if any("ootstrap" in x for x in facts.get("ui_libs") or []):
        pats["uses_bootstrap"] = r"class=\"[^\"]*\bbtn\b"
    ra = (facts.get("src") or {}).get("root_attr") or ""
    if ra:
        pats["root_attr_set"] = re.escape(ra.split("=")[0])
    for key, pat in pats.items():
        try:
            r = _git(root, "grep", "-I", "-l", "-E", pat, "--", "*.ts", "*.tsx", "*.js", "*.jsx", "*.html",
                     ":(exclude)*.spec.ts", ":(exclude)*node_modules*", ":(exclude)*dist/*", timeout=30)
        except Exception as e:  # noqa: BLE001 — optional facts
            _log.debug("design_md_grep_failed", error=type(e).__name__)
            continue
        hits = [h for h in (r.stdout or "").splitlines() if h and not _SKIP_DIRS.search("/" + h)
                and not is_vendor(h)]
        if key.startswith("uses_"):
            facts[key] = len(hits)
            continue
        hits.sort(key=lambda h: (not re.search(r"(app\.component|main\.|index\.html|layout|shell|theme|"
                                               r"direction|platform|language)", h, re.I), len(h)))
        facts[key] = hits[:3]
    if facts.get("root_attr_set"):
        facts["root_attr_where"] = list(dict.fromkeys(facts["root_attr_set"] + facts.get("root_attr_where", [])))[:3]
    return facts


# -- render -----------------------------------------------------------------------

def _p(x: str) -> str:
    return f"{BT}{x}{BT}"


@redacted_output
def render(facts: dict, project_name: str = "") -> str:
    """DESIGN.md text — RULES first (the prompt block is the head of the file). '' for a backend."""
    if not facts.get("front"):
        return ""
    s = facts.get("src") or {}
    repo = facts.get("repo") or ""
    st = facts.get("styles") or {}
    order = st.get("order") or []
    gen = s.get("generated") or []
    tok = [t for t in s.get("tokens") or [] if not os.path.basename(t).startswith("_")] or (s.get("tokens") or [])
    tw = facts.get("tailwind") or {}
    fonts_ = facts.get("fonts") or []
    i18 = facts.get("i18n") or {}
    comps = facts.get("components") or []
    sel = facts.get("selectors") or []
    shell = s.get("shell") or []
    direction, lang = s.get("dir") or "", s.get("lang") or ""
    vers = facts.get("versions") or {}
    L = [f"# DESIGN.md — {project_name or repo} ({repo}) design system", "",
         f"> Generated from the repo at the indexed commit — every path below exists in {_p(repo)}. "
         "When you build or change UI here, USE these; never hand-roll a component or invent a palette.",
         f"> Stack: {facts.get('framework') or '?'}"
         + (" (" + ", ".join(f"{k} {v}" for k, v in vers.items()) + ")" if vers else "")
         + (" · UI libs: " + ", ".join(facts.get("ui_libs") or []) if facts.get("ui_libs") else ""),
         "", "## Rules — use these, never hand-roll"]
    rules: list[str] = []
    if order:
        ds_order = [o["path"] for o in order if not o["vendor"]]
        rules.append(f"Global stylesheets ({_p(st.get('source') or '?')}), in this order: "
                     + " → ".join(_p(p) for p in ds_order[:8])
                     + ". A new app / entry must load the same files in the same order.")
    tok_src = list(dict.fromkeys(tok[:3] + gen)) or [f for f, sc in (facts.get("tokens") or {}).items()
                                                     if sum(len(v) for k, v in sc.items() if k != "$") >= 3]
    if tok_src or tw.get("colors"):
        ns = facts.get("token_ns") or []
        rules.append("Colours, spacing, radius, shadows and type come from "
                     + (", ".join(_p(x) for x in tok_src[:5]) if tok_src else _p(tw.get("path") or "tailwind"))
                     + (" — use var(" + " / ".join(x + "…" for x in ns) + ")" if ns else "")
                     + (f" or Tailwind classes with the {_p(tw.get('prefix'))} prefix" if tw.get("prefix") else
                        " or the Tailwind theme" if tw else "")
                     + (" (theme colours: " + ", ".join(_p((tw.get("prefix") or "") + "bg-" + c) for c in tw["colors"][:6])
                        + " …)" if tw.get("colors") else "")
                     + "; never new hex/rgb literals or a default palette.")
    if facts.get("vars_runtime"):
        rules.append("Theme colours are set at runtime (style.setProperty('--…')) in "
                     + ", ".join(_p(x) for x in facts["vars_runtime"][:2]) + " — read them via var(--…), never hard-code them.")
    if gen and s.get("root_attr"):
        where = facts.get("root_attr_where") or []
        rules.append(", ".join(_p(g) for g in gen[:2]) + f" define the colours only under {_p(':root[' + s['root_attr'] + ']')}"
                     f" — the root element must carry {_p(s['root_attr'])}"
                     + (" (set in " + ", ".join(_p(w) for w in where[:2]) + ")" if where else "")
                     + "; without the file or the attribute every token-coloured button/input renders transparent.")
    elif gen:
        rules.append("Never drop the generated colour file(s) " + ", ".join(_p(g) for g in gen[:2])
                     + " from the global styles.")
    cdir = facts.get("components_dir") or s.get("components_dir") or ""
    if cdir and facts.get("ui_dirs"):
        rules.append("No shared design-system library; the app's reusable components live in "
                     + ", ".join(f"{_p(d)} ({n})" for d, n in facts["ui_dirs"])
                     + " — reuse them (e.g. " + ", ".join(_p(x) for x in sel[:8]) + ") before writing a new one.")
    elif cdir and len(comps) >= 3:
        key = [x for x in sel if x in _KEY_SEL] or sel[:8]
        rules.append(f"Shared UI library {_p(cdir)} ({len(comps)} components): use "
                     + ", ".join(_p(x) for x in key[:10]) + " … before writing any new component (full list below).")
    if cdir and not facts.get("ui_dirs"):
        rules += ["Use " + hr + "." for hr in facts.get("rules_hand_roll") or []]
    kits = [f"Angular Material (<mat-…> in {facts['uses_material']} files)" if facts.get("uses_material") else "",
            f"Bootstrap (.btn in {facts['uses_bootstrap']} files)" if facts.get("uses_bootstrap") else ""]
    kits = [k for k in kits if k]
    if kits:
        rules.append("UI kits already in use: " + ", ".join(kits) + " — build with them; never add another UI library.")
    if shell:
        rules.append("New pages live inside the app shell / layout: " + ", ".join(_p(x) for x in shell[:3])
                     + (" (" + ", ".join(_p(x) for x in (s.get("shell_selectors") or [])[:3]) + ")"
                        if s.get("shell_selectors") else "")
                     + " — never a standalone page without the header / navigation.")
    if direction or facts.get("dir_set"):
        rules.append(f"Direction: {direction.upper() or 'set at runtime'}"
                     + (f" ({_p('<html lang=' + chr(34) + lang + chr(34) + ' dir=' + chr(34) + direction + chr(34) + '>')})"
                        if direction else "")
                     + (" — switched in " + ", ".join(_p(x) for x in (facts.get("dir_set") or [])[:2])
                        if facts.get("dir_set") else "")
                     + ". Use logical CSS (margin-inline-start, padding-inline-end, start/end, ms-/me-), never hard left/right.")
    if fonts_:
        rules.append("Font: " + ", ".join(f"{f['family']} ({_p(f['where'])})" for f in fonts_[:3])
                     + " — never import another font family.")
    if i18.get("languages"):
        rules.append(f"UI text through {i18.get('lib') or 'the i18n files'}: add every new key to ALL of "
                     + ", ".join(_p(f) for f in (i18.get("files") or [])[:6]) + "; no hard-coded UI strings"
                     + (f" (product language: {lang})" if lang else "") + ".")
    if s.get("docs"):
        rules.append("Read the design-system docs before UI work: " + ", ".join(_p(d) for d in s["docs"][:4]) + ".")
    L += [f"{i + 1}. {r}" for i, r in enumerate(rules)] + [""]
    if order:
        L += ["## Global stylesheets (load order)", f"_Source: {_p(st.get('source') or '?')}_"]
        L += [f"{i + 1}. {_p(o['path'])}" + (" (vendor)" if o["vendor"] else "") for i, o in enumerate(order)] + [""]
    toks = facts.get("tokens") or {}
    if toks:
        L.append("## Design tokens")
        empty = [f for f, sc in toks.items() if not any(v for v in sc.values())]
        if facts.get("global_tokens"):
            L.append("_No token file — these CSS variables are declared in the app's global stylesheet._")
        for f, scopes in toks.items():
            if f in empty:
                continue
            nvars = sum(len(v) for k, v in scopes.items() if k != "$")
            L.append(f"- {_p(f)} — {nvars} CSS variables"
                     + (f", {len(scopes.get('$') or {})} SCSS variables" if scopes.get("$") else ""))
            for scope, vs in [x for x in scopes.items() if x[0] != "$"][:4]:
                L.append(f"  - scope {_p(scope)} ({len(vs)}):")
                L += [f"    - {g}" for g in _token_groups(vs)[:6]]
            if scopes.get("$") and not nvars:
                L += [f"    - {g}" for g in _token_groups(scopes["$"])[:5]]
        if empty:
            L.append(f"- design-system partials without variables ({len(empty)}): "
                     + ", ".join(_p(os.path.basename(x)) for x in empty[:8]))
        L.append("")
    if tw:
        L += ["## Tailwind", f"- config {_p(tw['path'])}" + (f" · prefix {_p(tw['prefix'])}" if tw.get("prefix") else "")
              + (f" · darkMode {_p(tw['dark_mode'])}" if tw.get("dark_mode") else "")
              + (f" · important {tw['important']}" if tw.get("important") else "")]
        if tw.get("extend"):
            L.append("- theme.extend: " + ", ".join(tw["extend"])
                     + (f" ({tw['uses_css_vars']} values read CSS variables)" if tw.get("uses_css_vars") else ""))
        if tw.get("colors"):
            L.append("- theme colours: " + ", ".join(tw["colors"]))
        if tw.get("plugins"):
            L.append("- plugins: " + ", ".join(tw["plugins"]))
        L.append("")
    if fonts_ or direction or lang:
        L += ["## Typography & direction"] + [f"- font {f['family']} — {_p(f['where'])}" for f in fonts_]
        L.append((f"- html lang={lang or '?'} dir={direction or '?'}" if lang or direction else
                  "- index.html sets no lang/dir (direction handled at runtime)")
                 + (f" · root attrs {s.get('root_attrs')}" if s.get("root_attrs") else ""))
        if facts.get("dir_set"):
            L.append("- direction handled in: " + ", ".join(_p(x) for x in facts["dir_set"]))
        L.append("")
    if comps or sel:
        L.append(f"## {'Reusable' if facts.get('ui_dirs') else 'Shared UI'} components — {_p(cdir or '?')} ({len(comps)})")
        sheet = next((d for d in s.get("docs") or [] if "ds-components" in d), "")
        if sheet:
            L.append(f"_Selectors + usage: {_p(sheet)}_")
        L += [f"- {_p(c['selector'])} — {_p(c['path'])}" for c in comps[:90]]
        L += [f"- {_p(d['selector'])} (directive) — {_p(d['path'])}" for d in (facts.get("directives") or [])[:20]]
        if facts.get("other_component_dirs"):
            L.append("- other component dirs: " + ", ".join(f"{_p(d)} ({c})" for d, c in facts["other_component_dirs"]))
        L.append("")
    if shell:
        L += ["## App shell / layout"] + [f"- {_p(x)}" for x in shell] + [""]
    if i18.get("languages"):
        L += ["## i18n", f"- library: {i18.get('lib') or '?'} · languages: " + ", ".join(i18["languages"])]
        L += [f"- {_p(f)}" for f in i18.get("files") or []] + [""]
    if s.get("skipped"):
        L += ["## Not the design system (ignore)"] + [f"- {_p(x)}" for x in s["skipped"][:6]] + [""]
    return "\n".join(L).strip() + "\n"


def build(clone, repo: str, project_name: str = "") -> tuple[str, dict]:
    """(DESIGN.md text, facts) for a clone. ('', facts) for a backend repo."""
    root = str(clone)
    files = list_files(root)
    contents = read_contents(root, files)
    facts = extract(repo, files, contents, read=lambda p: contents.get(p) or _read(root, p, 20_000))
    facts = extra_facts(root, facts)
    return render(facts, project_name), facts


# -- writer (worker: after the index pass / design sweep) ----------------------------

def _head_sha(clone) -> str:
    try:
        r = _git(str(clone), "rev-parse", "HEAD", timeout=20)
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("design_md_head_failed", error=type(e).__name__)
        return ""


def build_repo(project_id: str, project: dict, repo: str, clone, *, tenant_id: str = "", ev=None,
               indexed_sha: str = "") -> dict:
    """Build + store DESIGN.md for one repo clone. -> {status, kind, chars, sha}. Never raises."""
    from observability import brain_metrics as _bm  # noqa: PLC0415
    if mode() == "off":
        return {"status": "disabled"}
    if not clone or not os.path.isdir(str(clone)):
        return {"status": "no_clone"}
    t0 = time.monotonic()
    try:
        sha = _head_sha(clone) or indexed_sha
        content, facts = build(clone, repo, (project or {}).get("name") or project_id)
        if not content:
            write_state(project_id, repo, sha=sha, kind="backend", chars=0)
            _bm.hit("design", "skip", tenant_id=tenant_id, stage="build", detail={"reason": "backend"})
            return {"status": "backend", "kind": "backend", "sha": sha}
        from indexer import vibe_stamp  # noqa: PLC0415
        content = vibe_stamp.apply(content, {repo: sha[:8]} if sha else {})
        if tenant_id:
            from workspace.store import write_file as store_write  # noqa: PLC0415
            store_write(tenant_id, "project", project_id, FILE, content)
        s = facts.get("src") or {}
        summ = {"tokens": len(s.get("tokens") or []), "generated": len(s.get("generated") or []),
                "root_attr": s.get("root_attr") or "", "components": len(facts.get("components") or []),
                "shell": len(s.get("shell") or []), "fonts": [f["family"] for f in facts.get("fonts") or []][:3],
                "dir": s.get("dir") or "", "langs": (facts.get("i18n") or {}).get("languages") or []}
        write_state(project_id, repo, sha=sha, kind="front", chars=len(content),
                    framework=facts.get("framework"), summary=summ)
        secs = round(time.monotonic() - t0, 1)
        _bm.hit("design", "build", tenant_id=tenant_id, stage="build", detail={"chars": len(content), "secs": secs})
        if ev:
            ev(project_id, "design_md.built", repo_name=repo,
               message=f"DESIGN.md built at {sha[:8]} ({len(content)} chars, {summ['components']} shared components)",
               details={"sha": sha, **summ})
        _log.info("design_md.built", project_id=project_id, repo=repo, sha=sha[:8], chars=len(content), secs=secs)
        return {"status": "built", "kind": "front", "chars": len(content), "sha": sha, "summary": summ}
    except Exception as e:  # noqa: BLE001
        _log.warning("design_md.build_failed", repo=repo, error=f"{type(e).__name__}: {str(e)[:160]}")
        _bm.hit("design", "build", tenant_id=tenant_id, ok=False, stage="build", detail={"reason": type(e).__name__})
        write_state(project_id, repo, sha=indexed_sha, kind="failed", error=type(e).__name__)
        return {"status": "failed", "reason": type(e).__name__}


def build_for_project(project_id: str, project: dict, *, ev=None) -> list[dict]:
    """After an index pass (worker): every repo of the project, from the clone the
    indexer just used. No clone here (agent container) → skipped; the stored
    DESIGN.md stays. Never raises."""
    out: list[dict] = []
    if mode() == "off":
        return out
    try:
        from workspace.local_repo import get_manager  # noqa: PLC0415
        repos = (project or {}).get("repos") or {}
        tid = (project or {}).get("tenant_id") or ""
        mgr = get_manager(project_id, repos, "", tenant_id=tid)
        for alias in repos:
            path = None
            try:
                if mgr.is_cloned(alias):
                    path = mgr._get_repo_path(alias)
            except Exception as e:  # noqa: BLE001
                _log.debug("design_md_clone_lookup_failed", repo=alias, error=type(e).__name__)
            res = build_repo(project_id, project, alias, path, tenant_id=tid, ev=ev)
            res["repo"] = alias
            out.append(res)
    except Exception as e:  # noqa: BLE001
        _log.warning("design_md.build_for_project_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return out


def backend_by_index(project_id: str) -> Optional[bool]:
    """True when the code index has NO front-end marker (a package.json naming a front
    framework / angular.json / vite / next / nuxt config) — the sweep then marks the repo
    backend without cloning it. None when unknown."""
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute("SELECT file_path, LEFT(content, 20000) AS content FROM code_index WHERE project_id = %s "
                        "AND file_path ~* %s LIMIT 40",
                        (project_id, r"(^|/)(package\.json|angular\.json|vite\.config\.[a-z]+|next\.config\.[a-z]+|"
                                     r"nuxt\.config\.[a-z]+)$"))
            rows = cur.fetchall() or []
    except Exception as e:  # noqa: BLE001
        _log.debug("design_md_index_probe_failed", error=type(e).__name__)
        return None
    files = [r["file_path"] for r in rows]
    return not detect_front(files, {r["file_path"]: r["content"] or "" for r in rows})["front"]


# -- prompt side (agent) ----------------------------------------------------------------

def prompt_block(content: str, limit: Optional[int] = None) -> str:
    """The head of DESIGN.md (rules first) cut at a line boundary within limit."""
    limit = limit or cap()
    from indexer import vibe_stamp  # noqa: PLC0415
    body = vibe_stamp.STAMP_RE.sub("", content or "").strip()
    if len(body) <= limit:
        return body
    cut = body[:limit]
    cut = cut[: cut.rfind("\n")] if "\n" in cut else cut
    return cut.rstrip() + "\n… (full component list + token values: DESIGN.md)"


def section(tenant_id: str, project: dict, *, want: Optional[bool], shas_now: dict, store_read,
            consumer: str = "") -> str:
    """The DESIGN.md section for ONE project's vibe block, or ''. want=False → the
    caller's step is not UI work in this project (never injected). Counts
    design.inject / design.shadow / design.skip in the brain metrics."""
    from observability import brain_metrics as _bm  # noqa: PLC0415
    m = mode()
    pid = (project or {}).get("id") or ""
    if m == "off" or not pid or store_read is None:
        return ""
    try:
        content = (store_read(tenant_id, "project", pid, FILE) or "").strip()
    except Exception as e:  # noqa: BLE001
        _log.debug("design_md_read_failed", error=type(e).__name__)
        content = ""
    if not content:
        _bm.hit("design", "skip", tenant_id=tenant_id, stage=consumer, detail={"reason": "no_design_md"})
        return ""
    if want is False:
        _bm.hit("design", "skip", tenant_id=tenant_id, stage=consumer, detail={"reason": "not_ui_step"})
        return ""
    from indexer import vibe_stamp  # noqa: PLC0415
    fr, note = vibe_stamp.freshness(content, shas_now or {})
    label = f" ({note}{' — fresh' if fr == 'fresh' else ' — prefer Atlas facts' if fr == 'stale' else ''})"
    block = (f"### {(project or {}).get('name') or pid} — DESIGN.md{label}\n"
             "_The design system of the repo this step edits — binding for UI work._\n\n" + prompt_block(content))
    if m == "shadow":
        _bm.hit("design", "shadow", tenant_id=tenant_id, stage=consumer, detail={"chars": len(block)})
        return ""
    _bm.hit("design", "inject", tenant_id=tenant_id, stage=consumer, detail={"chars": len(block), "freshness": fr})
    return block


def want_for_spec(message: str, project: dict) -> Optional[bool]:
    """Spec-gen: DESIGN.md only when the spec touches THIS (front) project — the message
    names the project / its repo or asks for UI work. None = auto, False = never."""
    from initiatives.design_inherit import _UI_BRIEF_RX  # noqa: PLC0415
    msg = (message or "").lower()
    names = [(project or {}).get("name") or ""] + list(((project or {}).get("repos") or {}).keys())
    if _UI_BRIEF_RX.search(message or "") or any(len(n) >= 3 and n.lower() in msg for n in names if n):
        return None
    return False


def has_design(tenant_id: str, project_id: str) -> bool:
    if not project_id:
        return False
    try:
        from workspace.store import read_file  # noqa: PLC0415
        return bool((read_file(tenant_id, "project", project_id, FILE) or "").strip())
    except Exception as e:  # noqa: BLE001
        _log.debug("design_md_has_failed", error=type(e).__name__)
        return False


def _norm(x: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (x or "").lower())


def dedupe_sources(tenant_id: str, edited_repo: str, srcs: list) -> Optional[list]:
    """Phase-4 design_sources (the PARENT's design system) + this repo's DESIGN.md = one
    block per repo: when the step edits a repo that is itself one of the resolved parent
    sources AND that repo has a DESIGN.md (injected for this step), drop it from the parent
    list. None = nothing to drop."""
    if mode() != "on" or not edited_repo or not srcs:
        return None
    n = _norm(edited_repo)
    same = [s for s in srcs if n and n in {_norm(str(s.get(k) or "")) for k in ("repo", "repo_name", "project_id")}]
    if not same or not any(has_design(tenant_id, s.get("project_id") or "") for s in same):
        return None
    return [s for s in srcs if s not in same]


__all__ = ["FILE", "backend_by_index", "build", "build_for_project", "build_repo", "cap", "dedupe_sources",
           "detect_front", "extract", "has_design", "mode", "prompt_block", "read_state", "render", "section",
           "write_state"]
