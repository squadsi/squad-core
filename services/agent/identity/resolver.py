"""
identity/resolver.py — User and project identity resolution

Uses PostgreSQL for all data. JSON files are deprecated.
"""

import json as _json
import os as _os
import time as _time

# Import database layer
import db

# ═══════════════════════════════════════════════════════════════════════
# Redis-backed TTL cache — shared across all workers
# Falls back to in-process cache if Redis is unavailable
# ═══════════════════════════════════════════════════════════════════════

_redis_client = None
_redis_available = None  # None = not checked yet
_CACHE_TTL = 30

# In-process fallback (used if Redis is down)
_local_cache = {}

# Backward compat — tests reference _cache directly
_cache = _local_cache


def _get_redis():
    """Get Redis client, lazy init."""
    global _redis_client, _redis_available
    if _redis_available is False:
        return None
    if _redis_client is not None:
        return _redis_client
    try:
        import redis
        url = _os.getenv("REDIS_URL", "redis://redis:6379/0")
        _redis_client = redis.from_url(url, decode_responses=True, socket_timeout=1, socket_connect_timeout=1)
        _redis_client.ping()
        _redis_available = True
        print("[cache] Using Redis cache (shared across workers)", flush=True)
        return _redis_client
    except Exception as e:
        _redis_available = False
        print(f"[cache] Redis unavailable, using in-process fallback: {e}", flush=True)
        return None


def _cached_get(key: str, loader, ttl: int = None):
    """Get from cache (Redis or local) or load from DB."""
    _ttl = ttl or _CACHE_TTL
    r = _get_redis()

    if r:
        try:
            cached = r.get(f"sq:{key}")
            if cached:
                data = _json.loads(cached)
                if isinstance(data, dict):
                    return dict(data)
                return data
        except Exception:
            pass

        # Cache miss — load from DB
        data = loader()
        try:
            r.setex(f"sq:{key}", _ttl, _json.dumps(data, default=str))
        except Exception:
            pass
        if isinstance(data, dict):
            return dict(data)
        return data

    # Fallback: in-process cache
    cached = _local_cache.get(key)
    if cached:
        data, ts = cached
        if _time.time() - ts < _ttl:
            if isinstance(data, dict):
                return dict(data)
            return data
    data = loader()
    _local_cache[key] = (data, _time.time())
    if isinstance(data, dict):
        return dict(data)
    return data


# The resolver's OWN Redis namespaces. "Invalidate all" must stay inside them:
# sq:* is shared with exactly-once claims, inbound dedup, rate limits and
# single-use OAuth/install nonces (cache audit 2026-10-27 — a bare KEYS sq:* +
# DEL on every WhatsApp LID discovery wiped them all).
_OWN_PREFIXES = ("user:", "user_projects:", "load_json:")


def invalidate_cache(prefix: str = ""):
    """Invalidate this resolver's cache entries across all workers (SCAN, never
    KEYS; never outside the resolver's own prefixes)."""
    r = _get_redis()

    if r:
        try:
            pats = [f"sq:{prefix}*"] if prefix else [f"sq:{p}*" for p in _OWN_PREFIXES]
            for pat in pats:
                batch = list(r.scan_iter(match=pat, count=500))
                if batch:
                    r.delete(*batch)
        except Exception:
            pass

    # Always clear local too
    if not prefix:
        _local_cache.clear()
    else:
        _stale = [k for k in _local_cache if k.startswith(prefix)]
        for k in _stale:
            _local_cache.pop(k, None)


def norm(phone: str) -> str:
    """Normalize phone: strip leading +, spaces"""
    return phone.lstrip("+").strip()


def canonical_phone(phone: str) -> str:
    """
    If the phone is @lid (linked device JID) → returns the original phone.
    Checks: identities table → users table (phone/id/wa_lid).
    """
    n = norm(phone)

    # A portal web conversation key ("web:<user_id>") is its own identity: it
    # must NOT collapse into the user's WhatsApp phone (the web session, its
    # replies and its web_events thread are keyed by it). get_user() still
    # resolves it to the user row (user_lookup handles the web: prefix).
    if n.startswith("web:"):
        return n

    # Check PostgreSQL identities table (LID → phone mapping)
    try:
        mapped = db.lookup_identity(n)
        if mapped:
            return norm(mapped)
    except Exception:
        pass

    # Check users table directly (phone, id, or wa_lid match)
    user = db.get_user_by_phone(n)
    if user and user.get("phone"):
        return norm(user["phone"])
    return n


def get_user(phone: str) -> dict | None:
    """Get user by phone number. Cached for 30s."""
    canon = canonical_phone(phone)
    return _cached_get(
        f"user:{canon}",
        lambda: db.get_user_by_phone(canon) or db.get_user_by_phone(norm(phone)),
    )


def get_user_by_id(user_id: str) -> dict | None:
    """Get user by ID."""
    return db.get_user(user_id)


def get_user_projects(phone: str) -> dict:
    """Returns dict: {project_id: role}. Cached for 30s.

    Unions membership across ALL user records sharing the resolved user's
    email within the same tenant. A single email can have duplicate user
    rows (web/email vs WhatsApp), each carrying separate membership rows;
    resolving to ONE id would silently hide the others' projects and starve
    agents (e.g. /analyze on a project linked only to the other id → 0
    tools → "couldn't complete"). Self-heals split membership at read time.
    """
    user = get_user(phone)
    if not user:
        return {}

    def _load():
        # All ids for this email+tenant (the resolved id is always included).
        ids = {user["id"]}
        try:
            email = (user.get("email") or "").strip()
            if email:
                ids.update(db.get_user_ids_by_email(
                    email, user.get("tenant_id") or "") or [])
        except Exception:
            pass  # fall back to the single resolved id
        merged: dict = {}
        for uid in ids:
            for p in db.get_user_projects(uid):
                # first id to claim a project wins its role (stable, dedup'd)
                merged.setdefault(
                    p["id"], p.get("membership_role", "feature_enabler"))
        return merged

    return _cached_get(f"user_projects:{user['id']}", _load)


def get_tenant_scoped_projects(phone: str, tenant_id: str) -> dict:
    """SAFE replacement for load_json("projects") in agent-facing code.

    Returns ONLY projects that:
      (a) the user is a member of (per get_user_projects), AND
      (b) belong to the supplied tenant_id (per projects.tenant_id)

    This is the single bottleneck — every agent-facing surface
    (classifier, spec_orchestrator, discovery, executor) MUST call
    through this helper instead of doing a raw `load_json("projects")`
    + manual filtering. Reasoning:

      - load_json("projects") returns ALL projects across all tenants.
        Forgetting to filter is silent and indistinguishable in code
        review from intentional cross-tenant work.
      - This helper makes tenant-scoping the default. Callers that
        legitimately need cross-tenant data (admin views, ops scripts)
        must pass tenant_id="" explicitly to opt out.

    Security history: pre-2026-05-11, session_orchestrator(_v2)
    .   _get_user_projects took tenant_id but silently dropped it,
    leaking foreign-tenant projects into spec generation. This helper
    enforces the contract one layer up so the v1/v2 implementations
    can't drift apart again.
    """
    if not phone:
        return {}
    # Epics: a headless epic-spec session (phone="epic:<epic_id>:<spec_id>") has no
    # user membership of its own → get_user_projects returns {} → spec-gen would be
    # closed "no projects" before it ever runs (the M3.1 no-op fable flagged). An
    # epic acts on behalf of its OWNER (epics.created_by): resolve THAT user's
    # tenant-scoped projects. No privilege escalation — the epic sees exactly what
    # its creator can, tenant-filtered. Additive + epic-gated (nothing else uses
    # an "epic:" phone).
    if phone.startswith("epic:"):
        return _epic_owner_projects(phone, tenant_id)
    user_proj_ids = get_user_projects(phone)
    all_projects = load_json("projects") or {}
    out: dict = {}
    for pid in user_proj_ids:
        proj = all_projects.get(pid)
        if not proj:
            continue
        if tenant_id:
            proj_tid = (proj.get("tenant_id") or "").strip()
            # Untenanted legacy projects stay visible — they should be
            # backfilled or deleted. Cross-tenant ones are refused.
            if proj_tid and proj_tid != tenant_id:
                continue
        out[pid] = {**proj, "id": pid}
    return out


def _epic_owner_projects(phone: str, tenant_id: str) -> dict:
    """Resolve an epic session's projects via the epic's OWNER (epics.created_by).
    Best-effort; {} on any error (→ the caller closes the session cleanly rather
    than leaking cross-tenant projects)."""
    import re
    m = re.match(r"^epic:(\d+):\d+$", phone or "")
    if not m:
        return {}
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT created_by, tenant_id FROM epics WHERE id=%s",
                        (int(m.group(1)),))
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger
        get_logger("squadcode.identity").warning(
            "epic owner-projects lookup failed: %s", type(e).__name__)
        return {}
    owner = (row or {}).get("created_by") if row else None
    if not owner:
        return {}
    return get_tenant_scoped_projects(
        owner, tenant_id or (row.get("tenant_id") or ""))


def is_admin(phone: str) -> bool:
    """Check if user is an admin."""
    user = get_user(phone)
    if not user:
        return False
    return user.get("role") in ["admin", "owner"]


def is_known_user(phone: str) -> bool:
    """Check if phone belongs to a known user."""
    return get_user(phone) is not None


def get_user_lang(phone: str) -> str:
    """Get user's preferred language."""
    user = get_user(phone)
    if user:
        # Check direct lang field first (new format)
        if user.get("lang"):
            return user["lang"]
        # Fallback to preferences dict (legacy format)
        prefs = user.get("preferences", {})
        if isinstance(prefs, dict) and prefs.get("lang"):
            return prefs["lang"]
    return "en"


def set_user_lang(phone: str, lang: str):
    """Set user's preferred language."""
    user = get_user(phone)
    if user:
        prefs = user.get("preferences", {}) or {}
        prefs["lang"] = lang
        db.update_user(user["id"], {"preferences": prefs})


def get_user_tenant_id(phone: str) -> str | None:
    """Get user's tenant_id from phone number."""
    user = get_user(phone)
    if user:
        return user.get("tenant_id")
    return None


def register_user(phone: str, name: str = "", tenant_id: str = None):
    """Register a new user."""
    normalized = norm(phone)
    # Tenant-scoped when known (P0.4): an existence hit from ANOTHER
    # tenant would silently absorb the registration into it.
    existing = db.get_user_by_phone(normalized, tenant_id=tenant_id or "")
    if existing:
        # Update name if provided
        if name and not existing.get("name"):
            db.update_user(existing["id"], {"name": name})
        return existing

    return db.create_user({
        "id": normalized,
        "phone": normalized,
        "name": name,
        "tenant_id": tenant_id,
        "role": "feature_enabler"
    })


def register_google_user(google_id: str, email: str, name: str = "", tenant_id: str = None):
    """Register/update user from Google OAuth."""
    existing = db.get_user_by_email(email, tenant_id=tenant_id or "")
    if existing:
        if not existing.get("google_id"):
            db.update_user(existing["id"], {"google_id": google_id, "name": name or existing.get("name")})
        return existing

    return db.create_user({
        "id": google_id,
        "google_id": google_id,
        "email": email,
        "name": name,
        "tenant_id": tenant_id,
        "role": "feature_enabler"
    })


# ═══════════════════════════════════════════════════════════════════════════
# Compatibility layer - load_json/save_json for code that hasn't migrated
# These should be removed once all code uses db module directly
# ═══════════════════════════════════════════════════════════════════════════

def load_json(name: str) -> dict:
    """
    DEPRECATED: Use db module directly.
    Compatibility layer that loads from PostgreSQL.
    Cached for 30s to avoid full table scans on every call.
    """
    _CACHEABLE = {"tenants", "users", "workspaces", "projects"}

    def _load_table():
        if name == "tenants":
            return {t["id"]: t for t in db.get_all_tenants()}
        elif name == "users":
            return {u["id"]: u for u in db.get_all("users")}
        elif name == "workspaces":
            return {w["id"]: w for w in db.get_all("workspaces")}
        elif name == "projects":
            return {p["id"]: p for p in db.get_all("projects")}
        return {}

    if name in _CACHEABLE:
        return _cached_get(f"load_json:{name}", _load_table)
    elif name == "memberships":
        # Return with role data: {user_id: {"projects": {project_id: role}}}
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT user_id, project_id, COALESCE(role, 'feature_enabler') as role
                FROM memberships
            """)
            rows = cur.fetchall()
            result = {}
            for r in rows:
                uid = r["user_id"]
                if uid not in result:
                    result[uid] = {"projects": {}}
                result[uid]["projects"][r["project_id"]] = r["role"]
            return result
    elif name == "sessions":
        sessions = db.get_all("sessions")
        return {s["id"]: s for s in sessions}
    elif name == "integrations":
        integrations = db.get_all("integrations")
        return {f"{i['tenant_id']}:{i['type']}": i for i in integrations}
    else:
        # Unknown table - return empty
        print(f"[resolver] WARNING: load_json called for unknown table: {name}")
        return {}


def save_json(name: str, data: dict):
    """
    DEPRECATED: Use db module directly.
    Compatibility layer that saves to PostgreSQL.
    """
    invalidate_cache(f"load_json:{name}")  # Clear cache on write
    if name == "tenants":
        for tid, t in data.items():
            existing = db.get_tenant(tid)
            if existing:
                db.update_tenant(tid, t)
            else:
                db.create_tenant({"id": tid, **t})
    elif name == "users":
        for uid, u in data.items():
            existing = db.get_user(uid)
            if existing:
                db.update_user(uid, u)
            else:
                # Store phone number in both id and phone columns for lookup flexibility
                user_data = {"id": uid, **u}
                if u.get("id_type") == "phone" and not user_data.get("phone"):
                    user_data["phone"] = uid
                db.create_user(user_data)
    elif name == "workspaces":
        for wid, w in data.items():
            existing = db.get_workspace(wid)
            if existing:
                db.update_workspace(wid, w)
            else:
                db.create_workspace({"id": wid, **w})
    elif name == "projects":
        from datetime import datetime as _dt  # noqa: PLC0415
        for pid, p in data.items():
            existing = db.get_project(pid)
            if existing:
                db.update_project(pid, p)
            elif isinstance((p or {}).get("created_at"), _dt):
                # A row read from the database (its created_at is a datetime) that is gone now was DELETED meanwhile:
                # a stale load_json("projects") copy written back must never re-create it (pytest #14853 runs 3/4:
                # DELETE then «add project» 2 s later resurrected the deleted project with its old created_at — it
                # was re-indexed, charged, and its repo cloned twice by the journey check).
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("squadcode.resolver").warning("resolver.deleted_project_not_recreated", project_id=pid)
            else:
                db.create_project({"id": pid, **p})
    elif name == "memberships":
        # data format: {user_id: {"projects": {pid: role}}} or legacy {user_id: [pids]}
        for uid, v in data.items():
            if isinstance(v, dict):
                projects = v.get("projects", {})
                # Handle both {pid: role} dict and [pids] list
                if isinstance(projects, list):
                    projects = {pid: "feature_enabler" for pid in projects}
            else:
                projects = {pid: "feature_enabler" for pid in (v if isinstance(v, list) else [])}
            for pid, role in projects.items():
                try:
                    proj = db.get_project(pid)
                    tenant_id = proj.get("tenant_id") if proj else None
                    db.add_membership(uid, pid, tenant_id, role=role or "feature_enabler")
                except Exception:
                    pass  # Ignore duplicates
    else:
        print(f"[resolver] WARNING: save_json called for unknown table: {name}")
