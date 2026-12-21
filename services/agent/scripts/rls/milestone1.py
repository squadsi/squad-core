"""scripts/rls/milestone1.py — DB-RLS-PLAN milestone 1 (atlas + lessons) DDL.

Run as the table OWNER. Used by the CI non-owner RLS job and the snapshot-clone
lab. NOT run against prod by any deploy step — prod roles/policies need Alex's
explicit approval (plan §7).

    python scripts/rls/milestone1.py --dsn <owner-dsn> roles      # needs RLS_APP_PW, RLS_OPS_PW, RLS_CONSOLE_PW
    python scripts/rls/milestone1.py --dsn <owner-dsn> policies
    python scripts/rls/milestone1.py --dsn <owner-dsn> open       # rollback drill: GRANT squadcode_ops TO sq_app
    python scripts/rls/milestone1.py --dsn <owner-dsn> close      # REVOKE it again
    python scripts/rls/milestone1.py --dsn <owner-dsn> drop-roles # lab/CI teardown only

Every statement is idempotent and runs with lock_timeout=2s (fail fast rather
than queue behind a long reader).
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg2
from psycopg2 import sql

TABLES = ("project_atlas", "project_atlas_links", "atlas_topics", "lessons", "lesson_events")
OLD_POLICIES = {
    "project_atlas": "atlas_tenant_iso",
    "project_atlas_links": "atlas_links_tenant_iso",
    "atlas_topics": "atlas_topics_tenant_isolation",
    "lessons": "lessons_tenant_iso",
    "lesson_events": "lesson_events_tenant_iso",
}
GROUPS = ("squadcode_app", "squadcode_ops", "squadcode_ops_ro")
LOGINS = (  # (login, group, connection limit, env var with password)
    ("sq_app", "squadcode_app", 120, "RLS_APP_PW"),
    ("sq_ops", "squadcode_ops", 15, "RLS_OPS_PW"),
    ("sq_console", "squadcode_ops_ro", 5, "RLS_CONSOLE_PW"),
)
FN_SQL = """
CREATE OR REPLACE FUNCTION sq_current_tenant() RETURNS text
LANGUAGE sql STABLE PARALLEL SAFE
AS $f$ SELECT NULLIF(current_setting('squadcode.tenant_id', true), '') $f$
"""


def _role_exists(cur, name):
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
    return cur.fetchone() is not None


def apply_roles(conn) -> list[str]:
    done = []
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '2s'")
        for g in GROUPS:
            if not _role_exists(cur, g):
                cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOBYPASSRLS").format(sql.Identifier(g)))
                done.append(f"create {g}")
        for login, group, limit, env in LOGINS:
            pw = os.environ.get(env)
            if not pw:
                raise SystemExit(f"{env} not set")
            verb = "ALTER" if _role_exists(cur, login) else "CREATE"
            cur.execute(sql.SQL(
                "{} ROLE {} LOGIN PASSWORD %s NOSUPERUSER NOBYPASSRLS NOCREATEROLE "
                "NOCREATEDB CONNECTION LIMIT {}").format(
                    sql.SQL(verb), sql.Identifier(login), sql.Literal(limit)), (pw,))
            cur.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(login)))
            done.append(f"{verb.lower()} {login}")
        cur.execute("SELECT current_database(), current_user")
        dbname, owner = cur.fetchone()
        g_all = sql.SQL(", ").join(sql.Identifier(g) for g in GROUPS)
        g_rw = sql.SQL(", ").join(sql.Identifier(g) for g in GROUPS[:2])
        for stmt in (
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(dbname), g_all),
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(g_all),
            sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"),
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(g_rw),
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO squadcode_ops_ro"),
            sql.SQL("GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {}").format(g_rw),
            sql.SQL("REVOKE ALL ON alembic_version FROM squadcode_app"),
            sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}").format(sql.Identifier(owner), g_rw),
            sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                    "GRANT SELECT ON TABLES TO squadcode_ops_ro").format(sql.Identifier(owner)),
            sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                    "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {}").format(sql.Identifier(owner), g_rw),
            sql.SQL("ALTER ROLE sq_app SET idle_in_transaction_session_timeout = '60s'"),
            sql.SQL("ALTER ROLE sq_ops SET idle_in_transaction_session_timeout = '300s'"),
            sql.SQL("ALTER ROLE sq_console SET default_transaction_read_only = on"),
        ):
            cur.execute(stmt)
        done.append("grants")
    conn.commit()
    return done


def apply_policies(conn) -> list[str]:
    done = []
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '2s'")
        cur.execute(FN_SQL)
    conn.commit()
    done.append("sq_current_tenant()")
    for t in TABLES:
        with conn.cursor() as cur:
            cur.execute("SET lock_timeout = '2s'")
            cur.execute("SELECT to_regclass(%s)", (f"public.{t}",))
            if cur.fetchone()[0] is None:
                done.append(f"{t}: missing, skipped")
                conn.rollback()
                continue
            T = sql.Identifier(t)
            cur.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(T))
            for p in (OLD_POLICIES[t], f"{t}_tenant", f"{t}_ops", f"{t}_ops_ro"):
                cur.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(sql.Identifier(p), T))
            cur.execute(sql.SQL(
                "CREATE POLICY {} ON {} FOR ALL TO squadcode_app "
                "USING (tenant_id = sq_current_tenant()) "
                "WITH CHECK (tenant_id = sq_current_tenant())").format(sql.Identifier(f"{t}_tenant"), T))
            cur.execute(sql.SQL(
                "CREATE POLICY {} ON {} FOR ALL TO squadcode_ops USING (true) WITH CHECK (true)"
            ).format(sql.Identifier(f"{t}_ops"), T))
            cur.execute(sql.SQL(
                "CREATE POLICY {} ON {} FOR SELECT TO squadcode_ops_ro USING (true)"
            ).format(sql.Identifier(f"{t}_ops_ro"), T))
            if t == "atlas_topics":
                cur.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(T))
        conn.commit()
        done.append(f"{t}: policies")
    return done


def rollback_open(conn):
    with conn.cursor() as cur:
        cur.execute("GRANT squadcode_ops TO sq_app")
    conn.commit()


def rollback_close(conn):
    with conn.cursor() as cur:
        cur.execute("REVOKE squadcode_ops FROM sq_app")
    conn.commit()


def drop_roles(conn):
    with conn.cursor() as cur:
        for t in TABLES:
            cur.execute("SELECT to_regclass(%s)", (f"public.{t}",))
            if cur.fetchone()[0] is None:
                continue
            for p in (f"{t}_tenant", f"{t}_ops", f"{t}_ops_ro"):
                cur.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(
                    sql.Identifier(p), sql.Identifier(t)))
        for login, _g, _l, _e in LOGINS:
            if _role_exists(cur, login):
                cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))
        for g in GROUPS:
            if _role_exists(cur, g):
                cur.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(g)))
                cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(g)))
    conn.commit()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("RLS_OWNER_DSN"))
    ap.add_argument("action", choices=["roles", "policies", "open", "close", "drop-roles"])
    a = ap.parse_args(argv)
    if not a.dsn:
        raise SystemExit("--dsn / RLS_OWNER_DSN required (table owner)")
    conn = psycopg2.connect(a.dsn)
    try:
        if a.action == "roles":
            print("\n".join(apply_roles(conn)))
        elif a.action == "policies":
            print("\n".join(apply_policies(conn)))
        elif a.action == "open":
            rollback_open(conn)
            print("opened: sq_app IN squadcode_ops")
        elif a.action == "close":
            rollback_close(conn)
            print("closed: sq_app NOT IN squadcode_ops")
        else:
            drop_roles(conn)
            print("dropped")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
