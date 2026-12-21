"""2026-07-23 token-waste fix: route_lock must be SUFFIX-TOLERANT like the
finalize verifier. A producer that (correctly) emits a relative method route
under a controller [Route] prefix has the prefix dropped at extraction; exact
matching flagged that correct code as a violation and burned expensive re-dos
(the founder's lost tokens). A genuinely different action is still a violation.
"""
from types import SimpleNamespace as F

from v2.contracts.route_lock import _routes_agree, check_party


def test_relative_route_under_controller_prefix_is_not_a_violation():
    # producer emitted [HttpPost("requestotplogin")] under [Route("account")] →
    # extractor yields /requestotplogin; contract is /account/requestotplogin.
    v = check_party("producer", ("POST", "/account/requestotplogin"),
                    [F(method="POST", url="/requestotplogin")])
    assert v is None  # NO re-do — the routes agree up to the dropped prefix


def test_genuinely_different_action_is_still_a_violation():
    v = check_party("producer", ("POST", "/account/requestotplogin"),
                    [F(method="POST", url="/verifyotplogin")])
    assert v is not None  # real drift → route_lock still forces convergence


def test_exact_full_path_match_is_fine():
    assert check_party("consumer", ("POST", "/account/authenticate-otp"),
                       [F(method="POST", url="/account/authenticate-otp")]) is None


def test_method_mismatch_is_a_violation():
    v = check_party("producer", ("POST", "/account/x"),
                    [F(method="GET", url="/account/x")])
    assert v is not None


def test_no_emitted_route_is_not_a_violation():
    assert check_party("producer", ("POST", "/account/x"), []) is None


def test_routes_agree_matrix():
    assert _routes_agree("POST", "/account/otp", "POST", "/otp")       # suffix
    assert _routes_agree("POST", "/account/otp", "POST", "/account/otp")  # exact
    assert not _routes_agree("POST", "/account/req", "POST", "/account/ver")  # diff
    assert not _routes_agree("GET", "/x", "POST", "/x")               # method
