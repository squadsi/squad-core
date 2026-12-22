"""pytest #14853 run 3 leftovers (2026-12-22): no internal prompt text in user-visible criteria, «indexing complete»
once per result, an explicit revise card that says it starts by itself, one journey clone per repo + local PR heads,
the repro re-prove reads local:// PRs."""
from __future__ import annotations

import asyncio
import os
import subprocess

from v2 import owner_words as ow


# ── internal prompt text never reaches the reader ────────────────────────────────────────────────────────────
def test_request_of_unwraps_nested_revise_prompts():
    orig = "Expose FixtureFunctionDefinition as part of the public API (pytest #14853)."
    p1 = ow.revise_prompt(orig, "CURRENT DRAFT SPEC — you are REVISING this plan.\n1. step", "Drop step 3")
    assert ow.request_of(p1) == orig
    p2 = ow.revise_prompt(p1, "CURRENT DRAFT SPEC — you are REVISING this plan.\n1. step", "Also add docs")
    assert ow.request_of(p2) == orig
    p3 = ow.scoped_revise_prompt(orig, "the todo", "smaller", legacy="")
    assert ow.request_of(p3) == orig
    assert ow.request_of(orig) == orig


def test_strip_internal_whole_and_cut_off_head():
    assert ow.strip_internal("Tests pass.") == "Tests pass."          # ordinary text untouched (keeps its dot)
    cut = "«" + ow.CORRECTION_HEAD[:110] + "…»"
    assert "OWNER CORRECTION" not in ow.strip_internal(cut)
    full = ow.correction_block("Drop step 3") + "\n\n" + ow._TAIL_REMINDER
    s = ow.strip_internal(full)
    assert "OWNER CORRECTION" not in s and "OWNER_WORDS" not in s and "REMINDER" not in s and "Drop step 3" in s


def test_followup_criterion_never_quotes_the_revise_prompt():
    from v2 import followup_context as fc
    crit = fc.criterion({"complaint": ow.revise_prompt("upload a 2 GB video fails", "CURRENT DRAFT SPEC —", "x")})
    assert "OWNER CORRECTION" not in crit and "highest priority" not in crit


def test_on_persist_uses_the_request_not_the_revise_prompt(monkeypatch):
    from v2 import followup_context as fc
    seen = {}
    monkeypatch.setattr(fc, "on", lambda t: True)
    monkeypatch.setattr(fc, "_thread_parent", lambda s: "")

    def find(*, text, **kw):
        seen["text"] = text
        return {"spec_id": "spec_old", "complaint": fc.own(text), "prs": []}
    monkeypatch.setattr(fc, "find", find)
    an, acs = fc.on_persist(session_id="s", tenant_id="t", phone="p", analysis={}, acceptance_criteria=["A"],
                            user_message=ow.revise_prompt("the export button is broken", "CURRENT DRAFT SPEC —", "x"))
    assert seen["text"] == "the export button is broken"
    assert all("OWNER CORRECTION" not in c for c in acs) and "the export button is broken" in acs[-1]


def test_coverage_report_shows_the_criterion_without_internal_text():
    from v2.orchestration import coverage_honesty as ch
    leaked = "The scenario works: «" + ow.CORRECTION_HEAD[:90] + "…»"
    rep = ch.classify([leaked, "Docs updated."], [], [], {})
    assert "OWNER CORRECTION" not in rep[0]["criterion"] and rep[1]["criterion"] == "Docs updated."


# ── «indexing complete» once ─────────────────────────────────────────────────────────────────────────────────
class _Cur:
    def __init__(self, store):
        self.store, self.row = store, None

    def execute(self, sql, args):
        rec, pid, force, files = args
        prev = self.store.get(pid)
        self.row = None
        if force or prev != files:
            self.store[pid] = files
            self.row = {"id": pid}

    def fetchone(self):
        return self.row


class _Ctx:
    def __init__(self, store):
        self.c = _Cur(store)

    def __enter__(self):
        return self.c

    def __exit__(self, *a):
        return False


def test_index_notice_once_per_result(monkeypatch):
    import db
    from job_queue import index_notice
    store: dict = {}
    monkeypatch.setattr(db, "get_cursor", lambda: _Ctx(store))
    assert index_notice.claim("p1", 312) is True
    assert index_notice.claim("p1", 312) is False          # a background re-index of the same repo: silent
    assert index_notice.claim("p1", 312, force=True) is True   # an explicit full re-index says so again
    assert index_notice.claim("p1", 320) is True           # a new result
    monkeypatch.setattr(db, "get_cursor", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert index_notice.claim("p1", 320) is True           # fail-open


def test_worker_claims_before_notifying():
    import inspect

    from job_queue import worker
    src = inspect.getsource(worker.run_indexing)
    assert "_claim_notice" in src and "for phone in admins if _notify else []" in src


# ── the explicit revise card says it starts by itself ────────────────────────────────────────────────────────
def test_explicit_revise_card_is_honest_about_the_auto_start():
    from v2.orchestration import confirm_prompts as cp
    en = cp.spec_prompt("en", action="revise", scope="all", points=[], feedback="Drop step 3", explicit=True)
    assert "Nothing changes until you confirm" not in en and "start in a few seconds" in en and "❌" in en
    inferred = cp.spec_prompt("en", action="revise", scope="all", points=[], feedback="Drop step 3")
    assert "Nothing changes until you confirm" in inferred
    ar = cp.spec_prompt("ar", action="revise", scope="all", points=[], feedback="احذف الخطوة 3", explicit=True)
    assert "ما رح يتغيّر شي قبل ما تأكّد" not in ar and "ثواني" in ar


def test_window_fires_explicit_revise_with_note_as_the_card_says():
    import inspect

    from v2.orchestration import feedback_window as fw
    from v2.orchestration import spec_orchestrator as so
    assert "has_fb and pi_item.explicit" in inspect.getsource(fw.fire_expired_windows)
    src = inspect.getsource(so.SpecOrchestrator._open_confirmation_window)
    assert "explicit=bool(explicit and (feedback or \"\").strip())" in src


# ── journey: one clone per repo, local PR heads ──────────────────────────────────────────────────────────────
def test_one_per_repo_keeps_the_requests_project():
    from v2.journey.run import one_per_repo
    rows = [("pytest-dev/pytest", "main", "proj_old"), ("squadsi/sandbox", "main", "proj_sb"),
            ("pytest-dev/pytest", "main", "proj_new")]
    assert one_per_repo(rows, {"proj_new"}) == [("pytest-dev/pytest", "main", "proj_new"),
                                               ("squadsi/sandbox", "main", "proj_sb")]
    assert one_per_repo(rows, set()) == [("pytest-dev/pytest", "main", "proj_old"),
                                         ("squadsi/sandbox", "main", "proj_sb")]


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


def _local_pr(tmp_path, monkeypatch):
    import githost
    from githost.local import LocalGitHost
    host = LocalGitHost(str(tmp_path / "git"))
    host.create_repo("pytest-dev/pytest")
    wd = tmp_path / "wd"
    _git(tmp_path, "clone", "-q", host.clone_url("pytest-dev/pytest"), str(wd))
    _git(wd, "checkout", "-qb", "squad/x")
    (wd / "f.py").write_text("x = 1\n")
    _git(wd, "add", ".")
    _git(wd, "commit", "-qm", "c")
    _git(wd, "push", "-q", "origin", "squad/x")
    url = asyncio.run(host.open_pull_request("pytest-dev/pytest", head="squad/x", base="main", title="t"))
    url = getattr(url, "url", url)
    monkeypatch.setattr(githost, "current", lambda: host)
    return host, url, _git(wd, "rev-parse", "HEAD")


def test_journey_reads_the_head_branch_of_a_local_pr(tmp_path, monkeypatch):
    from v2.journey import run as jr
    _host, url, _sha = _local_pr(tmp_path, monkeypatch)
    assert url.startswith("local://pytest-dev/pytest/pull/")
    assert jr._pr_head(url) == ("pytest-dev/pytest", "squad/x")
    assert jr._pr_head("local://nope/nope/pull/9") == ("", "")


def test_repro_reprove_reads_a_local_pr(tmp_path, monkeypatch):
    from v2 import repro_reprove as rr
    host, url, sha = _local_pr(tmp_path, monkeypatch)
    meta = rr._pr_meta(url)
    assert meta["head"] == sha and meta["branch"] == "squad/x" and meta["base_ref"] == "main"
    assert meta["base_sha"] == host.branch_sha("pytest-dev/pytest", "main") and meta["state"] == "open"
    assert meta["local"] is True
    assert rr._pr_meta("local://pytest-dev/pytest/pull/99") == {}


def test_journey_skips_a_second_clone_into_the_same_folder():
    import inspect

    from v2.journey import run as jr
    src = inspect.getsource(jr._run_for_spec)
    assert "if short in repos:" in src
    assert "one_per_repo(out, todo_pids)" in inspect.getsource(jr._workspace_repos)



# ── run 4 follow-ups ────────────────────────────────────────────────────────────────────────────────────────────
def test_ready_message_carries_the_static_rounds():
    from v2.orchestration import success_gate as sg
    v = {"prs": [{"url": "local://o/r/pull/1", "sandbox": "green_build", "static": "clean", "verdict": "green",
                  "static_chat": "Static checks: round 1 6→0 ✅"}]}
    msg = sg.verified_message(v, "en")
    assert msg.startswith("✅ Done — built in Squad's sandbox") and msg.endswith("Static checks: round 1 6→0 ✅")
    assert "Static checks" not in sg.verified_message({"prs": [{"url": "u", "ci": "green"}]}, "en")


def test_for_spec_gen_reads_the_request_inside_a_revise_prompt(monkeypatch):
    from v2 import followup_context as fc
    seen = {}
    monkeypatch.setattr(fc, "on", lambda t: True)
    monkeypatch.setattr(fc, "_thread_parent", lambda s: "")
    monkeypatch.setattr(fc, "find", lambda *, text, **kw: seen.setdefault("text", text) and None)
    fc.for_spec_gen("PROMPT", message=ow.revise_prompt("expose the type", "CURRENT DRAFT SPEC —", "Drop step 3"),
                    tenant_id="t", session_id="s", phone="p")
    assert seen["text"] == "expose the type"
