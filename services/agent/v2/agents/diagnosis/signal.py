"""v2/agents/diagnosis/signal.py — failure-signal extraction.

Step 1 of the bug-diagnosis pass: turn the customer's free-text bug
report into a structured FailureSignal we can anchor a code trace on.

Two layers, in order (deterministic first — cheapest + most reliable):

  1. `extract_signal_deterministic` — pure regex. Pulls the machine-
     recognisable shapes a bug report usually carries: a quoted error
     string, an HTTP method + endpoint, an HTTP status code, an
     expected-vs-actual phrasing, and stack-frame-looking lines. No LLM,
     no network, always safe to run.

  2. `enrich_signal_llm` — a single, small LLM call that fills the gaps
     the regex missed (e.g. an error message stated in prose, an
     expected/actual pair phrased conversationally). Optional and
     best-effort: if it fails or returns junk, the deterministic signal
     stands.

The real coupon incident (session 8a50d8f7) is the reference case: the
message carried `"No Details"` (quoted error) + `POST /v1/coupon/MC26`
(method + endpoint) + a payload. The deterministic layer alone
recovers all three — no LLM needed to anchor.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from observability.logging import get_logger

from .models import FailureSignal

_log = get_logger("squadcode.diagnosis.signal")

# ── Deterministic patterns ───────────────────────────────────────────

# HTTP method + path:  POST /v1/coupon/MC26   |   GET  /api/users
# An OPTIONAL host lets an inline "VERB https://host/path" (a browser/Slack
# paste) resolve to the bare path atomically with its verb.
_HTTP_METHOD_PATH = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b\s+"
    r"(?:https?://[^\s/'\"`<>|]+)?"
    r"(/[^\s'\"`,;)\]<>|]+)",
    re.IGNORECASE,
)
# A bare path when no method precedes it: /v1/coupon/MC26
_BARE_PATH = re.compile(r"(?<![\w/])(/[a-zA-Z0-9][\w\-./]{2,})")
# Path INSIDE a full URL:  https://host/v1/users/27  →  /v1/users/27.
# A browser DevTools bug report pastes the failing request as a full URL,
# where `_BARE_PATH` can't see the path (the host char before it fails the
# "not preceded by a word char" lookbehind).
_URL_PATH = re.compile(
    r"https?://[^\s/'\"`<>|]+(/[^\s'\"`,;)\]<>|]+)",
    re.IGNORECASE,
)
# HTTP verb stated as its own labeled field AFTER the URL:
#   Request Method: PATCH   |   Method\nPATCH
# Anchored to a line start (after an optional "Request ") so a prose
# "payment method: PATCH the record" does NOT read as an HTTP verb.
_LABELED_METHOD = re.compile(
    r"(?:^|\n)[ \t]*(?:request[ \t]+)?method\b[ \t]*[:=]?\s*"
    r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b",
    re.IGNORECASE,
)
# HTTP status:  400  |  500  |  status 404  |  HTTP 502
_HTTP_STATUS = re.compile(
    r"\b(?:status(?:\s*code)?\s*[:=]?\s*|http\s+|error\s+)?"
    r"([1-5][0-9]{2})\b",
    re.IGNORECASE,
)
# Quoted error string:  "No Details"  |  'null reference'  |  `KeyError`
_QUOTED = re.compile(r"""["'`]([^"'`\n]{2,120})["'`]""")
# expected X but got Y | should be X but got Y | supposed to be X, actual Y
_EXPECTED_ACTUAL = re.compile(
    r"(?:expect(?:ed|ing)?|should\s+(?:be|return|show|have)|"
    r"supposed\s+to\s+(?:be|return|show))\s+"
    r"(?:to\s+(?:be|get|see|return)\s+)?(.{1,80}?)\s+"
    r"(?:but|,|;)\s*(?:got|actual(?:ly)?(?:\s+(?:got|is|was))?|instead|returned)\s+(.{1,80})",
    re.IGNORECASE | re.DOTALL,
)
# Contrastive-absence symptom — the natural-language bug shape that carries NO
# "expected…but got…" cue word: "<source> shows/has N <thing> … BUT <read side>
# returns/shows NO/NONE/ZERO <thing>". Anchored AT the conjunction — the earlier
# `(?P<pre>.{1,120}?)` lead group re-scanned ≤120 offsets per start position, a
# measured multi-second stall on a long pasted message (fable review 2026-08-21);
# `expected` is now recovered in Python from the clause before the match. `obj`
# is GREEDY so the stoplist below sees the whole phrase ("no known issues" →
# "issues", not just the first word "known").
_CONTRAST_ABSENCE = re.compile(
    r"\b(?:but|however|whereas)\b[^.?!]{0,90}?"
    r"(?P<neg>(?:returns?|shows?|gives?|displays?|renders?|gets?|"
    r"lists?|loads?|contains?|include[sd]?|has|have|had)\s+"
    r"(?:no|none|zero|nothing|empty|not\s+any|0)\s+"
    r"(?P<obj>[a-zA-Z][\w\- ]{1,60}))",
    re.IGNORECASE,
)
# Link-ish tokens — a scheme URL OR a bare host/path (a Slack `<url|label>`
# keeps the schemeless label; DevTools pastes a bare `host.com/path`). Collapsed
# to a space in the CONTRAST copy only, so a link glued between "but" and
# "returns no X" doesn't blow the bounded gap. Label repetition is BOUNDED
# ({1,5}) so the bare-host branch stays LINEAR — an unbounded `+`/`{2,}` host
# was quadratic on dotted spam (measured 20s/40KB, fable review 2026-08-21).
_LINKISH = re.compile(
    r"https?://[^\s<>|)\]]+|\b[\w-]+(?:\.[\w-]+){1,5}/[^\s<>|)\]]*",
    re.IGNORECASE)
# Absent things whose absence is DESIRABLE — never a failure signal.
_NONFAILURE_ABSENT = {
    "error", "errors", "warning", "warnings", "issue", "issues",
    "problem", "problems", "exception", "exceptions", "bug", "bugs",
    "defect", "defects", "duplicate", "duplicates", "downtime",
    "complaint", "complaints", "crash", "crashes", "failure", "failures",
    "regression", "regressions",
}
# Requirement/wish lead words: a contrast that STATES a rule/wish, not a
# symptom. Covers the polite-request register (please / would like / can you)
# fable flipped through the narrower first set.
_REQUIREMENT_LEAD = (
    "should", "must", "shall", "want", "need", "expect", "prefer", "wish",
    "please", "'d like", "would like", "could you", "can you", "make sure",
    "ensure", "so that", " add ", " build ",
)
# The symptom is real only when the ABSENT thing is the SAME thing the source
# clause is about: the object head-noun ECHOES in the source clause, OR a
# concrete endpoint was extracted. A bare presence cue (any digit / "has")
# leaked count-carrying feature asks — "has 3 tabs but has no export button" —
# because "button" is not what the clause was about (fable review 2026-08-21,
# round 2: echo-or-endpoint keeps 8/10 real bugs while dropping 8/8 false ones).
# Clause-continuation words end the object so a trailing clause can neither mask
# a stoplist word nor pollute the echo/actual ("no courses AND the error banner").
_CLAUSE_BREAK = re.compile(
    r"\b(?:and|because|since|so|related|when|while|for|that|which|but)\b")


def _norm_noun(w: str) -> str:
    return w[:-1] if w.endswith("s") and len(w) > 3 else w


# A URL the customer asks to CREATE is a wanted new endpoint, not a bug anchor.
# ("new " is NOT a create cue — "the new orders endpoint fails 500" is a bug
# report about recently-shipped code, fable review 2026-08-21 round 2.)
_CREATE_CUE = ("add ", "create", "build", "want ", "need ", "would like",
               "wish", "should be")
# Stack-frame-ish lines: "  at Foo.Bar (File.cs:123)" / 'File "x.py", line 5'
_STACK_FRAME = re.compile(
    r"""(?:^|\n)\s*(?:at\s+[\w.<>$]+.*?|File\s+["'].+?["'],\s*line\s+\d+.*?)$""",
    re.MULTILINE,
)

# A word that looks like a payload key/value blob the user pasted.
_PAYLOAD_JSONISH = re.compile(r"(\{[^{}]{2,400}\})", re.DOTALL)

# Common status-code false positives we DON'T want to read as HTTP
# status (years, prices). Only trust a 3-digit number as a status when
# it's in the HTTP range AND either prefixed by a status word or sits
# alone. Range check ([1-5]xx) is in the regex; here we drop obvious
# non-statuses (e.g. "200" that is a price would still be 2xx — we
# accept it only when a status/http/error word cued it, see below).


def extract_signal_deterministic(message: str) -> FailureSignal:
    """Pure-regex failure-signal extraction. Never raises; an empty
    message yields an empty (non-actionable) signal."""
    sig = FailureSignal(source="deterministic")
    text = (message or "").strip()
    if not text:
        return sig
    # Bound the scan on customer-controlled text (Slack allows ~40KB). Without
    # this every regex below runs on the full paste on the message-arrival event
    # loop — a measured multi-second stall (fable review 2026-08-21). Keep HEAD
    # (where a bug's anchor usually sits) AND TAIL (a log-first paste puts the
    # failing request line at the bottom) so a big paste still yields a signal.
    if len(text) > 6000:
        text = text[:4500] + "\n" + text[-1500:]

    try:
        # 1) HTTP method + path (strongest endpoint signal). Handles the
        #    inline "VERB /path" and "VERB https://host/path" shapes.
        m = _HTTP_METHOD_PATH.search(text)
        if m:
            sig.http_method = m.group(1).upper()
            sig.endpoint = m.group(2).rstrip(".,;)")

        # 1b) Labeled verb — a browser report states the method AFTER the URL
        #     as its own "Request Method: PATCH" field, which pattern (1)
        #     never sees. Recover it when we don't already have a method.
        if not sig.http_method:
            lm = _LABELED_METHOD.search(text)
            if lm:
                sig.http_method = lm.group(1).upper()

        # 1c) Endpoint from a full URL — a DevTools paste carries the failing
        #     request as https://host/v1/users/27; a Slack/markdown report wraps
        #     it as <https://host/path|label> where _BARE_PATH's lookbehind
        #     can't clear the host char before the leading "/". Scan EVERY url,
        #     not just the first: a report often LEADS with a reference/report
        #     URL (guard-fail) and names the FAILING endpoint right after the
        #     word "endpoint" (spec_3787efb7: `… but the endpoint <https://v1…
        #     /v2/assigned-training|…> returns no cuz courses` — .search stopped
        #     at the first b2b report URL and missed the real one). Guard
        #     unchanged (adversarial review): accept a URL-derived endpoint ONLY
        #     when an HTTP verb was also recovered or a "Request URL"/"endpoint"
        #     label sits next to it — a docs link in a feature ask never
        #     masquerades as a bug anchor.
        if not sig.endpoint:
            for um in _URL_PATH.finditer(text):
                label_ctx = text[max(0, um.start() - 28):um.start()].lower()
                if (
                    sig.http_method
                    or "request url" in label_ctx
                    or "endpoint" in label_ctx
                ):
                    # …but not a URL the customer is asking to CREATE — a wanted
                    # new endpoint is not a bug anchor (fable review 2026-08-21).
                    if any(c in label_ctx for c in _CREATE_CUE):
                        continue
                    sig.endpoint = um.group(1).rstrip(".,;)")
                    break

        # 1d) Bare path fallback — pick the longest path-looking token
        #     (endpoints are usually the longest slash-token in a msg).
        if not sig.endpoint:
            paths = [p.rstrip(".,;)") for p in _BARE_PATH.findall(text)]
            paths = [p for p in paths if len(p) >= 4 and "/" in p[1:]]
            if paths:
                sig.endpoint = max(paths, key=len)

        # 3) HTTP status — only trust when a status/http/error word cued
        #    it (so a bare "200 users" doesn't become status=200). The
        #    cue may be captured INSIDE the match (the regex swallows an
        #    optional "status "/"http " prefix) or sit just before it, so
        #    check both the matched text and a short lookback.
        _cue_words = ("status", "http", "error", "code", "returned", "response",
                      "returns", "fails", "fail", "throws", "throw", "gives",
                      "give", "with")
        for sm in _HTTP_STATUS.finditer(text):
            ctx = (
                sm.group(0).lower()
                + " "
                + text[max(0, sm.start() - 14):sm.start()].lower()
            )
            if any(w in ctx for w in _cue_words):
                sig.http_status = sm.group(1)
                break

        # 4) Expected vs actual.
        em = _EXPECTED_ACTUAL.search(text)
        if em:
            sig.expected = em.group(1).strip().strip("\"'`.,")
            sig.actual = em.group(2).strip().strip("\"'`.,")

        # 4b) Contrastive-absence symptom (see _CONTRAST_ABSENCE). Only when the
        #     cue-word pass above found no pair. Guards, all precise by
        #     construction (fable review 2026-08-21, rounds 1-2):
        #       * OBJECT is cut at the first clause-continuation word, so a
        #         trailing clause can't mask a stoplist word nor pollute the
        #         echo/actual ("no courses AND the error banner" → "courses").
        #       * the cut object carries no DESIRABLE-absence word (no ISSUES).
        #       * the full conjunction→verb GAP carries no requirement/wish word
        #         (…but SHOULD/please/would-like return no … = a rule).
        #       * the absent thing is what the SOURCE clause is about: its head
        #         noun ECHOES in the source clause OR a real endpoint was mined —
        #         a bare count/"has" leaked feature asks ("has 3 tabs but no
        #         export button").
        #     `expected` = the source clause (trimmed in Python, no regex lead
        #     group); links collapse to a space so a wrapped URL between "but"
        #     and the verb doesn't blow the 90-char gap.
        if not (sig.expected and sig.actual):
            _ctext = _LINKISH.sub(" ", text)
            for _w in "<>|":
                _ctext = _ctext.replace(_w, " ")
            cm = _CONTRAST_ABSENCE.search(_ctext)
            if cm:
                _obj_head = _CLAUSE_BREAK.split(cm.group("obj").lower(), 1)[0]
                _obj_words = [w for w in re.findall(r"[a-z]+", _obj_head)
                              if len(w) >= 3]
                _gap = _ctext[cm.start():cm.start("neg")].lower()
                _pre = re.split(r"[.?!\n]", _ctext[:cm.start()])[-1]
                _pre_nouns = {_norm_noun(w) for w in re.findall(r"[a-z]+", _pre.lower())}
                _echoes = any(_norm_noun(w) in _pre_nouns for w in _obj_words)
                if (
                    not (set(_obj_words) & _NONFAILURE_ABSENT)
                    and not any(w in _gap for w in _REQUIREMENT_LEAD)
                    and (_echoes or sig.endpoint)
                ):
                    _act = _CLAUSE_BREAK.split(
                        cm.group("neg").strip().strip("\"'`.,"), 1)[0].strip()
                    sig.actual = sig.actual or _act[:120]
                    sig.expected = (sig.expected
                                    or _pre.strip().strip("\"'`.,")[-120:].strip())

        # 5) Quoted error string. Skip a quote that IS the endpoint/path.
        for qm in _QUOTED.finditer(text):
            cand = qm.group(1).strip()
            if not cand or cand == sig.endpoint:
                continue
            if cand.startswith("/") and " " not in cand:
                continue  # looks like a path, not an error
            sig.error_message = cand
            break

        # 6) Stack frames.
        frames = [f.strip() for f in _STACK_FRAME.findall(text) if f.strip()]
        sig.stack_frames = frames[:20]

        # 7) Payload — first JSON-ish blob (skip if it's already captured
        #    as expected/actual context).
        pm = _PAYLOAD_JSONISH.search(text)
        if pm:
            sig.payload = pm.group(1)[:600]
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "diagnosis.signal.deterministic_failed",
            error=f"{type(e).__name__}: {str(e)[:160]}",
        )

    return sig


_ENRICH_PROMPT = (
    "You are triaging a software BUG REPORT. Extract the FAILURE SIGNAL — "
    "the concrete evidence of what went wrong — as strict JSON. Do NOT "
    "diagnose or guess a cause; only extract what the report literally "
    "states. Leave a field empty if the report doesn't state it.\n\n"
    "BUG REPORT:\n{message}\n\n"
    "ALREADY EXTRACTED (deterministically — you may correct/complete, "
    "do not drop a correct value):\n{prefill}\n\n"
    "Return ONLY this JSON:\n"
    '{{"error_message": str, "endpoint": str, "http_method": str, '
    '"http_status": str, "payload": str, "expected": str, "actual": str}}\n'
    "Rules: error_message = the literal error text/message the user saw "
    '(e.g. "No Details", "null reference"). endpoint = the URL path only. '
    "expected/actual = the value or behaviour the user expected vs what "
    "happened, ONLY if stated. Empty string for anything not present."
)


def enrich_signal_llm(
    message: str,
    base: FailureSignal,
    *,
    tenant_id: str = "",
    llm_call=None,
) -> FailureSignal:
    """Fill gaps the regex missed with ONE small LLM call. Best-effort:
    on any failure the `base` signal is returned unchanged.

    `llm_call` is injected for testing — defaults to the module's real
    completion helper. It takes (prompt, tenant_id) and returns raw text.
    """
    if llm_call is None:
        llm_call = _default_llm_call
    try:
        prefill = json.dumps(base.to_dict(), ensure_ascii=False)
        prompt = _ENRICH_PROMPT.format(
            message=(message or "").strip()[:4000],
            prefill=prefill,
        )
        raw = llm_call(prompt, tenant_id) or ""
        data = _extract_json(raw)
        if not isinstance(data, dict):
            return base
        # Merge: LLM fills only EMPTY deterministic fields (regex wins on
        # what it already found — it's the more reliable layer).
        merged = FailureSignal(
            error_message=base.error_message or str(data.get("error_message") or "").strip(),
            endpoint=base.endpoint or str(data.get("endpoint") or "").strip(),
            http_method=base.http_method or str(data.get("http_method") or "").strip().upper(),
            http_status=base.http_status or str(data.get("http_status") or "").strip(),
            payload=base.payload or str(data.get("payload") or "").strip()[:600],
            expected=base.expected or str(data.get("expected") or "").strip(),
            actual=base.actual or str(data.get("actual") or "").strip(),
            stack_frames=list(base.stack_frames),
            source="deterministic+llm",
        )
        return merged
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "diagnosis.signal.enrich_failed",
            error=f"{type(e).__name__}: {str(e)[:160]}",
        )
        return base


def _loads_dict(candidate: str) -> Optional[dict]:
    """json.loads that returns a dict or None (never raises). A parse miss
    here is expected control flow — logged at debug so it's observable
    without a bare best-effort swallow the ratchet reads as a hidden error."""
    try:
        v = json.loads(candidate)
    except (ValueError, TypeError) as e:
        _log.debug("diagnosis.signal.json_miss", error=f"{type(e).__name__}")
        return None
    return v if isinstance(v, dict) else None


def _extract_json(text: str) -> Optional[dict]:
    """Tolerant JSON extraction (raw / fenced / first {...})."""
    t = (text or "").strip()
    if not t:
        return None
    fence = re.search(r"```(?:json)?\s*(.+?)```", t, re.DOTALL)
    if fence:
        t = fence.group(1).strip()
    direct = _loads_dict(t)
    if direct is not None:
        return direct
    m = re.search(r"\{.*\}", t, re.DOTALL)
    if m:
        return _loads_dict(m.group(0))
    return None


def _default_llm_call(prompt: str, tenant_id: str) -> str:
    """One small completion under stage=diagnosis. Mirrors po_audit's
    helper: model rides the 'analysis' resolver; the STAGE tag is ours.
    max_tokens=model_out_limit(model) per the founder no-hardcoded-cap
    rule (a signal extraction is short but reasoning models eat budget
    before the JSON lands). Never raises — returns "" on any failure."""
    try:
        import time as _t

        import litellm

        from claude_runner import _get_litellm_model, _safe_temperature
        from contracts.model_limits import model_out_limit
        from cost import context as _cost_ctx
        from cost.explicit_charge import charge_completion, mark_skip_hook_charge
        from v2.llm_provider_errors import (
            classify_provider_error,
            next_model_after_failure,
        )

        model, _provider = _get_litellm_model("analysis")
        # 2026-10-20: walk the 'analysis' chain on provider billing/quota/
        # auth/rate errors (DeepSeek Insufficient-Balance incident) instead
        # of giving up on the first model. Kill switch:
        # discovery-provider-fallback off.
        _tried: set = set()
        for _attempt in range(4):
            _tried.add((model, _provider))
            kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": model_out_limit(model),
                "temperature": _safe_temperature(model, 0),
                "timeout": 120,
            }
            try:
                with _cost_ctx.scope(stage="diagnosis", tenant_id=tenant_id or None):
                    mark_skip_hook_charge(kwargs)
                    _t0 = _t.perf_counter()
                    resp = litellm.completion(**kwargs)
                    charge_completion(
                        kwargs=kwargs, resp=resp,
                        latency_ms=int((_t.perf_counter() - _t0) * 1000),
                    )
                return (resp.choices[0].message.content or "").strip()
            except Exception as e:  # noqa: BLE001
                _kind = classify_provider_error(e)
                _nxt = (next_model_after_failure(model, _provider, "analysis",
                                                 kind=_kind, tried=_tried)
                        if _kind and _attempt < 3 else ("", ""))
                if not _nxt[0]:
                    raise
                _log.warning(
                    "diagnosis.signal.llm_fallback",
                    kind=_kind, from_model=model, to_model=_nxt[0],
                    error=str(e)[:160],
                )
                model, _provider = _nxt
        return ""
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "diagnosis.signal.llm_failed",
            error=f"{type(e).__name__}: {str(e)[:200]}",
        )
        return ""
