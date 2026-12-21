"""cost/context.py — request-scoped billing context.

Pipeline code calls `set_context(spec_id=..., tenant_id=..., ...)` once at
the start of processing a message. The LiteLLM hook reads this context
when each completion fires and attributes the cost to the right spec.

Uses contextvars so each async task has its own copy — concurrent specs
don't cross-contaminate.

When no context is set, charges still record (under tenant_id=None) so
ad-hoc / admin LLM calls aren't lost — they just don't roll up to a spec.

Projects (2026-10-26, alembic 100): `initiative_id` / `milestone_id` /
`feature_id` / `project_stage` tie the Squad's own planning calls
(kickoff, inventory, plan, check-ins …) to the project they worked for — see
`project_scope()` and initiatives/costs.py.
"""
from __future__ import annotations

import functools
import os
import threading
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from typing import Optional


@dataclass(frozen=True)
class BillingContext:
    spec_id: Optional[str] = None
    session_id: Optional[str] = None
    todo_id: Optional[str] = None
    project_id: Optional[str] = None
    tenant_id: Optional[str] = None
    # Tag used in `costs.metadata` for grouping in admin views.
    # E.g. "spec_generation", "analysis", "planning", "execution",
    # "routing", "clarification", "remix_extraction".
    stage: Optional[str] = None
    # Projects attribution (costs.initiative_id / milestone_id / feature_id /
    # project_stage). quick_llm overrides `stage` with its task_type, so the
    # project-level category lives in its own field.
    initiative_id: Optional[str] = None
    milestone_id: Optional[int] = None
    feature_id: Optional[int] = None
    project_stage: Optional[str] = None
    # Cost attribution (2026-10-26). `platform` = a named category for truly
    # internal spend (eval, benchmarks, health probes, ops) — recorded under
    # platform_tenant_id() with metadata.platform=<category> instead of NULL, so
    # "unattributed" only ever means a bug. `source` = the entry point that
    # set the context ("durable:initiative.plan", "arq:run_indexing", "chat" …)
    # — recorded on every row (metadata.entry) so a gap names its path.
    platform: Optional[str] = None
    source: Optional[str] = None
    # Extra (key, value) pairs merged into costs.metadata (2026-11-03: planner
    # tier — planner_tier / escalation_reason). Tuple → stays hashable/frozen.
    # None (the default) → metadata byte-identical to before.
    tags: Optional[tuple] = None


_FIELDS = tuple(f.name for f in fields(BillingContext))
_EMPTY = BillingContext()
_ctx: ContextVar[BillingContext] = ContextVar("squadcode_billing_ctx", default=_EMPTY)


def get() -> BillingContext:
    """Return the current billing context (immutable)."""
    return _ctx.get()


def set_context(
    *,
    spec_id: Optional[str] = None,
    session_id: Optional[str] = None,
    todo_id: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    stage: Optional[str] = None,
    initiative_id: Optional[str] = None,
    milestone_id: Optional[int] = None,
    feature_id: Optional[int] = None,
    project_stage: Optional[str] = None,
    platform: Optional[str] = None,
    source: Optional[str] = None,
    tags: Optional[tuple] = None,
) -> object:
    """Replace the billing context. Returns a token that callers can pass
    to `reset(token)` to restore the previous context.

    Typical usage:
        token = set_context(spec_id=s, tenant_id=t, stage='analysis')
        try:
            ...
        finally:
            reset(token)
    """
    new = BillingContext(
        spec_id=spec_id,
        session_id=session_id,
        todo_id=todo_id,
        project_id=project_id,
        tenant_id=tenant_id,
        stage=stage,
        initiative_id=initiative_id,
        milestone_id=milestone_id,
        feature_id=feature_id,
        project_stage=project_stage,
        platform=platform,
        source=source,
        tags=tags,
    )
    return _ctx.set(new)


def update(
    *,
    spec_id: Optional[str] = None,
    session_id: Optional[str] = None,
    todo_id: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    stage: Optional[str] = None,
    initiative_id: Optional[str] = None,
    milestone_id: Optional[int] = None,
    feature_id: Optional[int] = None,
    project_stage: Optional[str] = None,
    platform: Optional[str] = None,
    source: Optional[str] = None,
    tags: Optional[tuple] = None,
) -> object:
    """Like `set_context` but merges with the current context — only fields
    you pass are overridden. Useful when entering a stage (e.g. analysis →
    planning) where most context carries over."""
    cur = _ctx.get()
    new = replace(
        cur,
        **{k: v for k, v in {
            "spec_id": spec_id,
            "session_id": session_id,
            "todo_id": todo_id,
            "project_id": project_id,
            "tenant_id": tenant_id,
            "stage": stage,
            "initiative_id": initiative_id,
            "milestone_id": milestone_id,
            "feature_id": feature_id,
            "project_stage": project_stage,
            "platform": platform,
            "source": source,
            "tags": tags,
        }.items() if v is not None},
    )
    return _ctx.set(new)


def reset(token: object) -> None:
    """Restore the context that was active before the matching `set_context`."""
    _ctx.reset(token)  # type: ignore[arg-type]


def snapshot() -> dict:
    """The current context as a plain dict (all fields)."""
    c = _ctx.get()
    return {k: getattr(c, k) for k in _FIELDS}


class scope:
    """Context manager: enter with a billing context, restore on exit.

        with cost.context.scope(spec_id=s, tenant_id=t, stage='analysis'):
            await run_unified_analysis(...)

    Outer pipeline code typically uses set_context+reset directly (longer-
    lived). Inner stages prefer this manager for cleanliness.
    """
    def __init__(self, **kwargs):
        self._kwargs = kwargs
        self._token: Optional[object] = None

    def __enter__(self) -> "scope":
        self._token = update(**self._kwargs)
        return self

    def __exit__(self, *exc) -> None:
        if self._token is not None:
            reset(self._token)


def project_scope(*, tenant_id: Optional[str], initiative_id: Optional[str],
                  project_stage: Optional[str] = None,
                  milestone_id: Optional[int] = None,
                  feature_id: Optional[int] = None) -> scope:
    """Attribute every LLM call made inside to a project (Projects cost view).

    Merges with the current context (a spec context keeps its spec_id — the
    project rollup counts spec rows once, through the spec). Empty ids are
    ignored, so callers may pass whatever they have without guarding."""
    def _int(v):
        s = str(v).strip() if v is not None else ""
        return int(s) if s.isdigit() else None
    return scope(tenant_id=(tenant_id or None), initiative_id=(initiative_id or None),
                 project_stage=(project_stage or None) if initiative_id else None,
                 milestone_id=_int(milestone_id) if initiative_id else None,
                 feature_id=_int(feature_id) if initiative_id else None)


def project_attributed(stage: str, resolve):
    """Decorator for an ASYNC entry point of the Projects flow: every LLM call
    it makes (directly, in to_thread workers or in tasks it spawns — they all
    copy the context) is attributed to the project.

    resolve(*args, **kwargs) -> {"tenant_id", "initiative_id"[, "milestone_id",
    "feature_id"]}; a resolver error or no initiative_id = run unattributed.
    Attribution is enrichment — it never changes what the function does."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                ids = resolve(*args, **kwargs) or {}
            except Exception as e:  # attribution must never break the flow
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("cost.context").debug("project_attribution_unresolved",
                                                 fn=getattr(fn, "__name__", "?"),
                                                 error=repr(e)[:160])
                ids = {}
            if not ids.get("initiative_id"):
                return await fn(*args, **kwargs)
            with project_scope(tenant_id=ids.get("tenant_id"),
                               initiative_id=ids.get("initiative_id"),
                               project_stage=stage,
                               milestone_id=ids.get("milestone_id"),
                               feature_id=ids.get("feature_id")):
                return await fn(*args, **kwargs)
        return wrapper
    return deco


# ── Attribution helpers (2026-10-26 cost-attribution fix) ─────────────────
#
# Every costs row must carry a tenant (or the explicit platform bucket) and,
# when the work is for a project, its initiative/spec/stage. The meter resolves
# what it can from ids (spec → tenant/initiative …, see cost/attribution.py);
# entry points set the rest here. The context must survive asyncio tasks
# (contextvars are copied by create_task / to_thread), plain threads and pool
# workers (install_thread_propagation) and durable queue jobs (ids carried in
# jobs.metadata.attr — job_queue/durable.enqueue + durable_runner).



def platform_tenant_id() -> str:
    """Tenant the platform bucket is recorded under: the install's default tenant
    (SQ_DEFAULT_TENANT_ID, a real tenants row, so the FK holds). costs.metadata.platform=<category>
    keeps it apart from that tenant's own work in Ops v2."""
    from operators import DEFAULT_TENANT  # noqa: PLC0415 — lazy: operators imports db
    return (os.getenv("SQ_DEFAULT_TENANT_ID") or DEFAULT_TENANT).strip()


_ID_FIELDS = ("spec_id", "session_id", "todo_id", "project_id", "tenant_id",
              "initiative_id", "milestone_id", "feature_id")


def is_attributed(c: Optional[BillingContext] = None) -> bool:
    """True when a cost recorded now would land on a tenant or the platform bucket."""
    c = c or _ctx.get()
    return bool(c.tenant_id or c.platform or c.spec_id or c.session_id
                or c.initiative_id or c.project_id)


def platform_scope(category: str, *, source: Optional[str] = None) -> scope:
    """Attribute every cost inside to the PLATFORM bucket (truly internal spend:
    eval, benchmarks, health probes, ops summaries). Never use it for work done
    for a customer — that hides a bug instead of fixing it. A tenant already in
    the context wins (the meter only falls back to platform when no tenant
    resolves)."""
    return scope(platform=(category or "internal"), source=source)


def _clean_id(v) -> Optional[str]:
    s = str(v).strip() if v is not None else ""
    return s or None


def ids_from_mapping(m: Optional[dict]) -> dict:
    """Pick the attribution ids out of a job payload / metadata dict. Accepts a
    nested `attr` / `_attr` snapshot too. `project_id` that is really an
    initiative id (ini_…) is routed to initiative_id (costs.project_id has an FK
    to projects). Unknown keys are ignored — never reads content."""
    out: dict = {}
    if not isinstance(m, dict):
        return out
    for nested in ("attr", "_attr", "attribution"):
        if isinstance(m.get(nested), dict):
            out.update(ids_from_mapping(m[nested]))
    for k in ("tenant_id", "spec_id", "session_id", "todo_id", "initiative_id",
              "project_stage", "platform"):
        v = _clean_id(m.get(k))
        if v and not out.get(k):
            out[k] = v
    for k in ("milestone_id", "feature_id"):
        v = _clean_id(m.get(k))
        if v and v.isdigit() and not out.get(k):
            out[k] = int(v)
    pid = _clean_id(m.get("project_id"))
    if pid:
        if pid.startswith("ini_"):
            out.setdefault("initiative_id", pid)
        else:
            out.setdefault("project_id", pid)
    pd = m.get("project_dict") or m.get("project")
    if isinstance(pd, dict) and not out.get("tenant_id") and _clean_id(pd.get("tenant_id")):
        out["tenant_id"] = _clean_id(pd.get("tenant_id"))
    return out


def entry_scope(source: str, ids: Optional[dict] = None) -> scope:
    """Entry-point scope: tag the source and merge whatever ids the entry point
    has (payload, args). Existing context fields are kept when `ids` lacks
    them, so a nested entry point never erases an outer tenant."""
    kw = {k: v for k, v in (ids or {}).items()
          if k in _FIELDS and v not in (None, "")}
    if "project_stage" in kw and not (kw.get("initiative_id") or _ctx.get().initiative_id):
        kw.pop("project_stage")
    return scope(source=source, **kw)


def attribution_snapshot() -> dict:
    """The non-empty ids of the current context — what an enqueued job carries
    in jobs.metadata.attr so its worker records costs the same way."""
    c = _ctx.get()
    out = {k: getattr(c, k) for k in _ID_FIELDS + ("project_stage", "platform")
           if getattr(c, k) not in (None, "")}
    return out


# ── Thread propagation ────────────────────────────────────────────────────
# asyncio.to_thread / create_task copy contextvars; threading.Thread,
# ThreadPoolExecutor.submit and loop.run_in_executor DO NOT — a pool worker
# starts with an empty context and every LLM call it makes lands unattributed.
# We carry ONLY the billing context across (never other contextvars), and
# only when the caller had one, so nothing else changes.

_PROPAGATION_INSTALLED = False
_install_lock = threading.Lock()


def _bind(fn, snap: BillingContext):
    @functools.wraps(fn)
    def _run(*a, **k):
        if _ctx.get() is not _EMPTY:      # the worker already has its own context
            return fn(*a, **k)
        tok = _ctx.set(snap)
        try:
            return fn(*a, **k)
        finally:
            _ctx.reset(tok)
    return _run


def install_thread_propagation() -> bool:
    """Idempotent: make threads and pool workers inherit the caller's billing
    context. Called at process boot (main + worker). Returns True if installed
    now, False if already installed."""
    global _PROPAGATION_INSTALLED
    with _install_lock:
        if _PROPAGATION_INSTALLED:
            return False
        import concurrent.futures.thread as _cft  # noqa: PLC0415

        _orig_submit = _cft.ThreadPoolExecutor.submit

        @functools.wraps(_orig_submit)
        def submit(self, fn, /, *args, **kwargs):
            snap = _ctx.get()
            if snap is not _EMPTY:
                fn = _bind(fn, snap)
            return _orig_submit(self, fn, *args, **kwargs)

        _cft.ThreadPoolExecutor.submit = submit

        _orig_start = threading.Thread.start

        _pool_worker = getattr(_cft, "_worker", None)

        @functools.wraps(_orig_start)
        def start(self):
            snap = _ctx.get()
            tgt = getattr(self, "_target", None)
            # Never bind a POOL worker thread: it outlives the submitting task
            # and would carry that tenant into every later job (per-task
            # binding happens in submit() instead).
            if snap is not _EMPTY and tgt is not None and tgt is not _pool_worker:
                self._target = _bind(tgt, snap)
            return _orig_start(self)

        threading.Thread.start = start
        _PROPAGATION_INSTALLED = True
        return True


def job_attributed(fn=None, *, source: Optional[str] = None):
    """Decorator for an ASYNC job / handler entry point (arq jobs, crons,
    webhook handlers): enter entry_scope(source, ids-from-args). Ids are read
    from the bound arguments (tenant_id, session_id, spec_id, project_id,
    initiative_id, project_dict.tenant_id, payload dicts). functools.wraps keeps
    __name__ so arq job names are unchanged. Attribution never changes what the
    function does."""
    import inspect  # noqa: PLC0415

    def deco(f):
        try:
            sig = inspect.signature(f)
        except (TypeError, ValueError) as e:
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("cost.context").debug("job_attributed_no_signature", error=str(e)[:80])
            sig = None
        src = source or f"job:{getattr(f, '__name__', '?')}"

        @functools.wraps(f)
        async def _wrapped(*args, **kwargs):
            ids: dict = {}
            try:
                bound = sig.bind_partial(*args, **kwargs).arguments if sig else dict(kwargs)
                flat = {k: v for k, v in bound.items() if not isinstance(v, dict)}
                ids = ids_from_mapping(flat)
                for v in bound.values():
                    if isinstance(v, dict):
                        for k2, v2 in ids_from_mapping(v).items():
                            ids.setdefault(k2, v2)
                pd = bound.get("project_dict")
                if isinstance(pd, dict) and pd.get("tenant_id"):
                    ids.setdefault("tenant_id", str(pd["tenant_id"]))
            except Exception as e:  # noqa: BLE001 — attribution is enrichment
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("cost.context").debug("job_attribution_unresolved",
                                                 src=src, error=type(e).__name__)
                ids = {}
            with entry_scope(src, ids):
                return await f(*args, **kwargs)
        _wrapped._cost_attributed = src  # type: ignore[attr-defined]  (CI guard reads it)
        return _wrapped
    return deco(fn) if fn is not None else deco


def platform_attributed(category: str):
    """Decorator (sync or async): run inside platform_scope(category). For truly
    internal entry points only (eval, benchmarks, health probes)."""
    import inspect  # noqa: PLC0415

    def deco(f):
        if inspect.iscoroutinefunction(f):
            @functools.wraps(f)
            async def _aw(*args, **kwargs):
                with platform_scope(category, source=f"platform:{category}"):
                    return await f(*args, **kwargs)
            _aw._cost_attributed = f"platform:{category}"  # type: ignore[attr-defined]
            return _aw

        @functools.wraps(f)
        def _w(*args, **kwargs):
            with platform_scope(category, source=f"platform:{category}"):
                return f(*args, **kwargs)
        _w._cost_attributed = f"platform:{category}"  # type: ignore[attr-defined]
        return _w
    return deco


def isolated(f):
    """Decorator (async): the function may call update()/set_context() freely
    (e.g. once it has resolved the tenant) — every change is undone on exit, so
    a long-lived caller task (Slack socket loop, replay loop) never carries one
    message's tenant into the next."""
    @functools.wraps(f)
    async def _w(*args, **kwargs):
        tok = _ctx.set(_ctx.get())
        try:
            return await f(*args, **kwargs)
        finally:
            _ctx.reset(tok)
    return _w
