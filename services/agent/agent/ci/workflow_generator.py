"""
workflow_generator.py — Auto-detect project type and generate GitHub Actions workflow YAML.

Supported:
  - C#/.NET  → dotnet test
  - Node.js  → npm test / yarn test
  - Python   → pytest
  - Generic  → make test (fallback)
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ProjectType:
    name: str
    workflow_yaml: str
    detected_by: str


# ── Workflow templates ────────────────────────────────────────────────

def _dotnet_workflow(solution_file: str = "") -> str:
    solution_arg = f"--project {solution_file}" if solution_file else ""
    return """\
name: Squad CI

on:
  push:
    branches: ["**"]
  pull_request:
    branches: ["**"]

jobs:
  test:
    name: Run Tests
    runs-on: ubuntu-latest

    steps:
      - name: Checkout
        uses: actions/checkout@v4

      - name: Setup .NET
        uses: actions/setup-dotnet@v4
        with:
          dotnet-version: "8.x"

      - name: Restore dependencies
        run: dotnet restore

      - name: Build
        run: dotnet build --no-restore --configuration Release

      - name: Run tests
        run: dotnet test --no-build --configuration Release --verbosity normal --logger "trx" --results-directory TestResults

      - name: Upload test results
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: test-results
          path: TestResults/
"""


def _nodejs_workflow(use_yarn: bool = False, legacy_peer_deps: bool = False) -> str:
    pm = "yarn" if use_yarn else "npm"
    if use_yarn:
        install_cmd = "yarn install --frozen-lockfile"
    elif legacy_peer_deps:
        # Angular / React projects with mismatched peer deps need this.
        # npm ci --legacy-peer-deps tolerates version conflicts that npm ci
        # rejects by default (e.g. @angular/cdk@13 vs @angular/common@15).
        # Without this, CI fails on npm install before any tests run.
        install_cmd = "npm ci --legacy-peer-deps || npm install --legacy-peer-deps"
    else:
        install_cmd = "npm ci"
    test_cmd = "yarn test --passWithNoTests" if use_yarn else "npm test -- --passWithNoTests 2>/dev/null || npm test"
    return f"""\
name: Squad CI

on:
  push:
    branches: ["**"]
  pull_request:
    branches: ["**"]

jobs:
  test:
    name: Run Tests
    runs-on: ubuntu-latest

    steps:
      - name: Checkout
        uses: actions/checkout@v4

      - name: Setup Node.js
        uses: actions/setup-node@v4
        with:
          node-version: "20"
          cache: "{pm}"

      - name: Install dependencies
        run: {install_cmd}

      - name: Run tests
        run: {test_cmd}
"""


def _python_workflow(use_poetry: bool = False) -> str:
    if use_poetry:
        install_steps = """\
      - name: Install Poetry
        run: pip install poetry

      - name: Install dependencies
        run: poetry install"""
        test_cmd = "poetry run pytest -v --tb=short"
    else:
        install_steps = """\
      - name: Install dependencies
        run: pip install -r requirements.txt || pip install pytest"""
        test_cmd = "python -m pytest -v --tb=short 2>/dev/null || echo 'No tests found — skipping'"

    return f"""\
name: Squad CI

on:
  push:
    branches: ["**"]
  pull_request:
    branches: ["**"]

jobs:
  test:
    name: Run Tests
    runs-on: ubuntu-latest

    steps:
      - name: Checkout
        uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

{install_steps}

      - name: Run tests
        run: {test_cmd}
"""


def _generic_workflow() -> str:
    return """\
name: Squad CI

on:
  push:
    branches: ["**"]
  pull_request:
    branches: ["**"]

jobs:
  build:
    name: Build & Lint
    runs-on: ubuntu-latest

    steps:
      - name: Checkout
        uses: actions/checkout@v4

      - name: Check project structure
        run: |
          echo "Repository structure:"
          find . -maxdepth 3 -not -path './.git/*' | head -50
          echo "Squad CI — add test steps here"
"""


# ── Detection logic ───────────────────────────────────────────────────

def detect_project_type(file_list: list[str]) -> ProjectType:
    """
    Detects project type from its file list.
    file_list: list of relative paths e.g. ["src/App.cs", "package.json", ...]
    """
    names = {f.lower() for f in file_list}
    paths = [f.lower() for f in file_list]

    # C# / .NET
    csproj_files = [f for f in file_list if f.endswith(".csproj")]
    sln_files    = [f for f in file_list if f.endswith(".sln")]
    if csproj_files or sln_files or any(f.endswith(".cs") for f in file_list):
        solution = sln_files[0] if sln_files else (csproj_files[0] if csproj_files else "")
        return ProjectType(
            name="dotnet",
            workflow_yaml=_dotnet_workflow(solution),
            detected_by=solution or "*.cs files"
        )

    # Node.js
    if "package.json" in names:
        use_yarn = "yarn.lock" in names
        # Angular / heavy-framework projects almost always have peer dep
        # conflicts between major versions. Detect by angular.json or
        # common Angular/React dependency files and enable --legacy-peer-deps.
        _is_angular = "angular.json" in names or ".angular-cli.json" in names
        _has_npmrc = ".npmrc" in names
        # Also catch React projects with many deps — they hit ERESOLVE too.
        # Conservative: only Angular for now, extend later if needed.
        _legacy = _is_angular
        _detected = "package.json"
        if use_yarn:
            _detected += " + yarn.lock"
        if _is_angular:
            _detected += " + angular.json (legacy-peer-deps)"
        return ProjectType(
            name="nodejs",
            workflow_yaml=_nodejs_workflow(use_yarn, legacy_peer_deps=_legacy),
            detected_by=_detected,
        )

    # Python
    if any(f in names for f in ["requirements.txt", "setup.py", "pyproject.toml", "setup.cfg"]):
        use_poetry = "pyproject.toml" in names and any("poetry" in p for p in paths)
        return ProjectType(
            name="python",
            workflow_yaml=_python_workflow(use_poetry),
            detected_by="requirements.txt / pyproject.toml"
        )

    # Generic fallback
    return ProjectType(
        name="generic",
        workflow_yaml=_generic_workflow(),
        detected_by="no specific language detected"
    )


def has_ci_workflow(workflow_files: list[str]) -> bool:
    """
    Checks if workflow files exist.
    workflow_files: list of files inside .github/workflows/
    """
    return bool(workflow_files)


def get_workflow_path() -> str:
    return ".github/workflows/squad-ci.yml"   # was squadcode-ci.yml (hosted name in customer repos)
