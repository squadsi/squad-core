"""Response-envelope / request-body shape model (contract-engine P2).

One small vocabulary shared by every per-language shape extractor
(`shape_py`, `shape_cs_ts`) and the single checker (`checker`):

  ResponseShape  - what a PRODUCER returns or a CONSUMER expects:
                   kind "list" | "object"; for objects the top-level keys.
  RequestShape   - what a PRODUCER requires in the body (required + declared
                   field names, basic types) or what a CONSUMER sends.

None everywhere means UNKNOWN (the extractor could not resolve it) - never
evidence. A PROVEN envelope / request-body mismatch needs BOTH sides resolved
(audit 2026-10-21 section 3: {success,data:[...]} vs a bare list was invisible
because data / success were thrown away as noise in dto_guard._IGNORE).

Pure, never raises.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from observability.logging import get_logger

from .diff_walk import diff_lines, is_deleted_file

_log = get_logger("squadcode.contracts.shape_model")

# Keys that make an object an ENVELOPE around the real payload.
ENVELOPE_KEYS = frozenset({"data", "items", "results", "result", "payload", "records",
                           "rows", "content", "success", "ok"})
CTX = "@ctx/"
MAX_TEXT = 400_000
BASIC_TYPES = ("string", "number", "boolean", "array", "object")


@dataclass(frozen=True)
class ResponseShape:
    kind: str                                   # "list" | "object"
    keys: frozenset = frozenset()               # object keys
    open_keys: bool = False                     # built with a spread / unknown keys
    where: str = ""                             # "path:line" evidence

    def label(self) -> str:
        if self.kind == "list":
            return "a bare list"
        ks = ",".join(sorted(self.keys)[:6]) + (",..." if self.open_keys else "")
        return "{" + ks + "}" if ks else "an object"


@dataclass
class RequestShape:
    required: set = field(default_factory=set)     # producer: must be sent
    declared: set | None = None                    # producer: all known fields (None=unknown)
    types: dict = field(default_factory=dict)      # name -> basic type
    keys: set = field(default_factory=set)         # consumer: fields sent
    case_insensitive: bool = False                 # ASP.NET Core binds case-insensitively
    where: str = ""


def norm(name: str, ci: bool = True) -> str:
    n = str(name or "")
    return n.lower() if ci else n


def norm_set(names, ci: bool = True) -> set:
    return {norm(n, ci) for n in (names or ())}


def camel(name: str) -> str:
    """ASP.NET Core's default JSON naming (PascalCase -> camelCase)."""
    n = str(name or "")
    return n[:1].lower() + n[1:] if n else n


# -- file text assembly --------------------------------------------------------

def _from_diff(text: str) -> str | None:
    """Rebuild the post-change file from a unified diff, keeping REAL line
    numbers (lines outside the hunks are blank)."""
    try:
        if is_deleted_file(text or ""):
            return None
        rows = diff_lines(text or "")
        by_no = {no: t for k, t, no in rows if k in "+ " and no}
        if not by_no:
            return None
        return "\n".join(by_no.get(i, "") for i in range(1, max(by_no) + 1))
    except Exception as e:  # noqa: BLE001
        _log.warning("shape_from_diff_failed", error=str(e)[:160])
        return None


def file_texts(diff_files: dict | None, full_files: dict | None = None) -> dict:
    """{path: current text}. A full workspace file (incl. @ctx/ unchanged
    modules) wins over the diff reconstruction; ctx files keep their prefix."""
    out: dict = {}
    for p, d in (diff_files or {}).items():
        t = _from_diff(d) if isinstance(d, str) and len(d) <= MAX_TEXT else None
        if t is not None:
            out[str(p)] = t
    for p, body in (full_files or {}).items():
        if isinstance(body, str) and body and len(body) <= MAX_TEXT:   # generated/minified: skip
            out[str(p)] = body
    return out


def real(path: str) -> str:
    p = str(path or "")
    return p[len(CTX):] if p.startswith(CTX) else p


# -- contract side ---------------------------------------------------------------

def contract_response(shape) -> ResponseShape | None:
    """The contract's declared response kind (response_body JsonShape)."""
    sh = shape if isinstance(shape, dict) else {}
    t = str(sh.get("type") or "").strip().lower()
    if t == "array":
        return ResponseShape("list", where="contract")
    if t == "object":
        props = sh.get("properties") if isinstance(sh.get("properties"), dict) else {}
        keys = set(props) | {str(r) for r in (sh.get("required") or [])}
        if keys:
            return ResponseShape("object", frozenset(keys), where="contract")
    return None


def contract_request(shape) -> RequestShape | None:
    sh = shape if isinstance(shape, dict) else {}
    if str(sh.get("type") or "").strip().lower() != "object":
        return None
    props = sh.get("properties") if isinstance(sh.get("properties"), dict) else {}
    req = {str(r) for r in (sh.get("required") or [])}
    if not (props or req):
        return None
    types = {k: str((v or {}).get("type") or "") for k, v in props.items() if isinstance(v, dict)}
    return RequestShape(required=req, declared=set(props) | req, types=types, where="contract")


# -- comparisons (pure) ----------------------------------------------------------

def envelope_mismatch(prod: ResponseShape | None, cons: ResponseShape | None) -> str:
    """Non-empty explanation when producer and consumer PROVABLY disagree on the
    envelope; "" when either side is unknown or they agree."""
    if prod is None or cons is None:
        return ""
    if prod.kind != cons.kind:
        return (f"server returns {prod.label()} ({prod.where}) but the client expects "
                f"{cons.label()} ({cons.where})")
    if prod.kind == "object" and not prod.open_keys:
        pk = norm_set(prod.keys)
        miss = sorted(k for k in cons.keys if k.lower() in ENVELOPE_KEYS and k.lower() not in pk)
        if miss:
            return (f"client reads {','.join(miss)} ({cons.where}) but the server returns "
                    f"{prod.label()} ({prod.where})")
    return ""


def shapes_agree(prod: ResponseShape | None, cons: ResponseShape | None) -> bool:
    return prod is not None and cons is not None and not envelope_mismatch(prod, cons)


def contract_envelope_stale(contract: ResponseShape | None, prod: ResponseShape | None,
                            cons: ResponseShape | None) -> str:
    """Both code sides agree with EACH OTHER on the envelope and the contract
    declares a different kind -> the contract is the stale party."""
    if contract is None or not shapes_agree(prod, cons) or contract.kind == prod.kind:
        return ""
    return (f"server ({prod.where}) and client ({cons.where}) both use {prod.label()}; "
            f"the contract says {contract.label()}")


def _type_clash(want: str, got: str) -> bool:
    w, g = (want or "").lower(), (got or "").lower()
    if not w or not g or w not in BASIC_TYPES or g not in BASIC_TYPES or w == g:
        return False
    return not (w == "number" and g == "string")     # lax numeric strings bind


def request_mismatch(prod: RequestShape | None, cons: RequestShape | None) -> str:
    """Producer-required fields the consumer's (fully resolved) payload omits, or
    a basic-type clash on a field both name. "" when unknown/agreeing."""
    if prod is None or cons is None:
        return ""
    ci = prod.case_insensitive
    sent = norm_set(cons.keys, ci)
    missing = sorted(f for f in prod.required if norm(f, ci) not in sent)
    if missing:
        return (f"server requires {','.join(missing)} ({prod.where}) but the client sends "
                f"{{{','.join(sorted(cons.keys))}}} ({cons.where})")
    for k, t in sorted(cons.types.items()):
        want = next((v for pk, v in prod.types.items() if norm(pk, ci) == norm(k, ci)), "")
        if _type_clash(want, t):
            return (f"field {k}: server expects {want} ({prod.where}) but the client sends "
                    f"{t} ({cons.where})")
    return ""


def request_contract_stale(contract: RequestShape | None, prod: RequestShape | None,
                           cons: RequestShape | None) -> str:
    """Code sides agree (the consumer sends every producer-required field) while
    a contract-required field exists on NEITHER side -> the contract is stale."""
    if contract is None or prod is None or cons is None or prod.declared is None:
        return ""
    if request_mismatch(prod, cons) or not cons.keys:
        return ""
    ci = prod.case_insensitive
    code = norm_set(prod.declared, ci) | norm_set(cons.keys, ci)
    gone = sorted(f for f in contract.required if norm(f, ci) not in code)
    if not gone:
        return ""
    return (f"server ({prod.where}) and client ({cons.where}) agree on "
            f"{{{','.join(sorted(cons.keys))}}}; the contract requires {','.join(gone)}")


__all__ = ["BASIC_TYPES", "CTX", "ENVELOPE_KEYS", "RequestShape", "ResponseShape", "camel",
           "contract_envelope_stale", "contract_request", "contract_response",
           "envelope_mismatch", "file_texts", "norm", "norm_set", "real",
           "request_contract_stale", "request_mismatch", "shapes_agree"]
