"""
context_builder.py - Generates CLAUDE.md and README.md automatically after indexing
"""
import os
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import re as _re

from security.secret_redactor import redacted_output

DATA_PATH  = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
DATABASE_URL = os.getenv("DATABASE_URL")
SQUAD_HOME = Path(os.path.expanduser("~/.squadcode"))
PROJ_PATH  = SQUAD_HOME / "projects"

# Domains to NEVER auto-detect (common external services)
_EXTERNAL_DOMAINS = frozenset({
    "github.com", "gitlab.com", "bitbucket.org", "stackoverflow.com",
    "npmjs.com", "nuget.org", "pypi.org", "maven.org", "rubygems.org",
    "google.com", "googleapis.com", "cloudflare.com", "amazonaws.com",
    "azure.com", "microsoft.com", "apple.com", "facebook.com", "meta.com",
    "sentry.io", "grafana.com", "datadog.com", "newrelic.com",
    "stripe.com", "paypal.com", "braintreegateway.com",
    "auth0.com", "okta.com", "firebase.com", "firebaseio.com",
    "docker.com", "docker.io", "hub.docker.com",
    "vercel.app", "netlify.app", "herokuapp.com", "railway.app",
    "localhost", "127.0.0.1", "0.0.0.0", "example.com",
    "w3.org", "schema.org", "json-schema.org",
    "cdn.jsdelivr.net", "unpkg.com", "cdnjs.cloudflare.com",
    "fonts.googleapis.com", "fonts.gstatic.com",
    # Payment/integration providers (appear in docs, not owned by project)
    "tamara.co", "tabby.ai", "checkout.com", "moyasar.com",
    "twilio.com", "sendgrid.com", "mailgun.com", "postmark.com",
    "algolia.com", "elastic.co", "meilisearch.com",
    "cloudinary.com", "imgix.com", "uploadcare.com",
})


def _auto_detect_domains(claude_md_content: str) -> list[str]:
    """
    Extract likely project domain URLs from CLAUDE.md content.
    Only returns domains that look like the project's own URLs — never external services.
    """
    # Find all URLs in the content
    urls = _re.findall(r'https?://([a-zA-Z0-9][-a-zA-Z0-9.]*\.[a-z]{2,})', claude_md_content)
    if not urls:
        return []

    candidates = set()
    for domain in urls:
        domain = domain.lower().strip(".")
        # Skip external/common domains
        if any(domain == ext or domain.endswith("." + ext) for ext in _EXTERNAL_DOMAINS):
            continue
        # Skip IP addresses
        if _re.match(r'^\d+\.\d+\.\d+\.\d+$', domain):
            continue
        # Skip very short domains (likely false positives)
        if len(domain) < 5:
            continue
        candidates.add(domain)

    # Deduplicate and limit to 5 most likely
    return sorted(candidates)[:5]


EXT_LANG = {
    ".ts": "TypeScript", ".tsx": "React/TypeScript", ".js": "JavaScript",
    ".jsx": "React/JavaScript", ".vue": "Vue", ".py": "Python",
    ".cs": "C#", ".java": "Java", ".html": "HTML", ".scss": "SCSS/CSS",
    ".css": "CSS", ".dart": "Dart", ".go": "Go", ".rb": "Ruby",
    ".php": "PHP", ".swift": "Swift", ".kt": "Kotlin",
}

KEY_FILES = [
    # entry points
    "Program.cs", "Startup.cs", "main.py", "app.py", "index.ts", "index.js",
    "server.ts", "server.js", "main.ts", "app.ts",
    # configs
    "package.json", "requirements.txt", "Dockerfile", "docker-compose.yml",
    "angular.json", "tsconfig.json", "appsettings.json", "appsettings.Development.json",
    ".env.example", "next.config.ts", "next.config.js", "vite.config.ts",
    # CI
    ".github/workflows",
]


def _detect_stack(file_paths: list[str]) -> dict:
    """Detects technologies and structure from file paths"""
    ext_count: dict = {}
    dirs: dict = {}
    key_found = []

    for fp in file_paths:
        # count extensions
        if "." in fp:
            ext = "." + fp.rsplit(".", 1)[-1].lower()
            lang = EXT_LANG.get(ext)
            if lang:
                ext_count[lang] = ext_count.get(lang, 0) + 1

        # count top-level dirs
        parts = fp.split("/")
        if len(parts) > 1:
            top = parts[0]
            dirs[top] = dirs.get(top, 0) + 1

        # find key files
        fname = fp.split("/")[-1]
        fpath = fp
        for kf in KEY_FILES:
            if fname == kf or fpath.startswith(kf):
                if kf not in key_found:
                    key_found.append(fp)

    langs = sorted(ext_count, key=lambda l: -ext_count[l])
    top_dirs = sorted(dirs, key=lambda d: -dirs[d])[:8]
    return {"languages": langs, "top_dirs": top_dirs, "key_files": key_found[:10]}


def _detect_framework(langs: list[str], file_paths: list[str]) -> str:
    """Guesses framework from files"""
    paths_str = " ".join(file_paths)
    if "angular.json" in paths_str:
        return "Angular"
    if "next.config" in paths_str:
        return "Next.js"
    if "vite.config" in paths_str:
        return "Vite/React"
    if any("app/Http/Controllers" in p for p in file_paths):
        return "Laravel"
    if any("Controllers" in p and ".cs" in p for p in file_paths):
        return "ASP.NET Core"
    if any("views.py" in p or "urls.py" in p for p in file_paths):
        return "Django"
    if any("routes.py" in p or "app.py" in p for p in file_paths):
        return "Flask/FastAPI"
    if "TypeScript" in langs or "React/TypeScript" in langs:
        return "TypeScript/React"
    if "Python" in langs:
        return "Python"
    if "C#" in langs:
        return ".NET"
    return ", ".join(langs[:2]) if langs else "Unknown"


def build_claude_md(project_id: str, project: dict) -> str:
    """Builds CLAUDE.md content from indexing data"""
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT file_path, repo_name FROM code_index WHERE project_id=%s LIMIT 2000",
                (project_id,)
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT repo_name, full_repo, indexed_at, file_count FROM index_meta WHERE project_id=%s",
                (project_id,)
            )
            meta_rows = cur.fetchall()
    except Exception as e:
        print(f"[context_builder] DB error: {e}")
        return ""

    if not rows:
        return ""

    # Group by repo
    by_repo: dict = {}
    for row in rows:
        by_repo.setdefault(row["repo_name"], []).append(row["file_path"])

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = [
        f"# {project.get('name', project_id)} — Claude Context",
        "",
        f"> Auto-generated by Squad on {now} from {len(rows)} indexed files.",
        "",
        "## Project Overview",
        "",
        f"**Name:** {project.get('name', project_id)}  ",
        f"**ID:** `{project_id}`  ",
        f"**Created:** {project.get('created_at', now)}",
        "",
        "## Repositories",
        "",
    ]

    meta_map = {r["repo_name"]: {"full_repo": r["full_repo"], "indexed_at": r["indexed_at"], "file_count": r["file_count"]} for r in meta_rows}

    for repo_name, file_paths in by_repo.items():
        meta = meta_map.get(repo_name, {})
        full_repo = meta.get("full_repo") or project.get("repos", {}).get(repo_name, "")
        stack = _detect_stack(file_paths)
        framework = _detect_framework(stack["languages"], file_paths)

        lines += [
            f"### `{repo_name}` — [{full_repo}](https://github.com/{full_repo})",
            "",
            f"- **Files:** {len(file_paths)}",
            f"- **Framework:** {framework}",
            f"- **Languages:** {', '.join(stack['languages'][:4]) or 'N/A'}",
            "",
        ]

        if stack["top_dirs"]:
            lines.append("**Top directories:**")
            for d in stack["top_dirs"][:6]:
                cnt = sum(1 for p in file_paths if p.startswith(d + "/"))
                lines.append(f"- `{d}/` ({cnt} files)")
            lines.append("")

        if stack["key_files"]:
            lines.append("**Key files:**")
            for kf in stack["key_files"][:8]:
                lines.append(f"- `{kf}`")
            lines.append("")

    lines += [
        "## Architecture",
        "",
    ]

    # Summarize overall architecture
    all_paths = [fp for fps in by_repo.values() for fp in fps]
    all_stack = _detect_stack(all_paths)
    if all_stack["languages"]:
        lines.append(f"**Stack:** {', '.join(all_stack['languages'][:5])}")
        lines.append("")

    lines += [
        "## Key Conventions",
        "",
        "_Update this section as you discover patterns in the codebase._",
        "",
        "## Notes for AI",
        "",
        "- Always check `specs/` before starting a task — it may already exist",
        "- Always search codebase before reading individual files",
        "- Follow existing patterns (language, naming, structure)",
        "- **Search index is available** — use `search_codebase` before reading files",
        "",
    ]

    return "\n".join(lines)


@redacted_output
def build_readme_md(project_id: str, project: dict) -> str:
    """Builds README.md from project data"""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    repos = project.get("repos", {})
    name = project.get("name", project_id)

    lines = [
        f"# {name}",
        "",
        f"**Squad Project** | Updated: {now}",
        "",
        "## Repositories",
        "",
    ]

    for alias, full_repo in repos.items():
        lines.append(f"- **{alias}** → [{full_repo}](https://github.com/{full_repo})")

    lines += [
        "",
        "## Specs",
        "",
        "See `specs/` directory for task history and specifications.",
        "",
        "## Quick Links",
        "",
        "- `CLAUDE.md` — AI context (auto-updated after indexing)",
        "- `AGENTS.md` — Agent instructions",
        "- `specs/` — Task archive",
        "- `repos/` — Per-repo analysis files",
        "",
    ]

    return "\n".join(lines)


def build_agents_md(project_id: str, project: dict) -> str:
    """Builds AGENTS.md with agent instructions for this project"""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    repos = project.get("repos", {})
    name = project.get("name", project_id)
    repo_count = len(repos)

    lines = [
        f"# {name} — Agent Instructions",
        "",
        f"> Auto-generated by Squad on {now}. Instructions for AI agents working on this project.",
        "",
        "## Before Starting Any Task",
        "",
        "1. Read this file for project-specific instructions",
        "2. Read `CLAUDE.md` for codebase context and architecture",
        "3. Check `specs/` for existing task specifications",
        "4. Search codebase before reading individual files",
        "",
        "## Project Overview",
        "",
        f"- **Name:** {name}",
        f"- **ID:** `{project_id}`",
        f"- **Repositories:** {repo_count}",
        "",
        "## Repositories",
        "",
    ]

    for alias, full_repo in repos.items():
        if isinstance(full_repo, dict):
            repo_url = full_repo.get("url", "")
        else:
            repo_url = str(full_repo)
        lines.append(f"- **{alias}**: `{repo_url}`")

    lines += [
        "",
        "## Code Search",
        "",
        "This project has been indexed. Use `search_codebase` tool to find:",
        "- Function definitions",
        "- Class implementations",
        "- Configuration files",
        "- API endpoints",
        "",
        "## Approval Requirements",
        "",
        "High-risk actions require human approval:",
        "- Creating or merging pull requests",
        "- Editing production configuration",
        "- Database migrations or schema changes",
        "- Security-related changes",
        "- Deleting files or data",
        "",
        "## Communication Guidelines",
        "",
        "- Be concise in messages",
        "- Summarize findings before asking for confirmation",
        "- Use bullet points for lists of changes",
        "- Show file paths with line numbers when referencing code",
        "",
        "## Notes",
        "",
        "_Add project-specific agent instructions here as you discover patterns._",
        "",
    ]

    return "\n".join(lines)


def update_project_context_files(project_id: str, project: dict) -> dict:
    """
    Updates CLAUDE.md, README.md, and AGENTS.md after indexing.
    Called from _do_index after successful indexing.
    """
    # Use tenant-aware path
    tenant_id = project.get("tenant_id")
    if tenant_id:
        from workspace.project_init import get_project_path
        proj_dir = get_project_path(project_id, tenant_id)
    else:
        proj_dir = PROJ_PATH / project_id
    proj_dir.mkdir(parents=True, exist_ok=True)
    print(f"[context] Writing project files to: {proj_dir}")

    updated = []
    claude_content = ""  # Defined before try block — used by domain auto-detect below
    from indexer import vibe_stamp as _vstamp  # which indexed commit each file describes
    _vshas = _vstamp.current_shas(project_id)

    # Update CLAUDE.md — Enhanced vibe generation + business role
    try:
        from indexer.vibe_generator import generate_claude_md
        claude_content = generate_claude_md(project_id, project)
        if claude_content:
            # Inject business role analysis
            try:
                from indexer.business_role import (
                    detect_business_role,
                    enhance_claude_md_with_role,
                )
                _indexed_files = []
                try:
                    import db as _br_db
                    with _br_db.get_cursor() as _br_cur:
                        _br_cur.execute(
                            "SELECT file_path AS path, LEFT(content, 500) AS content FROM code_index WHERE project_id = %s LIMIT 300",
                            (project_id,),
                        )
                        _indexed_files = [dict(r) for r in _br_cur.fetchall()]
                except Exception:
                    pass
                if _indexed_files:
                    _role = detect_business_role(_indexed_files, project.get("name", project_id))
                    claude_content = enhance_claude_md_with_role(claude_content, _role)
                    print(f"[context] Business role for {project_id}: {_role['detected_role']} (purpose: {_role['purpose'][:60]})", flush=True)
            except Exception as _br_err:
                print(f"[context] Business role detection failed (non-blocking): {_br_err}", flush=True)

            claude_content = _vstamp.apply(claude_content, _vshas)
            (proj_dir / "CLAUDE.md").write_text(claude_content, encoding="utf-8")
            if tenant_id:
                from workspace.store import write_file as store_write
                store_write(tenant_id, "project", project_id, "CLAUDE.md", claude_content)
            updated.append("CLAUDE.md")
            print(f"[context] Updated CLAUDE.md for {project_id}")
    except Exception as e:
        print(f"[context] CLAUDE.md update failed for {project_id}: {e}")
        import traceback
        traceback.print_exc()

    # Update SKILLS.md — a per-project skill generated FROM the customer's indexed
    # codebase (trigger conditions, decision tree, real endpoints/models, failure
    # patterns for the detected stack). Read back into every build via
    # _load_project_vibe_context, so a project outside the 5 static frameworks
    # still gets project-specific guidance. Best-effort; never blocks indexing.
    try:
        from indexer.skill_generator import generate_skill_md
        skills_content = generate_skill_md(project_id, project)
        if skills_content and len(skills_content.strip()) > 40:
            skills_content = _vstamp.apply(skills_content, _vshas)
            (proj_dir / "SKILLS.md").write_text(skills_content, encoding="utf-8")
            if tenant_id:
                from workspace.store import write_file as store_write
                store_write(tenant_id, "project", project_id, "SKILLS.md", skills_content)
            updated.append("SKILLS.md")
            print(f"[context] Updated SKILLS.md for {project_id}")
    except Exception as _sk_err:
        print(f"[context] SKILLS.md update failed (non-blocking): {_sk_err}", flush=True)

    # Auto-detect domain URLs from CLAUDE.md (only if project has none configured)
    try:
        import db as _dd_db
        _proj_row = _dd_db.get_by_id("projects", project_id)
        _existing_domains = _proj_row.get("domain_urls") or [] if _proj_row else []
        if not _existing_domains and claude_content:
            _detected = _auto_detect_domains(claude_content)
            if _detected:
                _dd_db.update("projects", project_id, {"domain_urls": _detected})
                print(f"[context] Auto-detected domains for {project_id}: {_detected}", flush=True)
    except Exception as _dd_err:
        print(f"[context] Domain auto-detect failed (non-blocking): {_dd_err}", flush=True)

    # Update README.md
    try:
        readme_content = build_readme_md(project_id, project)
        if readme_content:
            (proj_dir / "README.md").write_text(readme_content, encoding="utf-8")
            if tenant_id:
                from workspace.store import write_file as store_write
                store_write(tenant_id, "project", project_id, "README.md", readme_content)
            updated.append("README.md")
            print(f"[context] Updated README.md for {project_id}")
    except Exception as e:
        print(f"[context] README.md update failed for {project_id}: {e}")

    # Update AGENTS.md — Enhanced vibe generation
    try:
        from indexer.vibe_generator import generate_agents_md
        agents_content = generate_agents_md(project_id, project)
        if agents_content:
            agents_content = _vstamp.apply(agents_content, _vshas)
            (proj_dir / "AGENTS.md").write_text(agents_content, encoding="utf-8")
            if tenant_id:
                from workspace.store import write_file as store_write
                store_write(tenant_id, "project", project_id, "AGENTS.md", agents_content)
            updated.append("AGENTS.md")
            print(f"[context] Updated AGENTS.md for {project_id}")
    except Exception as e:
        print(f"[context] AGENTS.md update failed for {project_id}: {e}")
        import traceback
        traceback.print_exc()

    # DESIGN.md — built from the repo CLONE at the indexed commit (2026-10-30: the old
    # extractor scanned proj_dir, which never holds code → always empty). Front-end
    # repos only; no clone here (agent container) → the stored file stays.
    for _d in __import__("indexer.design_md", fromlist=["_"]).build_for_project(project_id, project):
        if _d.get("status") == "built":
            updated.append("DESIGN.md")

    # Update SKILLS.md — Advanced skill generation
    try:
        from indexer.skill_generator import generate_skill_md

        # Get learned patterns if tenant exists
        learned_patterns = []
        anti_patterns = []
        if tenant_id:
            try:
                from memory.tenant_learner import get_learner
                learner = get_learner(tenant_id)
                skills = learner.get_skills()
                for skill in skills:
                    if skill.confidence >= 0.5:
                        if skill.type == "pattern":
                            learned_patterns.append(f"[{skill.confidence:.0%}] {skill.summary}")
                        elif skill.type == "anti-pattern":
                            anti_patterns.append(skill.summary)
            except Exception:
                pass

        skills_content = generate_skill_md(
            project_id=project_id,
            project=project,
            learned_patterns=learned_patterns,
            anti_patterns=anti_patterns,
        )
        if skills_content:
            skills_content = _vstamp.apply(skills_content, _vshas)
            (proj_dir / "SKILLS.md").write_text(skills_content, encoding="utf-8")
            if tenant_id:
                from workspace.store import write_file as store_write
                store_write(tenant_id, "project", project_id, "SKILLS.md", skills_content)
            updated.append("SKILLS.md")
            print(f"[context] Updated SKILLS.md for {project_id}")
    except Exception as e:
        print(f"[context] SKILLS.md update failed for {project_id}: {e}")
        import traceback
        traceback.print_exc()

    return {"updated": updated}
