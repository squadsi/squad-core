"""Red→green proof for the redgreen/reproduce-verify framework repair.

RED at the pre-fix parent: `v2.agents.redgreen_framework` does not exist →
ImportError → every test errors.
GREEN at HEAD: the pure inference + normalization behave as specified.

Defect being proven fixed: `agent.ci.ratchet.detect_test_command` returns
`framework="unknown"` on its CLAUDE.md fast-path (it sets the command but never
the framework). That truthy "unknown" poisoned the behavioral-redgreen test
prompt ("Use unknown …") and disabled the framework-keyed dotnet timeout in
reproduce-verify. The in-scope mitigation re-derives the framework from the
already-detected command at the injectable `detect` seam.
"""

from v2.agents.redgreen_framework import infer_test_framework, normalize_detect


class TestInferTestFramework:
    def test_exact_prod_dotnet_command(self):
        # The literal command seen on every Example C# spec.
        assert infer_test_framework("dotnet test MAS.Data/MAS.Data.sln -v q") == "dotnet"

    def test_exact_prod_angular_command(self):
        # The literal command seen on every Example Angular spec.
        assert (
            infer_test_framework("ng test --watch=false --browsers=ChromeHeadless")
            == "angular"
        )

    def test_pytest_and_django(self):
        assert infer_test_framework("pytest -x -q") == "pytest"
        assert infer_test_framework("python manage.py test") == "django"

    def test_node_runners(self):
        assert infer_test_framework("jest --ci") == "jest"
        assert infer_test_framework("vitest run") == "vitest"

    def test_empty_stays_empty(self):
        # "" → generic-prompt fallback, never the "unknown" sentinel.
        assert infer_test_framework("") == ""
        assert infer_test_framework("   ") == ""

    def test_unrecognized_command_is_empty_not_unknown(self):
        assert infer_test_framework("make check") == ""

    def test_token_boundary_ng_does_not_match_testing(self):
        # `npm run testing` must NOT be read as Angular (substring 'ng' in
        # 'testing'). This is the R1 false-positive guard.
        assert infer_test_framework("npm run testing --watch=false") == ""

    def test_token_boundary_go_does_not_match_cargo(self):
        # `cargo test` must NOT be read as Go (substring 'go' in 'cargo').
        assert infer_test_framework("cargo test") == ""

    def test_go_test_matches(self):
        assert infer_test_framework("go test ./...") == "go"


class TestNormalizeDetect:
    def test_repairs_unknown_when_command_present(self):
        # The exact ratchet CLAUDE.md-fast-path shape.
        cmds = {
            "build_cmd": "dotnet build MAS.Data/MAS.Data.sln -v q",
            "test_cmd": "dotnet test MAS.Data/MAS.Data.sln -v q",
            "framework": "unknown",
        }
        assert normalize_detect(cmds)["framework"] == "dotnet"

    def test_repairs_unknown_angular(self):
        cmds = {"test_cmd": "ng test --watch=false", "framework": "unknown"}
        assert normalize_detect(cmds)["framework"] == "angular"

    def test_correctly_detected_framework_is_untouched(self):
        # R4: a stack the file-based branch already resolved must NOT be
        # rewritten — pass-through safety for non-CLAUDE.md projects.
        cmds = {"test_cmd": "dotnet test x.sln", "framework": "dotnet"}
        assert normalize_detect(cmds)["framework"] == "dotnet"
        cmds2 = {"test_cmd": "npm test", "framework": "node"}
        assert normalize_detect(cmds2)["framework"] == "node"

    def test_unknown_without_command_stays_unknown_empty(self):
        # R5 precedence: no test_cmd → nothing to infer from → leave as-is
        # (prove_red_green exits early on no_test_command anyway).
        cmds = {"test_cmd": "", "framework": "unknown"}
        assert normalize_detect(cmds)["framework"] == "unknown"

    def test_unrecognized_command_downgrades_unknown_to_empty(self):
        # An unrecognized command with "unknown" becomes "" — strictly more
        # honest than the poisoning sentinel.
        cmds = {"test_cmd": "make check", "framework": "unknown"}
        assert normalize_detect(cmds)["framework"] == ""

    def test_returns_a_copy_not_mutating_input(self):
        cmds = {"test_cmd": "dotnet test x.sln", "framework": "unknown"}
        out = normalize_detect(cmds)
        assert cmds["framework"] == "unknown"  # input untouched
        assert out is not cmds

    def test_none_input_is_safe(self):
        assert normalize_detect(None) == {}
