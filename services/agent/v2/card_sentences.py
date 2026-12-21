"""v2/card_sentences.py — the final result card's fixed English lines as FULL
sentences, rendered once through the language layer (card-sentences-i18n,
default on; S-AKXQ8J / spec_464cbc589aa74331, 2026-11-09).

The Arabic card of S-AKXQ8J carried English fragments: the header
("Your 3 pull requests are ready — but NOT safe to merge yet: …",
drift_explain.adjust_header), "Step 2 is in this pull request"
(failure_copy.group_line) and "🔗 Review (⛔ don't merge yet — see contract
problems …)" (drift_explain.review_line). result_card.build marks the whole
Arabic card pre-localized, so the formatter's English lines were never
translated; a Turkish / German card was English end to end.

Pattern = the closed-plan note:
  * for a non-English reader the formatter emits each line as ONE full English
    sentence inside invisible SLOT sentinels (slot());
  * localize() renders every slot of the card in ONE call through
    language_layer.translate_from_english (leftover-English polish + the
    reader's stored Arabic dialect, SQ_AR_DIALECT) and marks the result
    pre-localized, so nothing translates it twice; English on any failure;
  * English readers get the legacy lines byte for byte (no slot is emitted).

"What was fixed:" is the planner's customer_summary, written at PLAN time
("what they will SEE after the fix") — a promise in any language. It cannot be
re-tensed deterministically in every language, so the label says what it is:
"What the plan was:" (plan_label).

.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.card_sentences")

_OFF = ("0", "off", "false", "no")
# invisible sentinels (same alphabet as contracts/card_v2 KEEP; distinct codes)
SLOT_START = "\u2064\u2061\u2061\u2064"
SLOT_END = "\u2064\u2061\u2062\u2064"
ATTENTION = "\u2064\u2061\u2064"   # «needs attention» card for request_status (the header is localized)
_SLOT_RE = re.compile(re.escape(SLOT_START) + r"([\s\S]*?)" + re.escape(SLOT_END))
_TOK_RE = re.compile(r"`?\s*§\s*(\d+)\s*`?")
_BIDI = re.compile("[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]")
_CACHE: dict = {}
_CACHE_MAX = 500
LABEL_FIXED = "*What was fixed:*"
LABEL_PLAN = "*What the plan was:*"
# cardfix 2026-11-09 (S-CPHC1Y): the plan label is FIXED per language, never model-translated
# (the slotted label came back «ما كانت الخطة:» = "what the plan was NOT"). card-full-i18n.
PLAN_LABELS = {"ar": "الخطة كانت:", "tr": "Plan şuydu:", "de": "Der Plan war:", "es": "El plan era:",
               "fr": "Le plan était :", "it": "Il piano era:", "pt": "O plano era:", "nl": "Het plan was:"}


def enabled() -> bool:
    return True


def base_lang(lang: Any) -> str:
    return (str(lang or "en").strip().lower().replace("_", "-").split("-")[0]) or "en"


def wants(lang: Any) -> bool:
    """Emit slots for this reader? (flag on and a non-English reader)."""
    return bool(lang) and base_lang(lang) != "en"


def slot(en: str) -> str:
    return f"{SLOT_START}{en}{SLOT_END}" if en else en


def lang_of(st: Optional[dict] = None, ctx: Optional[dict] = None) -> str:
    """The card's reader language carried on the steps view / the drift ctx."""
    return str((st or {}).get("lang") or (ctx or {}).get("card_lang") or "")


# ── the sentences (English source, full sentences) ────────────────────────

def _and(nums: list) -> str:
    nums = [str(n) for n in nums]
    return nums[0] if len(nums) == 1 else ", ".join(nums[:-1]) + " and " + nums[-1]


def header(header_in: str, st: Optional[dict], pr_count: int, nn: str, att_txt: str) -> str:
    """drift_explain.adjust_header for a non-English reader."""
    h = (header_in or "").strip()
    if h.startswith("*⚠️ Partly done") or h.startswith("*❌ Couldn't finish"):
        core = (h[:-1] if h.endswith("*") else h).rstrip(".")
        tail = (f"{att_txt[:1].upper()}{att_txt[1:]}. " if att_txt else "") + f"It is not safe to merge yet: {nn}."
        return f"{core}. {ATTENTION}{slot(tail)}*"
    if pr_count == 1:
        s = f"Your PR is ready, but it is not safe to merge yet: {nn}."
    else:
        s = f"Your {pr_count} PRs are ready, but they are not safe to merge yet: {nn}."
    out = f"*⚠️ {ATTENTION}{slot(s)}*"
    if st and st.get("total"):
        steps = f"{st['done']} of {st['total']} steps are done" + (f"; {att_txt}" if att_txt else "") + "."
        out += f" _{slot(steps)}_"
    return out


def review(pr_url: str, nums: list, explain: bool) -> str:
    """drift_explain.review_line for a non-English reader."""
    ref = (f" See contract problem{'s' if len(nums) > 1 else ''} {_and(nums)} below." if explain and nums else "")
    return f"🔗 ⛔ {slot('Review this pull request, but do not merge it yet.' + ref)} {pr_url}"


def group(steps_txt: str, plural: bool) -> str:
    """failure_copy.group_line for a non-English reader."""
    return f"_{slot(steps_txt + (' are' if plural else ' is') + ' in this pull request.')}_"


def not_safe_head(head: str) -> bool:
    """A final-card header that says «NOT safe to merge» (English or localized)."""
    return isinstance(head, str) and (ATTENTION in head or "NOT safe to merge" in head or "not safe to merge" in head)


def plan_label(st: Optional[dict] = None, ctx: Optional[dict] = None) -> str:
    """The label above the planner's customer_summary (a plan-time promise)."""
    lang = lang_of(st, ctx)
    if wants(lang) and base_lang(lang) in PLAN_LABELS and _fixed_labels():
        from v2 import prelocalized as _pl  # noqa: PLC0415 — already in the reader's language
        return _pl.mark(f"*{PLAN_LABELS[base_lang(lang)]}*")
    return f"*{slot('What the plan was:')}*" if wants(lang) else LABEL_PLAN


def _fixed_labels() -> bool:
    return True


# ── render (async, the language layer) ────────────────────────────────────

def strip(text):
    """Slot sentinels removed, the English kept (idempotent)."""
    from v2.contracts import card_v2 as _cv2  # noqa: PLC0415
    if not isinstance(text, str):
        return text
    return _cv2.strip(_SLOT_RE.sub(lambda m: m.group(1), text))


async def _layer_translate(text: str, lang: str) -> str:
    from v2.language_layer import translate_from_english  # noqa: PLC0415 — polish + dialect
    return await translate_from_english(text, lang)


def _parse(out: str, n: int) -> Optional[list]:
    parts = _TOK_RE.split(out or "")
    got: dict = {}
    for k in range(1, len(parts) - 1, 2):
        if parts[k].isdigit():
            got[int(parts[k])] = parts[k + 1].strip()
    if sorted(got) != list(range(n)) or not all(got.values()):
        return None
    return [got[k] for k in range(n)]


def _ok(src: str, out: Any) -> bool:
    return isinstance(out, str) and bool(out.strip()) and out.strip() != src.strip()


async def _render_all(segs: list, L: str, translate: Callable, dialect: str) -> dict:
    """{english: localized} for every segment — ONE translate call (batched with
    protected §n tokens); per-segment calls only when the batch can't be parsed."""
    from v2 import prelocalized as _pl  # noqa: PLC0415
    done = {s: _CACHE[(L, dialect, s)] for s in segs if (L, dialect, s) in _CACHE}
    todo = [s for s in segs if s not in done]
    if not todo:
        return done
    res: Optional[list] = None
    try:
        if len(todo) == 1:
            res = [await translate(todo[0], L)]
        else:
            joined = "\n\n".join(f"`§{i}` {s}" for i, s in enumerate(todo))
            res = _parse(_pl.strip(await translate(joined, L) or ""), len(todo))
            if res is None:
                _log.info("card_sentences.batch_unparsed", lang=L, n=len(todo))
                res = [await translate(s, L) for s in todo]
    except Exception as e:  # noqa: BLE001 — English on failure
        _log.warning("card_sentences.translate_failed", lang=L, error=type(e).__name__)
        return done
    for s, out in zip(todo, res or []):
        out = _pl.strip(out) if isinstance(out, str) else out
        if _ok(s, out):
            if len(_CACHE) >= _CACHE_MAX:
                _CACHE.clear()
            _CACHE[(L, dialect, s)] = out.strip()
            done[s] = out.strip()
    return done


async def _owner_register(segs: list, tr: dict, dialect: str) -> dict:
    """The slots already in Arabic but in MSA (the plan's customer summary, the PR's How-to-use lines) — the
    language layer returns Arabic unchanged — rewritten once in the card's dialect. Never raises."""
    try:
        from v2 import owner_gate as _og  # noqa: PLC0415
        todo = [s for s in segs if s not in tr and _og.needs_register(s, dialect)]
        return await _og.to_register(todo, dialect) if todo else {}
    except Exception as e:  # noqa: BLE001
        _log.debug("card_sentences.owner_register_failed", error=type(e).__name__)
        return {}


def _one_card_dialect() -> bool:
    try:
        from v2.contracts import drift_explain as _dx  # noqa: PLC0415
        return _dx.one_post_on()
    except Exception as e:  # noqa: BLE001
        _log.debug("card_sentences.one_post_flag_failed", error=type(e).__name__)
        return False


def _inside_pl(text: str, pos: int) -> bool:
    from v2 import prelocalized as _pl  # noqa: PLC0415
    return text.count(_pl.START, 0, pos) > text.count(_pl.END, 0, pos)


async def localize(text: str, lang: Any, *, translate: Optional[Callable] = None, user_id: str = "",
                   tenant_id: str = "", session_id: str = "") -> str:
    """Every slot of text → the reader's language, pre-localized (English when the
    layer fails / the reader is English). KEEP sentinels at a slot's edges stay
    around it (inside the pre-localized span). Never raises."""
    if not isinstance(text, str) or SLOT_START not in text:
        return text
    try:
        from v2 import prelocalized as _pl  # noqa: PLC0415
        from v2.contracts import card_v2 as _cv2  # noqa: PLC0415
        L = base_lang(lang)
        if L == "en":
            return _SLOT_RE.sub(lambda m: m.group(1), text)
        dialect, _dtok = "", None
        if L == "ar":
            try:
                from v2 import translate_polish as _tp  # noqa: PLC0415
                dialect = _tp.arabic_dialect(user_id=user_id, tenant_id=tenant_id)
                if _one_card_dialect() and not _tp.stored_dialect(user_id=user_id, tenant_id=tenant_id):
                    dialect = _tp.CARD_DEFAULT_DIALECT   # no stored dialect: the card's fixed lines' dialect
                _dtok = _tp.card_dialect_override(dialect)
            except Exception as e:  # noqa: BLE001
                _log.debug("card_sentences.dialect_failed", error=type(e).__name__)
                dialect = "msa"

        def _edges(raw: str) -> tuple:
            ks = _cv2.KEEP_START if raw.startswith(_cv2.KEEP_START) else ""
            ke = _cv2.KEEP_END if raw.endswith(_cv2.KEEP_END) else ""
            return ks, raw[len(ks):len(raw) - len(ke)], ke

        segs: list = []
        for m in _SLOT_RE.finditer(text):
            src = _BIDI.sub("", _edges(m.group(1))[1]).strip()
            if src and src not in segs:
                segs.append(src)
        from cost import context as _cc  # noqa: PLC0415
        token = _cc.update(session_id=session_id or None, tenant_id=tenant_id or None)
        try:
            fixed: dict = {}
            try:   # our own fixed sentences (step group, merge order) from templates
                from v2 import fixed_sentences as _fx  # noqa: PLC0415
                fixed = _fx.render_all(segs, L, dialect, tenant_id)
            except Exception as e:  # noqa: BLE001 — the model renders them
                _log.debug("card_sentences.fixed_failed", error=type(e).__name__)
            native: set = set()
            try:   # an Arabic slot is never sent to the English translator — register pass only
                from v2 import plan_card_owner as _pco  # noqa: PLC0415
                if _pco.on(tenant_id):
                    native = {s for s in segs if s not in fixed and _pco.in_target_script(s, L)}
            except Exception as e:  # noqa: BLE001
                _log.debug("card_sentences.native_failed", error=type(e).__name__)
            tr = await _render_all([s for s in segs if s not in fixed and s not in native], L,
                                   translate or _layer_translate, dialect)
            tr = {**tr, **fixed}
            if L == "ar":   # Arabic slots written in MSA (plan, How to use) → the reader's dialect
                tr.update(await _owner_register(segs, tr, dialect))
        finally:
            _cc.reset(token)
            if _dtok is not None:
                from v2 import translate_polish as _tp2  # noqa: PLC0415
                _tp2.reset_card_dialect(_dtok)

        def _rep(m: re.Match) -> str:
            ks, body, ke = _edges(m.group(1))
            out = tr.get(_BIDI.sub("", body).strip())
            if not out:
                return ks + body + ke
            lead, trail = body[:len(body) - len(body.lstrip())], body[len(body.rstrip()):]
            res = ks + lead + out + trail + ke
            return res if _inside_pl(text, m.start()) else _pl.mark(res)
        res = _SLOT_RE.sub(_rep, text)
        _log.info("card_sentences.localized", lang=L, dialect=dialect or None, slots=len(segs),
                  rendered=sum(1 for s in segs if s in tr))
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("card_sentences.localize_failed", error=type(e).__name__)
        return strip(text)


async def localize_for(text: str, session: Optional[dict], *, translate: Optional[Callable] = None) -> str:
    """localize() in the request's stored language (customer_outbound.session_lang)."""
    if not isinstance(text, str) or SLOT_START not in text:
        return text
    s = session or {}
    from v2 import closed_note_i18n as _cni  # noqa: PLC0415
    return await localize(text, _cni.stored_lang(s), translate=translate, user_id=str(s.get("phone") or ""),
                          tenant_id=str(s.get("tenant_id") or ""), session_id=str(s.get("id") or ""))


__all__ = ["ATTENTION", "LABEL_FIXED", "LABEL_PLAN", "SLOT_END", "SLOT_START", "base_lang",
           "enabled", "group", "header", "lang_of", "localize", "localize_for", "not_safe_head", "plan_label", "review",
           "slot", "strip", "wants"]
