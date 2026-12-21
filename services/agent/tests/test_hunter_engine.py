"""/hunter bug-hunt engine (2026-07-26). The moat is the PROOF stage: a hunt
surfaces ONLY findings it proved red→green — never a false positive. These pin
the two invariants + the arg parser + that the command is registered like the
rest (/feature, /ask).
"""
import asyncio

from v2.hunter import parse_hunt_args
from v2.hunter.engine import Candidate, is_proven, run_hunt, survives_triage

# ── invariant 1: skeptical triage kills false positives ──────────────────────

def test_survives_triage_is_lenient_prove_is_the_gate():
    # LENIENT: only an explicit not-plausible OR a UNANIMOUS refute drops a
    # candidate — prove (red↔green) is the real gate, so let doubt through.
    assert survives_triage({"plausible": False}) is False           # explicit refute
    assert survives_triage({"refute_votes": 3, "total_votes": 3}) is False  # unanimous
    # a bare majority no longer kills (this dropped the real bug in validation)
    assert survives_triage({"plausible": True, "refute_votes": 2, "total_votes": 3}) is True
    assert survives_triage({"plausible": True, "refute_votes": 1, "total_votes": 2}) is True
    assert survives_triage({}) is True                              # no signal → keep
    assert survives_triage("nope") is False


# ── invariant 2: only a red→green reproduction counts as proven ──────────────

def test_is_proven_only_red_green():
    assert is_proven({"proven": True, "verdict": "red_green"}) is True
    assert is_proven({"proven": True, "verdict": "green_red"}) is True   # PR regression
    assert is_proven({"proven": True, "verdict": "green_green"}) is False   # weak test
    assert is_proven({"proven": False, "verdict": "red_green"}) is False
    assert is_proven({"verdict": "red_red"}) is False
    assert is_proven({}) is False
    assert is_proven(None) is False


# ── orchestration: ONLY proven findings surface ──────────────────────────────

def test_run_hunt_surfaces_only_proven():
    cands = [
        Candidate("a.py", "login", "auth bypass"),        # FP → triage kills
        Candidate("b.py", "pay", "off-by-one"),           # survives, unproven
        Candidate("c.py", "acl", "substring access bug"), # survives + PROVEN
    ]

    async def scan():
        return cands

    async def triage(c):
        # kill the first one as a false positive
        if c.symbol == "login":
            return {"plausible": True, "refute_votes": 3, "total_votes": 3}
        return {"plausible": True, "refute_votes": 0, "total_votes": 3}

    async def prove(c):
        if c.symbol == "acl":
            return {"proven": True, "verdict": "red_green", "detail": "test_acl.py"}
        return {"proven": False, "verdict": "red_red"}     # couldn't reproduce

    rep = asyncio.run(run_hunt(scan=scan, triage=triage, prove=prove))
    assert len(rep.findings) == 1
    assert rep.findings[0].candidate.symbol == "acl"
    assert rep.scanned == 3
    assert rep.triaged_out == 1        # the FP
    assert rep.unproven == 1           # the off-by-one we couldn't prove


def test_run_hunt_never_raises_on_stage_failure():
    async def scan():
        return [Candidate("x.py", "f", "h")]

    async def boom(_c):
        raise RuntimeError("stage exploded")

    async def prove(_c):
        return {"proven": True, "verdict": "red_green"}

    rep = asyncio.run(run_hunt(scan=scan, triage=boom, prove=prove))
    assert rep.findings == [] and rep.errors == 1


# ── per-hunt cost cap: a time budget stops taking new candidates ──────────────

def test_run_hunt_time_budget_stops_early():
    cands = [Candidate(f"{i}.py", f"s{i}", "h") for i in range(5)]

    async def scan():
        return cands

    async def triage(_c):
        await asyncio.sleep(0.08)
        return {"plausible": True}

    async def prove(_c):
        await asyncio.sleep(0.08)
        return {"proven": False, "verdict": "red_red"}

    # budget < time for even one full candidate → stop before the whole set
    rep = asyncio.run(run_hunt(scan=scan, triage=triage, prove=prove,
                               time_budget_s=0.1))
    assert rep.budget_stopped is True
    assert rep.scanned == 5           # all were localized
    # but not all were proved — the cap cut in
    assert (rep.triaged_out + rep.unproven + rep.errors + len(rep.findings)) < 5


# ── arg parser ───────────────────────────────────────────────────────────────

def test_parse_hunt_args_forms():
    assert parse_hunt_args("").mode == "repo"
    t = parse_hunt_args("myrepo")
    assert t.mode == "repo" and t.repo == "myrepo" and t.path == ""
    t = parse_hunt_args("myrepo src/auth")
    assert t.repo == "myrepo" and t.path == "src/auth"
    t = parse_hunt_args("pr 123")
    assert t.mode == "pr" and t.pr_number == 123
    t = parse_hunt_args("pr #456")
    assert t.mode == "pr" and t.pr_number == 456
    # `pr` with no number degrades to a repo hunt, never dropped
    assert parse_hunt_args("pr").mode == "repo"


# ── the command is registered like /feature, /ask ────────────────────────────

