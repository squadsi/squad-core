"""2026-07-22 — STEP C treaty verifier must resolve the adapter from diff files.

The GUARANTEE (STEP C enforce-repair) verifies both sides of a cross-repo
endpoint via `verify_endpoints_against_treaty`, which extracted facts through
`adapter_for_project`. Real project rows have empty settings.languages →
adapter None → ZERO facts → no drift detected → never repaired. So the drift
shipped even though the finalize gate detected it. This fix adds the
diff-file-extension fallback to the treaty verifier's fact extractors.
"""
import importlib

cr = importlib.import_module("v2.contracts.contract_registry")

_EMPTY_SETTINGS_PROJECT = {"id": "proj_api", "settings": {}}  # the real prod shape

_CS_PRODUCER_DIFF = {
    "MAS.API/Controllers/AuthenticationController.cs": (
        '+    [Route("account")]\n'
        '+    public class AuthenticationController : ControllerBase {\n'
        '+        [HttpPost("authenticateao")]\n'
        '+        public async Task<IActionResult> X() { }\n'
    )
}
_TS_CONSUMER_DIFF = {
    "src/app/auth/authentication.service.ts": (
        '+  requestOtp(p){ return this.http.post(`${this.base}/account/request-otp`, p); }\n'
    )
}


def test_producer_facts_extracted_from_empty_settings_project():
    facts = cr._producer_facts_from_diff(_CS_PRODUCER_DIFF, _EMPTY_SETTINGS_PROJECT)
    urls = {(f.method.upper(), f.url) for f in facts}
    assert any("authenticateao" in u for (_, u) in urls), urls


def test_consumer_facts_extracted_from_empty_settings_project():
    facts = cr._cons_facts_from_diff(_TS_CONSUMER_DIFF, _EMPTY_SETTINGS_PROJECT)
    urls = {f.url for f in facts}
    assert any("request-otp" in u for u in urls), urls


def test_no_project_path_still_works():
    # The project-less path (try-every-adapter) is unchanged.
    facts = cr._producer_facts_from_diff(_CS_PRODUCER_DIFF, None)
    assert facts  # still finds the C# route


def test_unknown_extension_yields_no_facts_not_crash():
    assert cr._producer_facts_from_diff({"notes.md": "+ hello"}, _EMPTY_SETTINGS_PROJECT) == []
    assert cr._cons_facts_from_diff({"notes.md": "+ hi"}, _EMPTY_SETTINGS_PROJECT) == []
