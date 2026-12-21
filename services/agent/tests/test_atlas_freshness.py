"""Regression for 2026-05-24 (spec_fda8ba7a4ee44dfd / S-THXKVJ).

Customer pushed a migration ~6h before the spec; Atlas hadn't re-
indexed for 29h. The analyzer queried `atlas_table` and got the
pre-migration schema. Planned a fix targeting a column that no
longer existed. Executor produced 0 file changes across 3 retries
× 5 models. Spec stuck `executing`.

`v2.atlas_freshness.ensure_projects_fresh` runs before `_analyze_todo`
and re-indexes any project whose HEAD differs from
`index_meta.last_indexed_sha`. Per-session cache means we pay the
`git ls-remote` once per project per spec, not per todo.

These tests pin:
1. Gate is on by default; respects SQ_ATLAS_FRESHNESS_GATE env.
2. Re-index is triggered when HEAD ≠ last_indexed_sha.
3. Skipped when HEAD == last_indexed_sha (no wasted work).
4. Per-session cache prevents repeat checks across todos.
5. Fail-open on every failure mode (no token, ls-remote fail, DB
   read fail, re-index crash).
6. URL normalization handles string + dict repo formats.
7. Integration regression guard — pipeline keeps calling the gate.
"""
from __future__ import annotations

import asyncio
import sys
import types
from typing import Any

# ── Helpers ────────────────────────────────────────────────────────────


def _patch(monkeypatch, **kwargs):
    """Patch v2.atlas_freshness internals (require_github_token,
    git ls-remote, last_indexed_sha lookup, index_project, db cursor)
    to keep tests offline + deterministic.

    CRITICAL: uses `monkeypatch.setitem` for sys.modules so the stubs
    are removed at test teardown. Earlier version used raw assignment
    (`sys.modules[...] = ...`) which leaked across tests — other tests
    importing the real `identity.github_token` / `indexer.scanner`
    then saw our SimpleNamespace stubs and failed with ImportError
    on missing real attributes (CI failure 2026-05-24).
    """
    import v2.atlas_freshness as af

    if "token" in kwargs:
        # Stub identity.github_token.require_github_token. Use
        # setitem so the original module is restored on teardown.
        fake_gt = types.SimpleNamespace(
            require_github_token=lambda _t: kwargs["token"],
            NoGitHubTokenError=type("NoGitHubTokenError", (Exception,), {}),
        )
        monkeypatch.setitem(sys.modules, "identity.github_token", fake_gt)

    if "head_sha" in kwargs:
        async def _fake_ls_remote(*_a, **_kw):
            return kwargs["head_sha"]
        monkeypatch.setattr(af, "_ls_remote_head_sha", _fake_ls_remote)

    if "last_sha" in kwargs:
        monkeypatch.setattr(
            af, "_get_last_indexed_sha",
            lambda _pid, _ra: kwargs["last_sha"],
        )

    if "index_calls" in kwargs:
        # 2026-05-27: the gate now ENQUEUES re-indexes (ARQ delta job)
        # instead of running `index_project` in-process. Stub
        # `job_queue.enqueue.enqueue_indexing` and capture the call
        # tuple for assertions. The kwarg name stays `index_calls` for
        # backward compatibility with the existing tests in this file.
        async def _fake_enqueue_indexing(
            project_id, project_dict, admins, force_full=False,
        ):
            kwargs["index_calls"].append((
                project_id,
                list((project_dict.get("repos") or {}).keys()),
                list(admins),
                bool(force_full),
            ))
            return None

        monkeypatch.setitem(
            sys.modules, "job_queue.enqueue",
            types.SimpleNamespace(enqueue_indexing=_fake_enqueue_indexing),
        )

    if "persist_calls" in kwargs:
        monkeypatch.setattr(
            af, "_persist_checked",
            lambda sid, checked: kwargs["persist_calls"].append((sid, list(checked))),
        )

    if "staleness_calls" in kwargs:
        # `_persist_staleness` writes session.data.atlas_staleness[pid].
        # Stub so tests can assert what payload was written without
        # touching the DB.
        monkeypatch.setattr(
            af, "_persist_staleness",
            lambda sid, pid, payload: kwargs["staleness_calls"].append(
                (sid, pid, dict(payload))
            ),
        )
    else:
        # Default no-op stub so tests that don't care about staleness
        # writes don't hit the real DB.
        monkeypatch.setattr(af, "_persist_staleness", lambda *_a, **_kw: None)

    # 2026-05-24 cache moved from session.data → DB-direct lookup so
    # recovery resumes don't bypass it. Stub the DB cache so tests can
    # pre-populate via `cached_pids` kwarg.
    _cached = set(kwargs.get("cached_pids") or ())
    monkeypatch.setattr(af, "_load_checked_from_db", lambda _sid: set(_cached))

    # 2026-05-24 customer-message dedup flag (separate from cache —
    # cache is "we already CHECKED this project", flag is "we already
    # TOLD the customer about the refresh"). Stub both to no-op so
    # tests don't hit the DB.
    _notified = set(kwargs.get("notified_pids") or ())
    monkeypatch.setattr(
        af, "_already_notified",
        lambda _sid, pid: pid in _notified,
    )
    monkeypatch.setattr(af, "_mark_notified", lambda _sid, _pid: None)


def _proj(repos: dict | None = None, name: str = "TestProj") -> dict:
    return {
        "name": name,
        "tenant_id": "t1",
        "repos": repos if repos is not None else {"main": "Acme/repo"},
    }


# ── 1) Feature flag ───────────────────────────────────────────────────


def test_default_is_enabled(monkeypatch):
    monkeypatch.delenv("SQ_ATLAS_FRESHNESS_GATE", raising=False)
    from v2.atlas_freshness import is_enabled
    assert is_enabled() is True


def test_explicit_false_disables(monkeypatch):
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "false")
    from v2.atlas_freshness import is_enabled
    assert is_enabled() is False


def test_explicit_off_disables(monkeypatch):
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "off")
    from v2.atlas_freshness import is_enabled
    assert is_enabled() is False


def test_when_disabled_no_work(monkeypatch):
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "0")
    index_calls: list = []
    _patch(monkeypatch, index_calls=index_calls)
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert "skipped" in res["p1"]
    assert index_calls == []


# ── 2) Trigger re-index when stale ────────────────────────────────────


def test_reindex_triggered_when_head_differs(monkeypatch):
    """The S-THXKVJ shape: HEAD has the new migration, Atlas has the
    pre-migration sha. The gate MUST enqueue a background delta
    re-index and write the staleness payload — non-blocking; the
    spec proceeds immediately."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    index_calls: list = []
    persist_calls: list = []
    staleness_calls: list = []
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="abc" + ("0" * 37),
        last_sha="def" + ("0" * 37),  # different → stale
        index_calls=index_calls,
        persist_calls=persist_calls,
        staleness_calls=staleness_calls,
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj({"main": "Acme/repo"})},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    # Non-blocking contract: result string starts with "enqueued"
    # (not "reindexed Xs" — the gate doesn't wait).
    assert "enqueued" in res["p1"], (
        f"expected enqueued background reindex, got {res['p1']!r}"
    )
    # enqueue_indexing was called with force_full=False (delta job).
    assert len(index_calls) == 1
    assert index_calls[0][0] == "p1"
    assert index_calls[0][3] is False, "must enqueue delta job, not force_full"
    # Session cache persisted so todos 2..N don't re-check.
    assert persist_calls == [("s1", ["p1"])]
    # Staleness payload written for grounding consumers.
    assert len(staleness_calls) == 1
    _sid, _pid, _payload = staleness_calls[0]
    assert _sid == "s1" and _pid == "p1"
    stale_repos = _payload.get("stale_repos") or []
    assert stale_repos and stale_repos[0]["repo"] == "main"
    assert stale_repos[0]["head_sha"].startswith("abc")
    assert stale_repos[0]["last_indexed_sha"].startswith("def")


def test_no_reindex_when_head_matches(monkeypatch):
    """HEAD == last_indexed_sha. Skip re-index, mark project fresh,
    still cache so subsequent todos don't re-check."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    index_calls: list = []
    persist_calls: list = []
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="abc" + ("0" * 37),
        last_sha="abc" + ("0" * 37),  # same → fresh
        index_calls=index_calls,
        persist_calls=persist_calls,
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert res["p1"] == "fresh"
    assert index_calls == []
    assert persist_calls == [("s1", ["p1"])]


def test_skip_when_no_prior_indexed_sha(monkeypatch):
    """2026-05-24 fix: NEVER trigger a re-index from the spec hot path
    when last_indexed_sha is empty. Empty SHA means the indexer would
    go FULL (no delta base) — that's 5-15 min of Bedrock embedding +
    customer-visible dashboard 'indexing 0%' flicker.

    S-THXKVJ Acme regression: my freshness gate triggered an
    'indexing' bar on the customer dashboard for ~10 min during a
    customer-visible spec. With this guard, the gate skips and lets
    the background reindex cron / customer's manual Reindex button
    handle initial indexing.
    """
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    index_calls: list = []
    persist_calls: list = []
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="abc" + ("0" * 37),
        last_sha="",  # no prior SHA — would force FULL
        index_calls=index_calls,
        persist_calls=persist_calls,
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert res["p1"] == "fresh", (
        "no last_indexed_sha should skip the gate (don't trigger FULL "
        "from spec hot path)"
    )
    assert index_calls == [], (
        "re-index must NOT fire when there's no prior SHA — that would "
        "be a FULL re-index visible to the customer"
    )


# ── 3) Per-session cache ──────────────────────────────────────────────


def test_session_cache_skips_already_checked(monkeypatch):
    """Once project_id is in the DB-backed atlas_fresh_checked cache,
    the gate returns cached without doing any work — even if Atlas
    is stale. 2026-05-24: cache lookup moved from session.data to a
    direct DB read (`_load_checked_from_db`) so recovery resumes and
    other re-entry paths that pass a stale in-memory session dict
    still see it. Test now seeds the cache via the `cached_pids`
    fixture knob."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    index_calls: list = []
    persist_calls: list = []
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="abc" + ("0" * 37),
        last_sha="def" + ("0" * 37),
        index_calls=index_calls,
        persist_calls=persist_calls,
        cached_pids=["p1"],          # seeded as already-checked
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert res["p1"] == "cached"
    assert index_calls == []  # cache hit — no work
    assert persist_calls == []  # nothing to persist


# ── 4) Fail-open paths ────────────────────────────────────────────────


def test_fails_open_when_no_token(monkeypatch):
    """No GitHub token = can't ls-remote private repos. Skip silently
    rather than 404 the spec."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")

    class _NoToken(Exception):
        pass

    def _raise(_t):
        raise _NoToken("no installation")

    monkeypatch.setitem(
        sys.modules, "identity.github_token",
        types.SimpleNamespace(
            require_github_token=_raise,
            NoGitHubTokenError=_NoToken,
        ),
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert "skipped" in res["p1"] or "no token" in res["p1"].lower()


def test_fails_open_when_ls_remote_fails(monkeypatch):
    """ls-remote returned empty (network blip, repo gone, etc.). Treat
    as 'cannot determine HEAD' → skip re-index, mark fresh, move on."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    index_calls: list = []
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="",  # ls-remote failed
        last_sha="def" + ("0" * 37),
        index_calls=index_calls,
        persist_calls=[],
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert res["p1"] == "fresh"
    assert index_calls == []


def test_fails_open_when_enqueue_crashes(monkeypatch):
    """enqueue_indexing raised (e.g. Redis unreachable, ARQ pool
    broken). The gate MUST still return + the spec MUST proceed —
    stale atlas is recoverable downstream via the inject-and-re-
    analyze handler, but blocking the spec on infra failure is not.
    """
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    _patch(
        monkeypatch,
        token="ghp_test",
        head_sha="abc" + ("0" * 37),
        last_sha="def" + ("0" * 37),
        persist_calls=[],
    )

    async def _crash(*_a, **_kw):
        raise RuntimeError("Redis connection refused")

    monkeypatch.setitem(
        sys.modules, "job_queue.enqueue",
        types.SimpleNamespace(enqueue_indexing=_crash),
    )
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "tenant_id": "t1", "phone": "+1"},
        wa_send=None,
    ))
    assert "enqueue_failed" in res["p1"] or "error" in res["p1"].lower()


def test_skip_when_no_tenant(monkeypatch):
    """Defensive: tenant_id missing means token can't be resolved."""
    monkeypatch.setenv("SQ_ATLAS_FRESHNESS_GATE", "true")
    from v2.atlas_freshness import ensure_projects_fresh

    res = asyncio.run(ensure_projects_fresh(
        project_ids=["p1"],
        all_projects={"p1": _proj()},
        session={"id": "s1", "phone": "+1"},  # no tenant_id
        wa_send=None,
    ))
    assert "no tenant_id" in res["p1"].lower()


# ── 5) Repo URL normalization ─────────────────────────────────────────


def test_repo_url_normalization_handles_string_format():
    from v2.atlas_freshness import _extract_full_repo
    assert _extract_full_repo("Acme/repo") == "Acme/repo"
    assert _extract_full_repo("https://github.com/Acme/repo.git") == "Acme/repo"
    assert _extract_full_repo("git@github.com:Acme/repo.git") == "Acme/repo"


def test_repo_url_normalization_handles_dict_format():
    from v2.atlas_freshness import _extract_branch, _extract_full_repo
    raw = {"url": "https://github.com/Acme/repo.git", "branch": "develop"}
    assert _extract_full_repo(raw) == "Acme/repo"
    assert _extract_branch(raw) == "develop"


def test_empty_repo_returns_empty():
    from v2.atlas_freshness import _extract_full_repo
    assert _extract_full_repo("") == ""
    assert _extract_full_repo({}) == ""
    assert _extract_full_repo(None) == ""


# ── 6) Integration regression guard ───────────────────────────────────


def test_pipeline_v2_calls_freshness_gate():
    """spec_pipeline_v2 MUST call ensure_projects_fresh before
    _analyze_todo. Catches a future refactor that drops the gate."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert "ensure_projects_fresh" in src, (
        "spec_pipeline_v2 must invoke ensure_projects_fresh before "
        "_analyze_todo runs"
    )
    assert "atlas_freshness" in src, "atlas_freshness module import missing"


def test_gate_fires_once_per_spec_not_per_todo():
    """2026-05-24 architecture pin: the gate must be invoked from a
    SPEC-LEVEL entry point (gathering the union of all project_ids
    across all todos and firing once), NOT inside the per-todo
    function that runs in parallel via asyncio.gather.

    The earlier version lived inside `_run_one_todo_full_pipeline_v2`
    — DAG-parallel todos all hit the gate simultaneously, raced the
    cache, and sent duplicate '🔍 Refreshing…' messages to the
    customer for the same project. Founder's screen showed the
    message twice in a single spec.

    Source-level check: the call site must appear OUTSIDE
    `_run_one_todo_full_pipeline_v2` AND OUTSIDE
    `_run_one_todo_one_project_v2`. The simplest robust check is
    that the call is reachable from the spec-pipeline entry, not
    from the per-todo function.
    """
    import inspect

    from v2.orchestration import spec_pipeline_v2

    # The per-todo function MUST NOT call ensure_projects_fresh.
    per_todo_src = inspect.getsource(
        spec_pipeline_v2._run_one_todo_full_pipeline_v2,
    )
    assert "ensure_projects_fresh" not in per_todo_src, (
        "REGRESSION: ensure_projects_fresh was moved back into "
        "_run_one_todo_full_pipeline_v2 — DAG-parallel todos will "
        "race the cache and spam the customer with duplicate "
        "'Refreshing…' messages. Keep the gate at the spec-pipeline "
        "entry, NOT per-todo."
    )
