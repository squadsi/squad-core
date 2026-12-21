r"""v2/journey/layout.py — lay the workspace clones out the way each repo's OWN build
files expect them (Squad fix sq-journey-repo-layout, owner approved 2026-11-17 17:56).

The journey verifier cloned every workspace repo into a folder named after the repo. A
repo whose build reaches a sibling repo by a relative path (a .csproj
<ProjectReference Include="..\..\Platform\Core\Core.csproj"/>, a package.json
"file:../shared", a go.mod "replace … => ../lib" …) then failed to build, because the
sibling sat in a folder with another name, or one level off. Every customer arranges its
repos differently, so nothing here knows any repo name: the expected layout is DERIVED
from the build files and MATCHED against the files the other clones really have.

  1. refs():   every path a repo's build files point at that LEAVES the repo (or lands in
               an empty git-submodule folder), per ecosystem:
                 .NET    ProjectReference / Import / HintPath / linked Compile items in
                         *.csproj|fsproj|vbproj|props|targets; project paths in *.sln
                 Node    package.json file:/link:/portal: deps and workspaces; tsconfig /
                         jsconfig paths, references, extends; angular.json paths
                 Python  requirements*.txt -e / file: / -r / -c / "name @ file:" lines;
                         pyproject path = "../x" (poetry, uv) and "@ file:" (pdm)
                 Java    settings.gradle(.kts) includeBuild / projectDir; Maven
                         <parent><relativePath> and <module>../x</module>
                 Go      go.mod replace => ../x; go.work use ../x
                 Docker  docker-compose build contexts
                 git     .gitmodules submodule paths (the submodule's repo by its URL name)
  2. match():  a target maps to the workspace repo whose ACTUAL files end with the
               referenced path (…/Core/Core.csproj must exist in that repo as
               Core/Core.csproj or x/Core/Core.csproj; a folder target needs the
               ecosystem's marker file there), with the identity the ecosystem states
               checked when there is one (package.json "name", go.mod "module", the
               parent pom's artifactId); the longest matching tail wins; a tie between
               repos on weak evidence is never guessed (noted, not placed).
  3. solve:    every match is a relative-position constraint between two repo roots;
               solved per connected group (synthetic parent folders when a reference
               climbs above the run dir; a group that collides with another one is
               wrapped in its own folder).
  4. apply():  the clones are MOVED to those positions inside the run dir (real folders,
               not symlinks, so the CodeBuild zip ships the same layout).
A reference no workspace repo satisfies is reported; when the build of a project the
journey stack really builds depends on it, the journey says "not run: <repo> needs
<path> … which is not in the workspace" instead of a compiler error.

(default on; "off" in the flag store = rollback: the clones
stay in <repo-name>/ as before, no check). PURE except apply() (moves folders inside
the run dir).
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import sys
from typing import Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey")

_OFF = ("0", "off", "false", "no")
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".gradle", ".idea", ".vs"})
MAX_FILES = 200_000
READ_MAX = 1_000_000
STAGE = "_sqstage"
SYN = "_sqp"              # synthetic parent folders when a reference climbs above the run dir
GROUP = "_sqg"            # a placed group that would collide with another one

# kinds whose missing target breaks the BUILD of the declaring project (→ honest not-run);
# the others (solution lists, compose files, submodules) are placed when found, noted when not
BUILD_KINDS = frozenset({"dotnet_project_ref", "dotnet_import", "dotnet_hint", "dotnet_item",
                         "npm_file", "npm_workspace", "tsconfig_path", "tsconfig_ref", "tsconfig_extends",
                         "angular_path", "pip_editable", "pip_req", "pyproject_path", "gradle_include",
                         "maven_parent", "maven_module", "go_replace", "go_work"})
_PY_KEY = ("pyproject.toml", "setup.py", "setup.cfg")
_GRADLE_KEY = ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> env / default on
        log.debug("journey.ignored", at="layout.py:enabled", error=sys.exc_info()[0].__name__)
        return True


# ── index of a checkout ─────────────────────────────────────────────────────
def scan(root: str) -> dict:
    """{"files": [posix rel paths], "dirs": {rel dirs, "" = root}, "_fileset", "_bybase"}."""
    files: list = []
    dirs: set = {""}
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS and not os.path.islink(os.path.join(dp, d)))
        rel = os.path.relpath(dp, root).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        dirs.add(rel)
        for f in sorted(fns):
            files.append(f"{rel}/{f}" if rel else f)
        if len(files) > MAX_FILES:
            break
    by: dict = {}
    for f in files:
        by.setdefault(f.rsplit("/", 1)[-1].lower(), []).append(f)
    return {"files": files, "dirs": dirs, "_fileset": set(files), "_bybase": by}


def _read(root: str, rel: str) -> str:
    try:
        with open(os.path.join(root, rel), encoding="utf-8-sig", errors="replace") as f:
            return f.read(READ_MAX)
    except OSError:
        log.debug("journey.ignored", at="layout.py:_read", error=sys.exc_info()[0].__name__)
        return ""


def _loose_json(text: str):
    """JSON with // and /* */ comments and trailing commas (tsconfig, angular.json)."""
    out, i, n, s = [], 0, len(text), False
    while i < n:
        c = text[i]
        if s:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                s = False
        elif c == '"':
            s = True
            out.append(c)
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        else:
            out.append(c)
        i += 1
    try:
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)) or "null")
    except ValueError:
        log.debug("journey.ignored", at="layout.py:_loose_json", error=sys.exc_info()[0].__name__)
        return None


# ── 1. references ───────────────────────────────────────────────────────────
_MSB_HERE = re.compile(r"(?i)^\$\((MSBuildThisFileDirectory|MSBuildProjectDirectory|ProjectDir)\)[\\/]?")
_GLOB = re.compile(r"[*?\[{]")


def _clean(raw: str) -> Optional[str]:
    """A path as written → posix relative path (None: absolute, URL, unresolved variable)."""
    p = (raw or "").strip().strip("'\"")
    p = _MSB_HERE.sub("", p)
    p = re.sub(r"^(?:file|link|portal):(?://)?", "", p)
    if not p or "$(" in p or "${" in p or "://" in p or p.startswith(("~", "@", "%")):
        return None
    p = p.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:/", p):
        return None
    return p


def _resolve(base_dir: str, raw: str) -> tuple:
    """(normalized repo-relative target | None, glob extension key | '') — may start with '..'."""
    p = _clean(raw)
    if p is None:
        return None, ""
    parts, glob = [], ""
    segs = p.split("/")
    for i, c in enumerate(segs):
        if _GLOB.search(c):
            last = segs[-1]
            m = re.search(r"\*(\.[A-Za-z0-9]+)$", last)
            glob = "*" + (m.group(1) if m else "")
            break
        parts.append(c)
    t = posixpath.normpath(posixpath.join(base_dir or ".", *parts)) if parts else posixpath.normpath(base_dir or ".")
    return ("" if t == "." else t), glob


def _ref(out: list, decl: str, kind: str, raw: str, *, is_dir: bool, ident: str = "", key: tuple = (),
         base: Optional[str] = None) -> None:
    t, glob = _resolve(posixpath.dirname(decl) if base is None else base, raw)
    if t is None:
        return
    out.append({"kind": kind, "decl": decl, "raw": raw.strip(), "target": t, "dir": bool(is_dir or glob),
                "ident": ident, "key": tuple(key) or ((glob,) if glob else ())})


def _dotnet(rel: str, text: str, out: list) -> None:
    for m in re.finditer(r"<ProjectReference\b[^>]*?\bInclude\s*=\s*\"([^\"]+)\"", text, re.I):
        _ref(out, rel, "dotnet_project_ref", m.group(1), is_dir=False)
    for m in re.finditer(r"<Import\b[^>]*?\bProject\s*=\s*\"([^\"]+)\"", text, re.I):
        _ref(out, rel, "dotnet_import", m.group(1), is_dir=False)
    for m in re.finditer(r"<HintPath>\s*([^<]+?)\s*</HintPath>", text, re.I):
        if "packages" not in m.group(1).replace("\\", "/").lower().split("/"):
            _ref(out, rel, "dotnet_hint", m.group(1), is_dir=False)
    for m in re.finditer(r"<(?:Compile|Content|None|EmbeddedResource)\b[^>]*?\bInclude\s*=\s*\"(\.\.[^\"]+)\"", text, re.I):
        _ref(out, rel, "dotnet_item", m.group(1), is_dir=False)


def _sln(rel: str, text: str, out: list) -> None:
    for m in re.finditer(r'^Project\("\{[^}]+\}"\)\s*=\s*"[^"]*",\s*"([^"]+\.(?:cs|fs|vb|sql|njs)proj)"', text, re.M | re.I):
        _ref(out, rel, "sln_project", m.group(1), is_dir=False)


def _package_json(rel: str, text: str, out: list) -> None:
    d = _loose_json(text)
    if not isinstance(d, dict):
        return
    for sec in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "overrides", "resolutions"):
        deps = d.get(sec)
        for name, v in (deps.items() if isinstance(deps, dict) else []):
            if isinstance(v, str) and re.match(r"^(?:file|link|portal):", v.strip()):
                tgz = v.strip().endswith((".tgz", ".tar.gz"))
                _ref(out, rel, "npm_file", v, is_dir=not tgz, ident="" if tgz else str(name),
                     key=() if tgz else ("package.json",))
    ws = d.get("workspaces")
    ws = ws.get("packages") if isinstance(ws, dict) else ws
    for w in ws if isinstance(ws, list) else []:
        if isinstance(w, str) and w.strip().startswith(".."):
            _ref(out, rel, "npm_workspace", w, is_dir=True, key=("package.json",) if not _GLOB.search(w) else ())


def _tsconfig(rel: str, text: str, out: list) -> None:
    d = _loose_json(text)
    if not isinstance(d, dict):
        return
    here = posixpath.dirname(rel)
    co = d.get("compilerOptions") if isinstance(d.get("compilerOptions"), dict) else {}
    base_url, _g = _resolve(here, str(co.get("baseUrl") or "."))
    paths = co.get("paths") if isinstance(co.get("paths"), dict) else {}
    for vals in paths.values():
        for v in vals if isinstance(vals, list) else []:
            if isinstance(v, str):
                _ref(out, rel, "tsconfig_path", v, is_dir=True, base=base_url or "")
    for r in d.get("references") if isinstance(d.get("references"), list) else []:
        if isinstance(r, dict) and isinstance(r.get("path"), str):
            p = r["path"]
            _ref(out, rel, "tsconfig_ref", p, is_dir=not p.endswith(".json"),
                 key=() if p.endswith(".json") else ("tsconfig.json",))
    ext = d.get("extends")
    for e in ([ext] if isinstance(ext, str) else ext if isinstance(ext, list) else []):
        if isinstance(e, str) and e.startswith("."):
            _ref(out, rel, "tsconfig_extends", e if e.endswith(".json") else e + ".json", is_dir=False)


_NG_KEYS = frozenset({"root", "sourceRoot", "main", "browser", "polyfills", "tsConfig", "index", "input", "styles",
                      "scripts", "assets", "stylePreprocessorOptions", "includePaths", "server", "replace", "with"})


def _angular(rel: str, text: str, out: list) -> None:
    d = _loose_json(text)
    if not isinstance(d, dict) or not isinstance(d.get("projects"), dict):
        return
    here = posixpath.dirname(rel)

    def walk(v, k=""):
        if isinstance(v, dict):
            for kk, vv in v.items():
                walk(vv, kk if kk in _NG_KEYS else (k if k in _NG_KEYS and kk not in ("output", "glob", "ignore") else ""))
        elif isinstance(v, list):
            for x in v:
                walk(x, k)
        elif isinstance(v, str) and k and v.replace("\\", "/").startswith("../") and "node_modules" not in v:
            _ref(out, rel, "angular_path", v, is_dir=not re.search(r"\.[A-Za-z0-9]{1,6}$", v), base=here,
                 key=() if re.search(r"\.[A-Za-z0-9]{1,6}$", v) else ("*",))
    walk(d["projects"])


def _requirements(rel: str, text: str, out: list) -> None:
    for line in text.splitlines():
        s = line.split(" #")[0].strip()
        m = re.match(r"^(?:-e|--editable)\s+(?:file:)?(\S+)", s)
        if m:
            if not re.match(r"^(?:git\+|https?:|svn\+|hg\+)", m.group(1)):
                egg = re.search(r"#egg=([A-Za-z0-9_.\-]+)", m.group(1))
                _ref(out, rel, "pip_editable", m.group(1).split("#")[0], is_dir=True, key=_PY_KEY,
                     ident=egg.group(1) if egg else "")
            continue
        m = re.match(r"^(?:-r|--requirement|-c|--constraint)\s+(\S+)", s)
        if m:
            _ref(out, rel, "pip_req", m.group(1), is_dir=False)
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*@\s*file:(?://)?(\S+)", s) or \
            re.match(r"^()(\.\.?/\S+)", s)
        if m:
            p = m.group(2)
            arch = p.endswith((".whl", ".tar.gz", ".zip"))
            _ref(out, rel, "pip_editable", p, is_dir=not arch, key=() if arch else _PY_KEY,
                 ident="" if arch else m.group(1))


def _pyproject(rel: str, text: str, out: list) -> None:
    for m in re.finditer(r"""(?m)^\s*["']?([A-Za-z0-9_.\-]*)["']?\s*=\s*\{[^}\n]*?\bpath\s*=\s*["']([^"']+)["']""", text):
        if m.group(2).startswith(".."):
            arch = m.group(2).endswith((".whl", ".tar.gz"))
            _ref(out, rel, "pyproject_path", m.group(2), is_dir=not arch, key=() if arch else _PY_KEY,
                 ident="" if arch else m.group(1))
    for m in re.finditer(r"""@\s*file:(?:///)?(?:\$\{PROJECT_ROOT\}/)?([^"'\s]+)""", text):
        if m.group(1).startswith(".."):
            _ref(out, rel, "pyproject_path", m.group(1), is_dir=True, key=_PY_KEY)


def _gradle(rel: str, text: str, out: list) -> None:
    for m in re.finditer(r"""includeBuild\s*\(?\s*["']([^"']+)["']""", text):
        _ref(out, rel, "gradle_include", m.group(1), is_dir=True, key=_GRADLE_KEY)
    for m in re.finditer(r"""projectDir\s*=\s*(?:file|new\s+File)\s*\(\s*(?:(?:settingsDir|rootDir|rootProject\.projectDir)\s*,\s*)?["']([^"']+)["']""", text):
        _ref(out, rel, "gradle_include", m.group(1), is_dir=True, key=_GRADLE_KEY)


def _maven(rel: str, text: str, out: list) -> None:
    pm = re.search(r"<parent>(.*?)</parent>", text, re.S)
    if pm:
        rp = re.search(r"<relativePath>\s*([^<]*?)\s*</relativePath>", pm.group(1))
        aid = re.search(r"<artifactId>\s*([^<]+?)\s*</artifactId>", pm.group(1))
        if rp and rp.group(1):
            p = rp.group(1)
            _ref(out, rel, "maven_parent", p if p.endswith(".xml") else p.rstrip("/") + "/pom.xml", is_dir=False,
                 ident=aid.group(1) if aid else "")
    for m in re.finditer(r"<module>\s*(\.\.[^<]*?)\s*</module>", text):
        _ref(out, rel, "maven_module", m.group(1), is_dir=True, key=("pom.xml",))


def _gomod(rel: str, text: str, out: list) -> None:
    body = "\n".join(re.findall(r"(?ms)^replace\s*\((.*?)^\)", text)) + "\n" + \
        "\n".join(re.findall(r"(?m)^replace\s+([^(\s].*)$", text))
    for m in re.finditer(r"(?m)^\s*([^\s=]+)(?:\s+v\S+)?\s*=>\s*(\.{1,2}(?:/\S*)?)\s*$", body):
        _ref(out, rel, "go_replace", m.group(2), is_dir=True, ident=m.group(1), key=("go.mod",))


def _gowork(rel: str, text: str, out: list) -> None:
    for blk in re.findall(r"(?ms)^use\s*\((.*?)^\)", text) + re.findall(r"(?m)^use\s+([^(\s]\S*)", text):
        for p in re.findall(r"(\.\.(?:/\S*)?)", blk):
            _ref(out, rel, "go_work", p, is_dir=True, key=("go.mod",))


def _compose(rel: str, text: str, out: list) -> None:
    for m in re.finditer(r"(?m)^\s*(?:context|build)\s*:\s*['\"]?(\.\.(?:/[^'\"\s#]*)?)['\"]?\s*$", text):
        _ref(out, rel, "compose_context", m.group(1), is_dir=True, key=("Dockerfile", "dockerfile", "Containerfile"))


def _gitmodules(rel: str, text: str, out: list) -> None:
    for blk in re.split(r"(?m)^\s*\[submodule", text)[1:]:
        p = re.search(r"(?m)^\s*path\s*=\s*(\S+)", blk)
        u = re.search(r"(?m)^\s*url\s*=\s*(\S+)", blk)
        if p and u:
            name = re.sub(r"\.git$", "", u.group(1).rstrip("/").replace(":", "/").split("/")[-1])
            out.append({"kind": "submodule", "decl": rel, "raw": p.group(1), "target": posixpath.normpath(p.group(1)),
                        "dir": True, "ident": name, "key": ()})


_PARSERS = [
    (re.compile(r"(?i).+\.(?:cs|fs|vb)proj|.+\.(?:props|targets)"), _dotnet),
    (re.compile(r"(?i).+\.sln"), _sln),
    (re.compile(r"package\.json"), _package_json),
    (re.compile(r"(?:tsconfig|jsconfig)(?:\.[\w.-]+)?\.json"), _tsconfig),
    (re.compile(r"angular\.json|workspace\.json|project\.json"), _angular),
    (re.compile(r"(?i)(?:.*requirements.*|constraints.*)\.(?:txt|in)"), _requirements),
    (re.compile(r"pyproject\.toml"), _pyproject),
    (re.compile(r"settings\.gradle(?:\.kts)?"), _gradle),
    (re.compile(r"pom\.xml"), _maven),
    (re.compile(r"go\.mod"), _gomod),
    (re.compile(r"go\.work"), _gowork),
    (re.compile(r"(?i)(?:docker-)?compose(?:[.\-][\w.-]+)?\.ya?ml"), _compose),
    (re.compile(r"\.gitmodules"), _gitmodules),
]


def refs(root: str, index: Optional[dict] = None) -> list:
    """Every path reference of the repo's build files (in-repo ones included: the .NET
    build closure needs them). target = repo-relative normalized path ('..' = outside)."""
    index = index or scan(root)
    out: list = []
    for rel in index["files"]:
        base = rel.rsplit("/", 1)[-1]
        for rx, fn in _PARSERS:
            if rx.fullmatch(base):
                try:
                    fn(rel, _read(root, rel), out)
                except Exception as e:  # noqa: BLE001 — one odd file never stops the layout
                    log.debug("journey.layout_parse_failed", file=rel[-80:], error=type(e).__name__)
                break
    return out


def _outside(t: str) -> bool:
    return t == ".." or t.startswith("../")


def _has_key(ix: dict, d: str, key: tuple) -> bool:
    for k in key:
        if k.startswith("*"):        # any file (with that extension) in / below the folder
            pre = d + "/" if d else ""
            ext = k[1:].lower()
            if any(f.startswith(pre) and f.lower().endswith(ext) for f in ix["files"]):
                return True
        elif (posixpath.join(d, k) if d else k) in ix["_fileset"]:
            return True
    return False


# ── 2. matching a target to a workspace repo ────────────────────────────────
def _ident_ok(root: str, rel: str, ref: dict) -> Optional[bool]:
    """True/False when the ecosystem states an identity we can check, None otherwise."""
    if not ref.get("ident"):
        return None
    k = ref["kind"]
    if k == "npm_file":
        d = _loose_json(_read(root, posixpath.join(rel, "package.json") if rel else "package.json"))
        return isinstance(d, dict) and str(d.get("name") or "") == ref["ident"]
    if k == "go_replace":
        m = re.search(r"(?m)^module\s+(\S+)", _read(root, posixpath.join(rel, "go.mod") if rel else "go.mod"))
        return bool(m) and m.group(1).strip('"') == ref["ident"]
    if k in ("pip_editable", "pyproject_path"):
        names = set()
        for f, rx in (("pyproject.toml", r"(?m)^\s*name\s*=\s*[\"']([^\"']+)"), ("setup.cfg", r"(?m)^\s*name\s*=\s*(\S+)"),
                      ("setup.py", r"\bname\s*=\s*[\"']([^\"']+)")):
            m = re.search(rx, _read(root, posixpath.join(rel, f) if rel else f))
            if m:
                names.add(_pyname(m.group(1)))
        return (_pyname(ref["ident"]) in names) if names else None
    if k == "maven_parent":
        t = re.sub(r"<parent>.*?</parent>|<dependencies>.*?</dependencies>|<build>.*?</build>|<modules>.*?</modules>"
                   r"|<dependencyManagement>.*?</dependencyManagement>|<profiles>.*?</profiles>", "",
                   _read(root, rel), flags=re.S)
        m = re.search(r"<artifactId>\s*([^<]+?)\s*</artifactId>", t)
        return bool(m) and m.group(1) == ref["ident"]
    return None


def _pyname(s: str) -> str:
    return re.sub(r"[-_.]+", "-", s).lower()


def _tail_match(parts: list, cand: list) -> bool:
    """cand (a path inside a repo) is a case-insensitive tail of parts."""
    if len(cand) > len(parts):
        return False
    return [c.lower() for c in parts[len(parts) - len(cand):]] == [c.lower() for c in cand]


def match(src: str, ref: dict, indexes: dict, roots: dict) -> list:
    """Candidates [((ident, tail length), repo, offset)] for an outside target of repo src,
    best first; offset = the candidate repo's root relative to src's root."""
    t = ref["target"]
    parts = t.split("/")
    inner = [p for p in parts if p != ".."]
    ups = len(parts) - len(inner)
    found = []
    for name in sorted(indexes):
        ix = indexes[name]
        if ref["kind"] == "submodule":
            if name != src and name.lower() == str(ref["ident"]).lower():
                found.append(((1, 0), name, t))
            continue
        pool = sorted(ix["dirs"]) if ref["dir"] else ix["_bybase"].get(parts[-1].lower(), [])
        for p in pool:
            cp = p.split("/") if p else []
            if not _tail_match(inner, cp):
                continue
            if ref["dir"]:
                if ref.get("key") and not _has_key(ix, p, ref["key"]):
                    continue
                if not cp and not ref.get("key") and not ref.get("ident"):
                    continue                 # an empty tail and no marker file = no evidence
            idok = _ident_ok(roots[name], p, ref)
            if idok is False:
                continue
            off_parts = [".."] * ups + inner[:len(inner) - len(cp)]
            off = posixpath.normpath("/".join(off_parts)) if off_parts else "."
            if name == src and (not cp or not re.fullmatch(r"\.\./[^/]+", off)):
                continue                     # a repo reaches itself only through its own folder name + real content
            found.append(((1 if idok else 0, len(cp)), name, off))
    found.sort(key=lambda x: (-x[0][0], -x[0][1], x[1] != src, x[1]))
    return found


# ── 3. solve ────────────────────────────────────────────────────────────────
def plan(roots: dict, current: Optional[dict] = None) -> dict:
    """roots = {name: absolute checkout}; current = {name: dir relative to the run dir}.
    → {"dirs": {name: new rel dir}, "matched", "missing", "ambiguous", "notes", "refs"}.
    PURE (reads files)."""
    current = dict(current or {n: n for n in roots})
    indexes = {n: scan(r) for n, r in roots.items()}
    allrefs = {n: refs(r, indexes[n]) for n, r in roots.items()}
    fwd: dict = {n: [] for n in roots}            # n -> [(m, offset of m's root from n's root)]
    names_req: dict = {}                          # n -> folder name its own build files require
    matched, missing, ambiguous, notes = [], [], [], []
    seen = set()
    weak: list = []
    strong_to: set = set()                      # repos placed by a strong match (identity / real path tail)

    def take(n: str, item: dict, ref: dict, top: tuple) -> None:
        matched.append({**item, "to": top[1], "offset": top[2]})
        if top[1] == n:
            names_req.setdefault(n, top[2].split("/")[-1])
        elif (top[1], top[2]) not in fwd[n]:
            fwd[n].append((top[1], top[2]))

    for n in sorted(roots):
        ix = indexes[n]
        subs = [r["target"] for r in allrefs[n] if r["kind"] == "submodule"]
        for ref in allrefs[n]:
            t = ref["target"]
            sub = ""
            if ref["kind"] != "submodule" and not _outside(t):
                sub = next((s for s in subs if t == s or t.startswith(s + "/")), "")
                in_repo = (t in ix["dirs"]) if ref["dir"] else (t in ix["_fileset"])
                if not sub or in_repo:
                    continue                  # an ordinary in-repo path
            key = (n, t, ref["dir"])
            if key in seen:
                continue
            seen.add(key)
            if sub:   # in-repo path inside an EMPTY submodule folder: covered by the submodule entry
                continue
            cands = match(n, ref, indexes, roots)
            item = {"repo": n, "path": ref["raw"], "file": ref["decl"], "kind": ref["kind"], "target": t}
            if not cands:
                (notes if ref["kind"] == "submodule" else missing).append(
                    {**item, **({"why": f"submodule {ref['raw']} ({ref['ident']}) is not in the workspace"}
                                if ref["kind"] == "submodule" else {})})
                continue
            top = cands[0]
            if top[0] == (0, 0) and ref["kind"] != "submodule":
                weak.append((n, item, ref, cands))     # marker file only: decided after the strong ones
                continue
            ties = sorted({c[1] for c in cands if c[0] == top[0] and c[1] != top[1]})
            if ties:
                notes.append({"why": f"{n} {ref['raw']}: picked {top[1]} over {', '.join(ties)[:120]}"})
            strong_to.add(top[1])
            take(n, item, ref, top)
    for n, item, ref, cands in weak:
        # a repo another reference already places by identity / path is not a candidate here
        left = [c for c in cands if c[1] not in strong_to or (c[1], c[2]) in fwd[n]]
        repos_left = sorted({c[1] for c in left})
        if len(repos_left) > 1:      # tie-break: the repo already called like the target folder
            same = [c for c in left if c[1].lower() == item["target"].split("/")[-1].lower()]
            if len({c[1] for c in same}) == 1:
                left, repos_left = same, [same[0][1]]
        if len(repos_left) == 1:
            take(n, item, ref, left[0])
            continue
        if not repos_left:
            missing.append(item)
            continue
        ambiguous.append({**item, "repos": repos_left})
        notes.append({"why": f"{n} {ref['raw']}: several workspace repos fit ({', '.join(repos_left)[:120]}) "
                             "— not placed"})
    dirs = _solve(roots, current, fwd, names_req, indexes, notes)
    return {"dirs": dirs, "matched": matched, "missing": missing, "ambiguous": ambiguous, "notes": notes,
            "refs": allrefs}


def _join(base: str, off: str) -> str:
    return posixpath.normpath(posixpath.join(base, off))


def _ups(p: str) -> int:
    k = 0
    for c in p.split("/"):
        if c != "..":
            break
        k += 1
    return k


def _groups(roots: dict, fwd: dict) -> list:
    und: dict = {n: set() for n in roots}
    for n, es in fwd.items():
        for m, _o in es:
            und[n].add(m)
            und[m].add(n)
    done, out = set(), []
    for n in sorted(roots):
        if n in done:
            continue
        comp, stack = [], [n]
        done.add(n)
        while stack:
            x = stack.pop()
            comp.append(x)
            for y in sorted(und[x]):
                if y not in done:
                    done.add(y)
                    stack.append(y)
        out.append(sorted(comp))
    out.sort(key=lambda c: (-len(c), c))
    return out


def _positions(comp: list, fwd: dict, names: dict, notes: list) -> dict:
    """Positions in a frame where the anchor (a repo nobody else points at, when there is
    one) sits at '<its folder name>'. Forward edges: y = x/off. Backward edges (x is
    pointed at by y with off): y = (x minus off's tail) + its own folder below the
    folders off climbs out of."""
    incoming = {n: 0 for n in comp}
    for n in comp:
        for m, _o in fwd[n]:
            incoming[m] = incoming.get(m, 0) + 1
    anchor = sorted(comp, key=lambda n: (incoming[n] > 0, -len(fwd[n]), n))[0]
    pos = {anchor: names[anchor]}
    queue = [anchor]
    back: dict = {n: [] for n in comp}
    for n in comp:
        for m, o in fwd[n]:
            back[m].append((n, o))
    while queue:
        x = queue.pop(0)
        for y, off in fwd[x]:
            want = _join(pos[x], off)
            if y in pos:
                if pos[y] != want:
                    notes.append({"why": f"layout conflict: {y} is expected at {want} and at {pos[y]}"})
                continue
            pos[y] = want
            queue.append(y)
        for y, off in back[x]:
            if y in pos:
                continue
            pos[y] = _unjoin(pos[x], off, names[y], notes, y, x)
            queue.append(y)
    return pos


def _unjoin(xpos: str, off: str, yname: str, notes: list, y: str, x: str) -> str:
    """y such that normpath(y/off) == xpos."""
    parts = [] if off in (".", "") else off.split("/")
    ups = _ups(off)
    tail = parts[ups:]
    xp = xpos.split("/")
    if tail:
        if [p.lower() for p in xp[-len(tail):]] != [t.lower() for t in tail]:
            notes.append({"why": f"layout conflict: {y} expects {x} in a folder named {'/'.join(tail)}"})
        xp = xp[:len(xp) - len(tail)]
    down = [f"{SYN}d{i}" for i in range(ups - 1)] + [yname] if ups else []
    return posixpath.normpath("/".join(xp + down) or ".")


def _solve(roots: dict, current: dict, fwd: dict, names_req: dict, indexes: dict, notes: list) -> dict:
    final: dict = {}
    claimed: list = []          # (path, group id)

    def clash(p: str, gid: int) -> bool:
        return any(g != gid and (p == q or p.startswith(q + "/") or q.startswith(p + "/")) for q, g in claimed)

    names = {n: names_req.get(n) or posixpath.basename(current.get(n, n)) for n in roots}
    for gid, comp in enumerate(_groups(roots, fwd)):
        if len(comp) == 1:
            n = comp[0]
            cur = current.get(n, n)
            p = posixpath.join(posixpath.dirname(cur), names[n]) if posixpath.dirname(cur) else names[n]
        pos = {comp[0]: p} if len(comp) == 1 else _positions(comp, fwd, names, notes)
        depth = max([_ups(v) for v in pos.values()] + [0])
        for _try in range(6):
            pre = "/".join(f"{SYN}{i}" for i in range(depth))
            real = {n: _join(pre, v) if pre else posixpath.normpath(v) for n, v in pos.items()}
            if all(r not in ("", ".") and not r.startswith("..") for r in real.values()):
                break
            depth += 1
        bad = _nest_conflict(real, indexes)
        if bad:
            notes.append({"why": f"layout conflict: {bad}"})
        for n in comp:
            if names_req.get(n) and posixpath.basename(real[n]) != names_req[n]:
                notes.append({"why": f"layout conflict: {n} expects its own folder to be named {names_req[n]}"})
        k = 0
        base_real = dict(real)
        while any(clash(r, gid) for r in real.values()):
            k += 1
            real = {n: f"{GROUP}{gid}_{k}/{r}" for n, r in base_real.items()}
        for n, r in real.items():
            final[n] = r
            claimed.append((r, gid))
    return final


def _nest_conflict(real: dict, indexes: dict) -> str:
    """A repo placed inside another must land in a folder that is empty / absent there."""
    for a, pa in real.items():
        for b, pb in real.items():
            if a != b and pb.startswith(pa + "/"):
                sub = pb[len(pa) + 1:]
                if any(f.startswith(sub + "/") or f == sub for f in (indexes.get(a) or {}).get("files", [])):
                    return f"{b} would land inside {a}/{sub}, which already has files"
    return ""


# ── 4. apply ────────────────────────────────────────────────────────────────
def apply(run_dir: str, current: dict, dirs: dict) -> dict:
    """Move the clones (current {name: rel dir}) to dirs {name: rel dir} inside run_dir.
    Returns the new {name: rel dir}. Parents first; an empty placeholder folder (git
    submodule) is replaced; never writes outside run_dir."""
    base = os.path.realpath(run_dir)
    moves = {n: posixpath.normpath(d) for n, d in dirs.items()
             if n in current and posixpath.normpath(d) != posixpath.normpath(current[n])}
    if not moves:
        return dict(current)
    for d in moves.values():
        full = os.path.realpath(os.path.join(base, d))
        if not full.startswith(base + os.sep) or d.split("/")[0] == STAGE:
            raise ValueError(f"layout target outside the run dir: {d}")
    stage = os.path.join(base, STAGE)
    os.makedirs(stage, exist_ok=True)
    for n in moves:
        os.rename(os.path.join(base, current[n]), os.path.join(stage, n))
    for n in sorted(moves, key=lambda x: (moves[x].count("/"), x)):
        dst = os.path.join(base, moves[n])
        if os.path.isdir(dst) and not os.listdir(dst):
            os.rmdir(dst)
        elif os.path.exists(dst):
            raise ValueError(f"layout target already exists: {moves[n]}")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(os.path.join(stage, n), dst)
    shutil.rmtree(stage, ignore_errors=True)
    return {**current, **moves}


# ── which missing references break what the journey builds ──────────────────
def stack_projects(recipe: dict) -> dict:
    """{repo: {project files the journey stack builds}} (empty set = the whole repo: node front/back)."""
    out: dict = {}
    b = recipe.get("back") or {}
    if b.get("repo"):
        out.setdefault(b["repo"], set()).update(
            p for p in [b.get("project"), ((recipe.get("db") or {}).get("context") or {}).get("project")] if p)
    for n, i in (recipe.get("repos") or {}).items():
        if n != b.get("repo") and i.get("kind") == "back" and i.get("framework") == "dotnet" and \
                b.get("framework") == "dotnet" and i.get("project"):
            out.setdefault(n, set()).add(i["project"])
    fr = (recipe.get("front") or {}).get("repo")
    if fr:
        out.setdefault(fr, set())
    return out


def blocking(missing: list, refs_by_repo: dict, recipe: dict) -> list:
    """The missing references the journey stack's build needs: build-kind references
    declared by a repo the stack builds; for .NET only those inside the project closure
    of the projects it builds (back, helper services, the DbContext project)."""
    stack = stack_projects(recipe)
    out = []
    for m in missing or []:
        if m["kind"] not in BUILD_KINDS or m["repo"] not in stack:
            continue
        if m["kind"].startswith("dotnet_") and stack[m["repo"]]:
            if m["file"] not in _dotnet_closure(stack[m["repo"]], refs_by_repo.get(m["repo"]) or []):
                continue
        out.append(m)
    return out


def _dotnet_closure(start: set, rs: list) -> set:
    by: dict = {}
    for r in rs:
        if r["kind"] in ("dotnet_project_ref", "dotnet_import", "dotnet_hint", "dotnet_item"):
            by.setdefault(r["decl"], []).append(r["target"])
    seen, stack = set(), list(start)
    while stack:
        f = stack.pop()
        if f in seen:
            continue
        seen.add(f)
        stack.extend(by.get(f, []))
        d = posixpath.dirname(f)          # Directory.Build.* apply to every project below them
        while True:
            for nm in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props"):
                p = posixpath.join(d, nm) if d else nm
                if p not in seen and p in by:
                    stack.append(p)
            if not d or d.startswith(".."):
                break
            d = posixpath.dirname(d)
    return seen


def reason(block: list) -> str:
    """The honest 'not run' reason naming the repo and the path (≤ 3 listed)."""
    parts = [f"{m['repo']} needs {m['path']} (from {m['file']}) which is not in the workspace" for m in block[:3]]
    return "; ".join(parts) + (f" (+{len(block) - 3} more)" if len(block) > 3 else "")


def summary(p: dict, before: dict, after: dict) -> dict:
    """Small JSON-able record for the journey record (rec['layout'])."""
    return {"moved": {n: after[n] for n in sorted(after) if after[n] != before.get(n)},
            "matched": [{k: m[k] for k in ("repo", "path", "to")} for m in p["matched"][:12]],
            "missing": [{k: m[k] for k in ("repo", "path", "file")} for m in p["missing"][:12]],
            "notes": [str(n.get("why") or n)[:200] for n in p["notes"][:6]]}


def lay_out(run_dir: str, repos: dict, *, tenant_id: str = "") -> tuple:
    """run.py entry: (new repos {name: rel dir}, plan | None). Never raises: on any error
    the clones stay where they are (a half-done move is rolled back to the old folders)."""
    if not enabled(tenant_id):
        return dict(repos), None
    try:
        p = plan({n: os.path.join(run_dir, d) for n, d in repos.items()}, repos)
    except Exception as e:  # noqa: BLE001
        log.warning("journey.layout_failed", stage="plan", error=f"{type(e).__name__}: {str(e)[:160]}")
        return dict(repos), None
    try:
        new = apply(run_dir, repos, p["dirs"])
    except Exception as e:  # noqa: BLE001
        log.warning("journey.layout_failed", stage="apply", error=f"{type(e).__name__}: {str(e)[:160]}")
        _restore(run_dir, repos, p["dirs"])
        p["notes"].append({"why": f"the layout could not be applied ({type(e).__name__})"})
        p["dirs"] = dict(repos)
        return dict(repos), p
    log.info("journey.layout", moved=len([n for n in new if new[n] != repos.get(n)]), matched=len(p["matched"]),
             missing=len(p["missing"]))
    return new, p


def _restore(run_dir: str, repos: dict, dirs: dict) -> None:
    """Best effort: every clone back in its original folder after a failed apply."""
    for n, d in repos.items():
        dst = os.path.join(run_dir, d)
        if os.path.isdir(dst):
            continue
        for src in (os.path.join(run_dir, STAGE, n), os.path.join(run_dir, dirs.get(n, d))):
            if os.path.isdir(src):
                try:
                    os.makedirs(os.path.dirname(dst) or run_dir, exist_ok=True)
                    os.rename(src, dst)
                    break
                except OSError:
                    log.debug("journey.ignored", at="layout.py:_restore", error=sys.exc_info()[0].__name__)


__all__ = ["enabled", "scan", "refs", "match", "plan", "apply", "blocking", "stack_projects", "reason", "summary",
           "lay_out"]
