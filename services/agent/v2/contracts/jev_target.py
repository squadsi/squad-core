"""Target-service check for Jev's cited consumer line (contract-engine follow-up).

P4 Jev evidence was verified for path + verb only. In the 105-case control run
Jev confirmed 3 wrong_service cases: the cited line called the RIGHT path on
the WRONG host (superagent posting the v1API route to the B2B base URL). The
path cannot tell which service is called - the call's base can.

cited_target() resolves the base of the cited call (the static extractor's
base label when it sees the call; else a lexical read of the call line and the
local assignment above it) and binds it to ONE project with the P2
service-binding / config-bind logic (service_bind.bind: explicit
service_bindings, project base_urls, the setting's configured default URL, the
setting's name). The evidence is accepted ONLY when the call binds to the
contract's producer project. Unbound / ambiguous / unknown host / another
project -> rejected, Jev abstains. Pure, never raises.

(default on; off = the P4 path+verb check only).
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.jev_target")
_TRUTHY = {"1", "true", "on", "yes", "enabled"}
_PREFIXES = ("@ctx/", "@repo/")
_ABS = re.compile(r"""['"\x60](https?://[A-Za-z0-9.-]{1,120}(?::\d{1,5})?)""")
_ENV = re.compile(r"""(?:process\.env|import\.meta\.env)\.([A-Za-z_]\w*)"""
                  r"""|(?:getenv|environ\.get)\s*\(\s*['"]([A-Za-z_]\w*)['"]|environ\[\s*['"]([A-Za-z_]\w*)['"]""")
_HEAD = re.compile(r"""\$\{\s*([\w$.]+)\s*\}|\{\s*([\w.]+)\s*\}|([\w$.]+)\s*\+|([\w$.]+)\s*\.rstrip\(""")
_CALL_ARG = re.compile(r"""(?i)(?:\bfetch|\baxios(?:\.\w+)?|\.(?:get|post|put|patch|delete|head|request|send|fetch)"""
                       r"""\s*(?:<[^>]*>)?|\b\w+Async\s*(?:<[^>]*>)?)\s*\(\s*(?P<a>[^,)]{1,300})""")
_LOCAL = frozenset({"url", "uri", "path", "endpoint", "full_url", "fullUrl", "target", "address"})
_NOISE = frozenset({"this", "self", "cls", "str", "f", "await", "return", "http", "client", "httpx",
                    "requests", "session", "axios", "json", "data", "params", "id"})


def on() -> bool:
    """Jev evidence must call the producer service."""
    return True


def _clean(p: str) -> str:
    p = str(p or "")
    for pre in _PREFIXES:
        if p.startswith(pre):
            return p[len(pre):]
    return p


def _world(cited: str, texts: dict) -> dict:
    """The cited file under its real path (emits facts); every other file as
    @ctx/ context (constants / settings only, never emits)."""
    out: dict = {}
    for k, v in (texts or {}).items():
        if not isinstance(v, str):
            continue
        ck = _clean(k)
        if ck == cited:
            out[ck] = v
        else:
            out.setdefault("@ctx/" + ck, v)
    return out


def _static_labels(cited: str, line_no: int, world: dict, project: dict | None) -> list:
    """Base labels of the extractor's own facts at the cited call (+-2 lines)."""
    try:
        from .checker import _consumer_views  # noqa: PLC0415
        from .registry import consumer_facts_for_diff  # noqa: PLC0415
        files = {cited: world[cited], **{k: v for k, v in world.items() if k != cited}}
        facts = [f for f in consumer_facts_for_diff(files, project)
                 if _clean(getattr(f, "file_path", "")) == cited
                 and abs(int(getattr(f, "line_no", 0) or 0) - int(line_no)) <= 2]
        if not facts:
            return []
        return [lab for (_f, _e, _p, lab) in _consumer_views(facts, world) if lab]
    except Exception as e:  # noqa: BLE001
        _log.warning("jev_target_static_failed", error=str(e)[:160])
        return []


def _heads(expr: str) -> list:
    out: list = []
    for m in _ABS.finditer(expr):
        out.append(m.group(1))
    for m in _ENV.finditer(expr):
        out.append(next(g for g in m.groups() if g))
    if not out:
        for m in _HEAD.finditer(expr):
            h = next((g for g in m.groups() if g), "")
            if h:
                out.append(h)
    return out


def _as_label(h: str) -> str:
    h = h.strip()
    if "://" in h:
        return h
    if not re.fullmatch(r"[\w$.]+", h):
        return ""
    if "." in h:
        return h.rsplit(".", 1)[1]           # settings.b2b_api_base_url / environment.apiUrl
    return "" if h in _NOISE else h


def _lexical_labels(cited: str, line_no: int, world: dict) -> list:
    """Base candidates read from the call line: an absolute URL, an env var, the
    head of base + path / template / f-string - following a local URL variable
    (url = BASE + PATH) to its assignment within 8 lines above."""
    lines = (world.get(cited) or "").splitlines()
    if not (0 < line_no <= len(lines)):
        return []
    text = " ".join(lines[line_no - 1:line_no + 2])
    m = _CALL_ARG.search(text)
    arg = (m.group("a") if m else text).strip()
    heads = _heads(arg)
    if not heads and re.fullmatch(r"[A-Za-z_]\w*", arg):
        heads = [arg]
    labels: list = []
    for h in heads:
        h = h.strip()
        if re.fullmatch(r"[A-Za-z_]\w*", h) and (h in _LOCAL or h == arg):
            asg = re.compile(r"^\s*(?:(?:const|let|var|final|readonly)\s+)*" + re.escape(h)
                             + r"\s*(?::[^=]{1,80})?=\s*(?!=)(?P<v>.+)$")
            for i in range(line_no - 2, max(-1, line_no - 10), -1):
                am = asg.match(lines[i])
                if am:
                    labels += [_as_label(x) for x in _heads(am.group("v"))]
                    break
            else:
                labels.append(_as_label(h) if h not in _LOCAL else "")
            continue
        labels.append(_as_label(h))
    return list(dict.fromkeys(x for x in labels if x))


def cited_target(cited_path: str, line_no: int, texts: dict, *, consumer: dict | None,
                 producer: dict | None, catalog: list | None) -> tuple:
    """(ok, why) - the cited consumer call targets the producer project."""
    try:
        if not (isinstance(producer, dict) and producer.get("id")):
            return False, "producer project unknown"
        from .service_bind import bind  # noqa: PLC0415
        cited = _clean(cited_path)
        world = _world(cited, texts)
        if cited not in world:
            return False, "cited file text unavailable"
        cat = [p for p in (catalog or []) if isinstance(p, dict) and p.get("id")]
        for p in (producer, consumer):
            if isinstance(p, dict) and p.get("id") and not any(x.get("id") == p.get("id") for x in cat):
                cat.append(p)
        preferred = {p.get("id") for p in cat}
        labels = _static_labels(cited, int(line_no), world, consumer) \
            or _lexical_labels(cited, int(line_no), world)
        if not labels:
            return False, "target service unresolved (no base on the cited call)"
        hits = []
        for lab in labels[:4]:
            proj, how = bind(lab, cat, world, consumer, preferred)
            if proj is not None:
                hits.append((lab, proj, how))
        if not hits:
            return False, f"target service unresolved (base '{labels[0]}' binds to no project)"
        other = [h for h in hits if h[1].get("id") != producer.get("id")]
        if other:
            lab, proj, _how = other[0]
            return False, f"cited call targets {proj.get('name') or proj.get('id')} via '{lab}', not the producer"
        return True, f"base '{hits[0][0]}' binds to the producer ({hits[0][2]})"
    except Exception as e:  # noqa: BLE001
        _log.warning("jev_target_failed", error=str(e)[:160])
        return False, "target check error"


__all__ = ["cited_target", "on"]
