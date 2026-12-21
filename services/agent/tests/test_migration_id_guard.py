"""Tests for v2.migration_id_guard.enforce_migration_id_convention.

The guard renames EF Core migration files with malformed (short)
timestamp prefixes to the full `yyyyMMddHHmmss_Name.cs` convention so
they sort correctly with future migrations. This file covers:

  - happy path: 8-digit prefix (yyyyMMdd) gets padded with current
    UTC HHmmss; date component preserved
  - 1-7, 9-13 digit prefixes get a full fresh UTC timestamp
  - already-correct 14-digit prefix is left untouched
  - `.Designer.cs` sibling is renamed in sync with the `.cs`
  - `[Migration("oldid_Name")]` attribute inside the .cs is rewritten
  - files outside `Migrations/` folder are ignored
  - non-`.cs` files are ignored
  - corrupt git repo / missing path returns []
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile

import pytest

from v2.migration_id_guard import enforce_migration_id_convention


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    """Run a git command in the repo, raising on failure."""
    r = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr}")
    return r


@pytest.fixture
def tmp_repo(tmp_path):
    """Initialize a temp git repo + identity. Yields the repo path."""
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@test")
    _git(repo, "config", "user.name", "test")
    # Initial commit so HEAD exists.
    open(os.path.join(repo, "README.md"), "w").write("init")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    yield repo


def _stage_file(repo: str, rel: str, content: str = "// stub") -> None:
    abs_path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(content)
    _git(repo, "add", rel)


def _staged_paths(repo: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=repo, capture_output=True, text=True, timeout=30,
    ).stdout
    return sorted(p.strip() for p in out.splitlines() if p.strip())


def test_8_digit_prefix_gets_padded(tmp_repo):
    """The canonical bug: `20260603_Name.cs` → `20260603HHMMSS_Name.cs`
    where HHMMSS comes from current UTC. The date prefix is preserved."""
    _stage_file(
        tmp_repo,
        "Migrations/20260603_SeedLeadMagnetFunnelTemplate.cs",
        '[Migration("20260603_SeedLeadMagnetFunnelTemplate")]\n',
    )
    renamed = enforce_migration_id_convention(tmp_repo)
    assert len(renamed) == 1
    old, new = renamed[0]
    assert old == "Migrations/20260603_SeedLeadMagnetFunnelTemplate.cs"
    # New filename starts with 20260603 + 6 digits + _ + Name
    assert re.match(
        r"^Migrations/20260603\d{6}_SeedLeadMagnetFunnelTemplate\.cs$",
        new,
    ), f"unexpected new name: {new}"
    # File content was rewritten to match the new id
    new_abs = os.path.join(tmp_repo, new)
    body = open(new_abs).read()
    assert "20260603_SeedLeadMagnetFunnelTemplate" not in body
    # The new id appears inside [Migration("...")]
    m = re.search(r'\[Migration\("(\d{14}_[^"]+)"\)\]', body)
    assert m, f"Migration attribute missing in {body}"
    assert m.group(1).startswith("20260603")


def test_14_digit_prefix_is_untouched(tmp_repo):
    """Already-correct IDs are left alone — idempotent."""
    rel = "Migrations/20260603143012_AlreadyCorrect.cs"
    _stage_file(tmp_repo, rel, '[Migration("20260603143012_AlreadyCorrect")]\n')
    renamed = enforce_migration_id_convention(tmp_repo)
    assert renamed == []
    assert _staged_paths(tmp_repo) == [rel]


def test_designer_sibling_renamed_in_sync(tmp_repo):
    """EF Core scaffolds `<id>_<Name>.cs` AND `<id>_<Name>.Designer.cs`
    together. Renaming only one would break EF Core. The guard must
    rename BOTH using the SAME new id."""
    _stage_file(
        tmp_repo,
        "Migrations/20260603_SeedLeadMagnetFunnelTemplate.cs",
        '[Migration("20260603_SeedLeadMagnetFunnelTemplate")]\n',
    )
    _stage_file(
        tmp_repo,
        "Migrations/20260603_SeedLeadMagnetFunnelTemplate.Designer.cs",
        '[Migration("20260603_SeedLeadMagnetFunnelTemplate")]\n',
    )
    renamed = enforce_migration_id_convention(tmp_repo)
    assert len(renamed) == 2
    new_names = sorted(n for _, n in renamed)
    # Both share the same 14-digit prefix
    prefixes = {
        re.match(r"^Migrations/(\d{14})_", n).group(1)
        for n in new_names
    }
    assert len(prefixes) == 1, f"prefixes differ: {prefixes}"
    # Both end with the right suffix
    assert any(n.endswith(".Designer.cs") for n in new_names)
    assert any(
        n.endswith(".cs") and not n.endswith(".Designer.cs") for n in new_names
    )


def test_short_non_8_digit_prefix_uses_full_now(tmp_repo):
    """A 5-digit prefix isn't a yyyyMMdd we can preserve; use a fresh
    14-digit `yyyyMMddHHmmss` from current UTC."""
    _stage_file(
        tmp_repo,
        "Migrations/12345_PartialName.cs",
        '[Migration("12345_PartialName")]\n',
    )
    renamed = enforce_migration_id_convention(tmp_repo)
    assert len(renamed) == 1
    _, new = renamed[0]
    m = re.match(r"^Migrations/(\d{14})_PartialName\.cs$", new)
    assert m, f"unexpected new name: {new}"
    # The new id should NOT start with "12345" — that wasn't a date
    assert not m.group(1).startswith("12345")


def test_files_outside_migrations_folder_ignored(tmp_repo):
    """`Services/20260603_Whatever.cs` is not an EF migration; leave
    it alone."""
    rel = "Services/20260603_NotAMigration.cs"
    _stage_file(tmp_repo, rel, "// not a migration\n")
    renamed = enforce_migration_id_convention(tmp_repo)
    assert renamed == []
    assert rel in _staged_paths(tmp_repo)


def test_non_cs_files_ignored(tmp_repo):
    """`Migrations/20260603_Plan.md` is documentation; don't touch it."""
    rel = "Migrations/20260603_Plan.md"
    _stage_file(tmp_repo, rel, "# Plan\n")
    renamed = enforce_migration_id_convention(tmp_repo)
    assert renamed == []
    assert rel in _staged_paths(tmp_repo)


def test_missing_repo_returns_empty(tmp_path):
    """A path that doesn't exist returns [] without raising."""
    bogus = str(tmp_path / "nope")
    assert enforce_migration_id_convention(bogus) == []


def test_idempotent_when_rerun(tmp_repo):
    """After a successful rename, running the guard again is a no-op."""
    _stage_file(
        tmp_repo,
        "Migrations/20260603_Foo.cs",
        '[Migration("20260603_Foo")]\n',
    )
    first = enforce_migration_id_convention(tmp_repo)
    assert len(first) == 1
    second = enforce_migration_id_convention(tmp_repo)
    assert second == []


def test_migration_attribute_with_no_match_is_left_alone(tmp_repo):
    """If the file doesn't contain the literal old id (e.g. uses a
    different attribute encoding), we still rename the file. The body
    is left as-is — better than corrupting it with a partial rewrite."""
    _stage_file(
        tmp_repo,
        "Migrations/20260603_NoAttrInside.cs",
        "// no migration attribute in this stub\n",
    )
    renamed = enforce_migration_id_convention(tmp_repo)
    assert len(renamed) == 1
    new_abs = os.path.join(tmp_repo, renamed[0][1])
    assert "no migration attribute" in open(new_abs).read()
