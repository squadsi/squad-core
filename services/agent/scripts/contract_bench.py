#!/usr/bin/env python3
"""Contract-engine benchmark — precision / recall / grey-rate of the RED check.

Runs the CURRENT contract engine end-to-end on every synthetic fixture in
`tests/contract_bench/fixtures/` through the same public entry points the
finalize pipeline calls (spec_pipeline_v2 finalize contract gate):

  verify_spec_finalize → run_finalize_consumer_audit → run_finalize_enforce_repair
  (STEP C treaty verify; repair re-execution stubbed to "produced nothing")
  → finalize_contracts.reverify_after_repair → conformance field-drift catches
  → finalize_contracts.capture_verdict → contract_status.publish_spec_contract_statuses

and reads the outcome from the GitHub commit status it WOULD post (the HTTP
call is intercepted; nothing leaves the process):

  state=failure                         → RED
  state=success, "Couldn't verify" text → GREY  (tri-state UNKNOWN, neutral)
  state=success otherwise               → GREEN

Each fixture is labelled MATCH / DRIFT(kind) / UNKNOWN. Synthetic only — no
customer repositories are used as fixtures.

Usage (from services/agent):
    python scripts/contract_bench.py                 # table to stdout
    python scripts/contract_bench.py --json out.json # + machine-readable report
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_ROOT = os.path.dirname(HERE)
if AGENT_ROOT not in sys.path:
    sys.path.insert(0, AGENT_ROOT)

FIXTURES = os.path.join(AGENT_ROOT, "tests", "contract_bench", "fixtures")
DRIFT_KINDS = ("wrong_path", "wrong_method", "missing_endpoint", "envelope_mismatch",
               "request_body_mismatch", "wrong_service", "stale_contract")
ROUTE_KINDS = {"wrong_path", "wrong_method", "missing_endpoint", "stale_contract"}
PYTHON_STACKS = {"python-consumer", "fastapi", "django", "drf"}
_PROD, _CONS = "todo_prod", "todo_cons"
GREY_MARKERS = ("Couldn't verify", "لم نتمكن من التحقق")


def _read_tree(root: str) -> dict:
    out: dict = {}
    if not os.path.isdir(root):
        return out
    for dp, _dn, fns in os.walk(root):
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            with open(p, encoding="utf-8") as fh:
                out[rel] = fh.read()
    return out


def _new_file_diff(path: str, body: str) -> str:
    lines = body.splitlines()
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{ln}\n" for ln in lines))


def _hunk_diff(path: str, body: str, start: int, end: int) -> str:
    """A modification diff whose ONLY hunk is lines [start, end] (1-based) —
    everything else in the file (e.g. a class-level route prefix) is outside
    the hunk, exactly like a real edit to an existing file."""
    lines = body.splitlines()
    seg = lines[start - 1:end]
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -{start},0 +{start},{len(seg)} @@\n" + "".join(f"+{ln}\n" for ln in seg))


def load_cases(fixtures: str = FIXTURES) -> list[dict]:
    cases = []
    for cid in sorted(os.listdir(fixtures)):
        d = os.path.join(fixtures, cid)
        meta_p = os.path.join(d, "case.json")
        if not os.path.isfile(meta_p):
            continue
        with open(meta_p, encoding="utf-8") as fh:
            meta = json.load(fh)
        sides = ["producer", "consumer", "producer_ctx", "consumer_ctx", "producer_repo", "consumer_repo"]
        for ep in meta.get("parties") or []:          # optional: more spec todos (other projects)
            sides += [ep["dir"], ep["dir"] + "_ctx", ep["dir"] + "_repo"]
        meta["files"] = {side: _read_tree(os.path.join(d, side)) for side in sides}
        cases.append(meta)
    return cases


def _diffs_for(case: dict, side: str) -> tuple[dict, dict]:
    """({path: unified diff}, {path: full current file}) for one party."""
    files = case["files"][side]
    partial = (case.get("partial") or {}).get(side) or {}
    diffs, full = {}, {}
    for rel, body in files.items():
        if rel in partial:
            a, b = partial[rel]
            diffs[rel] = _hunk_diff(rel, body, int(a), int(b))
        else:
            diffs[rel] = _new_file_diff(rel, body)
        full[rel] = body
    for rel, body in (case["files"].get(side + "_ctx") or {}).items():
        # unchanged repo modules the pipeline reads beside the changed files
        # (py_ast.CTX_PREFIX: used for constants / include() mounts, never emits)
        full.setdefault("@ctx/" + rel, body)
    return diffs, full


def _workspace_full(case: dict, todo_diffs: dict, parties: list, contracts: list) -> dict:
    """Workspace mode (a case with `*_repo/` dirs or extra `parties`): each
    party's checkout = its changed files + `_ctx` + `_repo` (unchanged repo
    files the finalize pipeline does NOT get as a diff). The product's own
    `read_party_full_files` decides what it reads, exactly as in the pipeline.
    parties: [(dir, project_id, [todo keys])]."""
    import shutil
    import tempfile

    from v2.contracts.full_files import read_party_full_files
    root = tempfile.mkdtemp(prefix="cbench_")
    try:
        dirs: dict = {}
        index: dict = {}
        for side, pid, keys in parties:
            wsp = os.path.join(root, side)
            for sub in (side, side + "_ctx", side + "_repo"):
                for rel, body in (case["files"].get(sub) or {}).items():
                    fp = os.path.join(wsp, rel)
                    os.makedirs(os.path.dirname(fp), exist_ok=True)
                    with open(fp, "w", encoding="utf-8") as fh:
                        fh.write(body)
            os.makedirs(os.path.join(wsp, ".git"), exist_ok=True)
            dirs[pid] = wsp
            for k in keys:
                index[k] = {"project_id": pid}
        return read_party_full_files(todo_diffs, index, lambda pid: dirs.get(pid, ""),
                                     contracts=contracts)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_case(case: dict) -> dict:
    """Run one fixture through the finalize contract path; never raises."""
    from v2.contracts import contract_registry as cr
    from v2.contracts import contract_status as cs
    from v2.contracts.verifier import verify_spec_finalize
    from v2.orchestration import finalize_contracts as fc

    contracts = [json.loads(json.dumps(case["contract"]))]
    pdiff, pfull = _diffs_for(case, "producer")
    cdiff, cfull = _diffs_for(case, "consumer")
    projects = {"proj_prod": {"id": "proj_prod", "name": "producer"},
                "proj_cons": {"id": "proj_cons", "name": "consumer"}}
    for p in case.get("projects") or []:              # optional: name the parties / add services
        projects[p["id"]] = {**projects.get(p["id"], {}), **p}
    catalog = list(projects.values())                 # the spec's/tenant's projects
    todo_diffs = {_PROD: pdiff, 0: pdiff, _CONS: cdiff, 1: cdiff}
    todo_projects = {_PROD: projects["proj_prod"], 0: projects["proj_prod"],
                     _CONS: projects["proj_cons"], 1: projects["proj_cons"]}
    full = {_PROD: pfull, 0: pfull, _CONS: cfull, 1: cfull}
    sides = [("producer", "proj_prod", [_PROD, 0]), ("consumer", "proj_cons", [_CONS, 1])]
    for ep in case.get("parties") or []:              # optional: more todos of the spec
        d, f = _diffs_for(case, ep["dir"])
        pid = ep["project_id"]
        projects.setdefault(pid, {"id": pid, "name": ep.get("name") or pid})
        for k in (ep["todo_id"], int(ep["todo_idx"])):
            todo_diffs[k], todo_projects[k], full[k] = d, projects[pid], f
        sides.append((ep["dir"], pid, [ep["todo_id"], int(ep["todo_idx"])]))
    catalog = list(projects.values())
    if case.get("parties") or any(case["files"].get(x) for x in ("producer_repo", "consumer_repo")):
        for k, files in _workspace_full(case, todo_diffs, sides, contracts).items():
            full[k] = {**(full.get(k) or {}), **files}
    atlas = {k: [tuple(r) for r in v] for k, v in (case.get("atlas") or {}).items()}

    def no_routes(p):                                # atlas: what each project already serves
        return list(atlas.get((p or {}).get("id"), []))
    no_registry = (lambda *_a, **_k: [])             # cross-spec registry: empty

    posted: list = []

    async def _fake_post(**kw):
        posted.append({"state": kw.get("state") or ("success" if kw.get("ok") else "failure"),
                       "description": kw.get("description") or ""})
        return True

    reexec: list = []
    jev_box: dict = {}

    async def _no_repair(**kw):
        reexec.append(kw.get("party_key"))           # a todo WOULD be re-run (cost)
        return None                                  # re-execution produced nothing

    async def _go():
        ct = verify_spec_finalize(contracts=contracts, todo_diffs=todo_diffs,
                                  todo_projects=todo_projects, tenant_id="bench",
                                  producer_routes_lookup=no_routes, party_full_files=full,
                                  service_catalog=catalog)
        audit = cr.run_finalize_consumer_audit(tenant_id="bench", contracts=contracts,
                                               todo_diffs=todo_diffs, todo_projects=todo_projects,
                                               spec_id="spec_bench")
        catches = list(audit.get("catches") or [])
        enforce = await cr.run_finalize_enforce_repair(
            tenant_id="bench", contracts=contracts, todo_diffs=todo_diffs,
            todo_projects=todo_projects, re_execute=_no_repair,
            re_verify=functools.partial(cr.verify_endpoints_against_treaty,
                                        producer_lookup=no_registry),
            max_attempts=2, spec_id="spec_bench", party_full_files=full)
        ct, catches, _d = fc.reverify_after_repair(
            ct, enforce, contracts, todo_diffs, todo_projects, tenant_id="bench",
            workspace_id="", spec_id="spec_bench", catches=catches,
            verify=verify_spec_finalize, lookup=no_routes)
        from v2.contracts import conformance as conf
        catches = catches + conf.dto_mismatches_to_catches(ct.dto_mismatches or [])
        box: dict = {}
        catches = fc.capture_verdict(box, ct, contracts, enforce, catches)
        # P4: Jev on the grey zone (contract-jev; shadow by default — a no-op
        # without TYPESAFE_API_KEY; 'on' may only turn GREY into GREEN).
        from v2.contracts import jev_contract as jc
        enforce, catches = await jc.finalize_hook(box, enforce, catches, contracts=contracts,
                                                  todo_diffs=todo_diffs, todo_projects=todo_projects,
                                                  full_files=lambda: full, spec_id=case["id"])
        jev_box.update(box.get("jev_shadow") or {})
        orig = cs.post_commit_status
        cs.post_commit_status = _fake_post
        try:
            await cs.publish_spec_contract_statuses(
                pr_targets=[{"project_id": "proj_cons", "repo_full": "bench/repo",
                             "github_token": "x", "sha": "0" * 40}],
                enforce_result=enforce, audit_catches=catches, resolve_repo_token=None,
                finalize_diverged=bool(box.get("finalize_diverged")),
                finalize_reason=str(box.get("finalize_reason") or ""))
        finally:
            cs.post_commit_status = orig
        verdict = cs.contract_verdict(enforce, catches, bool(box.get("finalize_diverged")))
        reasons = sorted({str((r or {}).get("reason")) for r in (enforce.get("residual") or [])}
                         | {str((c or {}).get("reason")) for c in catches})
        return verdict, reasons, enforce

    try:
        verdict, reasons, enforce = asyncio.run(_go())
        err = ""
    except Exception as e:  # noqa: BLE001
        verdict, reasons, enforce, err = "crash", [], {}, f"{type(e).__name__}: {e}"[:200]
    st = posted[-1] if posted else {"state": "none", "description": ""}
    if st["state"] == "failure":
        outcome = "RED"
    elif st["state"] == "success" and any(m in st["description"] for m in GREY_MARKERS):
        outcome = "GREY"
    elif st["state"] == "success":
        outcome = "GREEN"
    else:
        outcome = "GREY"                              # nothing posted ≠ proof
    return {"id": case["id"], "stack": case["stack"], "expected": case["expected"],
            "kind": case.get("kind") or "", "outcome": outcome, "verdict": verdict,
            "reasons": reasons, "description": st["description"], "error": err,
            "repair_attempts": len(reexec), "jev": jev_box or None}


def _correct(r: dict) -> bool:
    return {"MATCH": "GREEN", "DRIFT": "RED", "UNKNOWN": "GREY"}[r["expected"]] == r["outcome"]


def _ratio(a: int, b: int):
    return round(a / b, 3) if b else None


def summarize(rows: list[dict]) -> dict:
    def block(rs: list[dict]) -> dict:
        red = [r for r in rs if r["outcome"] == "RED"]
        drift = [r for r in rs if r["expected"] == "DRIFT"]
        tp = sum(1 for r in red if r["expected"] == "DRIFT")
        return {
            "n": len(rs), "correct": sum(1 for r in rs if _correct(r)),
            "red": len(red), "red_tp": tp,
            "red_precision": _ratio(tp, len(red)),
            "red_recall": _ratio(tp, len(drift)),
            "grey_rate": _ratio(sum(1 for r in rs if r["outcome"] == "GREY"), len(rs)),
            "false_red_on_match": sum(1 for r in red if r["expected"] == "MATCH"),
            "false_red_on_unknown": sum(1 for r in red if r["expected"] == "UNKNOWN"),
        }
    out = {"overall": block(rows), "per_stack": {}, "per_kind": {}, "confusion": {}}
    by_stack = defaultdict(list)
    for r in rows:
        by_stack[r["stack"]].append(r)
    out["per_stack"] = {s: block(v) for s, v in sorted(by_stack.items())}
    conf = defaultdict(Counter)
    for r in rows:
        conf[r["expected"]][r["outcome"]] += 1
    out["confusion"] = {e: dict(conf[e]) for e in ("MATCH", "DRIFT", "UNKNOWN")}
    for k in DRIFT_KINDS:
        ks = [r for r in rows if r["kind"] == k]
        out["per_kind"][k] = {"n": len(ks), "red": sum(1 for r in ks if r["outcome"] == "RED")}
    py_route = [r for r in rows if r["stack"] in PYTHON_STACKS
                and (r["expected"] == "MATCH" or r["kind"] in ROUTE_KINDS)]
    out["python_route_recall"] = _ratio(sum(1 for r in py_route if _correct(r)), len(py_route))
    out["python_route_n"] = len(py_route)
    out["repair_attempts_total"] = sum(r["repair_attempts"] for r in rows)
    out["repair_attempts_on_unknown_or_match"] = sum(
        r["repair_attempts"] for r in rows if r["expected"] != "DRIFT")
    return out


def run_bench(fixtures: str = FIXTURES) -> dict:
    rows = [run_case(c) for c in load_cases(fixtures)]
    return {"rows": rows, "summary": summarize(rows), "flags": {}}


def _pct(v) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def render(report: dict) -> str:
    s = report["summary"]
    o = s["overall"]
    lines = [f"cases={o['n']} correct={o['correct']} RED={o['red']} "
             f"precision={_pct(o['red_precision'])} recall={_pct(o['red_recall'])} "
             f"grey={_pct(o['grey_rate'])} false-RED(match)={o['false_red_on_match']} "
             f"false-RED(unknown)={o['false_red_on_unknown']} "
             f"python-route-recall={_pct(s['python_route_recall'])} (n={s['python_route_n']}) "
             f"repair-attempts={s['repair_attempts_total']} "
             f"(on non-drift: {s['repair_attempts_on_unknown_or_match']})", "",
             "| stack | n | correct | RED precision | RED recall | grey |", "|---|---|---|---|---|---|"]
    for st, b in s["per_stack"].items():
        lines.append(f"| {st} | {b['n']} | {b['correct']} | {_pct(b['red_precision'])} | "
                     f"{_pct(b['red_recall'])} | {_pct(b['grey_rate'])} |")
    lines += ["", "confusion (expected → GREEN / RED / GREY):"]
    for e, c in s["confusion"].items():
        lines.append(f"  {e:8s} GREEN={c.get('GREEN', 0):2d} RED={c.get('RED', 0):2d} "
                     f"GREY={c.get('GREY', 0):2d}")
    lines += ["", "drift kinds caught (RED / n): " + ", ".join(
        f"{k}={v['red']}/{v['n']}" for k, v in s["per_kind"].items())]
    lines += ["", "per case:"]
    for r in report["rows"]:
        mark = "ok " if _correct(r) else "BAD"
        lines.append(f"  {mark} {r['id']:34s} exp={r['expected']:7s} {r['kind'] or '':22s} "
                     f"got={r['outcome']:5s} reasons={','.join(r['reasons'])}"
                     + (f" ERR={r['error']}" if r["error"] else ""))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", help="write the full report as JSON here")
    ap.add_argument("--fixtures", default=FIXTURES)
    a = ap.parse_args(argv)
    import logging
    logging.disable(logging.CRITICAL)
    rep = run_bench(a.fixtures)
    print(render(rep))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, indent=2, sort_keys=True, default=str)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
