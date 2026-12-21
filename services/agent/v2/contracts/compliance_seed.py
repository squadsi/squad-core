"""Default-pass seeding for the required `squadcode/contract-compliance` check.

2026-07-23 incident: `squadcode/contract-compliance` was a REQUIRED status check
on some customer branches (set by the customer, or by the since-removed
autoprotect — Squad no longer touches branch protection, 2026-10-22).
But Squad only POSTs that status on the PRs its OWN spec finalize
produces. So any OTHER pull request — a human developer's PR, or a Squad PR opened before the check existed — has the
required context MISSING and GitHub blocks the merge FOREVER ("Expected — waiting
for status to be reported"). A developer's PR "hangs and never completes".

Fix: a best-effort sweep posts a `success` seed on exactly those PRs the contract
engine does NOT govern — a HUMAN-authored branch (not `squadcode/*`) that has NO
contract-compliance status yet. It NEVER touches a Squad branch (finalize owns
its verdict, pending→success/failure) and NEVER overwrites an existing status
(especially a real `failure`). A genuine cross-repo violation still goes RED and
still blocks the merge; only ungoverned PRs get the default pass.

2026-07-24 extension: the seed skipped `squadcode/*` by design (finalize owns
their verdict), but a multi-repo spec that MISSES one repo's status (b2bService
#18: verdict posted to the sibling repos, never to this one) leaves that Squad PR
stuck "waiting" forever too. So this now ALSO backfills a stranded Squad PR —
one with NO status past a grace window (finalize has definitely landed or never
will) — with a FAIL-CLOSED `failure` (never `success`: we never greenlight an
unverified cross-repo PR). Self-correcting: a later finalize verdict overwrites
it (GitHub latest-status-wins). Kill-switch `contract_compliance_backfill`.

2026-11-18: a check that has
not run on a commit is `pending`, never `failure`. The backfill fired on a NEW head that
Squad itself had just pushed to an old PR (v1API#452: the migration follow-up's commit,
"failure: Couldn't verify — no verdict reported" two minutes after the push). Now a Squad
head without a verdict gets `pending` "not run on this commit yet" and the contract check
is re-run for it (v2/contracts/head_moved.py); an earlier fail-closed backfill `failure` on
a head is replaced the same way. Off = the legacy fail-closed `failure`.

Everything here is best-effort and never raises into the worker (I1).
"""
from __future__ import annotations

import datetime as _dt

from observability.logging import get_logger

CONTEXT = __import__("branding").STATUS_CONTEXT   # was squadcode/contract-compliance
_SQUAD_BRANCH_PREFIX = __import__("branding").own_branch_prefixes()   # tuple: current + legacy prefix
_log = get_logger("squadcode.contract_compliance_seed")

# A Squad PR that finalize never reported on is stuck "waiting for status to be
# reported" forever (2026-07-24 incident: b2bService #18 — a multi-repo spec
# posted the verdict to its other repos but MISSED this one; the seed skips
# squadcode/* by design, so nothing ever resolved it). After this grace window a
# finalize verdict has DEFINITELY either landed (→ existing_state truthy, we skip)
# or will never land — so a still-empty check is genuinely stranded. Pending-first
# (contract_status) posts within seconds of a live spec, so 90 min with ZERO
# status means no live spec owns this PR.
_SQUAD_GRACE_MIN = 90
_BACKFILL_DESC = ("Couldn't verify: contract verification did not complete for this "
                  "PR (no verdict reported) — re-run the spec or close this PR.")


def _backfill_enabled(tenant_id: str = "") -> bool:
    """Live kill-switch, default ON. Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("contract_compliance_backfill",
                     tenant_id=tenant_id or None, default=True)
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_compliance_backfill_flag_read_failed", error=str(e))
        return True


def _unrun_pending_enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row > on. Never raises."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_compliance_unrun_flag_read_failed", error=str(e))
        return True


def _stale_rerun(state, desc, created_at) -> bool:
    """head_moved's "re-running" pending whose result never came (worker restart mid re-run)."""
    try:
        from v2.contracts import head_moved as _hm  # noqa: PLC0415
        return _hm.stale_rerun(state, desc, created_at)
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_compliance_seed.stale_check_failed", error=str(e)[:120])
        return False


def is_backfill_failure(state: str | None, desc: str | None) -> bool:
    """PURE. The fail-closed backfill's own `failure` (a check that never ran, not a verdict)."""
    return (state or "") == "failure" and "no verdict reported" in (desc or "")


def _pr_age_minutes(created_at: str) -> float:
    """Minutes since the PR was opened (0 on a bad/absent timestamp → below the
    grace window → never backfills on uncertainty)."""
    try:
        t = _dt.datetime.fromisoformat((created_at or "").replace("Z", "+00:00"))
        return max(0.0, (_dt.datetime.now(_dt.timezone.utc) - t).total_seconds() / 60.0)
    except Exception as e:  # noqa: BLE001
        _log.debug("contract_compliance_pr_age_parse_failed",
                   created_at=str(created_at)[:40], error=str(e))
        return 0.0


def should_seed_pass(head_ref: str, existing_state: str | None) -> bool:
    """PURE decision (no I/O, unit-testable). Seed a `success` ONLY when:
      * the PR has NO contract-compliance status yet (existing_state falsy), AND
      * the head branch is HUMAN-authored (not a `squadcode/*` spec branch).

    A Squad branch is governed by finalize — never seed it (would race/mask its
    real verdict). Any existing status (pending/success/failure) is left intact —
    we never overwrite a verdict, so a real RED can never be flipped green."""
    if existing_state:
        return False
    ref = (head_ref or "").strip()
    if not ref or ref.startswith(_SQUAD_BRANCH_PREFIX):
        return False
    return True


def should_backfill_squad(head_ref: str, existing_state: str | None,
                          pr_age_minutes: float,
                          grace_min: float = _SQUAD_GRACE_MIN) -> bool:
    """PURE decision: FAIL-CLOSED backfill for a stranded Squad PR — a
    `squadcode/*` branch with NO contract-compliance status whose finalize
    verdict never arrived (past the grace window). Posts `failure`, NEVER
    `success`: we never greenlight an unverified cross-repo PR (the fail-closed
    doctrine). Self-correcting — if finalize later posts a real verdict, GitHub's
    latest-status-wins overwrites this. Any existing status (incl. `pending` owned
    by a live spec) is left intact."""
    if existing_state:
        return False
    ref = (head_ref or "").strip()
    if not ref.startswith(_SQUAD_BRANCH_PREFIX):
        return False
    return pr_age_minutes >= grace_min


async def _existing_compliance(client, repo_full: str, sha: str,
                               headers: dict, *, with_time: bool = False) -> tuple:
    """(state, description[, created_at]) of squadcode/contract-compliance on `sha`;
    (None, "") when absent; ("unknown", "") on any error (→ we skip: never act on uncertainty)."""
    def _t(*a):
        return a if with_time else a[:2]
    try:
        r = await client.get(
            f"https://api.github.com/repos/{repo_full}/commits/{sha}/status",
            headers=headers)
        if r.status_code != 200:
            return _t("unknown", "", "")
        for s in (r.json().get("statuses") or []):
            if s.get("context") == CONTEXT:
                return _t((s.get("state") or "unknown"), str(s.get("description") or ""),
                          str(s.get("created_at") or s.get("updated_at") or ""))
        return _t(None, "", "")
    except Exception:
        return _t("unknown", "", "")


async def _existing_compliance_state(client, repo_full: str, sha: str,
                                     headers: dict) -> str | None:
    """The current squadcode/contract-compliance state on `sha`, or None when
    absent. Best-effort — any error reads as 'unknown' → we skip (never seed on
    uncertainty, so we can't stomp a status we failed to read)."""
    return (await _existing_compliance(client, repo_full, sha, headers))[0]


async def _check_is_required(client, repo_full: str, branch: str,
                             headers: dict) -> bool:
    """True when contract-compliance is a REQUIRED check on the base branch —
    we only seed where the customer's own rules wait for it, so we never spam
    statuses elsewhere. Reads the branch summary (GET /branches/{branch},
    contents/metadata read) — never the branch-protection API, which needs the
    Administration permission Squad does not request. Best-effort;
    unreadable → False (skip)."""
    try:
        r = await client.get(
            f"https://api.github.com/repos/{repo_full}/branches/{branch}", headers=headers)
        if r.status_code != 200:
            return False
        body = r.json()
        rsc = ((body.get("protection") or {}).get("required_status_checks") or {}) \
            if isinstance(body, dict) else {}
        ctxs = list(rsc.get("contexts") or []) + [
            c.get("context") for c in (rsc.get("checks") or []) if isinstance(c, dict)]
        return CONTEXT in ctxs
    except Exception:
        return False


async def resolve_protected_branch(repo_full: str, token: str) -> str:
    """The branch whose protection carries the required check: the repo's
    GitHub default branch (`pr_lifecycle.pr.resolve_default_branch`, cached),
    NOT `projects.default_branch` — that column is an operator hint that
    drifts from GitHub (2026-09-06 audit: a repo whose real default is
    `master` was probed on `main`, `_check_is_required` read 404 → the seed
    silently skipped the repo and its human PRs stayed "waiting" forever).
    Falls back to "main" (the resolver's own fail-soft). Never raises."""
    try:
        from pr_lifecycle import pr as _prm  # noqa: PLC0415
        return (await _prm.resolve_default_branch(repo_full, token) or "main").strip() or "main"
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_compliance_seed.default_branch_resolve_failed",
                     repo=repo_full, error=str(e)[:160])
        return "main"


async def seed_repo(client, repo_full: str, token: str,
                    default_branch: str = "main") -> int:
    """Seed default-pass statuses for one repo's open human PRs. Returns the
    number of statuses posted. Best-effort; never raises.

    `default_branch` MUST be the repo's GitHub default branch (see
    `resolve_protected_branch`) — the sweep resolves it per repo."""
    headers = {"Authorization": f"token {token}",
               "Accept": "application/vnd.github+json"}
    if not await _check_is_required(client, repo_full, default_branch, headers):
        return 0
    try:
        r = await client.get(
            f"https://api.github.com/repos/{repo_full}/pulls",
            params={"state": "open", "per_page": 100}, headers=headers)
        if r.status_code != 200:
            return 0
        prs = r.json() or []
    except Exception:
        return 0
    backfill_on = _backfill_enabled()
    unrun_pending = _unrun_pending_enabled()
    seeded = rerun_n = 0
    for pr in prs:
        head_ref = (pr.get("head") or {}).get("ref") or ""
        sha = (pr.get("head") or {}).get("sha") or ""
        if not sha:
            continue
        existing, existing_desc, existing_at = await _existing_compliance(
            client, repo_full, sha, headers, with_time=True)
        if existing == "unknown":
            continue
        # (1) HUMAN PR with no status → default-pass success (ungoverned).
        if should_seed_pass(head_ref, existing):
            state, desc = "success", "No cross-repo contract governs this PR."
        # (2) SQUAD head with no verdict (a commit Squad pushed after finalize, or finalize
        #     never reported) → head_moved: `pending` + the contract check re-run on it (never
        #     `failure`; a still-running spec is left to its finalize); an earlier fail-closed
        #     backfill `failure` is replaced the same way.
        elif unrun_pending and head_ref.startswith(_SQUAD_BRANCH_PREFIX) and (
                not existing or is_backfill_failure(existing, existing_desc)
                or _stale_rerun(existing, existing_desc, existing_at)):
            try:
                from v2.contracts import head_moved as _hm  # noqa: PLC0415
                _hm.schedule(_hm.on_head_moved(repo_full, pr.get("number"), sha, head_ref, stranded=True))
                rerun_n += 1
            except Exception as _e:  # noqa: BLE001
                _log.debug("contract_compliance_seed.rerun_schedule_failed", error=str(_e)[:120])
            continue
        # (3) legacy: stranded SQUAD PR past grace →
        #     FAIL-CLOSED failure so it can never sit "waiting" forever.
        elif not unrun_pending and backfill_on and should_backfill_squad(
                head_ref, existing, _pr_age_minutes(pr.get("created_at") or "")):
            state, desc = "failure", _BACKFILL_DESC
        else:
            continue
        try:
            pr_resp = await client.post(
                f"https://api.github.com/repos/{repo_full}/statuses/{sha}",
                headers=headers,
                json={"state": state, "context": CONTEXT, "description": desc})
            if 200 <= pr_resp.status_code < 300:
                seeded += 1
                if state == "failure":
                    _log.info("contract_compliance_seed.backfill_failclosed",
                              repo=repo_full, sha=sha[:10], branch=head_ref)
        except Exception:
            continue
    if seeded:
        _log.info("contract_compliance_seed.posted", repo=repo_full, count=seeded)
    if rerun_n:
        _log.info("contract_compliance_seed.rerun_scheduled", repo=repo_full, count=rerun_n)
    return seeded


def _repo_full_from_project(project: dict) -> str:
    """Extract owner/repo from a project's `repos` JSONB (mirrors
    _resolve_repo_full_and_token's normalization)."""
    repos = project.get("repos") or {}
    raw = next(iter(repos.values()), "") if repos else ""
    if isinstance(raw, dict):
        raw = raw.get("url", "") or ""
    rf = str(raw or "").strip()
    if rf.startswith("git@github.com:"):
        rf = rf[len("git@github.com:"):]
    elif "github.com/" in rf:
        rf = rf.split("github.com/", 1)[1]
    if rf.endswith(".git"):
        rf = rf[:-4]
    return rf.strip("/")


async def seed_compliance_once(max_repos: int = 60) -> dict:
    """Enumerate every project's repo, resolve its GitHub App token, and seed
    default-pass statuses on ungoverned human PRs. Deduped per (repo, tenant).
    Best-effort; never raises. Returns {"repos": n, "seeded": m}."""
    import httpx  # noqa: PLC0415

    import db  # noqa: PLC0415
    seen: set[tuple[str, str]] = set()
    targets: list[tuple[str, str]] = []  # (repo_full, tenant_id)
    try:
        with db.get_cursor() as cur:
            # The protected branch is resolved from GitHub per repo below —
            # never from `projects.default_branch` (drifts from reality).
            cur.execute("SELECT tenant_id, repos FROM projects")
            for row in (cur.fetchall() or []):
                d = dict(row)
                rf = _repo_full_from_project(d)
                tid = d.get("tenant_id") or ""
                if not rf or not tid:
                    continue
                key = (rf, tid)
                if key in seen:
                    continue
                seen.add(key)
                targets.append((rf, tid))
    except Exception as e:
        _log.warning("contract_compliance_seed.enum_failed", error=str(e)[:160])
        return {"repos": 0, "seeded": 0}

    seeded_total = 0
    processed = 0
    async with httpx.AsyncClient(timeout=15) as client:
        for repo_full, tenant_id in targets[:max_repos]:
            token = ""
            try:
                from api.github_app import get_token_for_tenant  # noqa: PLC0415
                token = await get_token_for_tenant(tenant_id, repo_full) or ""
            except Exception:
                token = ""
            if not token:
                continue
            processed += 1
            try:
                branch = await resolve_protected_branch(repo_full, token)
                seeded_total += await seed_repo(client, repo_full, token, branch)
            except Exception as _e:
                _log.debug("contract_compliance_seed.repo_failed",
                           repo=repo_full, error=str(_e)[:120])
    return {"repos": processed, "seeded": seeded_total}
