"""105_owner_decision_guard — only the owner closes the owner's decisions (Phase 6 / 19)

2026-10-28/29 (Acme Funnels forensics §5.6): ops replayed Alex's ✅ on
check-in #213 "as his user" and superseded his open questions #239–#243 with
raw SQL. This migration makes that impossible to do silently:

  * sq_decision_guard (BEFORE UPDATE OF status ON decision_log): a PROPOSED
    decision may change status only when squad.actor (transaction-local GUC,
    stamped by db_rls.ShadowCursor from security/decision_actor.py) is
      owner:<user>:<channel>  — the owner's own channel event → allowed;
      ops:<ticket>            — allowed only when audit_log holds an
                                owner_override.approved row for that ticket,
                                tenant and decision id, not expired;
      system                  — the running service: only a withdraw
                                (superseded / stale) of a NON-question
                                decision; never active / rejected, never an
                                owner question (source 'question:…');
      system:report           — like system, but a would-be refusal is let
                                through and recorded (decision-guard report);
      anything else / unset   — refused (a shell, psql, a script) while a
                                guard-aware service is running (heartbeat row
                                sq_guard_heartbeat < 15 min old); before the new
                                code is up / after a rollback: allowed + recorded
                                (actor 'unarmed').
    Every allowed change is recorded in audit_log (decision.status_change).
  * sq_override_guard (BEFORE INSERT ON audit_log): an owner_override.approved
    / deploy_override.approved row is accepted only from an owner actor, and
    its actor column is forced to that actor — an approval can't be typed in.
  * ix_audit_log_action_target for the ticket lookups (audit_log is tiny).

The plpgsql bodies contain no percent signs (the driver formats them).
Additive and idempotent; lock_timeout 3s + retries.

Revision ID: 105
Revises: 104
"""
import time

from alembic import op

revision = "105"
down_revision = "104"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

DECISION_GUARD_FN = """
CREATE OR REPLACE FUNCTION sq_decision_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
  actor text := coalesce(current_setting('squad.actor', true), '');
  is_q boolean := left(coalesce(OLD.source, ''), 9) = 'question:';
  ok boolean := false;
  why text := '';
  ticket text;
BEGIN
  IF OLD.status IS DISTINCT FROM 'proposed' OR NEW.status IS NOT DISTINCT FROM OLD.status THEN
    RETURN NEW;
  END IF;
  IF left(actor, 6) = 'owner:' THEN
    ok := true;
  ELSIF left(actor, 4) = 'ops:' THEN
    ticket := substr(actor, 5);
    ok := EXISTS (
      SELECT 1 FROM audit_log a
       WHERE a.action = 'owner_override.approved' AND a.target = ticket
         AND left(coalesce(a.actor, ''), 6) = 'owner:'
         AND coalesce(a.details ->> 'tenant_id', '') = OLD.tenant_id
         AND (a.details -> 'decision_ids') @> to_jsonb(OLD.id)
         AND (a.details ->> 'expires_at')::timestamptz > now());
    IF NOT ok THEN
      why := 'ops ticket ' || ticket || ' is not approved by the owner for this decision, or expired';
    END IF;
  ELSIF actor = 'system' OR actor = 'system:report' THEN
    IF is_q THEN
      why := 'an owner question is answered or closed only by the owner';
    ELSIF NEW.status IN ('active', 'rejected') THEN
      why := 'only the owner approves or rejects';
    ELSE
      ok := true;
    END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM sq_guard_heartbeat h
                     WHERE h.seen_at > now() - interval '15 minutes') THEN
    -- not armed: no guard-aware service is running (the deploy window before the
    -- new code starts, or a rollback to older code) → allowed, recorded
    ok := true;
    actor := 'unarmed';
  ELSE
    why := 'no actor: not the owner''s own channel event and no owner-approved ops ticket';
  END IF;
  IF NOT ok AND actor = 'system:report' THEN
    INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, channel, status)
    VALUES (coalesce(OLD.initiative_id, ''), actor, actor, 'decision.guard_would_block', OLD.id::text,
            jsonb_build_object('tenant_id', OLD.tenant_id, 'from', OLD.status, 'to', NEW.status,
                               'decision_type', OLD.decision_type, 'question', is_q, 'why', why,
                               'app', current_setting('application_name', true)),
            'db', 'report');
    ok := true;
  END IF;
  IF NOT ok THEN
    RAISE EXCEPTION USING ERRCODE = 'insufficient_privilege',
      MESSAGE = 'owner_decision_guard: decision #' || OLD.id || ' (' || OLD.decision_type || ') '
                || OLD.status || ' -> ' || NEW.status || ' refused: ' || why;
  END IF;
  INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, channel, status)
  VALUES (coalesce(OLD.initiative_id, ''), left(actor, 200), left(actor, 200),
          'decision.status_change', OLD.id::text,
          jsonb_build_object('tenant_id', OLD.tenant_id, 'from', OLD.status, 'to', NEW.status,
                             'decision_type', OLD.decision_type, 'question', is_q,
                             'app', current_setting('application_name', true)),
          'db', 'success');
  RETURN NEW;
END
$fn$
"""

DECISION_GUARD_TRG = (
    "DROP TRIGGER IF EXISTS sq_decision_guard ON decision_log; "
    "CREATE TRIGGER sq_decision_guard BEFORE UPDATE OF status ON decision_log "
    "FOR EACH ROW EXECUTE FUNCTION sq_decision_guard()"
)

OVERRIDE_GUARD_FN = """
CREATE OR REPLACE FUNCTION sq_override_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
  actor text := coalesce(current_setting('squad.actor', true), '');
BEGIN
  IF NEW.action IN ('owner_override.approved', 'deploy_override.approved') THEN
    IF left(actor, 6) <> 'owner:' THEN
      RAISE EXCEPTION USING ERRCODE = 'insufficient_privilege',
        MESSAGE = 'owner_decision_guard: ' || NEW.action || ' can only come from the owner''s own channel event';
    END IF;
    NEW.actor := left(actor, 200);
  END IF;
  RETURN NEW;
END
$fn$
"""

OVERRIDE_GUARD_TRG = (
    "DROP TRIGGER IF EXISTS sq_override_guard ON audit_log; "
    "CREATE TRIGGER sq_override_guard BEFORE INSERT ON audit_log "
    "FOR EACH ROW EXECUTE FUNCTION sq_override_guard()"
)

INDEX = "CREATE INDEX IF NOT EXISTS ix_audit_log_action_target ON audit_log (action, target)"

# Arming: the "no actor" refusal applies only while a guard-aware service is
# running — it refreshes this row every 5 min (security/decision_actor.heartbeat).
# The deploy window (migration before the new code starts) and a rollback to
# older code (which never stamps an actor) are therefore not broken; both are
# recorded (actor 'unarmed').
HEARTBEAT = ("CREATE TABLE IF NOT EXISTS sq_guard_heartbeat ("
             "id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1), "
             "seen_at TIMESTAMPTZ NOT NULL DEFAULT now(), process TEXT NOT NULL DEFAULT '')")


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout -> back off and retry
            last = e
            print(f"[105] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry(HEARTBEAT)
        _retry(DECISION_GUARD_FN)
        _retry(DECISION_GUARD_TRG)
        _retry(OVERRIDE_GUARD_FN)
        _retry(OVERRIDE_GUARD_TRG)
        _retry(INDEX)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DROP TRIGGER IF EXISTS sq_override_guard ON audit_log")
        _retry("DROP TRIGGER IF EXISTS sq_decision_guard ON decision_log")
        _retry("DROP FUNCTION IF EXISTS sq_override_guard()")
        _retry("DROP FUNCTION IF EXISTS sq_decision_guard()")
        _retry("DROP INDEX IF EXISTS ix_audit_log_action_target")
        _retry("DROP TABLE IF EXISTS sq_guard_heartbeat")
        _exec("RESET lock_timeout")
