"""initiatives/design_check.py — after every UI step: does it LOOK like the parent product?

Owner audit 2026-10-29 (Acme Funnels forensics §2.6, §4): our own funnelsfront#7
copied tokens.css but not src/design-system/admin-colors.generated.css; with
data-platform="dashboard" every dsButton variant reads --color-action-*, defined ONLY
there — every button rendered as bare text (background rgba(0,0,0,0)). Pages had no
app shell, raw <input>/<select>/<textarea>, an invented dialog shell, and the English
label "Create funnel" on an Arabic product. Its own checks (ng build + 24 tests) were
green.

For a step that builds UI in a project with an active design-system decision, at the
step's finish (initiatives/constraints.py → durable job initiative.design_check):

  STATIC  (the front repo at the PR head, the PR's touched files)
    stylesheets   every DS stylesheet the PARENT loads (design_sources: tokens +
                  generated colours, from its angular.json / entry) is loaded here too
    components    the parent's shared components are used instead of hand-rolled
                  equivalents: raw form fields (app-form-field), dialog markup
                  (app-modal), raw <button> (dsButton), bare <h1> (app-page-header)
    shell         the parent has an app shell (header / sidebar) → this app has one
    i18n          an Arabic product shows no English UI strings
    rtl / font    <html lang dir> and the font family match the parent
  RUNTIME (the goal-run stack runner, front only, a catch-all API mock; headless
           Chromium — services/browser/goal_flow.py DESIGN_PROBE — every route)
    buttons not browser-default / transparent (computed background + border), the
    design tokens actually defined (--color-action-primary-bg …), the shell visible,
    no English text visible, dir / lang / font; one screenshot per page.

Failing → the step is NOT done ('blocked', its PR kept) + ONE owner card (spec_fix)
with the violations and the screenshot links. Not runnable → static result only,
said plainly («ما قدرنا نشغّل الواجهة — الفحص الثابت بس»), never ✅.
(The optional side-by-side vision comparison with the parent's page is not built.)

(env, default on). PURE checks are unit-tested.
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

JOB = "initiative.design_check"
EVENT = "design_check"
MAX_PAGES = 6
ALLOWED_LATIN = re.compile(r"^(ai|api|url|id|ok|pdf|seo|faq|cta|magic block|ai service|"
                           r"acme|readex pro|[A-Z0-9_]{2,6}|\{\{.*\}\}|https?://\S+|\S+@\S+)$",
                           re.I)


def enabled() -> bool:
    return True


def _v(check: str, en: str, ar: str, evidence: Iterable[str] = ()) -> dict:
    return {"check": check, "en": en, "ar": ar, "evidence": [e[:300] for e in evidence][:8]}


# ── STATIC (PURE) ────────────────────────────────────────────────────────

_TPL_INLINE = re.compile(r"template\s*:\s*\x60(.*?)\x60", re.S)
_DIALOG = re.compile(r"(role=\"dialog\"|<dialog\b|class=\"[^\"]*\b(dialog|modal)[\w-]*|"
                     r"<app-custom-dialog-shell|custom-dialog-shell|cdk-overlay)", re.I)
_RAW_FIELD = re.compile(r"<(input|select|textarea)\b(?![^>]*type=\"(hidden|checkbox|radio|file)\")",
                        re.I)
_RAW_BUTTON = re.compile(r"<button\b(?![^>]*\bdsButton\b)", re.I)
_TEXT_NODE = re.compile(r">([^<>{}]*[A-Za-z][^<>{}]*)<")
_TEXT_ATTR = re.compile(r"\b(placeholder|title|aria-label|label|alt)=\"([^\"{}]*[A-Za-z][^\"{}]*)\"")
_TS_LABEL = re.compile(r"\b(label|title|text|placeholder|heading|message)\s*[:=]\s*['\"]"
                       r"([^'\"]*[A-Za-z]{3,}[^'\"]*)['\"]")


def templates(files: dict) -> dict:
    """{path: template text} — .html files + inline Angular templates. PURE."""
    out = {}
    for p, txt in (files or {}).items():
        if re.search(r"\.(spec|test)\.", p):
            continue
        if p.endswith(".html") and not p.endswith("index.html"):
            out[p] = txt or ""
        elif p.endswith((".ts", ".tsx", ".jsx")):
            inl = " ".join(_TPL_INLINE.findall(txt or ""))
            if p.endswith((".tsx", ".jsx")):
                inl = txt or ""
            if inl.strip():
                out[p] = inl
    return out


def loaded_styles(files: dict) -> list:
    from initiatives import design_sources as ds  # noqa: PLC0415
    styles = ds.angular_styles(files.get("angular.json") or "") or ds.entry_imports(files)
    imported = []
    for s in styles:
        txt = files.get(s) or ""
        imported += re.findall(r"@(?:import|use)\s+['\"]([^'\"]+)['\"]", txt)
    return styles + imported


def english_strings(tpls: dict, files: dict) -> list:
    """Latin-letter UI strings (text nodes, labels, placeholders) — brand names,
    codes and bindings excluded. PURE."""
    out = []
    for p, t in tpls.items():
        for m in _TEXT_NODE.finditer(t):
            s = re.sub(r"\s+", " ", m.group(1)).strip()
            if s and re.search(r"[A-Za-z]{3,}", s) and not ALLOWED_LATIN.match(s) and \
                    not re.search(r"[\u0600-\u06ff]", s):
                out.append(f"{p}: «{s[:60]}»")
        for m in _TEXT_ATTR.finditer(t):
            s = m.group(2).strip()
            if not ALLOWED_LATIN.match(s) and not re.search(r"[\u0600-\u06ff]", s):
                out.append(f"{p}: {m.group(1)}=«{s[:60]}»")
    return list(dict.fromkeys(out))


def static_problems(files: dict, parent: dict, *, arabic: bool = True,
                    touched: Optional[Iterable[str]] = None) -> list:
    """The front repo (path → text) vs the parent's resolved design system. touched =
    the PR's files (components / i18n checks only there); stylesheets / shell / rtl
    are app-level. PURE."""
    if not parent:
        return []
    out = []
    tpls = templates(files)
    if touched is not None:
        tset = set(touched)
        tpls = {p: t for p, t in tpls.items() if p in tset}
    loaded = {os.path.basename(s) for s in loaded_styles(files)}
    need = [s for s in (parent.get("tokens") or []) if not os.path.basename(s).startswith("_")]
    need += parent.get("generated") or []
    missing = [s for s in dict.fromkeys(need) if os.path.basename(s) not in loaded]
    if missing:
        impact_en, impact_ar = "", ""
        if any(s in (parent.get("generated") or []) for s in missing) and parent.get("root_attr"):
            impact_en = (f" — with {parent['root_attr']} the components read colours defined ONLY "
                         "there (every dsButton loses its colours)")
            impact_ar = (f" — مع {parent['root_attr']} المكوّنات بتقرأ ألوان معرّفة بس بهالملف "
                         "(كل الأزرار بتطلع بلا لون)")
        out.append(_v("stylesheets",
                      f"{parent['repo']} loads {', '.join(os.path.basename(s) for s in missing)} "
                      f"but this app does not{impact_en}",
                      f"{parent['repo']} بيحمّل {', '.join(os.path.basename(s) for s in missing)} "
                      f"وهالتطبيق لا{impact_ar}", missing))
    sel = set(parent.get("selectors") or [])
    fields = [p for p, t in tpls.items() if _RAW_FIELD.search(t) and "app-form-field" not in t]
    if fields and "app-form-field" in sel:
        out.append(_v("components", "raw <input>/<select>/<textarea> instead of the parent's "
                      "app-form-field", "حقول خام (input/select/textarea) بدل app-form-field "
                      "تبع المنتج", fields))
    dialogs = [p for p, t in tpls.items() if _DIALOG.search(t) and "<app-modal" not in t]
    dialogs += [p for p in (files or {}) if re.search(r"dialog-shell|custom-dialog", p) and
                (touched is None or p in set(touched))]
    if dialogs and "app-modal" in sel:
        out.append(_v("components", "hand-rolled dialogs instead of the parent's app-modal",
                      "نوافذ (dialogs) مصنوعة يدوياً بدل app-modal تبع المنتج",
                      list(dict.fromkeys(dialogs))))
    buttons = [p for p, t in tpls.items() if _RAW_BUTTON.search(t)]
    if buttons and "dsButton" in sel:
        out.append(_v("components", "raw <button> without dsButton",
                      "أزرار خام بدون dsButton", buttons))
    h1 = [p for p, t in tpls.items() if re.search(r"<h1\b", t) and "app-page-header" not in t]
    if h1 and "app-page-header" in sel:
        out.append(_v("components", "a bare <h1> page title instead of app-page-header",
                      "عنوان صفحة <h1> خام بدل app-page-header", h1))
    if parent.get("shell"):
        from initiatives import design_sources as ds  # noqa: PLC0415
        # the FRAME lives in the root component (or a routed layout) — a page's own
        # <header> is not an app shell
        root_tpl = " ".join(t for p, t in templates(files).items()
                            if re.search(r"(^|/)src/app/app(\.component)?\.(ts|html)$", p))
        own_shell = [p for p in files if ds._SHELL.search(p) and not ds._NOT_SHELL.search(p)]
        if not own_shell and not re.search(r"<(header|nav|aside)\b|sidebar|app-header|"
                                           r"app-nav-header|app-shell|app-layout", root_tpl, re.I):
            out.append(_v("shell", f"no app shell (header / sidebar) — {parent['repo']} has one: "
                          + ", ".join(os.path.basename(s) for s in parent["shell"][:3]),
                          f"ما في هيكل تطبيق (هيدر/سايدبار) — {parent['repo']} عندو: "
                          + ", ".join(os.path.basename(s) for s in parent["shell"][:3]),
                          parent["shell"][:3]))
    if arabic:
        eng = english_strings(tpls, files)
        if eng:
            out.append(_v("i18n", "English UI text on an Arabic product",
                          "نصوص إنجليزية بواجهة منتج عربي", eng))
    from initiatives import design_sources as ds  # noqa: PLC0415
    hf = ds.html_facts(files.get("src/index.html") or files.get("index.html") or "")
    bad = []
    if parent.get("dir") and hf["dir"] != parent["dir"]:
        bad.append(f"dir={hf['dir'] or '∅'} (parent {parent['dir']})")
    if parent.get("lang") and hf["lang"] != parent["lang"]:
        bad.append(f"lang={hf['lang'] or '∅'} (parent {parent['lang']})")
    if parent.get("font") and parent["font"].lower() not in " ".join(
            (files.get(p) or "") for p in files if p.endswith(("index.html", ".scss", ".css"))
    ).lower().replace("+", " "):
        bad.append(f"font {parent['font']} not loaded")
    if bad:
        out.append(_v("rtl_font", "direction / language / font differ from the parent: "
                      + "; ".join(bad), "الاتجاه / اللغة / الخط غير متل المنتج: " + "؛ ".join(bad),
                      bad))
    return out


# ── RUNTIME (PURE) ───────────────────────────────────────────────────────

_TRANSPARENT = ("rgba(0, 0, 0, 0)", "transparent")
_UA_BUTTON_BG = ("rgb(239, 239, 239)", "rgb(240, 240, 240)", "buttonface")


def unstyled(b: dict, body_color: str = "") -> bool:
    """A button the browser drew: the user-agent grey, or no fill + no border + the plain
    text colour (a ghost / link variant keeps its brand colour — not flagged). PURE."""
    bg = (b.get("bg") or "").strip()
    border = b.get("border") or ""
    no_border = border.startswith("0px") or " none " in f" {border} " or "rgba(0, 0, 0, 0)" in border
    plain = not body_color or (b.get("color") or "").strip() == body_color.strip()
    return (bg in _TRANSPARENT and no_border and plain) or bg in _UA_BUTTON_BG


def runtime_problems(pages: list, parent: dict, *, arabic: bool = True,
                     vars_needed: Iterable[str] = ()) -> list:
    """From goal_flow pages[].design. PURE."""
    out = []
    bare, missing_vars, no_tokens, no_shell, eng, wrong = [], set(), [], [], [], []
    for pg in pages or []:
        d = pg.get("design") or {}
        if not d or d.get("error"):
            continue
        path = pg.get("path") or "/"
        bb = [b for b in d.get("buttons") or [] if unstyled(b, d.get("bodyColor") or "")]
        if bb:
            bare.append(f"{path}: {len(bb)}/{len(d.get('buttons') or [])} button(s) unstyled — "
                        f"e.g. «{bb[0].get('text') or '?'}» background {bb[0].get('bg')}, "
                        f"border {bb[0].get('border')}")
        for v in vars_needed or ():
            if not (d.get("vars") or {}).get(v):
                missing_vars.add(v)
        if not d.get("dsVars"):
            no_tokens.append(path)
        sh = d.get("shell") or {}
        if parent.get("shell") and not (sh.get("header") or sh.get("nav") or sh.get("parent")):
            no_shell.append(path)
        if arabic:
            eng += [f"{path}: «{t}»" for t in d.get("latin") or [] if not ALLOWED_LATIN.match(t)]
        if parent.get("dir") and (d.get("dir") or "") != parent["dir"]:
            wrong.append(f"{path}: dir={d.get('dir')}")
        if parent.get("font") and parent["font"].lower() not in (d.get("bodyFont") or "").lower():
            wrong.append(f"{path}: font {d.get('bodyFont')}")
    if bare:
        ev = bare + ([f"undefined on the page: {', '.join(sorted(missing_vars))}"]
                     if missing_vars else [])
        out.append(_v("rendered_buttons", "buttons render unstyled (browser default / transparent)",
                      "الأزرار طالعة بلا تنسيق (شكل المتصفح الافتراضي / شفافة)", ev))
    elif missing_vars:
        out.append(_v("rendered_tokens", "design tokens the components need are undefined: "
                      + ", ".join(sorted(missing_vars)), "توكنز التصميم اللي بتحتاجها المكوّنات "
                      "مش معرّفة: " + ", ".join(sorted(missing_vars)), sorted(missing_vars)))
    if no_tokens:
        out.append(_v("rendered_tokens", "no design-system stylesheet is loaded on the page",
                      "ما في ولا ملف نظام تصميم محمّل بالصفحة", no_tokens))
    if no_shell:
        out.append(_v("rendered_shell", "no app shell (header / sidebar) on the page",
                      "ما في هيدر/سايدبار التطبيق بالصفحة", no_shell))
    if eng:
        out.append(_v("rendered_i18n", "English text visible on an Arabic page",
                      "نص إنجليزي ظاهر بصفحة عربية", list(dict.fromkeys(eng))))
    if wrong:
        out.append(_v("rendered_rtl_font", "direction / font differ from the parent",
                      "الاتجاه / الخط غير متل المنتج", wrong))
    return out


def needed_vars(parent_files: dict, parent: dict) -> list:
    """CSS custom properties defined ONLY in the parent's generated colour files that the
    shared components read (e.g. --color-action-primary-bg). PURE."""
    out = []
    for g in parent.get("generated") or []:
        out += re.findall(r"(--color-action-[a-z0-9-]+-bg)\s*:", parent_files.get(g) or "")
    return list(dict.fromkeys(out))[:4] or ["--color-action-primary-bg"]


def card(title: str, violations: list, shots: list, *, ran: bool, lang: str) -> tuple:
    """(en, ar) of the owner card. PURE."""
    def body(ar: bool) -> list:
        out = []
        for v in violations[:7]:
            out.append(f"• {v['ar'] if ar else v['en']}")
            out += [f"   – {e[:200]}" for e in v["evidence"][:2]]
        if shots:
            out.append(("📸 الصور: " if ar else "📸 Screenshots: ") + " ".join(shots[:4]))
        if not ran:
            out.append("ما قدر Squad يشغّل الواجهة — هاد الفحص الثابت بس." if ar else
                       "The UI could not be run — this is the static check only.")
        return out
    en = "\n".join([f"🎨 The step «{title}» is NOT done — it doesn't look like the parent product:"]
                   + body(False) + ["💡 My recommendation: 🔧 Fix it. ✅ Accept as is = your "
                                    "explicit exception. ✏️ Change = tell me what to do."])
    ar = "\n".join([f"🎨 الخطوة «{title}» ما خلصت — شكلها مش متل المنتج:"] + body(True)
                   + ["💡 توصيتي: 🔧 صلّحها. ✅ مقبولة هيك = استثناء صريح منك. ✏️ تعديل = قلّي شو "
                      "نعمل."])
    return en, ar


# ── run (prod) ───────────────────────────────────────────────────────────

def read_tree(root: str, limit: int = 4000) -> dict:
    out = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ("node_modules", ".git", "dist", ".angular")]
        for fn in fns:
            if not re.search(r"\.(html|ts|tsx|jsx|scss|css|json|js)$", fn):
                continue
            p = os.path.join(dp, fn)
            try:
                with open(p, encoding="utf-8", errors="ignore") as f:
                    out[os.path.relpath(p, root)] = f.read(200_000)
            except OSError as e:
                log.debug("design_check_read_failed", error=type(e).__name__)
            if len(out) >= limit:
                return out
    return out


def front_only_plan(run_dir: str, rel: str, *, host: str, base_port: int, parent: dict,
                    vars_needed: list) -> dict:
    """The stack_runner plan for the front alone: a catch-all API mock (lists come back
    empty, CORS open), the token injected the way the app stores it. Raises
    ValueError when the front is not runnable."""
    from v2.goal_run import stack  # noqa: PLC0415
    fdir = os.path.join(run_dir, rel)
    cls = stack.classify(fdir)
    if cls.get("kind") != "front":
        raise ValueError(f"not a runnable front ({cls.get('framework') or cls.get('kind')})")
    mock, front = base_port, base_port + 2
    api = f"http://{host}:{mock}"
    fp = stack.front_plan(fdir, cls["framework"], api)
    storage = stack.token_storage(fdir)
    tok = stack.mint_jwt(os.urandom(16).hex(), {"academyId": "1"})
    return {"stack": {"mock": {"port": mock, "routes": [], "catch_all": True}, "back": None,
                      "front": {"dir": rel, "port": front, **fp}, "hold_s": 600},
            "flow": {"front_url": f"http://{host}:{front}", "api_url": api,
                     "pages": stack.front_routes(fdir, limit=MAX_PAGES), "probes": [],
                     "storage": ({**storage, "value": tok} if storage else None),
                     "design": {"vars": vars_needed, "shell": parent.get("shell_selectors") or []}}}


async def run_runtime(run_dir: str, rel: str, parent: dict, vars_needed: list, *,
                      runner=None, base_port: Optional[int] = None) -> dict:
    """Build + serve the front, drive the browser with the design probe. {ok, pages,
    error}. Never raises."""
    import asyncio  # noqa: PLC0415
    import json  # noqa: PLC0415
    import random  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    import time  # noqa: PLC0415

    from initiatives import goal_run  # noqa: PLC0415
    runner = runner or goal_run.SandboxRunner()
    try:
        plan = front_only_plan(run_dir, rel, host=runner.host,
                               base_port=base_port or random.randrange(47600, 47990, 3),
                               parent=parent, vars_needed=vars_needed)
    except ValueError as e:
        log.info("design_check_front_not_runnable", reason=str(e)[:200])
        return {"ok": False, "error": str(e), "pages": []}
    with open(os.path.join(run_dir, "plan.json"), "w") as f:
        json.dump(plan["stack"], f)
    here = os.path.dirname(os.path.abspath(__file__))
    shutil.copy(os.path.join(here, "..", "v2", "goal_run", "stack_runner.py"),
                os.path.join(run_dir, "stack_runner.py"))
    for n in ("ready.json", "done"):
        if os.path.exists(os.path.join(run_dir, n)):
            os.remove(os.path.join(run_dir, n))
    handle = await runner.start_stack(run_dir)
    ready: dict = {}
    end = time.time() + 1500
    while time.time() < end:
        p = os.path.join(run_dir, "ready.json")
        if os.path.exists(p):
            with open(p) as f:
                ready = json.load(f)
            break
        await asyncio.sleep(3)
    flow = None
    try:
        if ready.get("ok"):
            flow = await runner.flow(plan["flow"])
    except Exception as e:  # noqa: BLE001
        log.warning("design_check_browser_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        ready = {"ok": False, "error": f"browser: {type(e).__name__}: {str(e)[:200]}"}
    finally:
        open(os.path.join(run_dir, "done"), "w").close()
        await runner.wait_stack(handle, 60)
    if not ready.get("ok"):
        return {"ok": False, "error": str(ready.get("error") or "the front did not start")[:300],
                "phase": ready.get("phase"), "pages": []}
    return {"ok": True, "pages": (flow or {}).get("pages") or []}


def save_shots(run_dir: str, pages: list) -> list:
    import base64  # noqa: PLC0415
    d = os.path.join(run_dir, "shots")
    os.makedirs(d, exist_ok=True)
    out = []
    for i, pg in enumerate(pages or []):
        if pg.get("screenshot_b64"):
            name = f"{i + 1:02d}{re.sub(r'[^A-Za-z0-9]+', '_', pg.get('path') or '').rstrip('_') or '_home'}.png"
            with open(os.path.join(d, name), "wb") as f:
                f.write(base64.b64decode(pg["screenshot_b64"]))
            out.append({"path": pg.get("path"), "file": os.path.join(d, name)})
    return out


async def check_step(tenant_id: str, ini: dict, es: dict, parent_srcs: list, *,
                     runner=None) -> dict:
    """Clone the step's front PR head, run the static + runtime checks. Record:
    {ok, ran, violations, shots, error}. Never raises."""
    import asyncio  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    import time  # noqa: PLC0415

    from initiatives import goal_run  # noqa: PLC0415
    rec: dict = {"epic_spec": int(es.get("id") or 0), "ran": False, "violations": [],
                 "shots": [], "at": time.time()}
    if not parent_srcs:
        rec.update(ok=True, skipped="no parent design system resolved")
        return rec
    parent = parent_srcs[0]
    rid = f"ds-{ini.get('id')}-es{es.get('id')}-{int(time.time())}"
    run_dir = os.path.join(goal_run.runs_root(), rid)
    try:
        url = next((u for u in es.get("pr_urls") or [] if "/pull/" in u), "")
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", url)
        if not m:
            rec.update(ok=True, skipped="no PR")
            return rec
        full, num = m.group(1), m.group(2)
        from initiatives import constraints  # noqa: PLC0415
        changes = await asyncio.to_thread(constraints.pr_changes, tenant_id, url) or []
        touched = [c["filename"] for c in changes]
        head = await asyncio.to_thread(_pr_head, tenant_id, full, num)
        os.makedirs(run_dir, exist_ok=True)
        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        tok = _token_for(full) or ""
        if not head:
            from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
            head = await aresolve_clone_branch(full, None, token=tok or None, site="design_check")
        await asyncio.to_thread(goal_run._clone, full, head, os.path.join(run_dir, "front"), tok)
        files = await asyncio.to_thread(read_tree, os.path.join(run_dir, "front"))
        arabic = (parent.get("lang") or "").startswith("ar")
        viol = static_problems(files, parent, arabic=arabic, touched=touched)
        rt = await run_runtime(run_dir, "front", parent, parent.get("vars_needed") or
                               ["--color-action-primary-bg"], runner=runner)
        rec["ran"] = bool(rt.get("ok"))
        if rt.get("ok"):
            viol += runtime_problems(rt["pages"], parent, arabic=arabic,
                                     vars_needed=parent.get("vars_needed") or [])
            shots = save_shots(run_dir, rt["pages"])
            r2 = {"shots": shots}
            await asyncio.to_thread(goal_run._upload_shots, r2, f"goal-runs/{rid}")
            rec["shots"] = [s.get("url") or s.get("link") or "" for s in r2.get("shots") or []]
        else:
            rec["error"] = rt.get("error")
        rec.update(violations=viol, ok=not viol)
    except Exception as e:  # noqa: BLE001
        log.warning("design_check_failed", epic_spec=es.get("id"), error=f"{type(e).__name__}: "
                    f"{str(e)[:300]}")
        rec.update(ok=False, error=f"{type(e).__name__}: {str(e)[:300]}")
    finally:
        shutil.rmtree(os.path.join(run_dir, "front"), ignore_errors=True)   # customer code copy
    return rec


async def run_job(job: dict, ctx) -> None:
    """Durable job initiative.design_check: one finished UI step → static + runtime
    check → epic event 'design_check' (merge_sync waits for it) → violations = the step
    is NOT done + ONE owner card with the screenshots. Never raises."""
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    tid, iid, es_id = p.get("tenant_id") or "", p.get("initiative_id") or "", int(
        p.get("epic_spec") or 0)
    try:
        from initiatives import (  # noqa: PLC0415
            constraints,
            design_inherit,
            design_sources,
            plan_store,
            store,  # noqa: PLC0415
        )
        ini = store.get(tid, iid) or {}
        es = plan_store.epic_spec(tid, es_id) or {}
        if not ini or not es or es.get("status") != "pr_open":
            log.info("design_check_skipped", epic_spec=es_id, status=es.get("status"))
            return
        from initiatives.merge_sync import _urls  # noqa: PLC0415
        es["pr_urls"] = _urls(es.get("pr_urls"))
        req = design_inherit.requirement(tid, iid)
        srcs = design_sources.resolve_for(tid, iid, req, ini=ini)
        rec = await check_step(tid, ini, es, srcs)
        plan_store.event(es["epic_id"], EVENT, {
            "epic_spec": es_id, "prs": sorted(es.get("pr_urls") or []), "ok": rec.get("ok"),
            "ran": rec.get("ran"), "violations": rec.get("violations") or [],
            "shots": rec.get("shots") or [], "error": rec.get("error"),
            "parent": (srcs[0]["repo"] if srcs else None)})
        log.info("design_check_done", initiative_id=iid, epic_spec=es_id, ok=rec.get("ok"),
                 ran=rec.get("ran"), violations=len(rec.get("violations") or []))
        if rec.get("violations"):
            from initiatives.architecture import project_lang  # noqa: PLC0415
            en, ar = card(str(es.get("title") or ""), rec["violations"], rec.get("shots") or [],
                          ran=bool(rec.get("ran")), lang=project_lang(ini))
            viol = [{"id": 0, "kind": "design_check", "check": v["check"], "label": v["en"][:80],
                     "label_ar": v["ar"][:80], "text": v["en"][:200], "evidence": v["evidence"]}
                    for v in rec["violations"]]
            await constraints.block_step(tid, ini, es, viol, en, ar,
                                         extra={"design_shots": rec.get("shots") or []})
    except Exception as e:  # noqa: BLE001
        log.warning("design_check_job_failed", epic_spec=es_id, error=f"{type(e).__name__}: "
                    f"{str(e)[:300]}")
        try:    # recorded (not verified) — a merge never waits forever on a crashed check
            from initiatives import plan_store  # noqa: PLC0415
            from initiatives.merge_sync import _urls  # noqa: PLC0415
            es = plan_store.epic_spec(tid, es_id) or {}
            if es.get("epic_id"):
                plan_store.event(es["epic_id"], EVENT, {
                    "epic_spec": es_id, "prs": sorted(_urls(es.get("pr_urls"))), "ok": None,
                    "ran": False, "violations": [], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        except Exception as e2:  # noqa: BLE001
            log.warning("design_check_record_failed", epic_spec=es_id, error=str(e2)[:200])


def _pr_head(tenant_id: str, full: str, num: str) -> str:
    try:
        from identity.github_token import get_github_token  # noqa: PLC0415
        from initiatives.inventory_signals import _gh_get  # noqa: PLC0415
        r = _gh_get(f"https://api.github.com/repos/{full}/pulls/{num}",
                    get_github_token(tenant_id, full) or "", {})
        return ((r.json() or {}).get("head") or {}).get("ref") or "" if r.status_code == 200 else ""
    except Exception as e:  # noqa: BLE001
        log.info("design_check_pr_head_failed", error=str(e)[:200])
        return ""
