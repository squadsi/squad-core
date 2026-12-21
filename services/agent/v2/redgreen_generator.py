"""v2/redgreen_generator.py — the real `generate_test` for behavioral_redgreen.

Kept SEPARATE from `behavioral_redgreen.py` so the harness stays pure and
unit-testable (no litellm / claude_runner import there). This module supplies
the one injectable side effect the harness needs: turn the focused-test PROMPT
into `{"path", "content"}` by calling a model.

It reuses the canonical model-call path used everywhere else in the agent:
`_get_litellm_model` (task → model/provider) + `litellm.completion` +
explicit-charge metering (`cost.context.scope` + `charge_completion`), tagged
`stage="redgreen_testgen"` so the cost shows up correctly in admin views.

SYNC on purpose — `behavioral_redgreen.prove_red_green` is synchronous (it sits
next to the synchronous `run_local_test`); the pipeline runs the whole probe in
a worker thread. NEVER raises: any failure → `None`, which the harness maps to
an INCONCLUSIVE proof (so it can't freeze a spec)."""
from __future__ import annotations

import json
import re
from typing import Optional

_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)
_PATH_LINE = re.compile(r"^\s*PATH:\s*(.+?)\s*$", re.MULTILINE)
_MARKER = "---TEST---"

_SYSTEM = (
    "You write exactly ONE focused regression test that FAILS on the code "
    "before a change and PASSES on the code after it. No prose. Output only the "
    "test, in the requested PATH/---TEST--- format."
)


def _strip_outer_fence(text: str) -> str:
    m = _FENCE.match(text.strip())
    return m.group(1) if m else text


def _parse_test_payload(text: str) -> Optional[dict]:
    """Extract {"path", "content"} from a model reply. Tolerant of an outer
    ```fence```, surrounding whitespace, and a JSON fallback. Returns None when
    there is no usable path AND content."""
    if not text or not text.strip():
        return None
    body = _strip_outer_fence(text)

    # Primary contract: PATH: <p>\n---TEST---\n<content>
    if _MARKER in body:
        head, _, content = body.partition(_MARKER)
        pm = _PATH_LINE.search(head)
        path = (pm.group(1).strip() if pm else "").strip().strip("`\"'")
        content = content.lstrip("\n")
        content = _strip_outer_fence(content)
        if path and content.strip():
            return {"path": path, "content": content}

    # Fallback: a JSON object {"path":..., "content":...} somewhere in the reply.
    start = body.find("{")
    end = body.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(body[start:end + 1])
            path = str(obj.get("path") or "").strip()
            content = str(obj.get("content") or "")
            if path and content.strip():
                return {"path": path, "content": content}
        except (ValueError, TypeError):
            pass
    return None


def generate_focused_test(
    prompt: str, *, task_type: str = "execution", timeout_s: int = 120,
) -> Optional[dict]:
    """Call the model once to produce a focused test. Returns {"path","content"}
    or None. Never raises."""
    try:
        import litellm
    except Exception:
        return None
    try:
        from claude_runner import _get_litellm_model, _safe_temperature
        from contracts.model_limits import model_out_limit
    except Exception as e:
        print(f"[redgreen.gen] import failed: {type(e).__name__}", flush=True)
        return None

    try:
        model, _provider = _get_litellm_model(task_type)
    except Exception:
        return None

    kwargs = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": _safe_temperature(model, 0),
        "max_tokens": model_out_limit(model),
        "timeout": timeout_s,
    }

    try:
        import time as _t

        from cost import context as _cost_ctx
        from cost.explicit_charge import charge_completion, mark_skip_hook_charge
        with _cost_ctx.scope(stage="redgreen_testgen"):
            mark_skip_hook_charge(kwargs)
            _t0 = _t.perf_counter()
            resp = litellm.completion(**kwargs)
            try:
                charge_completion(
                    kwargs=kwargs, resp=resp,
                    latency_ms=int((_t.perf_counter() - _t0) * 1000),
                )
            except Exception:
                pass  # metering is best-effort; never block on it
        msg = resp.choices[0].message
        content = msg.content or ""
        if len(content.strip()) < 20:  # GLM/deepseek may put it in reasoning_content
            rc = getattr(msg, "reasoning_content", None)
            if rc and len(rc) > len(content):
                content = rc
        return _parse_test_payload(content)
    except Exception as e:
        print(f"[redgreen.gen] completion failed: {type(e).__name__}: "
              f"{str(e)[:160]}", flush=True)
        return None


__all__ = ["generate_focused_test"]
