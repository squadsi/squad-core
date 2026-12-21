"""v2/owner_dialect_guard.py — an Arabic owner message never carries stray English words or broken markdown
.

Owner, 2026-11-24 11:27 UTC (ASK-CP8VYY): a clarifier written in English and machine-translated to her
Levantine dialect came out as «هل قصدك تلغي البني… from there» — one English word left inside Arabic prose — and its
italics broke (one «_» lost in translation, the rest of the message shown with raw underscores).
owner_gate.off_register_lines only caught 5+ English words in a row or a workflow word (merge / deploy …).

Rules (all tenants, all channels; flag default ON, "off" = the previous behaviour):
  1. leak_words(): in a line written in Arabic, every Latin word is a leak except product / repo / project names
     (capitalised or the tenant's names), acronyms (PR, CI, API), PR refs (repo#12), links, code spans, «quoted»
     words, routes and numbers;
  2. a line with a leak is rewritten once in the reader's register (owner_gate's rewrite: names / links / code are
     masked and must come back unchanged); owner_gate.review sends such lines through its own pass too;
  3. what is still left goes through owner_gate.arabic_terms (merge → دمج …) and the English function words
     (there, from, the, …) are dropped — the owner never gets an English word glued into Arabic;
  4. fix_markdown(): per line, an emphasis marker (_ * ~) without its pair is removed and the spaces just inside a
     pair are closed («_ نص _» → «_نص_»), so Slack / Telegram render italics instead of raw underscores.
Never raises; on any error the text goes out as it came in.
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_dialect_guard")

_OFF = ("0", "off", "false", "no")
_AR = "\u0600-\u06FF"
_AR_RX = re.compile(f"[{_AR}]")
_WORD = re.compile(r"(?<![\w\u27e6\u27e7/.#@-])[A-Za-z][A-Za-z'\u2019]*(?:-[A-Za-z]+)*(?![\w\u27e6\u27e7/#@-]|\.[A-Za-z0-9])")
# lower-case technical words an Arabic owner line may keep (names of things, not English prose)
_TECH = frozenset({"api", "apis", "ci", "pr", "prs", "url", "urls", "json", "sql", "css", "html", "ok", "js", "ts",
                   "npm", "git", "github", "slack", "telegram", "whatsapp", "email", "id", "ids", "http", "https",
                   "ios", "android", "web", "app", "dotnet", "net", "jwt", "otp", "sms", "pdf", "csv", "scorm",
                   "lms", "ai", "ui", "ux", "qa", "seo", "dns", "ssl", "vs", "www", "com", "jpg", "jpeg", "png",
                   "svg", "gif", "webp", "zip", "docx", "xlsx", "mp4", "mp3"})
# English function words: never meaning-bearing on their own in an Arabic line → dropped when the rewrite fails
_STOP = frozenset({"there", "here", "from", "the", "a", "an", "of", "to", "in", "on", "at", "and", "or", "it", "is",
                   "are", "be", "this", "that", "these", "those", "for", "with", "by", "then", "so", "but", "as",
                   "its", "it's", "into", "onto", "also", "just", "please", "yet", "still", "now", "again", "too",
                   "you", "your", "we", "our", "i", "my", "me", "us", "was", "were", "will", "would", "can", "could",
                   "do", "does", "did", "not", "no", "yes", "if", "when", "where", "which", "what", "who", "how"})
_CAP_STOP = frozenset(w.capitalize() for w in _STOP if len(w) > 1)
_MARKS = re.compile(r"(?<!\w)[_*~]+|[_*~]+(?!\w)")
_LITERALS = frozenset({"null", "true", "false", "undefined", "none", "nan"})


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def _og():
    from v2 import owner_gate  # noqa: PLC0415
    return owner_gate


_QUOTED = re.compile(r"«[^«»\n]*»|:[a-z0-9_+-]+:|&[a-z]{2,6};|'[^'\n]{1,40}'|\"[^\"\n]{1,40}\"")


def is_arabic_line(plain: str) -> bool:
    p = _QUOTED.sub(" ", plain)
    ar = len(re.findall(f"[{_AR}]{{2,}}", p))
    return ar >= 2 and ar >= len(re.findall(r"[A-Za-z]{2,}", p))


def leak_words(masked_line: str) -> list:
    """PURE. The English words left in one (masked) Arabic line — names, acronyms, refs, links, code and «quotes»
    are not leaks."""
    plain = _MARKS.sub(" ", _QUOTED.sub(" ", masked_line))      # «there.__» is still «there»
    if not is_arabic_line(plain):
        return []
    out = []
    for m in _WORD.finditer(plain):
        w = m.group(0)
        low = w.lower()
        if low in _TECH or (len(w) < 2 and low != "a"):
            continue
        if w[0].isupper() and w not in _CAP_STOP:      # Studyportal, Auth Server, SCORM, PR …: a name / acronym
            continue
        if re.search(r"[a-z][A-Z]", w) or "-" in w or low in _LITERALS:   # bannerConfig, app-form-field, null: code
            continue
        out.append(w)
    return out


def leaks(text: str, names: tuple = ()) -> list:
    """PURE. [(line index, [words])] for every Arabic line of text that carries an English word."""
    try:
        masked, _toks = _og()._mask(text or "", names)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_dialect_guard.mask_failed", error=type(e).__name__)
        return []
    lines = masked.split("\n")
    res = []
    for i, ln in enumerate(lines):
        ws = leak_words(ln)
        if ws:
            res.append((i, ws))
    # an English sentence inside an Arabic message (a slot the translation skipped) is a leak too
    ar_lines = sum(1 for ln in lines if is_arabic_line(_QUOTED.sub(" ", ln)))
    if ar_lines >= 2:
        for i, ln in enumerate(lines):
            p = _QUOTED.sub(" ", ln)
            if is_arabic_line(p):
                continue
            ws = [m.group(0) for m in _WORD.finditer(p) if not m.group(0)[0].isupper() or m.group(0) in _CAP_STOP]
            ws = [w for w in ws if w.lower() not in _TECH and w.lower() not in _LITERALS and "-" not in w
                  and not re.search(r"[a-z][A-Z]", w)]
            if len(ws) >= 3:
                res.append((i, ws))
        res.sort()
    return res


def count(text: str, names: tuple = ()) -> int:
    return sum(len(ws) for _i, ws in leaks(text, names))


def _drop_line(line: str, names: tuple) -> str:
    """One Arabic line: workflow words → Arabic (owner_gate.arabic_terms), English function words dropped."""
    og = _og()
    new, _k = og.arabic_terms(line, names, og._dialect())
    masked, toks = og._mask(new, names)
    q = _QUOTED.sub(lambda m: m.group(0).replace(" ", "\u0001"), masked)
    q = _WORD.sub(lambda m: "" if m.group(0).lower() in _STOP else m.group(0), q).replace("\u0001", " ")
    q = re.sub(r"(?<=\S)[ \t]{2,}", " ", q)
    q = re.sub(r"[ \t]+([؟?.!،,:؛])", r"\1", q).rstrip()
    return og._unmask(q, toks)


def drop_stray(text: str, names: tuple = ()) -> tuple:
    """PURE (+dialect setting). (text, n): in Arabic lines, workflow words → Arabic, English function words dropped."""
    try:
        idx = {i for i, _w in leaks(text, names)}
        if not idx:
            return text, 0
        lines = text.split("\n")
        n = 0
        for i in sorted(idx):
            if i < len(lines) and is_arabic_line(lines[i]):      # an English line is left to the rewrite
                new = _drop_line(lines[i], names)
                if new != lines[i]:
                    lines[i] = new
                    n += 1
        return ("\n".join(lines) if n else text), n
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_dialect_guard.drop_failed", error=type(e).__name__)
        return text, 0


# ── markdown ───────────────────────────────────────────────────────────────────
_KEEP = re.compile(r"\x60[^\x60\n]*\x60|<[^<>\n]+>|https?://\S+|:[a-z0-9_+-]+:")
_RUN = re.compile(r"(?<!\w)[_*~]+|[_*~]+(?!\w)")
_BULLET = re.compile(r"^(\s*)([*\-•])\s")


def _fix_md_line(line: str) -> tuple:
    toks: list = []

    def keep(m: re.Match) -> str:
        toks.append(m.group(0))
        return f"\u27e6{len(toks) - 1}\u27e7"

    lead = ""
    b = _BULLET.match(line)
    if b and b.group(2) == "*":
        lead, line = line[:b.end()], line[b.end():]
    t = _KEEP.sub(keep, line)
    by: dict = {}
    for m in _RUN.finditer(t):
        if len(set(m.group(0))) == 1:            # «_» and «__» are the same marker (a translation doubles one)
            by.setdefault(m.group(0)[0], []).append(m)
    edits: list = []                             # (start, end, replacement)
    for _mark, ms in by.items():
        if len(ms) % 2:
            edits.extend((m.start(), m.end(), "") for m in ms)
            continue
        for o, c in zip(ms[0::2], ms[1::2]):
            inner = t[o.end():c.start()]
            if c.group(0) != o.group(0) or (inner.strip() and inner != inner.strip()):
                edits.append((o.start(), c.end(), o.group(0) + inner.strip() + o.group(0)))
    n = 0
    out = t
    for s, e, rep in sorted(edits, reverse=True):
        if out[s:e] != rep:
            out = out[:s] + rep + out[e:]
            n += 1
    if not n:
        return lead + line, 0
    out = re.sub(r"(?<=\S)[ \t]{2,}", " ", out).rstrip()
    out = out.lstrip() if not lead else out
    res = re.sub("\u27e6(\\d+)\u27e7", lambda m: toks[int(m.group(1))], out)
    return lead + res, n


def fix_markdown(text: Optional[str]) -> tuple:
    """PURE. (text, n): emphasis markers without a pair removed, spaces inside a pair closed; code fences kept."""
    if not text:
        return text, 0
    try:
        out, n, fence = [], 0, False
        for ln in str(text).split("\n"):
            if ln.strip().startswith("\x60\x60\x60"):
                fence = not fence
                out.append(ln)
                continue
            if fence:
                out.append(ln)
                continue
            new, k = _fix_md_line(ln)
            n += k
            out.append(new)
        return ("\n".join(out) if n else text), n
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_dialect_guard.md_failed", error=type(e).__name__)
        return text, 0


_REPO_RX = re.compile(r"^(?:https://github.com/)?[w.-]+/([w.-]+?)(?:.git)?/?$")
_names_cache: dict = {}


def names_for(tenant_id: str) -> tuple:
    """The tenant's project names + repository short names (lower-case repo names are names, not leaks)."""
    import time  # noqa: PLC0415
    if not tenant_id:
        return ()
    hit = _names_cache.get(tenant_id)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    out: set = set()
    try:
        from v2 import customer_outbound as _co  # noqa: PLC0415
        out.update(_co._project_names(tenant_id))
        from identity.resolver import load_json  # noqa: PLC0415
        for p in (load_json("projects") or {}).values():
            if not isinstance(p, dict) or str(p.get("tenant_id") or "") != tenant_id:
                continue
            for v in p.values():
                m = _REPO_RX.match(v) if isinstance(v, str) and "/" in v and len(v) < 200 else None
                if m:
                    out.add(m.group(1))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_dialect_guard.names_failed", error=type(e).__name__)
    res = tuple(sorted(x for x in out if x))
    _names_cache[tenant_id] = (time.monotonic(), res)
    return res


# ── the guard ───────────────────────────────────────────────────────────────────
_KEEP_WORD = re.compile(r"(?<![\w\u27e6\u27e7/.#@-])(?:[A-Z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*|[a-z]+[A-Z][\w]*"
                        r"|[a-z][a-z0-9]*(?:-[a-z0-9]+)+|null|true|false|undefined)(?![\w\u27e6\u27e7/#@-]|\.[A-Za-z0-9])")


def _mask_more(masked: str, toks: list) -> str:
    """Names, acronyms, identifiers and literals → ⟦n⟧ tokens the rewrite must copy (owner_gate._valid checks)."""
    def keep(m: re.Match) -> str:
        w = m.group(0)
        if w in _CAP_STOP:
            return w
        toks.append(w)
        return "\u27e6" + str(len(toks) - 1) + "\u27e7"
    return _KEEP_WORD.sub(keep, masked)


def _prompt(label: str) -> str:
    og = _og()
    return (og._rewrite_prompt(label).replace("Never write English sentences. ",
            "Never write English sentences and never leave an English word: technical words get their usual Arabic "
            "form too (popup = نافذة منبثقة, endpoint = رابط الخدمة, payload = البيانات المرسلة, token = رمز الدخول, "
            "server = الخادم, route = المسار, response = الرد, schema = بنية البيانات, plan = الخطة). "))


def _llm_rewrite(lines: list, label: str) -> list:
    import json  # noqa: PLC0415

    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    raw = quick_llm(messages=[{"role": "system", "content": _prompt(label)},
                              {"role": "user", "content": json.dumps({"lines": lines}, ensure_ascii=False)}],
                    task_type="metadata", max_tokens=model_out_limit(model), cost_stage="owner_dialect_guard")
    m = re.search(r"\{[\s\S]*\}", raw or "")
    got = (json.loads(m.group(0)) or {}).get("lines") if m else None
    return got if isinstance(got, list) and len(got) == len(lines) else []


async def rewrite_leaks(text: str, names: tuple = (), *, rewrite=None) -> tuple:
    """(text, n_fixed): lines with English words re-rendered once in the reader's register (owner_gate's rewrite)."""
    og = _og()
    found = leaks(text, names)
    if not found:
        return text, 0
    masked, toks = og._mask(text, names)
    masked = _mask_more(masked, toks)        # PUT, RTL, Studyportal, null, bannerConfig come back unchanged
    lines = masked.split("\n")
    idx = [i for i, _w in found]
    dialect = og._dialect()
    label = og._target_label("ar", dialect)
    try:
        got = rewrite or _llm_rewrite
        new = await asyncio.get_running_loop().run_in_executor(None, got, [lines[i] for i in idx], label)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_dialect_guard.rewrite_failed", error=type(e).__name__)
        new = []
    fixed = 0
    before = dict(found)
    for i, s in zip(idx, new or []):
        # kept when it is a faithful line (names / links / numbers unchanged) with fewer English words than before
        if isinstance(s, str) and og._valid(lines[i], s, "ar") and len(leak_words(s)) < len(before.get(i, [])):
            lines[i] = og.spoken_fix(s) if dialect == "levantine" else s
            fixed += 1
    return (og._unmask("\n".join(lines), toks) if fixed else text), fixed


async def guard(text: Optional[str], *, lang: str = "", names: tuple = (), tenant_id: str = "",
                rewrite=None, use_model: bool = True) -> Optional[str]:
    """The outbound hook: leaks rewritten, then mapped / dropped, then markdown fixed. Never raises."""
    if not text or not isinstance(text, str):
        return text
    try:
        if not on(tenant_id):
            return text
        t = text
        lg = str(lang or "").lower()
        arabic = lg.startswith("ar") or not lg       # leaks() itself only reads lines written in Arabic
        n1 = n2 = 0
        t, n3 = fix_markdown(t)                  # first: a marker glued to a word hides it from the leak check
        if arabic and leaks(t, names):
            if use_model:
                t, n1 = await rewrite_leaks(t, names, rewrite=rewrite)
            t, n2 = drop_stray(t, names)
            t, k = fix_markdown(t)
            n3 += k
        if n1 or n2 or n3:
            _log.info("owner_dialect_guard.fixed", rewritten=n1, dropped=n2, markdown=n3)
        return t
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_dialect_guard.failed", error=type(e).__name__)
        return text


async def last_mile(text: Optional[str], session: Optional[dict] = None) -> Optional[str]:
    """shared._wa_send_raw: chores out, then this guard, for every sender. Never raises."""
    if not text or not isinstance(text, str):
        return text
    try:
        tid = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
        from v2 import card_sentences as _cs  # noqa: PLC0415 — no slot sentinel ever goes out
        if _cs.SLOT_START in text:
            text = _cs.strip(text)
        from v2 import owner_no_chores as _nc  # noqa: PLC0415
        text = _nc.guard(text, "", tid)
        names = await asyncio.to_thread(names_for, tid) if tid else ()
        text = await guard(text, names=names, tenant_id=tid)
        from v2 import owner_vocab as _ov  # noqa: PLC0415 — the owner's own words, never «الوكيل»
        return _ov.for_session(text, session)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_dialect_guard.last_mile_failed", error=type(e).__name__)
        return text


__all__ = ["count", "drop_stray", "fix_markdown", "guard", "is_arabic_line", "last_mile", "leak_words", "leaks",
           "names_for", "on", "rewrite_leaks"]
