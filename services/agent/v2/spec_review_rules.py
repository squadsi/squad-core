"""v2/spec_review_rules.py — four review rules built from the Advisor case
(spec_22aec792 / S-N7PS9J; sq-advisor-root, owner 2026-11-19).

Squad shipped a feature that cannot work and none of its checks said so. Besides the
auth contract (v2/contracts/auth_scheme), four things a strong reviewer would have
caught are now checked here. All functions are PURE (data in, findings out; never
raise on realistic input). A finding is
    {"rule", "severity": "blocker"|"major", "step", "repo", "file", "line",
     "problem", "fix"}            (plain English; the owner layer translates it)

  1. step_security(step_texts, routes, changed) step-security-check
     A step (or the discovery items it covers) EXPLICITLY asks for a credential
     ("guarded by the internal key", "a new internal-key route", "Bearer token only",
     «بمفتاح داخلي» …). Every route the step serves must require that credential;
     a route whose auth was read and is different is a finding. Unknown = no finding.
  2. data_grounding(todos, contracts) spec-data-grounding
     A step builds an AI call whose answer must hold the tenant's record ids
     (course_ids, employee_ids …) but nothing in the spec puts those records (names +
     ids) into the AI's input → it can only invent ids or return empty drafts.
  3. duplicate_creators(changed, siblings) review-reuse-flows
     New code creates an entity (EF Add / SQL INSERT / ORM create, also one call deep
     through a Create*/Add* method) that an existing flow already creates elsewhere
     in the project — and that flow also does more (notifications …). Call the
     existing flow, or say why not.
  4. picker_source_mismatch(front, back) review-reuse-flows
     A form offers ids from one service's list, but the endpoint that saves/approves
     them checks them against another list (a different service or function): a
     choice the form allows can be refused.
"""
from __future__ import annotations

import os
import re

from observability.logging import get_logger

_log = get_logger("squadcode.spec_review_rules")

_OFF = ("0", "off", "false", "no")


def enabled(flag: str, tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    raw = (os.getenv(flag, "") or "").strip().lower()
    if raw:
        return raw not in _OFF
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return str(env_or_flag(flag, "on", tenant_id=tenant_id or None)).strip().lower() not in _OFF
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.flag_read_failed", flag=flag, error=type(e).__name__)
        return True


def _short(rel: str) -> str:
    return (rel or "").rsplit("/", 1)[-1]


def _sentences(text: str) -> list:
    return [s.strip() for s in re.split(r"(?<=[.!?؟])\s+|\n+|[؛;]\s*", text or "") if s.strip()]


# ── 1. explicit security / auth requirements of a step ───────────────────
_KEY_PHR = re.compile(r"internal[- ]key|x-internal-key|server[- ]key|shared (?:internal )?key|api[- ]key|"
                      r"مفتاح(?:ها)? ?(?:ال)?داخلي|المفتاح الداخلي|بالمفتاح الداخلي|بمفتاح داخلي", re.I)
_BEARER_PHR = re.compile(r"\bbearer\b|user(?:'s)? (?:jwt|token)|\bjwt\b|signed[- ]in user'?s? token|"
                         r"توكن المستخدم|رمز دخول المستخدم", re.I)
_GUARD = re.compile(r"guard|protect|secur|behind|requir|authenticat|only (?:with|via|through)|must (?:send|use|carry)|"
                    r"missing or wrong key|wrong key|محمي|بحماية|يحمي|احم|خلف|يتطلب|يشترط|إلا ب", re.I)
_NEWISH = re.compile(r"\b(new|needed|create|add|expose|build)\b|جديد|إنشاء|إضافة|المطلوب|أنشئ|أضف", re.I)
_EXISTING = re.compile(r"\b(existing|already|today|currently)\b|يوجد|موجود|الحالي", re.I)
_ROUTE_AFTER = re.compile(r"^[\s-]*(?:\w+[\s-]+){0,2}(route|endpoint|api|call)", re.I)
_PATH = re.compile(r"(?<![\w/])/(?:api/)?[\w{}\-]+(?:/[\w{}\-]+)+")


def security_requirements(texts: list) -> list:
    """PURE. [{"kind": "key"|"bearer", "paths": [...], "text": sentence}] — only
    sentences that ASK for a credential (a guard verb, or 'a new <credential> route')."""
    out: list = []
    seen: set = set()
    for t in texts or []:
        for s in _sentences(str(t or "")):
            for kind, rx in (("key", _KEY_PHR), ("bearer", _BEARER_PHR)):
                m = rx.search(s)
                if not m:
                    continue
                guarded = bool(_GUARD.search(s))
                new_route = bool(_ROUTE_AFTER.search(s[m.end():]) and _NEWISH.search(s))
                if not (guarded or new_route):
                    continue
                if _EXISTING.search(s) and not _NEWISH.search(s) and not re.search(r"guarded by|protected by", s, re.I):
                    continue          # describes what exists today, asks for nothing
                k = (kind, s[:120])
                if k in seen:
                    continue
                seen.add(k)
                out.append({"kind": kind, "paths": sorted(set(_PATH.findall(s))), "text": s[:300]})
    return out


def _route_satisfies(req: dict, auth: dict) -> str:
    """'' ok/unknown, else a short why."""
    k = (auth or {}).get("kind")
    if not k or k == "none":
        return ""
    if req["kind"] == "key" and "key" not in k:
        return "is protected by a signed-in user's token (Bearer) instead of the server key"
    if req["kind"] == "bearer" and "bearer" not in k:
        return f"is protected by the server key header '{auth.get('header')}' instead of a user token"
    return ""


def step_security(step: int, texts: list, routes: list, changed: set = None) -> list:
    """PURE. routes = auth_scheme.route_auth_of(files) of the step's repo at its head;
    changed = files the step changed (None = all routes). Findings for every route the
    step serves whose credential differs from the one the step asked for."""
    try:
        reqs = security_requirements(texts)
        if not reqs:
            return []
        mine = [r for r in routes or [] if changed is None or r.get("file") in changed]
        out: list = []
        for req in reqs:
            cand = mine
            if req["paths"]:
                want = {p.strip("/").lower() for p in req["paths"]}
                cand = [r for r in mine if str(r.get("path") or "").strip("/").lower() in want] or []
            for r in cand:
                why = _route_satisfies(req, r.get("auth") or {})
                if not why or any(f["route"] == f"{r.get('method')} {r.get('path')}" for f in out):
                    continue
                a = r.get("auth") or {}
                want_txt = ("the server key (internal key)" if req["kind"] == "key"
                            else "a signed-in user's token (Bearer)")
                out.append({
                    "rule": "step_security", "severity": "blocker", "step": step,
                    "file": r.get("file"), "line": a.get("line") or r.get("line"),
                    "route": f"{r.get('method')} {r.get('path')}",
                    "problem": (f"Step {step} asked for {want_txt} (\"{req['text'][:140]}\"), but "
                                f"{r.get('method')} {r.get('path')} {why} "
                                f"({' -> '.join(a.get('deps') or [])}, {_short(r.get('file'))}:{a.get('line')}). "
                                "A caller that follows the step gets 401 on every call."),
                    "fix": (f"Protect {r.get('method')} {r.get('path')} with "
                            + ("the existing server-key guard (e.g. require_internal_key)" if req["kind"] == "key"
                               else "the user-token guard") + ", as the step says."),
                    "requirement": req})
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.step_security_failed", error=type(e).__name__)
        return []


# ── 2. data grounding of AI calls ────────────────────────────────────────
_LLM = re.compile(r"\b(AI|LLM|GPT|Claude|model|prompt|agent|chatbot|assistant|advisor)\b|super ?agent|"
                  r"الذكاء الاصطناعي|ذكاء اصطناعي|المستشار الذكي|المساعد الذكي|نموذج اللغة", re.I)
_IDFIELD = re.compile(r"^(\w+?)_?(?:ids|Ids|IDs|_id_list)$")
_AR_ENTITY = {"course": "دور|الدورات|دورات|الكورسات", "employee": "موظف|الموظفين|الموظفون|موظفي",
              "department": "قسم|أقسام|الأقسام", "group": "مجموعة|المجموعات|مجموعات",
              "user": "مستخدم|المستخدمين", "product": "منتج|المنتجات", "student": "طالب|الطلاب|متعلم",
              "learner": "متعلم|المتعلمين", "lesson": "درس|الدروس", "category": "تصنيف|التصنيفات"}
_LISTY = r"(list|catalog(?:ue)?|names|records|all (?:the )?company|قائمة|قوائم|كتالوج|أسماء|سجلات)"
_FEED = r"(pass|send|include|fetch|load|inject|provide|give|in the prompt|into the prompt|as context|tool|look ?up|" \
        r"يمرر|يُمرَّر|يمرّر|يرسل|يُرسل|إرسال|جلب|يجلب|تحميل|ضمن السياق|في السياق|أداة)"


def _schema_props(schema) -> dict:
    """{name: subschema} of every property, recursively (objects + array items)."""
    out: dict = {}

    def walk(s):
        if not isinstance(s, dict):
            return
        for k, v in (s.get("properties") or {}).items():
            out.setdefault(k, v)
            walk(v)
        if isinstance(s.get("items"), dict):
            walk(s["items"])
        for key in ("body", "success", "request_body"):
            if isinstance(s.get(key), dict):
                walk(s[key])
    walk(schema)
    return out


def _entity_words(ent: str) -> str:
    e = re.escape(ent.lower())
    ar = _AR_ENTITY.get(ent.lower(), "")
    return rf"(?:\b{e}s?\b|\b{e}\w*" + (f"|{ar})" if ar else ")")


def data_grounding(todos: list, contracts: list) -> list:
    """PURE. todos = [{"idx", "title", "description", "done_when"}]; contracts = the
    spec's contracts (producer.todo_idx, schema.request_body / success.body)."""
    try:
        by_idx = {int(t.get("idx") if t.get("idx") is not None else i): t for i, t in enumerate(todos or [])}
        all_text = " \n".join(" ".join(str(t.get(k) or "") for k in ("title", "description", "done_when"))
                              for t in by_idx.values())
        out: list = []
        for c in contracts or []:
            if not isinstance(c, dict):
                continue
            pidx = (c.get("producer") or {}).get("todo_idx")
            step = by_idx.get(int(pidx)) if pidx is not None else None
            stxt = " ".join(str((step or {}).get(k) or "") for k in ("title", "description", "done_when"))
            if not _LLM.search(stxt + " " + str(c.get("id") or "")):
                continue
            sch = c.get("schema") or {}
            resp = _schema_props((sch.get("success") or {}).get("body") or {})
            req = _schema_props(sch.get("request_body") or {})
            ents: list = []
            for name in resp:
                m = _IDFIELD.match(name)
                if m:
                    ents.append((m.group(1).rstrip("_").lower(), name))
            if not ents:
                continue
            missing: list = []
            for ent, field in ents:
                ew = _entity_words(ent)
                in_req = any(re.search(ew, k, re.I) and k != field and not _IDFIELD.match(k) for k in req) \
                    or any(re.search(r"catalog|records|options|available", k, re.I) for k in req)
                said = re.search(ew + r"[^.\n]{0,80}" + _LISTY + r"[^.\n]{0,80}" + _FEED, all_text, re.I) \
                    or re.search(_FEED + r"[^.\n]{0,80}" + ew + r"[^.\n]{0,60}" + _LISTY, all_text, re.I) \
                    or re.search(_FEED + r"[^.\n]{0,40}" + _LISTY + r"[^.\n]{0,60}" + ew, all_text, re.I)
                if not in_req and not said:
                    missing.append((ent, field))
            if not missing:
                continue
            ep = c.get("endpoint") or {}
            key = frozenset(e for e, _f in missing)
            first = next((f for f in out if frozenset(f["entities"]) == key), None)
            if first is not None:   # the same records missing behind a proxy route: one finding, both routes
                first.setdefault("also_routes", []).append(f"{ep.get('method', '')} {ep.get('path', '')}".strip())
                continue
            names = ", ".join(f"{e}s" for e, _f in missing)
            fields = ", ".join(f for _e, f in missing)
            out.append({
                "rule": "data_grounding", "severity": "major", "step": (int(pidx) + 1) if pidx is not None else None,
                "contract": c.get("id"), "route": f"{ep.get('method', '')} {ep.get('path', '')}".strip(),
                "entities": [e for e, _f in missing],
                "problem": (f"The AI in step {(int(pidx) + 1) if pidx is not None else '?'} must answer with real "
                            f"{fields}, but nothing in the plan gives it the tenant's {names}: its input is only "
                            f"{', '.join(sorted(req)) or 'the message'}. It can only invent ids or return an empty "
                            "draft."),
                "fix": (f"Load the tenant's {names} (names + ids) on the server side and put them into the AI's "
                        "input/prompt with every call (or give the AI a lookup tool), and say so in the step."),
            })
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.data_grounding_failed", error=type(e).__name__)
        return []


_FIELD_DECL = (
    re.compile(r"^\s*(\w+)\s*:\s*[\w\[\]|.,\s]+?(?:=.*)?$"),                       # python / pydantic
    re.compile(r"^\s*(?:public|internal)\s+[\w<>\[\],?\s]+?\s(\w+)\s*\{\s*get"),       # C# property
    re.compile(r"^\s*(?:readonly\s+)?(\w+)\??\s*:\s*[\w\[\]{}<>|,\s]+;?\s*$"),        # TS interface
)
_PROMPTISH = re.compile(r"prompt|system|messages?\b|instructions", re.I)


def _added_text(files: dict) -> list:
    return [str(t) for rows in (files or {}).values() for _ln, t in (rows or [])]


def grounding_in_code(finding: dict, producer_added: dict, callers_added: dict) -> dict:
    """PURE. Is a plan-level data_grounding finding fixed in the PRs' code? producer_added =
    {rel: [(line, text)]} of the AI service's PR; callers_added = {repo: {rel: [(line, text)]}}
    of the other PRs. Fixed = the AI service's PR adds a request field per missing entity
    (courses, employees …) and passes them into the prompt, AND a caller's PR loads those
    entities and sends them under a field name the AI service added. {} = not fixed."""
    try:
        ents = [e for e in (finding or {}).get("entities") or [] if e]
        plines = _added_text(producer_added)
        if not ents or not plines:
            return {}
        decl: list = []               # (class, field, line) of the AI service's added request fields
        cls = ""
        for ln in plines:
            cm = re.match(r"^\s*(?:export\s+)?(?:public\s+|internal\s+)?(?:sealed\s+)?(?:class|interface|record)\s+(\w+)", ln)
            if cm:
                cls = cm.group(1)
                continue
            for rx in _FIELD_DECL:
                m = rx.match(ln)
                if m:
                    decl.append((cls, m.group(1), ln))
                    break

        def _is_ent(name: str) -> bool:
            return any(re.fullmatch(rf"{re.escape(e.lower())}s?", name.lower()) for e in ents)
        low = {f.lower() for _c, f, _l in decl}
        if not all(any(re.fullmatch(rf"{re.escape(e.lower())}s?", f) for f in low) for e in ents):
            return {}
        if not any(_PROMPTISH.search(ln) for ln in plines):
            return {}
        holders = {c for c, f, _l in decl if c and _is_ent(f)}
        # the field a caller must send: an entity list itself, or a field typed by a class holding them
        keys = {f for _c, f, ln in decl if not _is_ent(f)
                and any(re.search(rf"\b{re.escape(h)}\b", ln.split(":", 1)[-1]) for h in holders)}
        keys = keys or {f for _c, f, _l in decl if _is_ent(f)}   # entity lists at the top of the request
        for repo, files in (callers_added or {}).items():
            text = "\n".join(_added_text(files))
            if not all(re.search(_entity_words(e), text, re.I) for e in ents):
                continue
            for k in sorted(keys):
                if re.search(rf"""["']{re.escape(k)}["']|JsonProperty(?:Name)?\(\s*"{re.escape(k)}"|\b{re.escape(k)}\s*:(?!:)""",
                             text):
                    return {"producer_fields": sorted(f for f in low if any(
                        re.fullmatch(rf"{re.escape(e.lower())}s?", f) for e in ents)), "caller": repo, "key": k}
        return {}
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.grounding_in_code_failed", error=type(e).__name__)
        return {}


GROUNDING_RULE = (
    "DATA GROUNDING: when a step builds an AI/LLM call whose answer must name the tenant's own records "
    "(course ids, employee ids, product ids, departments …), the SAME plan must load those records "
    "(names + ids) on the server and put them into the AI's input with every call — name the fields in "
    "the contract's request_body (e.g. courses: [{id, name}], employees: [{id, name, department}]) — or "
    "give the AI a lookup tool. Never let the AI produce ids it was not given.\n"
    "REUSE EXISTING FLOWS: when a new endpoint creates something the product already creates elsewhere "
    "(another endpoint or service, even in another repo), the step must call that existing flow (with its "
    "notifications and side effects), not re-implement it; and ids a form lets the user pick must be "
    "validated against the SAME list the form loads.\n"
    "SECURITY: when discovery says how a new route is protected (internal key / user token / role), copy "
    "that requirement into the step text verbatim.")


# ── 3. duplicate creators ────────────────────────────────────────────────
_CREATE_RXS = (
    re.compile(r"\.(?:Add|AddAsync|AddRange)\s*\(\s*new\s+(\w+)\s*[({]"),
    re.compile(r"\b_?\w*[cC]ontext\.(\w+)\.(?:Add|AddAsync|AddRange)\s*\("),
    re.compile(r"INSERT\s+INTO\s+(?:\[?dbo\]?\.)?\[?(\w+)\]?", re.I),
    re.compile(r"\b(\w+)\.objects\.(?:create|bulk_create)\s*\("),
    re.compile(r"session\.add\(\s*(\w+)\s*\("),
)
_SIDE = re.compile(r"\b[Nn]otify\w*|\w*[Nn]otification(?:Sender|Service|s)?\w*\(|send_(?:email|mail|push|sms)\w*|"
                   r"Send(?:Email|Mail|Push|Sms)\w*|NewPathAdded")
_SKIP_ENT = re.compile(r"^(?:ADV_|MAS_B2B_ADV_)|Log$|^Audit", re.I)


def _norm_ent(e: str) -> str:
    return re.sub(r"[\[\]]", "", e or "").split(".")[-1].lower()


def _enclosing_fn(text: str, pos: int) -> tuple:
    """(name, body, start) of the python def / C# method around pos."""
    best = ("", "", 0)
    lo = max(0, pos - 30_000)          # bounded look-back: a function is never 30 KB above its line
    for m in re.finditer(r"^[ \t]*(?:async\s+)?def\s+(\w+)\s*\(|^[ \t]*(?:public|private|protected|internal)[^\n;=]*?\s(\w+)\s*\(",
                         text[lo:pos], re.M):
        best = (m.group(1) or m.group(2), "", lo + m.start())
    if not best[0]:
        return best
    start = best[2]
    nxt = re.search(r"^[ \t]*(?:async\s+)?def\s+\w+\s*\(|^[ \t]*(?:public|private|protected|internal)[^\n;=]*?\s\w+\s*\(",
                    text[pos:pos + 30_000], re.M)
    end = pos + nxt.start() if nxt else min(len(text), pos + 8000)
    return best[0], text[start:end], start


_CREATE_HINTS = (".Add", "ontext.", "", ".objects.", "session.add(")   # cheap pre-check per pattern


def _creations(text: str) -> list:
    out = []
    text = text or ""
    low = None
    for rx, hint in zip(_CREATE_RXS, _CREATE_HINTS):
        if hint and hint not in text:
            continue
        if not hint:          # INSERT INTO (any case)
            low = text.lower() if low is None else low
            if "insert" not in low:
                continue
        for m in rx.finditer(text):
            out.append((_norm_ent(m.group(1)), m.start()))
    return out


_CODE_ONLY = re.compile(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/|(?://|#)[^\n]*")


def _own_side(text: str, pos: int) -> set:
    """Side effects (notify ...) of the NEW code's own function at pos, plus one level down:
    the same file's methods that function calls (e.g. NotifyNewPathAddedAsync)."""
    fn, body, _s = _enclosing_fn(text or "", pos)
    if not body:
        return set()
    body = _CODE_ONLY.sub("", body)              # a comment that names the side effect is not doing it
    side = set(_SIDE.findall(body))
    for name in sorted(set(re.findall(r"\b([A-Za-z_]\w{3,})\s*\(", body)) - {fn})[:60]:
        dm = re.search(r"^[ \t]*(?:(?:async\s+)?def\s+|(?:public|private|protected|internal)[^\n;=]*?\s)%s\s*\("
                       % re.escape(name), text, re.M)
        if dm:
            _n, cbody, _cs = _enclosing_fn(text, dm.end())
            side |= set(_SIDE.findall(_CODE_ONLY.sub("", cbody or "")))
    return {s.rstrip("(") for s in side}


def _variants(repo: str) -> set:
    n = (repo or "").rsplit("/", 1)[-1]
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", n).lower().replace("-", "_")
    return {v for v in (n.lower(), snake, snake.replace("_", "-"), snake.replace("_", "")) if len(v) >= 4}


def has_client(files: dict, other_repo: str) -> bool:
    """PURE. Does this codebase hold a URL / HTTP client / setting for the other service
    (b2bService -> B2B_SERVICE_URL, B2bServiceBaseUrl, b2bServiceClient ...)? A same-named
    local class is not a client."""
    vs = _variants(other_repo)
    if not vs:
        return False
    alt = "|".join(sorted(re.escape(v) for v in vs))
    rx = re.compile(rf"(?:{alt})[\w-]{{0,12}}?(?:url|uri|base_?url|host|endpoint|client|api_?base)|"
                    rf"(?:url|client)[\w-]{{0,6}}?(?:{alt})", re.I)
    return any(isinstance(t, str) and rx.search(t) for t in (files or {}).values())


def duplicate_creators(changed: dict, everything: dict, reasons: bool = False) -> list:
    """PURE. changed = {repo: {rel: [(line_no, added_line_text), ...]}} — the PR's ADDED
    lines; everything = {repo: {rel: full text}} — every file of every project repo
    (PR heads + siblings). One finding per new call site that creates an entity some
    existing flow elsewhere already creates AND that flow (or the handler wrapping it)
    also notifies people. Duplicates without such side effects are not reported."""
    try:
        out: list = []
        existing: dict = {}
        for repo, files in (everything or {}).items():
            for rel, text in (files or {}).items():
                if not isinstance(text, str) or re.search(r"(^|/)(tests?|migrations?|Migrations)/", rel):
                    continue
                added_lines = {ln for ln, _t in ((changed or {}).get(repo, {}).get(rel) or [])}
                for ent, pos in _creations(text):
                    ln = text.count("\n", 0, pos) + 1
                    if ln not in added_lines:
                        existing.setdefault(ent, []).append((repo, rel, pos, ln))
        side_memo: dict = {}

        def _side(repo: str, rel: str, pos: int, ln: int) -> dict:
            key = (repo, rel, ln)
            if key in side_memo:
                return side_memo[key]
            text = (everything.get(repo) or {}).get(rel) or ""
            fn, body, _s = _enclosing_fn(text, pos)
            side = set(_SIDE.findall(body or ""))
            if not side and fn and len(fn) >= 4:   # one level up: the handler that calls this service
                rx = re.compile(r"[.\s]%s\s*\(" % re.escape(fn))
                ext = os.path.splitext(rel)[1]
                n = looked = 0
                for orel, otext in sorted((everything.get(repo) or {}).items()):
                    if n >= 6 or looked >= 200:     # bounded: common names (post, create) match everywhere
                        break
                    if (not isinstance(otext, str) or not orel.endswith(ext) or fn not in otext
                            or re.search(r"(^|/)tests?/", orel)):
                        continue
                    for cm in rx.finditer(otext):
                        looked += 1
                        if looked > 200:
                            break
                        cfn, cbody, _cs = _enclosing_fn(otext, cm.start())
                        if cfn and (cfn != fn or orel != rel):
                            side |= set(_SIDE.findall(cbody or ""))
                            n += 1
            side_memo[key] = {"repo": repo, "file": rel, "line": ln, "fn": fn, "side": sorted(side)[:4]}
            return side_memo[key]

        for repo, files in (changed or {}).items():
            for rel, rows in (files or {}).items():
                full = ((everything or {}).get(repo) or {}).get(rel) or ""
                for ln, line in rows or []:
                    ents = [(e, "") for e, _p in _creations(line)]
                    callee_side: set = set()
                    for cm in re.finditer(r"\.((?:Create|Add|Insert|Save)\w*)\s*\(", line):
                        name = cm.group(1)
                        for orel, otext in sorted(((everything or {}).get(repo) or {}).items()):
                            if (not isinstance(otext, str) or orel == rel or not orel.endswith(os.path.splitext(rel)[1])
                                    or name not in otext):
                                continue
                            dm = re.search(r"[\w>\]]\s+%s\s*\([^;]*?\)\s*\{" % re.escape(name), otext)
                            if not dm:
                                continue
                            body = otext[dm.start():dm.start() + 6000]
                            nxt = re.search(r"\n\s*(?:public|private|protected|internal)\s[^\n;=]*\(", body[10:])
                            body = body[:10 + nxt.start()] if nxt else body
                            got = _creations(body)
                            for e, _p in got:
                                ents.append((e, f"{name} ({_short(orel)})"))
                            callee_side |= set(_SIDE.findall(body))
                            if got:      # a controller action of the same name creates nothing; keep looking
                                break
                    if callee_side:
                        continue         # the flow it calls already notifies
                    own: set = set()
                    if reasons and ents:
                        lpos = sum(len(x) + 1 for x in full.split("\n")[:max(0, ln - 1)])
                        own = _own_side(full, min(lpos, max(0, len(full) - 1)))
                    best, best_ent, best_via = None, "", ""
                    for ent, via in ents:
                        if _SKIP_ENT.search(ent):
                            continue
                        for (orepo, orel, opos, oln) in existing.get(ent, [])[:40]:
                            if orepo == repo and (orel == rel or (via and orel.rsplit("/", 1)[-1] in via)):
                                continue
                            cand = _side(orepo, orel, opos, oln)
                            if not cand["side"] or (cand["fn"] and orepo == repo and cand["fn"] in full):
                                continue
                            if best is None or len(cand["side"]) > len(best["side"]):
                                best, best_ent, best_via = cand, ent, via
                    if best is None:
                        continue
                    dup = next((f for f in out if f["repo"] == repo and f["file"] == rel
                                and f["existing"]["file"] == best["file"] and f["existing"]["fn"] == best["fn"]), None)
                    if dup is not None:
                        dup.setdefault("also_lines", []).append(ln)
                        continue
                    other = best["repo"]
                    client = (other == repo) or has_client((everything or {}).get(repo) or {}, other)
                    sev, extra_p, fix = "major", "", (
                        f"Create it through the existing flow ({_short(other)} "
                        f"{best['fn'] or _short(best['file'])}) — call it, or do the same side effects "
                        "(notify the same people) and say why in the PR.")
                    if reasons and not client:
                        why = (f" {_short(repo)} cannot call that flow: it has no client, URL or setting for "
                               f"{_short(other)} in its code.")
                        if own:
                            sev = "minor"
                            extra_p = (why + f" It does its own side effects instead ({', '.join(sorted(own)[:3])}); "
                                       "check they reach the same people with the same message.")
                            fix = (f"Owner decision, not a code fix: keep the two copies in step, or add a "
                                   f"{_short(repo)} -> {_short(other)} client so one flow creates it.")
                        else:
                            extra_p = why
                            fix = (f"Do the same side effects here ({', '.join(best['side'])}: notify the same people) "
                                   f"and say in the PR that {_short(repo)} has no client for {_short(other)}; or add "
                                   f"that client and call {best['fn'] or _short(best['file'])}.")
                    out.append({
                        "rule": "reuse_existing_flow", "severity": sev, "repo": repo, "file": rel, "line": ln,
                        "own_side": sorted(own)[:4], "client": client,
                        "entity": best_ent,
                        "problem": (f"New code creates {best_ent} its own way ({_short(rel)}:{ln}"
                                    + (f", via {best_via}" if best_via else "") + "). The product already creates "
                                    f"{best_ent} in {_short(best['repo'])} {_short(best['file'])}:{best['line']}"
                                    + (f" ({best['fn']})" if best["fn"] else "")
                                    + f", and that flow also does {', '.join(best['side'])}. "
                                    + ("The two copies will drift." if own else
                                       "The new path skips that (people are not notified), and the two copies will "
                                       "drift.") + extra_p),
                        "fix": fix,
                        "existing": best})
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.duplicate_creators_failed", error=type(e).__name__)
        return []


# ── 4. picker source vs validation source ────────────────────────────────
_TS_SVC_CALL = re.compile(r"this\.(\w+)\s*\.\s*(get\w*)\s*\(")
_TS_HTTP = re.compile(r"\.(get|post|put|patch|delete)\s*(?:<[^()]*?>)?\s*\(\s*([\x60'\"])((?:(?!\2)[^\n])+)\2")


def _svc_class(text: str, field: str) -> str:
    """The class behind 'this.<field>' (inject(X) or a constructor 'private field: X')."""
    m = re.search(r"\b%s\s*(?::\s*\w+)?\s*=\s*inject\(\s*(\w+)" % re.escape(field), text or "") \
        or re.search(r"\b%s\s*:\s*(\w+)" % re.escape(field), text or "")
    return m.group(1) if m else ""


def _ts_method(files: dict, name: str, cls: str = "") -> tuple:
    order = sorted((files or {}).items())
    if cls:
        order = sorted(order, key=lambda kv: 0 if re.search(r"\bclass\s+%s\b" % re.escape(cls), kv[1] or "") else 1)
    for rel, t in order:
        if not isinstance(t, str) or not rel.endswith((".ts", ".js")):
            continue
        m = re.search(r"(?<![.\w])%s\s*\([^)]*\)\s*(?::\s*[^{=]+)?\{" % re.escape(name), t)
        if m:
            return rel, t[m.start():m.start() + 1500], t.count("\n", 0, m.start()) + 1
    return "", "", 0


_TS_HTTP_VAR = re.compile(r"\.(?:get|post|put|patch)\s*(?:<[^()]*?>)?\s*\(\s*(\w+)\s*[,)]")


def _http_url(body: str) -> str:
    """The URL template of the first HTTP call in a method body: a literal, or a local
    'const url = `...`' it passes."""
    hm = _TS_HTTP.search(body or "")
    if hm:
        return hm.group(3)
    vm = _TS_HTTP_VAR.search(body or "")
    if vm:
        dm = re.search(r"\b(?:const|let|var)\s+%s\s*=\s*([\x60'\"])([^\x60'\"]+)\1" % re.escape(vm.group(1)), body)
        if dm:
            return dm.group(2)
    return ""


def _base_of(url: str) -> str:
    m = re.match(r"\$\{\s*([\w.]+)\s*\}", url or "")
    return m.group(1) if m else ""


def _resolve_base(member: str, text: str, files: dict) -> str:
    """this.base / this.apiUrl → the environment member it is built from."""
    if not member.startswith("this."):
        return member
    name = member.split(".", 1)[1]
    m = re.search(r"(?:get\s+%s\s*\(\)[^{]*\{\s*return|%s\s*(?::\s*\w+)?\s*=)\s*([^;\n]+)" % (name, name), text)
    if m:
        em = re.search(r"(environment\.\w+|env\.\w+|\w+Config\.\w+)", m.group(1)) \
            or re.search(r"\binject\(\s*(\w+)", m.group(1))     # an injection token (API_URL / B2B_API_URL)
        if em:
            return em.group(1)
        inner = re.search(r"\$\{\s*(this\.\w+)\s*\}", m.group(1))
        if inner and inner.group(1) != member:
            return _resolve_base(inner.group(1), text, files)
    return member


def picker_source_mismatch(front: dict, changed_front: set, back: dict, changed_back: set,
                           back_service: str = "") -> list:
    """PURE. front/back = {rel: text} at the PR heads; changed_* = files the PRs changed.
    For an <entity>Ids field a changed front component saves through one service while
    its picker loads the options from another service, report it (and name the
    back-end check of that field when found)."""
    try:
        out: list = []
        for rel in sorted(changed_front or ()):
            t = (front or {}).get(rel) or ""
            if not rel.endswith(".ts") or "Ids" not in t and "_ids" not in t:
                continue
            for sm in _TS_SVC_CALL.finditer(t):
                svc, meth = sm.group(1), sm.group(2)
                em = re.search(r"get(\w+?)s?(?:List|Options)?$", meth)
                if not em:
                    continue
                ent = re.sub(r"^(Company|All|Available)", "", em.group(1)).lower()
                ent = {"user": "employee", "learner": "employee"}.get(ent, ent)
                field = next((f for f in (f"{ent}Ids", f"{ent}_ids") if f in t), "")
                if not field:
                    alt = {"employee": ("employeeIds", "userIds"), "course": ("courseIds",)}.get(ent, ())
                    field = next((f for f in alt if f in t), "")
                if not field:
                    continue
                mrel, mbody, mline = _ts_method(front, meth, _svc_class(t, svc))
                url = _http_url(mbody or "")
                if not url:
                    continue
                pick_base = _resolve_base(_base_of(url), (front or {}).get(mrel) or "", front)
                pick_path = re.sub(r"^\$\{[^}]*\}", "", url)
                # the save side: a changed service file whose request type carries the field
                save = None
                for srel in sorted(changed_front or ()):
                    st = (front or {}).get(srel) or ""
                    if srel == mrel or field not in st or not re.search(r"this\.http\.(post|put)", st):
                        continue
                    writes = [h for h in _TS_HTTP.finditer(st) if h.group(1) in ("post", "put")]
                    near = [h for h in writes if field in st[max(0, h.start() - 600):h.start() + 600]]
                    for h in (near or writes)[:1]:
                        save = (srel, _resolve_base(_base_of(h.group(3)), st, front),
                                re.sub(r"^\$\{[^}]*\}", "", h.group(3)))
                    if save:
                        break
                if not save or not pick_base or not save[1] or pick_base == save[1]:
                    continue
                check = ""
                for brel in sorted(changed_back or ()):
                    bt = (back or {}).get(brel) or ""
                    cap = field[0].upper() + field[1:]
                    for fm in re.finditer(r"\b(?:%s|%s)\b" % (re.escape(field), re.escape(cap)), bt):
                        win = bt[max(0, fm.start() - 900):fm.start() + 900]
                        cm = re.search(r"await\s+_?\w+\.(Get\w*(?:%s)\w*)\s*\(" % ent.capitalize(), win, re.I)
                        if cm:
                            check = f"{cm.group(1)} ({_short(brel)}:{bt.count(chr(10), 0, fm.start()) + 1})"
                            break
                    if check:
                        break
                pl = t.count("\n", 0, sm.start()) + 1
                out.append({
                    "rule": "picker_source_mismatch", "severity": "major" if check else "minor", "file": rel, "line": pl,
                    "entity": ent, "field": field,
                    "problem": (f"The form lets the user pick {ent}s from {meth}() → {pick_path} "
                                f"({pick_base}, {_short(mrel)}:{mline}), but saves {field} through "
                                f"{save[2]} ({save[1]}"
                                + (f"{', ' + back_service if back_service else ''}") + ")"
                                + (f", whose check uses {check}" if check else "")
                                + ". Two different lists: a choice the form allows can be refused."),
                    "fix": (f"Validate {field} against the same list the form loads (or make the form load "
                            "the list the endpoint checks)."),
                })
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.picker_failed", error=type(e).__name__)
        return []


def apply_grounding(parsed: dict, tenant_id: str = "") -> list:
    """Spec-generation hook. For each AI step whose answer must
    hold tenant record ids it was never given: add a 'context' object to that contract's
    request_body and one plain sentence to the producer and consumer steps, so the
    planner builds the data feed. Returns the findings (also kept on
    parsed['grounding_amended']). Never raises; mutates parsed in place."""
    try:
        if not isinstance(parsed, dict):
            return []
        todos = parsed.get("todos") or []
        rows = [{"idx": i, "title": (t or {}).get("title"), "description": (t or {}).get("description"),
                 "done_when": (t or {}).get("done_when")} for i, t in enumerate(todos) if isinstance(t, dict)]
        found = data_grounding(rows, parsed.get("contracts") or [])
        for f in found:
            c = next((c for c in parsed.get("contracts") or [] if isinstance(c, dict) and c.get("id") == f["contract"]), None)
            if not c:
                continue
            ents = f.get("entities") or []
            props = {f"{e}s": {"type": "array", "items": {"type": "object", "required": ["id", "name"],
                                                           "properties": {"id": {"type": ["integer", "string"]},
                                                                          "name": {"type": "string"}}}}
                     for e in ents}
            if "employee" in ents and "department" not in ents:
                props["departments"] = props.get("employees")
            sch = c.setdefault("schema", {})
            rb = sch.setdefault("request_body", {"type": "object", "properties": {}})
            rb.setdefault("properties", {})["context"] = {"type": "object", "properties": props,
                                                          "description": "the tenant records the AI may use (names + ids)"}
            names = ", ".join(sorted(props))
            ptxt = (f" Data for the AI: the request carries 'context' ({names}: names + ids of this tenant); the prompt "
                    "lists them and the AI may use only those ids.")
            ctxt = (f" Before each call to {f.get('route')}, load this tenant's {names} (names + ids, the same lists "
                    "the product's pickers show) and send them as 'context'.")
            pidx = (c.get("producer") or {}).get("todo_idx")
            if isinstance(pidx, int) and 0 <= pidx < len(todos) and isinstance(todos[pidx], dict):
                todos[pidx]["description"] = str(todos[pidx].get("description") or "") + ptxt
            for cons in c.get("consumers") or []:
                ci = (cons or {}).get("todo_idx")
                if isinstance(ci, int) and 0 <= ci < len(todos) and isinstance(todos[ci], dict):
                    todos[ci]["description"] = str(todos[ci].get("description") or "") + ctxt
        if found:
            parsed["grounding_amended"] = [{k: f.get(k) for k in ("contract", "route", "entities", "problem")}
                                           for f in found]
            _log.warning("spec_review_rules.grounding_amended", n=len(found),
                         contracts=[f.get("contract") for f in found])
        return found
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.apply_grounding_failed", error=type(e).__name__)
        return []


def workspace_files(ws: str, exts: tuple = (".py", ".cs"), max_files: int = 4000, max_bytes: int = 30_000_000) -> dict:
    """{rel: text} of the source files of a checkout (bounded). Never raises."""
    out: dict = {}
    total = 0
    try:
        for dp, dn, fn in os.walk(ws):
            dn[:] = [d for d in dn if d not in (".git", "node_modules", "bin", "obj", "venv", ".venv", "__pycache__",
                                                "dist", "build", "migrations", "Migrations")]
            for f in fn:
                if not f.endswith(exts):
                    continue
                p = os.path.join(dp, f)
                try:
                    sz = os.path.getsize(p)
                    if sz > 400_000 or total + sz > max_bytes:
                        continue
                    with open(p, encoding="utf-8", errors="ignore") as fh:
                        out[os.path.relpath(p, ws)] = fh.read()
                    total += sz
                except OSError as e:
                    _log.debug("spec_review_rules.read_failed", error=type(e).__name__)
                    continue
                if len(out) >= max_files:
                    return out
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_review_rules.workspace_files_failed", error=type(e).__name__)
    return out


def step_security_in_workspace(step: int, texts: list, ws: str, changed) -> list:
    """The step-level hook: the step's checkout + the files it changed."""
    if not security_requirements(texts):
        return []
    from v2.contracts import auth_scheme as _as  # noqa: PLC0415
    files = workspace_files(ws)
    ch = {str(c).replace("\\", "/") for c in changed or []} or None
    return step_security(step, texts, _as.route_auth_of(files), ch)


def step_security_for_todo(spec: dict, todo: dict, changed: list) -> list:
    """step-security-check (step-level hook): a step that EXPLICITLY asks for a credential
    (internal key / user token) is checked against the routes it serves in its own checkout.
    Best-effort, never raises; [] = nothing asked / nothing proven."""
    try:
        import json as _json  # noqa: PLC0415

        from v2 import workspace_pool  # noqa: PLC0415
        from v2.review_rules_run import step_texts  # noqa: PLC0415
        texts = step_texts(todo, spec.get("discovery"))
        if not security_requirements(texts):
            return []
        pids = todo.get("project_ids") or []
        if isinstance(pids, str):
            pids = _json.loads(pids or "[]")
        out: list = []
        for pid in pids[:2]:
            ws = workspace_pool.workspace_path(str(spec.get("id") or ""), pid)
            if workspace_pool.has_existing_checkout(ws):
                out += step_security_in_workspace(int(todo.get("order_idx") or 0) + 1, texts, ws, changed)
        if out:
            _log.warning("step_security.unmet", todo=str(todo.get("id"))[:24], n=len(out), problem=out[0]["problem"][:200])
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("step_security.skipped", error=type(e).__name__)
        return []


def acceptance_verdict(spec: dict, todo: dict, criteria: list, changed: list, shadow) -> dict:
    """The per-step acceptance verdict with the step-security findings folded in
    (reason security_requirement_unmet blocks the downgrade). None = nothing to judge."""
    sec = step_security_for_todo(spec, todo, changed)
    if not criteria and not sec:
        return None
    verdict = shadow(criteria, changed) if criteria else {
        "ok": True, "reason": "no_criteria", "detail": "", "score": 0.0, "verified_n": 0, "failed_n": 0,
        "unverifiable_n": 0, "failed_criteria": []}
    if not sec:
        return verdict
    return {**verdict, "ok": False, "reason": "security_requirement_unmet", "detail": sec[0]["problem"][:400],
            "failed_n": int(verdict.get("failed_n") or 0) + len(sec),
            "failed_criteria": [f["problem"][:300] for f in sec] + list(verdict.get("failed_criteria") or []),
            "security": [{x: f.get(x) for x in ("route", "file", "line", "problem", "fix")} for f in sec]}

__all__ = ["enabled", "security_requirements",
           "step_security", "data_grounding", "GROUNDING_RULE", "duplicate_creators",
           "picker_source_mismatch", "apply_grounding", "workspace_files",
           "step_security_in_workspace", "step_security_for_todo", "acceptance_verdict",
           "grounding_in_code", "has_client"]
