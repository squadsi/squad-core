"""2026-10-31 es84: multi-repo preflight S3 key collision + NuGet warning misattribution."""
import os
import re

from integrations import build_log_summary as bls
from integrations import build_source


def test_key_unique_per_workspace_same_label():
    a = build_source._key_for("spec_x", "build_initial", "/ws/spec_x/repo_v1")
    b = build_source._key_for("spec_x", "build_initial", "/ws/spec_x/repo_ai")
    assert a != b
    assert a.startswith("spec-spec_x/build_initial-") and a.endswith(".zip")
    # same workspace prefix discriminator, but each upload still unique
    c = build_source._key_for("spec_x", "build_initial", "/ws/spec_x/repo_v1")
    assert c != a
    assert a.split("-")[2] == c.split("-")[2]  # sha1(path)[:8] stable per repo
    assert re.match(r"^spec-spec_x/build_initial-[0-9a-f]{8}-[0-9a-f]{8}\.zip$", a)


def test_cleanup_prefix_still_covers_new_keys():
    k = build_source._key_for("spec_x", "build_iter1", "/w")
    assert k.startswith("spec-spec_x/")


def test_upload_uses_workspace_specific_key(monkeypatch, tmp_path):
    from integrations import codebuild
    calls = []

    class _S3:
        def upload_file(self, Filename, Bucket, Key, ExtraArgs):  # noqa: N803
            calls.append(Key)

    monkeypatch.setattr(codebuild, "_boto_available", lambda: True)
    monkeypatch.setattr(codebuild, "source_bucket", lambda: "bkt")
    monkeypatch.setattr(codebuild, "_client", lambda name: _S3())
    keys = []
    for repo in ("v1", "ai"):
        d = tmp_path / repo
        d.mkdir()
        (d / f"{repo}.txt").write_text("x")
        ref = build_source.upload_workspace(workspace_path=str(d), spec_id="spec_x", build_label="build_initial")
        assert ref.ok, ref.error
        keys.append(ref.key)
    assert keys[0] != keys[1] and calls == keys


_WARN_ONLY_TAIL = (
    "/src/ACA.Services/Services.csproj : warning NU1603: Services depends on AWSSDK.EC2 (>= 4.0.0.5)\n"
    "/src/ACA.Data/Data.csproj : warning NU1701: Package 'Owin 1.0.0' was restored using '.NETFramework'\n"
    "  Restored /src/ACA.API/acme.csproj (in 5.75 sec).\n"
)


def test_msb1009_is_squad_infra_not_nuget():
    tail = _WARN_ONLY_TAIL + (
        "Running command dotnet build AcmeAIService.csproj -c Release --no-restore\n"
        "MSBUILD : error MSB1009: Project file does not exist.\n"
        "Switch: AcmeAIService.csproj\n"
    )
    assert bls._classify(tail) == ("squadcode_infra", "build_target_missing")


def test_nuget_warnings_alone_are_not_deps_failure():
    att, _ = bls._classify(_WARN_ONLY_TAIL)
    assert att != "customer_deps"


def test_real_nuget_error_still_customer_deps():
    tail = "/src/A.csproj : error NU1101: Unable to find package Foo.Bar. No packages exist with this id\n"
    assert bls._classify(tail) == ("customer_deps", "nuget")


def test_csharp_error_still_customer_code():
    tail = _WARN_ONLY_TAIL + "/src/Foo.cs(4,5): error CS0103: The name 'x' does not exist\n"
    assert bls._classify(tail)[0] == "customer_code"
