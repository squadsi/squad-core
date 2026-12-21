"""v2/journey/outbound — a route whose handler calls an AI / outside service, and the request field that skips it.

sq-e2e-followalong r8 (acmeapp#135 rerun f17, owner approved 2026-11-18): the owner's setup call
POST /v1/funnels/{id}/steps answered HTTP 500 "Magic Block generation failed for the ThankYou step after 2 attempts"
— its MediatR handler hands a step WITHOUT pageId to IFunnelStepPageSeeder → IFunnelBlockComposer →
IAcmeAiClient, an AI model the local copy cannot reach (outbound is blocked). The same handler skips that call
when the body links an existing page (if (!request.pageId.HasValue || request.pageId.Value <= 0) { … SeedAsync … }).

A route whose body is a command gets, from its handler's code:
  "outbound"       — the call chain that reaches an AI / outside service ("IFunnelStepPageSeeder.SeedAsync → … →
                     IAcmeAiClient")
  "outbound_skip"  — the body field that skips that call ("pageId"), '' when no field does
  "outbound_via"   — plain create routes for that field's record ("POST /websites/webpage"), so setup can make one
The spec model sends the skip field in setup; the walker treats a 5xx from such a call (or a 5xx whose answer says an
AI / outside call failed) as "not checkable on the local copy" — never as a product failure — and goes on.
(default on). PURE helpers over source texts; never raise.
"""
from __future__ import annotations

import contextvars
import os
import re
import sys
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.journey.outbound")

_OFF = ("0", "off", "false", "no")


def enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("journey.ignored", at="outbound.py:enabled", error=sys.exc_info()[0].__name__)
        return True


# words of a type name that mean "a call leaves the box": an AI model, a payment / e-mail / SMS provider
_OUT_WORDS = frozenset({"ai", "llm", "openai", "anthropic", "bedrock", "gemini", "gpt", "chatgpt", "claude",
                        "stripe", "paypal", "sendgrid", "smtp", "mailgun", "twilio", "litellm"})
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+")
_CLASS = re.compile(r"\bclass\s+(\w+)\s*(?:<[^>]*>)?\s*(?::\s*([^{]+))?\{")
_FIELD = re.compile(r"\b(?:private|protected|internal|public)\s+(?:readonly\s+)?([A-Z]\w*)(?:<[^>;{}()]*>)?\??\s+(_?\w+)\s*;")
_NEXT_CLASS = re.compile(r"\n\s*(?:public|internal)\s+(?:sealed\s+|static\s+|partial\s+|abstract\s+)*class\s")
_HANDLE = re.compile(r"\bHandle\s*\(\s*[\w.<>?]+\s+(\w+)")
_IDX: list = []


def words(name: str) -> set:
    """PURE. The lower-case CamelCase words of a type name (IAcmeAiClient → {i, acme, ai, client})."""
    return {w.lower() for w in _CAMEL.findall(str(name or ""))}


def is_outside(name: str) -> bool:
    """PURE. A type whose name says it calls an AI / outside service."""
    return bool(words(name) & _OUT_WORDS)


def _block(t: str, start: int) -> str:
    nxt = _NEXT_CLASS.search(t[start + 10:])
    return t[start:start + 10 + nxt.start()] if nxt else t[start:]


_TEST_PATH = re.compile(r"(?i)(?:^|[/\\.])tests?(?:[/\\.]|$)|tests?[/\\]|\.tests?\b|fake|mock")


def _index(texts: dict) -> dict:
    """{type name → [(path, class start)]} for every C# class and each interface it implements — implementations
    outside test projects first (a test's FakePageSeeder must not stand in for the real FunnelStepPageSeeder)."""
    key = (id(texts), len(texts or {}), next(iter(texts), "") if texts else "")
    for k, v in _IDX:
        if k == key:
            return v
    idx: dict = {}
    for path, t in (texts or {}).items():
        if not str(path).endswith(".cs") or "class " not in t:
            continue
        for m in _CLASS.finditer(t):
            names = [m.group(1)] + [re.sub(r"<.*", "", b.strip()).strip() for b in (m.group(2) or "").split(",")]
            for n in dict.fromkeys(x for x in names if x):
                idx.setdefault(n, []).append((path, m.start()))
    for n, locs in idx.items():
        locs.sort(key=lambda loc: bool(_TEST_PATH.search(loc[0])))
    idx["\0memo"] = {}
    _IDX.append((key, idx))
    del _IDX[:-4]
    return idx


def _fields(block: str) -> dict:
    return {m.group(2): m.group(1) for m in _FIELD.finditer(block)}


def chain(texts: dict, ty: str, depth: int = 0, seen: Optional[set] = None) -> list:
    """PURE. [ty, dep, …, the outside type] when ty (or what its implementation injects, ≤ 4 levels) calls an AI /
    outside service; [] otherwise."""
    if is_outside(ty):
        return [ty]
    seen = seen if seen is not None else set()
    if depth >= 4 or ty in seen:
        return []
    idx = _index(texts)
    memo = idx["\0memo"]
    if ty in memo:
        return list(memo[ty])
    seen.add(ty)
    out: list = []
    for path, start in [loc for loc in idx.get(ty) or [] if not _TEST_PATH.search(loc[0])][:3]:
        for dep in dict.fromkeys(_fields(_block(texts[path], start)).values()):
            c = chain(texts, dep, depth + 1, seen)
            if c:
                out = [ty] + c
                break
        if out:
            break
    if depth == 0 or out:
        memo[ty] = out
    return out


def _match_brace(s: str, i: int) -> int:
    """Index of the '}' closing the '{' at i (len(s) when unbalanced)."""
    d = 0
    for k in range(i, len(s)):
        if s[k] == "{":
            d += 1
        elif s[k] == "}":
            d -= 1
            if d == 0:
                return k
    return len(s)


def _open_paren(s: str, close: int) -> int:
    d = 0
    for k in range(close, -1, -1):
        if s[k] == ")":
            d += 1
        elif s[k] == "(":
            d -= 1
            if d == 0:
                return k
    return -1


def _if_cond(head: str) -> Optional[str]:
    """The condition when head ends with "if (cond)", else None."""
    if not head.endswith(")"):
        return None
    p = _open_paren(head, len(head) - 1)
    if p > 0 and re.search(r"\bif\s*$", head[:p]):
        return head[p + 1:-1]
    return None


def _guard(body: str, pos: int) -> tuple:
    """(condition, runs_when_true) of the innermost if / else that encloses pos ('' = none)."""
    opens = [i for i, ch in enumerate(body[:pos]) if ch == "{"]
    for o in reversed(opens):
        if _match_brace(body, o) < pos:
            continue
        head = body[:o].rstrip()
        c = _if_cond(head)
        if c is not None:
            return c, True
        m = re.search(r"\belse\s*$", head)
        if m:
            prev = head[:m.start()].rstrip()
            if prev.endswith("}"):
                d, k = 0, len(prev) - 1
                while k >= 0:
                    d += prev[k] == "}"
                    d -= prev[k] == "{"
                    if d == 0:
                        break
                    k -= 1
                c = _if_cond(prev[:k].rstrip())
                if c is not None:
                    return c, False
            return "", True
        if head.endswith(")") or re.search(r"\b(?:try|finally)\s*$", head) or re.search(r"\bcatch\b[^{]*$", head):
            continue                     # foreach / using / while / try: look further out
        break
    return "", True


def skip_field(cond: str, param: str, runs_when_true: bool) -> str:
    """PURE. The request field whose value makes the guarded call NOT run ('' = none). absent-tests
    (!p.f.HasValue, p.f == null, p.f <= 0, IsNullOrWhiteSpace(p.f)) under an if → send f; present-tests under an else
    → send f."""
    if not cond or not param:
        return ""
    p = re.escape(param)
    for f in dict.fromkeys(re.findall(rf"\b{p}\.(\w+)", cond)):
        q = rf"{p}\.{re.escape(f)}"
        absent = re.search(rf"!\s*{q}\.HasValue|{q}\s*==\s*null|{q}(?:\.Value)?\s*<=\s*0|"
                           rf"(?<!!)string\.IsNullOr(?:Empty|WhiteSpace)\(\s*{q}\s*\)", cond)
        present = re.search(rf"(?<!!){q}\.HasValue|{q}\s*!=\s*null|{q}(?:\.Value)?\s*>\s*0|"
                            rf"!\s*string\.IsNullOr(?:Empty|WhiteSpace)\(\s*{q}\s*\)", cond)
        if (runs_when_true and absent) or (not runs_when_true and present and not absent):
            return f
    return ""


def handler_outbound(texts: dict, command: str) -> dict:
    """PURE. {"outbound": "<call> → … → <outside type>", "outbound_skip": "<field>" | ""} for the MediatR handler of
    command when it calls an AI / outside service; {} otherwise. Never raises."""
    try:
        from v2.journey import answers as _ans  # noqa: PLC0415
        hit = _ans._handler_index(texts).get(str(command or "").split(".")[-1])
        if not hit:
            return {}
        block = _block(texts[hit[0]], hit[1])
        hm = _HANDLE.search(block)
        param = hm.group(1) if hm else ""
        start = hm.end() if hm else 0
        for name, ty in _fields(block).items():
            c = chain(texts, ty)
            if not c:
                continue
            call = re.search(rf"\b{re.escape(name)}\s*\.\s*(\w+)\s*\(", block[start:])
            if not call:
                continue
            cond, when = _guard(block, start + call.start())
            return {"outbound": " → ".join([f"{ty}.{call.group(1)}"] + c[1:]),
                    "outbound_skip": skip_field(cond, param, when)}
        return {}
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="outbound.py:handler_outbound", error=type(e).__name__)
        return {}


_AI_PATH = re.compile(r"(?i)(?:^|/)(?:ai|llm|gpt|openai|generate[\w-]*|generation[\w-]*)(?:/|$)")


def via_routes(field: str, routes: list, limit: int = 3) -> list:
    """PURE. Plain create routes ("POST /path") for the record a skip field names (pageId → a POST whose last literal
    segment says "page": /websites/webpage, /websites/landing-page), never an AI / generate route."""
    m = re.match(r"(?i)^(.+?)_?id$", str(field or ""))
    if not m:
        return []
    stem = m.group(1).lower()
    out = []
    for r in routes or []:
        if str(r.get("method") or "").upper() != "POST" or r.get("outbound"):
            continue
        path = str(r.get("path") or "")
        segs = [s for s in path.strip("/").split("/") if s]
        if not segs or "{" in segs[-1] or _AI_PATH.search(path):
            continue
        if stem in segs[-1].lower().replace("-", "").replace("_", ""):
            out.append((len(segs[-1]), len(path), f"POST {path}"))
    return [x[2] for x in sorted(out)[:limit]]


def annotate(routes: list, texts: dict, root: str = "") -> int:
    """Put outbound / outbound_skip / outbound_via on every route whose body command's handler calls an AI / outside
    service. Returns how many. Never raises."""
    n = 0
    try:
        for r in routes or []:
            if not r.get("body_type") or r.get("outbound"):
                continue
            o = handler_outbound(texts, str(r["body_type"]))
            if o:
                r.update(o)
                n += 1
        if service_enabled():       # sq-draft r5: an outside SDK used in the action's service method
            n += service_outbound(routes, texts, root)
        for r in routes or []:
            if r.get("outbound") and r.get("outbound_skip"):
                via = via_routes(r["outbound_skip"], routes)
                if via:
                    r["outbound_via"] = via
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="outbound.py:annotate", error=type(e).__name__)
    return n


# ── sq-draft r5: a controller action whose SERVICE method calls an outside SDK directly ─────────────────────────────
# mainapp#7: POST /v1/request-extend → APIService.sendExtendRequest builds a Stripe PaymentIntent
# (StripeConfiguration.ApiKey = …; new PaymentIntentService()) — no injected *Ai* / *Stripe* type, so handler_outbound
# never saw it, and the local copy's 500 (no Stripe key row, no network) read as a product failure.
_DEF = re.compile(r"\b(?:public|private|protected|internal)\s+(?:(?:static|async|override|virtual|sealed|new)\s+)*"
                  r"[\w.]+(?:<[^;{}()]*?>)?(?:\[\])?\??\s+(\w+)\s*\(")
_CALL = re.compile(r"\b_?\w+\s*\.\s*(\w+)\s*\(")
_OUT_ID = re.compile(r"(?<![.\w])(?:new\s+)?([A-Z]\w{2,})\s*[.(]")
_SKIP_CALLS = frozenset({"Ok", "BadRequest", "NotFound", "ToString", "Parse", "Value", "Where", "Select", "FirstOrDefault",
                         "FirstOrDefaultAsync", "SingleOrDefaultAsync", "ToListAsync", "ToArrayAsync", "AnyAsync",
                         "SaveChangesAsync", "Add", "Include", "getClaimFromRequest", "Equals", "Trim"})


def service_enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store down -> default on
        log.debug("journey.ignored", at="outbound.py:service_enabled", error=sys.exc_info()[0].__name__)
        return True


def _bodies(t: str) -> dict:
    """{method name: [body text]} of the methods defined (with a body) in t."""
    out: dict = {}
    for m in _DEF.finditer(t):
        p = _close_paren(t, m.end() - 1)
        if p < 0:
            continue
        k = p + 1
        while k < len(t) and t[k] in " \t\r\n":
            k += 1
        if k < len(t) and t[k] == "{":
            out.setdefault(m.group(1), []).append(t[k:_match_brace(t, k) + 1][:60000])
    return out


def _close_paren(s: str, i: int) -> int:
    d = 0
    for k in range(i, min(len(s), i + 4000)):
        if s[k] == "(":
            d += 1
        elif s[k] == ")":
            d -= 1
            if d == 0:
                return k
    return -1


# payment / AI SDKs only: a mail / SMS send beside a login or a register call is not what decides its answer
_SVC_WORDS = _OUT_WORDS - {"sendgrid", "smtp", "mailgun", "twilio"}


def _outside_ids(body: str) -> list:
    # an SDK type reads PascalCase; MAS_DEF_AiPrompts (an entity / table) is not a call that leaves the box
    return list(dict.fromkeys(x for x in _OUT_ID.findall(body or "") if "_" not in x and words(x) & _SVC_WORDS))


def full_texts(texts: dict, root: str = "") -> dict:
    """texts with the files the 300 000-char read cut short read whole (APIService.cs is 1.5 MB)."""
    out = dict(texts or {})
    for rel, t in (texts or {}).items():
        if root and len(t) >= 300_000 and str(rel).endswith(".cs"):
            try:
                with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
                    out[rel] = fh.read(4_000_000)
            except OSError:
                log.debug("journey.ignored", at="outbound.py:full_texts", error=sys.exc_info()[0].__name__)
    return out


def service_outbound(routes: list, texts: dict, root: str = "") -> int:
    """PURE over texts (+ the whole big files from root). A write route whose controller action — or a method it
    calls (one hop: _api.sendExtendRequest(…) → APIService.sendExtendRequest) — uses an outside SDK type directly
    (StripeConfiguration, a *Stripe* / *OpenAi* / *Smtp* type) gets "outbound" (no skip field). Returns how many."""
    n = 0
    try:
        cand = [r for r in routes or [] if not r.get("outbound") and r.get("file")
                and str(r.get("method") or "").upper() in ("POST", "PUT", "PATCH")]
        if not cand:
            return 0
        full = full_texts(texts, root)
        idx: dict = {}
        for t in full.values():
            if "{" in t:
                for k, v in _bodies(t).items():
                    idx.setdefault(k, []).extend(v)
        for r in cand:
            t = full.get(str(r["file"])) or ""
            line = int((r.get("auth") or {}).get("line") or r.get("line") or 0)
            if not t or line <= 0:
                continue
            off = sum(len(x) + 1 for x in t.split("\n")[:line - 1])
            m = _DEF.search(t, off)
            if not m:
                continue
            action = m.group(1)
            body = (_bodies(t[m.start():m.start() + 60000]).get(action) or [""])[0]
            hit = _outside_ids(body)
            path = [action]
            if not hit:
                for call in dict.fromkeys(_CALL.findall(body)):
                    if call in _SKIP_CALLS:
                        continue
                    for b in (idx.get(call) or [])[:4]:     # the action's own name too: _api.<same name>(…)
                        hit = _outside_ids(b)
                        if hit:
                            path.append(call)
                            break
                    if hit:
                        break
            if hit:
                r["outbound"] = " → ".join(path + [hit[0]])
                r.setdefault("outbound_skip", "")
                n += 1
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="outbound.py:service_outbound", error=type(e).__name__)
    return n


# ── walk time: a 5xx that is the local copy's blocked outbound, not the product ─────────────────────────────────
_ERR = re.compile(r"(?i)\b(?:magic block generation failed|(?:ai|llm|model) (?:service|provider|generation|call|request)"
                  r"s? failed|generation failed|openai|anthropic|bedrock|gemini|name or service not known|could not "
                  r"resolve host|no such host is known|network is unreachable|connection refused|sendgrid|smtp|stripe)\b")


def unreachable_reason(step: dict, status: Any, doc_text: str) -> str:
    """PURE. Why a failed call is not checkable on the local copy ('' = it is a real failure): a 5xx (or no answer)
    from a route whose handler calls an AI / outside service the step did not skip, or whose answer says such a call
    failed."""
    try:
        st = int(status or 0)
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="outbound.py:unreachable_reason", error=type(e).__name__)
        st = 0
    if st and st < 500:
        return refusal_reason(step, st)
    if step.get("outbound"):
        skip = str(step.get("outbound_skip") or "")
        return ("the server calls an AI / outside service here (" + str(step["outbound"])[:160] + ") and the local "
                "copy has no outbound network" + (f"; sending {skip} skips that call" if skip else ""))
    m = _ERR.search(str(doc_text or ""))
    if m:
        return (f"the server's answer says an AI / outside service call failed (\"{m.group(0)}\") and the local copy "
                f"has no outbound network")
    return external_reason(step, st, doc_text) or upstream_reason(st, doc_text)


# ── sq-extcheck (2026-11-22): a route that hands the call to a REGISTERED external service ───────────────────────────
# Example: Student Portal → Super Agent /orbit/* → Orbit (outside the workspace, its own deployed URL). The local copy
# never has Orbit, so a 5xx / no answer there is "not checkable on the local copy", never a product failure. The names
# come from the workspace's external-services registry (v2/external_services), set per run by journey/run.execute.
_EXTERNALS: contextvars.ContextVar = contextvars.ContextVar("journey_external_services", default=())


def external_enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="outbound.py:external_enabled", error=sys.exc_info()[0].__name__)
        return True


def use_externals(tenant_id: str) -> tuple:
    """The tenant's registered external-service names for this run's walk (() = none / off). Never raises."""
    names: tuple = ()
    try:
        if tenant_id and external_enabled():
            from v2.external_services import enabled as _xon  # noqa: PLC0415
            if _xon(tenant_id):
                from v2.external_services import registry as _xr  # noqa: PLC0415
                names = tuple(n for r in _xr.live(_xr.load(tenant_id)) for n in _xr.names_of(r))
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="outbound.py:use_externals", error=type(e).__name__)
    _EXTERNALS.set(names)
    return names


def _xkey(s: str) -> str:
    return re.sub(r"[^a-z0-9\u0600-\u06ff]", "", str(s or "").lower())


def external_reason(step: dict, status: Any, doc_text: str, names: Optional[tuple] = None) -> str:
    """PURE (+ the run's names). A 5xx / no answer from a route whose path names a registered external service
    (/orbit/units/1) or whose answer names it ("Orbit request failed") -> why it is not checkable ('' = a real result)."""
    try:
        st = int(status or 0)
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="outbound.py:external_reason", error=type(e).__name__)
        st = 0
    if st and st < 500:
        return ""
    names = tuple(names if names is not None else _EXTERNALS.get())
    if not names:
        return ""
    segs = {_xkey(s) for s in re.split(r"[/?&=._-]", str(step.get("path") or "").lower()) if s}
    low = str(doc_text or "").lower()
    for n in names:
        k = _xkey(n)
        if len(k) < 3:
            continue
        ar = bool(re.search(r"[\u0600-\u06ff]", n))
        said = (n in str(doc_text or "")) if ar else bool(re.search(r"(?<![a-z0-9])" + re.escape(n.lower())
                                                                   + r"(?![a-z0-9])", low))
        if k in segs or said:
            return (f"this route hands the call to the external service «{n}» (outside this workspace, registered as "
                    f"an external service) — the local copy does not have it")
    return ""


# sq-draft r8 (spec_22aec792): POST /api/advisor/messages → HTTP 502 {"code": "AGENT_UNAVAILABLE"} — the back is up
# and answered; the AI agent it hands the message to is not part of the local copy (no outbound network)
_UPSTREAM = re.compile(r"\b[A-Z][A-Z0-9]*_(?:UNAVAILABLE|UNREACHABLE|TIMEOUT|TIMED_OUT|DOWN)\b")


def upstream_enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="outbound.py:upstream_enabled", error=sys.exc_info()[0].__name__)
        return True


def upstream_reason(st: int, doc_text: str) -> str:
    """PURE (+flag). A 502 / 503 / 504 whose answer is the app's OWN error code naming a service it calls as
    unavailable (AGENT_UNAVAILABLE, PAYMENTS_TIMEOUT) — the back ran and answered; the
    service behind it is not on the local copy. A bare proxy page ("502 Bad Gateway", "Service Unavailable") is the
    back itself not answering and stays a failure. ('' = a real result.)"""
    if st not in (502, 503, 504) or not upstream_enabled():
        return ""
    m = _UPSTREAM.search(str(doc_text or ""))
    if not m:
        return ""
    return (f"the server answered that a service it calls is unavailable (\"{m.group(0)}\", HTTP {st}) — that "
            "service (e.g. an AI agent) is not part of the local copy, which has no outbound network")


def verdict_enabled() -> bool:
    try:
        return True
    except Exception:  # noqa: BLE001 — flag store absent (CodeBuild) -> default on
        log.debug("journey.ignored", at="outbound.py:verdict_enabled", error=sys.exc_info()[0].__name__)
        return True


def refusal_reason(step: dict, st: int) -> str:
    """PURE (+flag). sq-draft r6 (mainapp#7 BR-8): the step expects a REFUSAL (every expected status >= 400) from a
    route whose code hands the decision to an outside service (a payment provider: \"is this payment paid?\") and the
    local copy answered 2xx — that refusal can only come from the provider, which the local copy does not have. Not
    checkable here, never a product failure. ('' = a real result.)"""
    if not step.get("outbound") or not (200 <= int(st or 0) < 300) or not verdict_enabled():
        return ""
    exp = (step.get("expect") or {}).get("status")
    exp = exp if isinstance(exp, list) else ([exp] if exp is not None else [])
    try:
        codes = [int(x) for x in exp]
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="outbound.py:refusal_reason", error=type(e).__name__)
        return ""
    if not codes or any(c < 400 for c in codes):
        return ""
    return ("the refusal this step expects comes from an outside service (" + str(step["outbound"])[:160] + ", e.g. "
            "the payment provider) that the local copy does not have — the local copy cannot produce that verdict")


__all__ = ["enabled", "external_reason", "use_externals", "words", "is_outside", "chain", "skip_field", "handler_outbound", "via_routes",
           "annotate", "unreachable_reason", "refusal_reason", "upstream_reason"]
