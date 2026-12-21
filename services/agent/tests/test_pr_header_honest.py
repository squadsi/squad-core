"""PR header copy is honest when no build ran (first live PR, 2026-12-21, squadsi/sandbox #1):
never «could not build» / «stopped» for a skipped build or a repo without CI."""
from v2 import pr_body_v2 as v


def _st(reasons, checks=None):
    return {"reasons": reasons, "checks": checks or {"build": "none", "ci": "no_ci", "contracts": "ok",
                                                     "journeys": "none"}}


def test_skipped_build_no_ci_is_not_verified_not_stopped():
    for b in ("skipped", "", "toggle_off"):
        line = v.status_line(_st([{"kind": "unverified", "build": b}]), "en")
        assert line.startswith("⚠️ Not verified: Squad found no build or test command"), line
        assert "could not build" not in line and "Stopped" not in line


def test_no_ci_unknown_build_is_not_verified():
    line = v.status_line(_st([{"kind": "unverified", "build": "green_build"}]), "en")
    assert line.startswith("⚠️ Not verified: this repo has no CI checks")


def test_setup_failure_and_red_still_stop():
    assert v.status_line(_st([{"kind": "unverified", "build": "setup_failure"}]), "en") == \
        "❌ Stopped: Squad could not set up the build of the change in its sandbox"
    assert v.status_line(_st([{"kind": "unverified", "build": "red"}]), "en") == \
        "❌ Stopped: the change fails to build"


def test_waiting_for_ci_that_never_started():
    line = v.status_line(_st([{"kind": "awaiting_ci"}]), "en")
    assert line == "⏳ Waiting for GitHub checks — none have started on this PR yet"
    assert "stopped" not in line.lower()


def test_running_and_verified_states():
    run = {"build": "run", "ci": "no_ci", "contracts": "ok", "journeys": "none"}
    assert v.status_line(_st([{"kind": "checks_pending"}], run), "en").startswith("🔄 Squad is working on it")
    assert v.status_line(_st([]), "en") == "✅ Ready for review"


def test_arabic_has_the_same_states():
    assert v.status_line(_st([{"kind": "unverified", "build": "skipped"}]), "ar").startswith("⚠️ لم يُتحقَّق منه:")
    assert v.status_line(_st([{"kind": "awaiting_ci"}]), "ar").startswith("⏳ بانتظار فحوص GitHub")
