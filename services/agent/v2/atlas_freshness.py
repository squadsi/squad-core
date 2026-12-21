"""v2/atlas_freshness.py — pre-spec Atlas freshness gate.

Architecture (2026-05-27 — non-blocking rewrite):
    The gate NEVER blocks the spec on a re-index. When a project is
    stale, it enqueues a background `run_indexing` ARQ job (delta
    mode), writes `atlas_staleness` into session.data so analyzer/
    planner grounding can warn the LLM that recent changes may not
    be reflected in Atlas yet, and returns immediately. The push
    webhook (`webhooks/github.handle_push`) is the canonical refresh
    trigger; this gate is the safety net that catches cases where
    the webhook hasn't fired yet (initial onboarding, dropped
    delivery, etc).

Pre-2026-05-27 the gate ran `index_project` synchronously in the
spec's hot path. A 89-file delta took 638s in production. Customer
saw "still indexing… (531s elapsed)" while their spec sat idle.
That blocking pattern is gone — staleness is communicated to the
LLM via grounding, the background job catches up at its own pace.

Problem this gate was built for (S-THXKVJ, 2026-05-24):
    Customer pushed a migration ~6 hours before sending a spec. Atlas
    for that project was last indexed ~29 hours ago — predating the
    migration. Analyzer planned against the OLD schema, executor
    produced 0 file changes across 3×5 retries. Spec stuck.

    Non-blocking fix: enqueue background re-index + tell the
    analyzer/planner via grounding that the listed files may have
    changed since the last atlas snapshot. The existing inject-and-
    re-analyze handler from 2026-05-24 catches downstream drift.

Contract:
    `ensure_projects_fresh(project_ids, all_projects, session, wa_send)`
    For each project_id:
      1. Resolve each repo's HEAD SHA via `git ls-remote`.
      2. Compare HEAD vs `index_meta.last_indexed_sha`.
      3. If any repo for the project is stale:
           - Enqueue `enqueue_indexing(project_id, ..., force_full=False)`
             (ARQ delta job; idempotent via `indexing:{pid[:12]}`).
           - Persist `session.data.atlas_staleness[project_id]` with
             stale repo list + SHAs so grounding helpers can pick it
             up.
           - Send customer ONE brief "index refreshing in background"
             message (deduped per session/project).
           - Return immediately.
      4. Cache "already-checked-this-session" in session.data so we
         don't re-check the same project on todo 2, 3, ...

Gated by `SQ_ATLAS_FRESHNESS_GATE` env var (default `true`). Set to
`false` to disable in incidents; the gate then no-ops.

Fail mode:
    Any failure during freshness check or enqueue is logged + the
    gate proceeds. Stale Atlas is recoverable downstream (the inject-
    and-re-analyze handler from 2026-05-24 catches the symptom).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from typing import Any, Callable, Optional

from workspace.child_env import scrubbed_create_subprocess_exec as _scrubbed_exec

# ── Public API ────────────────────────────────────────────────────────


def is_enabled() -> bool:
    """Default ON. Flip via SQ_ATLAS_FRESHNESS_GATE=false in an incident.

    2026-05-24 architecture note: this gate is now invoked ONCE per
    spec (at the spec-pipeline entry in spec_pipeline_v2, BEFORE the
    DAG-parallel driver kicks). It MUST NEVER be invoked per-todo —
    parallel todos race the cache and send duplicate "Refreshing…"
    messages to the customer. If you add another call site, put it
    at a spec-level entry, not inside the per-todo path.
    """
    return (os.getenv("SQ_ATLAS_FRESHNESS_GATE", "true") or "true").lower() not in {
        "0", "false", "no", "off",
    }


async def ensure_projects_fresh(
    *,
    project_ids: list[str],
    all_projects: dict[str, dict],
    session: dict[str, Any],
    wa_send: Optional[Callable] = None,
) -> dict[str, str]:
    """Ensure Atlas is up-to-date for every project in `project_ids`.
    Returns a dict mapping project_id → status (one of `fresh`,
    `cached`, `reindexed`, `skipped`, `error:<reason>`).
    """
    if not is_enabled():
        return {pid: "skipped (gate disabled)" for pid in project_ids}

    tenant_id = (session.get("tenant_id") or "").strip()
    sid = (session.get("id") or "").strip()
    if not tenant_id:
        return {pid: "skipped (no tenant_id)" for pid in project_ids}

    # 2026-05-24: read cache from DB-direct (not the in-memory session
    # dict). Recovery's stranded-resume path re-runs the pipeline with
    # a freshly-loaded session snapshot that DOES include any persisted
    # cache, but other re-entry paths may pass a stale snapshot. The
    # DB lookup makes the cache authoritative.
    checked_set = _load_checked_from_db(sid) if sid else set()

    out: dict[str, str] = {}
    newly_checked: list[str] = []
    for pid in project_ids:
        if not pid:
            continue
        if pid in checked_set:
            out[pid] = "cached"
            continue
        project = all_projects.get(pid) or {}
        if not project:
            out[pid] = "skipped (project not found)"
            continue
        try:
            status = await _ensure_one_project_fresh(
                project_id=pid, project=project,
                tenant_id=tenant_id, session=session, wa_send=wa_send,
            )
            out[pid] = status
            newly_checked.append(pid)
        except Exception as _err:  # noqa: BLE001
            # Fail-open per module docstring.
            print(
                f"[atlas_freshness] project={pid[:14]} sid={sid[:12]}: "
                f"check failed (fail-open, proceeding with stale atlas): "
                f"{type(_err).__name__}: {str(_err)[:240]}",
                flush=True,
            )
            out[pid] = f"error: {type(_err).__name__}: {str(_err)[:120]}"

    # Persist the cache so todos 2, 3, ... in this spec don't re-check.
    if newly_checked and sid:
        try:
            updated = sorted(checked_set | set(newly_checked))
            _persist_checked(sid, updated)
        except Exception as _p_err:  # noqa: BLE001
            print(
                f"[atlas_freshness] cache persist failed (non-fatal): "
                f"{type(_p_err).__name__}: {_p_err}",
                flush=True,
            )

    return out


# ── Per-project work ──────────────────────────────────────────────────


async def _ensure_one_project_fresh(
    *,
    project_id: str,
    project: dict,
    tenant_id: str,
    session: dict[str, Any],
    wa_send: Optional[Callable],
) -> str:
    """Check every repo for this project; re-index if any is stale.
    Returns `fresh` (nothing to do) or `reindexed` (work was done).
    Raises on hard failures so the caller can fail-open per project.
    """
    repos = project.get("repos") or {}
    if not repos:
        return "fresh (no repos)"

    pname = project.get("name") or project_id

    # Resolve token once per project (tenant-scoped, same for all repos).
    try:
        from identity.github_token import require_github_token
        token = require_github_token(tenant_id)
    except Exception as _t_err:  # noqa: BLE001
        # No token = we can't ls-remote private repos. Best to skip
        # silently rather than 404 the spec.
        print(
            f"[atlas_freshness] project={project_id[:14]}: no GitHub "
            f"token (fail-open): {_t_err}",
            flush=True,
        )
        return f"skipped (no token: {type(_t_err).__name__})"

    stale_repos: list[tuple[str, str, str]] = []  # (repo_alias, head_sha, last_sha)
    for repo_alias, raw_repo in repos.items():
        full_repo = _extract_full_repo(raw_repo)
        if not full_repo:
            continue
        branch = _extract_branch(raw_repo) or "HEAD"

        head_sha = await _ls_remote_head_sha(full_repo, token, branch)
        if not head_sha:
            # ls-remote failed — skip this repo (will be caught downstream
            # if the workspace clone fails).
            continue
        last_sha = _get_last_indexed_sha(project_id, repo_alias) or ""
        if not last_sha:
            # ── 2026-05-24 NEVER trigger FULL from the spec hot path ──
            # `last_indexed_sha` empty means the indexer would go
            # FULL (no delta base). FULL re-index on a real customer
            # repo is 5-15min of Bedrock embedding cost + dashboard
            # status flicker ("indexing 0%") that looks like data
            # loss to the customer. Worth doing in background, NOT
            # synchronously in the customer's spec hot path. Skip and
            # let the background reindex cron / customer's manual
            # "Reindex" button handle initial indexing.
            print(
                f"[atlas_freshness] project={project_id[:14]} repo="
                f"{repo_alias}: no prior indexed SHA — skipping (FULL "
                f"re-index would block customer spec for 10+ min; "
                f"background cron will handle initial index)",
                flush=True,
            )
            continue
        if head_sha != last_sha:
            stale_repos.append((repo_alias, head_sha, last_sha))

    if not stale_repos:
        return "fresh"

    sid_for_flag = (session.get("id") or "").strip()
    print(
        f"[atlas_freshness] project={project_id[:14]} STALE — "
        f"{len(stale_repos)} repo(s); enqueueing background re-index: "
        f"{[(r, h[:7], (l or '-')[:7]) for r, h, l in stale_repos]}",
        flush=True,
    )

    # 2026-05-27: never block the spec on a re-index. Enqueue an ARQ
    # delta job (idempotent via `indexing:{pid[:12]}` job id; if another
    # call site already enqueued one for this project it deduplicates
    # at the queue level) and write `atlas_staleness` into session.data
    # so analyzer/planner grounding can warn the LLM that listed repos
    # may have changes the atlas snapshot doesn't reflect yet.
    _admins = list(project.get("admins") or []) or [
        (session.get("phone") or "atlas-freshness")
    ]
    enqueue_err: str | None = None
    try:
        from job_queue.enqueue import enqueue_indexing
        await enqueue_indexing(project_id, project, _admins, force_full=False)
    except Exception as _eq:  # noqa: BLE001
        enqueue_err = f"{type(_eq).__name__}: {str(_eq)[:200]}"
        print(
            f"[atlas_freshness] project={project_id[:14]} enqueue FAILED "
            f"(fail-open, proceeding with stale atlas + grounding warning): "
            f"{enqueue_err}",
            flush=True,
        )

    # Persist the staleness payload so grounding helpers can find it
    # WITHOUT having to re-resolve SHAs.
    try:
        _persist_staleness(
            sid_for_flag,
            project_id,
            {
                "stale_repos": [
                    {"repo": r, "head_sha": h, "last_indexed_sha": ls}
                    for r, h, ls in stale_repos
                ],
                "enqueued_at": int(time.time()),
                "enqueue_error": enqueue_err,
            },
        )
    except Exception as _ps:  # noqa: BLE001
        # Persistence failure shouldn't kill the spec — at worst the
        # LLM doesn't get the staleness warning. The inject-and-re-
        # analyze handler from 2026-05-24 still catches drift.
        print(
            f"[atlas_freshness] staleness persist failed (non-fatal): "
            f"{type(_ps).__name__}: {_ps}",
            flush=True,
        )

    # ONE brief customer-visible message — deduped per (session, project).
    # No "still indexing… (Xs elapsed)" pings — the spec is already
    # running, the customer doesn't need a timer.
    # todo-reactions gate: pre-spec phase is silent under the new UX
    # (spec card is the first visible signal). The atlas-refresh notice
    # is replaced by quiet background reindex — staleness still grounds
    # the analyzer via session.data, so the LLM still sees the warning.
    if (
        wa_send is not None
        and session.get("phone")
        and not _already_notified(sid_for_flag, project_id)
        and False
    ):
        try:
            await wa_send(
                session["phone"],
                f"🔄 Refreshing the *{pname}* code index in the background — "
                f"continuing with your task now (recent changes will be "
                f"picked up automatically).",
                session.get("channel", "web") or "web",
                session.get("chat_id", session["phone"]) or session["phone"],
            )
            _mark_notified(sid_for_flag, project_id)
        except Exception:
            pass

    if enqueue_err:
        return f"enqueue_failed ({enqueue_err[:60]})"
    return f"enqueued_bg ({len(stale_repos)} repo(s))"


# ── Helpers ───────────────────────────────────────────────────────────


def _extract_full_repo(raw_repo) -> str:
    """projects.repos values may be a `owner/repo` string OR a dict with
    a `url`/`full_repo` key. Normalize."""
    if isinstance(raw_repo, dict):
        for k in ("full_repo", "url", "repo"):
            v = raw_repo.get(k)
            if v:
                return _normalize_repo(str(v))
        return ""
    return _normalize_repo(str(raw_repo or ""))


def _extract_branch(raw_repo) -> str:
    if isinstance(raw_repo, dict):
        return (raw_repo.get("branch") or "").strip()
    return ""


def _normalize_repo(v: str) -> str:
    v = (v or "").strip()
    if not v:
        return ""
    if v.startswith("git@github.com:"):
        v = v[len("git@github.com:"):]
    elif "github.com/" in v:
        v = v.split("github.com/", 1)[1]
    if v.endswith(".git"):
        v = v[:-4]
    return v


async def _ls_remote_head_sha(
    full_repo: str, token: str, branch: str, *, timeout: int = 12,
) -> str:
    """Return the HEAD SHA of `branch` (or repo HEAD if branch='HEAD').
    Empty string on any failure — caller treats as "skip this repo".
    """
    if not full_repo:
        return ""
    authed_url = f"https://x-access-token:{token}@github.com/{full_repo}.git"
    ref = branch if branch and branch != "HEAD" else "HEAD"
    try:
        proc = await _scrubbed_exec(
            "git", "ls-remote", authed_url, ref,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            return ""
        if proc.returncode != 0:
            return ""
        # Output shape: "<sha>\t<ref>\n" (possibly multiple refs).
        first_line = (stdout or b"").decode(errors="replace").splitlines()[:1]
        if not first_line:
            return ""
        sha = first_line[0].split("\t", 1)[0].strip()
        if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha.lower()):
            return sha
        return ""
    except FileNotFoundError:
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _get_last_indexed_sha(project_id: str, repo_alias: str) -> str:
    """Read `index_meta.last_indexed_sha` for the (project, repo) pair.
    Empty string if no row or query failure."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT last_indexed_sha FROM index_meta "
                "WHERE project_id = %s AND repo_name = %s",
                (project_id, repo_alias),
            )
            row = cur.fetchone()
            if not row:
                return ""
            return (row.get("last_indexed_sha") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _persist_staleness(
    session_id: str, project_id: str, payload: dict,
) -> None:
    """Write `data.atlas_staleness[project_id] = payload` into v2_sessions.

    `payload` shape (this module is the single writer):
      {
        "stale_repos": [
          {"repo": str, "head_sha": str, "last_indexed_sha": str},
          ...
        ],
        "enqueued_at": int (unix seconds),
        "enqueue_error": str | null,
      }

    Read with `get_atlas_staleness(session, project_id)` from analyzer
    / planner grounding helpers — that reader normalizes the shape
    and returns None when the project isn't stale.
    """
    if not session_id or not project_id:
        return
    from psycopg2.extras import Json

    import db

    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE v2_sessions
               SET data = COALESCE(data, '{}'::jsonb)
                          || jsonb_build_object(
                              'atlas_staleness',
                              COALESCE(data->'atlas_staleness', '{}'::jsonb)
                              || jsonb_build_object(%s, %s::jsonb)
                          )
             WHERE id = %s
            """,
            (project_id, Json(payload), session_id),
        )


def get_atlas_staleness(session: dict, project_id: str) -> dict | None:
    """Read the staleness payload for `project_id` from a session dict.

    Returns None when the project isn't marked stale. Returns the
    payload dict written by `_persist_staleness` otherwise.

    Grounding helpers (analyzer_grounding, planner_grounding) call
    this to decide whether to inject "atlas may be out of date for
    these files: X, Y, Z — read them directly before planning" into
    the LLM prompt.
    """
    if not project_id:
        return None
    data = (session or {}).get("data") or {}
    if not isinstance(data, dict):
        return None
    bucket = data.get("atlas_staleness") or {}
    if not isinstance(bucket, dict):
        return None
    payload = bucket.get(project_id)
    if not isinstance(payload, dict):
        return None
    return payload


def build_staleness_warning(session: dict, project_id: str) -> str:
    """Format the staleness payload as a grounding block.

    Returns "" when the project isn't stale or the payload is missing.
    Callers (analyzer_grounding, planner_grounding) prepend the result
    to the Atlas brief so the LLM reads the staleness warning BEFORE
    treating any atlas fact as authoritative.

    Output shape (markdown):
        ## ATLAS FRESHNESS WARNING
        Atlas for this project does not yet reflect the latest commits.
        Background re-index is in flight. Stale repos:
          - <repo>: indexed at <sha[:8]>, HEAD now at <sha[:8]>
        Action: verify any atlas fact you rely on by reading the actual
        file with read_file. Do NOT assume atlas symbol locations,
        schema columns, or endpoint signatures are current.
    """
    payload = get_atlas_staleness(session, project_id)
    if not payload:
        return ""
    stale_repos = payload.get("stale_repos") or []
    if not isinstance(stale_repos, list) or not stale_repos:
        return ""

    lines = [
        "## ATLAS FRESHNESS WARNING",
        "Atlas for this project does not yet reflect the latest commits "
        "on the default branch. A background re-index is already in flight.",
        "",
        "Stale repos:",
    ]
    for entry in stale_repos:
        if not isinstance(entry, dict):
            continue
        repo = entry.get("repo") or "?"
        head = (entry.get("head_sha") or "")[:8] or "?"
        last = (entry.get("last_indexed_sha") or "")[:8] or "(never)"
        lines.append(f"  - `{repo}`: indexed at `{last}`, HEAD now at `{head}`")
    lines.extend([
        "",
        "**Action:** any atlas fact (symbol locations, schema columns, "
        "endpoint signatures, file paths) MAY be out of date. Verify by "
        "reading the actual file with `read_file` before relying on it. "
        "If atlas claims a symbol exists but the file disagrees, trust "
        "the file.",
        "",
    ])
    return "\n".join(lines) + "\n"


def _persist_checked(session_id: str, checked: list[str]) -> None:
    """Write the per-session cache so subsequent todos don't re-check."""
    if not session_id:
        return
    from psycopg2.extras import Json

    import db

    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE v2_sessions
               SET data = COALESCE(data, '{}'::jsonb)
                          || jsonb_build_object('atlas_fresh_checked', %s::jsonb)
             WHERE id = %s
            """,
            (Json(checked), session_id),
        )


def _load_checked_from_db(session_id: str) -> set:
    """Read the per-session cache directly from the DB. Authoritative —
    works across recovery resumes and other re-entry paths that pass a
    stale in-memory session snapshot.
    """
    if not session_id:
        return set()
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT data->'atlas_fresh_checked' AS c FROM v2_sessions WHERE id = %s",
                (session_id,),
            )
            row = cur.fetchone()
        if not row:
            return set()
        val = row.get("c") or []
        if isinstance(val, list):
            return {str(x) for x in val if x}
        return set()
    except Exception:  # noqa: BLE001
        return set()


def _already_notified(session_id: str, project_id: str) -> bool:
    """True if we already sent the customer the "🔍 Refreshing…"
    message for THIS (session, project). Recovery's stranded-resume
    re-fires the pipeline → re-fires this gate → without this guard,
    the customer sees the same message twice. The flag lives in
    v2_sessions.data.atlas_freshness_notified (list of project_ids).
    """
    if not session_id or not project_id:
        return False
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT data->'atlas_freshness_notified' AS n FROM v2_sessions WHERE id = %s",
                (session_id,),
            )
            row = cur.fetchone()
        if not row:
            return False
        val = row.get("n") or []
        if isinstance(val, list):
            return project_id in {str(x) for x in val if x}
        return False
    except Exception:  # noqa: BLE001
        return False


def _mark_notified(session_id: str, project_id: str) -> None:
    """Append `project_id` to the session's notified-projects list.
    Idempotent — duplicate appends are harmless because
    `_already_notified` uses set-membership."""
    if not session_id or not project_id:
        return
    try:
        from psycopg2.extras import Json

        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET data = COALESCE(data, '{}'::jsonb)
                              || jsonb_build_object(
                                  'atlas_freshness_notified',
                                  COALESCE(data->'atlas_freshness_notified', '[]'::jsonb)
                                  || %s::jsonb
                              )
                 WHERE id = %s
                """,
                (Json([project_id]), session_id),
            )
    except Exception:  # noqa: BLE001
        # Marker failure → next gate pass may re-send the customer
        # message. Annoying but non-fatal; better than crashing the
        # spec.
        pass
