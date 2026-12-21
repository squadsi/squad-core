"""2026-07-22 foundational fix — adapter resolution from diff file extensions.

Root incident: every real project row has empty settings.languages, so
adapter_for_project returned None for ALL projects → the entire AST
contract-verification stack silently logged checked=[] and route drift shipped.
The fix resolves the adapter from the diff's actual file extensions.
"""
import importlib

import pytest

reg = importlib.import_module("v2.contracts.registry")


class TestAdapterForFiles:
    def test_csharp_from_cs(self):
        from v2.contracts import csharp
        assert reg.adapter_for_files(["MAS.API/Controllers/AuthenticationController.cs"]) is csharp

    def test_typescript_from_ts(self):
        from v2.contracts import typescript
        assert reg.adapter_for_files(["src/app/auth/authentication.service.ts"]) is typescript

    def test_python_from_py(self):
        from v2.contracts import python
        assert reg.adapter_for_files(["app/routes/login.py"]) is python

    def test_dominant_extension_wins(self):
        from v2.contracts import typescript
        files = ["a.ts", "b.ts", "c.ts", "README.md", "one.cs"]
        assert reg.adapter_for_files(files) is typescript

    def test_deterministic_tie_break(self):
        # 1 .cs + 1 .ts → tie → sorted by ext name ('cs' < 'ts') → csharp.
        from v2.contracts import csharp
        assert reg.adapter_for_files(["x.cs", "y.ts"]) is csharp

    def test_none_when_no_known_extension(self):
        assert reg.adapter_for_files(["README.md", "notes.txt", "data.json"]) is None

    def test_none_on_empty(self):
        assert reg.adapter_for_files([]) is None
        assert reg.adapter_for_files(None) is None

    def test_files_without_extension_ignored(self):
        from v2.contracts import python
        assert reg.adapter_for_files(["Dockerfile", "Makefile", "svc.py"]) is python

    def test_never_raises_on_junk(self):
        assert reg.adapter_for_files([None, 123, "ok.cs"]) is not None


class TestRealIncidentShape:
    def test_empty_settings_project_falls_back_to_diff(self):
        # The exact production shape: settings={} → adapter_for_project None,
        # but the .cs diff resolves via adapter_for_files.
        from v2.contracts import csharp
        proj = {"id": "proj_x", "settings": {}, "repos": {"v1API": {"url": "E/v1API"}}}
        assert reg.adapter_for_project(proj) is None  # the bug
        assert reg.adapter_for_files(["MAS.API/Controllers/AuthenticationController.cs"]) is csharp  # the fix
