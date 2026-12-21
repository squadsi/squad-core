"""M0 recall/FP harness (2026-07-26). Pins the deterministic scoring: hunk-line
parsing, recall matching (exact/suffix), and the run_benchmark orchestration
(recall + FP counting) — so the numbers the M0 gate reads are trustworthy. The
scan is injected, so this runs with no repo/model.
"""
import asyncio

from v2.hunter import benchmark as bm


def test_changed_parent_lines_from_hunk_headers():
    diff = "@@ -10,3 +10,4 @@ def f():\n-x\n+y\n@@ -40 +41 @@\n-z\n"
    lines = bm._changed_parent_lines(diff)
    assert {10, 11, 12} <= lines          # first hunk: 10,11,12
    assert 40 in lines                    # second hunk: single line


def test_scan_recall_exact_and_suffix():
    assert bm.scan_recall({"style"}, {"style"}) is True
    assert bm.scan_recall({"Foo.style"}, {"style"}) is True      # suffix
    assert bm.scan_recall({"style"}, {"Cls.style"}) is True      # reverse suffix
    assert bm.scan_recall({"other"}, {"style"}) is False
    assert bm.scan_recall(set(), {"style"}) is False


def test_run_benchmark_scores_recall_and_fp(monkeypatch):
    # ground truth: sha1 -> {style}, sha2 -> {prompt}
    truth = {"sha1": {"style"}, "sha2": {"prompt"}}
    monkeypatch.setattr(bm, "ground_truth_symbols",
                        lambda repo, sha, path_prefix="src": truth[sha])

    async def scan_case(repo, sha):
        # sha1: hit + 1 FP; sha2: miss (scanned an unrelated symbol)
        return {"sha1": ["style", "helper"], "sha2": ["unrelated"]}[sha]

    res = asyncio.run(bm.run_benchmark("repo", ["sha1", "sha2"], scan_case))
    assert res.n == 2
    assert res.recall_hits == 1 and res.recall == 0.5
    assert res.fp_symbols == 2          # "helper" (sha1) + "unrelated" (sha2)


def test_run_benchmark_skips_no_ground_truth(monkeypatch):
    monkeypatch.setattr(bm, "ground_truth_symbols",
                        lambda repo, sha, path_prefix="src": set())

    async def scan_case(repo, sha):
        return ["x"]

    res = asyncio.run(bm.run_benchmark("repo", ["s1", "s2"], scan_case))
    assert res.n == 0 and res.skipped == 2


def test_run_benchmark_never_raises_on_scan_failure(monkeypatch):
    monkeypatch.setattr(bm, "ground_truth_symbols",
                        lambda repo, sha, path_prefix="src": {"style"})

    async def boom(repo, sha):
        raise RuntimeError("model down")

    res = asyncio.run(bm.run_benchmark("repo", ["s1"], boom))
    assert res.n == 0 and res.skipped == 1
