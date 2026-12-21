"""v2/product_register.py — product text stays in the product's register (fusha2-squad, 2026-11-18).

Owner rule (Alex, 2026-11-18): every Arabic string a customer's PRODUCT shows is Modern Standard
Arabic (الفصحى). The reader's chat dialect (flag store SQ_AR_DIALECT, e.g. levantine — used for the
chat cards Squad sends the owner) must never leak into what Squad WRITES INTO a repository: UI
strings, i18n files, templates, PR titles / bodies.

product-text-register (default on; env > feature_flags tenant > global; off = rollback):

  1. executor_rule(): the code-writing prompt says user-facing strings follow the repo's existing
     locale register and Arabic product strings are MSA, never a dialect — even when the request,
     the spec or a quoted label is written in a dialect. SPEC_RULE / TITLE_RULE say the same to the
     spec generator (quoted UI labels) and the PR-title writer.
  2. check_and_repair_staged(): before the executor's commit, the staged ADDED lines of product
     files (i18n json/yaml/po/resx, html, ts/tsx/js, cs/cshtml/razor, py, …) are scanned for
     dialect markers in Arabic strings. ONE LLM repair pass rewrites the flagged strings into MSA
     (placeholders kept, every staged file using the string updated so tests stay in sync); what
     is still flagged afterwards is logged, and the PR body carries it as a reviewer finding
     (append_pr_note, computed from the PR's own compare diff).
  3. product_text(): a scope in which the language layer renders Arabic as MSA whatever the
     reader's stored dialect (PR body sections: How to use, draft hold).

Register detection is generic for every tenant: the repo's existing Arabic locale files decide.
A repo whose own Arabic copy is predominantly dialect keeps its register (no flagging); a repo
with MSA copy or no Arabic copy yet gets MSA (the default for Arabic).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from typing import Callable, Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.product_register")

_OFF = ("off", "false", "0", "no")


def enabled(tenant_id: str = "") -> bool:
    return True


# ── dialect markers ──────────────────────────────────────────────────────────
_AR = "\u0600-\u06FF\u0750-\u077F"
_AR_CHAR = re.compile(f"[{_AR}]")
_TASHKEEL = re.compile("[\u064B-\u0652\u0670\u0640]")   # harakat, shadda, sukun, dagger alef, tatweel

# Whole words that do not exist (with this meaning) in Modern Standard Arabic. Words with a common
# MSA homograph are NOT listed (راح went, إله, فيك, خلص, لازم, يعني, بدو Bedouins, تبعه followed him,
# زيد the name, خالص pure, …).
_WORDS = (
    # Levantine
    "شو", "هيك", "هيدا", "هيدي", "هاد", "هادا", "هادي", "هاي", "هدول", "هدا",
    "بدك", "بدي", "بدها", "بدنا", "بدكم", "بدهم", "هلق", "هلأ", "هسا", "هسه", "هلقيت",
    "منيح", "منيحة", "مناح", "كتير", "كتيرة", "كتار", "ليش", "مش", "مو", "رح",
    "اللي", "يلي", "يللي", "لسا", "لسه", "لسى", "لساتو", "تبعك", "تبعو", "تبعنا", "تبعي", "تبعكم",
    "إلك", "الك", "إلكم", "الكم", "إلنا", "هون", "هنيك", "وين", "قديش", "أديش", "اديش", "منشان",
    "مشان", "كمان", "شي", "شغلة", "مافي", "بس", "خلي", "خليك", "خلينا", "خليه", "إسا", "ازا", "إزا",
    "منحكي",
    # Egyptian
    "ليه", "ازاي", "إزاي", "دلوقتي", "دلوقت", "كده", "كدا", "مفيش", "عشان", "علشان", "بتاع",
    "بتاعة", "بتاعك", "عايز", "عايزة", "عاوز", "عاوزة", "إمتى", "امتى", "فين",
    # Gulf
    "شلون", "وايد", "أبغى", "ابغى", "تبغى", "يبغى", "نبغى", "جذي", "چذي", "شنو",
)
# b- present (Levantine / Egyptian habitual) on common verb stems: «بيودّي», «بتقدر», «بنعمل»
_B_STEMS = ("صير", "كون", "قدر", "ودي", "عمل", "طلع", "روح", "رجع", "شوف", "شتغل", "فتح", "ظهر",
            "وصل", "بين", "عرض", "حفظ", "ضل", "ضيف", "حط", "سكر", "كمل", "جيب", "دور", "حب", "عرف",
            "ساعد", "خلي", "نزل", "طلب", "دفع", "حكي", "قول", "فرجي", "بعت", "غير")
_W = sorted({_TASHKEEL.sub("", w) for w in _WORDS}, key=len, reverse=True)
_NB = f"(?<![{_AR}])"
_NA = f"(?![{_AR}])"
_MARKER_RXS = (
    re.compile(_NB + "(?:[وف])?(?:" + "|".join(re.escape(w) for w in _W) + ")" + _NA),
    re.compile(_NB + "(?:[وف])?ب[يتن](?:" + "|".join(_B_STEMS) + f")[{_AR}]{{0,3}}" + _NA),
    re.compile(_NB + "(?:[وف])?عم\\s+[يتنأ]" + f"[{_AR}]{{2,}}"),       # «عم نجرّب» progressive
)


def _norm(text: str) -> str:
    return _TASHKEEL.sub("", str(text or ""))


def markers(text: str) -> list:
    """Dialect markers in an Arabic text (pure). [] for MSA / non-Arabic text."""
    t = _norm(text)
    if not _AR_CHAR.search(t):
        return []
    out: list = []
    for rx in _MARKER_RXS:
        for m in rx.finditer(t):
            w = m.group(0).strip()
            if w and w not in out:
                out.append(w)
    return out[:8]


def is_dialect(text: str) -> bool:
    return bool(markers(text))


# ── which files / lines are product text ─────────────────────────────────────
_PRODUCT_EXT = (".json", ".html", ".htm", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".svelte",
                ".cs", ".cshtml", ".razor", ".py", ".resx", ".xml", ".yml", ".yaml", ".po", ".arb",
                ".dart", ".kt", ".swift", ".java", ".php", ".erb", ".properties", ".strings", ".xlf",
                ".xliff", ".jinja", ".j2", ".hbs", ".ejs", ".twig")
_SKIP_PATH = re.compile(r"(^|/)(node_modules|dist|build|vendor|\.git|migrations?)/|package(-lock)?\.json$|"
                        r"\.min\.(js|css)$|(^|/)(docs?|\.github)/", re.I)
_COMMENT = re.compile(r"^\s*(//|#|\*|/\*|<!--|///|--\s)")


def is_product_file(path: str) -> bool:
    p = str(path or "")
    return p.lower().endswith(_PRODUCT_EXT) and not _SKIP_PATH.search(p)


_QUOTED = re.compile(r"\"((?:[^\"\\]|\\.){2,400})\"|'((?:[^'\\]|\\.){2,400})'|`([^`]{2,400})`")
_TEXT_NODE = re.compile(r">([^<>]{2,400})<")
_AR_RUN = re.compile(f"[{_AR}][{_AR}\\s\u060C\u061B\u061F.!?,:«»()\\-]*")


def strings_in_line(line: str) -> list:
    """Arabic-bearing string segments of one source line (literal contents, text nodes, else the
    Arabic run). Comment lines are skipped. Pure."""
    s = str(line or "")
    if not _AR_CHAR.search(s) or _COMMENT.match(s):
        return []
    out = [next(g for g in m.groups() if g is not None) for m in _QUOTED.finditer(s)]
    out = [x for x in out if _AR_CHAR.search(x)]
    if not out:
        out = [m.group(1).strip() for m in _TEXT_NODE.finditer(s) if _AR_CHAR.search(m.group(1))]
    if not out:
        out = [m.group(0).strip() for m in _AR_RUN.finditer(s)]
    return [x for x in out if x]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _added_lines(patch: str) -> Iterable[tuple]:
    """(new_line_no, text) for each added line of one file's unified patch."""
    n = 0
    for raw in str(patch or "").splitlines():
        m = _HUNK.match(raw)
        if m:
            n = int(m.group(1))
            continue
        if raw.startswith(("+++", "---", "diff --git", "index ", "new file", "deleted file", "similarity")):
            continue
        if raw.startswith("+"):
            yield n, raw[1:]
            n += 1
        elif raw.startswith(("-", "\\")):
            continue
        else:
            n += 1


def _context_lines(patch: str) -> Iterable[str]:
    for raw in str(patch or "").splitlines():
        if raw.startswith(" "):
            yield raw[1:]


def split_diff(diff: str) -> dict:
    """{path: patch} from a multi-file 'git diff' output. Pure."""
    out: dict = {}
    cur = None
    buf: list = []
    for raw in str(diff or "").splitlines():
        if raw.startswith("diff --git "):
            if cur is not None:
                out[cur] = "\n".join(buf)
            buf = []
            m = re.match(r"diff --git a/(.+?) b/(.+)$", raw)
            cur = m.group(2) if m else raw
            continue
        if raw.startswith("+++ b/"):
            cur = raw[6:]
        buf.append(raw)
    if cur is not None:
        out[cur] = "\n".join(buf)
    return out


def scan_patches(patches: dict) -> list:
    """Dialect findings in the ADDED Arabic strings of product files.
    patches: {path: unified patch}. Returns [{path, line, text, markers}] (pure)."""
    found: list = []
    seen: set = set()
    for path, patch in (patches or {}).items():
        if not is_product_file(path):
            continue
        for n, line in _added_lines(patch):
            for s in strings_in_line(line):
                mk = markers(s)
                if mk and (path, s) not in seen:
                    seen.add((path, s))
                    found.append({"path": path, "line": n, "text": s[:300], "markers": mk})
    return found[:60]


# ── the repo's own register ──────────────────────────────────────────────────
_AR_LOCALE = re.compile(r"(^|/)(?:i18n|locales?|lang|langs|translations?|l10n|resources?)/"
                        r"(?:.*/)?ar(?:[-_][A-Za-z]{2})?(?:/[^/]+)?\.(?:json|ya?ml|po|arb|resx|xml|ts|js|properties)$"
                        r"|\.ar(?:[-_][A-Za-z]{2})?\.(?:json|resx|ya?ml|po|xlf|xliff)$"
                        r"|(^|/)ar(?:[-_][A-Za-z]{2})?\.(?:json|ya?ml|po|arb)$", re.I)
_WALK_SKIP = ("node_modules", ".git", "dist", "build", "bin", "obj", "vendor", ".angular", ".next")


def is_ar_locale(path: str) -> bool:
    return bool(_AR_LOCALE.search(str(path or ""))) and not _SKIP_PATH.search(str(path or ""))


def register_of_strings(strings: list) -> str:
    """'dialect' when the existing Arabic copy is predominantly dialect, else 'msa' (pure)."""
    ar = [s for s in strings or [] if _AR_CHAR.search(str(s))]
    if len(ar) < 20:
        return "msa"
    hit = sum(1 for s in ar if is_dialect(s))
    return "dialect" if hit >= 10 and hit / len(ar) >= 0.25 else "msa"


def ar_locale_files(root: str, cap: int = 40) -> list:
    files: list = []
    try:
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in _WALK_SKIP]
            for fn in fns:
                rel = os.path.relpath(os.path.join(dp, fn), root).replace(os.sep, "/")
                if is_ar_locale(rel):
                    files.append(rel)
            if len(files) >= cap:
                break
    except Exception as e:  # noqa: BLE001
        _log.debug("product_register.walk_failed", error=type(e).__name__)
    return files[:cap]


def repo_register(root: str, files: Optional[list] = None, *, limit_bytes: int = 600_000) -> str:
    """The repo's Arabic register from its existing Arabic locale files ('msa' default)."""
    try:
        strings: list = []
        used = 0
        for rel in [f for f in (ar_locale_files(root) if files is None else files) if is_ar_locale(f)][:40]:
            try:
                with open(os.path.join(root, rel), encoding="utf-8", errors="ignore") as fh:
                    text = fh.read(max(0, limit_bytes - used))
            except OSError as e:
                _log.debug("product_register.locale_read_failed", error=type(e).__name__)
                continue
            used += len(text)
            for line in text.splitlines():
                strings += strings_in_line(line)
            if used >= limit_bytes:
                break
        return register_of_strings(strings)
    except Exception as e:  # noqa: BLE001
        _log.debug("product_register.repo_register_failed", error=type(e).__name__)
        return "msa"


# ── 1. prompt rules ──────────────────────────────────────────────────────────
RULE_GENERIC = (
    "\n\n## Product text register (user-facing strings)\n"
    "- Every user-facing string you add (i18n / locale files, templates, components, server messages, "
    "emails) follows the register and tone of the repo's EXISTING strings in that locale — match the "
    "neighbouring keys, not the wording of the request or of the chat with the owner.\n")
RULE_AR_MSA = (
    "- Arabic product strings are Modern Standard Arabic (الفصحى), never a spoken dialect — even when the "
    "request, the spec or a quoted label is written in a dialect (Levantine, Gulf, Egyptian, …). Rewrite a "
    "dialect label in MSA with the same meaning (e.g. «شو بدك» → «ماذا تريد», «رح نرسل» → «سنرسل», "
    "«بيودّي على» → «ينقلك إلى», «لسّا» → «ما زال / بعدُ», «اللي» → «الذي / التي»).\n")
RULE_AR_DIALECT = (
    "- This repo's existing Arabic copy is written in a spoken dialect: keep new Arabic strings in that "
    "same register.\n")


def executor_rule(root: str = "", task: str = "", tenant_id: str = "") -> str:
    """Prompt block for the code-writing (executor) prompt; '' when the flag is off."""
    try:
        if not enabled(tenant_id):
            return ""
        locales = ar_locale_files(root, cap=5) if root else []
        if not (_AR_CHAR.search(str(task or "")) or locales):
            return RULE_GENERIC
        reg = repo_register(root) if locales else "msa"
        return RULE_GENERIC + (RULE_AR_DIALECT if reg == "dialect" else RULE_AR_MSA)
    except Exception as e:  # noqa: BLE001
        _log.debug("product_register.rule_failed", error=type(e).__name__)
        return ""


SPEC_RULE = (" Exception — product text: a UI label, button text, message or any other string the product "
             "will SHOW (quoted labels in description / done_when / acceptance_criteria) is written in Modern "
             "Standard Arabic (الفصحى) even when the customer wrote in a dialect; rewrite their quoted dialect "
             "label in MSA with the same meaning.")
TITLE_RULE = (" When the title is Arabic, write it in Modern Standard Arabic (الفصحى), never a spoken dialect, "
              "even when the request is written in one.")


def with_rule(prompt: str, anchor: str, rule: str, tenant_id: str = "") -> str:
    """prompt with rule appended right after anchor (or at the end) when the flag is on."""
    try:
        if not enabled(tenant_id) or rule in prompt:
            return prompt
        if anchor and anchor in prompt:
            return prompt.replace(anchor, anchor + rule, 1)
        return prompt + rule
    except Exception as e:  # noqa: BLE001
        _log.debug("product_register.with_rule_failed", error=type(e).__name__)
        return prompt


# ── 2. post-check + one repair pass on the staged diff ───────────────────────
_PH = re.compile(r"\{\{[^{}]*\}\}|\{[^{}]*\}|%\(\w+\)[sd]|%[sd]|\$\{[^}]*\}|:[A-Za-z_]\w*|<[^<>]+>")


def _placeholders(s: str) -> list:
    return sorted(_PH.findall(str(s or "")))


def valid_rewrite(orig: str, new: str) -> bool:
    n = str(new or "").strip()
    if not n or n == orig or not _AR_CHAR.search(n) or is_dialect(n):
        return False
    if len(n) > max(40, 3 * len(orig)):
        return False
    if "\n" in n or ('"' in n and '"' not in orig.replace('\\"', '"')):
        return False
    return _placeholders(orig) == _placeholders(n)


def _ask_llm(strings: list) -> dict:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    raw = quick_llm(messages=[
        {"role": "system", "content": (
            "You copy-edit user-interface strings of a software product. Rewrite each Arabic string into "
            "Modern Standard Arabic (الفصحى) with the same meaning, tone and similar length. Keep every "
            "placeholder ({{x}}, {0}, %s, :name, <tag>), number, emoji, Latin word and punctuation exactly. "
            "Reply with ONE JSON object mapping each input string exactly to its MSA version, nothing else.")},
        {"role": "user", "content": json.dumps(strings, ensure_ascii=False)}],
        task_type="metadata", max_tokens=model_out_limit(model)) or ""
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0)) if m else {}


def repair_files(root: str, files: list, mapping: dict) -> list:
    """Apply {orig: msa} to the given repo files (exact substring); returns the files changed."""
    changed: list = []
    for rel in files or []:
        p = os.path.join(root, rel)
        try:
            with open(p, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as e:
            _log.debug("product_register.repair_read_failed", error=type(e).__name__)
            continue
        new = text
        for orig, rep in mapping.items():
            if orig and orig in new:
                new = new.replace(orig, rep.replace('"', '\\"') if '\\"' in orig else rep)
        if new != text:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(new)
            changed.append(rel)
    return changed


def _staged_diff(tmpdir: str, safe_run: Callable) -> str:
    return safe_run(["git", "-c", "core.quotePath=false", "diff", "--cached", "--unified=0", "--no-color",
                     "--no-ext-diff"], cwd=tmpdir, deadline_seconds=120).stdout or ""


async def check_and_repair_staged(tmpdir: str, *, safe_run: Callable, tenant_id: str = "",
                                  ask: Optional[Callable] = None) -> dict:
    """Before the executor's commit: dialect in staged ADDED product strings → one MSA repair pass
    (re-staged); residual findings returned + logged. Never raises; never blocks the commit."""
    res: dict = {"checked": False, "found": 0, "repaired": 0, "residual": []}
    try:
        if not enabled(tenant_id):
            return res
        diff = _staged_diff(tmpdir, safe_run)
        res["checked"] = True
        if not _AR_CHAR.search(diff):
            return res
        patches = split_diff(diff)
        found = scan_patches(patches)
        res["found"] = len(found)
        if not found:
            return res
        if repo_register(tmpdir) == "dialect":
            res["skipped"] = "repo_register_dialect"
            _log.info("product_register.skip_dialect_repo", found=len(found))
            return res
        uniq = list(dict.fromkeys(f["text"] for f in found))[:40]
        import asyncio  # noqa: PLC0415
        try:
            mapping = await asyncio.to_thread(ask or _ask_llm, uniq)
        except Exception as e:  # noqa: BLE001
            _log.warning("product_register.repair_llm_failed", error=type(e).__name__)
            mapping = {}
        mapping = mapping if isinstance(mapping, dict) else {}
        good = {o: str(mapping.get(o) or "").strip() for o in uniq if valid_rewrite(o, str(mapping.get(o) or ""))}
        if good:
            changed = repair_files(tmpdir, list(patches), good)
            if changed:
                safe_run(["git", "add", "--", *changed], cwd=tmpdir, deadline_seconds=60)
            res["repaired"] = len(good)
            found = scan_patches(split_diff(_staged_diff(tmpdir, safe_run)))
        res["residual"] = found
        _log.info("product_register.checked", found=res["found"], repaired=res["repaired"], residual=len(found))
        if found:
            _log.warning("product_register.residual_dialect", sample=json.dumps(
                [[f["path"], f["line"], f["markers"]] for f in found[:5]], ensure_ascii=False)[:400])
    except Exception as e:  # noqa: BLE001
        _log.warning("product_register.check_failed", error=type(e).__name__)
    return res


# ── 3. PR body ───────────────────────────────────────────────────────────────
NOTE_START = "<!-- sq:register:start -->"
NOTE_END = "<!-- sq:register:end -->"


def findings_from_compare(files: list) -> list:
    """Dialect findings from GitHub compare files [{filename, patch}] — none when the diff's own
    unchanged locale lines show a dialect register (the repo writes its copy in a dialect)."""
    patches = {str(f.get("filename") or ""): str(f.get("patch") or "")
               for f in files or [] if isinstance(f, dict) and f.get("filename")}
    ctx = [s for p, pt in patches.items() if is_ar_locale(p) for ln in _context_lines(pt) for s in strings_in_line(ln)]
    if register_of_strings(ctx) == "dialect":
        return []
    return scan_patches(patches)


def pr_note(findings: list) -> str:
    """Reviewer finding for the PR body ('' when nothing is flagged)."""
    if not findings:
        return ""
    rows = [f"| `{f['path']}:{f['line']}` | {f['text'][:120].replace('|', '¦')} | {'، '.join(f['markers'][:4])} |"
            for f in findings[:12]]
    more = f"\n_…and {len(findings) - 12} more._" if len(findings) > 12 else ""
    return (f"\n\n{NOTE_START}\n### ⚠️ Product text — dialect, not Modern Standard Arabic\n\n"
            "Arabic strings this pull request adds to the product read as a spoken dialect. Product text is "
            "Modern Standard Arabic (الفصحى) — rewrite them before merging.\n\n"
            "| Where | Text | Dialect words |\n|---|---|---|\n" + "\n".join(rows) + more + f"\n{NOTE_END}\n")


def append_pr_note(body: str, compare_files: list, tenant_id: str = "") -> str:
    """body + the dialect finding (once) when the PR's compare diff adds dialect product strings."""
    try:
        if not enabled(tenant_id) or not compare_files or NOTE_START in (body or ""):
            return body
        found = findings_from_compare(compare_files)
        if found:
            _log.info("product_register.pr_note", findings=len(found))
        return (body or "") + pr_note(found)
    except Exception as e:  # noqa: BLE001
        _log.debug("product_register.pr_note_failed", error=type(e).__name__)
        return body


@contextlib.contextmanager
def product_text(tenant_id: str = ""):
    """Scope: the language layer renders Arabic as MSA (text written INTO a repo / PR), whatever
    the reader's stored chat dialect."""
    from v2 import translate_polish as _tp  # noqa: PLC0415
    tok = _tp.product_text_scope(enabled(tenant_id))
    try:
        yield
    finally:
        _tp.reset_product_text(tok)
