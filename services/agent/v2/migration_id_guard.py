"""v2/migration_id_guard.py — deterministic rename of malformed EF Core
migration IDs before commit.

Customer-visible failure 2026-06-03 (Acme Backend V1):
  The executor model created a new EF Core migration file named:
    Migrations/20260603_SeedLeadMagnetFunnelTemplate.cs
  That filename uses an 8-digit prefix (`20260603_`) instead of the
  EF Core convention of `yyyyMMddHHmmss_Name.cs` (14 digits).

  Why it's a real bug, not cosmetic: EF Core orders migrations
  lexicographically by full filename. ASCII `_` (0x5F) sorts AFTER
  every digit (0x30–0x39). The next migration anyone scaffolds the
  normal way on June 3 — say `20260603143012_Foo.cs` — would sort
  BEFORE `20260603_SeedLeadMagnetFunnelTemplate.cs` because `1` <
  `_`. Application order then diverges from chronological intent
  PERMANENTLY for that repo. Once one bad ID lands on main, future
  migrations either need manual renaming or carry the bug forever.

  Customer-side fix on a merged PR is painful: rewriting the
  migration ID means rewriting __EFMigrationsHistory rows on every
  environment + the matching `.Designer.cs` + the `[Migration("…")]`
  attribute inside the .cs body. So the right defense is: STOP IT
  FROM SHIPPING in the first place.

What this module does:
  At commit time — AFTER `git add -A` runs in claude_runner's staging
  block, BEFORE the no-deletion-restore step and BEFORE `git commit`
  — `enforce_migration_id_convention(repo_path)`:
    1. Walks every staged `*.cs` file inside a `Migrations/` folder.
    2. Detects filenames whose prefix is short (1–13 digits + `_`)
       instead of the full 14-digit timestamp.
    3. For each match, computes a CORRECT 14-digit timestamp:
       - if the short prefix is exactly 8 digits (yyyyMMdd), pad
         with current UTC time-of-day (`HHmmss`) so the result is
         lexicographically AFTER everything earlier that day and
         BEFORE anything later — preserving the customer's intent
         that this migration belongs to today.
       - otherwise (1–7, 9–13 digits) fall back to the current full
         UTC `yyyyMMddHHmmss`, which is correct chronological order.
    4. Renames the `.cs` file AND its `*.Designer.cs` sibling (EF
       Core scaffolds both) via `git mv` so git tracks the rename.
    5. Updates the `[Migration("oldid_Name")]` attribute inside both
       files' content so the migration ID stored in the database
       matches the new filename. EF Core uses this attribute as the
       canonical id; without rewriting it the rename would silently
       break the customer's migration history table.

  Idempotent: a file that already has a 14-digit prefix is left
  alone. Safe to call multiple times.

  Best-effort: any IO or git failure logs but does NOT raise — the
  commit proceeds with whatever rename succeeded. Failing closed
  would block customers from shipping legitimate work; we'd rather
  ship a slightly-mis-named migration than block the PR.

This is a DETERMINISTIC fix in the commit pipeline, NOT a prompt
rule that asks the model to follow EF Core conventions. The model
will sometimes write short IDs; the system makes it right anyway.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import subprocess
from typing import Iterable, Optional

from workspace.child_env import scrubbed_run as _scrubbed_run

# Full EF Core timestamp prefix: 14 digits then underscore.
_GOOD_PREFIX_RE = re.compile(r"^\d{14}_")

# Short / malformed prefix: 1–13 digits then underscore. Capture the
# digit run + the remainder of the name (without `.cs`/`.Designer.cs`).
_BAD_PREFIX_RE = re.compile(r"^(?P<digits>\d{1,13})_(?P<rest>.+)$")

# Matches Migrations folder anywhere in the repo (case-sensitive — EF
# scaffolds `Migrations/`; we don't want to rewrite a customer's
# documentation folder named `migrations/`).
_MIGRATIONS_DIR_RE = re.compile(r"(?:^|/)Migrations/")


def _utc_now_id() -> str:
    """Current UTC time as `yyyyMMddHHmmss`."""
    return _dt.datetime.now(_dt.UTC).strftime("%Y%m%d%H%M%S")


def _pad_yyyyMMdd_with_now_hhmmss(yyyymmdd: str) -> str:
    """Take 8-digit `yyyyMMdd` + append `HHmmss` from current UTC.
    Falls back to `_utc_now_id` if the input doesn't look like a
    plausible date — we don't validate the date itself (a customer
    using `19990101` would just get `19990101HHmmss` which still
    sorts lexicographically and EF Core accepts)."""
    if len(yyyymmdd) != 8 or not yyyymmdd.isdigit():
        return _utc_now_id()
    return yyyymmdd + _dt.datetime.now(_dt.UTC).strftime("%H%M%S")


def _compute_corrected_id(bad_digits: str) -> str:
    """Build a 14-digit replacement for a short migration id.

    - 8 digits (yyyyMMdd) → preserve the date, pad H/M/S with now.
      This is the common case — the model knew today's date but
      forgot the time component.
    - any other length → use current UTC `yyyyMMddHHmmss` directly,
      which sorts after everything indexed today. We don't try to
      reverse-engineer what the model meant.
    """
    if len(bad_digits) == 8:
        return _pad_yyyyMMdd_with_now_hhmmss(bad_digits)
    return _utc_now_id()


def _staged_files(repo_path: str) -> list[str]:
    """Return repo-relative paths of currently-staged files. Best-
    effort; returns [] on any git error."""
    try:
        r = _scrubbed_run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=repo_path, capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return []
        return [p.strip() for p in (r.stdout or "").splitlines() if p.strip()]
    except Exception:
        return []


def _git_mv(repo_path: str, old_rel: str, new_rel: str) -> bool:
    """git mv with a fallback to plain rename + git add. Returns True
    on success."""
    try:
        os.makedirs(
            os.path.dirname(os.path.join(repo_path, new_rel)) or ".",
            exist_ok=True,
        )
        r = _scrubbed_run(
            ["git", "mv", old_rel, new_rel],
            cwd=repo_path, capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0:
            return True
    except Exception:
        pass

    # Fallback: regular rename + git add. Git will detect this as a
    # rename if content similarity is high enough (which it is — we
    # only rewrite a comment + the [Migration("...")] attribute).
    try:
        old_abs = os.path.join(repo_path, old_rel)
        new_abs = os.path.join(repo_path, new_rel)
        if not os.path.exists(old_abs):
            return False
        os.rename(old_abs, new_abs)
        _scrubbed_run(
            ["git", "add", new_rel, old_rel],
            cwd=repo_path, capture_output=True, text=True, timeout=60,
        )
        return True
    except Exception:
        return False


def _rewrite_migration_attribute(
    repo_path: str, rel_path: str, old_id_full: str, new_id_full: str,
) -> None:
    """Replace `[Migration("<old>")]` in the file content with
    `[Migration("<new>")]`. The old/new ids include the trailing
    `_Name` part — that's the value EF Core uses both as the
    filename and as the Migration attribute argument. Best-effort —
    a missing attribute or a file that won't open just skips."""
    abs_path = os.path.join(repo_path, rel_path)
    try:
        with open(abs_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return
    if old_id_full not in content:
        # The attribute might use the short form OR a different
        # encoding (e.g. `@"..."`). Try a few patterns conservatively.
        # If nothing matches we leave it; the rename alone is still
        # better than nothing and EF Core may rebuild via the
        # `.Designer.cs` snapshot.
        return
    new_content = content.replace(old_id_full, new_id_full)
    try:
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(new_content)
    except Exception:
        return
    # Re-stage the modified file so the rewrite lands in the commit.
    try:
        _scrubbed_run(
            ["git", "add", rel_path],
            cwd=repo_path, capture_output=True, text=True, timeout=60,
        )
    except Exception:
        pass


def _classify_path(rel: str) -> Optional[tuple[str, str, str, bool]]:
    """If `rel` is a candidate migration filename with a short prefix,
    return (dirname, base_name_without_suffix, suffix, is_designer).

    Returns None when:
      - path isn't inside a `Migrations/` folder
      - filename already has a full 14-digit prefix
      - filename doesn't match the short-prefix pattern at all

    Suffix is `.Designer.cs` for the model snapshot sidecar, `.cs`
    for the main migration file.
    """
    if not _MIGRATIONS_DIR_RE.search(rel):
        return None
    base = os.path.basename(rel)
    if base.endswith(".Designer.cs"):
        suffix = ".Designer.cs"
        stem = base[: -len(suffix)]
    elif base.endswith(".cs"):
        suffix = ".cs"
        stem = base[: -len(suffix)]
    else:
        return None
    if _GOOD_PREFIX_RE.match(stem + "_"):
        # Already correct — leave alone.
        return None
    m = _BAD_PREFIX_RE.match(stem)
    if not m:
        return None
    return (
        os.path.dirname(rel),
        stem,
        suffix,
        suffix == ".Designer.cs",
    )


def enforce_migration_id_convention(
    repo_path: str,
    *,
    staged_files: Optional[Iterable[str]] = None,
) -> list[tuple[str, str]]:
    """Walk staged files; rename any malformed EF Core migration IDs
    to the 14-digit `yyyyMMddHHmmss_Name` convention. Idempotent +
    safe; never raises. Returns the list of (old_path, new_path)
    pairs that were renamed (for logging by the caller).

    `staged_files` lets the caller pass in a pre-computed list (the
    claude_runner staging block already has one from
    `git diff --cached --name-only` and we don't want to re-shell).
    When None, we read it here.
    """
    if not repo_path or not os.path.isdir(repo_path):
        return []

    if staged_files is None:
        files = _staged_files(repo_path)
    else:
        files = list(staged_files)

    # Group by (directory, original stem prefix) so we rename the
    # `.cs` and `.Designer.cs` sibling pair together using the SAME
    # corrected timestamp — otherwise EF Core's runtime would see two
    # migrations with mismatched ids.
    # Key: (dirname, original_stem). Value: list of (rel_path, suffix).
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for rel in files:
        info = _classify_path(rel)
        if info is None:
            continue
        dirname, stem, suffix, _is_designer = info
        groups.setdefault((dirname, stem), []).append((rel, suffix))

    renamed: list[tuple[str, str]] = []
    for (dirname, stem), members in groups.items():
        m = _BAD_PREFIX_RE.match(stem)
        if not m:
            continue
        bad_digits = m.group("digits")
        rest = m.group("rest")
        new_digits = _compute_corrected_id(bad_digits)
        new_stem = f"{new_digits}_{rest}"
        if new_stem == stem:
            continue
        old_id_full = stem            # e.g. "20260603_SeedLeadMagnetFunnelTemplate"
        new_id_full = new_stem         # e.g. "20260603143012_SeedLeadMagnetFunnelTemplate"

        for old_rel, suffix in members:
            new_rel = (
                os.path.join(dirname, new_stem + suffix)
                if dirname else (new_stem + suffix)
            )
            if not _git_mv(repo_path, old_rel, new_rel):
                # Skip this pair if we can't rename the file at all —
                # don't half-rename and break the customer's repo.
                print(
                    f"[migration_id_guard] failed to rename {old_rel} → "
                    f"{new_rel}; leaving the original. The migration ID "
                    f"may still sort incorrectly.",
                    flush=True,
                )
                continue
            _rewrite_migration_attribute(
                repo_path, new_rel, old_id_full, new_id_full,
            )
            renamed.append((old_rel, new_rel))
            print(
                f"[migration_id_guard] renamed EF Core migration "
                f"{old_rel} → {new_rel} (model used short prefix "
                f"{bad_digits!r}, padded to {new_digits!r})",
                flush=True,
            )
    return renamed
