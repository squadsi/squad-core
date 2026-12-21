"""deployment-topology substrate (S3.0). PURE extraction of deployment ORIGINS +
ROLE from the URLs the tenant sends + the connected repos' config — the
foundation that lets the diagnosis phase reason about the cross-origin/CORS/iframe
class (the SCORM bug). Pinned to the REAL Example/SCORM shapes."""
from v2.topology import (
    API,
    FRONTEND,
    build_topology,
    normalize_origin,
    origins_from_repo_configs,
    origins_from_tenant_urls,
)


def _roles(topo):
    return {o["url"]: o["role"] for o in topo["origins"]}


def test_normalize_and_junk_guard():
    assert normalize_origin("https://v1.example-academy.app/api/scorm/proxy/1") \
        == "https://v1.example-academy.app"
    assert normalize_origin("http://localhost:4200") == ""      # junk host
    assert normalize_origin("ftp://x") == "" and normalize_origin("garbage") == ""


def test_tenant_urls_are_the_frontend_signal():
    # the founder pastes these constantly — the reliable frontend source
    os = origins_from_tenant_urls([
        "https://study.example-academy.app/reports/bundle-offers",
        "<https://v1.example-academy.app/cuz-files>",   # api-looking → api
    ])
    by = {o.url: o.role for o in os}
    assert by["https://study.example-academy.app"] == FRONTEND
    assert by["https://v1.example-academy.app"] == API


def test_repo_configs_environment_and_cors():
    files = {
        # the REAL Studyportal environment.prod.ts shape
        "src/environments/environment.prod.ts":
            "export const environment = {\n  APIURL: 'https://v1.example-academy.app',\n"
            "  AUTHURL: 'https://a1.example-academy.app',\n"
            "  HOMEURL: 'https://www.example-academy.app',\n};",
        # a .NET CORS allow-list NAMES the frontend origins (free topology)
        "MAS.APII/Program.cs":
            'builder.Services.AddCors(o => o.AddPolicy("p", b => '
            'b.WithOrigins("https://study.example-academy.app", '
            '"https://app.example-academy.app")));',
    }
    os = origins_from_repo_configs(files)
    by = {o.url: o.role for o in os}
    assert by["https://v1.example-academy.app"] == API          # APIURL
    assert by["https://a1.example-academy.app"] == "auth"       # AUTHURL
    assert by["https://study.example-academy.app"] == FRONTEND  # WithOrigins
    assert by["https://app.example-academy.app"] == FRONTEND


def test_fixture_paths_ignored():
    os = origins_from_repo_configs({
        "src/app/tests/environment.mock.ts": "APIURL: 'https://leak.example.net'"})
    assert os == []


def test_build_topology_scorm_shape_is_diagnosable():
    # the exact inputs that let the human localize SCORM: SPA vs API origin
    topo = build_topology(
        tenant_urls=["https://study.example-academy.app/x"],
        domain_urls=["https://study.example-academy.app"],
        repo_files={"environment.prod.ts": "APIURL: 'https://v1.example-academy.app'"},
    )
    roles = _roles(topo)
    assert roles.get("https://study.example-academy.app") == FRONTEND
    assert roles.get("https://v1.example-academy.app") == API
    # → a lens can now see: frontend origin != api origin → cross-origin class
    assert topo["version"] == 1


def test_empty_inputs_are_safe():
    t = build_topology()
    assert t == {"version": 1, "origins": []}


def test_collect_config_files_walks_and_skips(tmp_path):
    from v2.topology import collect_config_files
    (tmp_path / "src/environments").mkdir(parents=True)
    (tmp_path / "src/environments/environment.prod.ts").write_text(
        "APIURL: 'https://v1.example-academy.app'")
    (tmp_path / "MAS.APII").mkdir()
    (tmp_path / "MAS.APII/Program.cs").write_text(
        'WithOrigins("https://study.example-academy.app")')
    (tmp_path / "node_modules").mkdir()                     # skipped dir
    (tmp_path / "node_modules/environment.prod.ts").write_text("APIURL: 'x'")
    (tmp_path / "README.md").write_text("not config")       # not a config file
    files = collect_config_files(str(tmp_path))
    keys = " ".join(files)
    assert "environment.prod.ts" in keys and "Program.cs" in keys
    assert "node_modules" not in keys and "README" not in keys


def test_collect_config_files_bad_root_is_safe():
    from v2.topology import collect_config_files
    assert collect_config_files("/no/such/dir") == {}
    assert collect_config_files("") == {}


def test_content_hosts_and_slack_labels_excluded():
    # measured 2026-08-02 on Example: these two false-positives must be gone
    assert normalize_origin("https://chatgpt.com/share/abc") == ""     # pasted ref
    assert normalize_origin("https://docs.google.com/document/d/x") == ""
    # Slack <url|label> — the label must NOT leak into the origin
    os = origins_from_tenant_urls(["http://v1.example-academy.app|v1.example-academy.app"])
    assert [o.url for o in os] == ["http://v1.example-academy.app"]
    # a real app URL beside a pasted chatgpt link → only the app URL survives
    os2 = origins_from_tenant_urls(
        ["https://panel.example-academy.app/x", "https://chatgpt.com/y"])
    assert {o.url for o in os2} == {"https://panel.example-academy.app"}
