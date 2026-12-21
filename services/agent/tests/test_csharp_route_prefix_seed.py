"""P1.4 of the contract-100% program (2026-07-22): recover the C# controller
class-level [Route("prefix")] even when it sits OUTSIDE the changed hunk.

Common case: a method is added without re-touching the class line, so the
added-lines walk never sees `[Route("account")]` and `[HttpPost("authenticate-
otp")]` yielded a prefix-less `/authenticate-otp` instead of
`/account/authenticate-otp`. That drove false drift (band-aided only by
suffix-tolerant matching, which over-matches). Now we seed the prefix from the
full diff (context + added).
"""
from v2.contracts.csharp import _seed_class_prefix, extract_producer_facts

# The realistic shape: class [Route] is a CONTEXT line (space-prefixed),
# the two methods are ADDED (+).
_DIFF_CLASS_IN_CONTEXT = {
    "AuthController.cs": (
        "@@ -10,6 +10,11 @@ namespace Api.Controllers\n"
        "     [ApiController]\n"
        '     [Route("account")]\n'
        "     public class AccountController : ControllerBase\n"
        "     {\n"
        '+        [HttpPost("authenticate-otp")]\n'
        "+        public async Task<IActionResult> AuthenticateOtp() { }\n"
    ),
}


def test_seed_prefix_from_context_line():
    assert _seed_class_prefix(_DIFF_CLASS_IN_CONTEXT["AuthController.cs"]) == "account"


def test_producer_path_carries_prefix_when_class_outside_hunk():
    facts = extract_producer_facts(_DIFF_CLASS_IN_CONTEXT)
    assert [f.url for f in facts] == ["/account/authenticate-otp"]


def test_added_route_still_overrides_seed():
    # A NEW controller whose [Route] IS in the added lines must win.
    diff = {
        "NewController.cs": (
            '+    [Route("billing")]\n'
            "+    public class BillingController {\n"
            '+        [HttpGet("invoices")]\n'
            "+        public IActionResult Invoices() { }\n"
        ),
    }
    facts = extract_producer_facts(diff)
    assert [f.url for f in facts] == ["/billing/invoices"]


def test_no_class_route_still_extracts_method_path():
    diff = {"C.cs": '+        [HttpPost("ping")]\n+        public IActionResult Ping() {}\n'}
    facts = extract_producer_facts(diff)
    assert [f.url for f in facts] == ["/ping"]


def test_no_route_anywhere_is_empty_seed():
    assert _seed_class_prefix("+ nothing here\n+ still nothing") == ""
