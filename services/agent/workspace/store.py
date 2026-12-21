"""
workspace/store.py — Workspace file storage abstraction.

Dual-write strategy for safe migration from filesystem to PostgreSQL:
  Phase 2: write_file() saves to BOTH filesystem and DB
  Phase 3: read_file() reads from DB, verifies against filesystem, self-heals mismatches
  Phase 4: DB-primary, filesystem fallback only
  Phase 5: filesystem removed

All workspace context files (CLAUDE.md, SKILLS.md, REASONING.md, MEMORY.md, AGENTS.md, README.md)
go through this module. No other code should use Path.read_text()/write_text() for these files.

Scopes:
  - "workspace"  → workspace-level files (CLAUDE.md, SKILLS.md, REASONING.md, MEMORY.md, AGENTS.md)
  - "project"    → project-level files (CLAUDE.md, SKILLS.md, AGENTS.md, README.md)
  - "repo"       → repo-level files (CLAUDE.md) — requires repo_name
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Current phase — controls read/write behavior
_PHASE = 5  # 2=write-through, 3=read-verify, 4=db-primary, 5=db-only

# Valid file names to prevent arbitrary file writes
_VALID_FILES = {
    "CLAUDE.md", "SKILLS.md", "REASONING.md", "MEMORY.md",
    "AGENTS.md", "README.md", "index.md",
}


# ── Filesystem helpers (Phase 2-4, removed in Phase 5) ──────────────

def _get_fs_path(tenant_id: str, scope: str, scope_id: str,
                 file_name: str, repo_name: str = "") -> Optional[Path]:
    """Resolve filesystem path for a workspace file."""
    from workspace.project_init import get_project_path, get_repo_path, get_workspace_path
    try:
        if scope == "workspace":
            return get_workspace_path(scope_id, tenant_id) / file_name
        elif scope == "project":
            return get_project_path(scope_id, tenant_id) / file_name
        elif scope == "repo" and repo_name:
            return get_repo_path(scope_id, repo_name, tenant_id) / file_name
    except Exception:
        pass
    return None


def _read_fs(tenant_id: str, scope: str, scope_id: str,
             file_name: str, repo_name: str = "") -> str:
    """Read from filesystem. Returns empty string if not found."""
    p = _get_fs_path(tenant_id, scope, scope_id, file_name, repo_name)
    if p and p.exists():
        try:
            return p.read_text(encoding="utf-8")
        except Exception:
            pass
    return ""


def _write_fs(tenant_id: str, scope: str, scope_id: str,
              file_name: str, content: str, repo_name: str = "") -> bool:
    """Write to filesystem. Returns True on success."""
    p = _get_fs_path(tenant_id, scope, scope_id, file_name, repo_name)
    if not p:
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return True
    except Exception as e:
        print(f"[store] filesystem write failed: {file_name} → {e}")
        return False


def _exists_fs(tenant_id: str, scope: str, scope_id: str,
               file_name: str, repo_name: str = "") -> bool:
    """Check if file exists on filesystem."""
    p = _get_fs_path(tenant_id, scope, scope_id, file_name, repo_name)
    return p.exists() if p else False


# ── Database helpers ────────────────────────────────────────────────

def _read_db(tenant_id: str, scope: str, scope_id: str,
             file_name: str, repo_name: str = "") -> str:
    """Read from database. Returns empty string if not found."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT content FROM workspace_files
                WHERE tenant_id=%s AND scope=%s AND scope_id=%s
                  AND repo_name=%s AND file_name=%s
            """, (tenant_id, scope, scope_id, repo_name or "", file_name))
            row = cur.fetchone()
            return row["content"] if row else ""
    except Exception as e:
        print(f"[store] DB read failed: {file_name} → {e}")
        return ""


def read_file_meta(tenant_id: str, scope: str, scope_id: str,
                   file_name: str, repo_name: str = ""):
    """Return the `updated_at` timestamp for a workspace file, or None.

    Used by spec_generator to surface vibe-file age in the prompt so
    the LLM can weight Atlas (always-current) vs vibe files (potentially
    stale since onboarding) — Section 17 Atlas-vs-vibe conflict rule.
    Returns a tz-aware datetime or None if the file doesn't exist /
    DB error.
    """
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT updated_at FROM workspace_files
                WHERE tenant_id=%s AND scope=%s AND scope_id=%s
                  AND repo_name=%s AND file_name=%s
            """, (tenant_id, scope, scope_id, repo_name or "", file_name))
            row = cur.fetchone()
            if row and row.get("updated_at"):
                return row["updated_at"]
    except Exception as e:
        print(f"[store] meta read failed: {file_name} → {e}")
    return None


def _write_db(tenant_id: str, scope: str, scope_id: str,
              file_name: str, content: str, repo_name: str = "") -> bool:
    """Upsert to database. Returns True on success."""
    # secret-redaction: redacted in write_file()
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO workspace_files
                    (tenant_id, scope, scope_id, repo_name, file_name, content, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (tenant_id, scope, scope_id, repo_name, file_name)
                DO UPDATE SET content = EXCLUDED.content, updated_at = NOW()
            """, (tenant_id, scope, scope_id, repo_name or "", file_name, content))
        return True
    except Exception as e:
        print(f"[store] DB write failed: {file_name} → {e}")
        return False


def _exists_db(tenant_id: str, scope: str, scope_id: str,
               file_name: str, repo_name: str = "") -> bool:
    """Check if file exists in database."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT 1 FROM workspace_files
                WHERE tenant_id=%s AND scope=%s AND scope_id=%s
                  AND repo_name=%s AND file_name=%s
            """, (tenant_id, scope, scope_id, repo_name or "", file_name))
            return cur.fetchone() is not None
    except Exception:
        return False


def _list_db(tenant_id: str, scope: str, scope_id: str) -> list[dict]:
    """List all files for a scope from database."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT file_name, repo_name, updated_at FROM workspace_files
                WHERE tenant_id=%s AND scope=%s AND scope_id=%s
                ORDER BY file_name
            """, (tenant_id, scope, scope_id))
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []


def _delete_db(tenant_id: str, scope: str, scope_id: str,
               file_name: str, repo_name: str = "") -> bool:
    """Delete from database."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                DELETE FROM workspace_files
                WHERE tenant_id=%s AND scope=%s AND scope_id=%s
                  AND repo_name=%s AND file_name=%s
            """, (tenant_id, scope, scope_id, repo_name or "", file_name))
        return True
    except Exception:
        return False


# ── Public API (phase-aware) ────────────────────────────────────────

def read_file(tenant_id: str, scope: str, scope_id: str,
              file_name: str, repo_name: str = "") -> str:
    """
    Read a workspace file. Phase-aware:
      Phase 2: filesystem only (DB writes happen, reads don't use DB yet)
      Phase 3: DB primary, verify against filesystem, self-heal mismatches
      Phase 4: DB primary, filesystem fallback
      Phase 5: DB only
    """
    if not tenant_id or not scope_id or not file_name:
        return ""

    if _PHASE <= 2:
        # Phase 2: filesystem is source of truth, DB is being populated
        return _read_fs(tenant_id, scope, scope_id, file_name, repo_name)

    if _PHASE == 3:
        # Phase 3: read both, verify, self-heal
        db_content = _read_db(tenant_id, scope, scope_id, file_name, repo_name)
        fs_content = _read_fs(tenant_id, scope, scope_id, file_name, repo_name)

        if db_content and fs_content and db_content != fs_content:
            print(f"[store] MISMATCH {scope}/{scope_id}/{file_name} — using filesystem, syncing to DB")
            _write_db(tenant_id, scope, scope_id, file_name, fs_content, repo_name)
            return fs_content

        if not db_content and fs_content:
            print(f"[store] DB MISS {scope}/{scope_id}/{file_name} — syncing from filesystem")
            _write_db(tenant_id, scope, scope_id, file_name, fs_content, repo_name)
            return fs_content

        return db_content or fs_content

    if _PHASE == 4:
        # Phase 4: DB primary, filesystem fallback only
        content = _read_db(tenant_id, scope, scope_id, file_name, repo_name)
        if not content:
            content = _read_fs(tenant_id, scope, scope_id, file_name, repo_name)
            if content:
                _write_db(tenant_id, scope, scope_id, file_name, content, repo_name)
        return content

    # Phase 5: DB only
    return _read_db(tenant_id, scope, scope_id, file_name, repo_name)


def write_file(tenant_id: str, scope: str, scope_id: str,
               file_name: str, content: str, repo_name: str = "") -> bool:
    """
    Write a workspace file. Always writes to both DB and filesystem (Phase 2-4).
    Phase 5: DB only.
    """
    if not tenant_id or not scope_id or not file_name:
        return False

    # Secret redaction (2026-10-26): vibe files (CLAUDE/AGENTS/SKILLS/
    # REASONING/MEMORY) are generated from indexed code + memory and are fed
    # into every prompt — never persist a credential in them.
    from security.secret_redactor import redact_text
    content = redact_text(content)

    db_ok = _write_db(tenant_id, scope, scope_id, file_name, content, repo_name)

    if _PHASE < 5:
        fs_ok = _write_fs(tenant_id, scope, scope_id, file_name, content, repo_name)
        if not db_ok and not fs_ok:
            print(f"[store] BOTH WRITES FAILED: {scope}/{scope_id}/{file_name}")
            return False
        return True

    return db_ok


def file_exists(tenant_id: str, scope: str, scope_id: str,
                file_name: str, repo_name: str = "") -> bool:
    """Check if a workspace file exists."""
    if not tenant_id or not scope_id or not file_name:
        return False

    if _PHASE <= 2:
        return _exists_fs(tenant_id, scope, scope_id, file_name, repo_name)

    return _exists_db(tenant_id, scope, scope_id, file_name, repo_name) or \
           _exists_fs(tenant_id, scope, scope_id, file_name, repo_name)


def list_files(tenant_id: str, scope: str, scope_id: str) -> list[dict]:
    """List all files for a scope. Returns [{file_name, repo_name, updated_at}]."""
    if not tenant_id or not scope_id:
        return []

    if _PHASE <= 2:
        # Phase 2: list from filesystem
        from workspace.project_init import get_project_path, get_workspace_path
        try:
            if scope == "workspace":
                base = get_workspace_path(scope_id, tenant_id)
            elif scope == "project":
                base = get_project_path(scope_id, tenant_id)
            else:
                return _list_db(tenant_id, scope, scope_id)

            if not base.exists():
                return []

            result = []
            for f in sorted(base.glob("*.md")):
                stat = f.stat()
                result.append({
                    "file_name": f.name,
                    "repo_name": "",
                    "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                })
            return result
        except Exception:
            return []

    return _list_db(tenant_id, scope, scope_id)


def delete_file(tenant_id: str, scope: str, scope_id: str,
                file_name: str, repo_name: str = "") -> bool:
    """Delete a workspace file from both DB and filesystem."""
    if not tenant_id or not scope_id or not file_name:
        return False

    db_ok = _delete_db(tenant_id, scope, scope_id, file_name, repo_name)

    if _PHASE < 5:
        p = _get_fs_path(tenant_id, scope, scope_id, file_name, repo_name)
        if p and p.exists():
            try:
                p.unlink()
            except Exception:
                pass

    return db_ok
