"""v2/jev_decisions.py — decision-type registry, per-type/per-tenant mode +
threshold resolution, and the DURABLE, NON-BLOCKING Jev call log (R7.4-R7.6).

Used by v2.jev.decide(). Kept separate from the Jev client so the client stays
dependency-light and the existing seams (shadow_* / decide_*) are untouched.

Modes (per decision type, per tenant):
    off      — decide() does not call Jev; returns ask_human (still logged).
    shadow   — Jev is called and LOGGED; the caller must NOT act on it
               (Decision.act is always False).
    enforce  — a confident verdict (>= the type's threshold) may be acted on
               (Decision.act True) — EXCEPT irreversible types, which never
               act on Jev alone (R7.3: Jev suggests, a human A decides).
Resolution: flags store "jev_mode:<type>" (user > tenant > global)
            → flags store "jev_mode" → → "shadow".
Threshold:  flags store "jev_threshold:<type>" → registry default
            → v2.jev.conf_min() (JEV_CONF_MIN, default 0.85); clamped [0.5, 0.99].

Durable log (jev_calls, alembic 089): every decide() call enqueues ONE row on
a bounded in-process queue drained by a daemon writer thread in small
batches. The caller never waits on the DB; a full queue drops the row (counted
+ logged) instead of blocking; DB errors are logged and swallowed.
"""
from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

MODES = ("off", "shadow", "enforce")

# ── decision-type registry (R7.1 seams; R7.3 irreversible types) ──────────
# threshold None → global JEV_CONF_MIN. kind = default Jev question type.
DECISION_TYPES: dict[str, dict[str, Any]] = {
    # Phase 2a inventory: is this atlas item part of the capability? The
    # inventory passes its own INCLUSION threshold (projects-inv-threshold,
    # default 0.5 — pilot: 90 % precision @0.5) per call; the registry default
    # (JEV_CONF_MIN) stays the bar for ever *acting* on it in enforce mode.
    "inventory_relevance": {"threshold": None, "irreversible": False, "kind": "noul"},
    # Phase 2b: second opinion for the 0.5-0.85 band — the item's MAIN purpose
    # (choice); a confident reporting/affiliate/builder/notification/auth pick
    # hides the item from the summary (initiatives/inventory.combine).
    "inventory_role": {"threshold": 0.7, "irreversible": False, "kind": "choice"},
    # Phase 2b review: which structured correction does the owner's reply mean?
    # Only ever a PROPOSAL — the A confirms every correction explicitly.
    "inventory_correction": {"threshold": 0.7, "irreversible": False, "kind": "choice"},
    # Phase 3: which feature/milestone does a new spec belong to?
    "spec_assignment": {"threshold": None, "irreversible": False, "kind": "choice"},
    # conflict between two code items / implementations
    "conflict": {"threshold": None, "irreversible": False, "kind": "noul"},
    "milestone_done": {"threshold": None, "irreversible": False, "kind": "noul"},
    "decision_vs_noise": {"threshold": None, "irreversible": False, "kind": "noul"},
    "decision_contradiction": {"threshold": None, "irreversible": False, "kind": "noul"},
    # Phase 1 kickoff: is there enough information to write the charter / plan?
    "planning_ready": {"threshold": None, "irreversible": False, "kind": "noul"},
    "reply_is_approval": {"threshold": 0.9, "irreversible": False, "kind": "noul"},
    "who_to_ask": {"threshold": None, "irreversible": False, "kind": "choice"},
    # CHAT-UX P3: which intent does a plain chat message carry (project_new /
    # project_status / … / task)? Shadow by default; the router asks the user
    # whenever unsure, and a wrong route costs one tap ("🛠 It's a task").
    "chat_intent": {"threshold": 0.85, "irreversible": False, "kind": "choice"},
    # 2026-10-26 (owner bug): what is a reply to an open kickoff question / decision
    # card — answer | question | change | unrelated? initiatives/clarify.py keeps a
    # deterministic floor (question marks / why / ليش → question, never an answer);
    # Jev may only turn a non-question into question/unrelated (reversible: Squad
    # explains and asks again).
    "reply_intent": {"threshold": 0.85, "irreversible": False, "kind": "choice"},
    # 2026-10-26 (owner): an architecture recommendation / assumption of a project
    # plan — surface it to the decision-maker (yes) or drop it (no: obvious / already
    # decided / no value). Reversible: a dropped item never blocks anything and the
    # A can still raise it; initiatives/architecture.py keeps a new build's
    # language/framework + database as a floor (never dropped).
    "architecture_surface": {"threshold": 0.8, "irreversible": False, "kind": "noul"},
    # Irreversible: Jev only SUGGESTS; act is never True (R7.3).
    "code_dead": {"threshold": None, "irreversible": True, "kind": "noul"},
    "scope_cut": {"threshold": None, "irreversible": True, "kind": "noul"},
    "handoff": {"threshold": None, "irreversible": True, "kind": "choice"},
    "merge_policy": {"threshold": None, "irreversible": True, "kind": "choice"},
}


def type_config(decision_type: str) -> dict[str, Any]:
    """Registry entry; unknown types are treated as IRREVERSIBLE (fail safe)."""
    cfg = DECISION_TYPES.get(decision_type)
    if cfg is None:
        return {"threshold": None, "irreversible": True, "kind": "noul", "unknown": True}
    return cfg


def _flag(key: str, tenant_id: str) -> str:
    try:
        from flags import service as _flags  # noqa: PLC0415
        return str(_flags.get(key, tenant_id=tenant_id or None, default="") or "")
    except Exception as e:  # flag store down → fall through, never raise
        log.debug("jev_decide_flag_read_failed", key=key, error=repr(e))
        return ""


def resolve_mode(decision_type: str, tenant_id: str = "") -> str:
    for raw in (_flag(f"jev_mode:{decision_type}", tenant_id),
                _flag("jev_mode", tenant_id)):
        v = (raw or "").strip().lower()
        if v in MODES:
            return v
    return "shadow"


def resolve_threshold(decision_type: str, tenant_id: str = "",
                      override: Optional[float] = None) -> float:
    raw: Any = override
    if raw is None:
        raw = _flag(f"jev_threshold:{decision_type}", tenant_id) or None
    if raw is None:
        raw = type_config(decision_type).get("threshold")
    if raw is None:
        from v2 import jev as _jev  # noqa: PLC0415
        return _jev.conf_min()
    try:
        return max(0.5, min(0.99, float(raw)))
    except (TypeError, ValueError) as e:
        log.debug("jev_decide_threshold_parse_failed", raw=str(raw)[:40], error=repr(e))
        from v2 import jev as _jev  # noqa: PLC0415
        return _jev.conf_min()


def state_digest(state: Any) -> str:
    """sha256 of the (canonical) state — the 'inputs digest' of R7.6. The raw
    state is never persisted (it can hold customer code)."""
    try:
        s = state if isinstance(state, str) else json.dumps(state, sort_keys=True, default=str)
    except Exception as e:  # unserialisable → repr
        log.debug("jev_decide_digest_fallback", error=repr(e))
        s = repr(state)
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()


def normalize_evidence(evidence: Any) -> list:
    """Evidence → a non-empty list of JSON-safe items, or [] when missing.
    Strings/dicts are kept; empty strings/dicts/None are dropped."""
    if evidence is None:
        return []
    items = evidence if isinstance(evidence, (list, tuple)) else [evidence]
    out: list = []
    for it in items:
        if it is None or it == "" or it == {} or it == []:
            continue
        if isinstance(it, (str, int, float, bool)):
            out.append(str(it)[:2000])
        elif isinstance(it, dict):
            out.append({str(k): (v if isinstance(v, (int, float, bool)) or v is None
                                 else str(v)[:2000]) for k, v in list(it.items())[:30]})
        else:
            out.append(str(it)[:2000])
    return out[:50]


# ── durable, non-blocking log writer ──────────────────────────────────────

_COLS = ("tenant_id", "decision_type", "seam", "mode", "question_kind",
         "state_digest", "verdict", "value", "confidence", "threshold",
         "outcome", "evidence_json", "tokens_in", "tokens_out", "latency_ms",
         "model", "error", "initiative_id", "spec_id", "decision_id")
_INSERT_SQL = (
    f"INSERT INTO jev_calls ({', '.join(_COLS)}) VALUES "
    f"({', '.join(['%s'] * len(_COLS))})"
)

_QUEUE_MAX = 2000
_BATCH = 50
_q: "queue.Queue[dict]" = queue.Queue(maxsize=_QUEUE_MAX)
_lock = threading.Lock()
_writer: Optional[threading.Thread] = None
stats = {"enqueued": 0, "written": 0, "dropped": 0, "failed": 0}


def _row_values(row: dict) -> tuple:
    from security.secret_redactor import redact_obj, redact_text  # noqa: PLC0415
    vals = []
    for c in _COLS:
        v = row.get(c)
        if c == "evidence_json":
            # Secret redaction (2026-10-26): evidence quotes code/config.
            v = json.dumps(redact_obj(v if v is not None else []), default=str)
        elif c in ("value", "error", "outcome") and isinstance(v, str):
            v = redact_text(v)
        vals.append(v)
    return tuple(vals)


def _write_batch(rows: list[dict]) -> None:
    """Insert rows; one failing batch is logged + dropped (never re-raised)."""
    if not rows:
        return
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.executemany(_INSERT_SQL, [_row_values(r) for r in rows])
        stats["written"] += len(rows)
    except Exception as e:  # DB down / table missing → count + log, never raise
        stats["failed"] += len(rows)
        log.warning("jev_calls_write_failed", rows=len(rows), error=repr(e)[:300])


def _drain_once(block_s: float = 1.0) -> int:
    rows: list[dict] = []
    try:
        rows.append(_q.get(timeout=block_s))
        while len(rows) < _BATCH and not _q.empty():
            rows.append(_q.get_nowait())
    except queue.Empty:  # idle tick (or raced to empty) — normal
        log.debug("jev_calls_queue_idle", batch=len(rows))
    if not rows:
        return 0
    _write_batch(rows)
    for _ in rows:
        _q.task_done()
    return len(rows)


def _run_writer() -> None:
    while True:
        try:
            _drain_once(1.0)
        except Exception as e:  # the writer must never die
            log.warning("jev_calls_writer_error", error=repr(e)[:300])
            time.sleep(1.0)


def _ensure_writer() -> None:
    global _writer
    if _writer is not None and _writer.is_alive():
        return
    with _lock:
        if _writer is not None and _writer.is_alive():
            return
        _writer = threading.Thread(target=_run_writer, name="jev-calls-writer", daemon=True)
        _writer.start()


def enqueue(row: dict) -> bool:
    """Queue one jev_calls row. Never blocks, never raises. False = not queued
    (logging disabled or the queue is full — counted + logged)."""
    try:
        _q.put_nowait(dict(row))
        stats["enqueued"] += 1
        _ensure_writer()
        return True
    except queue.Full:
        stats["dropped"] += 1
        log.warning("jev_calls_queue_full_dropped", dropped=stats["dropped"])
        return False
    except Exception as e:  # never break the caller's decision
        stats["dropped"] += 1
        log.warning("jev_calls_enqueue_failed", error=repr(e)[:300])
        return False


def flush(timeout_s: float = 5.0) -> None:
    """Drain the queue synchronously (tests / graceful shutdown)."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while _q.unfinished_tasks and time.monotonic() < deadline:
        if not _q.empty():
            _drain_once(0.05)
        else:  # the writer thread holds the last batch — let it finish
            time.sleep(0.01)
