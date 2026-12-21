"""
autofix.py — Workspace self-healing and repair

Automatically fixes:
1. Missing or corrupted index
2. Missing or outdated context files (CLAUDE.md, AGENTS.md, SKILLS.md)
3. Stale workspace aggregations
4. Broken repo references
"""

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from identity.github_token import get_github_token
from identity.resolver import load_json


@dataclass
class FixResult:
    """Result of an autofix operation."""
    component: str
    status: str  # "fixed", "skipped", "failed"
    message: str
    details: dict = field(default_factory=dict)


@dataclass
class WorkspaceHealth:
    """Health check results for a workspace."""
    workspace_id: str
    tenant_id: Optional[str]
    healthy: bool
    issues: list[str]
    fixes_applied: list[FixResult]
    checked_at: str


class WorkspaceAutofix:
    """
    Self-healing system for workspaces.
    Detects and fixes common issues.
    """

    def __init__(self, workspace_id: str, tenant_id: str = None):
        self.workspace_id = workspace_id
        self.tenant_id = tenant_id
        self.issues = []
        self.fixes = []

    def _get_effective_tenant_id(self) -> str:
        """Get tenant_id from workspace or from projects."""
        if self.tenant_id:
            return self.tenant_id

        # Try to get from workspace
        workspaces = load_json("workspaces")
        ws = workspaces.get(self.workspace_id, {})
        if ws.get("tenant_id"):
            return ws.get("tenant_id")

        # Try to get from first project in workspace
        projects = load_json("projects")
        for pid, p in projects.items():
            if p.get("workspace_id") == self.workspace_id and p.get("tenant_id"):
                return p.get("tenant_id")

        return None

    def _get_workspace_path(self) -> Path:
        effective_tenant = self._get_effective_tenant_id()
        if effective_tenant:
            from workspace.project_init import get_tenant_base
            return get_tenant_base(effective_tenant) / "workspaces" / self.workspace_id
        else:
            return Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "workspaces" / self.workspace_id

    def _get_projects(self) -> dict:
        """Get all projects in this workspace. Fresh every call — no stale cache."""
        from identity.resolver import invalidate_cache
        invalidate_cache("load_json:projects")
        projects = load_json("projects")
        return {pid: p for pid, p in projects.items()
                if p.get("workspace_id") == self.workspace_id}

    # ── Health Checks ────────────────────────────────────────────────────

    def check_workspace_files(self) -> list[str]:
        """Check if workspace context files exist and are valid. Read-only."""
        from workspace.store import file_exists as store_exists
        from workspace.store import read_file as store_read

        issues = []
        effective_tenant = self._get_effective_tenant_id()

        for fname in ["CLAUDE.md", "SKILLS.md", "AGENTS.md", "REASONING.md"]:
            if not store_exists(effective_tenant, "workspace", self.workspace_id, fname):
                issues.append(f"missing:{fname}")
            else:
                content = store_read(effective_tenant, "workspace", self.workspace_id, fname)
                if len(content) < 50:
                    issues.append(f"empty:{fname}")

        return issues

    def check_project_files(self) -> list[str]:
        """Check if project context files exist. Read-only."""
        from workspace.store import file_exists as store_exists
        from workspace.store import read_file as store_read

        issues = []
        projects = self._get_projects()
        effective_tenant = self._get_effective_tenant_id()

        for pid, proj in projects.items():
            # Check if at least one project file exists (proxy for folder existence)
            has_any = any(
                store_exists(effective_tenant, "project", pid, f)
                for f in ["CLAUDE.md", "README.md", "AGENTS.md"]
            )
            if not has_any:
                issues.append(f"missing:project_files:{pid}")
                continue

            for fname in ["CLAUDE.md", "README.md", "AGENTS.md"]:
                if not store_exists(effective_tenant, "project", pid, fname):
                    issues.append(f"missing:project_{fname.lower().replace('.md', '')}:{pid}")
                else:
                    content = store_read(effective_tenant, "project", pid, fname)
                    if len(content) < 50:
                        issues.append(f"empty:project_{fname.lower().replace('.md', '')}:{pid}")

        return issues

    def check_repo_index(self) -> list[str]:
        """Check if repos are properly indexed. Single DB query."""
        issues = []
        projects = self._get_projects()
        if not projects:
            return issues

        # Single query: get all indexed repos for all projects in this workspace
        try:
            import db as _db
            pids = list(projects.keys())
            with _db.get_cursor() as cur:
                cur.execute(
                    "SELECT project_id, repo_name, file_count FROM index_meta WHERE project_id = ANY(%s)",
                    (pids,)
                )
                indexed = {(r["project_id"], r["repo_name"]): r["file_count"] or 0 for r in cur.fetchall()}
        except Exception as e:
            issues.append(f"index_check_failed:db:{str(e)[:50]}")
            return issues

        for pid, proj in projects.items():
            for repo_name in proj.get("repos", {}).keys():
                files = indexed.get((pid, repo_name))
                if files is None:
                    issues.append(f"not_indexed:{pid}/{repo_name}")
                elif files == 0:
                    issues.append(f"empty_index:{pid}/{repo_name}")

        return issues

    def check_repo_files(self) -> list[str]:
        """Check if repo context files exist."""
        from workspace.store import file_exists as store_exists

        issues = []
        projects = self._get_projects()
        effective_tenant = self._get_effective_tenant_id()

        for pid, proj in projects.items():
            repos = proj.get("repos", {})
            for repo_name in repos.keys():
                if not store_exists(effective_tenant, "repo", pid, "CLAUDE.md", repo_name=repo_name):
                    issues.append(f"missing:repo_claude:{pid}/{repo_name}")

        return issues

    def run_health_check(self) -> WorkspaceHealth:
        """Run all health checks and return results."""
        all_issues = []
        all_issues.extend(self.check_workspace_files())
        all_issues.extend(self.check_project_files())
        all_issues.extend(self.check_repo_files())
        all_issues.extend(self.check_repo_index())

        self.issues = all_issues

        return WorkspaceHealth(
            workspace_id=self.workspace_id,
            tenant_id=self.tenant_id,
            healthy=len(all_issues) == 0,
            issues=all_issues,
            fixes_applied=[],
            checked_at=datetime.now(timezone.utc).isoformat()
        )

    # ── Fix Operations ───────────────────────────────────────────────────

    def fix_workspace_files(self) -> FixResult:
        """Regenerate workspace context files."""
        try:
            from workspace.workspace_updater import regenerate_workspace_files
            effective_tenant = self._get_effective_tenant_id()
            print(f"[autofix] Regenerating workspace files for {self.workspace_id}, tenant={effective_tenant}")
            result = regenerate_workspace_files(self.workspace_id, effective_tenant)

            # Update database status after successful generation
            try:
                from workspace.status import ContextFileStatus, update_context_file_status
                for fname in ["claude", "agents", "skills", "reasoning"]:
                    update_context_file_status("workspace", self.workspace_id, fname, ContextFileStatus.READY, effective_tenant)
                print("[autofix] Updated DB status for workspace files")
            except Exception as db_err:
                print(f"[autofix] DB status update warning: {db_err}")

            return FixResult(
                component="workspace_files",
                status="fixed",
                message="Regenerated workspace files",
                details=result
            )
        except Exception as e:
            print(f"[autofix] ERROR regenerating workspace files: {e}")
            # Mark as error in database
            try:
                from workspace.status import ContextFileStatus, update_context_file_status
                effective_tenant = self._get_effective_tenant_id()
                for fname in ["claude", "agents", "skills", "reasoning"]:
                    update_context_file_status("workspace", self.workspace_id, fname, ContextFileStatus.ERROR, effective_tenant)
            except Exception:
                pass
            return FixResult(
                component="workspace_files",
                status="failed",
                message=f"Failed to regenerate: {str(e)}"
            )

    def fix_project_folder(self, pid: str) -> FixResult:
        """Create missing project folder and files."""
        try:
            projects = load_json("projects")
            proj = projects.get(pid, {})
            proj_name = proj.get("name", pid)

            from workspace.project_init import init_project_workspace
            init_project_workspace(pid, proj_name, self.tenant_id)

            return FixResult(
                component=f"project:{pid}",
                status="fixed",
                message=f"Created project folder for {proj_name}"
            )
        except Exception as e:
            return FixResult(
                component=f"project:{pid}",
                status="failed",
                message=f"Failed: {str(e)}"
            )

    def fix_project_context_files(self, pid: str) -> FixResult:
        """Regenerate project context files (CLAUDE.md, README.md, AGENTS.md)."""
        try:
            projects = load_json("projects")
            proj = projects.get(pid, {})

            if not proj:
                return FixResult(
                    component=f"project_context:{pid}",
                    status="skipped",
                    message=f"Project {pid} not found"
                )

            from indexer.context_builder import update_project_context_files
            result = update_project_context_files(pid, proj)

            # Update database status after successful generation
            try:
                from workspace.status import ContextFileStatus, update_context_file_status
                for fname in result.get("updated", []):
                    file_key = fname.lower().replace(".md", "")
                    update_context_file_status("project", pid, file_key, ContextFileStatus.READY)
            except Exception as db_err:
                print(f"[autofix] DB status update warning: {db_err}")

            return FixResult(
                component=f"project_context:{pid}",
                status="fixed",
                message=f"Regenerated context files: {', '.join(result.get('updated', []))}",
                details=result
            )
        except Exception as e:
            return FixResult(
                component=f"project_context:{pid}",
                status="failed",
                message=f"Failed to regenerate: {str(e)}"
            )

    def fix_repo_index(self, pid: str, repo_name: str) -> FixResult:
        """Re-index a repository."""
        print(f"[autofix] Indexing repo {pid}/{repo_name}")
        try:
            projects = load_json("projects")
            proj = projects.get(pid, {})
            repos = proj.get("repos", {})
            repo_val = repos.get(repo_name, "")
            print(f"[autofix] Repo value: {repo_val}")

            # repos can be {"name": "org/repo"} or {"name": {"url": "...", "branch": "..."}}
            if isinstance(repo_val, dict):
                full_repo = repo_val.get("url", "").replace("https://github.com/", "").replace(".git", "")
                repo_branch = repo_val.get("branch")
            else:
                full_repo = str(repo_val).replace("https://github.com/", "").replace(".git", "")
                repo_branch = None

            if not full_repo:
                return FixResult(
                    component=f"index:{pid}/{repo_name}",
                    status="skipped",
                    message="No repo URL found"
                )

            # Get token from GitHub App or fallback to PAT
            token = None
            if self.tenant_id:
                try:
                    import asyncio

                    from api.github_app import get_token_for_tenant
                    loop = asyncio.new_event_loop()
                    # Pass full_repo to match the right installation for org repos
                    token = loop.run_until_complete(get_token_for_tenant(self.tenant_id, repo_full_name=full_repo))
                    loop.close()
                    print(f"[autofix] Got GitHub App token for tenant {self.tenant_id}, repo {full_repo}")
                except Exception as token_err:
                    print(f"[autofix] GitHub App token failed: {token_err}")
                    # Fall back to direct tenant lookup
                    tenants = load_json("tenants")
                    tenant = tenants.get(self.tenant_id, {})
                    token = tenant.get("github_token")

            if not token:
                token = get_github_token()  # noqa: empty-tenant-token

            if not token:
                return FixResult(
                    component=f"index:{pid}/{repo_name}",
                    status="failed",
                    message="No GitHub token available - connect GitHub App first"
                )

            # Mark repo as indexing in database
            try:
                from workspace.status import start_repo_indexing
                start_repo_indexing(pid, repo_name, full_repo)
            except Exception:
                pass

            print(f"[autofix] Using token: {'GitHub App' if 'ghs_' in str(token)[:10] else 'PAT/env'}")

            from indexer.scanner import index_repo
            result = index_repo(
                project_id=pid,
                repo_name=repo_name,
                full_repo=full_repo,
                token=token,
                branch=repo_branch
            )

            # Update database status after indexing
            try:
                from workspace.status import complete_repo_indexing
                files = result.get("files_indexed", 0)
                error = None if result.get("ok") else result.get("message", "Indexing failed")
                complete_repo_indexing(pid, repo_name, files, error=error)
            except Exception as db_err:
                print(f"[autofix] DB status update warning: {db_err}")

            return FixResult(
                component=f"index:{pid}/{repo_name}",
                status="fixed" if result.get("ok") else "failed",
                message=f"Indexed {result.get('files_indexed', 0)} files",
                details=result
            )
        except Exception as e:
            error_msg = str(e)
            # Check for permission errors
            if "403" in error_msg or "Forbidden" in error_msg:
                error_msg = "GitHub access denied - check token permissions for this repo"
            elif "404" in error_msg or "Not Found" in error_msg:
                error_msg = f"Repository not found: {full_repo}"
            elif "rate limit" in error_msg.lower():
                error_msg = "GitHub rate limit exceeded - try again later"

            # Mark as error in database
            try:
                from workspace.status import complete_repo_indexing
                complete_repo_indexing(pid, repo_name, 0, error=error_msg[:200])
            except Exception:
                pass
            return FixResult(
                component=f"index:{pid}/{repo_name}",
                status="failed",
                message=error_msg
            )

    def fix_repo_files(self, pid: str, repo_name: str) -> FixResult:
        """Regenerate repo context files with AI analysis."""
        print(f"[autofix] Fixing repo files for {pid}/{repo_name}")
        try:
            projects = load_json("projects")
            proj = projects.get(pid, {})
            repos = proj.get("repos", {})
            repo_val = repos.get(repo_name, "")
            print(f"[autofix] Repo value: {repo_val}")

            # repos can be {"name": "org/repo"} or {"name": {"url": "..."}}
            if isinstance(repo_val, dict):
                full_repo = repo_val.get("url", "").replace("https://github.com/", "").replace(".git", "")
            else:
                full_repo = str(repo_val).replace("https://github.com/", "").replace(".git", "")

            if not full_repo:
                return FixResult(
                    component=f"repo_files:{pid}/{repo_name}",
                    status="skipped",
                    message="No repo URL found"
                )

            # Get token from GitHub App or fallback to PAT
            token = None
            if self.tenant_id:
                # Try GitHub App first
                try:
                    import asyncio

                    from api.github_app import get_token_for_tenant
                    loop = asyncio.new_event_loop()
                    # Pass full_repo to match the right installation for org repos
                    token = loop.run_until_complete(get_token_for_tenant(self.tenant_id, repo_full_name=full_repo))
                    loop.close()
                    print(f"[autofix] Got GitHub App token for tenant {self.tenant_id}, repo {full_repo}")
                except Exception as token_err:
                    print(f"[autofix] GitHub App token failed: {token_err}")
                    # Fallback to PAT
                    tenants = load_json("tenants")
                    tenant = tenants.get(self.tenant_id, {})
                    token = tenant.get("github_token")

            if not token:
                token = get_github_token()  # noqa: empty-tenant-token

            if not token:
                return FixResult(
                    component=f"repo_files:{pid}/{repo_name}",
                    status="failed",
                    message="No GitHub token available - connect GitHub App first"
                )

            print(f"[autofix] Using token: {'GitHub App' if 'ghs_' in str(token)[:10] else 'PAT/env'}")

            # Check if index already exists (to avoid re-indexing)
            skip_index = False
            try:
                from indexer.scanner import get_index_status
                status = get_index_status(pid)
                if status:
                    for idx in status:
                        if idx.get("repo") == repo_name and idx.get("files", 0) > 0:
                            skip_index = True
                            print(f"[autofix] Index already exists for {repo_name}, skipping re-index")
                            break
            except Exception:
                pass

            from workspace.repo_manager import enrich_repo
            result = enrich_repo(pid, repo_name, full_repo, token, tenant_id=self.tenant_id, skip_index=skip_index)

            # Update database status after successful generation
            if result.get("ok"):
                try:
                    from workspace.status import complete_repo_indexing
                    files = result.get("files_indexed", 0)
                    complete_repo_indexing(pid, repo_name, files, error=None)
                except Exception as db_err:
                    print(f"[autofix] DB status update warning: {db_err}")

            return FixResult(
                component=f"repo_files:{pid}/{repo_name}",
                status="fixed" if result.get("ok") else "failed",
                message="Generated context files" + (f", indexed {result.get('files_indexed', 0)} files" if not skip_index else " (index kept)"),
                details=result
            )
        except Exception as e:
            error_msg = str(e)
            # Check for permission errors
            if "403" in error_msg or "Forbidden" in error_msg:
                error_msg = "GitHub access denied - check token permissions"
            elif "404" in error_msg or "Not Found" in error_msg:
                error_msg = f"Repository not found: {full_repo}"
            elif "rate limit" in error_msg.lower():
                error_msg = "GitHub rate limit exceeded - try again later"
            return FixResult(
                component=f"repo_files:{pid}/{repo_name}",
                status="failed",
                message=error_msg
            )

    # ── Main Autofix ─────────────────────────────────────────────────────

    def autofix(self, dry_run: bool = False) -> WorkspaceHealth:
        """
        Run health check and automatically fix all issues.

        Args:
            dry_run: If True, only report issues without fixing
        """
        health = self.run_health_check()

        if dry_run or health.healthy:
            return health

        fixes = []
        # Track repos that have been fully processed (to avoid double indexing)
        repos_processed = set()

        # Check if ANY workspace file needs fixing
        workspace_file_issues = [i for i in health.issues
                                  if any(f in i for f in ["CLAUDE.md", "SKILLS.md", "AGENTS.md"])
                                  and ("missing:" in i or "empty:" in i)
                                  and "project_" not in i and "repo_" not in i]
        print(f"[autofix] Workspace file issues: {workspace_file_issues}")
        if workspace_file_issues:
            print(f"[autofix] Calling fix_workspace_files() for workspace={self.workspace_id}, tenant={self.tenant_id}")
            fix = self.fix_workspace_files()
            print(f"[autofix] fix_workspace_files result: {fix.status} - {fix.message}")
            if fix.details:
                print(f"[autofix] Details: path={fix.details.get('path')}, files={fix.details.get('files_updated')}")
            fixes.append(fix)

        for issue in health.issues:
            parts = issue.split(":")

            if issue.startswith("missing:") or issue.startswith("empty:"):
                issue_type = parts[0]
                target = parts[1] if len(parts) > 1 else ""

                # Skip workspace files - already handled above
                if target in ["CLAUDE.md", "SKILLS.md", "AGENTS.md"]:
                    continue

                elif target in ["project_files", "project_folder"] and len(parts) > 2:
                    pid = parts[2]
                    fix = self.fix_project_context_files(pid)
                    fixes.append(fix)

                elif target in ["project_claude", "project_readme", "project_agents"] and len(parts) > 2:
                    # Fix any missing/empty project context files
                    pid = parts[2]
                    fix = self.fix_project_context_files(pid)
                    fixes.append(fix)

                elif target == "repo_folder" and len(parts) > 2:
                    pid_repo = parts[2]
                    if "/" in pid_repo:
                        pid, repo_name = pid_repo.split("/", 1)
                        fix = self.fix_repo_files(pid, repo_name)
                        fixes.append(fix)
                        repos_processed.add(f"{pid}/{repo_name}")

                elif target == "repo_claude" and len(parts) > 2:
                    pid_repo = parts[2]
                    if "/" in pid_repo:
                        pid, repo_name = pid_repo.split("/", 1)
                        fix = self.fix_repo_files(pid, repo_name)
                        fixes.append(fix)
                        repos_processed.add(f"{pid}/{repo_name}")

            elif issue.startswith("not_indexed:") or issue.startswith("empty_index:") or issue.startswith("index_check_failed:"):
                pid_repo = parts[1] if len(parts) > 1 else ""
                if "/" in pid_repo:
                    # Skip if already processed by fix_repo_files (which includes indexing)
                    if pid_repo in repos_processed:
                        print(f"[autofix] Skipping index for {pid_repo} - already processed")
                        continue
                    pid, repo_name = pid_repo.split("/", 1)
                    fix = self.fix_repo_index(pid, repo_name)
                    fixes.append(fix)

        # Deduplicate fixes
        seen = set()
        unique_fixes = []
        for fix in fixes:
            if fix.component not in seen:
                seen.add(fix.component)
                unique_fixes.append(fix)

        health.fixes_applied = unique_fixes
        health.healthy = all(f.status == "fixed" for f in unique_fixes) if unique_fixes else health.healthy

        return health


# ── Convenience Functions ────────────────────────────────────────────────

def autofix_workspace(workspace_id: str, tenant_id: str = None, dry_run: bool = False) -> dict:
    """Run autofix on a workspace and return results."""
    print(f"[autofix] Starting autofix for workspace {workspace_id}, tenant={tenant_id}, dry_run={dry_run}")

    fixer = WorkspaceAutofix(workspace_id, tenant_id)
    health = fixer.autofix(dry_run=dry_run)

    print(f"[autofix] Found {len(health.issues)} issues: {health.issues[:5]}...")
    print(f"[autofix] Applied {len(health.fixes_applied)} fixes")
    for fix in health.fixes_applied:
        print(f"[autofix]   - {fix.component}: {fix.status} - {fix.message}")

    return {
        "workspace_id": health.workspace_id,
        "healthy": health.healthy,
        "issues_found": len(health.issues),
        "issues": health.issues,
        "fixes_applied": [
            {"component": f.component, "status": f.status, "message": f.message}
            for f in health.fixes_applied
        ],
        "checked_at": health.checked_at,
    }


def autofix_all_workspaces(tenant_id: str = None) -> list[dict]:
    """Run autofix on all workspaces for a tenant."""
    workspaces = load_json("workspaces")
    results = []

    for wid, ws in workspaces.items():
        ws_tenant = ws.get("tenant_id")
        if tenant_id and ws_tenant != tenant_id:
            continue

        result = autofix_workspace(wid, ws_tenant)
        results.append(result)

    return results


def health_check_workspace(workspace_id: str, tenant_id: str = None) -> dict:
    """Run health check without fixing (dry run)."""
    return autofix_workspace(workspace_id, tenant_id, dry_run=True)
