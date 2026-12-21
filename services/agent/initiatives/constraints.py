"""initiatives/constraints.py — every binding decision is a machine-checkable
constraint, checked everywhere the work is shaped or finished.

Owner audit 2026-10-29 (Acme Funnels forensics §1.2 / §5.2): decision #151
«نظام التصميم يُنسخ من Main App وBackend V1» stayed ACTIVE for two days while goals
1–2 shipped Funnels Front pages with a placeholder stylesheet; #183 («no own
database»), #191 (V1 add-only, AI Project + Main App read-only) and #152 (academyId
on every request) were only prompt text. Nothing checked them when a step FINISHED.

  collect(tenant, iid)    the ACTIVE decisions → constraints (charter items, scope
                          rules, architecture answers, ♻️ reuse answers, the start
                          decisions of phase 2). Kinds (deterministic, EN + AR):
      design_system   UI steps carry the parent's design system (brief) and their
                      PR uses it (DS tokens / components in the added UI code)
      read_only       no step / PR in that repo
      add_only        steps there only ADD (a PR that deletes / rewrites existing
                      lines of that repo violates)
      no_storage      no table / migration / DbContext in that repo
      reuse_storage   no second table / migration / model for a ♻️ noun
      required_field  every API step mentions the field; a PR adding endpoints /
                      HTTP calls carries it
      language        a repo's decided language — no source files of another one
      capability / rule  phase-2 start decisions (start_check) — plan + split
      note            anything else: injected into every brief, listed on the plan
                      card as "not machine-checked" (honest, never ✓)
  plan_problems / spec_problems   plan validation, approve_plan, the check-in split
  brief_block(es)                 every step brief carries its constraints
  completion(es, changes)         the PR's real file changes vs the constraints;
                                  a violation → the step is NOT done (status
                                  'blocked', PR kept) + ONE owner card (🔧 fix /
                                  ✅ accept as an exception / ✏️ change)
  card_lines(plan)                on the plan card: which decisions each
                                  milestone satisfies (✓) / breaks (✗)

(env, default on). PURE functions are unit-tested; DB
and GitHub readers never raise.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EVENT = "constraints_checked"
SNAP_KEY = "constraint_hold"
MAX_PATCH = 400_000


def enabled() -> bool:
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── extraction (PURE) ────────────────────────────────────────────────────

_CLAUSE_RX = re.compile(r"[.·؛;\n|«»—]|،(?![^()]*\))")
_ADD_ONLY_RX = re.compile(
    r"(add[- ]only|additive( only)?|only add|additions? only|may add|allowed to add|"
    r"مسموح (ن|ي)?ضيف|نضيف (فيه|فيها)?.{0,60}\bبس\b|بس نضيف|إضافة فقط|اضافة فقط)", re.I)
_KEEP_EXISTING_RX = re.compile(r"(بدون ما (ن|ي)غيّر الموجود|بدون ما نغير الموجود|without chang\w* "
                               r"(the )?existing|never chang\w* (the )?existing|دون تغيير الموجود)",
                               re.I)
_NO_STORAGE_RX = re.compile(
    r"(no (own|separate|private|dedicated) (database|db)|no (new )?(tables?|migrations?)|"
    r"never (create|add) (a )?(table|migration|database)|ما إل[وه] قاعدة بيانات|ما الو قاعدة بيانات|"
    r"ما منعمل جداول|لا (نعمل|ننشئ|تنشئ) جداول|بدون (جداول|قاعدة بيانات)|never (a )?second table)",
    re.I)
# «FunnelsBack reaches the data through V1's API, no direct access to V1's DB» binds the
# SUBJECT (the first repo of the decision), never the repo whose DB is named
_NO_DIRECT_RX = re.compile(r"(بدون وصول مباشر|دون وصول مباشر|no direct (db|database) access|"
                           r"never (reads?|writes?|connects?) (to )?(the )?\w+ (db|database) directly)",
                           re.I)
_NEG_BEFORE_RX = re.compile(r"(\b(not|never|no|don'?t|do not|without|must not)\b|بدون|دون|\bما\b|"
                            r"\bلا\b|\bمش\b)\s*\S*\s*$", re.I)
_LANG_STOP_RX = re.compile(r"(\.\s|[·;؛«»/\n]|\(مش|\(not)", re.I)
_REQ_FIELD_RX = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]{2,40})\b\s*(?:حقل|field|claim|parameter|param|is)?\s*"
    r"(?:إلزامي|الزامي|ضروري|required|mandatory)", re.I)
_LANG_FAMILIES = {
    "csharp": (re.compile(r"(c#|\.net\b|asp\.net|dotnet)", re.I), {".cs", ".csproj"}),
    "typescript": (re.compile(r"(angular|typescript|\bts\b|nest(js)?)", re.I),
                   {".ts", ".html", ".scss", ".css"}),
    "python": (re.compile(r"(python|fastapi|django|flask)", re.I), {".py"}),
    "javascript": (re.compile(r"(node(\.js)?|express|javascript)", re.I), {".js", ".mjs", ".ts"}),
    "react": (re.compile(r"\breact\b", re.I), {".tsx", ".jsx", ".ts", ".js", ".css"}),
    "go": (re.compile(r"\bgo(lang)?\b", re.I), {".go"}),
    "java": (re.compile(r"\b(java|spring)\b", re.I), {".java", ".kt"}),
}
SOURCE_EXT = {".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".java", ".kt", ".rb",
              ".php"}
_NOT_A_FIELD = frozenset(("this", "that", "it", "is", "the", "field", "value", "which", "token"))


def _pos(text: str, name: str) -> int:
    low, toks = (text or "").lower(), (name or "").lower().split()
    forms = [" ".join(toks), " ".join(toks[-2:]), toks[-1] if toks else ""]
    hits = [low.find(f) for f in forms if f and low.find(f) >= 0]
    return min(hits) if hits else 10 ** 6


def _repos_in(text: str, names: Iterable[str]) -> list:
    """Repos the text names, in the order the text names them. PURE."""
    from initiatives import entities  # noqa: PLC0415
    return sorted([n for n in names if entities.repo_mentioned(text, n)],
                  key=lambda n: _pos(text, n))


def decision_text(row: dict) -> str:
    """The binding line of a decision row (architecture: the decided proposal /
    answer; others: the title). PURE."""
    if row.get("subject_kind") == "architecture":
        from initiatives import architecture  # noqa: PLC0415
        return architecture.decision_text(row)[2] or ""
    out = str(row.get("outcome") or "")
    if row.get("decision_type") == "scope_change" and out.startswith("answer: "):
        return out[len("answer: "):]
    return str(row.get("title") or "")


def from_rows(rows: list, repo_names: Iterable[str]) -> list:
    """ACTIVE decision rows → constraints. PURE."""
    from initiatives import design_inherit as di  # noqa: PLC0415
    names = list(repo_names)
    out: list = []
    for r in rows or []:
        key = str(r.get("subject_key") or "")
        if key.startswith(("plandiff:", "start:", "resume:")):
            continue        # the diff card / phase-2 start cards have their own binding
        if r.get("subject_kind") == "discovery":
            continue        # 2026-10-31: the Product Brief binds the plan itself (discovery.plan_block)
        if r.get("decision_type") not in ("charter_item", "scope_change", "technical_approach",
                                          "decision") and r.get("subject_kind") != "architecture":
            continue
        did, text = int(r.get("id") or 0), decision_text(r)
        if not text.strip():
            continue
        found: list = []
        snap = r.get("raci_snapshot") or {}
        arch = (snap.get("arch") or {}) if isinstance(snap, dict) else {}
        if arch.get("reuse") or key.rsplit(":", 1)[-1].startswith("reuse_"):
            noun = (arch.get("reuse") or {}).get("noun") or key.rsplit(":", 1)[-1][len("reuse_"):]
            choice = (arch.get("reuse") or {}).get("choice") or arch.get("choice") or ""
            if choice in ("reuse", "extend") or re.search(r"\breuse\b", text, re.I):
                found.append({"kind": "reuse_storage", "noun": noun})
        if di.DESIGN_DECISION_RX.search(text):
            found.append({"kind": "design_system", "sources": _repos_in(text, names)})
        from initiatives import entities  # noqa: PLC0415
        first = (_repos_in(text, names) or [""])[0]
        for cl in _CLAUSE_RX.split(text):
            if not cl.strip():
                continue
            rs = _repos_in(cl, names)
            if entities._READ_ONLY_RX.search(cl) and not _ADD_ONLY_RX.search(cl):
                found += [{"kind": "read_only", "repo": n} for n in rs]
            if _ADD_ONLY_RX.search(cl):
                found += [{"kind": "add_only", "repo": n} for n in rs]
            if _NO_STORAGE_RX.search(cl):
                found += [{"kind": "no_storage", "repo": n} for n in (rs[:1] or [first]) if n]
            elif _NO_DIRECT_RX.search(cl) and first:
                found.append({"kind": "no_storage", "repo": first})
        if _KEEP_EXISTING_RX.search(text) and not any(f["kind"] == "add_only" for f in found):
            found += [{"kind": "add_only", "repo": first}] if first else []
        m = _REQ_FIELD_RX.search(text)
        if m and m.group(1).lower() not in _NOT_A_FIELD:
            found.append({"kind": "required_field", "field": m.group(1)})
        if key.endswith("language_framework") or (arch.get("cat") == "language_framework"):
            for n in names:
                i = text.lower().find(n.lower())
                if i < 0:
                    continue
                seg = text[i + len(n):i + len(n) + 80]
                stop = _LANG_STOP_RX.search(seg)
                seg = seg[:stop.start()] if stop else seg
                fam = [f for f, (rx, _) in _LANG_FAMILIES.items() if rx.search(seg)]
                if fam:
                    found.append({"kind": "language", "repo": n, "family": fam[0]})
        seen = set()
        for f in found:
            sig = tuple(sorted((k, str(v)) for k, v in f.items()))
            if sig in seen:
                continue
            seen.add(sig)
            out.append({**f, "id": did, "text": text[:300]})
        if not found:
            out.append({"kind": "note", "id": did, "text": text[:300]})
    # a later read-only on the same repo loses to an explicit add-only / reverse
    add_only = {c["repo"] for c in out if c["kind"] == "add_only"}
    return [c for c in out if not (c["kind"] == "read_only" and c["repo"] in add_only)]


# ── plan / split / brief (PURE) ──────────────────────────────────────────

_API_RX = re.compile(r"(\b(endpoint|api|controller|route|client|http|get|post|put|patch|delete)\b|"
                     r"نهاية|نقطة|عميل|استدعاء)", re.I)
_CHANGE_EXISTING_RX = re.compile(r"(\b(modify|change|rewrite|refactor|rename|replace|remove|delete)"
                                 r"\b.{0,40}\b(existing|current)\b|تعديل الموجود|تغيير الموجود|"
                                 r"نغيّر الموجود|حذف الموجود|إعادة كتابة)", re.I)
_DS_BRIEF_RX = re.compile(r"(design[- ]?system|design tokens?|ds-[a-z]|dsButton|tokens\.css|"
                          r"admin-colors|نظام (ال)?تصميم|(the )?parent'?s? (look|design))", re.I)


def _txt(sp: dict) -> str:
    return f"{sp.get('title') or ''}\n{sp.get('brief') or ''}"


def _same(a: str, b: str) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower() and bool(a)


def applies(c: dict, sp: dict) -> bool:
    """Does constraint c concern step sp? PURE."""
    from initiatives import design_inherit as di  # noqa: PLC0415
    repo = sp.get("repo") or ""
    k = c["kind"]
    if k == "design_system":
        return di.is_ui_spec(repo, sp.get("title") or "", sp.get("brief") or "")
    if k in ("read_only", "add_only", "no_storage", "language"):
        return _same(repo, c.get("repo"))
    if k == "required_field":
        return bool(_API_RX.search(_txt(sp))) and not di.is_ui_spec(repo, sp.get("title") or "",
                                                                    sp.get("brief") or "")
    if k == "reuse_storage":
        from initiatives import entities  # noqa: PLC0415
        return entities.creates_storage(entities.spec_text(sp))
    return k == "note"


def spec_violation(c: dict, sp: dict) -> str:
    """'' = fine. PURE (plan / split / brief level)."""
    if not applies(c, sp):
        return ""
    from initiatives import entities  # noqa: PLC0415
    t, k, title = _txt(sp), c["kind"], sp.get("title")
    if k == "design_system" and not _DS_BRIEF_RX.search(t):
        return (f"'{title}' builds UI but its brief does not carry the design system the "
                f"decision-maker decided (#{c['id']}: «{c['text'][:120]}») — say which tokens / "
                "components of the parent product it uses")
    if k == "read_only":
        return (f"'{title}' changes {c['repo']}, which decision #{c['id']} keeps read-only")
    if k == "add_only" and any(not _NEG_BEFORE_RX.search(t[max(0, mm.start() - 24):mm.start()])
                               for mm in _CHANGE_EXISTING_RX.finditer(t)):
        return (f"'{title}' changes existing code in {c['repo']}, but decision #{c['id']} only "
                "allows ADDING there")
    if k == "no_storage" and entities.creates_storage(entities.spec_text(sp)):
        return (f"'{title}' creates storage in {c['repo']}, but decision #{c['id']} says it has "
                "no own database / tables")
    if k == "reuse_storage" and c.get("noun") and c["noun"] in entities.nouns(
            entities.spec_text(sp)):
        return (f"'{title}' creates a second table / model for '{c['noun']}' — decision "
                f"#{c['id']} reuses what exists")
    if k == "required_field" and c.get("field", "").lower() not in t.lower():
        return (f"'{title}' adds an API call / endpoint without {c['field']}, which decision "
                f"#{c['id']} makes required on every request")
    if k == "language":
        other = [f for f, (rx, _) in _LANG_FAMILIES.items()
                 if f != c["family"] and rx.search(t) and not
                 _LANG_FAMILIES[c["family"]][0].search(t)]
        if other:
            return (f"'{title}' uses {other[0]} in {c['repo']}, but decision #{c['id']} decided "
                    f"{c['family']} there")
    return ""


def checkable(c: dict) -> bool:
    return c["kind"] != "note"


def spec_problems(specs: list, cons: list, *, skip: Iterable[str] = ()) -> list:
    """skip = kinds the caller already checks (entities.decision_violations covers
    read-only repos and ♻️ storage at plan / split time)."""
    sk = set(skip or ())
    return [v for sp in specs or [] for c in cons or [] if checkable(c) and c["kind"] not in sk
            for v in [spec_violation(c, sp)] if v]


def plan_problems(plan: dict, cons: list, *, skip: Iterable[str] = ()) -> list:
    from initiatives import plan_diff  # noqa: PLC0415
    return spec_problems([sp for m in plan_diff.plan_milestones(plan) for sp in m.get("specs")
                          or []], cons, skip=skip)


def label(c: dict, lang: str) -> str:
    k = c["kind"]
    names = {
        "design_system": ("design system", "نظام التصميم"),
        "read_only": (f"{c.get('repo')} read-only", f"{c.get('repo')} للقراءة فقط"),
        "add_only": (f"{c.get('repo')}: add only", f"{c.get('repo')}: إضافة بس"),
        "no_storage": (f"{c.get('repo')}: no own DB", f"{c.get('repo')}: بلا قاعدة بيانات خاصة"),
        "reuse_storage": (f"reuse {c.get('noun')}", f"نستعمل {c.get('noun')} الموجود"),
        "required_field": (f"{c.get('field')} on every request", f"{c.get('field')} بكل طلب"),
        "language": (f"{c.get('repo')}: {c.get('family')}", f"{c.get('repo')}: {c.get('family')}"),
    }
    en, ar = names.get(k, (c["text"][:60], c["text"][:60]))
    return _t(en, ar, lang)


def card_lines(plan: dict, cons: list, lang: str) -> list:
    """The plan card: which decisions each milestone satisfies (✓) or breaks (✗);
    milestones without steps yet are checked at their check-in. PURE."""
    from initiatives import plan_diff  # noqa: PLC0415
    chk = [c for c in cons or [] if checkable(c)]
    notes = [c for c in cons or [] if not checkable(c)]
    if not chk and not notes:
        return []
    out = [_t("📌 Binding decisions — checked on every step and again when it finishes:",
              "📌 القرارات الملزمة — بتنفحص بكل خطوة ومرة تانية لما تخلص:", lang)]
    for i, m in enumerate(plan_diff.plan_milestones(plan), 1):
        specs = m.get("specs") or []
        if not specs:
            continue
        ok, bad = [], []
        for c in chk:
            hit = [sp for sp in specs if applies(c, sp)]
            if not hit:
                continue
            (bad if any(spec_violation(c, sp) for sp in hit) else ok).append(label(c, lang))
        ok, bad = list(dict.fromkeys(ok)), list(dict.fromkeys(bad))
        if ok or bad:
            out.append(f" {i}. " + " · ".join([f"✓ {x}" for x in ok] + [f"✗ {x}" for x in bad]))
    later = sum(1 for m in plan_diff.plan_milestones(plan) if not m.get("specs"))
    if later:
        out.append(_t(f" The other {later} goal(s): checked when each one is split into steps.",
                      f" باقي الأهداف ({later}): بتنفحص لما ينقسم كل هدف لخطوات.", lang))
    if notes:
        out.append(_t(" Followed but not machine-checked: ", " منلتزم فيها بس ما بتنفحص آلياً: ", lang)
                   + " · ".join(f"«{c['text'][:50]}»" for c in notes[:4]))
    return out


def brief_block(es: dict, cons: list) -> str:
    """The step brief's BINDING DECISIONS block (only what concerns this step +
    the notes). PURE."""
    lines = [f"- #{c['id']} ({label(c, 'en')}): {c['text'][:220]}" for c in cons or []
             if checkable(c) and applies(c, es)]
    notes = [f"- #{c['id']}: {c['text'][:160]}" for c in cons or [] if not checkable(c)][:6]
    if not lines and not notes:
        return ""
    out = ["BINDING DECISIONS for this step — checked automatically on the PR when the step "
           "finishes; a violation means the step is NOT done:"] + lines
    if notes:
        out += ["Also binding (follow them):"] + notes
    return "\n".join(out)


# ── completion: the PR's real changes (PURE) ────────────────────────────

_UI_FILE_RX = re.compile(r"\.(html|scss|css|tsx|jsx|vue|svelte)$|\.component\.ts$", re.I)
_DS_CODE_RX = re.compile(r"(var\(--(ds|color)-|<ds-|\bds[A-Z][a-zA-Z]+|\bds-(button|card|input|"
                         r"field|icon)|design-system/|tokens\.css|admin-colors|@use\s+['\"][^'\"]*ds"
                         r"|class=\"[^\"]*\btw-)", re.I)
_RAW_HEX_RX = re.compile(r"(?<![&\w])#[0-9a-fA-F]{3,8}\b")
_STORAGE_FILE_RX = re.compile(r"(/migrations?/|dbcontext|\.sql$|schema\.prisma$|/entities/)", re.I)
_STORAGE_CODE_RX = re.compile(r"(\bcreate\s+table\b|migrationBuilder\.CreateTable|: DbContext\b|"
                              r"\bDbSet<|UseSqlServer\(|UseNpgsql\()", re.I)
_ENDPOINT_RX = re.compile(r"(\[Http(Get|Post|Put|Patch|Delete)|\bMap(Get|Post|Put|Patch|Delete)\(|"
                          r"\b(Get|Post|Put|Patch|Delete)Async\(|\bhttp\.(get|post|put|patch|delete)"
                          r"\b|HttpClient|fetch\(|axios\.|@(Get|Post|Put|Patch|Delete)\()")


def _added(patch: str) -> list:
    return [ln[1:] for ln in (patch or "").splitlines() if ln.startswith("+") and
            not ln.startswith("+++")]


def _removed(patch: str) -> list:
    return [ln[1:] for ln in (patch or "").splitlines() if ln.startswith("-") and
            not ln.startswith("---") and ln[1:].strip()]


def _ext(path: str) -> str:
    m = re.search(r"(\.[A-Za-z0-9]+)$", path or "")
    return (m.group(1) if m else "").lower()


def _is_test(path: str) -> bool:
    return bool(re.search(r"(\.spec\.|\.test\.|/tests?/|Tests?/|\.Tests?\.)", path or ""))


def completion_problems(es: dict, repo: str, changes: list, cons: list) -> list:
    """[{id, kind, text, evidence}] — what the PR (in repo) does against the
    constraints. changes = GitHub /pulls/{n}/files rows. PURE."""
    out: list = []
    files = [c for c in changes or [] if c.get("filename")]
    for c in cons or []:
        if not checkable(c):
            continue
        k, ev = c["kind"], []
        if k == "design_system" and applies(c, es):
            ui = [f for f in files if _UI_FILE_RX.search(f["filename"]) and not _is_test(f["filename"])
                  and f.get("status") != "removed"]
            if ui:
                lines = [ln for f in ui for ln in _added(f.get("patch") or "")]
                uses = [ln for ln in lines if _DS_CODE_RX.search(ln)]
                hexes = sorted({h for ln in lines for h in _RAW_HEX_RX.findall(ln)})[:6]
                if not uses:
                    ev.append(f"{len(ui)} UI file(s) changed, none uses the design system "
                              f"(tokens / ds components): " + ", ".join(f["filename"] for f in ui[:5]))
                if hexes:
                    ev.append("raw colours instead of tokens: " + ", ".join(hexes))
        elif k == "read_only" and _same(repo, c.get("repo")) and files:
            ev.append(f"the PR changes {len(files)} file(s) in {repo}")
        elif k == "add_only" and _same(repo, c.get("repo")):
            touched = [f["filename"] for f in files if f.get("status") == "removed" or
                       (f.get("status") in ("modified", "renamed") and _removed(f.get("patch") or ""))]
            if touched:
                ev.append("existing code changed / removed in: " + ", ".join(touched[:6]))
        elif k == "no_storage" and _same(repo, c.get("repo")):
            st = [f for f in files if f.get("status") != "removed" and (
                _STORAGE_FILE_RX.search(f["filename"]) or any(
                    _STORAGE_CODE_RX.search(ln) for ln in _added(f.get("patch") or "")))]
            new = [f["filename"] for f in st if f.get("status") == "added"]
            kept = [f["filename"] for f in st if f.get("status") != "added"]
            if new:
                ev.append("adds its own database code: " + ", ".join(new[:6]))
            if kept:
                ev.append("still changes its own database code (DbContext / entities / "
                          "migrations): " + ", ".join(kept[:6]))
        elif k == "reuse_storage":
            from initiatives import entities  # noqa: PLC0415
            st = [f["filename"] for f in files if f.get("status") == "added" and
                  _STORAGE_FILE_RX.search(f["filename"]) and c.get("noun") and
                  c["noun"] in entities.nouns(f["filename"] + " " + " ".join(
                      _added(f.get("patch") or "")[:200]))]
            if st:
                ev.append(f"a second table / model for '{c.get('noun')}': " + ", ".join(st[:4]))
        elif k == "required_field" and not _is_ui_repo(repo):
            field = (c.get("field") or "").lower()
            api = [f for f in files if not _is_test(f["filename"]) and any(
                _ENDPOINT_RX.search(ln) for ln in _added(f.get("patch") or ""))]
            if api and field and not any(field in ln.lower() for f in files
                                         for ln in _added(f.get("patch") or "")):
                ev.append(f"adds endpoints / HTTP calls ({', '.join(f['filename'] for f in api[:4])}) "
                          f"without {c.get('field')}")
        elif k == "language" and _same(repo, c.get("repo")):
            allowed = _LANG_FAMILIES[c["family"]][1]
            bad = [f["filename"] for f in files if f.get("status") == "added" and
                   _ext(f["filename"]) in SOURCE_EXT and _ext(f["filename"]) not in allowed]
            if bad:
                ev.append(f"source files in another language than {c['family']}: "
                          + ", ".join(bad[:5]))
        if ev:
            out.append({"id": c["id"], "kind": k, "text": c["text"][:200],
                        "label": label(c, "en"), "label_ar": label(c, "ar"),
                        "evidence": ev})
    return out


def _is_ui_repo(repo: str) -> bool:
    from initiatives import design_inherit as di  # noqa: PLC0415
    return di.is_ui_spec(repo or "", "", "")


def owner_card(title: str, viol: list, lang: str) -> tuple:
    """(en, ar) for the ONE card of a step that broke a binding decision. PURE."""
    def lines(ar: bool) -> list:
        out = []
        for v in viol[:5]:
            out.append(f"• {v['label_ar'] if ar else v['label']}: «{v['text'][:140]}»")
            out += [f"   – {e[:260]}" for e in v["evidence"][:3]]
        return out
    en = "\n".join([f"⛔ The step «{title}» is NOT done — its PR breaks a binding decision:"]
                   + lines(False) + ["💡 My recommendation: 🔧 Fix it — I redo the step with these "
                                     "violations as the brief. ✅ Accept as is = your explicit "
                                     "exception (the step counts as done). ✏️ Change = tell me "
                                     "what to do."])
    ar = "\n".join([f"⛔ الخطوة «{title}» ما خلصت — الـPR تبعها بيخالف قرار ملزم:"]
                   + lines(True) + ["💡 توصيتي: 🔧 صلّحها — بعيد الخطوة والمخالفات هي المطلوب. "
                                    "✅ مقبولة هيك = استثناء صريح منك (الخطوة بتنحسب خالصة). "
                                    "✏️ تعديل = قلّي شو نعمل."])
    return en, ar


def fix_brief(brief: str, viol: list) -> str:
    from initiatives import bounds_modify as bm  # noqa: PLC0415 — ONE FIX block, the latest
    return (f"{bm.fix_base(brief)}\n\nFIX REQUIRED — the previous attempt's PR broke binding decisions "
            "(the step is not done until each one holds):\n" + "\n".join(
                f"- #{v['id']} {v['label']}: {v['text'][:160]} — found: {'; '.join(v['evidence'])[:400]}"
                for v in viol))[:12000]


_ACCEPT_RX = re.compile(r"^\s*(accept( as is)?|accepted|مقبول(ة)?( هيك)?|اقبلها|اقبله|استثناء|"
                        r"exception)\s*[.!✅]*\s*$", re.I)


def accept_answer(answer: str) -> bool:
    return bool(_ACCEPT_RX.match(answer or ""))


# ── DB / GitHub (never raise) ────────────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def active_rows(tenant_id: str, iid: str) -> list:
    from initiatives import store  # noqa: PLC0415
    rows = _db().fetch_all(
        "SELECT id, decision_type, title, outcome, subject_kind, subject_key, raci_snapshot "
        "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND status = 'active' "
        "AND (decision_type IN ('charter_item', 'scope_change', 'decision') OR "
        "subject_kind = 'architecture') ORDER BY id", (tenant_id, iid)) or []
    for r in rows:
        r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
    return rows


def collect(tenant_id: str, iid: str) -> list:
    """The project's constraints ([] when disabled / on error)."""
    try:
        from initiatives import store  # noqa: PLC0415
        names = [r.get("name") or "" for r in store.tenant_repos(tenant_id)]
        return from_rows(active_rows(tenant_id, iid), names)
    except Exception as e:
        log.warning("constraints_collect_failed", initiative_id=iid, error=str(e)[:300])
        return []


_PR_RX = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def pr_changes(tenant_id: str, pr_url: str, *, getter=None, token=None) -> Optional[list]:
    """GitHub /pulls/{n}/files rows (GET only). None = unavailable."""
    m = _PR_RX.search(pr_url or "")
    if not m:
        return None
    full, num = m.group(1), m.group(2)
    try:
        if token is None:
            from identity.github_token import get_github_token  # noqa: PLC0415
            token = get_github_token(tenant_id, full) or ""
        if not token:
            return None
        if getter is None:
            from initiatives.inventory_signals import _gh_get as getter  # noqa: PLC0415
        out, size = [], 0
        for page in range(1, 31):
            r = getter(f"https://api.github.com/repos/{full}/pulls/{num}/files", token,
                       {"per_page": 100, "page": page})
            if getattr(r, "status_code", 0) != 200:
                return out or None
            batch = r.json() or []
            for f in batch:
                if isinstance(f, dict) and f.get("filename"):
                    p = str(f.get("patch") or "")
                    size += len(p)
                    out.append({"filename": f["filename"], "status": f.get("status") or "",
                                "additions": int(f.get("additions") or 0),
                                "deletions": int(f.get("deletions") or 0),
                                "patch": p if size < MAX_PATCH else ""})
            if len(batch) < 100:
                break
        return out
    except Exception as e:
        log.info("constraints_pr_files_failed", pr=pr_url[:200], error=str(e)[:200])
        return None


def _repo_of_pr(tenant_id: str, pr_url: str, default: str) -> str:
    """The Squad repo name of a PR url (a step may open PRs in two repos)."""
    m = _PR_RX.search(pr_url or "")
    if not m:
        return default
    full = m.group(1).lower()
    try:
        from initiatives import store  # noqa: PLC0415
        for r in store.tenant_repos(tenant_id):
            gh = [str(x).lower() for x in (r.get("github") or [])]
            if any(full in g or g.endswith(full) for g in gh):
                return r.get("name") or default
    except Exception as e:
        log.debug("constraints_repo_lookup_failed", error=str(e)[:160])
    return default


def check_step(tenant_id: str, iid: str, es: dict, *, cons: Optional[list] = None,
               fetch=None) -> dict:
    """{checked, violations, unverified} for a step with PRs. Never raises."""
    out: dict = {"checked": False, "violations": [], "unverified": []}
    try:
        cons = collect(tenant_id, iid) if cons is None else cons
        if not [c for c in cons if checkable(c)]:
            return out
        fetch = fetch or (lambda u: pr_changes(tenant_id, u))
        urls = es.get("pr_urls") or []
        urls = urls if isinstance(urls, list) else []
        for u in urls:
            ch = fetch(u)
            if ch is None:
                out["unverified"].append(u)
                continue
            repo = _repo_of_pr(tenant_id, u, es.get("repo") or "")
            for v in completion_problems({**es, "repo": repo}, repo, ch, cons):
                v["pr"] = u
                out["violations"].append(v)
        out["cons"] = cons
        out["checked"] = bool(urls) and not out["unverified"]
    except Exception as e:
        log.warning("constraints_check_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


def _checked_before(es: dict) -> bool:
    try:
        from initiatives import plan_store  # noqa: PLC0415
        urls = sorted(es.get("pr_urls") or [])
        for ev in plan_store.events_for([es["epic_id"]], EVENT):
            d = ev.get("data_json") or {}
            d = d if isinstance(d, dict) else {}
            if int(d.get("epic_spec") or 0) == int(es["id"]) and sorted(d.get("prs") or []) == urls:
                return True
    except Exception as e:
        log.debug("constraints_event_read_failed", error=str(e)[:160])
    return False


def merge_allowed(es: dict) -> bool:
    """mark_merged's gate: False while the step's current PRs were not checked
    against a project that HAS machine-checkable constraints (the tick checks
    first, then merges). Fail open on errors (a merge is never stuck on a read)."""
    if not es.get("epic_id"):
        return True
    try:
        if _checked_before(es):
            # phase 4: a UI step also waits for its design check (the job records it)
            if not es.get("repo") or _design_checked(es):
                return True
            row = _db().fetch_one("SELECT tenant_id, initiative_id FROM epics WHERE id = %s",
                                  (int(es["epic_id"]),)) or {}
            if not row.get("initiative_id"):
                return True
            return not needs_design_check(es, collect(row["tenant_id"], row["initiative_id"]))
        row = _db().fetch_one("SELECT tenant_id, initiative_id FROM epics WHERE id = %s",
                              (int(es["epic_id"]),)) or {}
        if not row.get("initiative_id"):
            return True
        cons = collect(row["tenant_id"], row["initiative_id"])
        return not [c for c in cons if checkable(c)]
    except Exception as e:
        log.warning("constraints_merge_gate_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return True


async def on_finished(tenant_id: str, ini: dict, es: dict, *, ask: bool = True,
                      fetch=None) -> dict:
    """A step reached 'pr_open': check its PRs. A violation → status 'blocked'
    (NOT done, the PR stays), the fix instructions appended to the brief, ONE owner
    card (queued behind any question on screen). Once per set of PRs. Never raises."""
    out: dict = {"held": False}
    if es.get("status") != "pr_open" or _checked_before(es):
        return out
    try:
        import asyncio  # noqa: PLC0415

        from initiatives import plan_store  # noqa: PLC0415
        res = await asyncio.to_thread(check_step, tenant_id, ini["id"], es, fetch=fetch)
        if res["unverified"] and not res["violations"]:
            return out      # GitHub unavailable: no record — the next tick checks again
        plan_store.event(es["epic_id"], EVENT, {
            "epic_spec": int(es["id"]), "prs": sorted(es.get("pr_urls") or []),
            "violations": [{k: v[k] for k in ("id", "kind", "evidence", "pr")}
                           for v in res["violations"]][:10],
            "unverified": res["unverified"]})
        out.update({k: v for k, v in res.items() if k != "cons"})
        if not res["violations"]:
            # 2026-10-29 phase 4: a UI step of a design-system project is also RUN and looked
            # at (initiatives/design_check.py) before it can count as done
            if needs_design_check(es, res.get("cons")):
                out["design_check"] = schedule_design_check(tenant_id, ini["id"], es)
            return out
        en, ar = owner_card(str(es.get("title") or ""), res["violations"], "en")
        out.update(await block_step(tenant_id, ini, es, res["violations"], en, ar, ask=ask))
    except Exception as e:
        log.warning("constraints_on_finished_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


async def block_step(tenant_id: str, ini: dict, es: dict, violations: list, en: str, ar: str,
                     *, ask: bool = True, extra: Optional[dict] = None) -> dict:
    """The step is NOT done: status 'blocked' (PR kept), the fix appended to the brief,
    ONE owner card (spec_fix). {held, question}."""
    out: dict = {"held": False}
    n = _db().execute("UPDATE epic_specs SET status = 'blocked', brief = %s, updated_at = "
                      "now() WHERE id = %s AND status = 'pr_open'",
                      (fix_brief(es.get("brief") or "", violations), int(es["id"])))
    if not n:
        return out
    out["held"] = True
    log.warning("project_step_breaks_decision", tenant_id=tenant_id, initiative_id=ini["id"],
                epic_spec=int(es["id"]), decisions=[v.get("id") for v in violations],
                kinds=[v.get("kind") or v.get("check") for v in violations])
    if ask:
        from initiatives import bounds_modify as bm  # noqa: PLC0415 — one open card per step
        out["question"] = await bm.ask_once(
            tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
            subject_key=str(es["id"]),
            snapshot_extra={SNAP_KEY: {"violations": violations[:10],
                                       "prs": es.get("pr_urls") or [], **(extra or {})}})
    return out


def needs_design_check(es: dict, cons: Optional[list]) -> bool:
    try:
        return any(
            c["kind"] == "design_system" and applies(c, es) for c in cons or [])
    except Exception as e:
        log.debug("constraints_design_need_failed", error=str(e)[:160])
        return False


def schedule_design_check(tenant_id: str, iid: str, es: dict) -> Optional[str]:
    """Durable job initiative.design_check, once per set of PRs. Never raises."""
    try:
        import hashlib  # noqa: PLC0415

        from initiatives import design_check  # noqa: PLC0415
        from job_queue import durable as dq  # noqa: PLC0415
        sig = hashlib.sha1("|".join(sorted(es.get("pr_urls") or [])).encode()).hexdigest()[:12]
        job = dq.enqueue(design_check.JOB, {"tenant_id": tenant_id, "initiative_id": iid,
                                            "epic_spec": int(es["id"])},
                         idempotency_key=f"{design_check.JOB}:{int(es['id'])}:{sig}",
                         tenant_id=tenant_id, max_attempts=2)
        return (job or {}).get("id")
    except Exception as e:
        log.warning("constraints_design_schedule_failed", epic_spec=es.get("id"),
                    error=str(e)[:200])
        return None


def _design_checked(es: dict) -> bool:
    try:
        from initiatives import design_check, plan_store  # noqa: PLC0415
        urls = sorted(es.get("pr_urls") or [])
        for ev in plan_store.events_for([es["epic_id"]], design_check.EVENT):
            d = ev.get("data_json") or {}
            d = d if isinstance(d, dict) else {}
            if int(d.get("epic_spec") or 0) == int(es["id"]) and sorted(d.get("prs") or []) == urls:
                return True
    except Exception as e:
        log.debug("constraints_design_event_read_failed", error=str(e)[:160])
    return False


def on_answer(tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> Optional[dict]:
    """execution.on_answer for a constraint card: ✅ accept = an explicit exception
    (decision row, the step goes back to 'pr_open' and the merge watch completes
    it); anything else → None (the default answer path: 🔧 retry / ✏️ change /
    ⏭️ skip). Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        hold = snap.get(SNAP_KEY)
        if not hold or not accept_answer(answer):
            return None
        es_id = int(question.get("subject_key") or 0)
        from initiatives import plan_store  # noqa: PLC0415
        es = plan_store.epic_spec(tenant_id, es_id) or {}
        _db().execute("UPDATE epic_specs SET status = 'pr_open', updated_at = now() WHERE id = %s "
                      "AND status = 'blocked'", (es_id,))
        plan_store.record_note(
            tenant_id=tenant_id, initiative_id=initiative_id, user_id=user_id,
            title=("Exception: the step «" + str(es.get("title") or es_id)[:120] + "» accepted "
                   "although it breaks " + ", ".join(f"#{v['id']}" for v in hold.get(
                       "violations") or []))[:300],
            source=f"constraint:{es_id}", decision_type="decision")
        if es.get("epic_id"):
            plan_store.event(es["epic_id"], "constraint_exception",
                             {"epic_spec": es_id, "by": user_id,
                              "question": question.get("id")})
        return {"constraint_exception": es_id}
    except Exception as e:
        log.warning("constraints_answer_failed", error=str(e)[:300])
        return None
