"""
indexer/deep_analysis.py
━━━━━━━━━━━━━━━━━━━━━━━━
Deep codebase analysis — 7 layers of intelligence.

Each layer scans indexed files and returns structured data
that the vibe generator formats into CLAUDE.md sections.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

# ══════════════════════════════════════════════════════════════════════════
# Layer 1: Domain Intelligence
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class DomainInfo:
    description: str = ""
    entity_names: list = field(default_factory=list)
    domain_keywords: list = field(default_factory=list)
    domain_category: str = ""


def analyze_domain(files: list[dict]) -> DomainInfo:
    """Understand what the app actually does from models, routes, and README."""
    info = DomainInfo()

    # 1. Extract from README
    for f in files:
        name = Path(f["path"]).name.lower()
        if name in ("readme.md", "readme.txt", "readme.rst", "readme"):
            content = f.get("content", "")[:3000]
            # First non-empty non-heading paragraph
            for line in content.split("\n"):
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and not stripped.startswith("!") and len(stripped) > 30:
                    info.description = stripped[:300]
                    break
            break

    # 2. Extract entity/model names
    model_patterns = [
        r"class\s+(\w+)(?:Model|Entity|Schema|Table|Document)",
        r"class\s+(\w+)\s*(?::\s*(?:DbSet|BaseModel|Model|Schema|Document|ActiveRecord))",
        r"(?:public\s+)?class\s+(\w+)\s*(?:\{|:)",
        r"(?:model|schema|entity|table)\s+(\w+)",
        r"interface\s+I(\w+)(?:Repository|Service|Controller)",
    ]
    entity_counts: dict[str, int] = {}
    for f in files:
        content = f.get("content", "")[:5000]
        path = f["path"]
        # Only scan likely model/entity files
        if any(k in path.lower() for k in ("model", "entity", "schema", "domain", "data", "type")):
            for pattern in model_patterns:
                for match in re.finditer(pattern, content):
                    name = match.group(1)
                    if len(name) > 2 and name[0].isupper() and name not in ("Base", "Abstract", "Generic", "Default", "Test"):
                        entity_counts[name] = entity_counts.get(name, 0) + 1

    info.entity_names = sorted(entity_counts, key=entity_counts.get, reverse=True)[:20]

    # 3. Classify domain from entity names
    categories = {
        "e-commerce": ["product", "cart", "order", "payment", "checkout", "catalog", "inventory", "shipping"],
        "e-learning": ["course", "lesson", "student", "enrollment", "quiz", "certificate", "instructor", "curriculum"],
        "social": ["post", "comment", "like", "follow", "feed", "profile", "friend", "message"],
        "fintech": ["transaction", "account", "ledger", "transfer", "wallet", "balance", "payment"],
        "healthcare": ["patient", "doctor", "appointment", "prescription", "diagnosis", "medical"],
        "cms": ["page", "article", "content", "category", "tag", "media", "template"],
        "saas": ["tenant", "workspace", "subscription", "billing", "plan", "user", "team"],
        "devtools": ["pipeline", "deploy", "build", "repository", "commit", "branch"],
    }
    entity_lower = [e.lower() for e in info.entity_names]
    best_cat, best_score = "", 0
    for cat, keywords in categories.items():
        score = sum(1 for k in keywords if any(k in e for e in entity_lower))
        if score > best_score:
            best_cat, best_score = cat, score
    if best_score >= 2:
        info.domain_category = best_cat

    # 4. Extract domain keywords from route paths
    for f in files:
        content = f.get("content", "")[:5000]
        route_matches = re.findall(r'(?:@(?:Get|Post|Put|Delete|Route|app\.(?:get|post|put|delete))\s*\(\s*["\']/)([^"\']+)', content)
        for route in route_matches:
            parts = [p for p in route.split("/") if p and not p.startswith("{") and not p.startswith(":")]
            info.domain_keywords.extend(parts)

    # Deduplicate and rank
    kw_counts: dict[str, int] = {}
    for kw in info.domain_keywords:
        kw = kw.lower().replace("-", "_")
        if len(kw) > 2:
            kw_counts[kw] = kw_counts.get(kw, 0) + 1
    info.domain_keywords = sorted(kw_counts, key=kw_counts.get, reverse=True)[:15]

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 2: Database & Data Flow
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class DatabaseInfo:
    engine: str = ""
    orm: str = ""
    migration_tool: str = ""
    migration_command: str = ""
    connection_config: str = ""
    key_models: list = field(default_factory=list)
    has_seeds: bool = False


_DB_SIGNATURES = {
    # engine detection from config/code
    "sqlserver": ["SqlServer", "UseSqlServer", "MSSQL", "Data Source=", "Server="],
    "postgresql": ["UseNpgsql", "psycopg", "pg_connect", "PostgreSQL", "postgres://"],
    "mysql": ["UseMySql", "mysql2", "mysql://", "pymysql", "MySqlConnection"],
    "sqlite": ["UseSqlite", "sqlite3", "better-sqlite3", "sqlite://"],
    "mongodb": ["MongoClient", "mongoose", "pymongo", "mongodb://", "useNewUrlParser"],
    "redis": ["redis.createClient", "Redis(", "ioredis", "redis://"],
}

_ORM_SIGNATURES = {
    "Entity Framework": ["DbContext", "DbSet", "OnModelCreating", "EntityFrameworkCore"],
    "Prisma": ["prisma.schema", "PrismaClient", "@prisma/client"],
    "SQLAlchemy": ["declarative_base", "Column(", "relationship(", "Base.metadata"],
    "Sequelize": ["sequelize.define", "DataTypes.", "Sequelize("],
    "TypeORM": ["@Entity", "@Column", "createConnection", "getRepository"],
    "Django ORM": ["models.Model", "models.CharField", "models.ForeignKey"],
    "Mongoose": ["mongoose.Schema", "mongoose.model", "new Schema("],
    "Drizzle": ["drizzle(", "pgTable", "sqliteTable"],
}

_MIGRATION_SIGNATURES = {
    "EF Migrations": {"detect": ["AddMigration", "ef migrations", "dotnet ef"], "cmd": "dotnet ef migrations add <Name> && dotnet ef database update"},
    "Alembic": {"detect": ["alembic", "op.create_table", "revision ="], "cmd": "alembic revision --autogenerate -m '<msg>' && alembic upgrade head"},
    "Knex": {"detect": ["knex.schema", "exports.up", "exports.down"], "cmd": "npx knex migrate:make <name> && npx knex migrate:latest"},
    "Prisma Migrate": {"detect": ["prisma migrate", "prisma db push"], "cmd": "npx prisma migrate dev --name <name>"},
    "Django": {"detect": ["makemigrations", "0001_initial", "migrations.Migration"], "cmd": "python manage.py makemigrations && python manage.py migrate"},
    "Flyway": {"detect": ["flyway", "V1__", "V2__"], "cmd": "flyway migrate"},
    "TypeORM": {"detect": ["MigrationInterface", "createTable", "typeorm migration"], "cmd": "npx typeorm migration:generate -n <Name>"},
}


def analyze_database(files: list[dict]) -> DatabaseInfo:
    """Detect DB engine, ORM, migration strategy from code and config files."""
    info = DatabaseInfo()
    all_content = ""

    # Collect content from config and key files
    config_names = {"appsettings.json", "appsettings.development.json", "database.yml",
                    "docker-compose.yml", "docker-compose.yaml", ".env.example", ".env.sample",
                    "config.py", "settings.py", "knexfile.js", "prisma.schema", "ormconfig.json",
                    "ormconfig.ts", "drizzle.config.ts"}
    for f in files:
        name = Path(f["path"]).name.lower()
        if name in config_names or "migration" in f["path"].lower() or "model" in f["path"].lower():
            all_content += f.get("content", "")[:3000] + "\n"

    # Also scan a sample of all files
    for f in files[:100]:
        all_content += f.get("content", "")[:1000] + "\n"

    # Detect engine
    for engine, sigs in _DB_SIGNATURES.items():
        if any(sig in all_content for sig in sigs):
            info.engine = engine
            break

    # Detect ORM
    for orm, sigs in _ORM_SIGNATURES.items():
        if any(sig in all_content for sig in sigs):
            info.orm = orm
            break

    # Detect migration tool
    for tool, data in _MIGRATION_SIGNATURES.items():
        if any(sig in all_content for sig in data["detect"]):
            info.migration_tool = tool
            info.migration_command = data["cmd"]
            break

    # Detect connection config location
    for f in files:
        name = Path(f["path"]).name.lower()
        content = f.get("content", "")[:2000]
        if "connectionstring" in content.lower() or "database_url" in content.lower() or "db_host" in content.lower():
            info.connection_config = f["path"]
            break

    # Detect seeds
    for f in files:
        if "seed" in f["path"].lower() and any(ext in f["path"] for ext in [".sql", ".ts", ".js", ".py", ".cs"]):
            info.has_seeds = True
            break

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 3: Auth & Security
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class AuthInfo:
    method: str = ""          # jwt, cookie, session, api_key, oauth
    provider: str = ""        # Auth0, Firebase, custom, etc.
    middleware_files: list = field(default_factory=list)
    protected_pattern: str = ""
    roles: list = field(default_factory=list)
    cors_configured: bool = False
    api_key_used: bool = False


_AUTH_SIGNATURES = {
    "JWT": ["JwtBearer", "jsonwebtoken", "jwt.sign", "jwt.verify", "JWT_SECRET", "JwtSecurityTokenHandler", "passport-jwt"],
    "Session/Cookie": ["express-session", "cookie-session", "req.session", "Session[", "session_start", "HttpContext.Session"],
    "OAuth": ["OAuth", "oauth2", "passport-google", "passport-github", "OpenIdConnect", "OIDC"],
    "API Key": ["X-API-Key", "api_key", "apiKey", "x-api-key"],
    "Firebase Auth": ["firebase-admin", "FirebaseAuth", "verifyIdToken"],
    "Auth0": ["auth0", "Auth0", "AUTH0_DOMAIN"],
}


def analyze_auth(files: list[dict]) -> AuthInfo:
    """Detect authentication method, provider, and security patterns."""
    info = AuthInfo()
    all_content = ""

    for f in files[:150]:
        content = f.get("content", "")[:3000]
        all_content += content + "\n"
        path_lower = f["path"].lower()

        # Find auth middleware files
        if any(k in path_lower for k in ("auth", "middleware", "guard", "policy", "security")):
            if any(k in content.lower() for k in ("authorize", "authenticate", "verify", "token", "jwt", "session")):
                info.middleware_files.append(f["path"])

    # Detect method
    for method, sigs in _AUTH_SIGNATURES.items():
        if any(sig in all_content for sig in sigs):
            info.method = method
            break

    # Detect provider
    if "Auth0" in all_content or "auth0" in all_content:
        info.provider = "Auth0"
    elif "firebase" in all_content.lower():
        info.provider = "Firebase"
    elif "cognito" in all_content.lower():
        info.provider = "AWS Cognito"
    elif "clerk" in all_content.lower():
        info.provider = "Clerk"
    elif info.method:
        info.provider = "custom"

    # Detect roles
    role_patterns = [
        r'\[Authorize\(Roles\s*=\s*"([^"]+)"\)',
        r'role\s*(?:==|===|in|:)\s*["\'](\w+)["\']',
        r'hasRole\(["\'](\w+)',
        r'@requires_role\(["\'](\w+)',
    ]
    roles_found = set()
    for pattern in role_patterns:
        for match in re.finditer(pattern, all_content):
            roles_found.add(match.group(1))
    info.roles = sorted(roles_found)[:10]

    # CORS
    info.cors_configured = any(k in all_content for k in ["cors", "CORS", "Access-Control-Allow-Origin"])

    # API key
    info.api_key_used = any(k in all_content for k in ["X-API-Key", "x-api-key", "apiKey", "API_KEY"])

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 4: Deployment & Infrastructure
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class DeploymentInfo:
    containerized: bool = False
    dockerfile: str = ""
    ci_cd: str = ""           # GitHub Actions, GitLab CI, Jenkins, etc.
    ci_file: str = ""
    hosting: str = ""         # Azure, AWS, Vercel, etc.
    process_manager: str = "" # PM2, systemd, supervisor
    environments: list = field(default_factory=list)
    has_iac: bool = False     # terraform, pulumi, cdk


_HOSTING_SIGNATURES = {
    "Azure": ["azure-pipelines", "Azure", "appservice", "AZURE_", "azurewebsites"],
    "AWS": ["aws-", "AWS_", "ecs", "lambda", "s3", "cloudformation", "amplify"],
    "Vercel": ["vercel.json", "VERCEL_", "@vercel"],
    "Netlify": ["netlify.toml", "NETLIFY_"],
    "Heroku": ["Procfile", "heroku", "HEROKU_"],
    "DigitalOcean": ["digitalocean", "DO_", "doctl"],
    "Railway": ["railway.toml", "RAILWAY_"],
    "Fly.io": ["fly.toml", "FLY_"],
    "Google Cloud": ["gcloud", "GCP_", "app.yaml", "cloudrun"],
    "Docker Compose": ["docker-compose"],
}


def analyze_deployment(files: list[dict]) -> DeploymentInfo:
    """Detect deployment infrastructure from config files."""
    info = DeploymentInfo()

    filenames = {Path(f["path"]).name.lower(): f for f in files}
    all_paths = [f["path"].lower() for f in files]
    all_content = ""

    for f in files[:100]:
        all_content += f.get("content", "")[:1000] + "\n"

    # Docker
    for f in files:
        name = Path(f["path"]).name.lower()
        if name == "dockerfile" or name.startswith("dockerfile."):
            info.containerized = True
            info.dockerfile = f["path"]
            break

    # CI/CD
    ci_map = {
        ".github/workflows": "GitHub Actions",
        ".gitlab-ci": "GitLab CI",
        "Jenkinsfile": "Jenkins",
        "azure-pipelines": "Azure Pipelines",
        ".circleci": "CircleCI",
        "bitbucket-pipelines": "Bitbucket Pipelines",
    }
    for f in files:
        for pattern, name in ci_map.items():
            if pattern in f["path"]:
                info.ci_cd = name
                info.ci_file = f["path"]
                break
        if info.ci_cd:
            break

    # Hosting
    for host, sigs in _HOSTING_SIGNATURES.items():
        if any(sig.lower() in p for p in all_paths for sig in sigs) or any(sig in all_content for sig in sigs):
            info.hosting = host
            break

    # Process manager
    if any("pm2" in p for p in all_paths) or "pm2" in all_content.lower():
        info.process_manager = "PM2"
    elif any("supervisor" in p for p in all_paths):
        info.process_manager = "Supervisor"

    # Environments
    env_patterns = ["development", "staging", "production", "test"]
    for f in files:
        name = Path(f["path"]).name.lower()
        for env in env_patterns:
            if env in name and env not in info.environments:
                info.environments.append(env)

    # IaC
    info.has_iac = any(k in p for p in all_paths for k in ["terraform", "pulumi", "cdk", ".tf"])

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 5: Environment & Config
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class EnvConfig:
    variables: list = field(default_factory=list)  # list of {name, purpose, example}
    config_files: list = field(default_factory=list)
    has_env_example: bool = False


_PURPOSE_HINTS = {
    "DATABASE": "Database connection",
    "DB_": "Database connection",
    "REDIS": "Cache/session store",
    "JWT": "Auth token signing",
    "SECRET": "Secret key",
    "API_KEY": "External API access",
    "STRIPE": "Payment processing",
    "AWS": "AWS service access",
    "S3": "File storage",
    "SMTP": "Email delivery",
    "MAIL": "Email delivery",
    "SENTRY": "Error tracking",
    "PORT": "Service port",
    "HOST": "Service host",
    "URL": "Service URL",
    "GOOGLE": "Google service integration",
    "GITHUB": "GitHub integration",
    "SLACK": "Slack integration",
    "TOKEN": "Auth/API token",
    "CORS": "Cross-origin config",
}


def analyze_environment(files: list[dict]) -> EnvConfig:
    """Detect env vars, config files, and secret shapes."""
    info = EnvConfig()

    for f in files:
        name = Path(f["path"]).name.lower()
        content = f.get("content", "")

        # Config files
        if name in ("appsettings.json", "appsettings.development.json", "config.py",
                     "settings.py", "next.config.js", "next.config.ts", "nuxt.config.ts",
                     "vite.config.ts", "webpack.config.js"):
            info.config_files.append(f["path"])

        # .env.example / .env.sample
        if name in (".env.example", ".env.sample", ".env.template"):
            info.has_env_example = True
            # Parse env vars
            for line in content.split("\n"):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key = line.split("=")[0].strip()
                    value = line.split("=", 1)[1].strip() if "=" in line else ""
                    purpose = ""
                    for hint_key, hint_val in _PURPOSE_HINTS.items():
                        if hint_key in key.upper():
                            purpose = hint_val
                            break
                    info.variables.append({
                        "name": key,
                        "purpose": purpose,
                        "example": value if value and "secret" not in value.lower() else "(secret)",
                    })

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 6: Error Handling & Testing
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class ErrorTestInfo:
    error_handler: str = ""         # global handler file
    error_shape: str = ""           # {error, message} or {code, detail}
    test_framework: str = ""
    test_dirs: list = field(default_factory=list)
    test_count: int = 0
    test_command: str = ""
    has_integration_tests: bool = False
    has_unit_tests: bool = False


_TEST_FRAMEWORKS = {
    "xUnit": ["[Fact]", "[Theory]", "xunit"],
    "NUnit": ["[Test]", "[TestCase]", "nunit"],
    "MSTest": ["[TestMethod]", "mstest"],
    "Jest": ["describe(", "it(", "expect(", "jest"],
    "Mocha": ["describe(", "it(", "chai"],
    "Vitest": ["vitest", "vi.fn("],
    "pytest": ["def test_", "pytest", "@pytest"],
    "unittest": ["unittest.TestCase", "self.assert"],
    "RSpec": ["describe", "it ", "expect("],
    "JUnit": ["@Test", "junit", "assertEquals"],
    "Go test": ["func Test", "testing.T"],
}


def analyze_error_testing(files: list[dict]) -> ErrorTestInfo:
    """Detect error handling patterns and test infrastructure."""
    info = ErrorTestInfo()

    for f in files:
        path = f["path"]
        name = Path(path).name.lower()
        content = f.get("content", "")[:3000]

        # Error handler detection
        if any(k in path.lower() for k in ("exception", "error_handler", "errorhandler", "filter")):
            if any(k in content for k in ("ExceptionFilter", "error_handler", "errorHandler", "app.use(err")):
                info.error_handler = path

        # Error response shape detection
        if not info.error_shape:
            if '{"error"' in content or '"error":' in content:
                info.error_shape = '{"error": "message"}'
            elif '{"detail"' in content or '"detail":' in content:
                info.error_shape = '{"detail": "message"}'
            elif '{"code"' in content and '"message"' in content:
                info.error_shape = '{"code": int, "message": "string"}'

        # Test detection
        if "test" in path.lower() or "spec" in path.lower():
            info.test_count += 1
            dir_name = str(Path(path).parent)
            if dir_name not in info.test_dirs:
                info.test_dirs.append(dir_name)

            if "integration" in path.lower() or "e2e" in path.lower():
                info.has_integration_tests = True
            else:
                info.has_unit_tests = True

    # Detect framework from test files
    test_content = ""
    for f in files:
        if "test" in f["path"].lower() or "spec" in f["path"].lower():
            test_content += f.get("content", "")[:1000] + "\n"
            if len(test_content) > 10000:
                break

    for framework, sigs in _TEST_FRAMEWORKS.items():
        if any(sig in test_content for sig in sigs):
            info.test_framework = framework
            break

    return info


# ══════════════════════════════════════════════════════════════════════════
# Layer 7: Business Rules & Gotchas
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class BusinessRules:
    todos: list = field(default_factory=list)       # {file, line, text}
    warnings: list = field(default_factory=list)     # {file, text}
    gotchas: list = field(default_factory=list)      # {file, text}
    webhooks: list = field(default_factory=list)     # {path, file}
    cron_jobs: list = field(default_factory=list)    # {description, file}
    validations: list = field(default_factory=list)  # {field, rule, file}
    feature_flags: list = field(default_factory=list)


_GOTCHA_PATTERNS = [
    (r"(?://|#)\s*(?:HACK|WORKAROUND|KLUDGE|XXX)\s*:?\s*(.+)", "hack"),
    (r"(?://|#)\s*(?:WARNING|WARN|CAUTION|DANGER)\s*:?\s*(.+)", "warning"),
    (r"(?://|#)\s*(?:IMPORTANT|CRITICAL|NOTE)\s*:?\s*(.+)", "important"),
    (r"(?://|#)\s*(?:DO NOT|NEVER|DON'T)\s+(.+)", "rule"),
    (r"(?://|#)\s*(?:FIXME|BUG)\s*:?\s*(.+)", "fixme"),
]


def analyze_business_rules(files: list[dict]) -> BusinessRules:
    """Extract business rules, gotchas, and hidden knowledge from code comments."""
    info = BusinessRules()

    for f in files:
        path = f["path"]
        content = f.get("content", "")[:5000]
        lines = content.split("\n")

        for i, line in enumerate(lines):
            stripped = line.strip()

            # TODOs
            todo_match = re.search(r"(?://|#)\s*TODO\s*:?\s*(.+)", stripped, re.IGNORECASE)
            if todo_match and len(info.todos) < 20:
                info.todos.append({"file": path, "line": i + 1, "text": todo_match.group(1).strip()})

            # Gotchas and warnings
            for pattern, category in _GOTCHA_PATTERNS:
                match = re.search(pattern, stripped, re.IGNORECASE)
                if match:
                    entry = {"file": path, "text": match.group(1).strip(), "category": category}
                    if category in ("hack", "fixme"):
                        if len(info.gotchas) < 15:
                            info.gotchas.append(entry)
                    else:
                        if len(info.warnings) < 15:
                            info.warnings.append(entry)
                    break

        # Webhook detection
        if "webhook" in path.lower() or "webhook" in content.lower():
            webhook_routes = re.findall(r'["\']/(webhook[^"\']*)["\']', content)
            for route in webhook_routes:
                if len(info.webhooks) < 10:
                    info.webhooks.append({"path": f"/{route}", "file": path})

        # Cron/scheduler detection
        cron_patterns = ["@Scheduled", "cron", "setInterval", "schedule.every", "celery.task", "BackgroundScheduler"]
        if any(p in content for p in cron_patterns):
            desc_match = re.search(r"(?://|#)\s*(.+(?:every|daily|hourly|weekly|cron|schedule).+)", content, re.IGNORECASE)
            if desc_match and len(info.cron_jobs) < 10:
                info.cron_jobs.append({"description": desc_match.group(1).strip(), "file": path})

        # Feature flags
        flag_patterns = [r"feature[_\.]flag", r"FEATURE_", r"isEnabled\(", r"unleash", r"launchdarkly", r"FF_"]
        if any(re.search(p, content, re.IGNORECASE) for p in flag_patterns):
            flags = re.findall(r'(?:FEATURE_|FF_)(\w+)', content)
            info.feature_flags.extend(flags)

    info.feature_flags = list(set(info.feature_flags))[:10]
    return info


# ══════════════════════════════════════════════════════════════════════════
# Master Analysis — runs all 7 layers
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class DeepAnalysis:
    domain: DomainInfo = field(default_factory=DomainInfo)
    database: DatabaseInfo = field(default_factory=DatabaseInfo)
    auth: AuthInfo = field(default_factory=AuthInfo)
    deployment: DeploymentInfo = field(default_factory=DeploymentInfo)
    environment: EnvConfig = field(default_factory=EnvConfig)
    error_testing: ErrorTestInfo = field(default_factory=ErrorTestInfo)
    business_rules: BusinessRules = field(default_factory=BusinessRules)


def run_deep_analysis(files: list[dict]) -> DeepAnalysis:
    """Run all 7 analysis layers on indexed files."""
    return DeepAnalysis(
        domain=analyze_domain(files),
        database=analyze_database(files),
        auth=analyze_auth(files),
        deployment=analyze_deployment(files),
        environment=analyze_environment(files),
        error_testing=analyze_error_testing(files),
        business_rules=analyze_business_rules(files),
    )


# ══════════════════════════════════════════════════════════════════════════
# Formatters — turn analysis into CLAUDE.md sections
# ══════════════════════════════════════════════════════════════════════════

def format_deep_analysis(analysis: DeepAnalysis) -> str:
    """Format all deep analysis layers into CLAUDE.md sections."""
    sections = []

    # Layer 1: Domain
    d = analysis.domain
    if d.description or d.entity_names:
        lines = ["## What This App Does", ""]
        if d.domain_category:
            lines.append(f"**Domain:** {d.domain_category.title()}")
        if d.description:
            lines.append(f"\n{d.description}")
        if d.entity_names:
            lines.append(f"\n**Core entities:** {', '.join(d.entity_names[:10])}")
        if d.domain_keywords:
            lines.append(f"\n**Key concepts:** {', '.join(d.domain_keywords[:10])}")
        lines.append("")
        sections.append("\n".join(lines))

    # Layer 2: Database
    db = analysis.database
    if db.engine or db.orm:
        lines = ["## Database", ""]
        if db.engine:
            lines.append(f"- **Engine:** {db.engine.title()}")
        if db.orm:
            lines.append(f"- **ORM:** {db.orm}")
        if db.migration_tool:
            lines.append(f"- **Migrations:** {db.migration_tool}")
            lines.append(f"- **Migrate command:** `{db.migration_command}`")
        if db.connection_config:
            lines.append(f"- **Connection config:** `{db.connection_config}`")
        if db.has_seeds:
            lines.append("- **Has seed data:** yes")
        lines.append("")
        lines.append("> Schema changes REQUIRE a migration file. Never modify the database directly.")
        lines.append("")
        sections.append("\n".join(lines))

    # Layer 3: Auth
    a = analysis.auth
    if a.method:
        lines = ["## Authentication", ""]
        lines.append(f"- **Method:** {a.method}")
        if a.provider:
            lines.append(f"- **Provider:** {a.provider}")
        if a.roles:
            lines.append(f"- **Roles:** {', '.join(a.roles)}")
        if a.middleware_files:
            lines.append(f"- **Auth files:** {', '.join(f'`{f}`' for f in a.middleware_files[:3])}")
        if a.api_key_used:
            lines.append("- **API keys:** used for some endpoints")
        if a.cors_configured:
            lines.append("- **CORS:** configured")
        lines.append("")
        sections.append("\n".join(lines))

    # Layer 4: Deployment
    dep = analysis.deployment
    if dep.containerized or dep.ci_cd or dep.hosting:
        lines = ["## Deployment", ""]
        if dep.hosting:
            lines.append(f"- **Platform:** {dep.hosting}")
        if dep.containerized:
            lines.append(f"- **Container:** Docker (`{dep.dockerfile}`)")
        if dep.ci_cd:
            lines.append(f"- **CI/CD:** {dep.ci_cd} (`{dep.ci_file}`)")
        if dep.process_manager:
            lines.append(f"- **Process manager:** {dep.process_manager}")
        if dep.environments:
            lines.append(f"- **Environments:** {', '.join(dep.environments)}")
        if dep.has_iac:
            lines.append("- **Infrastructure as Code:** yes")
        lines.append("")
        lines.append("> Never hardcode URLs or credentials. Use environment-specific config.")
        lines.append("")
        sections.append("\n".join(lines))

    # Layer 5: Environment
    env = analysis.environment
    if env.variables:
        lines = ["## Environment Variables", ""]
        lines.append("| Variable | Purpose | Example |")
        lines.append("|---|---|---|")
        for v in env.variables[:20]:
            lines.append(f"| `{v['name']}` | {v['purpose']} | {v['example']} |")
        lines.append("")
        if env.config_files:
            lines.append(f"**Config files:** {', '.join(f'`{f}`' for f in env.config_files[:5])}")
            lines.append("")
        lines.append("> Never commit real secrets. Use `.env.example` as reference.")
        lines.append("")
        sections.append("\n".join(lines))

    # Layer 6: Error Handling & Testing
    et = analysis.error_testing
    if et.error_handler or et.test_framework:
        lines = []
        if et.error_handler:
            lines += ["## Error Handling", ""]
            lines.append(f"- **Global handler:** `{et.error_handler}`")
            if et.error_shape:
                lines.append(f"- **Error response shape:** `{et.error_shape}`")
            lines.append("")
        if et.test_framework:
            lines += ["## Testing", ""]
            lines.append(f"- **Framework:** {et.test_framework}")
            lines.append(f"- **Test files:** {et.test_count}")
            if et.has_unit_tests:
                lines.append("- **Unit tests:** yes")
            if et.has_integration_tests:
                lines.append("- **Integration tests:** yes")
            if et.test_dirs:
                lines.append(f"- **Test directories:** {', '.join(f'`{d}`' for d in et.test_dirs[:3])}")
            lines.append("")
        sections.append("\n".join(lines))

    # Layer 7: Business Rules
    br = analysis.business_rules
    has_rules = br.warnings or br.gotchas or br.webhooks or br.cron_jobs
    if has_rules:
        lines = ["## Business Rules & Gotchas", ""]

        if br.gotchas:
            lines.append("### Known Gotchas")
            lines.append("")
            for g in br.gotchas:
                lines.append(f"- **{g['category'].upper()}** in `{g['file']}`: {g['text']}")
            lines.append("")

        if br.warnings:
            lines.append("### Important Rules")
            lines.append("")
            for w in br.warnings:
                lines.append(f"- `{w['file']}`: {w['text']}")
            lines.append("")

        if br.webhooks:
            lines.append("### Webhooks")
            lines.append("")
            for wh in br.webhooks:
                lines.append(f"- `{wh['path']}` → `{wh['file']}`")
            lines.append("")
            lines.append("> Webhook handlers MUST be idempotent.")
            lines.append("")

        if br.cron_jobs:
            lines.append("### Scheduled Jobs")
            lines.append("")
            for cj in br.cron_jobs:
                lines.append(f"- {cj['description']} (`{cj['file']}`)")
            lines.append("")

        if br.feature_flags:
            lines.append("### Feature Flags")
            lines.append("")
            lines.append(f"Active flags: {', '.join(f'`{f}`' for f in br.feature_flags)}")
            lines.append("")

        sections.append("\n".join(lines))

    # TODOs (compact)
    if analysis.business_rules.todos:
        lines = ["## Active TODOs", ""]
        for t in analysis.business_rules.todos[:10]:
            lines.append(f"- `{t['file']}:{t['line']}` — {t['text']}")
        if len(analysis.business_rules.todos) > 10:
            lines.append(f"\n_...and {len(analysis.business_rules.todos) - 10} more_")
        lines.append("")
        sections.append("\n".join(lines))

    return "\n".join(sections)
