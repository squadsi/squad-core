"""v2/contracts/graft_guard.py — executor-discipline: detect a WRONG-METHOD graft.

The planner declares a contract endpoint (grounded/repaired to a real route).
The executor then edits code. The failure this guards (prod spec_3eb1b632):
the executor implemented a DIFFERENT, same-family endpoint than the contract
asked for — it grafted the phone/OTP logic onto `RegisterNewUserViaMobile`
(`register_via_mobile`) when the contract endpoint was `account/register`
(`RegisterNewUser`), so the website's signup got none of it.

The signal is structural and reuses the existing per-language producer-fact
extraction (`v2.contracts.<lang>.extract_producer_facts`): given the routes the
executor's diff actually declares, a GRAFT is "the diff declared routes, but the
contract's endpoint is NOT among them" — the change landed somewhere other than
the endpoint the contract is about.

Pure, never raises. Observability first (shadow); a caller may use the verdict
to trigger a targeted re-execution repair — never to hard-fail (I1).
"""
from __future__ import annotations

from typing import Any

from v2.contracts.resolve import _cmp_key, _last_segment  # shared matching


def graft_repair_directive(contract_method: str, contract_path: str,
                           built_instead: list[str]) -> str:
    """The corrective instruction a re-execution would use to un-graft.

    A producer graft can NOT be deterministically patched (unlike a consumer
    GET↔POST realign) — the executor edited the WRONG handler entirely, so the
    only real fix is to re-run it against the contract's endpoint. This returns
    the precise, endpoint-anchored directive for that re-execution. Pure.
    """
    m = (contract_method or "POST").upper()
    wrong = ", ".join(str(r) for r in (built_instead or []) if str(r or "").strip())
    return (
        "## CRITICAL — wrong-endpoint graft repair\n"
        f"The contract endpoint is `{m} {contract_path}`. Your change did NOT "
        f"touch it — it modified a DIFFERENT, similarly-named endpoint instead"
        f"{f' ({wrong})' if wrong else ''}. That is a graft: the consumer calls "
        f"`{contract_path}`, so the change must land on the handler that serves "
        f"`{contract_path}`.\n"
        f"Re-implement on the handler for `{m} {contract_path}` — do NOT graft "
        f"onto a same-named sibling. If `{contract_path}` genuinely does not "
        f"exist yet, CREATE it; never repurpose an unrelated existing method."
    )


def detect_graft(contract_path: str, diff_routes: list[str]) -> dict[str, Any]:
    """Decide whether the executor grafted onto the wrong endpoint.

    `contract_path`: the contract's (grounded) endpoint path.
    `diff_routes`:   routes the executor's producer diff declares (from the
                     language adapter's extract_producer_facts).

    Returns {grafted, contract_route, hit_instead, sibling}:
      - grafted=True  → the diff declared >=1 route but NONE matches the
        contract route → the change missed the contract's endpoint.
      - sibling=True  → at least one hit route shares the contract's LAST path
        segment family (e.g. register_via_mobile vs register) — the classic
        same-name lure; the highest-confidence graft.
    When the diff declares NO routes (pure logic edit, no endpoint touched) the
    guard stays silent (grafted=False) — it cannot tell, so it never guesses.
    """
    out: dict[str, Any] = {
        "grafted": False, "contract_route": contract_path or "",
        "hit_instead": [], "sibling": False,
    }
    try:
        ckey = _cmp_key(str(contract_path or ""))
        routes = [str(r) for r in (diff_routes or []) if str(r or "").strip()]
        if not ckey or not routes:
            return out
        rkeys = [(r, _cmp_key(r)) for r in routes]
        if any(rk == ckey for _r, rk in rkeys):
            return out  # the contract's own endpoint WAS implemented — clean.
        # Contract endpoint absent, yet the diff declared other routes → graft.
        cseg = _last_segment(ckey)
        out["grafted"] = True
        out["hit_instead"] = [r for r, _rk in rkeys]
        out["sibling"] = any(_last_segment(rk) != cseg and
                             (cseg in _last_segment(rk) or _last_segment(rk) in cseg)
                             for _r, rk in rkeys)
        return out
    except Exception:
        return out
