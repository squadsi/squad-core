"""v2/orchestration/manual_steps.py — plan steps that are NOT code changes.

Incident 2026-10-21 04:16-04:19 (session 94ea0801, Slack, super-admin): the
customer's MCP sign-in failed with "temporarily_unavailable". Discovery proved
it was not a code defect (the Auth Server's Redis cache was unreachable:
/health/redis → UnableToConnect) and spec_gen produced two todos that BOTH said
so in their own words — "fix the cache connection settings in the deployment
environment … settings change only" and "allow the auth server to reach the
cache through its security group on port 6379 … infrastructure change only".
The pipeline still executed them as code: the planner returned an empty plan
twice per todo (PLAN_REPAIR exhausted), 3/3 attempts burned, 0 PRs, and the
customer read a cut-off "⚠️ Step 1 of 2 — needs attention … غير…" plus "our
automatic planner didn't produce a concrete change … if you resend, add one
line on exactly what should change" — wrong advice: nothing in the code can
fix a deployment setting.

This module owns that class of step:

  A. classify_todo() — codeable vs MANUAL (deployment env vars / secrets / DNS /
     cloud console / security groups / third-party settings outside the repo),
     from the todo's own text + type, discovery/diagnosis evidence and repo
     docs. Conservative: a todo that names a repo file stays codeable unless it
     explicitly says it is not a code change.
     Manual steps are never executed or retried. They render as "🛠 Manual
     step" with exact instructions: which setting / env var, on which service,
     the value shape, and how to verify (e.g. GET …/health/redis → Healthy).
     tech_support readers get plain wording. When EVERY todo is manual nothing
     starts: the instructions are sent and the session closes honestly
     (session completed + data.outcome=completed_manual, spec
     no_changes_needed, todos skipped) — no PR is expected.
  B. runtime_detect() — a todo that still ends planner-empty / planner-blocked
     because it is non-codeable stops retrying and is reported as a settings
     change outside the code with the concrete instruction (never "resend with
     one more line").
  C. step_headline() — a step's main sentence is never cut with "…": the
     spec's short title (a rewrite) is used, else the full sentence.
  D. dependency notes — a codeable step that depends on a manual one is told
     so, and still runs (writing the code does not need the setting).

Integrated 2026-10-21 with the first cut (60b85752): its helpers live at the
bottom ("first-cut API") and stay wired — is_manual() (config_change + outside-
the-code signals + no repo file) joins classify_todo() in plan_for();
stamp_manual_milestones() marks a planner-empty/blocked milestone
"manual_step_required: <instructions>" (cause manual_step, no retry, 🧩 line);
step_title() is the never-cut step sentence used by the pipeline headers.

Kill switch: manual-steps off → legacy behaviour (every todo executes).
Default ON. Pure helpers never raise; async helpers log and fail open.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.manual_steps")


# ── text normalisation ───────────────────────────────────────────────────

_AR_MARKS = re.compile(r"[\u064B-\u0652\u0640]")   # harakat + tatweel
_AR_ALEF = re.compile(r"[\u0622\u0623\u0625]")      # آ أ إ → ا


def _norm(text: Any) -> str:
    """Lower-noise text for matching: Arabic diacritics dropped, alef forms
    folded (so "إعدادات"/"اعدادات" and "يغيّر"/"يغير" match one pattern)."""
    return _AR_ALEF.sub("\u0627", _AR_MARKS.sub("", str(text or "")))


def _as_dict(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            out = json.loads(v)
            return out if isinstance(out, dict) else {}
        except ValueError as e:
            _log.debug("manual_steps.bad_json", error=str(e)[:80])
    return {}


def _as_list(v: Any) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip():
        try:
            out = json.loads(v)
            return out if isinstance(out, list) else []
        except ValueError as e:
            _log.debug("manual_steps.bad_json_list", error=str(e)[:80])
    return []


# ── classification signals ───────────────────────────────────────────────

# The step (or the evidence) states it is NOT a code change. EN + AR (AR is
# matched on _norm()'d text, so it is written without hamza/diacritics).
_NONCODE_RX = re.compile(
    r"\bno (?:code|repo(?:sitory)?|source) changes?\b"
    r"|\bwithout (?:any )?code changes?\b"
    r"|\bnot a (?:code|software) (?:change|defect|bug|problem)\b"
    r"|\b(?:it|this) is not a (?:code )?(?:defect|bug)\b"
    r"|\b(?:settings?|config(?:uration)?|infra(?:structure)?|environment|deployment)[- ]only\b"
    r"|\b(?:settings?|config(?:uration)?|infrastructure|infra|network) changes? only\b"
    r"|\boutside (?:of )?(?:the |your )?(?:repo(?:sitory)?|code ?base|source code|code)\b"
    r"|\bcan(?:not|'t|’t| not) be (?:changed|fixed|done|modified|edited|set) (?:from|in|through|via) (?:the )?code\b"
    r"|\bdoes(?:n't|n’t| not) (?:change|touch|require|need) (?:any )?code\b"
    r"|\bno code (?:edit|modification|fix)s? (?:is |are )?(?:needed|required)\b"
    r"|تعديل اعدادات فقط|تعديل بنية تحتية فقط|تعديل في البنية التحتية فقط|تغيير اعدادات فقط"
    r"|بدون (?:اي )?تعديل (?:في )?(?:ال)?كود|دون (?:اي )?تعديل (?:في )?(?:ال)?كود"
    r"|لا يغير اي سلوك في الكود|لا يمكن تعديل(?:ها|ه) من الكود|لا يمكن (?:اصلاح|حل)(?:ها|ه) من الكود"
    r"|خارج الكود|خارج المستودع|ليس(?:ت)? (?:خطا|مشكلة|عيبا|عيب) في الكود|لا يتطلب(?: اي)? تعديلا? (?:في )?(?:ال)?كود",
    re.IGNORECASE,
)

# What kind of out-of-repo place the step targets. Order = render priority.
_KIND_PATTERNS: tuple = (
    ("env_config", re.compile(
        r"\benvironment variables?\b|\benv(?:ironment)? vars?\b"
        r"|\bdeployment (?:environment|settings|configuration|config)\b"
        r"|\benvironment (?:properties|settings|configuration)\b|\btask definition\b"
        r"|\b[A-Za-z][A-Za-z0-9]*__[A-Za-z0-9]+\b"
        r"|بيئة النشر|متغير(?:ات)? البيئة|اعدادات النشر|اعدادات بيئة", re.IGNORECASE)),
    ("network", re.compile(
        r"\bsecurity[- ]groups?\b|\bvpc\b|\bsubnets?\b|\binbound (?:rule|traffic|access)\b"
        r"|\bingress rules?\b|\bfirewall\b|\bnetwork acls?\b"
        r"|مجموعة الامان|مجموعات الامان|الشبكة الخاصة|اعدادات الشبكة|المسار الشبكي|جدار الحماية",
        re.IGNORECASE)),
    ("dns", re.compile(
        r"\bdns\b|\broute ?53\b|\bcname\b|\ban? a[- ]record\b|\bnameservers?\b", re.IGNORECASE)),
    ("secrets", re.compile(
        r"\bsecrets? manager\b|\bparameter store\b|\bkey ?vault\b"
        r"|\brotate (?:the )?(?:secret|key|token|password)\b|مدير الاسرار", re.IGNORECASE)),
    ("cloud_console", re.compile(
        r"\b(?:aws|azure|gcp|google cloud|cloud) (?:console|portal)\b|\biam (?:role|policy|permission)s?\b"
        r"|\belasticache\b|\belastic beanstalk\b|\bcloudfront (?:behaviou?r|distribution)s?\b"
        r"|\bs3 bucket polic|لوحة تحكم aws|وحدة تحكم aws", re.IGNORECASE)),
    ("third_party", re.compile(
        r"\b(?:stripe|paypal|google|apple|slack|github|twilio|sendgrid|firebase|auth0|okta|oauth app)\b"
        r".{0,30}\b(?:dashboard|console|developer settings|app settings|portal)\b", re.IGNORECASE)),
)

# A repo file the step would edit → codeable (infra-as-code lives in the repo).
# Markdown is deliberately NOT here: "as documented in docs/REDIS.md" is a
# reference, not a target.
_REPO_FILE_RX = re.compile(
    r"(?<![\w@/.-])(?:[\w.-]+/)*[\w-]+(?:\.[\w-]+)*\.(?:cs|csproj|sln|py|ts|tsx|js|jsx|mjs|cjs|vue|svelte"
    r"|json|ya?ml|tf|tfvars|xml|config|toml|ini|sh|go|rb|java|kt|php|html|css|scss|sql|gradle"
    r"|properties|razor|cshtml|dart|swift)\b|\bDockerfile\b|(?<![\w.])\.env(?:\.[\w-]+)?\b",
    re.IGNORECASE,
)

_CODE_TODO_TYPES = frozenset({"code_change", "migration", "test_update", "contract_update"})

# Planner outcomes that mean "no plan formed" (the path a non-code step dies on).
_PLANNER_EMPTY_MARKERS = (
    "planner_emitted_empty_plan", "planner blocked", "machine_plan has no",
    "research-only or placeholder", "plan_missing_executor_brief",
    "no_changes_needed", "fuzzy no-change", "plan_repair",
)


def _todo_data(todo: dict) -> dict:
    return _as_dict((todo or {}).get("data"))


def _todo_text(todo: dict) -> str:
    d = _todo_data(todo)
    parts = [
        d.get("title"), (todo or {}).get("title"), (todo or {}).get("description"),
        d.get("primary_artifact"), d.get("done_when"), (todo or {}).get("acceptance"),
    ]
    return _norm(" \n".join(str(p) for p in parts if p))


def _todo_type(todo: dict) -> str:
    return str(_todo_data(todo).get("todo_type") or (todo or {}).get("todo_type") or "").strip().lower()


def _specific_globs(todo: dict) -> bool:
    """True when the todo pins concrete repo paths (not the '**/*' catch-all)."""
    for g in _as_list(_todo_data(todo).get("touches_files_glob")):
        g = str(g or "").strip()
        if g and g not in ("**/*", "*", "**", "./**/*"):
            return True
    return False


def gather_evidence(spec: Optional[dict] = None, session: Optional[dict] = None) -> dict:
    """Discovery + diagnosis evidence for this request (spec.discovery column,
    else the session's discovery_* keys). Never raises."""
    ev: dict = {}
    try:
        ev.update({k: v for k, v in _as_dict((session or {}).get("data")).items()
                   if str(k).startswith("discovery_")})
        ev.update(_as_dict((spec or {}).get("discovery")))
    except (AttributeError, TypeError) as e:
        _log.debug("manual_steps.evidence_failed", error=str(e)[:120])
    rc = _as_dict(ev.get("discovery_root_cause"))
    texts = [
        str(ev.get("discovery_summary") or ""),
        str(rc.get("divergence") or ""), str(rc.get("minimal_fix_target") or ""),
        str(ev.get("discovery_diagnosis_conclusion") or ""),
    ]
    refs = [str(x) for x in (rc.get("evidence") or []) if isinstance(x, str)]
    return {"text": _norm("\n".join(t for t in texts if t)), "root_cause": rc,
            "evidence_refs": refs, "raw_summary": str(ev.get("discovery_summary") or "")}


def evidence_says_noncode(evidence: Optional[dict]) -> bool:
    return bool(_NONCODE_RX.search((evidence or {}).get("text") or ""))


def classify_todo(todo: dict, *, evidence: Optional[dict] = None) -> dict:
    """{"manual": bool, "kinds": [...], "reasons": [...]} — pure, never raises.

    MANUAL only when the step targets an out-of-repo place (env vars, security
    group, DNS, secret store, cloud console, third-party dashboard) AND either
      * the step itself says it is not a code change, or
      * it is a config_change and discovery/diagnosis concluded "no code
        change / outside the repo".
    Code-typed steps (code_change/migration/test_update/contract_update) stay
    codeable unless they say "not a code change" AND name no repo file; any
    step that names a repo file (or pins file globs) without saying so stays
    codeable too (infra-as-code is code)."""
    try:
        text = _todo_text(todo)
        kinds = [k for k, rx in _KIND_PATTERNS if rx.search(text)]
        if not kinds:
            return {"manual": False, "kinds": [], "reasons": ["no_out_of_repo_target"]}
        noncode = bool(_NONCODE_RX.search(text))
        repo_file = bool(_REPO_FILE_RX.search(text)) or _specific_globs(todo)
        ttype = _todo_type(todo)
        disc = evidence_says_noncode(evidence)
        reasons = [f"kinds={','.join(kinds)}", f"type={ttype or '?'}"]
        reasons += [r for r, on in (("step_says_not_code", noncode), ("evidence_says_not_code", disc),
                                    ("names_repo_file", repo_file)) if on]
        if ttype in _CODE_TODO_TYPES and (repo_file or not noncode):
            return {"manual": False, "kinds": kinds, "reasons": reasons + ["code_typed"]}
        if noncode:
            return {"manual": True, "kinds": kinds, "reasons": reasons}
        if ttype == "config_change" and disc and not repo_file:
            return {"manual": True, "kinds": kinds, "reasons": reasons}
        return {"manual": False, "kinds": kinds, "reasons": reasons}
    except (AttributeError, TypeError, ValueError) as e:
        _log.warning("manual_steps.classify_failed", error=str(e)[:160])
        return {"manual": False, "kinds": [], "reasons": ["classify_error"]}


# ── C: the step's main sentence, never cut ───────────────────────────────

_PROJ_ID_RX = re.compile(r"\s*\(\s*proj_[0-9a-fA-F]{8,}\s*\)|\bproj_[0-9a-fA-F]{8,}\b")
_SENTENCE_END_RX = re.compile(r"(?<=[.!?؟。])\s+")


def _clean(s: Any) -> str:
    return " ".join(_PROJ_ID_RX.sub(" ", str(s or "")).split())


def step_headline(todo: dict, *, max_len: int = 160) -> str:
    """The step's main sentence for customer messages — NEVER truncated with
    "…". Prefers the spec's short title (a rewrite of the step), else the first
    full sentence of the description when it fits, else the full description."""
    d = _todo_data(todo)
    title = _clean(d.get("title") or (todo or {}).get("title"))
    if title and len(title) <= max_len:
        return title
    desc = _clean((todo or {}).get("description"))
    if not desc:
        return title
    first = _SENTENCE_END_RX.split(desc, maxsplit=1)[0].strip()
    return first if first and len(first) <= max_len else desc


# ── instruction building ─────────────────────────────────────────────────

_ENVVAR_RX = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:__[A-Za-z0-9]+)+(?:/[A-Za-z0-9]+)*")
_UPPER_ENV_RX = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_UPPER_STOP = frozenset({"NO_CHANGES_NEEDED", "ASK_USER", "PLAN_REPAIR", "UNKNOWN_ERROR"})
_URL_RX = re.compile(r"https?://[^\s\"'`<>)\]}]+")
_HEALTH_PATH_RX = re.compile(r"(?<![\w/.-])/healthz?(?:/[\w.-]+)*")
_PORT_RX = re.compile(r"(?:\bport\b|المنفذ|منفذ)\s*:?\s*(\d{2,5})|:(\d{4,5})\b", re.IGNORECASE)
_STATUS_RX = re.compile(r"\"status\"\s*:\s*\"(\w+)\"")
_DOC_REF_RX = re.compile(r"((?:[\w.-]+/)*(?:docs?/[\w./-]+|README[\w.-]*)\.(?:md|markdown|txt|rst))", re.IGNORECASE)

_TECH = (
    ("redis", re.compile(r"\bredis\b|\belasticache\b|\bcache\b|الكاش|كاش|التخزين المؤقت", re.IGNORECASE), 6379),
    ("postgres", re.compile(r"\bpostgres(?:ql)?\b|\brds\b", re.IGNORECASE), 5432),
    ("mysql", re.compile(r"\bmysql\b|\bmariadb\b", re.IGNORECASE), 3306),
    ("mongo", re.compile(r"\bmongo(?:db)?\b", re.IGNORECASE), 27017),
)
_DEFAULT_PORTS = {name: port for name, _rx, port in _TECH}
# tech → (technical en, technical ar, plain en, plain ar)
_TARGET_NAMES = {
    "redis": ("the cache (Redis)", "الكاش (Redis)", "its temporary storage service", "خدمة التخزين المؤقت"),
    "postgres": ("the database", "قاعدة البيانات", "its database", "قاعدة البيانات"),
    "mysql": ("the database", "قاعدة البيانات", "its database", "قاعدة البيانات"),
    "mongo": ("the database", "قاعدة البيانات", "its database", "قاعدة البيانات"),
    "": ("the dependency", "الخدمة المعتمد عليها", "the service it depends on", "الخدمة التي يعتمد عليها"),
}


def _detect_tech(*texts: str) -> tuple[str, int]:
    for text in texts:
        for name, rx, port in _TECH:
            if rx.search(text or ""):
                return name, port
    return "", 0


def extract_setting_groups(text: str) -> list[list[str]]:
    """Env-var names named in the text, grouped: "Redis__Host/Port/Ssl/Password"
    → [Redis__Host, Redis__Port, Redis__Ssl, Redis__Password]. Order kept,
    duplicates dropped."""
    groups: list[list[str]] = []
    seen: set[str] = set()
    for m in _ENVVAR_RX.finditer(text or ""):
        base, *more = m.group(0).split("/")
        prefix = base.rsplit("__", 1)[0]
        names = [n for n in [base] + [f"{prefix}__{p}" for p in more if p] if n not in seen]
        if names:
            seen.update(names)
            groups.append(names)
    for m in _UPPER_ENV_RX.finditer(text or ""):
        tok = m.group(0)
        if tok in seen or tok in _UPPER_STOP or len(tok) < 5:
            continue
        seen.add(tok)
        groups.append([tok])
    return groups


def value_shape(name: str, *, tech: str = "", port: int = 0) -> tuple[str, str]:
    """(en, ar) description of the value a setting must hold."""
    low = (name or "").lower()
    last = re.split(r"__|_", low)[-1] if low else ""
    port_s = str(port or _DEFAULT_PORTS.get(tech) or "")
    if last in ("host", "hostname", "server", "endpoint", "address", "addr"):
        if tech == "redis":
            return ("hostname only — the cache's primary endpoint, e.g. `master.<name>.cache.amazonaws.com`; "
                    "no `redis://`, no port",
                    "اسم المضيف فقط — نقطة الاتصال الأساسية للكاش، مثل `master.<name>.cache.amazonaws.com`؛ "
                    "بدون `redis://` وبدون المنفذ")
        return ("hostname only — the server's DNS name, no scheme, no port",
                "اسم المضيف فقط — اسم الخادم (DNS)، بدون البروتوكول وبدون المنفذ")
    if last == "port":
        return (f"a number — `{port_s or '<port>'}`", f"رقم — `{port_s or '<port>'}`")
    if last in ("ssl", "tls", "usessl", "enablessl", "usetls"):
        return ("`true` or `false` — must match the server (`true` when in-transit encryption is enabled)",
                "`true` أو `false` — يجب أن يطابق الخادم (`true` إذا كان التشفير أثناء النقل مفعّلاً)")
    if last in ("password", "pass", "pwd", "token", "authtoken", "secret", "key", "apikey"):
        return ("the real secret value — store it as a secret/environment value, never in the repo",
                "القيمة السرية الحقيقية — تُحفظ كقيمة سرية في البيئة، وليس في المستودع أبداً")
    if "connectionstring" in low.replace("_", "") or (tech == "redis" and last == "redis"):
        if tech == "redis":
            v = f"`<host>:{port_s or 6379},ssl=true,password=<auth-token>,abortConnect=false`"
            return (f"one connection string — {v} (ssl must match the server)",
                    f"سلسلة اتصال واحدة — {v} (قيمة ssl يجب أن تطابق الخادم)")
        if tech in ("postgres", "mysql"):
            v = f"`Host=<host>;Port={port_s};Database=<db>;Username=<user>;Password=<secret>`"
            return (f"one connection string — {v}", f"سلسلة اتصال واحدة — {v}")
        return ("the full production connection string", "سلسلة الاتصال الكاملة لبيئة الإنتاج")
    if last.endswith("url") or last.endswith("uri"):
        return ("the full URL, e.g. `https://…`", "الرابط الكامل، مثل `https://…`")
    return ("the correct production value", "القيمة الصحيحة لبيئة الإنتاج")


def docs_hints(files: dict, names: list[str], *, limit: int = 3) -> list[dict]:
    """Lines of repo docs (path → text) that mention any of `names` —
    {"path", "line"}; pure. Lets the instruction cite what the repo documents
    about a setting (e.g. docs/REDIS.md)."""
    out: list[dict] = []
    wanted = [n for n in (names or []) if n]
    if not wanted or not isinstance(files, dict):
        return out
    for path, text in files.items():
        if not isinstance(text, str):
            continue
        for ln in text.splitlines():
            s = ln.strip()
            if s and any(n in s for n in wanted):
                out.append({"path": str(path), "line": s[:220]})
                break
        if len(out) >= limit:
            break
    return out


def read_repo_docs(root: str, *, max_files: int = 30, max_bytes: int = 200_000) -> dict:
    """Best-effort read of <root>/README*.md + <root>/docs/**/*.md. Never raises."""
    out: dict = {}
    try:
        if not root or not os.path.isdir(root):
            return out
        cands = [os.path.join(root, n) for n in sorted(os.listdir(root))
                 if n.lower().startswith("readme") and n.lower().endswith(".md")]
        docs = os.path.join(root, "docs")
        if os.path.isdir(docs):
            for dp, _dn, fns in os.walk(docs):
                cands += [os.path.join(dp, fn) for fn in sorted(fns) if fn.lower().endswith((".md", ".markdown"))]
        for p in cands[:max_files]:
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    out[os.path.relpath(p, root)] = fh.read(max_bytes)
            except OSError as e:
                _log.debug("manual_steps.doc_read_failed", path=p[-80:], error=str(e)[:80])
    except OSError as e:
        _log.debug("manual_steps.docs_scan_failed", error=str(e)[:120])
    return out


def _project_ids(todo: dict) -> list:
    return _as_list(_todo_data(todo).get("edit_project_ids")) or _as_list((todo or {}).get("project_ids"))


def _project_name(todo: dict, projects: Optional[dict]) -> str:
    for pid in _project_ids(todo):
        name = str(((projects or {}).get(pid) or {}).get("name") or "").strip()
        if name:
            return name
    return ""


def _repo_root_for(todo: dict, spec: Optional[dict], projects: Optional[dict]) -> str:
    """A local checkout of the todo's project if one exists on this host."""
    for pid in _project_ids(todo):
        proj = (projects or {}).get(pid) or {}
        for key in ("local_path", "repo_path", "path"):
            p = str(proj.get(key) or "")
            if p and os.path.isdir(p):
                return p
        try:
            from v2 import workspace_pool as _wp  # noqa: PLC0415
            spec_id = str((spec or {}).get("id") or "")
            if spec_id:
                p = _wp.workspace_path(spec_id, pid)
                if p and os.path.isdir(p):
                    return p
        except Exception as e:  # noqa: BLE001
            _log.debug("manual_steps.repo_root_failed", error=str(e)[:80])
    return ""


def _depends_on(todo: dict) -> list[str]:
    deps = [str(x) for x in _as_list(_todo_data(todo).get("depends_on_todos")) if x not in (None, "")]
    if (todo or {}).get("depends_on_todo_id"):
        deps.append(str(todo["depends_on_todo_id"]))
    return deps


def build_step(todo: dict, *, evidence: Optional[dict] = None, projects: Optional[dict] = None,
               kinds: Optional[list] = None, idx: Optional[int] = None,
               repo_docs: Optional[dict] = None) -> dict:
    """Everything a human needs to do the step by hand. JSON-serialisable."""
    evidence = evidence or {}
    d = _todo_data(todo)
    text = _todo_text(todo)
    ev_text = evidence.get("text") or ""
    summary = evidence.get("raw_summary") or ""
    kinds = list(kinds or classify_todo(todo, evidence=evidence).get("kinds") or [])
    tech, default_port = _detect_tech(text, ev_text)
    port = 0
    for src in (text, ev_text):
        m = _PORT_RX.search(src or "")
        if m:
            port = int(m.group(1) or m.group(2))
            break
    port = port or default_port
    raw_todo = " \n".join(str(x) for x in (
        d.get("primary_artifact"), (todo or {}).get("description"), d.get("title")) if x)
    alt_src = _norm(raw_todo)
    groups = extract_setting_groups(raw_todo)
    if not groups and "env_config" in kinds:
        rc = evidence.get("root_cause") or {}
        alt_src = " ".join(str(x) for x in (rc.get("minimal_fix_target"), rc.get("divergence"), summary) if x)
        groups = extract_setting_groups(alt_src)
    alternatives = len(groups) > 1 and bool(re.search(r"\bor\b|\sاو\s", _norm(alt_src)))
    urls = [u.rstrip(".,;") for u in _URL_RX.findall(raw_todo) + _URL_RX.findall(summary)]
    verify_url = next((u for u in urls if "/health" in u), "")
    if not verify_url:
        hp = _HEALTH_PATH_RX.search(raw_todo) or _HEALTH_PATH_RX.search(summary)
        if hp:
            m = re.match(r"https?://[^/\s]+", next(iter(urls), ""))
            verify_url = (m.group(0) if m else "") + hp.group(0)
    mh = re.match(r"https?://([^/:\s]+)", verify_url or next(iter(urls), ""))
    sm = _STATUS_RX.search(summary)
    docs: list[str] = []
    for ref in list(evidence.get("evidence_refs") or []) + [summary]:
        for m in _DOC_REF_RX.finditer(str(ref)):
            if m.group(1) not in docs:
                docs.append(m.group(1))
    hints = docs_hints(repo_docs or {}, [n for g in groups for n in g])
    docs += [h["path"] for h in hints if h["path"] not in docs]
    return {
        "todo_id": str((todo or {}).get("id") or ""),
        "stable_id": str(d.get("stable_id") or ""),
        "idx": idx,
        "title": step_headline(todo),
        "description": " ".join(str((todo or {}).get("description") or "").split()),
        "done_when": " ".join(str(d.get("done_when") or (todo or {}).get("acceptance") or "").split()),
        "kinds": kinds,
        "service": _project_name(todo, projects),
        "host": mh.group(1) if mh else "",
        "tech": tech,
        "port": port,
        "settings": groups,
        "alternatives": alternatives,
        "verify_url": verify_url,
        "current_status": sm.group(1) if sm else "",
        "docs": docs[:3],
        "doc_lines": hints,
        "depends_on": _depends_on(todo),
        "milestone_ids": [],
    }


# ── rendering ────────────────────────────────────────────────────────────

def _bi(word: str) -> str:
    """Arabic "with/of" prefix: بالكاش / بـAuth Server."""
    return ("ب" + word) if _ARABIC_RX.match(word or "") else ("بـ" + word)


def _li(word: str) -> str:
    """Arabic "for/to" prefix: للخدمة / لخادم / لـAuth Server."""
    if word.startswith("ال"):
        return "لل" + word[2:]
    return ("ل" + word) if _ARABIC_RX.match(word or "") else ("لـ" + word)


def _svc(step: dict, ar: bool) -> str:
    s, h = step.get("service") or "", step.get("host") or ""
    if s and h:
        return f"{s} ({h})"
    return s or h or ("الخدمة" if ar else "the service")


def _the(name: str) -> str:
    """'Auth Server' -> 'the Auth Server'; 'the service' stays (no 'the the')."""
    return name if name.lower().startswith("the ") else "the " + name


def _settings_line(step: dict, ar: bool) -> str:
    rendered = [" + ".join(f"`{n}`" for n in g) for g in step.get("settings") or []]
    if not rendered:
        return ""
    alt = bool(step.get("alternatives")) and len(rendered) > 1
    if ar:
        return ("أحد الخيارات (حسب ما تقرؤه الخدمة): " + " أو ".join(rendered)) if alt else "، ".join(rendered)
    if alt:
        return "one of (whichever the service reads): " + ", ".join(rendered[:-1]) + ", or " + rendered[-1]
    return ", ".join(rendered)


_WHERE_OTHER = {
    "dns": ("your DNS provider (e.g. Route 53)", "مزوّد DNS لديك (مثل Route 53)"),
    "secrets": ("the secret store the service reads (e.g. AWS Secrets Manager / Parameter Store)",
                "مخزن الأسرار الذي تقرأ منه الخدمة (مثل AWS Secrets Manager أو Parameter Store)"),
    "cloud_console": ("the cloud console (e.g. the AWS console)", "لوحة تحكم السحابة (مثل لوحة تحكم AWS)"),
    "third_party": ("that provider's dashboard", "لوحة تحكم ذلك المزوّد"),
    "env_config": ("the environment variables of the service's deployment, then restart it",
                   "متغيرات البيئة في نشر الخدمة، ثم أعد تشغيلها"),
}


def _verify_text(step: dict, ar: bool) -> str:
    url, cur = step.get("verify_url") or "", step.get("current_status") or ""
    if url:
        now = ((f"؛ حالياً يرجع `{cur}`" if ar else f"; today it returns `{cur}`") if cur else "")
        return (f"`GET {url}` ← يجب أن يرجع `Healthy` (HTTP 200){now}." if ar
                else f"`GET {url}` → should return `Healthy` (HTTP 200){now}.")
    return step.get("done_when") or ("أعد تجربة ما كان يفشل وتأكد أنه يعمل." if ar
                                     else "retry what was failing and confirm it works.")


def _render_technical(step: dict, ar: bool, number: Optional[int]) -> list[str]:
    n = f" {number}" if number else ""
    tech = step.get("tech") or ""
    t_en, t_ar = _TARGET_NAMES.get(tech, _TARGET_NAMES[""])[:2]
    svc = _svc(step, ar)
    port = step.get("port") or ""
    kinds = step.get("kinds") or []
    out = [f"🛠 *خطوة يدوية{n}: {step.get('title')}*" if ar else f"🛠 *Manual step{n}: {step.get('title')}*",
           "_هذه إعدادات خارج الكود، لذلك لن أنفّذها ولن أعيد محاولتها._" if ar
           else "_This is a setting outside the code, so I won't run or retry it._"]
    sline = _settings_line(step, ar)
    covered = False
    if "env_config" in kinds and sline:
        covered = True
        out.append(f"• *المطلوب:* اضبط إعداد الاتصال الذي يقرؤه {svc} للوصول إلى {t_ar} — {sline}." if ar
                   else f"• *What to change:* set the connection setting {svc} reads to reach {t_en} — {sline}.")
        for g in step.get("settings") or []:
            for name in g:
                en, a = value_shape(name, tech=tech, port=int(port or 0))
                out.append(f"   – `{name}`: {a if ar else en}")
        out.append(f"• *أين:* متغيرات البيئة في نشر {svc} (مثل Elastic Beanstalk ← Configuration ← Environment "
                   "properties، أو تعريف مهمة ECS)، ثم أعد تشغيل الخدمة لتقرأ القيم الجديدة." if ar
                   else f"• *Where:* the environment variables of {_the(svc)} deployment (e.g. Elastic Beanstalk → "
                   "Configuration → Environment properties, or the ECS task definition), then restart/redeploy "
                   "it so it picks them up.")
    if "network" in kinds:
        covered = True
        p = port or "<port>"
        out.append(f"• *المطلوب:* في مجموعة الأمان (Security Group) الخاصة {_bi(t_ar)} أضف قاعدة دخول (Inbound): "
                   f"TCP {p} من مجموعة الأمان الخاصة {_bi(svc)}، وتأكد أن الاثنين في نفس الـVPC (أو في شبكات فرعية "
                   "متصلة)." if ar
                   else f"• *What to change:* on the security group of {t_en} add an inbound rule: TCP {p} from "
                   f"the security group of {svc}; both must be in the same VPC (or routed subnets).")
        out.append(f"• *أين:* لوحة تحكم AWS ← EC2 ← Security Groups (المجموعة المرتبطة {_bi(t_ar)})." if ar
                   else f"• *Where:* AWS console → EC2 → Security Groups (the group attached to {t_en}).")
    if not covered:
        kind = next((k for k in kinds if k in _WHERE_OTHER), "cloud_console")
        out.append(("• *المطلوب:* " if ar else "• *What to change:* ") + (step.get("description") or step.get("title") or ""))
        out.append(("• *أين:* " if ar else "• *Where:* ") + _WHERE_OTHER[kind][1 if ar else 0] + ".")
    out.append(("• *للتحقق:* " if ar else "• *Check it worked:* ") + _verify_text(step, ar))
    if step.get("docs"):
        refs = ("، " if ar else ", ").join(f"`{x}`" for x in step["docs"])
        out.append(f"• *موثّق في المستودع:* {refs}" if ar else f"• *Documented in the repo:* {refs}")
    return out


def _render_plain(step: dict, ar: bool, number: Optional[int]) -> list[str]:
    """tech_support wording: no env-var names, no cloud jargon — what to ask
    the hosting admin for, and how to check."""
    n = f" {number}" if number else ""
    p_en, p_ar = _TARGET_NAMES.get(step.get("tech") or "", _TARGET_NAMES[""])[2:]
    svc = step.get("service") or ("الخدمة" if ar else "the service")
    kinds = step.get("kinds") or []
    out = [f"🛠 *خطوة تحتاج تعديل إعدادات (وليس الكود){n}: {step.get('title')}*" if ar
           else f"🛠 *Step that needs a settings change (not code){n}: {step.get('title')}*",
           "• هذا لا يُصلح من الكود — إنه إعداد في مكان استضافة الخدمة. أرسل هذه الخطوة لمن يدير الاستضافة "
           "عندكم (مثل مسؤول حساب AWS)." if ar
           else "• This isn't fixed in the code — it's a setting where the service is hosted. Please forward "
           "this step to whoever manages your hosting (for example your AWS administrator)."]
    asks = []
    if "env_config" in kinds:
        asks.append(f"تصحيح إعدادات اتصال {svc} {_bi(p_ar)} (العنوان والمنفذ والتشفير وكلمة المرور)" if ar
                    else f"correct the settings {svc} uses to connect to {p_en} (address, port, encryption, password)")
    if "network" in kinds:
        asks.append(f"السماح {_li(svc)} بالوصول إلى {p_ar} عبر الشبكة" if ar
                    else f"allow {svc} to reach {p_en} over the network")
    if not asks:
        asks.append(step.get("description") or step.get("title") or "")
    out.append(("• المطلوب منهم: " + "، و".join(asks)) if ar else ("• What they need to do: " + "; and ".join(asks)))
    if step.get("verify_url"):
        out.append(f"• للتأكد: افتح {step['verify_url']} — يجب أن تظهر كلمة Healthy." if ar
                   else f"• How to check: open {step['verify_url']} — it should say Healthy.")
    elif step.get("done_when"):
        out.append(("• للتأكد: " if ar else "• How to check: ") + step["done_when"])
    return out


def _is_ar(lang: str) -> bool:
    return (lang or "").lower().startswith("ar")


def render_step(step: dict, *, lang: str = "en", technical: bool = True, number: Optional[int] = None) -> str:
    ar = _is_ar(lang)
    lines = _render_technical(step, ar, number) if technical else _render_plain(step, ar, number)
    return "\n".join(line for line in lines if line)


def dependency_notes(manual: list[dict], codeable: list[dict], lang: str = "en") -> list[str]:
    """D — codeable steps that depend on a manual one: said plainly; they
    still run (writing the code doesn't need the setting)."""
    ar = _is_ar(lang)
    keys: dict = {}
    for s in manual or []:
        for k in (s.get("todo_id"), s.get("stable_id"), s.get("idx")):
            if k not in (None, ""):
                keys[str(k)] = s
    out = []
    for c in codeable or []:
        hit = next((keys[str(k)] for k in (c.get("depends_on") or []) if str(k) in keys), None)
        if hit is not None:
            out.append(
                f"• الخطوة «{c.get('title')}» تعتمد على الخطوة اليدوية «{hit.get('title')}» — سأنفّذ جزء الكود "
                "الآن، وسيعمل بالكامل بعد تطبيق الخطوة اليدوية." if ar
                else f"• “{c.get('title')}” depends on the manual step “{hit.get('title')}” — I'm doing the code "
                "part now; it fully works once the manual step is applied.")
    return out


def _numbered(steps: list[dict], lang: str, technical: bool) -> list[str]:
    out = []
    for i, s in enumerate(steps, 1):
        out += [render_step(s, lang=lang, technical=technical, number=i if len(steps) > 1 else None), ""]
    return out


def render_all_manual_message(steps: list[dict], *, lang: str = "en", technical: bool = True,
                              code_ok: bool = False) -> str:
    """Every step is manual: nothing will run, the request closes, no PR.
    `code_ok` = discovery/diagnosis concluded the code works as designed."""
    ar = _is_ar(lang)
    if code_ok:
        intro = ("راجعت الكود: يعمل كما صُمم، والمشكلة في الإعدادات. هذه الخطوات بالضبط:" if ar
                 else "I checked the code: it works as designed — the problem is in the settings. Here is "
                 "exactly what to do:")
    else:
        intro = ("هذه الخطوات إعدادات خارج الكود، فلا يوجد ما أغيّره في المستودع. هذه الخطوات بالضبط:" if ar
                 else "These steps are settings outside the code, so there is nothing for me to change in the "
                 "repository. Here is exactly what to do:")
    parts = ["🛠 *لا يلزم أي تعديل في الكود — المطلوب تعديل إعدادات خارج الكود.*" if ar
             else "🛠 *No code change is needed — this needs a settings change outside the code.*", intro, ""]
    parts += _numbered(steps, lang, technical)
    parts.append(
        "أغلقت هذا الطلب بدون Pull Request لأنه لا يوجد شيء يتغير في الكود. إذا أردت أيضاً تعديلاً في الكود "
        "(مثل رسالة خطأ أوضح، أو بديل مؤقت عندما لا تتوفر الخدمة)، أرسله كطلب جديد." if ar
        else "I've closed this request without a pull request because nothing in the code needs to change. "
        "If you also want a code change (for example a clearer error message, or a fallback while the "
        "service is unavailable), send it as a new request.")
    return "\n".join(parts).strip()


def render_mixed_message(manual: list[dict], codeable: list[dict], *, lang: str = "en",
                         technical: bool = True) -> str:
    """Some steps are manual: listed with instructions and NOT run; the code
    steps run now."""
    ar = _is_ar(lang)
    k, n = len(manual), len(manual) + len(codeable)
    parts = [f"🛠 *{k} من {n} خطوات يدوية (إعدادات خارج الكود) — لن أنفّذها، وهذه تعليماتها بالضبط:*" if ar
             else f"🛠 *{k} of {n} steps are manual (settings outside the code) — I won't run them; here is "
             "exactly what to do:*", ""]
    parts += _numbered(manual, lang, technical)
    parts.append("أعمل الآن على خطوات الكود:" if ar else "I'm working on the code steps now:")
    parts += [f"• {c.get('title')}" for c in codeable]
    notes = dependency_notes(manual, codeable, lang)
    if notes:
        parts += [""] + notes
    parts += ["", "سأرسل النتيجة عند الانتهاء." if ar else "I'll send the result when they're done."]
    return "\n".join(parts).strip()


def render_final_block(steps: list[dict], *, technical: bool = True) -> str:
    """English block for the final summary (the summary is English-literal and
    localized downstream as one message)."""
    if not steps:
        return ""
    s = "s" if len(steps) != 1 else ""
    lines = [f"🛠 *Still needed on your side — {len(steps)} settings change{s} outside the code "
             "(no code change can do this):*", ""]
    return "\n".join(lines + _numbered(steps, "en", technical)).rstrip()


def render_preview_block(step: dict, idx: int, total: int, *, technical: bool = True) -> str:
    """Per-step message for a step found non-codeable at runtime: honest, with
    the concrete instruction; no "resend" advice."""
    return (f"\n🛠 *Step {idx + 1} of {total} — a settings change outside the code*\n"
            + render_step(step, lang="en", technical=technical)
            + "\n_No code change can fix this part, so I stopped retrying it._")


# Customer copy when a failure string itself says "can't be done in code".
NONCODE_BLURB = (
    "this part is a settings change outside the code (for example the app's hosting environment or "
    "network rules), so no code change can fix it — someone with access to where the app is hosted "
    "needs to apply that setting"
)


def error_says_noncode(error_text: str) -> bool:
    """A planner block whose own prose says the change is outside the code AND
    names an out-of-repo place."""
    t = _norm(error_text or "")
    return bool(_NONCODE_RX.search(t)) and any(rx.search(t) for _k, rx in _KIND_PATTERNS)


# ── context helpers ──────────────────────────────────────────────────────

_ARABIC_RX = re.compile(r"[\u0600-\u06FF]")


def session_lang(session: Optional[dict], spec: Optional[dict] = None) -> str:
    lang = str(_as_dict(_as_dict((session or {}).get("data")).get("anchor")).get("lang") or "").strip().lower()
    if lang:
        return lang
    msg = str((spec or {}).get("user_message") or "")
    letters = re.findall(r"[^\W\d_]", msg)
    return "ar" if letters and len(_ARABIC_RX.findall(msg)) * 2 >= len(letters) else "en"


def reader_is_technical(phone: str, tenant_id: str = "") -> bool:
    try:
        from v2 import audience  # noqa: PLC0415
        return audience.level_for(phone or "", tenant_id or None) == audience.TECHNICAL
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.audience_failed", error=str(e)[:80])
        return True


def plan_for(*, spec: Optional[dict], todos: list[dict], session: Optional[dict] = None,
             projects: Optional[dict] = None) -> dict:
    """Split todos → {"manual": [step], "codeable": [lite step], "verdicts": {id: verdict}}.
    Never raises (on error everything is codeable = legacy behaviour)."""
    out: dict = {"manual": [], "codeable": [], "verdicts": {}, "code_ok": False}
    try:
        ev = gather_evidence(spec, session)
        out["code_ok"] = evidence_says_noncode(ev)
        for i, t in enumerate(todos or []):
            v = classify_todo(t, evidence=ev)
            if not v["manual"] and is_manual(t):  # first-cut rule (60b85752): config_change + signals, no repo file
                v = {**v, "manual": True, "reasons": list(v.get("reasons") or []) + ["first_cut_is_manual"]}
            out["verdicts"][str((t or {}).get("id") or i)] = v
            if v["manual"]:
                root = _repo_root_for(t, spec, projects)
                out["manual"].append(build_step(t, evidence=ev, projects=projects, kinds=v["kinds"], idx=i,
                                                repo_docs=read_repo_docs(root) if root else None))
            else:
                out["codeable"].append({"todo_id": str((t or {}).get("id") or ""), "idx": i,
                                        "title": step_headline(t), "depends_on": _depends_on(t)})
        _add_dag_deps(out, spec)
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.plan_failed", error=str(e)[:160])
        return {"manual": [], "codeable": [], "verdicts": {}}
    return out


def _add_dag_deps(plan: dict, spec: Optional[dict]) -> None:
    """spec_gen's explicit DAG ({prerequisite, dependent} indices) → depends_on."""
    by_idx = {c.get("idx"): c for c in plan.get("codeable") or []}
    for dep in _as_list(_as_dict((spec or {}).get("analysis")).get("dag")):
        if not isinstance(dep, dict):
            continue
        try:
            pre, dnt = int(dep.get("prerequisite", -1)), int(dep.get("dependent", -1))
        except (TypeError, ValueError) as e:
            _log.debug("manual_steps.bad_dag_dep", error=str(e)[:80])
            continue
        if dnt in by_idx and pre >= 0:
            by_idx[dnt].setdefault("depends_on", []).append(str(pre))


# ── A: approval card ─────────────────────────────────────────────────────

def decorate_todos_for_card(todos: list[dict], plan: dict) -> list[dict]:
    """Copies of todos whose card title says it's a manual step."""
    manual_ids = {s.get("todo_id") for s in plan.get("manual") or []}
    out = []
    for t in todos or []:
        if str((t or {}).get("id") or "") in manual_ids:
            d = dict(_todo_data(t))
            d["title"] = f"🛠 Manual step (outside the code) — {step_headline(t)}"
            d["todo_type"] = "config_change"
            t = {**t, "data": d}
        out.append(t)
    return out


def card_block(plan: dict, *, technical: bool = True) -> str:
    manual, codeable = plan.get("manual") or [], plan.get("codeable") or []
    if not manual:
        return ""
    lines = ["🛠 *Manual steps — outside the code. I won't run these; here is exactly what to do:*", ""]
    lines += _numbered(manual, "en", technical)
    notes = dependency_notes(manual, codeable, "en")
    if notes:
        lines += notes + [""]
    if not codeable:
        lines += ["Nothing in the code needs to change for this — approving just closes the request with "
                  "these steps (no pull request).", ""]
    return "\n".join(lines).rstrip()


def _block_gap_on() -> bool:
    try:
        from v2 import fixed_sentences as _fx  # noqa: PLC0415
        return _fx.enabled()
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.gap_flag_failed", error=type(e).__name__)
        return True


def insert_before_tail(card: str, block: str) -> str:
    """Put `block` above the card's '---' + button tail (never inside it)."""
    if not block:
        return card
    lines = card.split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == "---":
            # a blank line above the block (the Advisor card glued
            # «*🔀 ترتيب الدمج والنشر*» to the ℹ️ line above it)
            gap = [""] if i and lines[i - 1].strip() and _block_gap_on() else []
            return "\n".join(lines[:i] + gap + [block, ""] + lines[i:])
    m = re.search(r"\n[ \t]*\u2705[^\n]*\n[ \t]*\U0001f4dd", card)  # no '---': above the ✅/📝 buttons
    if m:
        return card[:m.start()].rstrip() + "\n\n" + block + "\n" + card[m.start():]
    return card + "\n\n" + block


def decorate_approval_card(render: Callable[[list], str], spec: dict, todos: list[dict], *,
                           projects: Optional[dict] = None, technical: bool = True) -> str:
    """Render the approval card with manual steps marked + their instructions.
    `render(todos)` is the existing renderer. Flag off / no manual step →
    exactly the legacy card."""
    plan = plan_for(spec=spec, todos=todos, projects=projects)
    if not plan["manual"]:
        return render(todos)
    try:
        return insert_before_tail(render(decorate_todos_for_card(todos, plan)), card_block(plan, technical=technical))
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.card_failed", error=str(e)[:160])
        return render(todos)


# ── A: closing an all-manual request / starting a mixed one ──────────────

_MS_DONE = ("complete", "cancelled", "skipped", "failed")


def _skip_todo(todo_id: str) -> list[str]:
    """Todo → skipped, its open milestones → skipped. Returns milestone ids."""
    from v2.spec import list_milestones_for_todo, update_milestone_status, update_todo  # noqa: PLC0415
    mids = []
    try:
        for m in list_milestones_for_todo(todo_id) or []:
            mids.append(m.get("id"))
            if (m.get("status") or "") not in _MS_DONE:
                update_milestone_status(m.get("id"), "skipped", error="manual_step: outside the code")
    except Exception as e:  # noqa: BLE001 — the todo itself is still skipped below
        _log.warning("manual_steps.milestone_skip_failed", todo=str(todo_id)[:16], error=str(e)[:160])
    update_todo(todo_id, state="skipped", data={"manual_step": True, "skip_reason": "manual step outside the code"})
    return [x for x in mids if x]


def _persist_manual_close(*, sid: str, spec: dict, steps: list[dict]) -> None:
    """Honest terminal state for an all-manual request: todos skipped, spec
    no_changes_needed (nothing in code), session completed with
    data.outcome=completed_manual. Each write is independent + logged."""
    for s in steps:
        try:
            s["milestone_ids"] = _skip_todo(s["todo_id"])
        except Exception as e:  # noqa: BLE001
            _log.warning("manual_steps.todo_skip_failed", sid=sid[:12], error=str(e)[:160])
    try:
        from v2.spec import update_spec  # noqa: PLC0415
        update_spec(str(spec.get("id") or ""), state="no_changes_needed",
                    analysis={"outcome": "completed_manual", "manual_steps": steps})
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.spec_state_failed", sid=sid[:12], error=str(e)[:160])
    try:
        from . import session_manager  # noqa: PLC0415
        session_manager.update(sid, data={"outcome": "completed_manual",
                                          "manual_steps": {"steps": steps, "all_manual": True}})
        session_manager.close(sid, "completed")
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.session_close_failed", sid=sid[:12], error=str(e)[:160])


def _load_projects() -> dict:
    try:
        from identity.resolver import load_json  # noqa: PLC0415
        return load_json("projects") or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.projects_load_failed", error=str(e)[:80])
        return {}


def _load_session(sid: str) -> dict:
    try:
        import db  # noqa: PLC0415
        return db.get_v2_session_by_id(sid) or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.session_load_failed", error=str(e)[:80])
        return {}


async def _mark_attention(sid: str) -> None:
    try:
        from v2 import request_status as _rs  # noqa: PLC0415
        await _rs.mark(sid, _rs.ATTENTION, force=True)
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.status_mark_failed", error=str(e)[:80])


async def close_if_all_manual(*, spec: dict, todos: list[dict], sid: str, phone: str, channel: str,
                              chat_id: str, wa_send: Callable, projects: Optional[dict] = None,
                              tenant_id: str = "", session: Optional[dict] = None) -> bool:
    """Spec-time gate: when EVERY todo is manual, send the instructions instead
    of an approval card and close the session honestly. True when handled."""
    if not todos:
        return False
    try:
        if session is None:
            session = _load_session(sid)
        plan = plan_for(spec=spec, todos=todos, session=session, projects=projects)
        if not plan["manual"] or plan["codeable"]:
            return False
        msg = render_all_manual_message(plan["manual"], lang=session_lang(session, spec),
                                        technical=reader_is_technical(phone, tenant_id), code_ok=plan["code_ok"])
        await wa_send(phone, msg, channel, chat_id)
        _persist_manual_close(sid=sid, spec=spec, steps=plan["manual"])
        await _mark_attention(sid)
        _log.info("manual_steps.all_manual_closed", sid=sid[:12], spec_id=str(spec.get("id") or "")[:16],
                  steps=len(plan["manual"]))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.close_all_manual_failed", sid=sid[:12], error=str(e)[:160])
        return False


async def prepare_execution(*, session: dict, spec: dict, todos: list[dict], wa_send: Callable,
                            projects: Optional[dict] = None) -> dict:
    """Execution-start gate (covers every approval path). Returns
    {"closed": True} when all todos were manual (session closed), else
    {"registry": {"steps": [...]}} for the v2 state ({} when nothing is
    manual). Manual todos are marked skipped (todo + milestones) so neither
    the serial nor the DAG-parallel driver executes them."""
    if not todos:
        return {}
    sid = str(session.get("id") or "")
    phone = session.get("phone") or ""
    channel = session.get("channel", "web") or "web"
    chat_id = session.get("chat_id", phone) or phone
    try:
        plan = plan_for(spec=spec, todos=todos, session=session, projects=projects)
        if not plan["manual"]:
            return {}
        if projects is None:  # names for the instructions — only when a step is manual
            plan = plan_for(spec=spec, todos=todos, session=session, projects=_load_projects())
        lang = session_lang(session, spec)
        technical = reader_is_technical(phone, session.get("tenant_id") or "")
        if not plan["codeable"]:
            await wa_send(phone, render_all_manual_message(plan["manual"], lang=lang, technical=technical,
                                                           code_ok=plan["code_ok"]), channel, chat_id)
            _persist_manual_close(sid=sid, spec=spec, steps=plan["manual"])
            await _mark_attention(sid)
            return {"closed": True}
        steps = _skip_manual_todos(session=session, todos=todos, steps=plan["manual"])
        await wa_send(phone, render_mixed_message(steps, plan["codeable"], lang=lang, technical=technical),
                      channel, chat_id)
        _log.info("manual_steps.mixed_start", sid=sid[:12], manual=len(steps), codeable=len(plan["codeable"]))
        return {"registry": {"steps": steps}}
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.prepare_failed", sid=sid[:12], error=str(e)[:160])
        return {}


def _skip_manual_todos(*, session: dict, todos: list[dict], steps: list[dict]) -> list[dict]:
    """Create the manual todos' milestones (idempotent) then skip them, so the
    finalize summary can recognise their rows."""
    by_id = {str((t or {}).get("id") or ""): t for t in todos or []}
    for s in steps:
        t = by_id.get(s.get("todo_id") or "") or {}
        try:
            from v2.orchestration import spec_pipeline as _sp  # noqa: PLC0415
            for pid in (t.get("project_ids") or []):
                if pid:
                    _sp._ensure_milestone(todo=t, project_id=pid, tenant_id=session.get("tenant_id", "") or "",
                                          workspace_id=session.get("workspace_id", "") or "",
                                          session_id=session.get("id"), phone=session.get("phone"))
            s["milestone_ids"] = _skip_todo(s["todo_id"])
        except Exception as e:  # noqa: BLE001
            _log.warning("manual_steps.skip_failed", todo=str(s.get("todo_id"))[:16], error=str(e)[:160])
    return steps


# ── B: non-codeable discovered at runtime ────────────────────────────────

def _result_errors(todo_result: dict) -> str:
    parts = [str(todo_result.get("error") or "")]
    for ms in todo_result.get("milestones") or []:
        if isinstance(ms, dict):
            parts += [str(ms.get(k) or "") for k in ("error", "blocked_reason", "planner_block_noop", "no_diff_reason")]
    return "\n".join(p for p in parts if p)


def runtime_detect(todo: dict, todo_result: dict, *, session: Optional[dict] = None,
                   spec: Optional[dict] = None, projects: Optional[dict] = None) -> bool:
    """A failed todo whose planner produced no plan BECAUSE the change is
    outside the code (the step / the planner's own block prose / the evidence
    say so, and it targets an out-of-repo place). Stamps
    todo_result["manual_step"] with the instructions. Never raises."""
    if not isinstance(todo_result, dict) or todo_result.get("ok"):
        return False
    if isinstance(todo_result.get("manual_step"), dict):
        return True
    try:
        err = _result_errors(todo_result)
        # stamp_manual_milestones() (first cut) already proved it: build the step
        stamped = bool(todo_result.get("manual_step")) or MARKER in err
        if not stamped and not any(mk in err.lower() for mk in _PLANNER_EMPTY_MARKERS):
            return False
        ev = gather_evidence(spec, session)
        verdict = classify_todo(todo, evidence=ev)
        if not (stamped or verdict["manual"] or error_says_noncode(err)):
            return False
        kinds = verdict["kinds"] or [k for k, rx in _KIND_PATTERNS if rx.search(_norm(err))]
        if projects is None:
            projects = _load_projects()
        step = build_step(todo, evidence=ev, projects=projects, kinds=kinds, idx=todo_result.get("idx"))
        step["milestone_ids"] = [str(ms.get("milestone_id")) for ms in todo_result.get("milestones") or []
                                 if isinstance(ms, dict) and ms.get("milestone_id")]
        todo_result["manual_step"] = step
        _log.info("manual_steps.runtime_detected", todo=step["todo_id"][:16], kinds=kinds,
                  reasons=verdict.get("reasons"))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.runtime_detect_failed", error=str(e)[:160])
        return False


def register(v2: dict, todo_result: dict) -> None:
    """Add a runtime-detected manual step to the v2 blob (finalize renders it)."""
    step = (todo_result or {}).get("manual_step")
    if not isinstance(v2, dict) or not isinstance(step, dict):
        return
    reg = dict(v2.get("manual_steps") or {})
    reg["steps"] = [s for s in (reg.get("steps") or []) if s.get("todo_id") != step.get("todo_id")] + [step]
    v2["manual_steps"] = reg


def preview_message(todo_result: dict, idx: int, total: int, *, session: Optional[dict] = None) -> str:
    technical = reader_is_technical((session or {}).get("phone") or "", (session or {}).get("tenant_id") or "") \
        if session else True
    return render_preview_block((todo_result or {}).get("manual_step") or {}, idx, total, technical=technical)


# ── finalize ─────────────────────────────────────────────────────────────

def annotate_final(v2: dict, results: list[dict], *, session: Optional[dict] = None) -> str:
    """Mark final-summary rows that belong to manual steps (rendered by the
    block, never as ❌ "didn't land") and return the English block. Persists
    the honest outcome on the session. "" when there are no manual steps."""
    steps = [s for s in (((v2 or {}).get("manual_steps") or {}).get("steps") or []) if isinstance(s, dict)]
    if not steps:
        return ""
    try:
        mids = {m for s in steps for m in (s.get("milestone_ids") or []) if m}
        tids = {s.get("todo_id") for s in steps if s.get("todo_id")}
        rows = [r for r in results or [] if isinstance(r, dict)]
        for r in rows:
            if not (r.get("pr_url") or "").strip() and (
                    (r.get("milestone_id") or "") in mids or (r.get("todo_id") or "") in tids):
                r["manual_step"] = True
        sess = session or {}
        if sess.get("id"):
            try:
                from . import session_manager  # noqa: PLC0415
                any_pr = any((r.get("pr_url") or "").strip() for r in rows)
                session_manager.update(sess["id"], data={
                    "outcome": "partial_manual" if any_pr else "completed_manual",
                    "manual_steps_pending": len(steps)})
            except Exception as e:  # noqa: BLE001
                _log.warning("manual_steps.outcome_persist_failed", error=str(e)[:120])
        technical = reader_is_technical(sess.get("phone") or "", sess.get("tenant_id") or "") if sess else True
        return render_final_block(steps, technical=technical)
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.annotate_failed", error=str(e)[:160])
        return ""


def only_manual_failures(results: list[dict]) -> bool:
    """Every failed row is a manual step (and there is at least one)."""
    failed = [r for r in results or [] if isinstance(r, dict) and r.get("ok") is False and not r.get("no_changes")]
    return bool(failed) and all(r.get("manual_step") for r in failed)


# ── first-cut API (60b85752) — kept + wired; see the module docstring ──────

MARKER = "manual_step_required:"

_SIGNALS_EN = re.compile(
    r"deploy(?:ment)?[\s-]+env(?:ironment)?|environment variables?|\benv vars?\b|"
    r"connection string|security group|\bvpc\b|\bsubnet|firewall rule|\bdns\b|"
    r"cloud console|aws console|azure portal|gcp console|secrets? manager|"
    r"parameter store|\biam\b|outside (?:of )?the (?:code|repo)|not a code change|"
    r"(?:config(?:uration)?|settings?|infrastructure)[- ]only|hosting (?:panel|settings)|"
    r"\bdashboard settings", re.I)
_SIGNALS_AR = ("بيئة النشر", "متغير البيئة", "متغيرات البيئة", "مجموعة الأمان",
               "الشبكة الخاصة", "بنية تحتية", "البنية التحتية", "تعديل إعدادات فقط",
               "إعدادات فقط", "خارج الكود", "لا يمكن تعديلها من الكود", "لوحة التحكم",
               "جدار الحماية", "سلسلة الاتصال")
# A concrete repo file (a config/code file by extension) means the change IS
# in the code - e.g. appsettings.Production.json, docker-compose.yml, main.tf.
_REPO_FILE = re.compile(
    r"\b[\w.-]+\.(?:json|ya?ml|cs|csproj|py|tsx?|jsx?|mjs|env|toml|ini|config|xml|"
    r"tf|tfvars|sh|properties|gradle|php|rb|go|java|kt|sql|conf|razor|cshtml|vue)\b", re.I)
_ANY_GLOB = {"", "*", "**", "**/*", "./**", "./**/*"}
_MANUAL_TYPES = {"config_change", "infra_change", "manual"}


def enabled() -> bool:
    return True  # one


def _data(todo: dict) -> dict:
    d = (todo or {}).get("data") or {}
    if isinstance(d, str):
        import json
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("manual_steps.bad_todo_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def _field(todo: dict, key: str) -> str:
    return str((todo or {}).get(key) or _data(todo).get(key) or "").strip()


def _globs(todo: dict) -> list:
    g = (todo or {}).get("touches_files_glob") or _data(todo).get("touches_files_glob") or []
    return [g] if isinstance(g, str) else list(g or [])


def has_signals(text: str) -> bool:
    t = text or ""
    return bool(_SIGNALS_EN.search(t)) or any(s in t for s in _SIGNALS_AR)


def has_repo_file_evidence(todo: dict) -> bool:
    if _REPO_FILE.search(_field(todo, "primary_artifact")) or _REPO_FILE_RX.search(_text(todo)):
        return True  # a repo file named anywhere in the step -> it IS a code change
    return any(str(g).strip() not in _ANY_GLOB for g in _globs(todo))


def _text(todo: dict) -> str:
    return " ".join(_field(todo, k) for k in ("title", "description", "primary_artifact",
                                              "done_when", "acceptance"))


def is_manual(todo: dict) -> bool:
    """Pre-execution: a settings change outside the repo. Conservative - all
    three must hold, so an in-repo config edit stays a normal (code) step."""
    if not enabled():
        return False
    return (_field(todo, "todo_type").lower() in _MANUAL_TYPES
            and not has_repo_file_evidence(todo) and has_signals(_text(todo)))


def is_manual_after_empty_plan(todo: dict, error: str) -> bool:
    """Post-hoc: the planner already proved there is no repo change (empty
    plan / BLOCKED); outside-the-code signals in the step or the planner's own
    reason make it a manual step rather than a failure."""
    if not enabled() or not error:
        return False
    from v2.agents.planning.empty_plan_corrective import is_empty_plan_error
    low = error.lower()
    if not (is_empty_plan_error(error) or "planner blocked" in low or "planner_blocked" in low):
        return False
    if is_manual(todo):
        return True
    return not has_repo_file_evidence(todo) and (has_signals(_text(todo)) or has_signals(error))


_SENTENCE = re.compile(r"[^.!?\u061f\u3002]+[.!?\u061f\u3002]+|[^.!?\u061f\u3002]+\Z")


def step_title(todo: dict, limit: int = 320) -> str:
    """The step's main sentence, whole. Prefers spec_gen's short title; a long
    description is cut at a SENTENCE end (never mid-sentence); a single
    sentence longer than the limit is shown whole (never "…")."""
    title = _field(todo, "title")
    text = title or _field(todo, "description") or str((todo or {}).get("id") or "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    out = ""
    for sent in _SENTENCE.findall(text):
        if len(out) + len(sent) > limit:
            break
        out += sent
    return out.strip() or text


def instructions(todo: dict, *, project_name: str = "", plain: bool = False) -> str:
    """Exact manual instructions (English; the outbound layer localizes):
    what to change, where (setting / env var, on which service), and how to
    check it worked. plain (non-technical / tech_support readers) frames it as
    something to forward to whoever manages their hosting."""
    what = _field(todo, "description") or _field(todo, "title")
    where = _field(todo, "primary_artifact")
    verify = _field(todo, "done_when") or _field(todo, "acceptance")
    head = ("This is a settings change outside the code, not a code change — please "
            "pass it to whoever manages your servers/hosting:" if plain else
            "This is a settings change outside the code, so I won't change code or "
            "retry it. To do it manually:")
    lines = [head, "• What to change: " + what]
    if where:
        lines.append("• Where: " + where + (" (service: " + project_name + ")" if project_name else ""))
    elif project_name:
        lines.append("• Where: the settings of " + project_name)
    if verify:
        lines.append("• How to check it worked: " + verify)
    return "\n".join(lines)


def manual_block(todos: list, *, plain: bool = False, projects: Optional[dict] = None) -> str:
    """Plan-card section listing the manual steps with their instructions."""
    rows = [(i, t) for i, t in enumerate(todos or [], 1) if is_manual(t)]
    if not rows:
        return ""
    out = ["🧩 Manual steps — settings outside the code, I won't run these:"]
    for i, t in rows:
        out.append("")
        out.append("*Step %d (manual step): %s*" % (i, step_title(t)))
        out.append(instructions(t, project_name=_project_name(t, projects), plain=plain))
    return "\n".join(out)


def split_manual(todos: list) -> tuple:
    """(codeable, manual) - order preserved."""
    code, manual = [], []
    for t in todos or []:
        (manual if is_manual(t) else code).append(t)
    return code, manual


def stamp_manual_milestones(todo: dict, milestones_out: list) -> bool:
    """After a todo ran: failed planner-empty/blocked milestones of a manual-
    looking step become 'manual_step_required: <instructions>' (in memory and
    on the milestone row, so finalize renders the same). True if any stamped."""
    hit = False
    for m in milestones_out or []:
        if not isinstance(m, dict) or m.get("ok"):
            continue
        if not is_manual_after_empty_plan(todo, m.get("error") or ""):
            continue
        m["error"] = MARKER + " " + instructions(todo, project_name=m.get("project_name") or "")
        m["manual_step"] = hit = True
        try:
            from v2.spec import update_milestone_status
            if m.get("milestone_id"):
                update_milestone_status(m["milestone_id"], "failed", error=m["error"])
        except Exception as e:  # noqa: BLE001
            _log.warning("manual_steps.persist_failed", error=str(e)[:160])
    if hit:
        _log.info("manual_steps.stamped_after_empty_plan", todo=str((todo or {}).get("id", ""))[:24])
    return hit


def customer_text(error_text: str) -> Optional[str]:
    """The instructions carried by a stamped error, or None."""
    if MARKER not in (error_text or ""):
        return None
    return error_text.split(MARKER, 1)[1].strip() or None


def render_step_message(todo: dict, idx: int, total: int, *, plain: bool = False,
                        project_name: str = "") -> str:
    return ("\n🧩 *Step %d of %d — manual step*\n_%s_\n\n" % (idx + 1, total, step_title(todo))
            + instructions(todo, project_name=project_name, plain=plain))


def reader_is_plain(session: dict) -> bool:
    try:
        from v2 import audience
        return audience.level_for(session.get("phone", ""), session.get("tenant_id")) == audience.NON_TECHNICAL
    except Exception as e:  # noqa: BLE001
        _log.debug("manual_steps.level_failed", error=str(e)[:120])
        return False


async def handle_manual_at_start(orch: Any, session: dict, todos: list, channel: str, chat_id: str,
                                 *, spec: Optional[dict] = None, projects: Optional[dict] = None) -> list:
    """Called right before execution starts (spec_orchestrator._start_execution).
    All steps manual -> the exact instructions are sent and the request closes
    honestly (todos skipped, spec no_changes_needed, session completed +
    outcome=completed_manual); returns []. Mixed -> on the v2 driver the
    pipeline gate (prepare_execution) skips + tells (dependency notes, final
    block, PR on the code step); on the legacy driver it happens here.
    Returns the todos to execute."""
    todos = list(todos or [])
    if not enabled() or not todos:
        return todos
    sid = str((session or {}).get("id") or "")
    phone = (session or {}).get("phone", "") or ""
    try:
        plan = plan_for(spec=spec, todos=todos, session=session,
                        projects=projects if projects is not None else _load_projects())
        if not plan["manual"]:
            return todos
        lang = session_lang(session, spec)
        technical = not reader_is_plain(session)
        if plan["codeable"]:
            try:
                from . import spec_pipeline_v2 as _v2  # noqa: PLC0415
                if _v2.is_v2_enabled():
                    return todos  # prepare_execution() owns the mixed start on the v2 driver
            except Exception as e:  # noqa: BLE001
                _log.debug("manual_steps.v2_check_failed", error=str(e)[:80])
            steps = _skip_manual_todos(session=session, todos=todos, steps=plan["manual"])
            msg = render_mixed_message(steps, plan["codeable"], lang=lang, technical=technical)
        else:
            steps = plan["manual"]
            msg = render_all_manual_message(steps, lang=lang, technical=technical, code_ok=plan["code_ok"])
        await orch.wa_send(phone, msg, channel, chat_id)
        if not plan["codeable"]:
            _persist_manual_close(sid=sid, spec=spec or {}, steps=steps)
            await _mark_attention(sid)
        _log.info("manual_steps.at_start", session=sid[:16], manual=len(steps), code=len(plan["codeable"]))
        manual_ids = {s.get("todo_id") for s in steps}
        return [t for t in todos if str((t or {}).get("id") or "") not in manual_ids]
    except Exception as e:  # noqa: BLE001
        _log.warning("manual_steps.at_start_failed", session=sid[:16], error=str(e)[:160])
        return todos
