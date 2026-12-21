"""
indexer/business_role.py — Auto-detect business role from indexed code.

Scans routes, controllers, components, page structures, user role checks,
and auth guards to determine:
  - What the project does (purpose)
  - Who uses it (user types)
  - What it's NOT for (boundaries)
  - Beneficiary signals (keywords that indicate this project)

Stored as a section in CLAUDE.md. Used by classifier and analysis
to route tasks to the correct project.
"""

import re
from pathlib import Path

from security.secret_redactor import redacted_output

# ── Heuristic signals per role ───────────────────────────────────────────

_ADMIN_SIGNALS = {
    "paths": [
        "/admin", "/dashboard", "/management", "/reports", "/analytics",
        "/settings", "/configuration", "/users", "/roles", "/permissions",
        "/audit", "/logs", "/monitoring", "/supervisor", "/oversight",
    ],
    "components": [
        "dashboard", "admin-panel", "report", "analytics", "management",
        "user-management", "role-management", "settings-page", "audit-log",
        "data-table", "chart", "statistics", "kpi", "metric",
    ],
    "keywords": [
        "admin", "manager", "supervisor", "administrator", "moderator",
        "oversight", "report", "analytics", "dashboard", "filter",
        "aggregate", "summary", "statistic", "export", "bulk",
        "decision", "team", "organization", "tenant",
    ],
}

_PARTICIPANT_SIGNALS = {
    "paths": [
        "/course", "/learn", "/my-courses", "/progress", "/certificate",
        "/profile", "/enrollment", "/assignment", "/quiz", "/exam",
        "/lesson", "/module", "/training", "/review", "/rate",
        "/student", "/participant", "/learner",
    ],
    "components": [
        "course-view", "lesson-player", "progress-bar", "certificate",
        "enrollment", "my-courses", "quiz", "assignment", "review",
        "rating", "profile", "student", "participant",
    ],
    "keywords": [
        "student", "participant", "learner", "enroll", "course",
        "lesson", "progress", "certificate", "my ", "profile",
        "submit", "take", "watch", "complete",
    ],
}

_PUBLIC_SIGNALS = {
    "paths": [
        "/landing", "/home", "/about", "/contact", "/pricing",
        "/features", "/blog", "/faq", "/terms", "/privacy",
        "/signup", "/register", "/login",
    ],
    "components": [
        "landing", "hero", "pricing", "features", "testimonials",
        "footer", "navbar", "header", "public", "marketing",
    ],
    "keywords": [
        "landing", "marketing", "public", "website", "seo",
        "visitor", "prospect", "signup", "register",
    ],
}

_API_SIGNALS = {
    "paths": [
        "/api/", "/v1/", "/v2/", "/graphql", "/webhook",
    ],
    "components": [
        "controller", "service", "repository", "middleware",
        "handler", "resolver", "model", "entity", "migration",
        "dto", "schema", "validator",
    ],
    "keywords": [
        "endpoint", "api", "backend", "server", "database",
        "model", "migration", "query", "crud", "rest",
    ],
}

_B2B_SIGNALS = {
    "paths": [
        "/company", "/organization", "/tenant", "/subscription",
        "/billing", "/invoice", "/plan", "/license",
    ],
    "components": [
        "company", "organization", "tenant", "subscription",
        "billing", "invoice", "multi-tenant",
    ],
    "keywords": [
        "b2b", "tenant", "company", "organization", "enterprise",
        "subscription", "billing", "invoice", "license",
    ],
}


def detect_business_role(files: list[dict], project_name: str = "") -> dict:
    """
    Analyze indexed files to determine the project's business role using LLM.

    Extracts key signals (routes, page names, auth patterns, domain URLs)
    and asks the LLM to determine purpose, user types, and boundaries.
    One call per project per re-index — negligible cost.
    """
    all_paths = [f.get("path", "").lower() for f in files]

    # ── Build a compact snapshot for the LLM ──

    # Top-level directories
    _dirs = set()
    for p in all_paths[:500]:
        parts = p.split("/")
        if len(parts) > 1:
            _dirs.add(parts[0])
        if len(parts) > 2:
            _dirs.add(f"{parts[0]}/{parts[1]}")
    _dir_list = sorted(_dirs)[:30]

    # Route/page files (most informative for business role)
    _route_files = [p for p in all_paths if any(
        sig in p for sig in ("routing", "routes", "router", "urls.py", "controller",
                              "page.tsx", "page.ts", "views/", "/pages/")
    )][:20]

    # Auth/guard files
    _auth_files = [p for p in all_paths if any(
        sig in p for sig in ("auth", "guard", "permission", "role", "login", "middleware")
    )][:10]

    # Config files (framework detection)
    _config_files = [p for p in all_paths if any(
        sig in p for sig in ("angular.json", "next.config", "vite.config", "package.json",
                              ".csproj", ".sln", "manage.py", "go.mod", "cargo.toml",
                              "pom.xml", "build.gradle", "tsconfig", "webpack")
    )][:10]

    # Domain URLs from content
    _domains = set()
    for f in files[:100]:
        content = f.get("content", "")
        for m in re.findall(r'https?://([a-zA-Z0-9][-a-zA-Z0-9.]*\.[a-z]{2,})', content):
            if not any(ext in m for ext in ("github.com", "npmjs.com", "googleapis.com",
                                             "amazonaws.com", "cloudflare.com", "localhost")):
                _domains.add(m)
    _domain_list = sorted(_domains)[:5]

    # Count UI vs backend files for clear signal
    _ui_count = sum(1 for p in all_paths if any(
        ext in p for ext in (".html", ".tsx", ".jsx", ".vue", ".svelte", ".component.ts", ".component.html")
    ))
    _backend_count = sum(1 for p in all_paths if any(
        ext in p for ext in ("views.py", "urls.py", "models.py", "serializers.py",
                              "controller", ".csproj", "service.cs", "handler.go")
    ))

    _snapshot = (
        f"Project name: {project_name}\n\n"
        f"Top directories:\n{chr(10).join('  ' + d for d in _dir_list)}\n\n"
        f"Route/page files:\n{chr(10).join('  ' + r for r in _route_files)}\n\n"
        f"Auth/guard files:\n{chr(10).join('  ' + a for a in _auth_files)}\n\n"
        f"Config files:\n{chr(10).join('  ' + c for c in _config_files)}\n\n"
        f"Domain URLs found: {', '.join(_domain_list) if _domain_list else 'none'}\n\n"
        f"Total files: {len(files)}\n"
        f"UI files (HTML/TSX/JSX/Vue/Component): {_ui_count}\n"
        f"Backend files (views/urls/models/controllers): {_backend_count}"
    )

    # ── Ask the LLM ──
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm

        _prompt = (
            "You are analyzing a software project to determine its business role.\n\n"
            f"## Project Snapshot\n\n{_snapshot}\n\n"
            "## Instructions\n\n"
            "Based on the project structure above, respond in EXACTLY this format:\n\n"
            "ROLE: <one of: admin, participant, public, api, b2b, mixed>\n"
            "PURPOSE: <one sentence describing what this project does>\n"
            "USERS: <semicolon-separated list of user types, format: Name - description; Name - description>\n"
            "NOT_FOR: <semicolon-separated list of user types who should NOT use this project>\n"
            "SIGNALS: <comma-separated keywords that indicate a task belongs to this project>\n\n"
            "Rules:\n"
            "- First determine: does this project render UI (HTML/components) or serve data (API/JSON)?\n"
            "- If it has NO templates, NO components, NO HTML rendering → it's 'api' or 'b2b'\n"
            "- If it has UI components (.tsx, .vue, .component.html, templates/) → it's 'admin', 'participant', or 'public'\n"
            "- 'admin' = frontend for managers/admins (dashboards, reports, settings)\n"
            "- 'participant' = frontend for end users (students, customers, learners)\n"
            "- 'public' = frontend for visitors (marketing, landing pages)\n"
            "- 'api' = backend that serves data to other apps, no user-facing UI\n"
            "- 'b2b' = backend with multi-tenant/organization business logic\n"
            "- 'mixed' = genuinely serves multiple roles (rare)\n"
            "- USERS should describe who benefits from the project, not its internal code structure\n"
        )

        _br_model, _ = _get_litellm_model("classification")
        _raw = quick_llm(
            messages=[{"role": "user", "content": _prompt}],
            task_type="classification", max_tokens=model_out_limit(_br_model),
        )

        if _raw:
            return _parse_llm_role(_raw, project_name)
    except Exception as _llm_err:
        print(f"[business_role] LLM detection failed, using fallback: {_llm_err}", flush=True)

    # ── Fallback: simple name-based detection ──
    return _fallback_detect(project_name)


def _parse_llm_role(raw: str, project_name: str) -> dict:
    """Parse the structured LLM response into a role dict."""
    lines = raw.strip().split("\n")
    parsed = {}
    for line in lines:
        line = line.strip()
        if ":" in line:
            key, _, val = line.partition(":")
            parsed[key.strip().upper()] = val.strip()

    detected_role = parsed.get("ROLE", "unknown").lower().strip()
    if detected_role not in ("admin", "participant", "public", "api", "b2b", "mixed"):
        detected_role = "unknown"

    purpose = parsed.get("PURPOSE", f"Project: {project_name}")

    user_types = []
    for u in parsed.get("USERS", "").split(";"):
        u = u.strip()
        if not u:
            continue
        if " - " in u:
            name, desc = u.split(" - ", 1)
        elif " — " in u:
            name, desc = u.split(" — ", 1)
        elif "(" in u and ")" in u:
            name = u[:u.index("(")].strip()
            desc = u[u.index("(") + 1:u.index(")")].strip()
        else:
            name, desc = u, ""
        user_types.append({"name": name.strip(), "description": desc.strip()})

    not_for = [n.strip() for n in parsed.get("NOT_FOR", "").split(";") if n.strip()]
    signals = [s.strip().lower() for s in parsed.get("SIGNALS", "").split(",") if s.strip()]

    return {
        "purpose": purpose,
        "user_types": user_types,
        "not_for": not_for,
        "beneficiary_signals": signals[:15],
        "detected_role": detected_role,
        "confidence_scores": {"llm": 1.0},
    }


def _fallback_detect(project_name: str) -> dict:
    """Simple name-based fallback when LLM is unavailable."""
    name_lower = project_name.lower()
    _name_role_map = {
        "admin": ["admin", "panel", "dashboard", "management", "backoffice"],
        "participant": ["student", "portal", "learner", "app", "participant", "study"],
        "public": ["website", "web", "site", "landing", "marketing", "homepage"],
        "api": ["api", "backend", "server", "core"],
        "b2b": ["b2b", "enterprise", "saas"],
    }

    detected_role = "unknown"
    for role, hints in _name_role_map.items():
        if any(h in name_lower for h in hints):
            detected_role = role
            break

    return _build_role_result(detected_role, {detected_role: 100}, project_name)


def _build_role_result(detected_role: str, scores: dict, project_name: str) -> dict:
    """Build the structured business role result."""

    _ROLE_DEFINITIONS = {
        "admin": {
            "purpose": "Management dashboard for administrators and decision makers",
            "user_types": [
                {"name": "Admin", "description": "Manages users, settings, permissions, system configuration"},
                {"name": "Manager/Decision Maker", "description": "Views reports, analytics, KPIs, makes data-driven decisions"},
                {"name": "Team Lead/Supervisor", "description": "Monitors team performance, reviews work, approves actions"},
            ],
            "not_for": ["Students", "Participants", "Public visitors", "Learners"],
            "beneficiary_signals": [
                "report", "analytics", "dashboard", "filter", "sort", "aggregate",
                "statistics", "KPI", "decision maker", "admin", "management",
                "team", "overview", "export", "bulk", "configuration",
            ],
        },
        "participant": {
            "purpose": "Participant-facing application for end users",
            "user_types": [
                {"name": "Student/Participant", "description": "Views content, submits work, tracks own progress"},
                {"name": "Instructor", "description": "Creates and manages own content (if applicable)"},
            ],
            "not_for": ["Admins", "Managers", "Decision makers", "System administrators"],
            "beneficiary_signals": [
                "student", "participant", "learner", "my course", "my progress",
                "enroll", "submit", "watch", "complete", "certificate", "profile",
            ],
        },
        "public": {
            "purpose": "Public-facing website for marketing and acquisition",
            "user_types": [
                {"name": "Visitor", "description": "Browses information, explores features"},
                {"name": "Prospect", "description": "Signs up, registers, starts onboarding"},
            ],
            "not_for": ["Authenticated users", "Admins", "Participants (post-login)"],
            "beneficiary_signals": [
                "landing", "marketing", "public", "SEO", "signup", "register",
                "pricing", "features", "testimonial", "visitor",
            ],
        },
        "api": {
            "purpose": "Backend API providing data and business logic to all frontends",
            "user_types": [
                {"name": "All frontend apps", "description": "Serves data to admin panel, student portal, website, mobile apps"},
            ],
            "not_for": ["Direct end-user interaction (no UI)"],
            "beneficiary_signals": [
                "endpoint", "API", "backend", "database", "model", "service",
                "controller", "migration", "query", "REST",
            ],
        },
        "b2b": {
            "purpose": "B2B service layer for multi-tenant business operations",
            "user_types": [
                {"name": "Organization Admin", "description": "Manages company account, users, subscriptions"},
                {"name": "B2B Customer", "description": "Uses organization-scoped features"},
            ],
            "not_for": ["Individual consumers", "Public visitors"],
            "beneficiary_signals": [
                "company", "organization", "tenant", "subscription", "billing",
                "enterprise", "B2B", "license",
            ],
        },
        "unknown": {
            "purpose": f"Project: {project_name}",
            "user_types": [],
            "not_for": [],
            "beneficiary_signals": [],
        },
    }

    role_def = _ROLE_DEFINITIONS.get(detected_role, _ROLE_DEFINITIONS["unknown"])

    return {
        "purpose": role_def["purpose"],
        "user_types": role_def["user_types"],
        "not_for": role_def["not_for"],
        "beneficiary_signals": role_def["beneficiary_signals"],
        "detected_role": detected_role,
        "confidence_scores": scores,
    }


def format_business_role_section(role: dict) -> str:
    """Format business role as a markdown section for CLAUDE.md."""
    lines = ["\n## Business Role\n"]
    lines.append(f"**Purpose:** {role['purpose']}\n")

    if role["user_types"]:
        lines.append("**Users:**")
        for ut in role["user_types"]:
            lines.append(f"  - {ut['name']} \u2014 {ut['description']}")
        lines.append("")

    if role["not_for"]:
        lines.append(f"**NOT for:** {', '.join(role['not_for'])}")
        lines.append("")

    if role["beneficiary_signals"]:
        lines.append(f"**Beneficiary signals:** {', '.join(role['beneficiary_signals'][:15])}")
        lines.append("")

    return "\n".join(lines)


@redacted_output
def enhance_claude_md_with_role(claude_md: str, role: dict) -> str:
    """Inject business role section into an existing CLAUDE.md after the header."""
    role_section = format_business_role_section(role)

    # Find insertion point — after the first header block (--- frontmatter ---)
    # or after the first # heading
    _fm_end = claude_md.find("---", claude_md.find("---") + 3)
    if _fm_end > 0:
        # Insert after frontmatter
        insert_at = claude_md.find("\n", _fm_end) + 1
    else:
        # Insert after first heading
        first_nl = claude_md.find("\n")
        insert_at = first_nl + 1 if first_nl > 0 else 0

    # Skip past the first # line and the stats line
    while insert_at < len(claude_md) and claude_md[insert_at] in ("\n", "#", "*"):
        next_nl = claude_md.find("\n", insert_at)
        if next_nl < 0:
            break
        insert_at = next_nl + 1

    return claude_md[:insert_at] + role_section + "\n" + claude_md[insert_at:]
