"""Unit tests for security/secret_redactor.py — synthetic fixtures only.

Every fake secret is assembled at runtime (never a literal in the source) so
secret scanners don't flag this file and no real credential is ever used.
"""
import json
import random
import string

import pytest

from security import secret_redactor as sr

_rng = random.Random(1234)


def _rand(n, alphabet=string.ascii_letters + string.digits):
    return "".join(_rng.choice(alphabet) for _ in range(n))


AWS = "AKIA" + _rand(16, string.ascii_uppercase + string.digits)
GH = "gh" + "p_" + _rand(36)
SLACK = "xox" + "b-" + "123456789012-" + _rand(24)
STRIPE = "sk" + "_live_" + _rand(24)
OPENAI = "sk-" + "proj-" + _rand(48)
ANTHROPIC = "sk-" + "ant-api03-" + _rand(60)
GOOGLE = "AI" + "za" + _rand(35)
JWT = "ey" + "J" + _rand(20) + ".ey" + "J" + _rand(30) + "." + _rand(25)
AZ_KEY = _rand(86) + "=="
PEM = ("-----BEGIN " + "RSA PRIVATE KEY-----\n" + _rand(64) + "\n" + _rand(64)
       + "\n-----END " + "RSA PRIVATE KEY-----")
GENERIC = _rand(32)


def _no_leak(out, *secrets):
    for s in secrets:
        assert s not in out, "secret survived redaction"


@pytest.mark.parametrize("secret,kind", [
    (AWS, "aws_access_key"), (GH, "github_token"), (SLACK, "slack_token"),
    (STRIPE, "stripe_key"), (OPENAI, "openai_key"), (ANTHROPIC, "anthropic_key"),
    (GOOGLE, "google_api_key"), (JWT, "jwt"),
])
def test_vendor_rules_anywhere(secret, kind):
    text = f"some text {secret} more"
    out, counts = sr.redact_text_counts(text)
    _no_leak(out, secret)
    assert sr.mark(kind) in out
    assert counts[kind] == 1
    assert out.startswith("some text ") and out.endswith(" more")


def test_private_key_block():
    out, c = sr.redact_text_counts("x = '''\n" + PEM + "\n'''")
    _no_leak(out, PEM.splitlines()[1])
    assert c["private_key"] == 1


def test_truncated_private_key_block():
    out, c = sr.redact_text_counts(PEM[:90])
    assert c["private_key"] == 1 and PEM.splitlines()[1][:20] not in out


def test_key_name_heuristic_keeps_key_name():
    text = f'const apiKey = "{GENERIC}";\nmy_secret: "{GENERIC[:12]}x9"\n'
    out, c = sr.redact_text_counts(text)
    _no_leak(out, GENERIC, GENERIC[:12])
    assert "apiKey" in out and "my_secret" in out
    assert sr.mark("api_key") in out and sr.mark("secret") in out


def test_json_key_value_and_truncated_snippet():
    # the shape of the 2026-10-26 finding: config node signature truncated at 200 chars
    sig = 'appsettings.json.AiService = {"Endpoint": "https://x.example", "ApiKey": "' + GENERIC[:14]
    out, c = sr.redact_text_counts(sig)
    _no_leak(out, GENERIC[:14])
    assert '"ApiKey": "' + sr.mark("api_key") in out


def test_identifiers_and_placeholders_are_kept():
    keep = [
        'token = request.token',
        'TOKEN_KEY = "auth_token"',
        'password: ${DB_PASSWORD}',
        'api_key = os.environ["OPENAI_API_KEY"]',
        'label = "Enter your password"',
        'apiKey: "<your-api-key>"',
        'max_tokens = 4096',
        'TOKEN_URL = "https://oauth2.googleapis.com/token"',
        'secret: "changeme"',
    ]
    for line in keep:
        out, c = sr.redact_text_counts(line)
        assert out == line, line
        assert not c


def test_connection_strings():
    pw = "P@" + _rand(10)
    ado = f'"Server=db.local;Database=app;User Id=sa;Password={pw};TrustServerCertificate=True"'
    out, c = sr.redact_text_counts(ado)
    _no_leak(out, pw)
    assert "Server=db.local;Database=app" in out
    url = f"postgresql://app:{pw}@db.internal:5432/app"
    out2, c2 = sr.redact_text_counts(url)
    _no_leak(out2, pw)
    assert out2.startswith("postgresql://app:") and "@db.internal:5432/app" in out2
    az = f"DefaultEndpointsProtocol=https;AccountName=acct;AccountKey={AZ_KEY};EndpointSuffix=core.windows.net"
    out3, _ = sr.redact_text_counts(az)
    _no_leak(out3, AZ_KEY)
    assert "AccountName=acct" in out3


def test_lowercase_hex_and_simple_passwords_are_caught():
    hexkey = _rand(32, "0123456789abcdef")
    out = sr.redact_text(f'api_key = "{hexkey}"\npassword: "hunter' + '42"\nDB_PASSWORD=s3cr' + 'etpw\n')
    _no_leak(out, hexkey, "hunter42", "s3cretpw")


def test_bare_password_fragment():
    pw = "Zx9" + _rand(12)
    out = sr.redact_text(f"Password={pw};Server=db")
    _no_leak(out, pw)
    assert out.endswith(";Server=db")
    assert sr.redact_text("connect(user=u, password=self.password)") == "connect(user=u, password=self.password)"


def test_internal_key_fields_are_not_redacted():
    obj = {"atlas_key": "proj_ab12:src/Controllers/UserController.cs:42:Get",
           "subject_key": "Ab3" + _rand(20), "key": "endpoint:GET /api/v1/users/{id}",
           "cache_key": "Ab3" + _rand(20), "idempotency_key": "x9" + _rand(30),
           "parent_key": "src/Services/Billing2Service.cs", "dedupe_key": _rand(40, "0123456789abcdef"),
           "items": [{"key": "v1_" + _rand(40, "0123456789abcdef")}]}
    out, c = sr.redact_obj_counts(obj)
    assert out == obj and not c
    txt = 'cacheKey = "Ab3' + _rand(20) + '"\nconst sortKey = "Zz9' + _rand(20) + '";'
    assert sr.redact_text(txt) == txt


def test_vendor_key_names_still_redacted():
    lit = "Ab3" + _rand(29)
    for name in ("key", "subscriptionKey", "StripeKey", "licenseKey", "x_functions_key"):
        out = sr.redact_obj({name: lit})
        assert out[name] != lit, name
        assert lit not in sr.redact_text(f'{name} = "{lit}"'), name


def test_code_password_assignment_not_mangled():
    line = '    password = request.form["password"]'
    assert sr.redact_text(line) == line


def test_appsettings_masks_every_value_keeps_keys():
    cfg = json.dumps({"Logging": {"LogLevel": {"Default": "Information"}},
                      "ConnectionStrings": {"Default": "Server=x;Database=y;Password=" + GENERIC},
                      "AiService": {"ApiKey": GENERIC, "Model": "m1", "MaxTokens": 100},
                      "AllowedHosts": ["*"]}, indent=2)
    out, c = sr.redact_text_counts(cfg, path="src/Api/appsettings.Development.json")
    _no_leak(out, GENERIC, "Information", "Server=x")
    data = json.loads(out)   # still valid JSON
    assert set(data) == {"Logging", "ConnectionStrings", "AiService", "AllowedHosts"}
    assert data["AiService"]["MaxTokens"] == 100
    assert data["AiService"]["ApiKey"] == sr.mark("config_value")
    assert c["config_value"] >= 4


def test_env_and_dotconfig_and_keyfile():
    env = f"DB_HOST=localhost\nOPENAI_KEY={GENERIC}\n# comment\nEMPTY=\n"
    out, _ = sr.redact_text_counts(env, path=".env.production")
    _no_leak(out, GENERIC, "localhost")
    assert "OPENAI_KEY=" in out and "EMPTY=" in out and "# comment" in out
    xml = (f'<configuration><appSettings><add key="StripeKey" value="{GENERIC}" />'
           f'</appSettings><connectionStrings><add name="db" connectionString="Server=a;Password={GENERIC}"/>'
           '</connectionStrings></configuration>')
    out2, _ = sr.redact_text_counts(xml, path="Web.config")
    _no_leak(out2, GENERIC)
    assert 'key="StripeKey"' in out2 and 'name="db"' in out2
    out3, c3 = sr.redact_text_counts(PEM, path="deploy/server.key")
    assert out3 == sr.mark("private_key") and c3["private_key_file"] == 1


def test_env_example_is_not_fully_masked_but_still_scanned():
    txt = f"OPENAI_API_KEY=your-key-here\nREAL={AWS}\n"
    out, _ = sr.redact_text_counts(txt, path=".env.example")
    assert "your-key-here" in out
    _no_leak(out, AWS)


def test_config_path_detection():
    for p in ("appsettings.json", "a/b/appsettings.Production.json", ".env", ".env.local",
              "web.config", "App.config", "secrets.yaml", "config/secrets.json", "id_rsa",
              "certs/tls.pem", "x/local.settings.json", "prod.tfvars"):
        assert sr.is_config_path(p), p
    for p in ("src/app.py", "package.json", "README.md", ".env.example", "id_rsa.pub",
              "src/services/token_service.ts"):
        assert not sr.is_config_path(p), p


def test_idempotent():
    text = f'key="{GENERIC}" {AWS} {JWT} postgresql://u:{GENERIC}@h/db'
    once = sr.redact_text(text, path="appsettings.json")
    twice, c = sr.redact_text_counts(once, path="appsettings.json")
    assert once == twice and not c
    once2 = sr.redact_text(text)
    assert sr.redact_text_counts(once2)[1] == {}


def test_fragments_of_redacted_config_are_stable():
    cfg = json.dumps({"Logging": {"LogLevel": {"Default": "Information"}},
                      "ConnectionStrings": {"Default": "Server=db;Password=" + GENERIC[:12]},
                      "Jwt": {"Key": GENERIC, "Issuer": "me"}, "Api": {"Token": GENERIC[:30]}},
                     indent=2) * 3
    red = sr.redact_text(cfg, path="appsettings.json")
    _no_leak(red, GENERIC[:12])
    for start in range(0, len(red), 7):
        frag = red[start:start + 300]
        if sr.MARK_PREFIX in frag:
            assert not sr.redact_text_counts(frag, path="appsettings.json")[1]
    # a raw (never-redacted) config fragment is still fully masked
    raw = sr.redact_text(cfg[:300], path="appsettings.json")
    assert "Information" not in raw


def test_redact_obj_masks_secret_keys_and_nested_strings():
    obj = {"name": "AiService:ApiKey", "client_secret": GENERIC, "tokens_in": 5,
           "token_count": 3, "nested": [{"note": f"use {STRIPE}"}], "key": "AiService:ApiKey",
           "password_hint": "ask ops"}
    out, c = sr.redact_obj_counts(obj)
    _no_leak(json.dumps(out), GENERIC, STRIPE)
    assert out["name"] == "AiService:ApiKey" and out["key"] == "AiService:ApiKey"
    assert out["tokens_in"] == 5 and out["token_count"] == 3
    assert out["client_secret"] == sr.mark("client_secret")
    assert obj["client_secret"] == GENERIC  # input not mutated
    assert c["client_secret"] == 1 and c["stripe_key"] == 1


def test_redact_json_text_roundtrip():
    raw = json.dumps({"evidence": [f"ApiKey={GENERIC}"]})
    out, c = sr.redact_json_text(raw)
    assert GENERIC not in out and json.loads(out)["evidence"]
    same, c2 = sr.redact_json_text(json.dumps({"a": "plain"}))
    assert not c2


def test_non_strings_pass_through():
    assert sr.redact_text(None) is None
    assert sr.redact_text(5) == 5
    assert sr.redact_obj({"a": 1}) == {"a": 1}


def test_large_input_is_fast():
    import time
    blob = ("def f(x):\n    return x + 1\n" * 4000) + f'\napi_key = "{GENERIC}"\n'
    t0 = time.time()
    out = sr.redact_text(blob, path="src/big.py")
    assert time.time() - t0 < 2.0
    _no_leak(out, GENERIC)
