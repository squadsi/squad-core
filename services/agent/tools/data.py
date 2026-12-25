"""Data deletion (squad-core): remove the stored data of one project, one request, or all work data.

    python -m tools.data delete --project PROJECT_ID [--yes] [--json]
    python -m tools.data delete --request REQUEST_ID [--yes] [--json]
    python -m tools.data delete --all [--yes] [--json]

Dry run by default: prints every table and path that would be removed, with row / file counts, and
changes nothing. --yes deletes: every database row in ONE transaction (nothing is removed unless all
statements succeed), then the files on disk, then one audit line (scope, time, counts - never content).

REQUEST_ID is a spec id (spec_...), its session id, or its reference code. A project's requests are
every request whose session belongs to the project or whose plan has a step on it; a request that also
touches other projects is deleted whole (the dry run says how many).

Refuses (exit 1) while a run is active in the scope: a request generating / approved / revising /
executing, a session analyzing / planning / executing, or a queued / leased job of the project.

--all removes every project and request and all work data (code index, embeddings, Atlas, costs, the
logs kept in the database, workspaces on disk). It keeps the install itself: tenants, users and
operators, admin tokens, model providers and stage models, flags, chat bindings and billing records
(KEEP_TABLES). Removing everything, configuration included, is `docker compose down -v`.

Not touched: pull requests and branches on the git host, repositories of the local git host
(SQ_LOCAL_GIT_ROOT), container logs, backups. Docs: guides/data-deletion.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# ── scope vocabulary ────────────────────────────────────────────────────────
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}$")
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

# A run is active while a request is generating / approved / revising / executing (pending_approval only
# waits for a human), a session is in a background state, or a job is queued / leased.
RUNNING_SPEC_STATES = ("approved", "executing", "generating", "revising")
RUNNING_SESSION_STATES = ("analyzing", "executing", "planning")
ACTIVE_JOB_STATES = ("leased", "pending", "queued", "running")

# --all keeps these: the install, accounts, access, configuration and billing records.
KEEP_TABLES = frozenset({
    "tenants", "workspaces", "users", "identities", "channel_identities", "sessions", "user_settings",
    "admin_service_tokens", "link_tokens", "llm_providers", "model_pricing", "stage_model_config",
    "stage_model_presets", "feature_flags", "routing_preferences", "tenant_skills", "raci_templates",
    "raci_assignments", "slack_user_map", "telegram_bots", "telegram_chats",
    "subscriptions", "stripe_events", "coupons", "coupon_redemptions", "credit_pack_purchases",
    "trial_claims", "referrals", "referral_conversions", "spend_caps", "billing_optb_backup",
    "billing_reconcile_runs", "waitlist",
    "alembic_version", "system_locks", "sq_guard_heartbeat", "self_fix_state",
})
# --all: tables that mix install configuration with project data - only the project part goes.
ALL_PARTIAL = {
    "workspace_files": "scope IN ('project', 'repo')",
    "observability_settings": "project_id IS NOT NULL AND project_id <> ''",
}
# deleted after everything that points at them, in this order (milestones.todo_id has no cascade)
CORE_ORDER = ("milestones", "todos", "specs", "v2_sessions", "memberships", "projects")
# tables keyed by repository full name (owner/repo) instead of a project id
REPO_TABLES = {"pr_triage_items": ("repo",), "project_preview_config": ("repo",),
               "project_pair_config": ("frontend_repo", "backend_repo")}
SPECIAL_TABLES = frozenset({"entity_history", "workflow_traces", "workflow_payloads", "lifecycle_edges",
                            "epic_specs", "conversation_context", "workspace_files", "raci_assignments",
                            "classification_corrections"})


@dataclass
class Ids:
    projects: list = field(default_factory=list)
    specs: list = field(default_factory=list)
    sessions: list = field(default_factory=list)
    todos: list = field(default_factory=list)
    milestones: list = field(default_factory=list)
    refs: list = field(default_factory=list)        # spec ids + reference codes (spec_ref columns)
    task_ids: list = field(default_factory=list)    # legacy workflow task ids of the sessions
    branches: list = field(default_factory=list)    # work branches of the sessions (local scratch dirs)
    repos: list = field(default_factory=list)       # owner/repo of the project that no other project uses
    tenants: list = field(default_factory=list)
    shared_specs: int = 0                           # requests that also touch other projects


@dataclass
class Rule:
    table: str
    where: str
    params: tuple = ()
    unlink: str = ""           # column set to NULL instead of deleting the row

    def count_sql(self) -> str:
        return f'SELECT count(*) AS n FROM "{self.table}" WHERE {self.where}'

    def run_sql(self) -> str:
        if self.unlink:
            return f'UPDATE "{self.table}" SET "{self.unlink}" = NULL WHERE {self.where}'
        return f'DELETE FROM "{self.table}" WHERE {self.where}'


# ── rules (pure: catalog + ids -> statements) ───────────────────────────────
def _any(col: str, values: list) -> Optional[tuple]:
    return (f'"{col}"::text = ANY(%s)', [str(v) for v in values]) if values else None


def _combine(table: str, conds: list, unlink: str = "") -> Optional[Rule]:
    conds = [c for c in conds if c]
    if not conds:
        return None
    return Rule(table, "(" + " OR ".join(c[0] for c in conds) + ")", tuple(c[1] for c in conds), unlink)


def plan_rules(catalog: dict, scope: str, ids: Ids) -> list:
    """Statements for scope 'project' | 'request' | 'all'. catalog: {table: {column: type}} of the
    public schema; every name is checked against a strict identifier pattern before it reaches SQL."""
    tables = {t: c for t, c in catalog.items() if _IDENT_RE.match(t) and all(_IDENT_RE.match(k) for k in c)}
    if scope == "all":
        body = [Rule(t, ALL_PARTIAL.get(t, "TRUE")) for t in sorted(tables)
                if t not in KEEP_TABLES and t not in CORE_ORDER]
        return body + [Rule(t, "TRUE") for t in CORE_ORDER if t in tables]
    proj = list(ids.projects) if scope == "project" else []
    every = ids.specs + ids.sessions + ids.todos + ids.milestones + proj
    out = []

    def has(t, c):
        return t in tables and c in tables[t]

    special = {
        "entity_history": [_any("entity_id", every)] if has("entity_history", "entity_id") else [],
        "workflow_traces": [_any("task_id", ids.task_ids)] if has("workflow_traces", "task_id") else [],
        "workflow_payloads": [_any("task_id", ids.task_ids)] if has("workflow_payloads", "task_id") else [],
        "workspace_files": [("(scope IN ('project', 'repo') AND scope_id = ANY(%s))", proj)]
        if proj and has("workspace_files", "scope_id") else [],
        "raci_assignments": [("(level = 'project' AND scope_id = ANY(%s))", proj)]
        if proj and has("raci_assignments", "scope_id") else [],
        "classification_corrections": [_any("corrected_project_id", proj)]
        if has("classification_corrections", "corrected_project_id") else [],
    }
    for t, conds in special.items():
        r = _combine(t, conds)
        if r:
            out.append(r)
    if proj and has("lifecycle_edges", "source_node_id") and has("lifecycle_nodes", "project_id"):
        sub = "SELECT id::text FROM lifecycle_nodes WHERE project_id = ANY(%s)"
        out.append(Rule("lifecycle_edges", f"(source_node_id::text IN ({sub}) OR target_node_id::text IN ({sub}))",
                        (proj, proj)))
    for t, col, vals in (("epic_specs", "spec_id", ids.specs), ("conversation_context", "current_project_id", proj)):
        if has(t, col) and vals:
            out.append(_combine(t, [_any(col, vals)], unlink=col))
    for t in sorted(tables):
        if t in SPECIAL_TABLES or t in CORE_ORDER:
            continue
        cols = tables[t]
        conds = []
        if "project_id" in cols:
            conds.append(_any("project_id", proj))
        for col, vals in (("spec_id", ids.specs), ("session_id", ids.sessions), ("todo_id", ids.todos),
                          ("milestone_id", ids.milestones), ("request_id", ids.specs + ids.sessions),
                          ("spec_ref", ids.refs)):
            if col in cols:
                conds.append(_any(col, vals))
        if scope == "project" and t in REPO_TABLES and "project_id" not in cols:
            conds += [_any(c, ids.repos) for c in REPO_TABLES[t] if c in cols]
        r = _combine(t, conds)
        if r:
            out.append(r)
    core = {
        "milestones": [("id", ids.milestones), ("project_id", proj), ("session_id", ids.sessions),
                       ("todo_id", ids.todos)],
        "todos": [("spec_id", ids.specs)],
        "specs": [("id", ids.specs)],
        "v2_sessions": [("id", ids.sessions)],
        "memberships": [("project_id", proj)],
        "projects": [("id", proj)],
    }
    for t in CORE_ORDER:
        if t in tables:
            r = _combine(t, [_any(c, v) for c, v in core[t] if c in tables[t]])
            if r:
                out.append(r)
    return out


# ── database side ───────────────────────────────────────────────────────────
def load_catalog(q: Callable) -> dict:
    cat: dict = {}
    for r in q("SELECT c.table_name, c.column_name, c.data_type FROM information_schema.columns c "
               "JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
               "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'"):
        cat.setdefault(r["table_name"], {})[r["column_name"]] = r["data_type"]
    return cat


def _col(q: Callable, sql: str, params=()) -> list:
    out = []
    for r in q(sql, params):
        v = next(iter(r.values()))
        if v not in (None, "") and str(v) not in out:
            out.append(str(v))
    return out


def repo_names(repos) -> list:
    """owner/repo of a projects.repos value ({alias: "owner/repo" | {full_name|repo|url: ...}})."""
    if isinstance(repos, str):
        try:
            repos = json.loads(repos)
        except ValueError:
            repos = {}
    vals = list(repos.values()) if isinstance(repos, dict) else list(repos or [])
    out = []
    for v in vals:
        if isinstance(v, dict):
            v = v.get("full_name") or v.get("repo") or v.get("url") or ""
        s = re.sub(r"^(https?://|git@)[^/:]+[/:]", "", str(v or "").strip()).removesuffix(".git").strip("/")
        if s.count("/") == 1 and s not in out:
            out.append(s)
    return out


def resolve(q: Callable, catalog: dict, scope: str, ident: str = "") -> Ids:
    """Every id in scope: the project's sessions and requests, their plan steps, milestones, branches."""
    ids = Ids()

    def has(t, c=None):
        return t in catalog and (c is None or c in catalog[t])

    if scope == "all":
        return ids
    if scope == "project":
        ids.projects = [ident]
        if has("projects"):
            for r in q("SELECT tenant_id, repos FROM projects WHERE id = %s", (ident,)):
                ids.tenants = [r["tenant_id"]] if r.get("tenant_id") else []
                others: set = set()
                for o in q("SELECT repos FROM projects WHERE id <> %s", (ident,)):
                    others.update(repo_names(o.get("repos")))
                ids.repos = [x for x in repo_names(r.get("repos")) if x not in others]
        if has("v2_sessions", "project_id"):
            ids.sessions = _col(q, "SELECT id FROM v2_sessions WHERE project_id = %s", (ident,))
        if has("specs"):
            ids.specs = _col(q, "SELECT id FROM specs WHERE session_id = ANY(%s)", (ids.sessions,))
        if has("todos", "project_ids"):
            for s in _col(q, "SELECT DISTINCT spec_id FROM todos WHERE project_ids ? %s", (ident,)):
                if s not in ids.specs:
                    ids.specs.append(s)
            ids.shared_specs = len(_col(q, "SELECT DISTINCT t.spec_id FROM todos t, "
                                           "jsonb_array_elements_text(t.project_ids) e(p) "
                                           "WHERE t.spec_id = ANY(%s) AND e.p <> %s", (ids.specs, ident)))
    elif has("specs"):  # request
        ref = has("specs", "ref_code")
        for r in q("SELECT id, session_id FROM specs WHERE id = %s OR session_id = %s" + (" OR ref_code = %s" if ref else ""),
                   (ident, ident, ident) if ref else (ident, ident)):
            ids.specs.append(r["id"])
    if scope == "request" and has("v2_sessions"):
        ids.sessions += [s for s in _col(q, "SELECT id FROM v2_sessions WHERE id = %s", (ident,))
                         if s not in ids.sessions]
    if has("specs") and ids.specs:
        for s in _col(q, "SELECT session_id FROM specs WHERE id = ANY(%s)", (ids.specs,)):
            if s not in ids.sessions:
                ids.sessions.append(s)
        ids.refs = list(ids.specs)
        if has("specs", "ref_code"):
            ids.refs += _col(q, "SELECT ref_code FROM specs WHERE id = ANY(%s)", (ids.specs,))
        if not ids.tenants:
            ids.tenants = _col(q, "SELECT tenant_id FROM specs WHERE id = ANY(%s)", (ids.specs,))
    if has("todos") and ids.specs:
        ids.todos = _col(q, "SELECT id FROM todos WHERE spec_id = ANY(%s)", (ids.specs,))
    if has("milestones", "session_id"):
        conds, params = ["session_id = ANY(%s)"], [ids.sessions]
        if has("milestones", "todo_id"):
            conds.append("todo_id = ANY(%s)")
            params.append(ids.todos)
        if scope == "project" and has("milestones", "project_id"):
            conds.append("project_id = %s")
            params.append(ident)
        ids.milestones = _col(q, f"SELECT id FROM milestones WHERE {' OR '.join(conds)}", tuple(params))
    if has("v2_sessions") and ids.sessions:
        if has("v2_sessions", "task_id"):
            ids.task_ids = _col(q, "SELECT task_id FROM v2_sessions WHERE id = ANY(%s)", (ids.sessions,))
        if has("v2_sessions", "branch_name"):
            ids.branches = _col(q, "SELECT branch_name FROM v2_sessions WHERE id = ANY(%s)", (ids.sessions,))
    return ids


def active_runs(q: Callable, catalog: dict, scope: str, ids: Ids) -> list:
    """One line per active run in scope (empty = safe to delete)."""
    out = []
    every = scope == "all"
    checks = (("specs", "id", "state", RUNNING_SPEC_STATES, ids.specs, "request"),
              ("v2_sessions", "id", "state", RUNNING_SESSION_STATES, ids.sessions, "session"),
              ("jobs", "project_id", "status", ACTIVE_JOB_STATES, ids.projects, "job"))
    for table, key, col, states, scoped, label in checks:
        if table not in catalog or key not in catalog[table] or col not in catalog[table]:
            continue
        if not every and not scoped:
            continue
        sql = f"SELECT id, {col} AS st FROM {table} WHERE {col} = ANY(%s)"
        params: tuple = (list(states),)
        if not every:
            sql += f" AND {key}::text = ANY(%s)"
            params += ([str(x) for x in scoped],)
        for r in q(sql + " LIMIT 50", params):
            out.append(f"{label} {r['id']} is {r['st']}")
    return out


# ── disk side ───────────────────────────────────────────────────────────────
def roots() -> dict:
    """Storage locations; the defaults mirror the modules that write them (pinned by the unit tests)."""
    wr = os.getenv("WORKSPACES_ROOT", "/workspaces").strip() or "/workspaces"
    base = os.getenv("SQUADCODE_BASE", str(Path.home() / ".squadcode"))
    legacy = Path(os.getenv("DATA_PATH", str(Path(__file__).resolve().parent.parent / "data"))).parent / "projects"
    return {
        "workspaces": wr,
        "clones": os.getenv("WORKSPACES_PATH", "./data/workspaces"),            # workspace/local_repo.py
        "project_files": os.path.join(base, "tenants"),                          # workspace/project_init.py
        "legacy_projects": str(legacy),
        "graphs": os.getenv("SQ_GRAPH_STORE_DIR", "") or "/workspaces/.sq-graphs",        # v2/graph_store.py
        "design_md": os.getenv("SQ_DESIGN_MD_STATE_DIR", "") or "/workspaces/.sq-design-md",  # indexer/design_md.py
        "route_truth": os.getenv("SQ_ROUTE_TRUTH_CACHE", "/workspaces/.sq-route-truth"),  # v2/contracts/route_truth.py
        "runtime_diag": os.getenv("SQ_RUNTIME_DIAG_ROOT", "/workspaces/runtime_diag"),    # v2/runtime_diag/engine.py
        "goal_runs": os.getenv("SQ_GOAL_RUN_ROOT", "/workspaces/goal_runs"),              # initiatives/goal_run.py
        "spec_pool": os.path.join(wr, "spec_pool"),                                       # v2/workspace_pool.py
        "exec": os.path.join(wr, "exec"),                                                 # claude_runner.py
        "single_agent": os.path.join(wr, "single_agent"),                                 # v2/single_agent/workspace.py
        "redgreen": os.path.join(wr, "_redgreen"),                                        # v2/orchestration/spec_pipeline_v2.py
    }


_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _protected() -> list:
    g = os.getenv("SQ_LOCAL_GIT_ROOT", "").strip()
    return [os.path.realpath(g)] if g else []


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _under(root: str, *parts: str) -> Optional[str]:
    """root/parts if it exists, stays strictly inside root (no '..', symlinked parents resolved) and neither
    is nor holds a protected path (the local git host's repositories). A symlink itself is never followed."""
    if not root or not parts or any(not p or os.path.isabs(p) or ".." in Path(p).parts for p in parts):
        return None
    r = os.path.realpath(root)
    joined = os.path.join(r, *parts)
    p = os.path.join(os.path.realpath(os.path.dirname(joined)), os.path.basename(joined))
    if p == r or not _inside(p, r) or not os.path.lexists(p):
        return None
    real = os.path.realpath(p)
    for g in _protected():
        if _inside(p, g) or _inside(g, p) or _inside(real, g):
            return None
    return p


def _children(root: str) -> list:
    try:
        return sorted(os.listdir(root)) if root and os.path.isdir(root) else []
    except OSError:
        return []


def _outermost(paths: list) -> list:
    """A path inside another target is removed with it."""
    return [p for p in paths if not any(p != o and _inside(p, o) for o in paths)]


def disk_targets(scope: str, ids: Ids, r: Optional[dict] = None) -> list:
    r = r or roots()
    found: list = []

    def add(p):
        if p and p not in found:
            found.append(p)

    if scope == "all":
        for key in ("clones", "legacy_projects", "graphs", "design_md", "route_truth", "runtime_diag",
                    "goal_runs", "workspaces"):
            for c in _children(r[key]):
                add(_under(r[key], c))
        for t in _children(r["project_files"]):
            for p in _children(os.path.join(r["project_files"], t, "projects")):
                add(_under(r["project_files"], t, "projects", p))
        return _outermost(found)
    for pid in ids.projects:
        if not _ID_RE.match(pid):
            continue
        for t in _children(r["project_files"]):
            add(_under(r["project_files"], t, "projects", pid))
        add(_under(r["legacy_projects"], pid))
        add(_under(r["clones"], pid))
        add(_under(r["exec"], pid))
        add(_under(r["graphs"], _SAFE.sub("_", pid)))
        add(_under(r["design_md"], _SAFE.sub("_", pid)))
        for s in _children(r["spec_pool"]):
            add(_under(r["spec_pool"], s, pid))
    for sid in ids.specs:
        if _ID_RE.match(sid):
            add(_under(r["spec_pool"], sid))
            add(_under(r["single_agent"], "report", sid))
            add(_under(r["single_agent"], "shadow", sid))
    for b in ids.branches:
        if re.match(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,250}$", b):
            add(_under(r["redgreen"], *b.split("/")))
    for sess in ids.sessions:
        pre = re.escape(str(sess)[:12])
        for c in _children(r["runtime_diag"]):
            if re.match(rf"^{pre}-\d+$", c):
                add(_under(r["runtime_diag"], c))
    for repo in ids.repos:
        pre = re.escape(_SAFE.sub("_", repo + "@"))
        for c in _children(r["route_truth"]):
            if re.match(rf"^{pre}[0-9a-f]{{7,64}}_", c):
                add(_under(r["route_truth"], c))
    return _outermost(found)


def disk_size(path: str) -> tuple:
    if os.path.islink(path) or os.path.isfile(path):
        try:
            return 1, os.lstat(path).st_size
        except OSError:
            return 1, 0
    files = size = 0
    for d, _dirs, fs in os.walk(path):
        for f in fs:
            files += 1
            try:
                size += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return files, size


def remove_path(path: str) -> Optional[str]:
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        else:
            shutil.rmtree(path)
        return None
    except OSError as e:
        return f"{path}: {type(e).__name__}"


# ── orchestration ───────────────────────────────────────────────────────────
def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def audit_details(scope: str, ident: str, rows: dict, files: int, size: int, paths: int) -> dict:
    """The audit record: which scope, when, how much. Ids and counts only - no content, names or paths."""
    return {"scope": scope, "id": ident, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "rows": sum(rows.values()), "tables": len([n for n in rows.values() if n]),
            "rows_by_table": {t: n for t, n in rows.items() if n},
            "paths": paths, "files": files, "bytes": size}


def _report(out, scope, ident, ids, counts, targets, sizes, errors, details, yes) -> None:
    label = f"{scope} {ident}".strip()
    print(("DELETED" if yes else "DRY RUN - nothing deleted; add --yes to delete") + f": {label}", file=out)
    if scope != "all":
        print(f"requests: {len(ids.specs)}   sessions: {len(ids.sessions)}   plan steps: {len(ids.todos)}   "
              f"milestones: {len(ids.milestones)}", file=out)
    if ids.shared_specs:
        print(f"note: {ids.shared_specs} of these requests also touch other projects; they are deleted whole",
              file=out)
    print("database rows:", file=out)
    width = max([len(k) for k, n in counts.items() if n] + [10])
    for k, n in sorted(counts.items()):
        if n:
            print(f"  {k:<{width}}  {n:>9,}", file=out)
    print(f"  {'total':<{width}}  {sum(counts.values()):>9,}  in {len([n for n in counts.values() if n])} table(s)",
          file=out)
    print("files on disk:" if targets else "files on disk: none found", file=out)
    for p in targets:
        f, s = sizes[p]
        print(f"  {p}  ({f:,} files, {_human(s)})", file=out)
    for e in errors:
        print(f"  could not remove {e}", file=out)
    print("not touched: pull requests and branches on the git host, container logs, backups "
          "(see the data deletion guide)", file=out)
    if yes:
        print("audit: " + json.dumps({k: v for k, v in details.items() if k != "rows_by_table"}), file=out)


def run(scope: str, ident: str = "", *, yes: bool = False, as_json: bool = False, out=None) -> int:
    out = out or sys.stdout
    import db  # noqa: PLC0415

    with db.get_ops_cursor("tools.data delete: operator data deletion") as cur:
        def q(sql, params=()):
            cur.execute(sql, params)
            return [dict(x) for x in cur.fetchall()] if cur.description else []

        catalog = load_catalog(q)
        ids = resolve(q, catalog, scope, ident)
        busy = active_runs(q, catalog, scope, ids)
        if busy:
            print(f"refusing: a run is active in this scope ({len(busy)}):", file=sys.stderr)
            for b in busy[:20]:
                print("  " + b, file=sys.stderr)
            print("cancel it or wait until it finishes, then run the command again.", file=sys.stderr)
            return 1
        rules = plan_rules(catalog, scope, ids)
        counts: dict = {}
        for rule in rules:
            key = rule.table + (f".{rule.unlink} (set to NULL)" if rule.unlink else "")
            counts[key] = counts.get(key, 0) + int(q(rule.count_sql(), rule.params)[0]["n"])
        targets = disk_targets(scope, ids)
        sizes = {p: disk_size(p) for p in targets}
        if scope != "all" and not any(counts.values()) and not targets:
            print(f"no stored data found for {scope} {ident}", file=sys.stderr)
            return 2
        if yes:
            for rule in rules:
                cur.execute(rule.run_sql(), rule.params)
            for rule in rules:   # same transaction: everything in scope is gone, or nothing is
                left = int(q(rule.count_sql(), rule.params)[0]["n"])
                if left:
                    raise RuntimeError(f"{rule.table}: {left} row(s) still match after the delete; rolled back")
    errors = [e for e in (remove_path(p) for p in targets) if e] if yes else []
    details = audit_details(scope, ident, counts, sum(f for f, _ in sizes.values()),
                            sum(s for _, s in sizes.values()), len(targets))
    if yes:
        details["status"] = "partial" if errors else "ok"
        try:
            db._cache_invalidate("projects:")
        except Exception as e:  # noqa: BLE001 - a cold cache is harmless
            print(f"cache invalidation skipped: {type(e).__name__}", file=sys.stderr)
        db.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, channel, status) "
                   "VALUES ('', 'operator', 'tools.data', 'data.delete', %s, %s, 'cli', %s)",
                   (f"{scope}:{ident}" if ident else scope, json.dumps(details), details["status"]))
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.data_deletion").info(
            "data.deleted", **{k: v for k, v in details.items() if k != "rows_by_table"})
    if as_json:
        print(json.dumps({"dry_run": not yes, "scope": scope, "id": ident, "rows": counts,
                          "paths": {p: {"files": f, "bytes": s} for p, (f, s) in sizes.items()},
                          "requests": len(ids.specs), "sessions": len(ids.sessions),
                          "shared_requests": ids.shared_specs, "errors": errors,
                          "audit": details if yes else None}, indent=2), file=out)
    else:
        _report(out, scope, ident, ids, counts, targets, sizes, errors, details, yes)
    return 3 if errors else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tools.data")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("delete", help="delete stored data (a dry run unless --yes)")
    g = d.add_mutually_exclusive_group(required=True)
    g.add_argument("--project", metavar="PROJECT_ID", help="one project and all its requests")
    g.add_argument("--request", metavar="REQUEST_ID", help="one request: spec id, session id or reference code")
    g.add_argument("--all", action="store_true", help="every project and request (keeps the install itself)")
    d.add_argument("--yes", action="store_true", help="really delete (default: dry run)")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    args = p.parse_args(argv)
    ident = args.project or args.request or ""
    if ident and not _ID_RE.match(ident):
        p.error(f"not a valid id: {ident!r}")
    scope = "all" if args.all else ("project" if args.project else "request")
    return run(scope, ident, yes=args.yes, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
