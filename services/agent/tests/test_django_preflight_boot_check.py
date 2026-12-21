"""test_django_preflight_boot_check — Django apps must get a boot-check build_cmd.

Locks in the 2026-06-25 fix for Acme/v2 PR #16. An agent edit
re-enabled a DB query in AppConfig.ready(); the app crashed at
django.setup(). Nothing in SquadCode booted the app, the spec shipped
"complete", and the customer's own CI caught the TypeError.

Root cause: preflight (the sole build authority) runs ONLY `build_cmd`
and ignores `test_cmd`. detect_test_command set NO build_cmd for Python,
so preflight skipped verification entirely (green + skipped). A Django
app with manage.py + requirements.txt (no pyproject.toml) got zero
startup verification.

Fix: detect Django by manage.py and set build_cmd = `manage.py check`
(boots django.setup() → ready()), plus a pip install path + a Python
ModuleNotFoundError signature so the install self-heal can fire instead
of false-failing the PR.
"""
from __future__ import annotations

import os

from agent.ci.preflight import (
    _detect_missing_packages,
    _detect_package_manager,
)
from agent.ci.ratchet import detect_test_command


def _touch(d, name, content=""):
    with open(os.path.join(d, name), "w") as f:
        f.write(content)


def test_django_repo_gets_boot_check_build_cmd(tmp_path):
    """manage.py + requirements.txt (no pyproject) → build_cmd boots Django.

    This is the exact shape of Acme/v2 that shipped unverified.
    The build_cmd is the field preflight actually runs.
    """
    d = str(tmp_path)
    _touch(d, "manage.py", "#!/usr/bin/env python\n")
    _touch(d, "requirements.txt", "django\n")

    cmds = detect_test_command(d)
    assert cmds["framework"] == "django", cmds
    assert cmds["build_cmd"] == "python manage.py check", cmds
    # build_cmd is non-empty → preflight will NOT skip (the bug).
    assert cmds["build_cmd"], "empty build_cmd → preflight skips verification"


def test_plain_python_repo_now_has_build_cmd(tmp_path):
    """Non-Django Python also gets a build_cmd (was empty → skipped)."""
    d = str(tmp_path)
    _touch(d, "requirements.txt", "requests\n")

    cmds = detect_test_command(d)
    assert cmds["framework"] == "python", cmds
    assert cmds["build_cmd"], "plain Python must have a build_cmd so preflight runs"
    assert "compileall" in cmds["build_cmd"], cmds


def test_pip_chosen_for_requirements(tmp_path):
    """Install self-heal must use pip for a Python repo, not npm."""
    d = str(tmp_path)
    _touch(d, "requirements.txt", "django\n")
    label, argv = _detect_package_manager(d)
    assert label == "pip", (label, argv)
    assert argv[:3] == ["pip", "install", "-r"], argv


def test_pip_chosen_for_pyproject(tmp_path):
    d = str(tmp_path)
    _touch(d, "pyproject.toml", "[project]\nname='x'\n")
    label, argv = _detect_package_manager(d)
    assert label == "pip", (label, argv)


def test_missing_python_module_triggers_install():
    """A Django/Python `ModuleNotFoundError` must be recognized as a
    missing-package error so the install self-heal fires (not a false
    'build broken' that blocks the PR)."""
    err = (
        "Traceback (most recent call last):\n"
        "  File 'manage.py', line 10\n"
        "ModuleNotFoundError: No module named 'django'\n"
    )
    assert _detect_missing_packages(err) is True


def test_django_test_cmd_falls_back_to_manage_py(tmp_path):
    """No pytest config → Django test_cmd is `manage.py test`, not bare pytest
    (bare pytest finds nothing and is meaningless for a Django suite)."""
    d = str(tmp_path)
    _touch(d, "manage.py")
    _touch(d, "requirements.txt", "django\n")
    cmds = detect_test_command(d)
    assert cmds["test_cmd"] == "python manage.py test", cmds
