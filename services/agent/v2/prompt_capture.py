"""v2/prompt_capture.py — persist the FULL prompts + responses of the intent-critical LLM calls
.

Why (out/squad-rootcause-code-2026-11-04.md section 0): llm_decisions kept prompt_preview =
message[:400] and response_raw '[submit_spec tool call]' for spec_gen, planner agentic_run rows
had EMPTY prompt/response, and the discovery brief prompt was not stored at all — so every
"what did the model actually see?" question needed a rebuild from code (C1 was only found that way).

Captured stages (kind):
  spec_gen         v2/agents/spec_generator.generate_spec — system + final assembled user prompt +
                   raw response + submit_spec tool args (one seam after the LLM call)
  revise           the same call when it comes from _regenerate_spec_with_feedback (detected
                   from the revise prompt markers — that function is not touched)
  discovery_brief  initiatives/discovery_research.draft_brief — every brief call incl. the repair
                   round (the brief LLM is wrapped at the discovery_flow._brief call site)
  planner          v2/agents/unified.run_unified_analysis(task_type="planning") — the system
                   prompt + the planner prompt assembled in spec_pipeline + final text + submit_*
                   tool args

Storage — ADDITIVE, no DDL: one llm_decisions row per capture (that table already has
tenant_id / kind / created_at and a JSONB 'decision' column): kind='prompt_capture',
task_type=<kind>, decision={'capture_v': 1, 'kind', 'z': base64(zlib(json payload)), 'raw_bytes',
'z_bytes', 'truncated', 'sha', 'meta'}. Secrets are redacted (security.secret_redactor) BEFORE
compression. Size cap MAX_Z_BYTES (400 KB compressed; larger payloads are trimmed and marked
truncated). Retention: prune() deletes captures older than SQ_PROMPT_CAPTURE_RETENTION_D days
(default 30) — wired into the hourly chat.maintenance.cleanup_ui_actions cron.

Best-effort everywhere: never raises, never blocks the LLM call (the DB insert runs on a
single background thread; a full queue drops the capture). Flag off = nothing is written.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.prompt_capture")

RETENTION_FLAG = "SQ_PROMPT_CAPTURE_RETENTION_D"
ROW_KIND = "prompt_capture"
KINDS = ("spec_gen", "revise", "discovery_brief", "planner")
MAX_Z_BYTES = 400 * 1024
MAX_PENDING = 64
PRUNE_BATCH = 5000
_OFF = ("0", "false", "no", "off")
_REVISE_MARKERS = ("CURRENT DRAFT SPEC", "Revise ONLY this todo", "User feedback on the full spec")

_pool: Optional[ThreadPoolExecutor] = None
_pending = 0
_lock = threading.Lock()


def enabled() -> bool:
    return True


def retention_days() -> int:
    try:
        return max(1, int(os.getenv(RETENTION_FLAG, "30") or 30))
    except ValueError as e:
        _log.warning("prompt_capture.retention_parse_failed", error=type(e).__name__)
        return 30


# ── pure: encode / decode ────────────────────────────────────────────────

def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    try:
        return json.loads(json.dumps(v, default=str))     # a detached copy (callers mutate theirs)
    except (TypeError, ValueError) as e:
        _log.warning("prompt_capture.jsonable_fallback", error=type(e).__name__)
        return str(v)


def encode(payload: dict, *, max_z: int = MAX_Z_BYTES) -> dict:
    """PURE. payload -> the 'decision' JSON for llm_decisions. Over the cap, the longest text
    field is halved repeatedly until the compressed blob fits; truncated=True."""
    p = {k: _jsonable(v) for k, v in (payload or {}).items()}
    raw = json.dumps(p, ensure_ascii=False).encode("utf-8")
    z = zlib.compress(raw, 9)
    truncated = False
    for _ in range(40):
        if len(z) <= max_z:
            break
        truncated = True
        k = max((k for k in p if isinstance(p[k], str)), key=lambda k: len(p[k]), default=None)
        if k is None or len(p[k]) < 64:
            p = {"error": "capture too large", "keys": sorted(p)}
        else:
            p[k] = p[k][: len(p[k]) // 2] + "\n[truncated by prompt_capture]"
        raw = json.dumps(p, ensure_ascii=False).encode("utf-8")
        z = zlib.compress(raw, 9)
    return {"capture_v": 1, "z": base64.b64encode(z).decode("ascii"), "raw_bytes": len(raw), "z_bytes": len(z),
            "truncated": truncated, "sha": hashlib.sha1(raw).hexdigest()[:16]}


def decode(decision: Any) -> dict:
    """PURE. The 'decision' JSON (dict or str) of a capture row -> the payload dict ({} if not one)."""
    d = decision
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.warning("prompt_capture.decode_json_failed", error=type(e).__name__)
            return {}
    if not isinstance(d, dict) or not d.get("z"):
        return {}
    try:
        return json.loads(zlib.decompress(base64.b64decode(d["z"])).decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.decode_failed", error=type(e).__name__)
        return {}


def revise_kind(message: str) -> str:
    """PURE. 'revise' when the spec_gen message is a revise prompt, else 'spec_gen'."""
    m = message or ""
    return "revise" if any(k in m for k in _REVISE_MARKERS) else "spec_gen"


def _redact(payload: dict) -> dict:
    try:
        from security.secret_redactor import redact_obj  # noqa: PLC0415
        return redact_obj(payload)
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.redact_failed", error=type(e).__name__)
        return {k: ("[unredacted text dropped]" if isinstance(v, str) else v) for k, v in payload.items()}


# ── write path ───────────────────────────────────────────────────────────

_INSERT = ("INSERT INTO llm_decisions (session_id, tenant_id, kind, task_type, model, provider, prompt_preview, "
           "response_raw, decision) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb) RETURNING id")


def _db_insert(args: tuple) -> Optional[int]:
    import db  # noqa: PLC0415
    row = db.fetch_one(_INSERT, args)
    return int(row["id"]) if row and row.get("id") is not None else None


def _row_args(kind: str, *, tenant_id: str, session_id: str, model: str, provider: str, payload: dict,
              meta: Optional[dict]) -> tuple:
    payload = _redact(payload)
    dec = encode(payload)
    dec["kind"] = kind
    dec["meta"] = {k: _jsonable(v) for k, v in (meta or {}).items()}
    preview = f"[prompt_capture:{kind}] user_chars={len(str(payload.get('user') or ''))} sha={dec['sha']}"
    return (str(session_id or "")[:200], str(tenant_id or "")[:200], ROW_KIND, kind, str(model or "")[:200],
            str(provider or "")[:60], preview, "", json.dumps(dec))


def _submit(fn: Callable, build: Callable[[], tuple]) -> None:
    global _pool, _pending
    with _lock:
        if _pending >= MAX_PENDING:
            _log.warning("prompt_capture.queue_full_dropped", pending=_pending)
            return
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="prompt_capture")
        _pending += 1
        pool = _pool

    def _job() -> None:
        global _pending
        try:
            fn(build())
        except Exception as e:  # noqa: BLE001
            _log.warning("prompt_capture.insert_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        finally:
            with _lock:
                _pending -= 1
    pool.submit(_job)


def capture(kind: str, *, tenant_id: str = "", session_id: str = "", system: Any = "", user: Any = "",
            response: Any = "", tool_args: Any = None, model: str = "", provider: str = "",
            meta: Optional[dict] = None, sync: bool = False,
            writer: Optional[Callable[[tuple], Optional[int]]] = None) -> Optional[int]:
    """Store one capture. Returns the row id when sync=True (None otherwise / on failure).
    Never raises. No-op when prompt-capture is off."""
    try:
        payload = {"kind": kind, "system": _jsonable(system), "user": _jsonable(user),
                   "response": _jsonable(response),
                   "tool_args": _jsonable(tool_args)}
        def build() -> tuple:      # redaction + compression run off the caller's thread
            return _row_args(kind, tenant_id=tenant_id, session_id=session_id, model=model, provider=provider,
                             payload=payload, meta=meta)
        fn = writer or _db_insert
        if sync:
            return fn(build())
        _submit(fn, build)
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.capture_failed", kind=kind, error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


# ── stage seams (each is ONE line at its call site) ──────────────────────

def capture_spec_gen(*, system: str, user: str, result: Any, tool_args: Any, message: str = "",
                     session_id: str = "", tenant_id: str = "", **kw: Any) -> None:
    """generate_spec, right after the LLM call. kind = revise | spec_gen (from the message)."""
    try:
        res = result if isinstance(result, dict) else {}
        capture(revise_kind(message), tenant_id=tenant_id, session_id=session_id, system=system, user=user,
                response=str(res.get("raw") or ""), tool_args=tool_args, model=str(res.get("model") or ""),
                provider=str(res.get("provider") or ""),
                meta={"ok": bool(res.get("ok")), "in_tokens": res.get("in_tokens", 0),
                      "out_tokens": res.get("out_tokens", 0), "error": str(res.get("error") or "")[:300]}, **kw)
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.spec_gen_failed", error=type(e).__name__)


def _submit_args(messages: Any) -> list:
    out = []
    for m in messages or []:
        calls = (m.get("tool_calls") if isinstance(m, dict) else getattr(m, "tool_calls", None)) or []
        for c in calls:
            fn = c.get("function") if isinstance(c, dict) else getattr(c, "function", None)
            name = (fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")) or ""
            if name.startswith("submit_"):
                args = (fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "")) or ""
                out.append({"name": name, "arguments": _jsonable(args)})
    return out


def capture_agentic(*, task_type: str, system: Any, task: Any, final_text: Any, messages: Any = None,
                    model: str = "", session_id: str = "", tenant_id: str = "", **kw: Any) -> None:
    """run_unified_analysis, after the engine finished: planning runs only (kind planner)."""
    if task_type != "planning":
        return
    try:
        capture("planner", tenant_id=tenant_id, session_id=session_id, system=system, user=task,
                response=str(final_text or ""), tool_args=_submit_args(messages), model=model,
                meta={"ok": bool(final_text)}, **kw)
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.agentic_failed", error=type(e).__name__)


def wrap_brief_llm(llm: Optional[Callable], *, tenant_id: str, ref: str = "") -> Optional[Callable]:
    """discovery_flow._brief: wrap the brief LLM (system, prompt) -> dict so every draft_brief
    call (incl. its repair round) is captured. Flag off -> the SAME object (legacy)."""

    def _wrapped(system: str, prompt: str) -> Any:
        fn = llm
        if fn is None:
            from initiatives import discovery_research as _dr  # noqa: PLC0415
            fn = _dr._llm_default
        out = fn(system, prompt)
        capture("discovery_brief", tenant_id=tenant_id, system=system, user=prompt, response=out,
                meta={"initiative": str(ref or "")[:80], "ok": bool(out)})
        return out
    return _wrapped


# ── read / retention ─────────────────────────────────────────────────────

def load(capture_id: int, *, tenant_id: Optional[str] = None,
         fetch: Optional[Callable[[str, tuple], Optional[dict]]] = None) -> Optional[dict]:
    """Load + decompress one capture by llm_decisions.id. tenant_id given -> only that tenant's
    row. Returns {id, tenant_id, session_id, kind, model, created_at, system, user, response,
    tool_args, meta, truncated, raw_bytes} or None. Never raises."""
    try:
        sql = ("SELECT id, tenant_id, session_id, task_type, model, created_at, decision FROM llm_decisions "
               "WHERE id = %s AND kind = %s")
        args = (int(capture_id), ROW_KIND)
        if tenant_id is not None:
            sql += " AND tenant_id = %s"
            args = args + (str(tenant_id),)
        if fetch is None:
            import db  # noqa: PLC0415
            fetch = db.fetch_one
        row = fetch(sql, args)
        if not row:
            return None
        dec = row.get("decision")
        if isinstance(dec, str):
            dec = json.loads(dec)
        dec = dec if isinstance(dec, dict) else {}
        p = decode(dec)
        return {"id": row.get("id"), "tenant_id": row.get("tenant_id"), "session_id": row.get("session_id"),
                "kind": row.get("task_type") or dec.get("kind"), "model": row.get("model"),
                "created_at": str(row.get("created_at") or ""), "system": p.get("system", ""),
                "user": p.get("user", ""), "response": p.get("response", ""), "tool_args": p.get("tool_args"),
                "meta": dec.get("meta") or {}, "truncated": bool(dec.get("truncated")),
                "raw_bytes": dec.get("raw_bytes")}
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.load_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None


def list_ids(session_id: str, *, tenant_id: Optional[str] = None, fetch_all: Optional[Callable] = None) -> list:
    """[{id, kind, created_at}] of a session's captures (oldest first). Never raises."""
    try:
        sql = "SELECT id, task_type, created_at FROM llm_decisions WHERE kind = %s AND session_id = %s"
        args = (ROW_KIND, str(session_id))
        if tenant_id is not None:
            sql += " AND tenant_id = %s"
            args = args + (str(tenant_id),)
        if fetch_all is None:
            import db  # noqa: PLC0415
            fetch_all = db.fetch_all
        rows = fetch_all(sql + " ORDER BY id", args) or []
        return [{"id": r.get("id"), "kind": r.get("task_type"), "created_at": str(r.get("created_at") or "")}
                for r in rows]
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.list_failed", error=type(e).__name__)
        return []


_PRUNE_SQL = ("DELETE FROM llm_decisions WHERE id IN (SELECT id FROM llm_decisions WHERE kind = %s "
              "AND created_at < NOW() - make_interval(days => %s) LIMIT %s)")


def prune(days: Optional[int] = None, *, execute: Optional[Callable[[str, tuple], int]] = None,
          max_batches: int = 20) -> int:
    """Delete captures older than days (default SQ_PROMPT_CAPTURE_RETENTION_D = 30), in bounded
    batches. Runs regardless of prompt-capture (rows already written still expire). Returns
    the number of rows deleted; never raises."""
    d = int(days) if days else retention_days()
    total = 0
    try:
        if execute is None:
            import db  # noqa: PLC0415
            execute = db.execute
        for _ in range(max(1, max_batches)):
            n = int(execute(_PRUNE_SQL, (ROW_KIND, d, PRUNE_BATCH)) or 0)
            total += n
            if n < PRUNE_BATCH:
                break
    except Exception as e:  # noqa: BLE001
        _log.warning("prompt_capture.prune_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return total


def prune_for_cron(**kw: Any) -> dict:
    """For the hourly cleanup cron: {'prompt_capture_pruned': n} when rows were deleted, else {}
    (the cron's result is unchanged when there is nothing to prune)."""
    n = prune(**kw)
    if n:
        _log.info("prompt_capture.pruned", rows=n, days=retention_days())
    return {"prompt_capture_pruned": n} if n else {}


__all__ = ["ROW_KIND", "KINDS", "MAX_Z_BYTES", "enabled", "retention_days", "encode", "decode",
           "revise_kind", "capture", "capture_spec_gen", "capture_agentic", "wrap_brief_llm", "load",
           "list_ids", "prune", "prune_for_cron"]
