"""2026-07-25: per-customer memory was WRITTEN but never READ.

`memory/lifecycle_graph` accumulates validated code-path chains (per tenant/
workspace, built on workspace update + learned on merge), and unified.py's
SYSTEM_PROMPT has a "## Lifecycle Chains" section telling the agent to read those
files FIRST — but the `{lifecycle_chains}` placeholder was NEVER filled, so it
leaked as a literal and the memory was dead. This wires the fill into the
analyzer's cache-safe prompt TAIL (never the stable prefix → the 80%+ prompt
cache is preserved), flag-gated `memory_lifecycle_inject` (default OFF).

Guarded at the source level: the injection is inline in the run_unified_analysis
god-function (no refactor), so these assert the wiring is present, cache-safe,
gated, and leak-free rather than driving the full async analyzer.
"""
import pathlib
import re

_SRC = pathlib.Path(__file__).resolve().parents[1] / "v2" / "agents" / "unified.py"
SRC = _SRC.read_text()


def test_placeholder_is_emptied_not_leaked():
    # both mid-prompt placeholders are stripped from the cacheable prefix
    assert '.replace("{context}", "").replace("{lifecycle_chains}", "")' in SRC


def test_injection_is_flag_gated_default_off():
    assert 'memory_lifecycle_inject' in SRC
    # the flag read defaults to OFF (canary rollout, never on by accident)
    assert re.search(r'memory_lifecycle_inject"[^)]*default=False', SRC)


def test_injection_calls_the_lifecycle_read_api():
    assert 'from memory.lifecycle_graph import query_chain_for_feature' in SRC
    assert 'query_chain_for_feature(tenant_id, _wid, task)' in SRC


def test_injection_is_in_the_cache_safe_tail_before_ctx():
    # must land AFTER the workspace snapshot and BEFORE `if _ctx: system += _ctx`
    inj = SRC.find('lifecycle memory injected')
    ctx_tail = SRC.find('if _ctx:\n        system += _ctx')
    assert inj != -1 and ctx_tail != -1
    assert inj < ctx_tail, "lifecycle memory must be appended in the variable tail"


def test_injection_requires_tenant_workspace_and_task():
    # no blank-scoped query (would cross tenants / waste a call)
    assert 'if tenant_id and _wid and task:' in SRC


def test_injection_never_raises():
    # best-effort: wrapped so a memory/db hiccup can never break the analyzer
    seg = SRC[SRC.find('lifecycle chains'):SRC.find('if _ctx:\n        system += _ctx')]
    assert 'except Exception' in seg and 'lifecycle memory skipped' in seg
