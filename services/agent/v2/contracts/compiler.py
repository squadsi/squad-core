"""v2/contracts/compiler.py — compile a locked contract into type definitions
(Contract-Engine Tier 3).

Tiers 1-2 CATCH and REMEMBER response-DTO drift. Tier 3 PREVENTS it by
construction: when a contract pins a concrete response shape, compile it into
the producer's C# response DTO and the consumer's TypeScript response interface,
using the SAME field names. Injected into the executor's contract context, both
todos fill in behind identical types instead of each inventing their own — the
root kill for the spec_77d21d class (backend `skippedCourses` vs frontend
`skippedCourseIds`).

Design choices:
  * This emits GUIDANCE, not files. The executor still authors the code (right
    place, right namespace, repo's own serializer) — we only pin the field
    names + types so it can't diverge. We never write into a customer repo.
  * Pure + tolerant: unknown/`any` shapes degrade to a permissive type, never
    an error. A contract with no typed response compiles to nothing (the caller
    injects nothing) — so this is inert until a real schema exists.
  * Flat by design: top-level fields (the drift surface). Nested objects map to
    an open type rather than recursing — enough to pin the wire names, which is
    the whole point.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from v2.contracts.schema import Contract, JsonShape

_IGNORE = {"data", "result", "value", "items", "message", "status",
           "success", "error"}


# ── type mapping ───────────────────────────────────────────────────────────

def _ts_type(shape: Optional[JsonShape]) -> str:
    if shape is None:
        return "unknown"
    t = (shape.type or "any").lower()
    if t in ("string",):
        base = "string"
    elif t in ("number", "integer"):
        base = "number"
    elif t == "boolean":
        base = "boolean"
    elif t == "array":
        base = _ts_type(shape.items) + "[]"
    elif t == "object":
        base = "Record<string, unknown>"
    else:
        base = "unknown"
    return base + (" | null" if getattr(shape, "nullable", False) else "")


def _cs_type(shape: Optional[JsonShape]) -> str:
    if shape is None:
        return "object"
    t = (shape.type or "any").lower()
    if t == "string":
        base = "string"
    elif t == "integer":
        base = "int"
    elif t == "number":
        base = "double"
    elif t == "boolean":
        base = "bool"
    elif t == "array":
        base = f"List<{_cs_type(shape.items)}>"
    elif t == "object":
        base = "object"
    else:
        base = "object"
    if getattr(shape, "nullable", False) and base not in ("string", "object"):
        base += "?"
    return base


# ── name helpers ───────────────────────────────────────────────────────────

def _pascal(s: str) -> str:
    parts = re.split(r"[^0-9A-Za-z]+", str(s or ""))
    return "".join(p[:1].upper() + p[1:] for p in parts if p) or "Response"


def _response_object(contract: Contract) -> Optional[JsonShape]:
    """The object shape whose properties are the response fields — unwrapping a
    top-level array (list responses carry the fields on their items). None when
    there is no concrete object to compile."""
    body = contract.response_body
    if body is None:
        return None
    if (body.type or "").lower() == "array":
        body = body.items
    if body is None or (body.type or "").lower() != "object":
        return None
    if not body.properties:
        return None
    return body


def _fields(obj: JsonShape) -> list[tuple[str, JsonShape]]:
    """(name, shape) for every declared property, minus generic wrappers."""
    return [(n, s) for n, s in (obj.properties or {}).items()
            if n.lower() not in _IGNORE]


def _dto_name(contract: Contract) -> str:
    nm = contract.names.backend_response_dto if contract.names else ""
    return nm or (_pascal(contract.id) + "ResponseDto")


def _iface_name(contract: Contract) -> str:
    nm = contract.names.frontend_response_type if contract.names else ""
    return nm or (_pascal(contract.id) + "Response")


# ── compilers ──────────────────────────────────────────────────────────────

def compile_typescript_interface(contract: Contract) -> Optional[str]:
    """`export interface XResponse { field: type; … }` — field names are the
    exact wire names. None when the contract has no typed response."""
    obj = _response_object(contract)
    if obj is None:
        return None
    fields = _fields(obj)
    if not fields:
        return None
    required = set(obj.required or ())
    lines = [f"export interface {_iface_name(contract)} {{"]
    for name, shape in fields:
        opt = "" if name in required else "?"
        lines.append(f"  {name}{opt}: {_ts_type(shape)};")
    lines.append("}")
    return "\n".join(lines)


def compile_csharp_dto(contract: Contract) -> Optional[str]:
    """C# response DTO. Each property pins the exact wire name via
    `[JsonPropertyName(...)]` so serializer casing can't silently rename it.
    None when the contract has no typed response."""
    obj = _response_object(contract)
    if obj is None:
        return None
    fields = _fields(obj)
    if not fields:
        return None
    lines = [f"public sealed class {_dto_name(contract)}", "{"]
    for name, shape in fields:
        lines.append(f'    [JsonPropertyName("{name}")]')
        lines.append(f"    public {_cs_type(shape)} {_pascal(name)} {{ get; init; }}")
    lines.append("}")
    return "\n".join(lines)


def compile_contract_types(contract: Contract) -> dict[str, Any]:
    """{typescript, csharp, fields, iface_name, dto_name} — empty dict when the
    contract has no typed response (nothing to compile)."""
    obj = _response_object(contract)
    if obj is None:
        return {}
    ts = compile_typescript_interface(contract)
    cs = compile_csharp_dto(contract)
    if not ts and not cs:
        return {}
    return {
        "typescript": ts,
        "csharp": cs,
        "fields": [n for n, _ in _fields(obj)],
        "iface_name": _iface_name(contract),
        "dto_name": _dto_name(contract),
    }


def _request_object(contract: Contract) -> Optional[JsonShape]:
    """The object shape whose properties are the REQUEST-body fields (unwrapping
    a top-level array). None when there is no concrete request object."""
    body = contract.request_body
    if body is None:
        return None
    if (body.type or "").lower() == "array":
        body = body.items
    if body is None or (body.type or "").lower() != "object" or not body.properties:
        return None
    return body


def compile_request_types(contract: Contract) -> dict[str, Any]:
    """{typescript, csharp, fields} for the REQUEST body — the same pin-the-wire-
    names guarantee the response compiler gives, so producer + consumer agree on
    the request shape too. Empty dict when there is no typed request."""
    obj = _request_object(contract)
    if obj is None:
        return {}
    fields = _fields(obj)
    if not fields:
        return {}
    required = set(obj.required or ())
    base = _pascal(contract.id)
    ts = [f"export interface {base}Request {{"]
    for name, shape in fields:
        opt = "" if name in required else "?"
        ts.append(f"  {name}{opt}: {_ts_type(shape)};")
    ts.append("}")
    cs = [f"public sealed class {base}RequestDto", "{"]
    for name, shape in fields:
        cs.append(f'    [JsonPropertyName("{name}")]')
        cs.append(f"    public {_cs_type(shape)} {_pascal(name)} {{ get; init; }}")
    cs.append("}")
    return {"typescript": "\n".join(ts), "csharp": "\n".join(cs),
            "fields": [n for n, _ in fields]}


_HTTP_TYPES_C = {"http_api", "frontend_service", "webhook", "generated_client"}


def _route_const_name(contract: Contract) -> str:
    """A stable UPPER_SNAKE constant name both repos can mirror for the route,
    derived from the contract id (VERIFY_OTP-style)."""
    parts = re.split(r"[^0-9A-Za-z]+", str(contract.id or ""))
    return "_".join(p.upper() for p in parts if p) or "ENDPOINT"


def compile_endpoint_directive(contract: Contract) -> str:
    """PREVENT-BY-CONSTRUCTION for the ROUTE surface (P3.8, 2026-07-22).

    The response-type compiler above pins field NAMES so the two repos can't
    diverge on the body. But the OTP class diverges on the ROUTE itself — the
    backend built `authenticate-otp`, the frontend called `verify-otp`. This
    compiles the contract's ONE canonical (method, path) into an explicit,
    character-exact directive for BOTH sides: the producer registers exactly
    this route, every consumer calls exactly this route, and a shared constant
    name is offered so both repos can centralize it. Combined with route_lock
    (Layer A binds the emitted route to this literal as an internal re-do), the
    two repos are built from ONE source of truth for the endpoint.

    Empty when the contract carries no real HTTP endpoint (non-HTTP type or the
    endpoint-less `GET /` default)."""
    if (contract.type or "http_api") not in _HTTP_TYPES_C:
        return ""
    ep = contract.endpoint
    if ep is None:
        return ""
    method = (ep.method or "").upper()
    path = ep.path or ""
    if not method or not path or path == "/":
        return ""
    const = _route_const_name(contract)
    _last = path.rstrip("/").rsplit("/", 1)[-1] or path.lstrip("/")
    return (
        "ENDPOINT (compiled from the contract — the endpoint MUST be reachable "
        f"at EXACTLY this full path): {method} {path}\n"
        f"- PRODUCER: make the FULL route resolve to `{path}` using your "
        f"framework's IDIOMATIC routing — do NOT hard-code the whole path into "
        f"the method attribute. If the controller already carries a route "
        f'prefix (C# `[Route(\"...\")]`, NestJS `@Controller(\"...\")`, an '
        f"Express router mounted at a base, etc.), put ONLY the remaining "
        f'segment there: e.g. `[Http{method.title()}(\"{_last}\")]` under a '
        f'`[Route(\"account\")]` controller yields `{path}` — NEVER repeat the '
        f"prefix (that double-prefixes: /account/account/...). Match the "
        f"controller's existing casing/convention; do not rename, pluralize, "
        f"translate, or split the resource.\n"
        f"- CONSUMER: call EXACTLY the full path `{method} {path}`. Centralize "
        f"it as a shared constant `{const} = '{path}'` and call through the "
        f"constant — never a hand-typed string that could drift. Do NOT add any "
        f"OTHER endpoint that is not in this contract. If the client's base URL "
        f"already ends with a segment of this path (e.g. base `.../api` and "
        f"path `{path}`), do not repeat it — the resolved URL must be "
        f"host + `{path}` exactly once, never `/api/api/...`.\n"
        f"- The path is the contract's; if it looks wrong, revise the CONTRACT, "
        f"never silently emit a different route."
    )


def contract_type_directive(contract: Contract) -> str:
    """Prompt block pinning the compiled ROUTE + request/response types for BOTH
    sides, stamped with the contract fingerprint the planner must echo back.
    Empty string when there's nothing to compile — the caller injects nothing."""
    parts: list[str] = []
    route = compile_endpoint_directive(contract)
    if route:
        parts.append(route)
    if route:
        parts.append(f"CONTRACT FINGERPRINT (echo this EXACT value in your "
                     f"contract_bindings): {contract_fingerprint(contract)}")
    req = compile_request_types(contract)
    if req and req.get("fields"):
        parts.append("REQUEST TYPE (compiled — use these EXACT request field "
                     f"names): {', '.join(req['fields'])}.")
    compiled = compile_contract_types(contract)
    if compiled:
        names = ", ".join(compiled["fields"])
        parts.append(
            "RESPONSE TYPE (compiled from the contract — use these EXACT field "
            f"names, do NOT invent alternates): {names}.")
        if compiled.get("csharp"):
            parts.append("PRODUCER (C#) returns this shape:\n"
                         f"```csharp\n{compiled['csharp']}\n```")
        if compiled.get("typescript"):
            parts.append("CONSUMER (TypeScript) reads this shape:\n"
                         f"```typescript\n{compiled['typescript']}\n```")
    return "\n".join(parts)


# ── fingerprint + role + full contract-law block (Gate 3, 2026-08-15) ────────

def _required_typed(shape: Optional[JsonShape]) -> list[list[str]]:
    """[[name, ts_type], …] for a shape's REQUIRED fields, sorted — the stable
    interface surface a fingerprint hashes and the executor must honor."""
    if shape is None:
        return []
    props = shape.properties or {}
    return sorted([str(n), _ts_type(props.get(n))] for n in (shape.required or ()))


def contract_fingerprint(contract: Contract) -> str:
    """Stable 12-hex hash of the CANONICAL interface — method, path, and the
    required request + response field names/types. Same interface → same
    fingerprint across planner, executor and verifier, so all three can prove
    they compiled the SAME contract version (Gate 1/2/4 reuse this). Independent
    of the `version` int: a relock that changes the interface changes this hash;
    the version int travels alongside as the human-facing counter."""
    ep = contract.endpoint
    canon = {
        "method": (ep.method or "").upper(),
        "path": ep.path or "",
        "request_required": _required_typed(contract.request_body),
        "response_required": _required_typed(_response_object(contract)),
    }
    raw = json.dumps(canon, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def law_role_for_todo(c_raw: dict, project_id: str, todo_id: str = "",
                      order_idx=None) -> str:
    """'producer' | 'consumer' | '' — the role THIS todo (stable id or its
    0-based order) plays on the raw contract dict, restricted to `project_id`.
    Todo-scoped so the executor LAW names the contracts of this todo, not
    every contract of the project (2026-09-06 audit: project scope told todo
    1 to build todo 2's endpoints and forbade 'any other endpoint' N times)."""
    if not isinstance(c_raw, dict):
        return ""
    for role, parties in (("producer", [c_raw.get("producer")]),
                          ("consumer", c_raw.get("consumers") or [])):
        for pty in parties:
            if not isinstance(pty, dict) or pty.get("project_id") != project_id:
                continue
            if todo_id and str(pty.get("todo_id") or "") == str(todo_id):
                return role
            if order_idx is not None and pty.get("todo_idx") == order_idx:
                return role
    return ""


def contract_addresses_todos(c_raw: dict, project_id: str) -> bool:
    """True when any party of `project_id` on the raw contract carries todo
    addressing (`todo_id` or `todo_idx`) — i.e. the contract is NOT a legacy
    project-scoped one."""
    if not isinstance(c_raw, dict):
        return False
    parties = [c_raw.get("producer")] + list(c_raw.get("consumers") or [])
    for pty in parties:
        if not isinstance(pty, dict) or pty.get("project_id") != project_id:
            continue
        if pty.get("todo_id") or pty.get("todo_idx") is not None:
            return True
    return False


def executor_law_role(c_raw: dict, contract: Contract, project_id: str,
                      todo_id: str = "", order_idx=None) -> str:
    """The role the executor LAW compiles for THIS todo on one contract.

    Todo scope is AUTHORITATIVE whenever the todo identity is known (a stable
    `todo_id` or a resolved `order_idx`): a todo that is party to no contract
    gets NO law — never a sibling's contract as `ROLE (this todo): PRODUCER`.
    Project scope (`party_role`) survives ONLY for legacy contracts whose
    parties carry no todo addressing at all, and for callers with no todo
    identity (2026-09-06 refutation of the `any(law_role_for_todo …)` fallback,
    which re-opened the exact regression `law_role_for_todo` was written to
    close for every non-party todo and every order_idx lookup miss)."""
    todo_known = bool(todo_id) or order_idx is not None
    if todo_known and contract_addresses_todos(c_raw, project_id):
        return law_role_for_todo(c_raw, project_id, todo_id, order_idx)
    return party_role(contract, project_id) or ""


def party_role(contract: Contract, project_id: str) -> Optional[str]:
    """'producer' | 'consumer' | None — which side THIS repo plays on the
    contract. Producer wins if a repo is somehow both."""
    if contract.producer and contract.producer.project_id == project_id:
        return "producer"
    if any(c.project_id == project_id for c in (contract.consumers or ())):
        return "consumer"
    return None


def _request_fields_line(contract: Contract) -> str:
    rb = contract.request_body
    if rb is None or not (rb.required or ()):
        return ""
    props = rb.properties or {}
    fields = ", ".join(f"{n}: {_ts_type(props.get(n))}" for n in rb.required)
    return ("REQUEST — required fields (EXACT names, no alternates, no "
            f"extra required fields): {fields}.")


def contract_law_block(contract: Contract, role: str) -> str:
    """The FULL canonical compiled-contract object for the executor (Gate 3):
    id · version · fingerprint · this-todo's role · route · required request
    fields · response field names/types. The executor gets the contract itself,
    not a planner paraphrase of it. Empty when the contract pins no real HTTP
    endpoint (nothing to enforce)."""
    route = compile_endpoint_directive(contract)
    if not route:
        return ""
    parts = [
        f"CONTRACT {contract.id}  ·  version {contract.version}  ·  "
        f"fingerprint {contract_fingerprint(contract)}",
        f"ROLE (this todo): {role.upper()}",
        route,
    ]
    req = _request_fields_line(contract)
    if req:
        parts.append(req)
    req_t = compile_request_types(contract)
    if req_t and req_t.get("fields"):
        _side = "PRODUCER reads" if role == "producer" else "CONSUMER sends"
        _code = req_t.get("csharp") if role == "producer" else req_t.get("typescript")
        if _code:
            _lang = "csharp" if role == "producer" else "typescript"
            parts.append(f"REQUEST wire shape ({_side} this; emit in THIS repo's "
                         f"own language, exact field names):\n```{_lang}\n{_code}\n```")
    compiled = compile_contract_types(contract)
    if compiled:
        names = ", ".join(compiled["fields"])
        parts.append("RESPONSE — use these EXACT field names/types, invent no "
                     f"alternates: {names}.")
        if compiled.get("csharp"):
            parts.append("PRODUCER wire shape (illustrated as C#; emit it in "
                         "THIS repo's own language/serializer, keeping the exact "
                         f"field names):\n```csharp\n{compiled['csharp']}\n```")
        if compiled.get("typescript"):
            parts.append("CONSUMER wire shape (illustrated as TypeScript; read "
                         "it in THIS repo's own language, keeping the exact "
                         f"field names):\n```typescript\n{compiled['typescript']}\n```")
    parts.append(
        f"If this contract is GENUINELY impossible to implement (a real "
        f"architectural constraint blocks it), do NOT substitute a different "
        f"route or shape. Instead output exactly `CONTRACT_INVALID: "
        f"{contract.id} — <reason>` and make no other change — the contract "
        f"engine will relock it and re-plan the affected parties.")
    return "\n".join(parts)
