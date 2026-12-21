"""test_no_change_evidence.py — grounded NO_CHANGES_NEEDED verifier.

verified=True must require ALL of: >=1 real inspection tool call, a cited
path that exists INSIDE the workspace (not a build/VCS artifact dir), a cited
symbol/line-range that checks out on disk, AND that the cited evidence
REFERENCES THE TODO's subject. Everything else defaults to NOT verified
(spec_4092b8c fix must never hide a real uncovered half; and an independent
fable review 2026-08-20 showed that without the todo-reference bar the model
could "verify" by citing any real file+symbol)."""
from __future__ import annotations

from v2.no_change_evidence import verify_no_change

# A realistic todo whose subject-token is "certificate" (+ "issue"/"userid").
_TODO = "Add editing of the certificate number and its issue date for a user"


def _ws(tmp_path):
    f = tmp_path / "src" / "cert.service.ts"
    f.parent.mkdir(parents=True)
    f.write_text(
        "export class CertService {\n"
        "  issueCertificate(userId: string) {\n"
        "    return this.http.post('/api/certs', { userId });\n"
        "  }\n"
        "}\n"
    )
    return str(tmp_path)


def test_verified_when_symbol_cited_and_present(tmp_path):
    ws = _ws(tmp_path)
    text = ("I read src/cert.service.ts.\n"
            "NO_CHANGES_NEEDED: certificate issuing already exists "
            "[evidence: src/cert.service.ts:issueCertificate]")
    r = verify_no_change(text, ws, 3, todo_text=_TODO)
    assert r["verified"] is True
    assert r["reason"] == "verified_symbol"
    assert r["evidence"]["symbol"] == "issueCertificate"


def test_verified_when_line_range_references_todo(tmp_path):
    ws = _ws(tmp_path)
    # lines 2-4 contain issueCertificate → reference the "certificate" token.
    text = ("NO_CHANGES_NEEDED: already implemented "
            "[evidence: src/cert.service.ts:L2-4]")
    r = verify_no_change(text, ws, 1, todo_text=_TODO)
    assert r["verified"] is True
    assert r["reason"] == "verified_lines"


# ── fable independent-review bypasses (2026-08-20): all must NOT verify ──
def test_unrelated_symbol_does_not_verify(tmp_path):
    ws = _ws(tmp_path)
    (tmp_path / "src" / "auth.ts").write_text("function loginUser(){ return 1 }\n")
    text = ("NO_CHANGES_NEEDED: trust me "
            "[evidence: src/auth.ts:loginUser]")  # real symbol, wrong feature
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "symbol_unrelated_to_todo"


def test_unrelated_line_range_does_not_verify(tmp_path):
    ws = _ws(tmp_path)
    (tmp_path / "README.md").write_text("\n".join(f"line {i}" for i in range(1, 60)))
    text = "NO_CHANGES_NEEDED: exists [evidence: README.md:L1-3]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "lines_unrelated_to_todo"


def test_wide_line_range_does_not_verify(tmp_path):
    ws = _ws(tmp_path)
    big = tmp_path / "src" / "big.ts"
    big.write_text("\n".join(f"// certificate line {i}" for i in range(1, 300)))
    text = "NO_CHANGES_NEEDED: exists [evidence: src/big.ts:L1-250]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "line_range_too_wide"


def test_artifact_dir_path_does_not_verify(tmp_path):
    ws = _ws(tmp_path)
    planted = tmp_path / "node_modules" / "planted.js"
    planted.parent.mkdir(parents=True)
    planted.write_text("certificate stuff here\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: node_modules/planted.js:certificate]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "path_in_artifact_dir"


def test_no_todo_context_does_not_verify(tmp_path):
    # empty todo text → nothing to tie evidence to → default-safe NOT verified.
    ws = _ws(tmp_path)
    text = "NO_CHANGES_NEEDED: exists [evidence: src/cert.service.ts:issueCertificate]"
    r = verify_no_change(text, ws, 2, todo_text="")
    assert r["verified"] is False and r["reason"] == "no_todo_context"


# ── original preconditions (still hold; now with a todo_text) ──
def test_not_verified_when_zero_inspection_calls(tmp_path):
    ws = _ws(tmp_path)
    text = ("NO_CHANGES_NEEDED: already implemented "
            "[evidence: src/cert.service.ts:issueCertificate]")
    r = verify_no_change(text, ws, 0, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "no_inspection"


def test_not_verified_when_path_absent(tmp_path):
    ws = _ws(tmp_path)
    text = ("NO_CHANGES_NEEDED: done "
            "[evidence: src/ghost.service.ts:issueCertificate]")
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "path_missing"


def test_not_verified_on_path_traversal_or_absolute(tmp_path):
    ws = _ws(tmp_path)
    for cite, why in (("../outside.py:certificate", "path_traversal"),
                      ("/etc/passwd:certificate", "path_not_relative")):
        text = f"NO_CHANGES_NEEDED: exists [evidence: {cite}]"
        r = verify_no_change(text, ws, 2, todo_text=_TODO)
        assert r["verified"] is False and r["reason"] == why, r


def test_not_verified_without_citation(tmp_path):
    ws = _ws(tmp_path)
    r = verify_no_change("NO_CHANGES_NEEDED: trust me", ws, 4, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "no_citation"


def test_not_verified_when_symbol_not_in_file(tmp_path):
    ws = _ws(tmp_path)
    text = ("NO_CHANGES_NEEDED: exists "
            "[evidence: src/cert.service.ts:revokeCertificate]")
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "symbol_not_found"


def test_not_verified_when_lines_out_of_bounds(tmp_path):
    ws = _ws(tmp_path)
    text = "NO_CHANGES_NEEDED: exists [evidence: src/cert.service.ts:L40-80]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "lines_out_of_bounds"


def test_bare_path_citation_is_not_enough(tmp_path):
    ws = _ws(tmp_path)
    text = "NO_CHANGES_NEEDED: exists [evidence: src/cert.service.ts]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "citation_missing_symbol_or_lines"


def test_short_or_stopword_symbol_is_rejected(tmp_path):
    ws = _ws(tmp_path)
    for sym in ("id", "the"):  # < 5 chars
        text = f"NO_CHANGES_NEEDED: exists [evidence: src/cert.service.ts:{sym}]"
        r = verify_no_change(text, ws, 2, todo_text=_TODO)
        assert r["verified"] is False and r["reason"] == "symbol_too_short", sym


def test_never_raises_on_garbage_inputs(tmp_path):
    for args in (
        (None, str(tmp_path), 1),
        ("NO_CHANGES_NEEDED: x [evidence: a:b]", None, 1),
        ("NO_CHANGES_NEEDED: x [evidence: a:b]", str(tmp_path / "nope"), 1),
        ("", "", "not-an-int"),
        (12345, object(), object()),
    ):
        r = verify_no_change(*args, todo_text=_TODO)
        assert r["verified"] is False and isinstance(r["reason"], str)


# ── fable re-review bypasses (2026-08-20, round 2): all must NOT verify ──
def test_dot_git_head_is_rejected(tmp_path):
    # .git/HEAD carries the todo-derived branch ref → was a universal key when
    # lstrip("./") stripped the leading dot off .git/. Segment match closes it.
    ws = _ws(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/squad/certificate-edit\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: .git/HEAD:L1-1]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "path_in_artifact_dir"


def test_planted_evidence_touched_this_run_is_rejected(tmp_path):
    # a file the model wrote this run (even at a filter-gap path) is not
    # pre-existing proof — reject via the touched-paths list.
    ws = _ws(tmp_path)
    planted = tmp_path / "src" / "planted.ts"
    planted.write_text("// certificate issue date is here\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: src/planted.ts:certificate]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO,
                         touched_paths=["src/planted.ts"])
    assert r["verified"] is False and r["reason"] == "cited_path_touched_this_run"


def test_code_homograph_token_does_not_ground(tmp_path):
    # a todo that only mentions a code-syntax word ("import the data") must not
    # verify off any file — "import" is a stopword now.
    ws = _ws(tmp_path)
    (tmp_path / "src" / "anything.ts").write_text("import { x } from 'y'\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: src/anything.ts:import]"
    r = verify_no_change(text, ws, 2, todo_text="import the data module")
    assert r["verified"] is False, r


def test_gitignored_plant_dir_is_excluded(tmp_path):
    # a plant under a gitignored IDE/build dir (.angular/) is invisible to
    # `git status` — the segment exclusion still rejects it (fable round-3 tweak).
    ws = _ws(tmp_path)
    d = tmp_path / ".angular" / "cache"
    d.mkdir(parents=True)
    (d / "p.ts").write_text("// certificate\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: .angular/cache/p.ts:certificate]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO)
    assert r["verified"] is False and r["reason"] == "path_in_artifact_dir"


def test_untracked_evidence_is_rejected_when_tracked_set_supplied(tmp_path):
    # when the HEAD tree is supplied, a cited file not in it (a plant, even a
    # gitignored one) is rejected — evidence must be pre-existing.
    ws = _ws(tmp_path)
    (tmp_path / "src" / "ghost.ts").write_text("// certificate lives here\n")
    text = "NO_CHANGES_NEEDED: exists [evidence: src/ghost.ts:certificate]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO,
                         tracked_paths=["src/cert.service.ts"])  # ghost.ts NOT tracked
    assert r["verified"] is False and r["reason"] == "cited_path_not_tracked_at_head"


def test_tracked_evidence_still_verifies(tmp_path):
    ws = _ws(tmp_path)
    text = "NO_CHANGES_NEEDED: exists [evidence: src/cert.service.ts:issueCertificate]"
    r = verify_no_change(text, ws, 2, todo_text=_TODO,
                         tracked_paths=["src/cert.service.ts", "README.md"])
    assert r["verified"] is True and r["reason"] == "verified_symbol"
