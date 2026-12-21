"""Contract + supporting dataclasses.

The contract is intentionally a SUBSET of JSON Schema — every field
the AST adapters need, nothing they can't verify. Anything missing
from this schema (oneOf, allOf, conditional shapes) was deliberately
left out because a TypeScript or C# AST extractor cannot reliably
prove conformance without runtime help.

Wire format: contracts ship inside a spec's JSON as plain dicts.
`Contract.from_dict` / `to_dict` handle conversion at the persistence
boundary; the rest of the codebase passes Contract dataclasses around
for type safety.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# ─────────────────────────────────────────────────────────────────────
# Allowed primitive shapes — every adapter must implement these.
# Languages that can't represent a type (e.g. JS has no native int)
# fall back to "number". Adapters know their language's quirks.
# ─────────────────────────────────────────────────────────────────────
_SCALAR_TYPES = frozenset({"string", "number", "integer", "boolean"})
_COMPOUND_TYPES = frozenset({"object", "array"})
_ANY_TYPE = "any"
_ALLOWED_TYPES = _SCALAR_TYPES | _COMPOUND_TYPES | {_ANY_TYPE}

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

# ── Contract v2 enums (2026-06-11 — 16-section contract spec) ──────────
# `type` declares WHAT integration surface the contract governs. The
# http-ish subset (those with an actual endpoint) is the only one the
# AST adapters can prove conformance on today; the rest validate
# structurally and carry descriptive guidance for the planner. See
# `_HTTP_TYPES` below — endpoint/boundary is required ONLY for those.
_CONTRACT_TYPES = frozenset({
    "http_api", "frontend_service", "shared_dto", "database_schema",
    "event", "queue_message", "webhook", "generated_client",
    "package_export", "config",
})
# Types that carry an HTTP endpoint (method+path) the adapters verify.
# A contract of any OTHER type is accepted without an endpoint.
_HTTP_TYPES = frozenset({
    "http_api", "frontend_service", "webhook", "generated_client",
})
# Lifecycle. `validate_contract` accepts any of these at spec-gen time
# (a freshly-proposed contract is legitimate). The `locked`-before-
# execution policy is a SEPARATE gate (verifier.verify_contracts_locked),
# not a schema rule — mixing them would reject valid in-progress specs.
_CONTRACT_STATUSES = frozenset({"proposed", "locked", "changed", "deprecated"})

# Path template: leading slash, segments separated by /, params in
# {name} where `name` is a valid identifier. Pre-2026-06-04 we
# allowed `*` and `:param` but those vary per framework — strict
# {name} avoids the cross-language ambiguity.
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._~\-]|\{[A-Za-z_][A-Za-z0-9_]*\})+(?:/(?:[A-Za-z0-9._~\-]|\{[A-Za-z_][A-Za-z0-9_]*\})+)*$|^/$")

# Known `format` hints. Adapters MAY use these (e.g. assert UUID v4 shape)
# but they're purely informational — the AST verifier does not enforce them
# (see JsonShape docstring). The set covers the standard OpenAPI/JSON-Schema
# formats so a legitimate value (e.g. `binary` on a file/sitemap download
# response) is never rejected. NOTE: an UNKNOWN format is NOT an error
# either — `_validate_json_shape` treats it as a no-op hint (a customer spec
# must never hard-fail over an informational annotation the verifier
# ignores). This set just documents the recognized ones.
_ALLOWED_FORMATS = frozenset({
    "",
    # identity / text
    "uuid", "email", "uri", "url", "hostname", "iri", "iri-reference",
    "uri-reference", "uri-template", "password", "regex", "json-pointer",
    # date / time
    "date-time", "date", "time", "duration",
    # network
    "ipv4", "ipv6",
    # binary / encoding (file downloads, blobs, sitemaps, images, PDFs)
    "binary", "byte", "base64",
    # numeric (OpenAPI)
    "int32", "int64", "float", "double", "decimal",
})


@dataclass(frozen=True)
class HttpEndpoint:
    method: str            # GET | POST | PUT | PATCH | DELETE | HEAD | OPTIONS
    path: str              # /v1/magic-templates  or  /v1/users/{id}

    @classmethod
    def from_dict(cls, d: dict) -> "HttpEndpoint":
        return cls(
            method=(d.get("method") or "").upper(),
            path=str(d.get("path") or ""),
        )

    def to_dict(self) -> dict:
        return {"method": self.method, "path": self.path}


@dataclass(frozen=True)
class JsonShape:
    """A subset of JSON Schema sufficient for AST verification.

    `type` is required. `required` / `properties` / `items` are
    populated for compound types. `enum` constrains scalar values
    when known. `format` is an optional hint.

    "any" disables shape checking — useful when the producer accepts
    arbitrary JSON (file uploads, opaque metadata blobs). Adapters
    skip the shape check entirely on "any".
    """
    type: str = _ANY_TYPE
    required: tuple[str, ...] = field(default_factory=tuple)
    properties: dict[str, "JsonShape"] = field(default_factory=dict)
    items: Optional["JsonShape"] = None
    enum: Optional[tuple[Any, ...]] = None
    format: str = ""
    description: str = ""
    # ── Contract v2 descriptive constraints (2026-06-11) ──────────────
    # These tighten the human/planner-facing shape and round-trip on the
    # wire. The AST adapters do NOT enforce them today (they prove
    # method+path+shallow-shape only) — they are descriptive, so an
    # omitted value is never an error. `nullable` round-trips the
    # JSON-Schema `["string", "null"]` union form: from_dict collapses
    # it to (type="string", nullable=True); to_dict re-emits the union.
    additional_properties: Optional[bool] = None
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    min_items: Optional[int] = None
    nullable: bool = False

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["JsonShape"]:
        if d is None:
            return None
        if not isinstance(d, dict):
            return None
        props_raw = d.get("properties") or {}
        props: dict[str, JsonShape] = {}
        if isinstance(props_raw, dict):
            for k, v in props_raw.items():
                shape = cls.from_dict(v)
                if shape is not None:
                    props[str(k)] = shape
        # Nullable can arrive two ways: an explicit `"nullable": true`, or
        # the JSON-Schema union `"type": ["string", "null"]`. Collapse the
        # union to the non-null member + nullable flag.
        raw_type = d.get("type")
        nullable = bool(d.get("nullable"))
        if isinstance(raw_type, list):
            members = [str(t) for t in raw_type]
            if "null" in members:
                nullable = True
            non_null = [t for t in members if t != "null"]
            type_str = non_null[0] if non_null else _ANY_TYPE
        else:
            type_str = str(raw_type or _ANY_TYPE)
        _ap = d.get("additionalProperties")
        _required = tuple(str(r) for r in (d.get("required") or ()))
        # ── 2026-06-18 auto-repair ──────────────────────────────────────
        # A `required` key absent from `properties` is malformed JSON Schema
        # ("every required key must be declared"). The model commonly hits
        # this on a real endpoint: it lists the endpoint's full required set
        # (e.g. email is genuinely required on POST Account/new-user) but
        # only fully DECLARES the field it's adding (nationalId), leaving the
        # others required-but-undeclared. Hard-rejecting the whole spec over
        # that declaration slip is the same too-strict failure class as the
        # binary/decomposition/coverage gates (customer asked for nationalId,
        # got "email is missing", sid 7a0d5d24). Auto-repair instead: stub
        # any required-but-undeclared key as {type:"any"} so the contract is
        # valid and the model's intent (the field IS required) is preserved.
        # Only applies to object shapes; genuinely-broken contracts (bad
        # method/path/structure) still fail their own checks.
        if type_str == "object" and _required:
            for _req in _required:
                if _req not in props:
                    props[_req] = cls(type=_ANY_TYPE)
        return cls(
            type=type_str,
            required=_required,
            properties=props,
            items=cls.from_dict(d.get("items")) if d.get("items") else None,
            enum=tuple(d["enum"]) if isinstance(d.get("enum"), list) else None,
            format=str(d.get("format") or ""),
            description=str(d.get("description") or ""),
            additional_properties=_ap if isinstance(_ap, bool) else None,
            min_length=int(d["minLength"]) if isinstance(d.get("minLength"), int) else None,
            max_length=int(d["maxLength"]) if isinstance(d.get("maxLength"), int) else None,
            min_items=int(d["minItems"]) if isinstance(d.get("minItems"), int) else None,
            nullable=nullable,
        )

    def to_dict(self) -> dict:
        # Re-emit the nullable union form so a shape that arrived as
        # ["string","null"] round-trips byte-identically.
        if self.nullable:
            out: dict = {"type": [self.type, "null"]}
        else:
            out = {"type": self.type}
        if self.required:
            out["required"] = list(self.required)
        if self.properties:
            out["properties"] = {k: v.to_dict() for k, v in self.properties.items()}
        if self.items is not None:
            out["items"] = self.items.to_dict()
        if self.enum is not None:
            out["enum"] = list(self.enum)
        if self.format:
            out["format"] = self.format
        if self.description:
            out["description"] = self.description
        if self.additional_properties is not None:
            out["additionalProperties"] = self.additional_properties
        if self.min_length is not None:
            out["minLength"] = self.min_length
        if self.max_length is not None:
            out["maxLength"] = self.max_length
        if self.min_items is not None:
            out["minItems"] = self.min_items
        return out


@dataclass(frozen=True)
class ContractParty:
    """Which (project, todo) plays this role on the contract.

    `todo_idx` uses -1 as the "field missing in source" sentinel so
    downstream validation can produce an actionable error message
    naming the actual cause (the LLM omitted the field) rather than
    a numeric-out-of-range complaint. See `validate_contract` —
    the negative-idx branch reports the missing-field case
    explicitly rather than the symptom.
    """
    project_id: str
    todo_idx: int
    # 2026-06-07 C7 — capture whether `from_dict` had to invent the
    # sentinel because the source dict was missing `todo_idx`. The
    # validator uses this to distinguish "LLM emitted -1 explicitly"
    # (rare, still wrong) from "LLM omitted the field entirely"
    # (common; tightens the actionable error message + lets the
    # spec_gen retry prompt say "EVERY producer/consumer needs a
    # todo_idx integer", which is what the LLM actually needs to hear).
    todo_idx_missing_in_source: bool = False
    # 2026-06-11 (hybrid-C stable id) — the STABLE join key. The model
    # authors with `todo_idx` (0-based position); the pipeline resolves
    # that to the persisted DB `todo_id` (todo_xxxx uuid) and stamps it
    # here so downstream joins (commit/finalize verifiers, milestone
    # matching) key on an id that survives reorder/insert/drop, NOT a
    # position. Empty string = not yet resolved (pre-persistence specs +
    # legacy contracts that only carried todo_idx); readers fall back to
    # todo_idx in that case.
    todo_id: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "ContractParty":
        raw = d.get("todo_idx")
        return cls(
            project_id=str(d.get("project_id") or ""),
            todo_idx=int(raw) if raw is not None else -1,
            todo_idx_missing_in_source=(raw is None),
            todo_id=str(d.get("todo_id") or ""),
        )

    def to_dict(self) -> dict:
        out: dict = {"project_id": self.project_id, "todo_idx": self.todo_idx}
        # Only emit todo_id once resolved so legacy/unresolved contracts
        # round-trip byte-identically (no spurious empty key).
        if self.todo_id:
            out["todo_id"] = self.todo_id
        return out


# ─────────────────────────────────────────────────────────────────────
# Contract v2 sub-structures (2026-06-11 — 16-section spec).
# All fields optional with safe defaults so a spec that omits any of
# them still constructs and validates — the founder's #1 rule is ZERO
# rejected LLM calls, so richer structure is opt-in, never forced.
# ─────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ContractAuth:
    required: bool = False
    roles: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractAuth"]:
        if not isinstance(d, dict):
            return None
        return cls(
            required=bool(d.get("required")),
            roles=tuple(str(r) for r in (d.get("roles") or ())),
        )

    def to_dict(self) -> dict:
        out: dict = {"required": self.required}
        if self.roles:
            out["roles"] = list(self.roles)
        return out


@dataclass(frozen=True)
class ContractBoundary:
    """The HTTP surface, when the contract carries one. `method`/`path`
    are the only load-bearing fields (adapters read them via the
    Contract's resolved `.endpoint`); the rest are descriptive."""
    method: str = "GET"
    path: str = "/"
    path_params: tuple[str, ...] = field(default_factory=tuple)
    query_params: tuple[str, ...] = field(default_factory=tuple)
    headers: tuple[str, ...] = field(default_factory=tuple)
    auth: Optional[ContractAuth] = None

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractBoundary"]:
        if not isinstance(d, dict):
            return None

        def _keys(v: Any) -> tuple[str, ...]:
            if isinstance(v, dict):
                return tuple(str(k) for k in v.keys())
            if isinstance(v, (list, tuple)):
                return tuple(str(x) for x in v)
            return ()

        return cls(
            method=(str(d.get("method") or "GET")).upper(),
            path=str(d.get("path") or "/"),
            path_params=_keys(d.get("path_params")),
            query_params=_keys(d.get("query_params")),
            headers=_keys(d.get("headers")),
            auth=ContractAuth.from_dict(d.get("auth")),
        )

    def to_dict(self) -> dict:
        out: dict = {"method": self.method, "path": self.path}
        if self.path_params:
            out["path_params"] = {k: {} for k in self.path_params}
        if self.query_params:
            out["query_params"] = {k: {} for k in self.query_params}
        if self.headers:
            out["headers"] = {k: {} for k in self.headers}
        if self.auth is not None:
            out["auth"] = self.auth.to_dict()
        return out


@dataclass(frozen=True)
class ContractNames:
    """Agreed names across producer/consumer todos so parallel agents
    don't invent divergent identifiers. All optional. Unknown keys are
    preserved in `extra` so the founder spec's open-ended name list
    never loses data on round-trip."""
    backend_controller: str = ""
    backend_action: str = ""
    backend_service: str = ""
    backend_method: str = ""
    backend_request_dto: str = ""
    backend_response_dto: str = ""
    frontend_service: str = ""
    frontend_method: str = ""
    frontend_request_type: str = ""
    frontend_response_type: str = ""
    route_constant: str = ""
    extra: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    _KNOWN = (
        "backend_controller", "backend_action", "backend_service",
        "backend_method", "backend_request_dto", "backend_response_dto",
        "frontend_service", "frontend_method", "frontend_request_type",
        "frontend_response_type", "route_constant",
    )

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractNames"]:
        if not isinstance(d, dict):
            return None
        known = {k: str(d.get(k) or "") for k in cls._KNOWN}
        extra = tuple(
            (str(k), str(v))
            for k, v in d.items()
            if k not in cls._KNOWN and isinstance(v, str)
        )
        return cls(**known, extra=extra)

    def to_dict(self) -> dict:
        out: dict = {k: getattr(self, k) for k in self._KNOWN if getattr(self, k)}
        for k, v in self.extra:
            out[k] = v
        return out


@dataclass(frozen=True)
class ContractResponse:
    status: int = 200
    body: Optional[JsonShape] = None

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractResponse"]:
        if not isinstance(d, dict):
            return None
        return cls(
            status=int(d.get("status") or 200),
            body=JsonShape.from_dict(d.get("body")),
        )

    def to_dict(self) -> dict:
        out: dict = {"status": self.status}
        if self.body is not None:
            out["body"] = self.body.to_dict()
        return out


@dataclass(frozen=True)
class ContractError:
    status: int = 400
    code: str = ""
    body: Optional[JsonShape] = None

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractError"]:
        if not isinstance(d, dict):
            return None
        return cls(
            status=int(d.get("status") or 400),
            code=str(d.get("code") or ""),
            body=JsonShape.from_dict(d.get("body")),
        )

    def to_dict(self) -> dict:
        out: dict = {"status": self.status}
        if self.code:
            out["code"] = self.code
        if self.body is not None:
            out["body"] = self.body.to_dict()
        return out


@dataclass(frozen=True)
class ContractSchema:
    """The nested `schema` block: request body + success response +
    declared error responses. When present, its shapes are the
    canonical source for `request_body` / `response_body` on the
    Contract (legacy top-level keys are the fallback)."""
    request_body: Optional[JsonShape] = None
    success: Optional[ContractResponse] = None
    errors: tuple[ContractError, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractSchema"]:
        if not isinstance(d, dict):
            return None
        errs = tuple(
            e for e in (
                ContractError.from_dict(x) for x in (d.get("errors") or ())
            ) if e is not None
        )
        return cls(
            request_body=JsonShape.from_dict(d.get("request_body")),
            success=ContractResponse.from_dict(d.get("success")),
            errors=errs,
        )

    def to_dict(self) -> dict:
        out: dict = {}
        if self.request_body is not None:
            out["request_body"] = self.request_body.to_dict()
        if self.success is not None:
            out["success"] = self.success.to_dict()
        if self.errors:
            out["errors"] = [e.to_dict() for e in self.errors]
        return out


@dataclass(frozen=True)
class ContractBehavior:
    idempotency: str = ""
    pagination: str = ""
    sorting: str = ""
    filtering: str = ""
    side_effects: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractBehavior"]:
        if not isinstance(d, dict):
            return None
        return cls(
            idempotency=str(d.get("idempotency") or ""),
            pagination=str(d.get("pagination") or ""),
            sorting=str(d.get("sorting") or ""),
            filtering=str(d.get("filtering") or ""),
            side_effects=tuple(str(s) for s in (d.get("side_effects") or ())),
        )

    def to_dict(self) -> dict:
        out: dict = {}
        for k in ("idempotency", "pagination", "sorting", "filtering"):
            v = getattr(self, k)
            if v:
                out[k] = v
        if self.side_effects:
            out["side_effects"] = list(self.side_effects)
        return out


@dataclass(frozen=True)
class ContractVerification:
    """Free-text obligations for producer / consumer / forbidden moves.
    These are PLANNER GUIDANCE + audit annotations — the AST adapters do
    NOT execute arbitrary natural-language claims. Validated only as
    lists of strings; never an error on content."""
    producer_must: tuple[str, ...] = field(default_factory=tuple)
    consumers_must: tuple[str, ...] = field(default_factory=tuple)
    forbidden: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["ContractVerification"]:
        if not isinstance(d, dict):
            return None
        return cls(
            producer_must=tuple(str(s) for s in (d.get("producer_must") or ())),
            consumers_must=tuple(str(s) for s in (d.get("consumers_must") or ())),
            forbidden=tuple(str(s) for s in (d.get("forbidden") or ())),
        )

    def to_dict(self) -> dict:
        out: dict = {}
        if self.producer_must:
            out["producer_must"] = list(self.producer_must)
        if self.consumers_must:
            out["consumers_must"] = list(self.consumers_must)
        if self.forbidden:
            out["forbidden"] = list(self.forbidden)
        return out


@dataclass(frozen=True)
class Contract:
    """A language-neutral interface between two todos.

    Transport currently fixed to "http"; the field exists so future
    grpc / graphql / queue contracts plug in without breaking the
    persistence shape.
    """
    id: str
    transport: str = "http"
    endpoint: HttpEndpoint = field(default_factory=lambda: HttpEndpoint(method="GET", path="/"))
    request_body: Optional[JsonShape] = None
    response_status: int = 200
    response_body: Optional[JsonShape] = None
    error_statuses: tuple[int, ...] = field(default_factory=tuple)
    producer: Optional[ContractParty] = None
    consumers: tuple[ContractParty, ...] = field(default_factory=tuple)
    notes: str = ""
    # ── Contract v2 (2026-06-11 — 16-section spec) ────────────────────
    # `type` defaults to http_api so every legacy contract (which had no
    # type) is treated exactly as before. `endpoint` stays a real field
    # (tests construct Contract(endpoint=...) and Contract(**__dict__));
    # from_dict resolves it from `boundary` when the richer shape arrives,
    # so the 7 AST adapters keep reading `.endpoint` unchanged.
    type: str = "http_api"
    version: int = 1
    status: str = "proposed"
    boundary: Optional[ContractBoundary] = None
    names: Optional[ContractNames] = None
    schema_: Optional[ContractSchema] = None   # wire key: "schema"
    behavior: Optional[ContractBehavior] = None
    verification: Optional[ContractVerification] = None

    @classmethod
    def from_dict(cls, d: dict) -> "Contract":
        # ── Backward-compatible endpoint resolution ──────────────────
        # New shape puts method/path under `boundary`; legacy shape has a
        # top-level `endpoint`. Resolve a single HttpEndpoint from
        # whichever arrived so adapters + validators are shape-agnostic.
        boundary = ContractBoundary.from_dict(d.get("boundary"))
        if boundary is not None:
            endpoint = HttpEndpoint(method=boundary.method, path=boundary.path)
        elif d.get("endpoint"):
            endpoint = HttpEndpoint.from_dict(d["endpoint"])
        else:
            endpoint = HttpEndpoint(method="GET", path="/")

        # Bodies: prefer the nested `schema` block, fall back to legacy
        # top-level request_body / response_body.
        schema_ = ContractSchema.from_dict(d.get("schema"))
        if schema_ is not None and schema_.request_body is not None:
            request_body = schema_.request_body
        else:
            request_body = JsonShape.from_dict(d.get("request_body"))
        if schema_ is not None and schema_.success is not None and schema_.success.body is not None:
            response_body = schema_.success.body
            response_status = schema_.success.status
        else:
            response_body = JsonShape.from_dict(d.get("response_body"))
            response_status = int(d.get("response_status") or 200)
        # error_statuses: union of legacy list + nested schema.errors[].status
        err_statuses = [int(s) for s in (d.get("error_statuses") or ())]
        if schema_ is not None:
            for e in schema_.errors:
                if e.status not in err_statuses:
                    err_statuses.append(e.status)

        return cls(
            id=str(d.get("id") or ""),
            transport=str(d.get("transport") or "http"),
            endpoint=endpoint,
            request_body=request_body,
            response_status=response_status,
            response_body=response_body,
            error_statuses=tuple(err_statuses),
            producer=ContractParty.from_dict(d["producer"]) if d.get("producer") else None,
            consumers=tuple(
                ContractParty.from_dict(c) for c in (d.get("consumers") or ())
            ),
            notes=str(d.get("notes") or ""),
            type=str(d.get("type") or "http_api"),
            version=int(d.get("version") or 1),
            status=str(d.get("status") or "proposed"),
            boundary=boundary,
            names=ContractNames.from_dict(d.get("names")),
            schema_=schema_,
            behavior=ContractBehavior.from_dict(d.get("behavior")),
            verification=ContractVerification.from_dict(d.get("verification")),
        )

    def to_dict(self) -> dict:
        out: dict = {
            "id": self.id,
            "type": self.type,
            "version": self.version,
            "status": self.status,
            "transport": self.transport,
            "endpoint": self.endpoint.to_dict(),
            "response_status": self.response_status,
            "producer": self.producer.to_dict() if self.producer else None,
            "consumers": [c.to_dict() for c in self.consumers],
        }
        if self.request_body is not None:
            out["request_body"] = self.request_body.to_dict()
        if self.response_body is not None:
            out["response_body"] = self.response_body.to_dict()
        if self.error_statuses:
            out["error_statuses"] = list(self.error_statuses)
        if self.notes:
            out["notes"] = self.notes
        # v2 structures — emitted only when present so legacy contracts
        # round-trip byte-identically (boundary etc. stay None on them).
        if self.boundary is not None:
            out["boundary"] = self.boundary.to_dict()
        if self.names is not None:
            out["names"] = self.names.to_dict()
        if self.schema_ is not None:
            out["schema"] = self.schema_.to_dict()
        if self.behavior is not None:
            out["behavior"] = self.behavior.to_dict()
        if self.verification is not None:
            out["verification"] = self.verification.to_dict()
        return out


# ─────────────────────────────────────────────────────────────────────
# Validators — return a list of plain-string errors (empty = valid).
# Every error names the exact field and value so spec_gen's chain
# walk can show the model a precise correction directive.
# ─────────────────────────────────────────────────────────────────────

def _validate_json_shape(shape: JsonShape, path: str, errors: list[str]) -> None:
    if shape.type not in _ALLOWED_TYPES:
        errors.append(
            f"{path}: type={shape.type!r} is not allowed "
            f"(must be one of {sorted(_ALLOWED_TYPES)})"
        )
    if shape.type == "any":
        return
    if shape.required and shape.type != "object":
        errors.append(
            f"{path}: `required` set on type={shape.type!r}; "
            f"required is only valid on type=object"
        )
    if shape.type == "object":
        for req in shape.required:
            if req not in shape.properties:
                errors.append(
                    f"{path}: required field {req!r} is missing from "
                    f"properties — every required key must be declared"
                )
        for prop_name, prop_shape in shape.properties.items():
            _validate_json_shape(prop_shape, f"{path}.properties.{prop_name}", errors)
    if shape.type == "array":
        if shape.items is None:
            errors.append(
                f"{path}: array shape must declare `items` so the "
                f"element type is verifiable"
            )
        else:
            _validate_json_shape(shape.items, f"{path}.items", errors)
    if shape.enum is not None:
        if shape.type not in _SCALAR_TYPES:
            errors.append(
                f"{path}: enum constraint only valid on scalar types "
                f"(string/number/integer/boolean); got type={shape.type!r}"
            )
    # `format` is an INFORMATIONAL hint — the AST verifier never enforces it
    # (see JsonShape docstring). An unrecognized value must therefore NOT
    # hard-fail the whole spec: doing so blocked a real customer plan over
    # `format='binary'` on a file-download response body (2026-06-17), and
    # would block any other valid-but-rare OpenAPI format the same way.
    # _ALLOWED_FORMATS documents the known set; unknown values are accepted
    # as opaque hints, not errors. (No-op kept explicit for intent.)
    if shape.format and shape.format not in _ALLOWED_FORMATS:
        pass  # unknown format hint — informational, never a hard error


def relock_contract(contract: dict) -> dict:
    """P4 contract evolution — re-lock a contract that had to change.

    The lock gate (verifier.verify_contracts_locked) only lets the
    executor build against `status: "locked"` contracts. When a locked
    interface must change mid-flight (e.g. a revise), it moves to
    `changed` — but there was no legal path BACK to buildable, so a
    `changed` contract would be permanently rejected. This is the
    missing transition: bump `version` and return the contract to
    `locked` once the new shape is agreed, so producer + consumer
    rebuild against the SAME new version.

    Pure: returns a NEW dict, never mutates the input. Always yields a
    locked contract at version+1.
    """
    c = dict(contract) if isinstance(contract, dict) else {}
    try:
        c["version"] = int(c.get("version") or 1) + 1
    except (TypeError, ValueError):
        c["version"] = 2
    c["status"] = "locked"
    return c


def validate_contract(c: Contract) -> list[str]:
    """Deterministic schema check. Returns list of human-readable
    errors; empty list = valid.

    These errors are the only feedback the LLM gets when its
    submit_spec output is rejected — keep them PRECISE: name the
    exact field and value, no waffle.
    """
    errors: list[str] = []
    if not c.id:
        errors.append("contract.id is empty (every contract needs a unique id)")
    if not c.id.replace("_", "").replace("-", "").isalnum():
        errors.append(
            f"contract.id={c.id!r}: must be alphanumeric + underscore/hyphen only"
        )
    if c.transport not in ("http",):
        errors.append(
            f"contract.transport={c.transport!r}: only 'http' is supported "
            f"in phase 0; grpc/graphql/queue come later"
        )

    # ── Contract v2 fields (2026-06-11) — all ADDITIVE ────────────────
    # type / version / status. Legacy contracts default to
    # ("http_api", 1, "proposed"), so these never fire on the old shape.
    if c.type not in _CONTRACT_TYPES:
        errors.append(
            f"contract.type={c.type!r}: must be one of {sorted(_CONTRACT_TYPES)}"
        )
    if c.version < 1:
        errors.append(
            f"contract.version={c.version}: must be >= 1 (versions start at 1)"
        )
    if c.status not in _CONTRACT_STATUSES:
        errors.append(
            f"contract.status={c.status!r}: must be one of "
            f"{sorted(_CONTRACT_STATUSES)} (the `locked`-before-execution "
            f"rule is a separate gate, not a schema error)"
        )

    # Endpoint — required ONLY for http-ish contract types. Non-http
    # types (shared_dto / database_schema / event / queue_message /
    # config / package_export) have no endpoint to verify; they validate
    # structurally and carry descriptive guidance only. The endpoint
    # check below is skipped for them so the LLM is never forced to
    # invent a method+path that doesn't exist.
    _needs_endpoint = c.type in _HTTP_TYPES
    if _needs_endpoint:
        if c.endpoint.method not in _METHODS:
            errors.append(
                f"contract.endpoint.method={c.endpoint.method!r}: must be one of "
                f"{sorted(_METHODS)}"
            )
        if not c.endpoint.path:
            errors.append("contract.endpoint.path is empty")
        elif not _PATH_RE.match(c.endpoint.path):
            errors.append(
                f"contract.endpoint.path={c.endpoint.path!r}: must start with `/` "
                f"and use `{{name}}` for path parameters (no `:name`, no `*`). "
                f"Example: /v1/users/{{id}}"
            )

    # Shapes
    if c.request_body is not None:
        _validate_json_shape(c.request_body, "contract.request_body", errors)
    if c.response_body is not None:
        _validate_json_shape(c.response_body, "contract.response_body", errors)

    # Status codes — 1xx-5xx valid range; ban 0 / 600+
    if not (100 <= c.response_status <= 599):
        errors.append(
            f"contract.response_status={c.response_status}: must be 100-599"
        )
    for st in c.error_statuses:
        if not (400 <= st <= 599):
            errors.append(
                f"contract.error_statuses contains {st}: error statuses "
                f"must be 4xx or 5xx"
            )
    if c.response_status in c.error_statuses:
        errors.append(
            f"contract.response_status={c.response_status} also appears in "
            f"error_statuses — pick one role for that code"
        )

    # Parties — 2026-06-07 C7 fix: when todo_idx is the -1 sentinel
    # produced by ContractParty.from_dict on a missing source field,
    # emit an actionable error naming the actual cause ("LLM omitted
    # the todo_idx field") rather than the numeric-range symptom.
    # Both shapes still reject — but the message tells the spec_gen
    # retry-prompt exactly what to fix, instead of looking like a
    # numeric bug in the validator itself.
    if c.producer is None:
        errors.append("contract.producer is missing (every contract needs a producer)")
    else:
        if not c.producer.project_id:
            errors.append("contract.producer.project_id is empty")
        if c.producer.todo_idx < 0:
            if c.producer.todo_idx_missing_in_source:
                errors.append(
                    "contract.producer is missing the `todo_idx` field — "
                    "every contract producer MUST name the 0-based index "
                    "of the todo that emits this endpoint"
                )
            else:
                errors.append(
                    f"contract.producer.todo_idx={c.producer.todo_idx}: must be >= 0"
                )
    if not c.consumers:
        errors.append(
            "contract.consumers is empty — a contract with no consumer is "
            "unenforceable; either delete it or add the consumer todo"
        )
    seen_parties: set[tuple[str, int]] = set()
    if c.producer is not None:
        seen_parties.add((c.producer.project_id, c.producer.todo_idx))
    for i, cons in enumerate(c.consumers):
        if not cons.project_id:
            errors.append(f"contract.consumers[{i}].project_id is empty")
        if cons.todo_idx < 0:
            if cons.todo_idx_missing_in_source:
                errors.append(
                    f"contract.consumers[{i}] is missing the `todo_idx` "
                    f"field — every consumer MUST name the 0-based index "
                    f"of the todo that calls this endpoint"
                )
            else:
                errors.append(
                    f"contract.consumers[{i}].todo_idx={cons.todo_idx}: must be >= 0"
                )
        key = (cons.project_id, cons.todo_idx)
        if c.producer is not None and key == (c.producer.project_id, c.producer.todo_idx):
            errors.append(
                f"contract.consumers[{i}] is the same (project, todo) as the "
                f"producer — a contract cannot self-consume"
            )
        if key in seen_parties:
            errors.append(
                f"contract.consumers[{i}] duplicates an earlier party "
                f"(project={cons.project_id!r}, todo_idx={cons.todo_idx})"
            )
        seen_parties.add(key)

    # Path-param sanity: every {name} in the path must appear in
    # either the request_body OR the description. (We can't always
    # know which — but a path param not mentioned anywhere is suspect.)
    path_params = set(_PATH_PARAM_RE.findall(c.endpoint.path))
    if path_params and c.request_body is not None and c.request_body.type == "object":
        body_props = set(c.request_body.properties.keys())
        # Allowed: path params declared in body (some frameworks merge),
        # or in the URL only (common for REST). We don't enforce — just
        # leave the info for adapters. No error here.
        _ = body_props  # noqa: F841

    return errors


def validate_contracts(contracts: list[Contract]) -> list[str]:
    """Validate a list of contracts AND check inter-contract invariants
    (no duplicate ids; the same (producer, consumer) pair doesn't
    appear in two contracts with the same endpoint)."""
    from v2.contracts.resolve import _cmp_key  # noqa: PLC0415 — resolve imports nothing from here

    errors: list[str] = []
    seen_ids: set[str] = set()
    seen_endpoints: dict[tuple[str, str], str] = {}  # (METHOD, folded path) → contract.id
    for i, c in enumerate(contracts):
        if c.id in seen_ids:
            errors.append(
                f"contracts[{i}].id={c.id!r} duplicates an earlier contract — "
                f"every contract id must be unique"
            )
        seen_ids.add(c.id)
        # Endpoint-uniqueness applies only to http-ish contracts — a
        # non-http type (shared_dto, event, …) has no real endpoint, so
        # its default "GET /" must not collide with another's. Keyed on
        # (METHOD, resolve._cmp_key(path)) since 2026-09-06 so `/v1/Users/{id}`
        # and `/v1/users/{userId}` are the SAME endpoint, as every gate folds
        # them. Spec-gen merges such duplicates at lock time (canon.py) before
        # this check runs; here it still guards direct callers.
        if c.type in _HTTP_TYPES:
            endpoint_key = (c.endpoint.method.upper(), _cmp_key(c.endpoint.path))
            if endpoint_key in seen_endpoints:
                errors.append(
                    f"contracts[{i}] ({c.id!r}) declares endpoint "
                    f"{c.endpoint.method} {c.endpoint.path} — already declared by "
                    f"contracts[*] (id={seen_endpoints[endpoint_key]!r}). "
                    f"Two contracts cannot share the same endpoint."
                )
            seen_endpoints[endpoint_key] = c.id
        errors.extend(validate_contract(c))
    return errors


# ─────────────────────────────────────────────────────────────────────
# Stable-id resolution (hybrid-C, 2026-06-11)
# ─────────────────────────────────────────────────────────────────────
def is_ungrounded(c_raw: Any) -> bool:
    """A contract spec-gen tagged `grounding: invented` — a hallucinated
    endpoint (fresh atlas routes exist, none match, the spec does not build
    it, no other spec produced it). It carries NO binding force anywhere:
    not in the planner/executor prompts, not in route_lock / completeness /
    feedforward / locks / plan gate, not as a DAG edge, not in the registry.
    Pre-2026-09-06 only the finalize audits honoured the tag, so every other
    layer forced both repos to build a ghost route."""
    return isinstance(c_raw, dict) and c_raw.get("grounding") == "invented"


def http_contracts(contracts: Any) -> list:
    """The HTTP-typed contracts (the ones that carry a verifiable endpoint).
    The spec-gen `multi_project_requires_contracts` gates and the finalize
    zero-contract route pass count ONLY these (2026-09-06 refutation: a
    verifier-skipped derived `shared_dto` satisfied the gate AND disabled the
    zero-contract pass → GREEN with zero checks)."""
    return [c for c in (contracts or [])
            if isinstance(c, dict) and str(c.get("type") or "http_api") in _HTTP_TYPES]


def binding_contracts(contracts: Any) -> list:
    """The contracts that actually bind (see `is_ungrounded`)."""
    return [c for c in (contracts or []) if isinstance(c, dict) and not is_ungrounded(c)]


def party_stable_key(party: Optional[ContractParty]) -> str:
    """The value a join should key on for a contract party.

    Prefers the resolved stable `todo_id`; falls back to the positional
    `idx:<n>` form when the id hasn't been stamped yet (pre-persistence
    specs, legacy contracts). Always returns a non-empty deterministic
    string so callers can build a dict/set without None handling.
    """
    if party is None:
        return ""
    if party.todo_id:
        return party.todo_id
    return f"idx:{party.todo_idx}"


def resolve_contract_todo_ids(
    contracts: list[dict],
    idx_to_todo_id: dict[int, str],
) -> list[dict]:
    """Stamp the stable DB `todo_id` onto every contract party, mapping
    from the authoring-time 0-based `todo_idx` via `idx_to_todo_id`.

    This is the SINGLE bridge between spec-authoring (the model emits
    `todo_idx` into the todos[] array it wrote) and execution (the
    commit/finalize verifiers join on the persisted `todo_id`). Run it
    once, right after todos are persisted and their ids are known, BEFORE
    the contracts are handed to any verifier.

    Pure: returns NEW contract dicts, never mutates the input. An idx
    with no mapping is left without a todo_id (party_stable_key then
    falls back to idx:<n> — still deterministic, just not reorder-safe
    for that one party; logged by the caller, not raised here).
    """
    out: list[dict] = []
    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            out.append(c_raw)
            continue
        c = dict(c_raw)

        def _stamp(party_raw: Any) -> Any:
            if not isinstance(party_raw, dict):
                return party_raw
            p = dict(party_raw)
            _idx = p.get("todo_idx")
            if isinstance(_idx, int) and _idx in idx_to_todo_id:
                p["todo_id"] = idx_to_todo_id[_idx]
            return p

        if isinstance(c.get("producer"), dict):
            c["producer"] = _stamp(c["producer"])
        if isinstance(c.get("consumers"), list):
            c["consumers"] = [_stamp(x) for x in c["consumers"]]
        out.append(c)
    return out


__all__ = [
    "binding_contracts",
    "is_ungrounded",
    "Contract",
    "ContractAuth",
    "ContractBehavior",
    "ContractBoundary",
    "ContractError",
    "ContractNames",
    "ContractParty",
    "ContractResponse",
    "ContractSchema",
    "ContractVerification",
    "HttpEndpoint",
    "JsonShape",
    "party_stable_key",
    "resolve_contract_todo_ids",
    "validate_contract",
    "validate_contracts",
]
