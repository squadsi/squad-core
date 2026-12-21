"""integrations/build_source.py — workspace → S3 source uploader for CodeBuild.

The agent's workspace lives at /workspaces/exec/<spec_id>/<repo>/. This
module turns it into a zip and uploads to the source bucket so CodeBuild
can pull it as `sourceLocationOverride`.

Hard rules:
  - The customer's repo is NEVER mutated. We zip a snapshot, upload it,
    delete the S3 object on build complete. The on-disk workspace stays
    untouched (the agent itself owns its lifecycle).
  - .git, node_modules, and other build artifacts are EXCLUDED from the
    zip. CodeBuild reinstalls them deterministically via buildspec.
  - Per-build object key includes the build_id so concurrent builds in
    the same spec don't collide.
  - 24h S3 lifecycle on the bucket is the safety net; we delete on
    success/failure ourselves to keep storage minimal.

Public surface:
  upload_workspace(workspace_path, spec_id, build_label) -> S3SourceRef
  delete_source(s3_ref)                                   -> bool
  cleanup_spec_sources(spec_id)                            -> int

Errors are logged and surfaced as `S3SourceRef.error`; nothing raises.
"""
from __future__ import annotations

import os
import time
import zipfile
from dataclasses import dataclass
from typing import Optional

# Files / dirs to exclude from the zip — these are either secrets, huge
# build artifacts, or things CodeBuild reinstalls. Match by path
# component, not extension.
_EXCLUDE_DIRS = frozenset({
    ".git",
    "node_modules",
    ".next",
    ".angular",
    ".nuxt",
    ".cache",
    ".pytest_cache",
    "__pycache__",
    "dist",
    "build",
    "bin",
    "obj",
    ".vs",
    ".idea",
    ".vscode",
    "coverage",
    ".nyc_output",
    "target",            # Rust / Java
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
})

_EXCLUDE_FILES = frozenset({
    ".DS_Store",
    "Thumbs.db",
    "squadcode.log",
    # SquadCode-internal + secret patterns are enforced via
    # security.squadcode_artifacts.is_denied_path() below. This set
    # only holds files that are NOT SquadCode/secret (CI artifacts,
    # OS noise). Don't add `.env` or `.sq_askpass.sh` here — they're
    # already in the shared deny module and would drift if duplicated.
})

_EXCLUDE_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".class",
    ".o",
    ".so",
    ".dll",
    ".log",
    ".swp",
)


# ── Result type ─────────────────────────────────────────────────────────

@dataclass
class S3SourceRef:
    """Where the build source lives in S3 + housekeeping fields."""
    bucket: str
    key: str
    size_bytes: int = 0
    file_count: int = 0
    upload_seconds: float = 0.0
    error: Optional[str] = None

    @property
    def location(self) -> str:
        """The string CodeBuild expects in `sourceLocationOverride`:
        `<bucket>/<key>` (no s3:// prefix)."""
        return f"{self.bucket}/{self.key}"

    @property
    def ok(self) -> bool:
        return self.error is None and self.size_bytes > 0


# ── Helpers ─────────────────────────────────────────────────────────────

def _should_skip_dir(name: str) -> bool:
    return name in _EXCLUDE_DIRS or name.startswith(".")


def _should_skip_file(name: str) -> bool:
    if name in _EXCLUDE_FILES:
        return True
    if any(name.endswith(s) for s in _EXCLUDE_SUFFIXES):
        return True
    # Shared deny module: SquadCode-internal + secret patterns. Catches
    # .sq_*, _squadcode_*, .env*, *.pem, *.key, credentials*, id_rsa,
    # etc. — single source of truth shared with claude_runner cleanup.
    try:
        from security.squadcode_artifacts import is_denied_path
        if is_denied_path(name):
            return True
    except Exception:
        # Defensive: if the deny module breaks at import (shouldn't),
        # fall back to the static lists above. Better-than-zero coverage.
        pass
    return False


def _make_zip(workspace: str, dest_path: str) -> tuple[int, int]:
    """Zip the workspace at `workspace` into `dest_path`. Returns
    (bytes, file_count). Filters out excluded dirs / files. Symlinks
    are followed for normal files but skipped if they point outside
    the workspace (defensive)."""
    n_files = 0
    # Use realpath so the symlink-safety check works on macOS where /tmp
    # → /private/tmp; otherwise every file's resolved path fails the
    # startswith() check against an unresolved workspace.
    workspace = os.path.realpath(workspace)
    with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, dirs, files in os.walk(workspace):
            # Filter excluded dirs in-place so os.walk doesn't descend
            dirs[:] = [d for d in dirs if not _should_skip_dir(d)]
            for f in files:
                if _should_skip_file(f):
                    continue
                full = os.path.join(root, f)
                # Symlink safety: resolve and reject if outside workspace
                try:
                    resolved = os.path.realpath(full)
                    if not resolved.startswith(workspace):
                        continue
                except Exception:
                    continue
                rel = os.path.relpath(full, workspace)
                try:
                    zf.write(full, arcname=rel)
                    n_files += 1
                except (OSError, ValueError) as e:
                    print(f"[build_source] skip {rel}: {e}", flush=True)
    size = os.path.getsize(dest_path)
    return size, n_files


def _key_for(spec_id: str, build_label: str, workspace_path: str = "") -> str:
    """S3 object key. Per-spec namespace; the leaf is unique PER UPLOAD.

    2026-10-31 (Acme es84): a multi-repo spec preflights every repo
    in parallel with the SAME label (`build_initial`), so both uploads
    went to `spec-<id>/build_initial.zip` — the last writer won and the
    other repo's CodeBuild compiled the wrong tree (AI repo build ran
    `dotnet build AcmeAIService.csproj` against V1's acme.sln
    → MSB1009, reported as a customer NuGet problem). The leaf now
    carries a workspace discriminator (sha1 of the path → which repo)
    plus a random suffix (two runs of the same repo never collide
    either). delete_source() deletes by the returned ref.key and
    cleanup_spec_sources() by prefix, so both keep working."""
    import hashlib
    import uuid
    safe_spec = (spec_id or "anon").replace("/", "_")[:80]
    safe_label = (build_label or str(int(time.time()))).replace("/", "_")[:60]
    ws = hashlib.sha1((workspace_path or "").encode("utf-8")).hexdigest()[:8]
    return f"spec-{safe_spec}/{safe_label}-{ws}-{uuid.uuid4().hex[:8]}.zip"


# ── Public API ──────────────────────────────────────────────────────────

def upload_workspace(
    *,
    workspace_path: str,
    spec_id: str,
    build_label: str,
) -> S3SourceRef:
    """Zip the workspace and upload to the configured source bucket.

    Returns an S3SourceRef. Check `.ok` before passing to CodeBuild.
    On failure, `error` carries the reason and `.ok` is False — caller
    should fall back to local-build path.
    """
    from integrations import codebuild  # circular-safe (lazy)

    if not codebuild._boto_available():
        return S3SourceRef(bucket="", key="", error="boto3 unavailable")

    bucket = codebuild.source_bucket()
    if not bucket:
        return S3SourceRef(bucket="", key="", error="source bucket not configured")
    if not workspace_path or not os.path.isdir(workspace_path):
        return S3SourceRef(bucket=bucket, key="", error=f"workspace not found: {workspace_path}")

    key = _key_for(spec_id, build_label, os.path.realpath(workspace_path))
    started = time.time()

    # Zip to a sibling tmp file so we don't pollute the workspace itself.
    import tempfile
    tmp_fd, tmp_path = tempfile.mkstemp(prefix="sqcb-", suffix=".zip")
    os.close(tmp_fd)
    try:
        size, n_files = _make_zip(workspace_path, tmp_path)
        if size == 0 or n_files == 0:
            return S3SourceRef(
                bucket=bucket, key=key,
                error="empty workspace after exclusion filters",
            )

        s3 = codebuild._client("s3")
        try:
            s3.upload_file(
                Filename=tmp_path,
                Bucket=bucket,
                Key=key,
                ExtraArgs={
                    "ServerSideEncryption": "AES256",
                    "ContentType": "application/zip",
                    "Metadata": {
                        "spec-id": (spec_id or "anon")[:120],
                        "build-label": (build_label or "")[:120],
                    },
                },
            )
        except Exception as e:  # noqa: BLE001
            print(f"[build_source] S3 upload failed: {e}", flush=True)
            return S3SourceRef(bucket=bucket, key=key, error=f"upload failed: {e}")

        elapsed = time.time() - started
        print(
            f"[build_source] uploaded {n_files} files / "
            f"{size//1024} KB to s3://{bucket}/{key} in {elapsed:.1f}s",
            flush=True,
        )
        return S3SourceRef(
            bucket=bucket, key=key,
            size_bytes=size, file_count=n_files,
            upload_seconds=elapsed,
        )
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def delete_source(ref: S3SourceRef) -> bool:
    """Delete the S3 object now that the build is complete.

    Idempotent — deleting a missing key returns success. Lifecycle rule
    is the safety net; this keeps storage minimal during normal runs.
    """
    if not ref or not ref.bucket or not ref.key:
        return False
    from integrations import codebuild
    if not codebuild._boto_available():
        return False
    s3 = codebuild._client("s3")
    try:
        s3.delete_object(Bucket=ref.bucket, Key=ref.key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[build_source] delete failed for s3://{ref.bucket}/{ref.key}: {e}", flush=True)
        return False


def cleanup_spec_sources(spec_id: str) -> int:
    """Delete every S3 object under spec-<spec_id>/. Used on spec cancel
    or session cleanup. Returns count deleted (0 on no-op or error)."""
    if not spec_id:
        return 0
    from integrations import codebuild
    if not codebuild._boto_available():
        return 0
    bucket = codebuild.source_bucket()
    if not bucket:
        return 0

    s3 = codebuild._client("s3")
    prefix = f"spec-{spec_id.replace('/', '_')[:80]}/"
    n = 0
    try:
        token = None
        while True:
            kwargs = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                kwargs["ContinuationToken"] = token
            resp = s3.list_objects_v2(**kwargs)
            objs = resp.get("Contents") or []
            if not objs:
                break
            keys = [{"Key": o["Key"]} for o in objs]
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
            n += len(keys)
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
    except Exception as e:  # noqa: BLE001
        print(f"[build_source] cleanup_spec_sources failed for {spec_id}: {e}", flush=True)
    return n
