"""initiatives/dead_conventions.py — PURE helpers of the goal-end dead-code check
(initiatives/step_bounds.dead_code) and the goal card's dead-file list. Split out of
step_bounds.py on 2026-11-02 (god-module ratchet)."""
from __future__ import annotations

import re

DEAD_MARK = "🪦"   # the dead-file list on the goal card (cards.build adds 🗑️ / 📌)


def max_dead_lines() -> int:
    from initiatives.step_bounds import max_dead_lines as m  # noqa: PLC0415
    return m()


# 2026-11-02 (owner, Alex — Acme goal 1, decision 417: "158 dead lines"): framework-
# convention code is used without anyone naming its class — ASP.NET controllers / Razor
# pages (routed), MediatR handlers + FluentValidation validators (the request is sent /
# validated; assembly scan), EF IEntityTypeConfiguration (ApplyConfigurationsFromAssembly),
# classes registered by assembly scanning (Scrutor / Autofac / AutoMapper), Angular
# components / directives / pipes (selector in a template, class in routes / modules /
# standalone imports). Templates (.html / .cshtml / .razor) and .json configs count as
# references too. Only file paths, type names and whether they are referenced are read.
REF_EXT = (".html", ".cshtml", ".razor", ".json")
_CS_ROUTED_RX = re.compile(r"\[ApiController\b|\[Route\(|\[Http(?:Get|Post|Put|Patch|Delete)\b|"
                           r":\s*(?:Controller|ControllerBase|PageModel|ComponentBase|Hub)\b")
_CS_CONVENTION_RX = re.compile(r"\b(IRequestHandler|INotificationHandler|IStreamRequestHandler|"
                               r"AbstractValidator|IValidator|IEntityTypeConfiguration|IConsumer|"
                               r"IPipelineBehavior)\s*<\s*([A-Z]\w*)")
_SCAN_RX = re.compile(r"\.Scan\s*\(|\bAddClasses\s*\(|\bRegisterAssemblyTypes\s*\(|"
                      r"\bAsImplementedInterfaces\s*\(|RegisterServicesFromAssembl|"
                      r"AddValidatorsFromAssembl|ApplyConfigurationsFromAssembly|\bAddAutoMapper\s*\(|"
                      r"\bAddMediatR\s*\(")
_CS_BASES_RX = re.compile(r"\b(?:class|record)\s+[A-Z]\w*(?:<[^>{]*>)?(?:\s*\([^)]*\))?\s*:\s*([^{\n]+)")
_FRAMEWORK_IFACES = {"IDisposable", "IAsyncDisposable", "IEquatable", "IComparable", "IEnumerable",
                     "ICloneable", "IRequest", "INotification"}
_NG_DECOR_RX = re.compile(r"@(Component|Directive|Pipe)\s*\(\s*\{(.*?)\}\s*\)", re.S)
_NG_SELECTOR_RX = re.compile(r"\bselector\s*:\s*['\"\x60]([^'\"\x60]+)")
_NG_PIPE_RX = re.compile(r"\bname\s*:\s*['\"\x60]([\w-]+)")


def _declares(text: str, name: str) -> bool:
    return bool(re.search(r"\b(?:class|record|interface|enum|struct)\s+" + re.escape(name) + r"\b",
                          text or ""))


def _used_outside_decl(name: str, others: dict) -> bool:
    rx = re.compile(r"\b" + re.escape(name) + r"\b")
    return any(rx.search(t or "") and not _declares(t, name) for t in others.values())


def _ng_rx(kind: str, inner: str):
    if kind == "Pipe":
        m = _NG_PIPE_RX.search(inner)
        return re.compile(r"\|\s*" + re.escape(m.group(1)) + r"\b") if m else None
    m = _NG_SELECTOR_RX.search(inner)
    alts = []
    for sel in (m.group(1).split(",") if m else []):
        sel = sel.strip()
        if re.fullmatch(r"[a-zA-Z][\w-]*", sel):
            alts.append(r"<" + re.escape(sel) + r"(?=[\s/>])")
        else:
            alts += [r"(?<![\w-])" + re.escape(a) + r"(?![\w-])"
                     for a in re.findall(r"\[([\w-]+)\]", sel)]
    return re.compile("|".join(alts)) if alts else None


def convention_use(path: str, body: str, others: dict) -> str:
    """PURE. Why a file that nobody names is still used by framework convention ('' = it
    isn't). others: path -> text of the OTHER live non-test files (sources, templates, json)."""
    b = body or ""
    if path.endswith(".cs"):
        if _CS_ROUTED_RX.search(b):
            return "routed by the framework (controller / page / hub)"
        scan = any(_SCAN_RX.search(t or "") for t in others.values())
        for iface, arg in _CS_CONVENTION_RX.findall(b):
            if iface == "IEntityTypeConfiguration" and scan:
                return f"EF configuration for {arg} (applied by assembly scan)"
            if _used_outside_decl(arg, others):
                return f"{iface} for {arg}, which is used"
        if scan:
            if re.search(r":\s*Profile\b", b):
                return "AutoMapper profile (assembly scan)"
            for m in _CS_BASES_RX.finditer(b):
                for n in re.findall(r"\b(I[A-Z]\w*)", m.group(1)):
                    if n not in _FRAMEWORK_IFACES and _used_outside_decl(n, others):
                        return f"registered by assembly scan as {n}"
        return ""
    if path.endswith((".ts", ".js", ".tsx", ".jsx")):
        for kind, inner in _NG_DECOR_RX.findall(b):
            rx = _ng_rx(kind, inner)
            hit = next((q for q, t in others.items() if rx is not None and rx.search(t or "")), "")
            if hit:
                return f"Angular {kind.lower()} used in {hit.rsplit('/', 1)[-1]}"
    return ""


def blob_url(repo: str, path: str) -> str:
    return f"https://github.com/{repo}/blob/HEAD/{path}"


def why_text(why: str, ar: bool) -> str:
    if not ar:
        return why
    if why == "excluded from the build":
        return "مستثنى من البناء"
    if why == "marked obsolete":
        return "معلّم obsolete"
    if why.startswith("nothing references "):
        return "ما حدا بيستعمل " + why[len("nothing references "):] + " (غير الاختبارات)"
    return why


def dead_list_lines(rep: dict, lang: str = "ar", limit: int = 8) -> list:
    """The dead files on the goal card: path · lines · why + a link (2026-11-02 owner).
    Starts with DEAD_MARK — cards.build then adds 🗑️ احذفهم / 📌 مش ميت."""
    ar = (lang or "ar").startswith("ar")
    dead = rep.get("dead") or []
    if not dead:
        return []
    total = sum(int(d.get("lines") or 0) for d in dead)
    out = [f"{DEAD_MARK} كود ميت: {total} سطر بـ{len(dead)} ملف" if ar else
           f"{DEAD_MARK} dead code: {total} lines in {len(dead)} file(s)"]
    for d in dead[:limit]:
        rp = str(d.get("repo") or "").rsplit("/", 1)[-1]
        out.append(f"  • {rp}/{d['file']} · {d['lines']} " + ("سطر" if ar else "lines") + " · "
                   + why_text(str(d.get("why") or ""), ar))
        if d.get("repo"):
            out.append(f"    {blob_url(d['repo'], d['file'])}")
    if len(dead) > limit:
        out.append(f"  … +{len(dead) - limit}")
    out.append("🗑️ احذفهم = خطوة تنظيف بتحذفهم · 📌 مش ميت = ما بعدّه ميت بهالمشروع بعد هيك" if ar
               else "🗑️ Delete them = a cleanup step removes them · 📌 Not dead = never counted "
               "as dead in this project again")
    return out


def hygiene_lines(rep: dict, lang: str = "ar") -> str:
    from initiatives.step_bounds import hygiene_verdict  # noqa: PLC0415
    ar = (lang or "ar").startswith("ar")
    v = hygiene_verdict(rep)
    if v["ok"]:
        if rep.get("dead"):     # under the limit — still listed, the owner decides
            head = (("🧹 النظافة: ما في PR معلّق ولا عميل مكرر؛ الكود الميت تحت الحد "
                     f"({v['dead_lines']} ≤ {max_dead_lines()} سطر):") if ar else
                    ("🧹 Hygiene: no stray PRs or duplicate clients; dead code is under the "
                     f"limit ({v['dead_lines']} ≤ {max_dead_lines()} lines):"))
            return "\n".join([head] + dead_list_lines(rep, lang))
        return ("🧹 النظافة: ما في PR معلّق ولا كود ميت ولا عميل مكرر." if ar else
                "🧹 Hygiene: no stray PRs, no duplicate clients, no dead code.")
    lines = ["🧹 النظافة — الهدف مش خالص لحتى ننضّف:" if ar else
             "🧹 Hygiene — the goal is not done until this is cleaned up:"]
    for z in (rep.get("zombies") or [])[:6]:
        rp = str(z.get("repo") or "").rsplit("/", 1)[-1]
        lines.append(f"• PR {rp}#{z['number']} " + (
            "مفتوح ومش مربوط بخطوة شغّالة" if ar else "is open, not linked to a live step")
            + f" — {z['why']}")
    for d in (rep.get("duplicates") or [])[:3]:
        names = ", ".join(c["class"] + (" (obsolete)" if c["obsolete"] else "")
                          for c in d["clients"])
        lines.append(f"• {len(d['clients'])} عملاء لنفس النظام {d['system']}: {names}" if ar else
                     f"• {len(d['clients'])} clients for the same system {d['system']}: {names}")
    for u in (rep.get("unverified_deletes") or [])[:3]:
        lines.append(f"• خطوة الحذف «{u['title']}» ما انحذف فيها شي فعلياً" if ar else
                     f"• the delete step «{u['title']}» did not actually delete it")
    lines += dead_list_lines(rep, lang)
    return "\n".join(lines)
