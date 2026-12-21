"""
scanner.py — Indexes the entire codebase for full-text search
Uses PostgreSQL (requires DATABASE_URL)

Architecture: Local-First with LocalRepoManager
- Uses persistent local clones in /workspaces/{project_id}/{repo}/
- Same clone used by agent tools — no redundant downloads
- Force-pull on index to ensure latest code
- ~10-50x faster than blob-by-blob API calls
"""
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from identity.github_token import get_github_token
from observability.logging import get_logger as _get_logger
from security.secret_redactor import redact_text

from . import atlas_lane as _atlas_lane
from . import heavy_gate as _heavy_gate

_slog = _get_logger("indexer.scanner")

# Load environment variables
load_dotenv()

# Database configuration - PostgreSQL required
DATABASE_URL = os.getenv("DATABASE_URL", "")
USE_POSTGRES = True

# SQLite fallback path
SQLITE_PATH = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "codeindex.db"
DB_PATH = SQLITE_PATH  # Backwards compatibility alias

# Allowed extensions for indexing
CODE_EXTS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".cs", ".go",
    ".rb", ".php", ".swift", ".kt", ".rs", ".cpp", ".c", ".h",
    ".html", ".css", ".scss", ".sql", ".sh", ".yaml", ".yml",
    ".json", ".md", ".env.example", ".toml", ".xml",
    # .NET / C#
    ".csproj", ".sln", ".razor", ".cshtml", ".xaml", ".config", ".props", ".targets",
    # Angular / Vue
    ".vue", ".svelte", ".astro",
    # Infrastructure / IaC
    ".tf", ".hcl",
    # Config / Build
    ".gradle", ".properties", ".ini", ".cfg", ".conf",
    ".editorconfig", ".eslintrc", ".prettierrc",
    # Dart / Flutter
    ".dart",
    # Elixir / Erlang
    ".ex", ".exs", ".erl",
    # Lua
    ".lua",
    # R
    ".r", ".R",
}

# Extensionless files that must always be indexed (infrastructure-critical)
INFRA_FILENAMES = {
    "Dockerfile", "Procfile", "Makefile", "Jenkinsfile",
    ".dockerignore", ".gitignore",
    "appspec.yml", "buildspec.yml",  # AWS CodeDeploy / CodeBuild
}

# Paths to skip. Matched as SUBSTRINGS of the repo-relative path (see the walk),
# so every token here MUST be unlikely to appear inside a legitimate source path
# (that's why short words like "bin"/"obj"/"out" are deliberately absent —
# they'd false-match "cabin/", "object.ts", "about.ts"). Dot-prefixed dirs,
# `bower_components`, minified/lock suffixes are all collision-safe.
SKIP_PATHS = {
    "node_modules", ".git", ".venv", "venv", "__pycache__",
    "dist", "build", ".next", "vendor", "target",
    "package-lock.json", "yarn.lock", "poetry.lock",
    # ── 2026-07-16 incident additions ──────────────────────────────────
    # A delta re-index crawled `src/assets/bower_components/jquery/...` —
    # thousands of vendored third-party files — inflating spec_gen context
    # and embedding cost. Exclude vendored/generated trees + minified and
    # source-generated files (their .js/.css extension slips past CODE_EXTS).
    "bower_components",                        # ← the exact culprit that day
    ".angular", ".nuxt", ".terraform", ".dart_tool", "coverage",
    ".min.js", ".min.css", ".bundle.js",      # minified / bundled (generated)
    "composer.lock", "Gemfile.lock", "pnpm-lock.yaml", "Podfile.lock",
    # 2026-10-29: .NET build output. Was only excluded BY ACCIDENT before (the
    # old substring rule's "target" matched "*.nuget.g.targets").
    "obj",
}
from . import coverage as _coverage  # noqa: E402 — coverage heal + SHA stamp
from .skip_paths import is_skipped as _is_skipped_path  # noqa: E402 — by SHAPE, not substring

MAX_FILE_SIZE = 100_000  # 100KB — skip larger files


def _redact_file_texts(items: list) -> tuple[list, int]:
    """[(rel_path, text)] -> (redacted list, number of files that changed)."""
    out, changed = [], 0
    for rel_path, text in items:
        red = redact_text(text, path=rel_path)
        if red != text:
            changed += 1
        out.append((rel_path, red))
    return out, changed

# Files over MAX_FILE_SIZE may still reach the ATLAS (not FTS/vectors) through
# indexer/atlas_lane.py (2026-10-22 atlas-accuracy audit).


# ═══════════════════════════════════════════════════════════════════════════
# Database Abstraction Layer
# ═══════════════════════════════════════════════════════════════════════════

class DatabaseBackend:
    """Abstract database interface for code indexing."""

    def init_schema(self): raise NotImplementedError
    def clear_repo(self, project_id: str, repo_name: str): raise NotImplementedError
    def insert_chunk(self, project_id: str, repo_name: str, file_path: str, content: str): raise NotImplementedError
    def update_meta(self, project_id: str, repo_name: str, full_repo: str, file_count: int): raise NotImplementedError
    def commit(self): raise NotImplementedError
    def close(self): raise NotImplementedError
    def search(self, project_id: str, query: str, limit: int = 20) -> list: raise NotImplementedError
    def get_index_status(self, project_id: str) -> list: raise NotImplementedError
    def get_index_stats(self, project_id: str) -> dict: raise NotImplementedError


class PostgresBackend(DatabaseBackend):
    """PostgreSQL backend using full-text search with tsvector."""

    def __init__(self):
        from psycopg2.extras import execute_values

        import db as _db
        self.conn = _db.get_connection()
        self.conn.autocommit = False
        self.cursor = self.conn.cursor()
        self._execute_values = execute_values
        self._pending_inserts = []
        self._pool_module = _db

    def init_schema(self):
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS code_index (
                id SERIAL PRIMARY KEY,
                tenant_id TEXT,
                project_id VARCHAR(255) NOT NULL,
                repo_name VARCHAR(255) NOT NULL,
                file_path TEXT NOT NULL,
                content TEXT,
                search_vector tsvector,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        # 2026-05-11 isolation: tenant_id column + composite index. Defensive
        # ALTER for pre-041 databases (migration 041 handles the same).
        self.cursor.execute("ALTER TABLE code_index ADD COLUMN IF NOT EXISTS tenant_id TEXT")
        self.cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_code_project_repo
            ON code_index(project_id, repo_name)
        """)
        self.cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_code_index_tenant
            ON code_index(tenant_id, project_id, repo_name)
        """)
        self.cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_code_search
            ON code_index USING GIN(search_vector)
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS index_meta (
                tenant_id TEXT,
                project_id VARCHAR(255),
                repo_name VARCHAR(255),
                full_repo TEXT,
                indexed_at TIMESTAMP,
                file_count INTEGER,
                last_indexed_sha TEXT,
                last_indexed_branch TEXT,
                PRIMARY KEY (project_id, repo_name)
            )
        """)
        # ALTER for pre-041 databases.
        self.cursor.execute("ALTER TABLE index_meta ADD COLUMN IF NOT EXISTS tenant_id TEXT")
        self.cursor.execute("ALTER TABLE index_meta ADD COLUMN IF NOT EXISTS last_indexed_sha TEXT")
        self.cursor.execute("ALTER TABLE index_meta ADD COLUMN IF NOT EXISTS last_indexed_branch TEXT")
        self.cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_index_meta_tenant
            ON index_meta(tenant_id, project_id)
        """)
        self.conn.commit()

    def clear_repo(self, project_id: str, repo_name: str):
        self.cursor.execute(
            "DELETE FROM code_index WHERE project_id = %s AND repo_name = %s",
            (project_id, repo_name)
        )
        self._pending_inserts = []

    def clear_duplicates_by_full_repo(self, current_project_id: str, full_repo: str):
        """
        DUPLICATE PREVENTION: Remove index entries from OTHER projects that indexed the same repo.
        This ensures only ONE project owns the index for a given full_repo.
        """
        # Find and delete duplicate entries in code_index
        self.cursor.execute("""
            DELETE FROM code_index
            WHERE repo_name IN (
                SELECT repo_name FROM index_meta
                WHERE full_repo = %s AND project_id != %s
            )
            AND project_id != %s
        """, (full_repo, current_project_id, current_project_id))
        deleted_code = self.cursor.rowcount

        # Also clean up index_meta for duplicates
        self.cursor.execute("""
            DELETE FROM index_meta
            WHERE full_repo = %s AND project_id != %s
        """, (full_repo, current_project_id))
        deleted_meta = self.cursor.rowcount

        if deleted_code > 0 or deleted_meta > 0:
            print(f"[scanner] Cleaned up duplicates for {full_repo}: {deleted_code} code entries, {deleted_meta} meta entries")

    def insert_chunk(self, project_id: str, repo_name: str, file_path: str,
                     content: str, tenant_id: str = None):
        # Store tuple. tenant_id is the 2026-05-11 addition for cross-
        # tenant isolation — every code_index row now carries the owner.
        content = redact_text(content, path=file_path.split("#L", 1)[0])
        self._pending_inserts.append(
            (tenant_id or "", project_id, repo_name, file_path, content, content)
        )
        if len(self._pending_inserts) >= 100:
            self._flush_inserts()

    def _flush_inserts(self):
        # secret-redaction: redacted in insert_chunk()
        if not self._pending_inserts:
            return
        self._execute_values(
            self.cursor,
            """INSERT INTO code_index (tenant_id, project_id, repo_name, file_path, content, search_vector)
               VALUES %s""",
            self._pending_inserts,
            template="(%s, %s, %s, %s, %s, to_tsvector('english', %s))"
        )
        self._pending_inserts = []

    def update_meta(self, project_id: str, repo_name: str, full_repo: str,
                    file_count: int, last_indexed_sha: str = None,
                    last_indexed_branch: str = None, tenant_id: str = None):
        self._flush_inserts()  # Flush any pending inserts first
        self.cursor.execute("""
            INSERT INTO index_meta (tenant_id, project_id, repo_name, full_repo, indexed_at,
                                    file_count, last_indexed_sha, last_indexed_branch)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, repo_name) DO UPDATE SET
                tenant_id = COALESCE(EXCLUDED.tenant_id, index_meta.tenant_id),
                full_repo = EXCLUDED.full_repo,
                indexed_at = EXCLUDED.indexed_at,
                file_count = EXCLUDED.file_count,
                last_indexed_sha = COALESCE(EXCLUDED.last_indexed_sha, index_meta.last_indexed_sha),
                last_indexed_branch = COALESCE(EXCLUDED.last_indexed_branch, index_meta.last_indexed_branch)
        """, (tenant_id, project_id, repo_name, full_repo, datetime.now(timezone.utc),
              file_count, last_indexed_sha, last_indexed_branch))

    def get_meta(self, project_id: str, repo_name: str) -> dict | None:
        """Read existing metadata for delta planning. Returns None if no row.

        2026-05-24 bug fix: pool uses cursor_factory=RealDictCursor
        (db.py:108), so `row` is a RealDictRow (dict-like, keyed by
        column NAME). The previous version did `row[0]`, `row[1]`, …
        which raised KeyError because integer keys don't exist. The
        caller in index_repo wrapped the call in a try/except that
        silently set prior_meta=None — making EVERY re-index of EVERY
        project go FULL (`delta.skipped: no prior indexed SHA`) even
        when the prior SHA was successfully persisted. The Acme
        S-THXKVJ freshness-gate trigger exposed this: triggered a
        re-index expecting delta, got a 10-min FULL with Bedrock
        embedding costs across 1738 files.
        """
        self.cursor.execute(
            "SELECT full_repo, file_count, last_indexed_sha, last_indexed_branch "
            "FROM index_meta WHERE project_id = %s AND repo_name = %s",
            (project_id, repo_name),
        )
        row = self.cursor.fetchone()
        if not row:
            return None
        return {
            "full_repo": row["full_repo"],
            "file_count": row["file_count"],
            "last_indexed_sha": row["last_indexed_sha"],
            "last_indexed_branch": row["last_indexed_branch"],
        }

    def clear_file(self, project_id: str, repo_name: str, file_path: str):
        """Delete all chunks for a specific file (both bare path and #L-suffixed)."""
        self.cursor.execute(
            "DELETE FROM code_index WHERE project_id = %s AND repo_name = %s "
            "AND (file_path = %s OR file_path LIKE %s)",
            (project_id, repo_name, file_path, file_path + "#%"),
        )

    def commit(self):
        self._flush_inserts()
        self.conn.commit()

    def close(self):
        self.cursor.close()
        self._pool_module.return_connection(self.conn)

    def __del__(self):
        try:
            if self.conn and not self.conn.closed:
                self._pool_module.return_connection(self.conn)
        except Exception:
            pass

    def search(self, project_id: str, query: str, limit: int = 20) -> list:
        # Use plainto_tsquery for simple queries, websearch_to_tsquery for complex
        self.cursor.execute("""
            SELECT file_path,
                   ts_headline('english', content, plainto_tsquery('english', %s),
                              'MaxWords=50, MinWords=20, StartSel=>>>, StopSel=<<<') as snippet,
                   ts_rank(search_vector, plainto_tsquery('english', %s)) as rank
            FROM code_index
            WHERE project_id = %s
              AND search_vector @@ plainto_tsquery('english', %s)
            ORDER BY rank DESC
            LIMIT %s
        """, (query, query, project_id, query, limit))
        return [{"file": r["file_path"], "snippet": r["snippet"], "score": float(r["rank"])} for r in self.cursor.fetchall()]

    def get_index_status(self, project_id: str) -> list:
        self.cursor.execute("""
            SELECT repo_name, full_repo, indexed_at, file_count
            FROM index_meta
            WHERE project_id = %s
        """, (project_id,))
        return [
            {"repo": r["repo_name"], "full_repo": r["full_repo"], "indexed_at": r["indexed_at"].isoformat() if r["indexed_at"] else "", "files": r["file_count"] or 0}
            for r in self.cursor.fetchall()
        ]

    def get_index_stats(self, project_id: str) -> dict:
        self.cursor.execute("""
            SELECT file_path FROM code_index
            WHERE project_id = %s LIMIT 200
        """, (project_id,))
        return _compute_stats([r["file_path"] for r in self.cursor.fetchall()])


class SQLiteBackend(DatabaseBackend):
    """SQLite backend using FTS5 for full-text search."""

    def __init__(self):
        import sqlite3
        SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(SQLITE_PATH), timeout=60, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")

    def init_schema(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS index_meta (
                project_id TEXT,
                repo_name TEXT,
                full_repo TEXT,
                indexed_at TEXT,
                file_count INTEGER,
                PRIMARY KEY (project_id, repo_name)
            )
        """)
        self.conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS code_index USING fts5(
                project_id UNINDEXED,
                repo_name UNINDEXED,
                file_path,
                content,
                tokenize = 'unicode61 remove_diacritics 1'
            )
        """)
        self.conn.commit()

    def clear_repo(self, project_id: str, repo_name: str):
        self.conn.execute(
            "DELETE FROM code_index WHERE project_id=? AND repo_name=?",
            (project_id, repo_name)
        )

    def clear_duplicates_by_full_repo(self, current_project_id: str, full_repo: str):
        """
        DUPLICATE PREVENTION: Remove index entries from OTHER projects that indexed the same repo.
        This ensures only ONE project owns the index for a given full_repo.
        """
        # Find duplicate project_ids from index_meta
        cursor = self.conn.execute(
            "SELECT project_id, repo_name FROM index_meta WHERE full_repo = ? AND project_id != ?",
            (full_repo, current_project_id)
        )
        duplicates = cursor.fetchall()

        for dup_pid, dup_repo in duplicates:
            self.conn.execute(
                "DELETE FROM code_index WHERE project_id = ? AND repo_name = ?",
                (dup_pid, dup_repo)
            )
            self.conn.execute(
                "DELETE FROM index_meta WHERE project_id = ? AND repo_name = ?",
                (dup_pid, dup_repo)
            )
            print(f"[scanner] Cleaned up duplicate: project={dup_pid}, repo={dup_repo}")

    def insert_chunk(self, project_id: str, repo_name: str, file_path: str, content: str):
        content = redact_text(content, path=file_path.split("#L", 1)[0])
        self.conn.execute(
            "INSERT INTO code_index (project_id, repo_name, file_path, content) VALUES (?,?,?,?)",
            (project_id, repo_name, file_path, content)
        )

    def update_meta(self, project_id: str, repo_name: str, full_repo: str, file_count: int):
        self.conn.execute("""
            INSERT INTO index_meta (project_id, repo_name, full_repo, indexed_at, file_count)
            VALUES (?,?,?,?,?)
            ON CONFLICT(project_id, repo_name) DO UPDATE SET
                indexed_at = excluded.indexed_at,
                file_count = excluded.file_count
        """, (project_id, repo_name, full_repo, datetime.now(timezone.utc).isoformat(), file_count))

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()

    def search(self, project_id: str, query: str, limit: int = 20) -> list:
        rows = self.conn.execute("""
            SELECT file_path, snippet(code_index, 3, '>>>', '<<<', '...', 50), bm25(code_index)
            FROM code_index
            WHERE project_id = ? AND code_index MATCH ?
            ORDER BY bm25(code_index)
            LIMIT ?
        """, (project_id, query, limit)).fetchall()
        return [{"file": r[0], "snippet": r[1], "score": -r[2]} for r in rows]

    def get_index_status(self, project_id: str) -> list:
        rows = self.conn.execute("""
            SELECT repo_name, full_repo, indexed_at, file_count
            FROM index_meta WHERE project_id = ?
        """, (project_id,)).fetchall()
        return [
            {"repo": r[0], "full_repo": r[1], "indexed_at": r[2] or "", "files": r[3] or 0}
            for r in rows
        ]

    def get_index_stats(self, project_id: str) -> dict:
        rows = self.conn.execute(
            "SELECT file_path FROM code_index WHERE project_id=? LIMIT 200",
            (project_id,)
        ).fetchall()
        return _compute_stats([r[0] for r in rows])


def _compute_stats(file_paths: list) -> dict:
    """Compute language statistics from file paths."""
    EXT_LANG = {
        ".ts": "TypeScript", ".tsx": "React/TypeScript", ".js": "JavaScript",
        ".jsx": "React/JavaScript", ".vue": "Vue", ".py": "Python",
        ".cs": "C#", ".java": "Java", ".html": "HTML", ".scss": "SCSS/CSS",
        ".css": "CSS", ".dart": "Dart", ".go": "Go", ".rb": "Ruby",
    }
    ext_count = {}
    for fp in file_paths:
        ext = "." + fp.rsplit(".", 1)[-1].lower() if "." in fp else ""
        lang = EXT_LANG.get(ext)
        if lang:
            ext_count[lang] = ext_count.get(lang, 0) + 1
    langs = sorted(ext_count, key=lambda l: -ext_count[l])
    return {"languages": langs, "file_count": len(file_paths)}


def get_db() -> DatabaseBackend:
    """Get the PostgreSQL database backend."""
    return PostgresBackend()


def _github_default_branch(full_repo: str, token: str | None) -> str | None:
    """Look up the default branch via the GitHub REST API.

    Cheap: one ~150ms HTTP call. Saves multiple failed clone attempts on
    repos whose default isn't main/master/develop. Returns None on any
    failure — caller falls through to git's own default detection.
    """
    if not full_repo or "/" not in full_repo:
        return None
    if not token:
        return None
    import json as _j
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        f"https://api.github.com/repos/{full_repo}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = _j.loads(resp.read().decode("utf-8"))
            return data.get("default_branch") or None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            return None
        raise
    except Exception:
        return None


# Initialize schema on module load
def _init():
    try:
        db = get_db()
        db.init_schema()
        db.close()
        print("[indexer] Using PostgreSQL backend")
    except Exception as e:
        print(f"[indexer] Schema init warning: {e}")

_init()


# ═══════════════════════════════════════════════════════════════════════════
# Indexing Functions
# ═══════════════════════════════════════════════════════════════════════════

def _compute_git_delta(repo_path, last_sha: str, current_sha: str,
                       fetch=None) -> tuple[list[str], list[str]] | None:
    """Compute changed/deleted file lists between two SHAs.

    Returns (changed_files, deleted_files) or None if the diff can't be
    produced. Caller treats None as "fall back to full re-index" — never
    produces a partial state.

    Workspace clones are `--depth 1`, so the last indexed SHA is usually NOT
    in the clone. 2026-10-29 outage fix: the old code ran a plain
    `git fetch --unshallow` here — but origin is scrubbed to the TOKENLESS
    URL at rest (2026-06-16 secret-leak fix), so on every private repo that
    fetch failed auth, the delta "failed (shallow clone or stale SHA)" and a
    one-file change became a FULL re-index (acmev1: 2616 files, the
    outage trigger). Now `fetch(*git_fetch_args) -> bool` is the caller's
    AUTHENTICATED fetch (LocalRepoManager._run_git_authed) and we escalate
    cheapest-first until the base commit is present:
      1. `fetch --depth=1 origin <last_sha>`  — just the base commit; a
         two-dot `git diff A..B` compares the two trees, no history needed;
      2. `fetch --deepen=200 origin` and `--deepen=2000` — walk history back;
      3. `fetch --unshallow origin`          — whole history (last resort).
    Only when the commit is truly gone (force-push + GC) do we return None.
    """
    from workspace.safe_subprocess import safe_run

    def _have(sha: str) -> bool:
        r = safe_run(["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                     cwd=str(repo_path), deadline_seconds=15)
        return bool(r.ok)

    def _fetch(*args: str) -> bool:
        try:
            if fetch is not None:
                return bool(fetch(*args))
            return bool(safe_run(["git", "fetch", *args], cwd=str(repo_path),
                                 deadline_seconds=600).ok)
        except Exception as e:  # noqa: BLE001
            _slog.warning("delta_fetch_failed", step=args[:1], error=type(e).__name__)
            return False

    try:
        if not _have(last_sha):
            _slog.info("delta_base_missing", base=last_sha[:8])
            _steps = (
                ("base_commit", ("--depth=1", "origin", last_sha)),
                ("deepen_200", ("--deepen=200", "origin")),
                ("deepen_2000", ("--deepen=2000", "origin")),
                ("unshallow", ("--unshallow", "origin")),
            )
            for _name, _args in _steps:
                _ok = _fetch(*_args)
                if _have(last_sha):
                    _slog.info("delta_base_fetched", base=last_sha[:8], via=_name)
                    break
                _slog.info("delta_base_still_missing", base=last_sha[:8], step=_name, ok=_ok)
            else:
                return None
        if current_sha and not _have(current_sha):
            return None
        # Diff between SHAs
        r = safe_run(
            ["git", "diff", "--name-status", "-z",
             f"{last_sha}..{current_sha}"],
            cwd=str(repo_path), deadline_seconds=120,
        )
        if not r.ok:
            return None
        # `-z` emits NUL-separated records. Each record is "<status>\t<path>"
        # for ACMTD, or "<status>\t<old>\t<new>" for R/C. Easier to parse
        # without the rename case for now — fall back to plain --name-status.
        changed, deleted = [], []
        plain = safe_run(
            ["git", "diff", "--name-status",
             f"{last_sha}..{current_sha}"],
            cwd=str(repo_path), deadline_seconds=120,
        )
        if not plain.ok:
            return None
        for line in (plain.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status = parts[0].strip()
            if status.startswith("D"):
                deleted.append(parts[1].strip())
            elif status.startswith(("R", "C")):
                # Rename/Copy: old path treated as deleted, new path as changed
                if len(parts) >= 3:
                    deleted.append(parts[1].strip())
                    changed.append(parts[2].strip())
                else:
                    changed.append(parts[-1].strip())
            elif status.startswith(("A", "M", "T")):
                changed.append(parts[1].strip())
        return (changed, deleted)
    except Exception as e:
        print(f"[scanner] delta compute crashed: {e}", flush=True)
        return None


def _authed_fetcher(mgr, repo_name: str, clone_path):
    """fetch(*git_args) -> bool for _compute_git_delta. origin is tokenless at
    rest — inject the App token just for this fetch (and scrub it after). Never
    log git's error output: a failed authed fetch can echo the tokenized URL."""
    def _fetch(*fargs: str) -> bool:
        try:
            fr = mgr._run_git_authed(repo_name, clone_path, "fetch", *fargs, check=False)
            return getattr(fr, "returncode", 1) == 0
        except Exception as e:  # noqa: BLE001
            _slog.warning("delta_authed_fetch_failed", repo=repo_name, error=type(e).__name__)
            return False
    return _fetch


def _vectors_pass(project_id, repo_name, file_contents, _ev, update_repo_progress) -> None:
    """Bedrock embeddings for the files of one pass (moved out of index_repo)."""
    import time
    # Vector embedding (non-critical). The loop emits a heartbeat
    # event every vectors-progress-every files (default 100) so
    # the live tail isn't silent during the 8-10 minute Bedrock
    # embedding pass on large repos. Founder rule 2026-05-11: no
    # silent gaps in the UI.
    _vec_start = time.time()
    _vec_ok = 0
    _vec_fail = 0
    _vec_total = sum(1 for _, t in file_contents if len(t) < 50000)
    _vec_processed = 0
    _ev(project_id, "vectors.start", repo_name=repo_name,
        message=f"Embedding {_vec_total} files via Bedrock",
        details={"total": _vec_total})
    for rel_path, text in file_contents:
        if len(text) < 50000:
            try:
                from .vectors import index_file as vec_index
                vec_index(project_id, rel_path, text)
                _vec_ok += 1
            except Exception:
                _vec_fail += 1
            _vec_processed += 1
            if _vec_processed % 100 == 0:
                _elapsed = time.time() - _vec_start
                _rate = _vec_processed / max(_elapsed, 0.001)
                _eta_s = int((_vec_total - _vec_processed) / max(_rate, 0.001))
                _ev(project_id, "vectors.progress", repo_name=repo_name,
                    message=f"Embedded {_vec_processed}/{_vec_total} files (ETA {_eta_s}s)",
                    details={"processed": _vec_processed, "total": _vec_total,
                             "ok": _vec_ok, "failed": _vec_fail,
                             "rate_files_per_sec": round(_rate, 2),
                             "eta_seconds": _eta_s})
                # Heartbeat repo_status.updated_at so the watchdog
                # doesn't false-kill a healthy long-running embedding
                # loop (3000-file repo legitimately takes 15-20 min).
                if update_repo_progress:
                    update_repo_progress(
                        project_id, repo_name, 95,
                        f"Embedding {_vec_processed}/{_vec_total} files",
                    )
    _ev(project_id, "vectors.complete", repo_name=repo_name,
        message=f"Embedded {_vec_ok} files ({_vec_fail} failed)",
        details={"ok": _vec_ok, "failed": _vec_fail,
                 "duration_ms": int((time.time() - _vec_start) * 1000)})


def index_repo(project_id: str, repo_name: str, full_repo: str, token: str = None,
               branch=None, progress_callback=None, force_full: bool = False) -> dict:
    """
    Indexes an entire repo using LocalRepoManager (persistent local clone).

    Uses the same local clone that agent tools use for file operations.
    This ensures consistency and eliminates redundant clones.

    Args:
        project_id: Project identifier
        repo_name: Name of the repo within the project
        full_repo: GitHub repo path (owner/repo)
        token: GitHub token for private repos
        branch: Branch to clone (default: repo's default branch)
        progress_callback: Optional callable(message: str) for progress updates

    Returns:
        {ok, files_indexed, message, clone_time_ms, index_time_ms}
    """
    import time

    from workspace.index_events import emit as _ev
    start_time = time.time()

    # 2026-05-11 isolation: every code_index / index_meta / index_events
    # row this run writes carries the project's tenant_id. Resolved once
    # here so the inner DB writes don't need to refetch on every chunk.
    _tenant_id_for_writes = ""
    try:
        import db as _proj_db
        _proj = _proj_db.get_project(project_id) or {}
        _tenant_id_for_writes = (_proj.get("tenant_id") or "").strip()
    except Exception:
        _tenant_id_for_writes = ""

    # 2026-05-11 refactor: scanner now owns its own bookkeeping. Pre-
    # refactor the wrapping coroutines (worker.py:run_indexing,
    # routers/indexing.py:_do_index) called start_repo_indexing /
    # complete_repo_indexing, and if any of those wrappers died (asyncio
    # task GC, agent restart, etc.) the work succeeded but the UI lied.
    # Now the unit-of-work owns its own status. Wrapper calls become
    # belt-and-suspenders (status helpers upsert, so dupes are no-ops).
    try:
        from workspace.status import start_repo_indexing as _start_rs
        _start_rs(project_id, repo_name, full_repo)
    except Exception as _bk:
        print(f"[scanner] status init failed for {project_id}/{repo_name}: {_bk}", flush=True)

    _ev(project_id, "repo.start", repo_name=repo_name,
        message=f"Indexing {full_repo}",
        details={"full_repo": full_repo, "branch": branch})

    def _book_error(msg: str) -> None:
        """Helper: every early-error return must flip repo_status to
        'error' so the project doesn't get stuck in 'indexing' forever.
        Idempotent — status helpers upsert.
        """
        try:
            from workspace.status import complete_repo_indexing as _crp
            _crp(project_id, repo_name, 0, msg[:500])
        except Exception as _e:
            print(f"[scanner] error-bookkeeping failed for {project_id}/{repo_name}: {_e}", flush=True)

    # If no token provided, try to get one from the project's tenant
    _token_source = None
    if token:
        _token_source = "caller"
    else:
        try:
            import asyncio  # noqa: I001
            import db as _db
            from api.github_app import get_token_for_tenant
            proj = _db.get_project(project_id)
            _tid = proj.get("tenant_id") if proj else None
            if _tid:
                try:
                    loop = asyncio.new_event_loop()
                    token = loop.run_until_complete(get_token_for_tenant(_tid))
                    loop.close()
                    if token:
                        _token_source = "github_app"
                except Exception as _te:
                    _ev(project_id, "token.app_lookup_failed",
                        repo_name=repo_name, level="warn",
                        message=f"GitHub App token lookup failed: {str(_te)[:200]}")
            if not token:
                token = get_github_token()
                if token:
                    _token_source = "global_pat"
        except Exception:
            token = get_github_token()
            if token:
                _token_source = "global_pat"

    if token:
        _ev(project_id, "token.resolved", repo_name=repo_name,
            message=f"Token source: {_token_source}",
            details={"source": _token_source, "length": len(token)})
    else:
        _ev(project_id, "token.missing", repo_name=repo_name, level="warn",
            message="No GitHub token available — clone will likely fail for private repos")

    def log(msg):
        print(f"[indexer] {msg}")
        if progress_callback:
            try:
                progress_callback(msg)
            except:
                pass

    # Guard: if branch is not a string (e.g. a callback passed by mistake), fix it
    if branch and not isinstance(branch, str):
        if callable(branch) and progress_callback is None:
            progress_callback = branch
        branch = None

    branch_info = f" @ {branch}" if branch else ""
    log(f"index_repo: {full_repo}{branch_info} (local clone mode)")

    if not full_repo or "/" not in full_repo:
        _book_error(f"Invalid repo path: '{full_repo}'")
        return {"ok": False, "files_indexed": 0, "message": f"❌ Invalid repo path: '{full_repo}' (expected 'owner/repo')"}

    try:
        from workspace.status import update_repo_progress
    except ImportError:
        update_repo_progress = None

    _heavy_slot = None   # heavy-index gate handle (released in the finally below)
    try:
        from workspace.local_repo import LocalRepoManager
        github_token = token or get_github_token()

        if update_repo_progress:
            update_repo_progress(project_id, repo_name, 5, "Preparing local repository...")
        log(f"Using LocalRepoManager for {full_repo}")

        clone_start = time.time()
        mgr = LocalRepoManager(project_id, {repo_name: full_repo}, github_token)

        # 2026-05-11 fix: stop guessing the branch.
        # Old behavior tried `main` → `master` → `develop` in sequence,
        # leaning on local_repo.clone()'s "branch-not-found" fallback as
        # the last resort. For repos whose default isn't any of those
        # three (Acme: `newversion`, `alex-ai-testing-lab`), this
        # wasted 3 failed clone attempts and produced a misleading
        # `clone.success Cloned branch 'main'` event (the local code
        # actually fell back to remote-default but the event still said
        # 'main'). Now we:
        #   1. Resolve the actual default branch via GitHub API if no
        #      caller-supplied branch is given.
        #   2. Pass that single branch to ensure_repo.
        #   3. After clone, read the real checked-out branch from git
        #      HEAD so the event reflects reality.
        resolved_branch = branch
        if resolved_branch:  # missing on GitHub -> repo default + heal (never raises)
            from workspace.branch_resolver import resolve_clone_branch  # noqa: PLC0415
            resolved_branch = resolve_clone_branch(full_repo, branch, token=github_token,
                                                   project_id=project_id, site="indexer")
        if not resolved_branch:
            try:
                resolved_branch = _github_default_branch(full_repo, github_token)
                if resolved_branch:
                    _ev(project_id, "branch.resolved", repo_name=repo_name,
                        message=f"GitHub default branch: {resolved_branch}",
                        details={"source": "github_api", "branch": resolved_branch})
            except Exception as _br_e:
                _ev(project_id, "branch.lookup_failed", repo_name=repo_name,
                    level="warn",
                    message="GitHub default-branch lookup failed — falling through to git's auto-detect",
                    error=str(_br_e)[:300])

        _ev(project_id, "clone.start", repo_name=repo_name,
            message=f"Cloning {full_repo}",
            details={"branch_target": resolved_branch or "<remote default>"})

        clone_path = None
        _attempt_start = time.time()
        try:
            # branch=None makes local_repo.clone() skip the `-b` flag and
            # let git pick the remote's default — no failed-attempt waste.
            clone_path = mgr.ensure_repo(repo_name, branch=resolved_branch, force_pull=True)
            _attempt_ms = int((time.time() - _attempt_start) * 1000)
            # Read the ACTUAL checked-out branch from HEAD — event must match reality.
            actual_branch = None
            try:
                actual_branch = mgr.get_current_branch(repo_name)
            except Exception:
                pass
            actual_branch = actual_branch or resolved_branch or "<remote default>"
            log(f"Repo ready on branch '{actual_branch}'")
            _ev(project_id, "clone.success", repo_name=repo_name,
                message=f"Cloned branch '{actual_branch}' in {_attempt_ms}ms",
                details={"branch": actual_branch,
                         "requested_branch": resolved_branch or "<auto>",
                         "duration_ms": _attempt_ms})
        except Exception as _br_err:
            _attempt_ms = int((time.time() - _attempt_start) * 1000)
            log(f"Clone failed: {_br_err}")
            _ev(project_id, "clone.failed", repo_name=repo_name, level="error",
                message=f"Clone failed after {_attempt_ms}ms",
                details={"branch_target": resolved_branch or "<remote default>",
                         "duration_ms": _attempt_ms,
                         "error_type": type(_br_err).__name__},
                error=str(_br_err)[:500])
            _book_error(f"clone failed: {str(_br_err)[:200]}")
            return {"ok": False, "files_indexed": 0, "message": f"❌ Failed to clone {full_repo}: {str(_br_err)[:200]}"}

        if not clone_path or not clone_path.exists():
            _ev(project_id, "clone.failed", repo_name=repo_name, level="error",
                message=f"Clone returned no usable path for {full_repo}",
                error="empty clone_path")
            _book_error(f"clone returned no path for {full_repo}")
            return {"ok": False, "files_indexed": 0, "message": f"❌ Failed to clone {full_repo}"}

        clone_time_ms = int((time.time() - clone_start) * 1000)
        log(f"Local repo ready in {clone_time_ms}ms at {clone_path}")

        # ─── Delta planning ────────────────────────────────────────────────
        # Decide between FULL re-index and DELTA (only changed files).
        # Tradeoffs from founder ask 2026-05-11:
        #   1. No prior SHA → FULL (first run; nothing to diff against)
        #   2. Branch changed → FULL (mixed deltas across branches corrupt)
        #   3. force_full=True → operator override for suspected corruption
        # Plus: SHA unchanged → NO-OP (skip whole pipeline); diff errors
        # (eg shallow clone missing last_sha) → fall back to FULL safely.
        from workspace.safe_subprocess import safe_run as _safe_run
        current_sha = None
        try:
            _r = _safe_run(["git", "rev-parse", "HEAD"],
                           cwd=str(clone_path), deadline_seconds=15)
            if _r.ok:
                current_sha = (_r.stdout or "").strip()
        except Exception:
            current_sha = None
        # actual_branch was computed above after clone.success
        prior_meta = None
        try:
            _mdb = get_db()
            try:
                prior_meta = _mdb.get_meta(project_id, repo_name)
            finally:
                _mdb.close()
        except Exception:
            prior_meta = None

        delta_mode = False
        changed_files: list[str] | None = None
        deleted_files: list[str] = []
        _full_reason = None
        _wanted = _coverage.wanted_fn(SKIP_PATHS, CODE_EXTS, INFRA_FILENAMES, MAX_FILE_SIZE)

        if force_full:
            _full_reason = "force_full=True"
        elif not prior_meta or not prior_meta.get("last_indexed_sha"):
            _full_reason = "no prior indexed SHA"
        elif prior_meta.get("last_indexed_branch") and \
                prior_meta.get("last_indexed_branch") != actual_branch:
            _full_reason = (
                f"branch change: {prior_meta.get('last_indexed_branch')!r} → "
                f"{actual_branch!r}"
            )
        elif current_sha and current_sha == prior_meta.get("last_indexed_sha") and (
                _heal := _coverage.reconcile(clone_path, project_id, repo_name,
                                             wanted=_wanted, ev=_ev)):
            # Same SHA but indexable files MISSING (old skip rule, killed pass) → heal as delta.
            changed_files, deleted_files, delta_mode = list(_heal), [], True
        elif current_sha and current_sha == prior_meta.get("last_indexed_sha"):
            # Repo is exactly at the SHA we last indexed — nothing to do.
            _ev(project_id, "delta.noop", repo_name=repo_name,
                message=f"Repo unchanged since last index (SHA {current_sha[:8]}) — skipping",
                details={"sha": current_sha,
                         "prior_file_count": prior_meta.get("file_count")})
            # Refresh repo_status updated_at so the watchdog doesn't kill it.
            try:
                from workspace.status import complete_repo_indexing as _crp
                _crp(project_id, repo_name,
                     int(prior_meta.get("file_count") or 0), None)
            except Exception:
                pass
            return {
                "ok": True,
                "files_indexed": int(prior_meta.get("file_count") or 0),
                "message": f"✅ No changes since last index ({current_sha[:8]})",
                "no_op": True, "at_head": True,
                "clone_time_ms": clone_time_ms,
                "total_time_ms": int((time.time() - start_time) * 1000),
            }
        else:
            delta = _compute_git_delta(clone_path, prior_meta["last_indexed_sha"], current_sha,
                                       fetch=_authed_fetcher(mgr, repo_name, clone_path))
            if delta is None:
                _full_reason = "git diff failed (shallow clone or stale SHA)"
                _ev(project_id, "delta.compute_failed", repo_name=repo_name,
                    level="warn",
                    message="Could not compute git diff — running full re-index instead",
                    details={"from_sha": prior_meta["last_indexed_sha"],
                             "to_sha": current_sha})
            else:
                changed_files, deleted_files = delta
                delta_mode = True
                changed_files = list(changed_files) + _coverage.reconcile(
                    clone_path, project_id, repo_name, wanted=_wanted,
                    already=list(changed_files) + list(deleted_files), ev=_ev)
                _ev(project_id, "delta.computed", repo_name=repo_name,
                    message=(
                        f"Δ {len(changed_files)} changed, "
                        f"{len(deleted_files)} deleted since "
                        f"{prior_meta['last_indexed_sha'][:8]}"
                    ),
                    details={"changed_count": len(changed_files),
                             "deleted_count": len(deleted_files),
                             "from_sha": prior_meta["last_indexed_sha"],
                             "to_sha": current_sha})
                if not changed_files and not deleted_files:
                    # Diff is empty (eg merge commit with no file changes)
                    _ev(project_id, "delta.noop", repo_name=repo_name,
                        message="Diff is empty — nothing to re-index",
                        details={"from_sha": prior_meta["last_indexed_sha"],
                                 "to_sha": current_sha})
                    try:
                        from workspace.status import complete_repo_indexing as _crp
                        _crp(project_id, repo_name,
                             int(prior_meta.get("file_count") or 0), None)
                    except Exception:
                        pass
                    # Bump stored SHA so future runs short-circuit at noop — WITH the tenant: the
                    # tenant-less upsert hit index_meta.tenant_id NOT NULL, was swallowed, the SHA
                    # never moved and the drift sweep re-indexed every 15 min (loopfix 2026-11-10).
                    _at_head = _coverage.stamp_meta(get_db, project_id, repo_name, full_repo,
                                                    int(prior_meta.get("file_count") or 0), current_sha, actual_branch,
                                                    _tenant_id_for_writes, ev=_ev)
                    return {
                        "ok": True, "at_head": _at_head,
                        "files_indexed": int(prior_meta.get("file_count") or 0),
                        "message": f"✅ No file changes between commits ({current_sha[:8]})",
                        "no_op": True,
                        "clone_time_ms": clone_time_ms,
                        "total_time_ms": int((time.time() - start_time) * 1000),
                    }

        if _full_reason:
            _ev(project_id, "delta.skipped", repo_name=repo_name,
                message=f"Running FULL re-index: {_full_reason}",
                details={"reason": _full_reason})

        _heavy_slot = _heavy_gate.acquire_if_heavy(  # one heavy re-index at a time, queued
            project_id, repo_name, _full_reason, delta_mode, len(changed_files or []), ev=_ev, log=log)

        if update_repo_progress:
            update_repo_progress(project_id, repo_name, 30,
                                 "Scanning changed files..." if delta_mode else "Scanning files...")

        # Walk the local clone and collect files.
        # In DELTA mode we only read changed paths (often a handful) instead
        # of rglobbing the whole tree — the main win of this whole feature.
        file_contents = []
        _atlas_extra: list = []        # > MAX_FILE_SIZE: atlas-only (no FTS/vectors)
        _atlas_removed: list = list(deleted_files or [])  # atlas rows to drop
        _total_files_seen = 0
        _skipped_exts = set()

        if delta_mode and changed_files is not None:
            for rel_path in changed_files:
                fp = clone_path / rel_path
                if not fp.is_file():
                    _atlas_removed.append(rel_path)
                    continue
                _total_files_seen += 1
                if _is_skipped_path(rel_path, SKIP_PATHS):
                    _atlas_removed.append(rel_path)
                    continue
                fname = Path(rel_path).name
                if not any(rel_path.endswith(ext) for ext in CODE_EXTS) and fname not in INFRA_FILENAMES:
                    ext = Path(fname).suffix
                    if ext:
                        _skipped_exts.add(ext)
                    _atlas_removed.append(rel_path)
                    continue
                try:
                    _sz = fp.stat().st_size
                except OSError:
                    _atlas_removed.append(rel_path)
                    continue
                if _sz > MAX_FILE_SIZE:
                    _big = _atlas_lane.read_large(fp, rel_path, _sz)
                    if _big is not None:
                        _atlas_extra.append((rel_path, _big))
                        continue
                    # grew past every cap: its old atlas rows are stale → drop them
                    _atlas_removed.append(rel_path)
                    continue
                try:
                    text = fp.read_text(encoding="utf-8", errors="replace")
                    file_contents.append((rel_path, text))
                except Exception:
                    _atlas_removed.append(rel_path)
                    continue
            # Skip the full-rglob walk — we're done.
            log(f"Delta walk: {len(file_contents)} files to re-process, {len(deleted_files)} to delete")
            _ev(project_id, "walk.complete", repo_name=repo_name,
                message=(
                    f"Delta walk: {len(file_contents)} files to re-process, "
                    f"{len(deleted_files)} to delete"
                ),
                details={"mode": "delta", "to_process": len(file_contents),
                         "to_delete": len(deleted_files),
                         "skipped_extensions": sorted(_skipped_exts)[:30]})
            # Fall through to the FTS/vectors/atlas phases with this trimmed
            # file_contents. The early-return checks for "empty + total>0"
            # would incorrectly mark this as "no supported files" in delta
            # mode — so we skip those checks below by short-circuiting here.
            # If file_contents is empty AND deleted_files is empty, the
            # earlier delta.noop path already returned. If file_contents is
            # empty but deleted_files is not, that's a delete-only commit —
            # process the deletes and exit successfully.
            if not file_contents and not deleted_files and not _atlas_extra and not _atlas_removed:
                # Nothing indexable changed: still advance the SHA (else every run replays it).
                _coverage.stamp_meta(get_db, project_id, repo_name, full_repo,
                                     int((prior_meta or {}).get("file_count") or 0), current_sha,
                                     actual_branch, _tenant_id_for_writes, ev=_ev)
                return {"ok": True, "files_indexed": 0,
                        "message": "No effective changes", "no_op": True}
            # 2026-10-29: large-file-only / removal-only deltas used to return here (atlas never
            # saw v1API ReportsService.cs, SHA stuck) — they now fall through to the atlas pass.
            # Continue to DB-clear-delete + FTS-insert below.

        if not delta_mode:
            for file_path in clone_path.rglob("*"):
                if not file_path.is_file():
                    continue
                _total_files_seen += 1

                # Get relative path
                rel_path = str(file_path.relative_to(clone_path))

                # Skip paths we don't want
                if _is_skipped_path(rel_path, SKIP_PATHS):
                    continue

                # Check extension or exact filename (for extensionless infra files)
                fname = Path(rel_path).name
                if not any(rel_path.endswith(ext) for ext in CODE_EXTS) and fname not in INFRA_FILENAMES:
                    ext = Path(fname).suffix
                    if ext:
                        _skipped_exts.add(ext)
                    continue

                # Check file size (oversized source → atlas-only lane)
                try:
                    _sz = file_path.stat().st_size
                except OSError:
                    continue
                if _sz > MAX_FILE_SIZE:
                    _big = _atlas_lane.read_large(file_path, rel_path, _sz)
                    if _big is not None:
                        _atlas_extra.append((rel_path, _big))
                    continue

                # Read file content
                try:
                    text = file_path.read_text(encoding="utf-8", errors="replace")
                    file_contents.append((rel_path, text))
                except Exception:
                    continue  # Skip unreadable files

            log(f"Found {len(file_contents)} files to index (scanned {_total_files_seen} total, skipped extensions: {sorted(_skipped_exts)[:20]})")
            _ev(project_id, "walk.complete", repo_name=repo_name,
                message=f"Walked {_total_files_seen} files, kept {len(file_contents)}",
                details={"total_seen": _total_files_seen, "kept": len(file_contents),
                         "skipped_extensions": sorted(_skipped_exts)[:30]})

        if not delta_mode and len(file_contents) == 0 and _total_files_seen > 0:
            _ev(project_id, "walk.no_supported_files", repo_name=repo_name, level="error",
                message="Repo cloned but contains no files matching CODE_EXTS",
                details={"total_seen": _total_files_seen,
                         "skipped_extensions": sorted(_skipped_exts)[:30]})
            _book_error("repo has no files matching CODE_EXTS")
            return {
                "ok": False, "files_indexed": 0,
                "message": f"❌ Scanned {_total_files_seen} files but none matched supported extensions. Skipped: {sorted(_skipped_exts)[:10]}",
            }
        if not delta_mode and _total_files_seen == 0:
            _ev(project_id, "walk.empty_clone", repo_name=repo_name, level="error",
                message=f"Clone directory is empty: {clone_path}",
                error="empty clone")
            _book_error("clone directory is empty")
            return {
                "ok": False, "files_indexed": 0,
                "message": f"❌ Clone directory is empty — repo may have no files or clone failed silently: {clone_path}",
            }

        # Secret redaction (2026-10-26): ONE pass over every file text before
        # it reaches code_index, code_embeddings or the atlas extractors.
        # Config files (appsettings*.json, .env*, *.config …) get every value
        # masked; elsewhere vendor tokens / key=value secrets are replaced
        # with «redacted:<type>». Counts only — never the values.
        file_contents, _redact_hits = _redact_file_texts(file_contents)
        _atlas_extra, _redact_hits_big = _redact_file_texts(_atlas_extra)
        if _redact_hits or _redact_hits_big:
            _ev(project_id, "redaction.applied", repo_name=repo_name,
                message=f"Redacted {_redact_hits + _redact_hits_big} secret-like values before indexing",
                details={"files": _redact_hits + _redact_hits_big})

        if update_repo_progress:
            update_repo_progress(project_id, repo_name, 50, "Inserting into database...")

        # Database operations
        index_start = time.time()
        indexed = 0
        errors = []
        db = get_db()
        total_files = len(file_contents)

        try:
            if delta_mode:
                # Targeted clear: just the changed + deleted files. The
                # rest of the index stays exactly as it was.
                for _dp in deleted_files:
                    try:
                        db.clear_file(project_id, repo_name, _dp)
                    except Exception:
                        pass
                # Re-cleared paths for changed files happens implicitly
                # because clear_file is called per-file below in the loop.
                _ev(project_id, "db.insert_start", repo_name=repo_name,
                    message=(
                        f"Delta: writing {total_files} changed files into FTS, "
                        f"removing {len(deleted_files)} deleted"
                    ),
                    details={"mode": "delta",
                             "to_process": total_files,
                             "to_delete": len(deleted_files)})
            else:
                db.clear_repo(project_id, repo_name)
                # DUPLICATE PREVENTION: Clean up any other projects that indexed the same repo
                db.clear_duplicates_by_full_repo(project_id, full_repo)
                _ev(project_id, "db.insert_start", repo_name=repo_name,
                    message=f"Writing {total_files} files into FTS index",
                    details={"mode": "full", "total": total_files})
            for idx, (rel_path, text) in enumerate(file_contents):
                try:
                    # In delta mode, wipe just this file's prior chunks first.
                    if delta_mode:
                        db.clear_file(project_id, repo_name, rel_path)
                    # Split large files into chunks (512 lines per chunk)
                    lines = text.split("\n")
                    chunk_size = 512
                    for i in range(0, len(lines), chunk_size):
                        chunk = "\n".join(lines[i:i+chunk_size])
                        chunk_path = f"{rel_path}#L{i+1}" if len(lines) > chunk_size else rel_path
                        db.insert_chunk(project_id, repo_name, chunk_path, chunk,
                                        tenant_id=_tenant_id_for_writes)
                    indexed += 1

                    # Update progress every 100 files (50-90% range for DB insert)
                    if update_repo_progress and (idx + 1) % 100 == 0:
                        pct = 50 + int((idx + 1) / total_files * 40)
                        update_repo_progress(project_id, repo_name, pct, f"Indexing ({idx+1}/{total_files})")
                    # Live-tail heartbeat every fts-progress-every files.
                    if (idx + 1) % 200 == 0:
                        _ev(project_id, "db.insert_progress", repo_name=repo_name,
                            message=f"Inserted {idx + 1}/{total_files} files into FTS",
                            details={"processed": idx + 1, "total": total_files,
                                     "errors": len(errors)})
                except Exception as e:
                    errors.append(f"{rel_path}: {e}")

            # In delta mode, preserve the prior file_count (we only re-indexed
            # a subset; total file count should reflect the whole repo). In
            # full mode use `indexed` directly. Also persist current SHA + branch.
            _store_file_count = indexed
            if delta_mode and prior_meta:
                _store_file_count = max(int(prior_meta.get("file_count") or 0),
                                        indexed)
            # SHA/branch stamped only AFTER the atlas pass (a pass killed mid-atlas left
            # index_meta claiming a commit the atlas never saw). None = keep prior.
            db.update_meta(project_id, repo_name, full_repo, _store_file_count,
                           last_indexed_sha=None,
                           last_indexed_branch=None,
                           tenant_id=_tenant_id_for_writes)
            db.commit()
            _ev(project_id, "db.insert_complete", repo_name=repo_name,
                message=(
                    f"Delta: {indexed} files re-indexed, {len(deleted_files)} deleted"
                    if delta_mode else
                    f"Inserted {indexed} files into FTS index"
                ),
                details={"files_indexed": indexed, "errors": len(errors),
                         "mode": "delta" if delta_mode else "full"})

            if update_repo_progress:
                update_repo_progress(project_id, repo_name, 95, "Finalizing...")
        finally:
            db.close()

        index_time_ms = int((time.time() - index_start) * 1000)

        _vectors_pass(project_id, repo_name, file_contents, _ev, update_repo_progress)

        # Generate REPO_MAP
        try:
            from .repo_map import generate_repo_map
            generate_repo_map(project_id, repo_name)
            _ev(project_id, "repo_map.complete", repo_name=repo_name,
                message="Directory map generated")
        except Exception as map_err:
            log(f"REPO_MAP generation failed (non-critical): {map_err}")
            _ev(project_id, "repo_map.failed", repo_name=repo_name, level="warn",
                message="Repo map generation failed (non-critical)",
                error=str(map_err)[:300])

        # Atlas extraction (Phase 2) — per-file nodes, the repo-level route pass
        # and removed-file cleanup live in indexer/atlas_lane.py. Cross-project
        # links come from atlas.linker after all repos index (index_project).
        _atlas_ok = _atlas_lane.run_atlas_pass(
            project_id=project_id, repo_name=repo_name, clone_path=clone_path,
            files=file_contents, extra=_atlas_extra, removed=_atlas_removed,
            skip_paths=SKIP_PATHS, log=log, ev=_ev)
        # Failed atlas on a DELTA keeps the old SHA (next run retries); FULL stamps anyway.
        if _atlas_ok is not False or not delta_mode:
            _coverage.stamp_meta(get_db, project_id, repo_name, full_repo, _store_file_count,
                                 current_sha, actual_branch, _tenant_id_for_writes, ev=_ev)

        total_time_ms = int((time.time() - start_time) * 1000)
        msg = f"✅ Indexed {indexed} files in {total_time_ms}ms (clone: {clone_time_ms}ms, index: {index_time_ms}ms)"
        if errors:
            msg += f" (⚠️ {len(errors)} errors)"

        log(msg)
        _ev(project_id, "repo.complete", repo_name=repo_name,
            message=msg,
            details={"files_indexed": indexed, "clone_ms": clone_time_ms,
                     "index_ms": index_time_ms, "total_ms": total_time_ms,
                     "errors": len(errors)})

        # 2026-05-11 SAFETY NET: write repo_status + project_status from
        # the source of truth (this function's own success state). Without
        # this, runs that bypass worker.py:run_indexing (eg the cron's
        # in-process fallback when ARQ pool is degraded, or any caller
        # that invokes index_repo directly without the wrapper) leave
        # repo_status stuck at 'pending'/files=0/progress=95 and never
        # create the project_status row — readiness widget shows 0% for
        # a fully-indexed repo. The status helpers upsert, so the worker
        # also calling complete_repo_indexing is idempotent.
        try:
            from workspace.status import complete_repo_indexing as _crp
            _crp(project_id, repo_name, indexed, None)
        except Exception as _book_err:
            _ev(project_id, "bookkeeping.failed", repo_name=repo_name,
                level="warn",
                message="Status table write failed (indexing itself succeeded)",
                error=str(_book_err)[:300])

        return {
            "ok": True,
            "files_indexed": indexed,
            "message": msg,
            "clone_time_ms": clone_time_ms,
            "index_time_ms": index_time_ms,
            "total_time_ms": total_time_ms,
            "errors": errors[:5]
        }

    except subprocess.TimeoutExpired:
        _ev(project_id, "repo.timeout", repo_name=repo_name, level="error",
            message=f"Clone timed out for {full_repo}",
            error="git clone exceeded deadline")
        _book_error(f"clone timed out for {full_repo}")
        return {"ok": False, "files_indexed": 0, "message": f"❌ Clone timed out after 120s for {full_repo}"}
    except FileNotFoundError:
        _ev(project_id, "repo.git_missing", repo_name=repo_name, level="error",
            message="git binary not found in worker container",
            error="FileNotFoundError")
        _book_error("git binary missing")
        return {"ok": False, "files_indexed": 0, "message": "❌ Git not installed. Please install git."}
    except Exception as e:
        import traceback
        err_msg = str(e) or type(e).__name__
        log(f"Error indexing {full_repo}: {err_msg}")
        print(traceback.format_exc())
        _ev(project_id, "repo.crashed", repo_name=repo_name, level="error",
            message=f"Indexing crashed: {err_msg[:200]}",
            details={"exception_type": type(e).__name__},
            error=err_msg[:500])
        _book_error(err_msg)
        return {"ok": False, "files_indexed": 0, "message": f"❌ Error: {err_msg}"}
    finally:
        if _heavy_slot is not None:
            _heavy_slot.release()


def _normalize_repo(url: str) -> str:
    """Convert any GitHub URL to owner/repo format"""
    url = url.strip()
    if url.startswith("git@github.com:"):
        url = url[len("git@github.com:"):]
    elif "github.com/" in url:
        url = url.split("github.com/", 1)[1]
    if url.endswith(".git"):
        url = url[:-4]
    return url


def index_project(project_id: str, project: dict, token: str = None) -> list[dict]:
    """Indexes all repos for a project"""
    results = []
    for repo_name, raw_repo in project.get("repos", {}).items():
        # Handle both string and dict repo formats
        if isinstance(raw_repo, dict):
            full_repo = _normalize_repo(raw_repo.get("url", ""))
            branch = raw_repo.get("branch")  # May be None
        else:
            full_repo = _normalize_repo(str(raw_repo))
            branch = None

        if not full_repo:
            results.append({"repo": repo_name, "ok": False, "message": "No repo URL"})
            continue

        branch_info = f" @ {branch}" if branch else ""
        print(f"[indexer] Indexing {project_id}/{repo_name} ({full_repo}{branch_info})...")
        r = index_repo(project_id, repo_name, full_repo, token=token, branch=branch)
        r["repo"] = repo_name
        results.append(r)
        print(f"[indexer] {r['message']}")

    # ── Atlas linker pass (Phase 3) ──────────────────────────────
    # After every repo in this project finishes its per-repo extraction,
    # run the cross-project linker over the whole workspace. The linker
    # is idempotent — running it after each project just keeps links
    # fresh as projects' atlas rows arrive. Non-critical: failures
    # are logged but don't break indexing.
    try:
        tenant_id = project.get("tenant_id")
        workspace_id = project.get("workspace_id")
        if tenant_id and workspace_id:
            from atlas import link_workspace
            link_summary = link_workspace(tenant_id, workspace_id)
            print(
                f"[indexer] atlas linker: workspace={workspace_id[:18]} "
                f"shares_table={link_summary.get('shares_table', 0)} "
                f"endpoint_reads_table={link_summary.get('endpoint_reads_table', 0)} "
                f"errors={link_summary.get('errors', 0)}",
                flush=True,
            )
    except Exception as link_err:
        print(f"[indexer] atlas linker failed (non-critical): {link_err}", flush=True)
    return results


# ═══════════════════════════════════════════════════════════════════════════
# Query Functions
# ═══════════════════════════════════════════════════════════════════════════

def search_code(project_id: str, query: str, limit: int = 20) -> list:
    """Search indexed code using full-text search."""
    db = get_db()
    try:
        return db.search(project_id, query, limit)
    finally:
        db.close()


def get_index_status(project_id: str) -> list[dict]:
    """Returns indexing status for all project repos."""
    db = get_db()
    try:
        return db.get_index_status(project_id)
    finally:
        db.close()


def get_index_stats(project_id: str) -> dict:
    """Returns tech stack from indexed files."""
    db = get_db()
    try:
        return db.get_index_stats(project_id)
    finally:
        db.close()
