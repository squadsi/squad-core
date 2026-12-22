"""
v2/orchestration/spec_dual_write.py — Phase 2 shadow hook.

Called from both V1 and V2 `_handle_new_message` after the old-shape
entity row (bug/task/user_story/feature) has been created. Writes the
new spec → todos → milestones shadow rows WITHOUT affecting any
downstream flow. The spec is observable via /api/admin/specs but is
not read by any orchestrator yet — that's Phase 4.

Gated per-phone by SPEC_DUAL_WRITE / SPEC_DUAL_WRITE_PHONES /
/app/.spec_dual_write_phones, same precedence pattern as
sonnet_plan_enabled_for. Default OFF so nothing changes for existing
users until an operator opts a phone in.

Fail-loud policy: every failure path (LLM error, validator reject,
DB failure) still writes SOMETHING to specs — either the sentinel
row from _sentinel_spec or a bare generation_failed row — so nothing
is lost silently. The admin dashboard is how we'll observe whether
the spec schema handles every real message shape.
"""
from __future__ import annotations

import os
from typing import Optional

# ─────────────────────────────────────────────────────────────────────
# Gate (mirrors sonnet_plan_enabled_for)
# ─────────────────────────────────────────────────────────────────────

def spec_dual_write_enabled_for(phone: str) -> bool:
    """Is spec dual-write active?

    Retired the per-phone canary on 2026-04-19 — every inbound
    session writes a shadow spec by default. Kill switch via
    SPEC_DUAL_WRITE=false (set from the EB console; takes effect on
    the next request, no redeploy needed). The `phone` arg is
    preserved for signature compatibility with the orchestrators
    that still pass it.

    Precedence:
      1. SPEC_DUAL_WRITE=false → OFF (kill switch)
      2. Default                → ON for everyone
    """
    flag = (os.getenv("SPEC_DUAL_WRITE", "") or "").strip().lower()
    if flag == "false":
        return False
    return True


# ─────────────────────────────────────────────────────────────────────
# Shadow write
# ─────────────────────────────────────────────────────────────────────


def shadow_write_spec(
    *,
    session_id: str,
    user_message: str,
    projects: dict,
    tenant_id: str = "",
    workspace_id: str = "",
    phone: str = "",
    channel: str = "",
    user_role: str = "",
    history: Optional[list[dict]] = None,
) -> Optional[dict]:
    """Run the spec generator and persist the spec+todos bundle.

    Never raises. Returns the bundle dict ({spec, todos}) on success,
    None on DB failure. LLM failure is NOT a None return — the
    sentinel spec is persisted instead so operators can diagnose.

    `projects` is the V1/V2 native dict {pid: project_dict}; we
    convert to the brain-list shape for the generator.
    """
    # Convert projects dict → list for generator input.
    proj_list = [
        {"id": pid, "name": (p or {}).get("name", pid), "repos": (p or {}).get("repos", {})}
        for pid, p in (projects or {}).items()
    ]

    # Lazy imports — this module is loaded at orchestrator startup and
    # we don't want import-time failures in brain/spec_generator to
    # crash the orchestrator.
    try:
        from v2.agents.spec_generator import generate_spec
        from v2.spec import persist_spec_bundle
    except Exception as import_err:
        print(f"[spec_dual_write] import failed: {import_err}", flush=True)
        return None

    try:
        result = generate_spec(
            message=user_message,
            projects=proj_list,
            history=history,
            user_role=user_role,
            session_id=session_id,
            phone=phone,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
    except Exception as gen_err:
        print(f"[spec_dual_write] generator exception: {gen_err}", flush=True)
        # Persist a minimal failure row so we don't lose the session.
        try:
            return persist_spec_bundle(
                session_id=session_id,
                user_message=user_message,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                phone=phone,
                channel=channel,
                analysis={},
                acceptance_criteria=[],
                todos=[],
                generator_error=f"exception: {type(gen_err).__name__}: {str(gen_err)[:200]}",
                override_scope_hint="unknown",
            )
        except Exception as db_err:
            print(f"[spec_dual_write] failure-row persist also failed: {db_err}", flush=True)
            return None

    parsed = result.get("parsed") or {}

    generator_error = "" if result.get("ok") else (result.get("error") or "unknown")
    analysis_blob = {
        "intent": parsed.get("intent", ""),
        "per_project_analysis": parsed.get("per_project_analysis", {}),
        "reasoning": parsed.get("reasoning", ""),
        "confidence": parsed.get("confidence", 0.0),
        "llm_scope_hint": parsed.get("scope_hint", "unknown"),
    }
    if isinstance(parsed.get("tests_policy"), dict) and parsed["tests_policy"]:
        analysis_blob["tests_policy"] = parsed["tests_policy"]   # repo conventions / plan tweak (2026-12-22)

    try:
        bundle = persist_spec_bundle(
            session_id=session_id,
            user_message=user_message,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            phone=phone,
            channel=channel,
            analysis=analysis_blob,
            acceptance_criteria=parsed.get("acceptance_criteria", []),
            todos=parsed.get("todos", []),
            generator_model=result.get("model", ""),
            generator_provider=result.get("provider", ""),
            generator_tokens_in=int(result.get("in_tokens", 0) or 0),
            generator_tokens_out=int(result.get("out_tokens", 0) or 0),
            generator_latency_ms=int(result.get("latency_ms", 0) or 0),
            generator_error=generator_error,
        )
    except Exception as db_err:
        print(f"[spec_dual_write] persist_spec_bundle failed: {db_err}", flush=True)
        return None

    if bundle:
        spec = bundle.get("spec") or {}
        todos = bundle.get("todos") or []
        print(
            f"[spec_dual_write] persisted spec={spec.get('id', '')[:12]} "
            f"scope={spec.get('scope_hint', '-')} "
            f"todos={len(todos)} "
            f"model={result.get('model', '-')} "
            f"err={generator_error or '-'}",
            flush=True,
        )
    return bundle


__all__ = [
    "spec_dual_write_enabled_for",
    "shadow_write_spec",
]
