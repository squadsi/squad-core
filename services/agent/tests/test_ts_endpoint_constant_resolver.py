"""P1.3 of the contract-100% program (2026-07-22): resolve endpoint CONSTANTS.

Angular services centralize routes in a constants object and call
`this.http.post(`${this.base}${AUTH_ENDPOINTS.REQUEST_OTP}`)`. The extractor
used to capture the raw template → the verifier marked it UNVERIFIABLE, could
neither confirm a match nor detect a mismatch, false-blocked correct code, and
burned the repair budget. Now the call resolves to a concrete path (from the
constants file in the SAME diff), so the treaty check is real.
"""
from v2.contracts.typescript import (
    _build_endpoint_const_map,
    _resolve_url_constants,
    extract_consumer_facts,
)

# The exact OTP shape from the incident.
_OTP_DIFF = {
    "src/app/auth/auth.endpoints.ts": (
        "+export const AUTH_ENDPOINTS = {\n"
        "+  REQUEST_OTP:   '/account/authenticate-otp',\n"
        "+  VERIFY_OTP:    '/account/verify-otp',\n"
        "+};"
    ),
    "src/app/auth/auth.service.ts": (
        "+  requestOtp(p) {\n"
        "+    return this.http.post(`${this.base}${AUTH_ENDPOINTS.REQUEST_OTP}`, p);\n"
        "+  }\n"
        "+  verifyOtp(p) {\n"
        "+    return this.http.post(`${this.base}${AUTH_ENDPOINTS.VERIFY_OTP}`, p);\n"
        "+  }"
    ),
}


def test_const_map_built_from_diff():
    cmap = _build_endpoint_const_map(_OTP_DIFF)
    assert cmap["REQUEST_OTP"] == "/account/authenticate-otp"
    assert cmap["VERIFY_OTP"] == "/account/verify-otp"


def test_otp_calls_resolve_to_concrete_paths():
    facts = extract_consumer_facts(_OTP_DIFF)
    urls = sorted(f.url for f in facts)
    assert urls == ["/account/authenticate-otp", "/account/verify-otp"]
    # NONE stays an unresolved template
    assert all("${" not in f.url and "AUTH_ENDPOINTS" not in f.url for f in facts)


def test_base_head_collapses():
    cmap = {"REQUEST_OTP": "/account/authenticate-otp"}
    # ${this.base} / ${environment.api} are the API root → collapse to ''
    assert _resolve_url_constants(
        "/${this.base}${AUTH_ENDPOINTS.REQUEST_OTP}", cmap
    ) == "/account/authenticate-otp"
    assert _resolve_url_constants(
        "${environment.api}${AUTH_ENDPOINTS.REQUEST_OTP}", cmap
    ) == "/account/authenticate-otp"


def test_bare_concat_member_resolves():
    cmap = {"REQUEST_OTP": "/account/authenticate-otp"}
    assert _resolve_url_constants(
        "AUTH_ENDPOINTS.REQUEST_OTP", cmap) == "/account/authenticate-otp"


def test_unknown_member_left_untouched_not_crashing():
    cmap = {"REQUEST_OTP": "/x"}
    # unknown template members collapse to '' rather than crash; literal path kept
    out = _resolve_url_constants("/${this.base}/account/login", cmap)
    assert out == "/account/login"


def test_no_constants_is_noop():
    assert _resolve_url_constants("/account/login", {}) == "/account/login"
    assert _build_endpoint_const_map({}) == {}


def test_plain_literal_calls_unaffected():
    diff = {"a.ts": "+  this.http.get('/api/users');"}
    facts = extract_consumer_facts(diff)
    assert [f.url for f in facts] == ["/api/users"]


# ── Angular runtime param substitution: CONST.replace('{id}', String(id)) ──
# Prod newpanel (spec_7866, 2026-08-18): the `}` inside the '{id}' argument
# closed the `${…}` template group early and leaked the call tail as a garbage
# path `/', String(userId))}` → a FALSE endpoint mismatch on correct frontend
# code (3 no_registered_producer catches, residual 3, RED-held a real feature).
_REPLACE_DIFF = {
    "src/app/views/users/users.endpoints.ts": (
        "+export const DELETE_USER_ENDPOINT = '/v1/users/{id}';\n"
        "+export const SUSPEND_USER_ENDPOINT = '/v1/users/{id}/suspend';"
    ),
    "src/app/views/users/users-api.service.ts": (
        "+  deleteUser(userId: number) {\n"
        "+    return this.http.delete("
        "`${this.base}${DELETE_USER_ENDPOINT.replace('{id}', String(userId))}`);\n"
        "+  }\n"
        "+  suspend(userId: number) {\n"
        "+    return this.http.post<SuspendUserEndpointResponse>("
        "`${this.base}${SUSPEND_USER_ENDPOINT.replace('{id}', String(userId))}`, {});\n"
        "+  }"
    ),
}


def test_replace_param_substitution_resolves_to_const_path():
    """The `.replace('{id}', String(id))` idiom must resolve to the const's
    static `{id}` path — NOT a garbled `/', String(userId))}`."""
    facts = extract_consumer_facts(_REPLACE_DIFF)
    by_method = {f.method: f.url for f in facts}
    assert by_method.get("DELETE") == "/v1/users/{id}", by_method
    assert by_method.get("POST") == "/v1/users/{id}/suspend", by_method
    # no leaked call tail anywhere
    assert all(
        "replace" not in f.url and "String(" not in f.url and "', " not in f.url
        for f in facts
    ), [f.url for f in facts]


def _exported(name: str, path: str) -> dict:
    """A bare identifier resolves through an `export const` in another file of
    the diff (the export map), never through an object-literal MEMBER key
    (2026-09-06 extractor audit item q)."""
    return _build_endpoint_const_map({"src/app/x.endpoints.ts": f"+export const {name} = '{path}';"})


def test_replace_strip_unit():
    cmap = _exported("DELETE_USER_ENDPOINT", "/v1/users/{id}")
    assert cmap == {"export:DELETE_USER_ENDPOINT": "/v1/users/{id}", "DELETE_USER_ENDPOINT": "/v1/users/{id}"}
    out = _resolve_url_constants(
        "${this.base}${DELETE_USER_ENDPOINT.replace('{id}', String(userId))}",
        cmap,
    )
    assert out == "/v1/users/{id}", out


def test_chained_replace_and_nested_call_stripped():
    cmap = _exported("EP", "/v1/orgs/{oid}/users/{id}")
    out = _resolve_url_constants(
        "${base}${EP.replace('{oid}', String(o)).replace('{id}', encodeURIComponent(u))}",
        cmap,
    )
    assert out == "/v1/orgs/{oid}/users/{id}", out


def test_depth2_nested_replace_arg_stripped():
    """`.replace('{id}', encodeURIComponent(String(id)))` — depth-2 nested
    parens, a bog-standard LLM-generated Angular shape. Must still strip clean
    (fable review 2026-08-18: the depth-1 regex left this garbled → the exact
    spec_7866 FP would recur)."""
    cmap = _exported("DELETE_USER_ENDPOINT", "/v1/users/{id}")
    out = _resolve_url_constants(
        "${this.base}${DELETE_USER_ENDPOINT.replace('{id}', "
        "encodeURIComponent(String(userId)))}",
        cmap,
    )
    assert out == "/v1/users/{id}", out


def test_dotted_member_with_replace_resolves():
    """The object-member form `${ENDPOINTS.DELETE_USER.replace(...)}` (const
    keyed by the LAST identifier) also strips the call and resolves."""
    cmap = {"DELETE_USER": "/v1/users/{id}"}
    out = _resolve_url_constants(
        "${this.base}${ENDPOINTS.DELETE_USER.replace('{id}', String(userId))}",
        cmap,
    )
    assert out == "/v1/users/{id}", out
