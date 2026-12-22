"""agent/ci/gate_repair.py — one repair loop for the «ready» gates (repo tests, requested items, clean-env import).

The same safety rules as the static-check repair (agent/ci/static_repair.py, pytest #14853 runs 4/5):
  * the strongest configured coding model (or SQ_STATIC_REPAIR_MODEL / the «static_repair» stage) gets the problem
    list, the change's diff and the request; it edits the workspace with its tools (ratchet._inline_fix);
  * the UNDO GUARD: a round that deletes lines the change added without re-adding them in another shape «fixed» the
    problem by undoing the request — it is reverted and the next round is told why;
  * a round is re-checked right away; one that does not lower the problem count is reverted; the loop stops when
    clean, after SQ_GATE_REPAIR_ROUNDS rounds (default 2), or when the request's cost cap is reached.
Never raises.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.gate_repair")

SYSTEMS = {
    "tests": ("You fix FAILING TESTS in an existing repository, in place, with the smallest correct change. The tests "
              "below pass on the base branch (or are new tests the change added) and fail or hang after the change. Fix "
              "the change's code (or the change's own new tests when they are wrong) — never delete or skip a test, "
              "never weaken an assertion, never add sleeps, never remove what the request asked for. A «hang» means "
              "the code waits forever: make the waiting bounded."),
    "requirements": ("You complete a code change so it delivers EVERY item the request asked for. The items below are "
                     "missing from the change. Add exactly what each item asks, in the style of the surrounding code, "
                     "without removing anything the change already does."),
    "import": ("You fix a Python package that cannot be imported in a clean environment that has ONLY its declared "
               "runtime dependencies. Do not add new runtime dependencies: move typing-only imports under "
               "«if TYPE_CHECKING:», use the standard library, or guard optional imports. Keep the behaviour."),
}


_TOOLS_NOTE = (" Read the files first; use write_file with old_str/new_str for precise edits (never rewrite a whole large "
               "file); never run git.")
SYSTEMS = {k: v + _TOOLS_NOTE for k, v in SYSTEMS.items()}


def rounds() -> int:
    try:
        return max(0, min(5, int(os.getenv("SQ_GATE_REPAIR_ROUNDS", "2") or 2)))
    except ValueError:
        _log.warning("gate_repair.bad_rounds_env")
        return 2


def build_task(kind: str, problems: list, details: dict, diff: str, original_task: str, history: list,
               round_no: int, of: int) -> str:
    """PURE. The repair prompt."""
    lines = [f"Round {round_no} of {of}. Problems to fix ({len(problems)}):"]
    for p in problems[:25]:
        d = str((details or {}).get(p) or "").strip()
        lines.append(f"- {p}" + (f"\n  ~~~\n  {d[-1200:]}\n  ~~~" if d else ""))
    if history:
        lines += ["", "Earlier rounds:", *history[-4:]]
    if original_task:
        lines += ["", "The request this change implements (keep every part of it):", original_task[:4000]]
    if diff:
        lines += ["", "The change so far (diff vs the base branch):", "~~~diff", diff[:14000], "~~~"]
    lines += ["", "Edit the files in place with your tools. Do not explain; make the edits."]
    return "\n".join(lines)


async def repair_loop(*, cwd: str, base_sha: str, kind: str, problems: list, details: Optional[dict] = None,
                      check: Callable[[], Awaitable[tuple]], fix: Optional[Callable[..., Awaitable[Any]]] = None,
                      budget_ok: Optional[Callable] = None, on_status: Optional[Callable] = None,
                      original_task: str = "", project_id: str = "", max_rounds: Optional[int] = None) -> dict:
    """check() -> (ok, problems_left, details). → {ok, rounds, files_changed, problems, stopped, model}."""
    from agent.ci import static_repair as sr  # noqa: PLC0415
    res: dict = {"ok": False, "rounds": [], "files_changed": [], "problems": list(problems), "stopped": "",
                 "model": ""}
    limit = rounds() if max_rounds is None else max(0, int(max_rounds))
    if not problems or limit <= 0:
        res["stopped"] = "nothing to repair" if not problems else "no repair rounds configured"
        return res
    touched: set = set()
    try:
        model, provider, why = await asyncio.to_thread(sr.repair_model)
        res["model"] = model or "the execution stage model"
        if fix is None:
            from agent.ci.ratchet import _inline_fix as fix  # noqa: PLC0415
        _rm, change_added = await asyncio.to_thread(sr._diff_lines, cwd, base_sha or "HEAD")
        history: list = []
        cur, cur_details = list(problems), dict(details or {})
        for i in range(1, limit + 1):
            if budget_ok is not None:
                try:
                    within = bool(await asyncio.to_thread(budget_ok))
                except Exception as e:  # noqa: BLE001
                    _log.debug("gate_repair.budget_check_failed", error=type(e).__name__)
                    within = True
                if not within:
                    res["stopped"] = "the request's cost cap is reached"
                    break
            if on_status:
                try:
                    await on_status(f"🔧 {kind} repair round {i}/{limit}: {len(cur)} problem(s)…")
                except Exception as e:  # noqa: BLE001
                    _log.debug("gate_repair.status_failed", error=type(e).__name__)
            diff = await asyncio.to_thread(sr.change_diff, cwd, base_sha or "HEAD", [])
            task = build_task(kind, cur, cur_details, diff, original_task, history, i, limit)
            snap = await asyncio.to_thread(sr.snapshot, cwd)
            try:
                await fix(cwd, task, project_id, model_override=(model, provider) if model else None,
                          system=SYSTEMS.get(kind, SYSTEMS["tests"]), max_rounds=25, cost_stage=f"{kind}_repair")
            except Exception as e:  # noqa: BLE001
                _log.warning("gate_repair.fix_failed", kind=kind, error=f"{type(e).__name__}: {str(e)[:160]}")
            r_rm, r_add = await asyncio.to_thread(sr._diff_lines, cwd, snap["sha"])
            undone = sr.undone_lines(r_rm, r_add, change_added, set())
            if undone:
                await asyncio.to_thread(sr.restore, cwd, snap)
                res["rounds"].append({"round": i, "before": len(cur), "after": len(cur), "reverted": True,
                                      "undid": len(undone)})
                history.append(f"- round {i}: REVERTED — it deleted lines the change was asked to add: "
                               + "; ".join(undone[:5]) + ". Keep them.")
                _log.warning("gate_repair.undo_rejected", kind=kind, round=i, lines=len(undone))
                continue
            changed = await asyncio.to_thread(sr.changed_since, cwd, snap)
            if not changed:
                res["rounds"].append({"round": i, "before": len(cur), "after": len(cur), "reverted": False})
                history.append(f"- round {i}: no file was changed.")
                continue
            ok, left, left_details = await check()
            rec = {"round": i, "before": len(cur), "after": 0 if ok else len(left)}
            if ok:
                touched.update(changed)
                res["rounds"].append(rec)
                res.update(ok=True, problems=[])
                break
            if len(left) >= len(cur):
                await asyncio.to_thread(sr.restore, cwd, snap)
                rec["reverted"] = True
                res["rounds"].append(rec)
                history.append(f"- round {i}: {len(cur)}→{len(left)} (not fewer) — REVERTED; try a different fix.")
                continue
            touched.update(changed)
            res["rounds"].append(rec)
            history.append(f"- round {i}: {len(cur)}→{len(left)} — kept; what is left is listed above.")
            cur, cur_details = list(left), dict(left_details or {})
            res["problems"] = list(cur)
        else:
            res["stopped"] = res["stopped"] or f"{limit} round(s) used"
        res["files_changed"] = sorted(touched)
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("gate_repair.failed", kind=kind, error=f"{type(e).__name__}: {str(e)[:200]}")
        res["stopped"] = f"internal error ({type(e).__name__})"
        res["files_changed"] = sorted(touched)
        return res
    finally:
        _log.info("gate_repair.done", kind=kind, ok=res.get("ok"), rounds=len(res.get("rounds") or []),
                  stopped=res.get("stopped"))


__all__ = ["repair_loop", "build_task", "rounds", "SYSTEMS"]
