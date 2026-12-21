"""
ci_generator.py — Auto-generate GitHub Actions CI workflow for projects.

Detects project stack and generates a .github/workflows/ci.yml that runs
build + test on every PR. Called during execution if the project doesn't
already have a CI workflow.
"""

import os

# ── Stack detection (reuses build_verifier patterns) ──────────────────

_STACK_WORKFLOWS: dict[str, dict] = {
    "angular": {
        "name": "Angular CI",
        "node_version": "20",
        "setup": "npm ci",
        "build": "npx ng build --configuration production",
        "test": "npx ng test --watch=false --browsers=ChromeHeadless",
        "detect": ["angular.json"],
    },
    "nextjs": {
        "name": "Next.js CI",
        "node_version": "20",
        "setup": "npm ci",
        "build": "npx next build",
        "test": None,
        "detect": ["next.config.js", "next.config.mjs", "next.config.ts"],
    },
    "vite": {
        "name": "Vite CI",
        "node_version": "20",
        "setup": "npm ci",
        "build": "npx vite build",
        "test": "npm test --if-present",
        "detect": ["vite.config.ts", "vite.config.js"],
    },
    "node": {
        "name": "Node.js CI",
        "node_version": "20",
        "setup": "npm ci",
        "build": "npm run build --if-present",
        "test": "npm test --if-present",
        "detect": ["package.json"],
    },
    "dotnet": {
        "name": ".NET CI",
        "dotnet_version": "8.0.x",
        "setup": "dotnet restore",
        "build": "dotnet build --no-restore",
        "test": "dotnet test --no-build --verbosity normal",
        "detect": ["*.csproj", "*.sln"],
    },
    "go": {
        "name": "Go CI",
        "go_version": "1.22",
        "setup": None,
        "build": "go build ./...",
        "test": "go test ./...",
        "detect": ["go.mod"],
    },
    "python_django": {
        "name": "Python CI",
        "python_version": "3.11",
        "setup": "pip install -r requirements.txt",
        "build": None,
        "test": "python manage.py test",
        "detect": ["manage.py", "requirements.txt"],
    },
    "python": {
        "name": "Python CI",
        "python_version": "3.11",
        "setup": "pip install -r requirements.txt",
        "build": None,
        "test": "pytest",
        "detect": ["requirements.txt", "pyproject.toml"],
    },
    "rust": {
        "name": "Rust CI",
        "setup": None,
        "build": "cargo build",
        "test": "cargo test",
        "detect": ["Cargo.toml"],
    },
    "maven": {
        "name": "Java CI",
        "java_version": "17",
        "setup": None,
        "build": "mvn compile -q",
        "test": "mvn test -q",
        "detect": ["pom.xml"],
    },
    "gradle": {
        "name": "Java CI",
        "java_version": "17",
        "setup": None,
        "build": "gradle build -x test",
        "test": "gradle test",
        "detect": ["build.gradle", "build.gradle.kts"],
    },
    "flutter": {
        "name": "Flutter CI",
        "setup": None,
        "build": "flutter build apk --debug",
        "test": "flutter test",
        "detect": ["pubspec.yaml"],
    },
}


def detect_stack(repo_root: str) -> str | None:
    """Detect project stack from marker files."""
    import glob

    for stack, config in _STACK_WORKFLOWS.items():
        for marker in config["detect"]:
            if "*" in marker:
                if glob.glob(os.path.join(repo_root, marker)):
                    return stack
            elif os.path.isfile(os.path.join(repo_root, marker)):
                return stack
    return None


def has_ci_workflow(repo_root: str) -> bool:
    """Check if project already has a CI workflow."""
    workflows_dir = os.path.join(repo_root, ".github", "workflows")
    if not os.path.isdir(workflows_dir):
        return False
    for f in os.listdir(workflows_dir):
        if f.endswith((".yml", ".yaml")):
            return True
    return False


def generate_ci_workflow(stack: str) -> str | None:
    """Generate a GitHub Actions CI workflow YAML for the given stack."""
    config = _STACK_WORKFLOWS.get(stack)
    if not config:
        return None

    name = config["name"]
    setup = config.get("setup")
    build = config.get("build")
    test = config.get("test")

    # Build steps based on stack type
    if config.get("node_version"):
        return _node_workflow(name, config["node_version"], setup, build, test)
    elif config.get("dotnet_version"):
        return _dotnet_workflow(name, config["dotnet_version"], setup, build, test)
    elif config.get("go_version"):
        return _go_workflow(name, config["go_version"], build, test)
    elif config.get("python_version"):
        return _python_workflow(name, config["python_version"], setup, build, test)
    elif config.get("java_version"):
        return _java_workflow(name, config["java_version"], stack, build, test)
    elif stack == "rust":
        return _rust_workflow(name, build, test)
    elif stack == "flutter":
        return _flutter_workflow(name, build, test)

    return None


def _node_workflow(name: str, node_ver: str, setup: str, build: str | None, test: str | None) -> str:
    steps = f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup Node.js
        uses: actions/setup-node@v4
        with:
          node-version: '{node_ver}'
          cache: 'npm'

      - name: Install dependencies
        run: {setup}
"""
    if build:
        steps += f"""
      - name: Build
        run: {build}
"""
    if test:
        steps += f"""
      - name: Test
        run: {test}
"""
    return steps


def _dotnet_workflow(name: str, dotnet_ver: str, setup: str, build: str, test: str) -> str:
    return f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup .NET
        uses: actions/setup-dotnet@v4
        with:
          dotnet-version: '{dotnet_ver}'

      - name: Restore
        run: {setup}

      - name: Build
        run: {build}

      - name: Test
        run: {test}
"""


def _go_workflow(name: str, go_ver: str, build: str, test: str) -> str:
    return f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup Go
        uses: actions/setup-go@v5
        with:
          go-version: '{go_ver}'

      - name: Build
        run: {build}

      - name: Vet
        run: go vet ./...

      - name: Test
        run: {test}
"""


def _python_workflow(name: str, py_ver: str, setup: str, build: str | None, test: str) -> str:
    steps = f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: '{py_ver}'
          cache: 'pip'

      - name: Install dependencies
        run: {setup}
"""
    if build:
        steps += f"""
      - name: Build
        run: {build}
"""
    steps += f"""
      - name: Test
        run: {test}
"""
    return steps


def _java_workflow(name: str, java_ver: str, stack: str, build: str, test: str) -> str:
    return f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup JDK
        uses: actions/setup-java@v4
        with:
          java-version: '{java_ver}'
          distribution: 'temurin'
          cache: '{"maven" if stack == "maven" else "gradle"}'

      - name: Build
        run: {build}

      - name: Test
        run: {test}
"""


def _rust_workflow(name: str, build: str, test: str) -> str:
    return f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup Rust
        uses: dtolnay/rust-toolchain@stable

      - name: Build
        run: {build}

      - name: Test
        run: {test}
"""


def _flutter_workflow(name: str, build: str, test: str) -> str:
    return f"""name: {name}

on:
  pull_request:
    branches: [main, master, develop]
  push:
    branches: [main, master]

jobs:
  build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Setup Flutter
        uses: subosito/flutter-action@v2
        with:
          channel: stable

      - name: Install dependencies
        run: flutter pub get

      - name: Build
        run: {build}

      - name: Test
        run: {test}
"""


def ensure_ci_workflow(repo_root: str) -> dict:
    """
    Check if project has CI. If not, generate and write it.
    Returns {created: bool, stack: str, path: str}
    """
    if has_ci_workflow(repo_root):
        return {"created": False, "stack": "existing", "path": ""}

    stack = detect_stack(repo_root)
    if not stack:
        return {"created": False, "stack": "unknown", "path": ""}

    workflow = generate_ci_workflow(stack)
    if not workflow:
        return {"created": False, "stack": stack, "path": ""}

    # Write the workflow file
    workflows_dir = os.path.join(repo_root, ".github", "workflows")
    os.makedirs(workflows_dir, exist_ok=True)
    ci_path = os.path.join(workflows_dir, "ci.yml")
    with open(ci_path, "w") as f:
        f.write(workflow)

    print(f"[ci_generator] Created {ci_path} for {stack} project", flush=True)
    return {"created": True, "stack": stack, "path": ci_path}
