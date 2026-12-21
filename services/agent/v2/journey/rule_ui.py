"""v2/journey/rule_ui.py — a "ui" step that proves a business rule / acceptance criterion always checks a control.

sq-e2e-followalong r14 (acmeapp#135 f28 on aa6561ed): the spec model gave the visitor's
"BR-1-back-to-academy-button" ui step "fields": {} — the walk looked for nothing, found nothing missing and passed
the rule without ever checking the «رجوع للأكاديمية» button. A rule-bound ui step (id starting with a rule /
criterion id: "BR-1-…", "AC-2-…", or carrying "rule" / "criterion") must name at least one control:

* added_labels(changes)  — the visible strings the PR adds: i18n values on added lines of ar.json / en.json
  (…/i18n/, locales/ …), the ones a changed template renders ({{ 'X.KEY' | translate }}, t('X.KEY')) first,
  plus plain text an added template line shows (>Text<).
* fill(spec, labels, goals)  — a rule-bound ui step with empty fields gets the added label(s) of the UI language
  that best match its rule text (any-of: "fields_any": true, "fields_from": "pr_diff").
* problems(spec)  — a rule-bound ui step still with no field → the spec goes back for repair (soft: the journey is
  kept; the walk then fails that step, never passes it).
* empty_reason(step)  — walk side: such a step fails ("checks no control") instead of passing.

journey-rule-ui-controls (default on; =off → as before: an empty ui step passes).
"""
from __future__ import annotations

import json
import re
import sys
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey")

EMPTY = "proves a rule but checks no control"
_OFF = ("0", "off", "false", "no")
_RULE_ID = re.compile(r"^\s*((?:BR|AC)-?\d+)(?=$|[-_ :.])", re.I)
_I18N_FILE = re.compile(r"(?i)(?:^|/)(?:i18n|locales?|langs?|translations?)/(?:.*/)?(ar|en)(?:[-_][\w-]+)?\.json$")
_TEMPLATE_FILE = re.compile(r"(?i)\.(html?|tsx|jsx|vue|svelte|cshtml|razor|hbs|ejs)$")
_KV = re.compile(r'^\s*"([^"]+)"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,?\s*$')
_TKEY = re.compile(r"""['"]([A-Za-z0-9_.\-]+\.[A-Za-z0-9_\-]+)['"]\s*\|\s*translate|\bt\(\s*['"]([A-Za-z0-9_.\-]+)['"]""")
_TEXT = re.compile(r">([^<>{}]*[^\W\d_][^<>{}]*)<")


def enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="rule_ui.py:enabled", error=sys.exc_info()[0].__name__)
        return True


def rule_id(step: dict) -> str:
    """The rule / criterion a step proves ('' = none)."""
    for k in ("rule", "criterion"):
        v = str((step or {}).get(k) or "").strip()
        if v:
            m = _RULE_ID.match(v)
            return m.group(1).upper() if m else v[:40]
    m = _RULE_ID.match(str((step or {}).get("id") or ""))
    return m.group(1).upper() if m else ""


def _added(patch: str) -> list:
    return [ln[1:] for ln in str(patch or "").splitlines() if ln.startswith("+") and not ln.startswith("+++")]


def _unescape(v: str) -> str:
    try:
        return json.loads(f'"{v}"')
    except ValueError:
        log.debug("journey.ignored", at="rule_ui.py:_unescape", error=sys.exc_info()[0].__name__)
        return v


def added_labels(changes: Optional[list]) -> list:
    """PURE. [{"text", "lang", "key", "rendered"}] — the visible strings the PR's diff adds (i18n values + template
    text), the ones an added template line renders first. Never raises."""
    try:
        i18n: list = []
        keys: list = []
        plain: list = []
        for c in changes or []:
            for f in (c or {}).get("files") or []:
                path = str(f.get("path") or "").replace("\\", "/")
                if f.get("status") == "removed":
                    continue
                m = _I18N_FILE.search(path)
                if m:
                    for ln in _added(f.get("patch") or ""):
                        kv = _KV.match(ln)
                        if kv and not re.search(r"\{\{|%s|\{\d\}", kv.group(2)):
                            i18n.append({"key": kv.group(1), "text": _unescape(kv.group(2)).strip(),
                                         "lang": m.group(1).lower()})
                elif _TEMPLATE_FILE.search(path):
                    for ln in _added(f.get("patch") or ""):
                        for a, b in _TKEY.findall(ln):
                            keys.append((a or b).split(".")[-1])
                        if "<!--" in ln:
                            continue
                        for t in _TEXT.findall(ln):
                            t = t.strip()
                            if 1 < len(t) <= 60 and not re.search(r"[|$=;]", t):
                                plain.append(t)
        out: list = []
        seen: set = set()
        for it in sorted(i18n, key=lambda x: x["key"] not in keys):
            if it["text"] and 1 < len(it["text"]) <= 60 and (it["text"], it["lang"]) not in seen:
                seen.add((it["text"], it["lang"]))
                out.append({**it, "rendered": it["key"] in keys})
        for t in plain:
            lang = "ar" if re.search(r"[\u0600-\u06ff]", t) else "en"
            if (t, lang) not in seen:
                seen.add((t, lang))
                out.append({"text": t, "lang": lang, "key": "", "rendered": True})
        return out[:24]
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="rule_ui.py:added_labels", error=type(e).__name__)
        return []


def _fold(s: str) -> str:
    s = re.sub(r"[\u064b-\u065f\u0670\u0640\u200e\u200f]", "", str(s or "").lower())
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ى", "ي"), ("ة", "ه")):
        s = s.replace(a, b)
    return s


def _words(s: str) -> set:
    return {w for w in re.split(r"[^\w]+", _fold(s)) if len(w) > 2}


def _rule_texts(goals: Optional[list]) -> dict:
    out: dict = {}
    for g in goals or []:
        m = re.match(r"^\s*RULE\s+((?:BR|AC)-?\d+)\b", str(g), re.I)
        if m:
            out[m.group(1).upper()] = str(g)
    return out


def pick(labels: list, text: str, lang: str = "ar", n: int = 2) -> list:
    """PURE. The added labels (UI language first) that best match a rule's text; none match → the rendered ones."""
    pool = [x for x in labels if x.get("lang") == lang] or list(labels)
    tw, tf = _words(text), _fold(text)

    def score(x):
        t = _fold(x["text"])
        return (t in tf, len(_words(t) & tw), bool(x.get("rendered")))
    ranked = sorted(pool, key=score, reverse=True)
    best = [x for x in ranked if score(x)[0] or score(x)[1]] or [x for x in ranked if x.get("rendered")]
    return best[:n]


def _alt(labels: list, x: dict) -> list:
    """The same key's text in the other language (a hint: an English page still finds it)."""
    return [y["text"] for y in labels if x.get("key") and y.get("key") == x["key"] and y["text"] != x["text"]][:2]


def fill(spec: dict, labels: list, goals: Optional[list] = None, lang: str = "ar",
         page_ok: Optional[Callable[[str, str], bool]] = None) -> dict:
    """A rule-bound ui step with no fields gets the added labels that match its rule (any-of). Returns a new spec.
    page_ok(page, app): the step's page is one the change touches (a label the PR adds is not on another page —
    such a step stays empty and goes back for repair)."""
    if not labels or not isinstance(spec, dict) or not isinstance(spec.get("journeys"), list):
        return spec
    rules = _rule_texts(goals)
    js = []
    for j in spec["journeys"]:
        if not isinstance(j, dict):
            js.append(j)
            continue
        steps = []
        for s in j.get("steps") or []:
            rid = rule_id(s) if isinstance(s, dict) else ""
            if rid and s.get("kind") == "ui" and not s.get("fields") \
                    and (page_ok is None or page_ok(str(s.get("page") or ""), str(s.get("app") or ""))):
                text = " ".join([rules.get(rid, ""), str(s.get("id") or ""), str(j.get("title") or "")])
                chosen = pick(labels, text, lang)
                if chosen:
                    s = {**s, "fields": {x["text"]: _alt(labels, x) for x in chosen}, "fields_any": True,
                         "fields_from": "pr_diff"}
                    log.info("journey.rule_ui_filled", step=str(s.get("id"))[:60], rule=rid, fields=len(s["fields"]))
            steps.append(s)
        js.append({**j, "steps": steps})
    return {**spec, "journeys": js}


def problems(spec: dict, labels: Optional[list] = None) -> list:
    """PURE. "<journey>/<step>: ui step … checks no control …" for each rule-bound ui step that names no control."""
    out = []
    hint = ", ".join(f"«{x['text']}»" for x in (labels or [])[:6])
    for j in (spec or {}).get("journeys") or []:
        for s in (j or {}).get("steps") or [] if isinstance(j, dict) else []:
            if isinstance(s, dict) and s.get("kind") == "ui" and not s.get("fields") and rule_id(s):
                out.append(f"{j.get('id')}/{s.get('id')}: ui step {EMPTY} — set \"fields\" to the control the change "
                           f"adds on {s.get('page') or 'its page'}, keyed by its visible label, or drop the step when "
                           f"it only opens a page the change does not touch"
                           + (f" (the change adds: {hint})" if hint else " (copy it from ui_labels)"))
    return out


def empty_reason(step: dict) -> str:
    """Walk side: why a ui step must not pass ('' = fine)."""
    if (step or {}).get("fields") or not rule_id(step) or not enabled():
        return ""
    return (f"{rule_id(step)} {EMPTY}: the step names no control to look for on {step.get('page') or 'its page'}, "
            f"so it proves nothing (the spec gave no fields and the change adds no visible text to look for)")


__all__ = ["EMPTY", "enabled", "rule_id", "added_labels", "pick", "fill", "problems", "empty_reason"]
