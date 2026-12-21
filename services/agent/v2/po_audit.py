"""v2/po_audit.py — /po Phase 0: the capability-audit core (dogfood-gated).

PRODUCT_OWNER_PLAN.md B2: the audit is the hard part of /po and it must
not trust itself. This module implements the P0 slice only — goal →
capabilities → per-capability verification against the workspace — so its
PRECISION can be measured on our own tenants (known-answer goals) BEFORE
any customer surface exists. No command, no card, no backlog yet.

Trust rules (enforced in CODE, not prompts — test-pinned):
  * a capability can only be ✅ `have` with at least one located evidence
    node — no evidence ⇒ degraded to 🟡 `partial`;
  * judge confidence below the floor ⇒ degraded to 🟡 `partial`;
  * unknown/malformed judge output ⇒ 🟡 `partial`;
  * `external`-kind capabilities (truth lives outside the repo — legal,
    market, vendor) are never audited against code: they surface as
    `external_unverified` (B5) until the external-grounding hook lands.

Budgets (B4): ≤ MAX_CAPABILITIES capabilities, ≤ MAX_QUERIES_PER_CAP atlas
queries each, exactly one judge call per internal capability. Every LLM
call runs inside cost scope `stage=po_audit` with an explicit charge —
the meter sees this stage from day 1 (attribution lesson).

Sync on purpose (mirrors redgreen_generator) — callers use asyncio.to_thread.
Never raises out of `run_audit`; failures return a `status="failed"` run.
"""
from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any, Optional

MAX_CAPABILITIES = 12
MAX_QUERIES_PER_CAP = 4
EVIDENCE_LIMIT_PER_QUERY = 8
CONFIDENCE_FLOOR = 0.75

_VALID_STATUS = {"have", "partial", "missing"}


# ── Pure: parsing + the degradation rule ─────────────────────────────────

def _extract_json(text: str) -> Optional[Any]:
    """Tolerant JSON extraction: raw / fenced / first {...} or [...] blob."""
    t = (text or "").strip()
    if not t:
        return None
    fence = re.search(r"```(?:json)?\s*(.+?)```", t, re.DOTALL)
    if fence:
        t = fence.group(1).strip()
    for candidate in (t,):
        try:
            return json.loads(candidate)
        except (ValueError, TypeError):
            pass
    m = re.search(r"[\[{].*[\]}]", t, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except (ValueError, TypeError):
            return None
    return None


def parse_capabilities(raw: str) -> list[dict]:
    """Validate + normalize the decomposition output. Caps the list at
    MAX_CAPABILITIES (budget B4). Junk entries are dropped, never guessed."""
    data = _extract_json(raw)
    if isinstance(data, dict):
        data = data.get("capabilities")
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        kind = str(item.get("kind") or "internal").strip().lower()
        hints = [str(h).strip() for h in (item.get("search_hints") or [])
                 if str(h).strip()]
        out.append({
            "key": f"cap_{len(out) + 1}",
            "title": title[:200],
            "story": str(item.get("story") or "").strip()[:400],
            "kind": kind if kind in ("internal", "external") else "internal",
            "search_hints": hints[:MAX_QUERIES_PER_CAP],
        })
        if len(out) >= MAX_CAPABILITIES:
            break
    return out


def enforce_degradation(judged: Any, evidence_count: int) -> dict:
    """The B2 trust rule, structurally enforced. Takes whatever the judge
    returned and produces the FINAL claim — doubt always degrades to 🟡."""
    j = judged if isinstance(judged, dict) else {}
    status = str(j.get("status") or "").strip().lower()
    try:
        confidence = float(j.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    reasons = []
    if status not in _VALID_STATUS:
        status, note = "partial", "malformed_judge_output"
        reasons.append(note)
        confidence = min(confidence, CONFIDENCE_FLOOR - 0.01)
    if status == "have" and evidence_count <= 0:
        status = "partial"
        reasons.append("have_without_evidence")
    if confidence < CONFIDENCE_FLOOR and status in ("have", "missing"):
        # a confident-sounding ✅/❌ below the floor is exactly the
        # hallucination class that builds duplicate modules — degrade.
        status = "partial"
        reasons.append("low_confidence")
    return {
        "status": status,
        "confidence": round(confidence, 3),
        "summary": str(j.get("summary") or "").strip()[:400],
        "missing_piece": str(j.get("missing_piece") or "").strip()[:300],
        "evidence_refs": [int(i) for i in (j.get("evidence_refs") or [])
                          if isinstance(i, (int, float))][:10],
        "degraded": reasons,
    }


# ── LLM calls (stage=po_audit, explicit charge, never raise) ─────────────

# Self-diagnosis for the dogfood harness: the LAST call's shape rides into
# the persisted run stats on failure, so a dead run explains itself even
# when container logs lag (first dogfood round failed with a bare
# 'decomposition_empty' and zero forensics — never again).
_LAST_CALL_DEBUG: dict = {}


def _po_llm(prompt: str, *, tenant_id: str, max_tokens: int = 2000) -> str:
    """One completion charged under stage=po_audit. Model rides the
    'analysis' resolver entry (a real chain) — the STAGE tag is ours.

    max_tokens must leave REASONING HEADROOM: the analysis chain can
    resolve to a reasoning model (DeepSeek family) whose thinking spends
    from the same budget — a tight cap yields an empty content field
    (the gate-1 lesson, tests/test_no_hardcoded_max_tokens_regression)."""
    _LAST_CALL_DEBUG.clear()
    try:
        import litellm

        from claude_runner import _get_litellm_model, _safe_temperature
        from cost import context as _cost_ctx
        from cost.explicit_charge import charge_completion, mark_skip_hook_charge

        model, _provider = _get_litellm_model("analysis")
        _LAST_CALL_DEBUG.update({"model": model, "max_tokens": max_tokens})
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": _safe_temperature(model, 0),
            "timeout": 120,
        }
        with _cost_ctx.scope(stage="po_audit", tenant_id=tenant_id or None):
            mark_skip_hook_charge(kwargs)
            _t0 = time.perf_counter()
            resp = litellm.completion(**kwargs)
            charge_completion(
                kwargs=kwargs, resp=resp,
                latency_ms=int((time.perf_counter() - _t0) * 1000),
            )
        content = (resp.choices[0].message.content or "").strip()
        try:
            _LAST_CALL_DEBUG.update({
                "content_len": len(content),
                "finish_reason": getattr(resp.choices[0], "finish_reason", ""),
                "content_head": content[:120],
            })
        except Exception:  # noqa: BLE001
            pass
        print(f"[po_audit] llm ok model={model} out_len={len(content)} "
              f"finish={_LAST_CALL_DEBUG.get('finish_reason')}", flush=True)
        return content
    except Exception as e:  # noqa: BLE001
        _LAST_CALL_DEBUG["error"] = str(e)[:300]
        print(f"[po_audit] llm call failed (non-fatal): {e}", flush=True)
        return ""


def decompose_goal(goal: str, project_names: list[str], *,
                   tenant_id: str) -> list[dict]:
    """Goal → capability list. One call, capped, junk-tolerant."""
    prompt = (
        "You are auditing a software product for a business goal. Decompose "
        "the goal into the CONCRETE product capabilities required to meet it.\n\n"
        f"GOAL:\n{goal.strip()[:1500]}\n\n"
        f"THE PRODUCT'S PROJECTS: {', '.join(project_names[:12]) or '(unknown)'}\n\n"
        "Rules:\n"
        f"  - At most {MAX_CAPABILITIES} capabilities; fewer is better.\n"
        "  - Each capability is one user-visible ability, phrased in product "
        "language (no file names, no endpoints).\n"
        "  - kind='internal' when the capability can be verified by looking "
        "at this product's code; kind='external' when its truth lives OUTSIDE "
        "the repo (laws, market standards, third-party terms).\n"
        "  - search_hints: 2-4 short code-vocabulary terms an indexer would "
        "match (e.g. 'invoice', 'csv export', 'reminder').\n\n"
        "Return ONLY JSON:\n"
        '{"capabilities": [{"title": str, "story": str, '
        '"kind": "internal"|"external", "search_hints": [str, ...]}]}'
    )
    return parse_capabilities(_po_llm(prompt, tenant_id=tenant_id, max_tokens=6000))


def judge_capability(cap: dict, evidence: list[dict], *,
                     tenant_id: str) -> dict:
    """Evidence → verdict for ONE capability. The returned dict is RAW —
    run it through enforce_degradation before trusting it."""
    ev_lines = [
        f"[{i}] {e.get('kind')}: {e.get('name')} "
        f"(project={e.get('project_id', '')[:16]}, file={e.get('file_path', '')})"
        for i, e in enumerate(evidence[:32])
    ]
    prompt = (
        "You are verifying whether a product capability ALREADY EXISTS, "
        "based ONLY on the located code evidence below. Do not assume "
        "anything not evidenced.\n\n"
        f"CAPABILITY: {cap.get('title')}\n"
        f"STORY: {cap.get('story') or '-'}\n\n"
        "LOCATED EVIDENCE (code-atlas nodes):\n"
        + ("\n".join(ev_lines) if ev_lines else "(none found)") + "\n\n"
        "Return ONLY JSON:\n"
        '{"status": "have"|"partial"|"missing", "confidence": 0.0-1.0, '
        '"summary": str, "missing_piece": str, "evidence_refs": [int, ...]}\n'
        "Rules: status='have' ONLY if the evidence clearly implements the "
        "capability end-to-end and evidence_refs cites it. 'partial' when "
        "something related exists but the capability is incomplete. "
        "'missing' only when you are confident nothing relevant exists."
    )
    return _extract_json(_po_llm(prompt, tenant_id=tenant_id, max_tokens=2500)) or {}


# ── Evidence gathering (deterministic, bounded, no LLM) ──────────────────

def gather_evidence(cap: dict, *, tenant_id: str, workspace_id: str) -> list[dict]:
    """Atlas lookups for each search hint. Bounded: ≤MAX_QUERIES_PER_CAP
    queries × EVIDENCE_LIMIT_PER_QUERY nodes, deduped."""
    out: list[dict] = []
    seen: set = set()
    try:
        from atlas import lookup as atlas_lookup
        for hint in (cap.get("search_hints") or [])[:MAX_QUERIES_PER_CAP]:
            try:
                nodes = atlas_lookup(
                    tenant_id, workspace_id=workspace_id,
                    name=hint, limit=EVIDENCE_LIMIT_PER_QUERY,
                )
            except Exception as _qe:  # noqa: BLE001
                print(f"[po_audit] atlas query {hint!r} failed: {_qe}", flush=True)
                continue
            for n in nodes or []:
                key = (getattr(n, "project_id", ""), getattr(n, "kind", ""),
                       getattr(n, "name", ""), getattr(n, "file_path", ""))
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "hint": hint,
                    "project_id": getattr(n, "project_id", "") or "",
                    "kind": getattr(n, "kind", "") or "",
                    "name": getattr(n, "name", "") or "",
                    "file_path": getattr(n, "file_path", "") or "",
                })
    except Exception as e:  # noqa: BLE001
        print(f"[po_audit] evidence gathering failed (non-fatal): {e}", flush=True)
    return out


# ── Persistence (lazy-create, best-effort — feature_ledger pattern) ──────

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS po_audit_runs (
    id           BIGSERIAL PRIMARY KEY,
    run_id       TEXT UNIQUE NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT,
    goal         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'running',
    capabilities JSONB,
    stats        JSONB,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def persist_run(run: dict) -> None:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute(
                """
                INSERT INTO po_audit_runs
                    (run_id, tenant_id, workspace_id, goal, status,
                     capabilities, stats)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                ON CONFLICT (run_id) DO UPDATE
                    SET status = EXCLUDED.status,
                        capabilities = EXCLUDED.capabilities,
                        stats = EXCLUDED.stats
                """,
                (run["run_id"], run["tenant_id"], run.get("workspace_id"),
                 run["goal"], run["status"],
                 json.dumps(run.get("capabilities") or []),
                 json.dumps(run.get("stats") or {})),
            )
    except Exception as e:  # noqa: BLE001
        print(f"[po_audit] persist failed (non-fatal): {e}", flush=True)


def get_run(run_id: str) -> Optional[dict]:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute("SELECT * FROM po_audit_runs WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        print(f"[po_audit] get_run failed: {e}", flush=True)
        return None


# ── Orchestrator ─────────────────────────────────────────────────────────

def run_audit(*, tenant_id: str, workspace_id: str, goal: str,
              project_names: Optional[list[str]] = None) -> dict:
    """Full P0 audit: decompose → evidence → judge → degrade → persist.
    Returns the run record. Never raises."""
    run_id = f"poa_{secrets.token_hex(6)}"
    t0 = time.perf_counter()
    run: dict = {
        "run_id": run_id, "tenant_id": tenant_id,
        "workspace_id": workspace_id, "goal": goal,
        "status": "running", "capabilities": [], "stats": {},
    }
    persist_run(run)
    try:
        caps = decompose_goal(goal, project_names or [], tenant_id=tenant_id)
        if not caps:
            run["status"] = "failed"
            run["stats"] = {"error": "decomposition_empty",
                            "llm_debug": dict(_LAST_CALL_DEBUG)}
            persist_run(run)
            return run
        llm_calls = 1
        for cap in caps:
            if cap["kind"] == "external":
                # B5: repo evidence cannot prove an external truth.
                cap["verdict"] = {
                    "status": "external_unverified", "confidence": 0.0,
                    "summary": "truth lives outside the repo — needs "
                               "external grounding", "degraded": [],
                    "missing_piece": "", "evidence_refs": [],
                }
                cap["evidence"] = []
                continue
            evidence = gather_evidence(
                cap, tenant_id=tenant_id, workspace_id=workspace_id)
            judged = judge_capability(cap, evidence, tenant_id=tenant_id)
            llm_calls += 1
            cap["evidence"] = evidence
            cap["verdict"] = enforce_degradation(judged, len(evidence))
        run["capabilities"] = caps
        run["status"] = "done"
        run["stats"] = {
            "capabilities": len(caps),
            "llm_calls": llm_calls,
            "elapsed_s": round(time.perf_counter() - t0, 1),
            "degraded_claims": sum(
                1 for c in caps if (c.get("verdict") or {}).get("degraded")),
        }
    except Exception as e:  # noqa: BLE001
        run["status"] = "failed"
        run["stats"] = {"error": str(e)[:300],
                        "llm_debug": dict(_LAST_CALL_DEBUG)}
        print(f"[po_audit] run {run_id} failed: {e}", flush=True)
    persist_run(run)
    print(f"[po_audit] run={run_id} status={run['status']} "
          f"caps={len(run.get('capabilities') or [])} "
          f"stats={run.get('stats')}", flush=True)
    return run


__all__ = [
    "MAX_CAPABILITIES", "MAX_QUERIES_PER_CAP", "CONFIDENCE_FLOOR",
    "parse_capabilities", "enforce_degradation",
    "decompose_goal", "judge_capability", "gather_evidence",
    "run_audit", "persist_run", "get_run",
]
