"""Contract GROUNDING wiring (2026-06-28).

Source-pins that the API-treaty resolver replaced the consumer-only anchor
as the SINGLE grounding path in spec_generator, that the per-project
producer-route enumerator exists in atlas, and that grounding is
DIRECT (no-shadow-during-core) + structurally never-blocking. (The resolver's
own logic is covered by test_contract_resolve.py.)
"""
from __future__ import annotations

import inspect


def test_grounding_replaces_anchor_in_spec_generator():
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    # new grounding path present + wired at the persist site
    assert "def _ground_contracts" in src
    assert "def _route_fresh" in src
    assert "producer_routes_for" in src
    assert "resolve_endpoint" in src
    assert "_ground_contracts(parsed, tenant_id, workspace_id)" in src
    # old consumer-only anchor fully retired (one code path)
    assert "_shadow_anchor_contracts" not in src
    assert "_anchor_endpoint_to_consumer" not in src
    assert "SQ_" + "CONTRACT_ANCHOR" not in src


def test_atlas_has_per_project_producer_route_enumerator():
    from atlas import db
    assert hasattr(db, "producer_routes_for")
    params = inspect.signature(db.producer_routes_for).parameters
    assert "project_id" in params and "workspace_id" in params


def test_grounding_is_direct_and_never_blocks():
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator._ground_contracts)
    # Direct activation (no-shadow-during-core): grounding always applies — no
    # contract-ground shadow gate.
    assert "apply = True" in src
    assert 'os.getenv("SQ_" + "CONTRACT_GROUND"' not in src
    assert "apply and res.changed and res.source in APPLY_SOURCES" in src
    # ممنوع الفشل (structural): grounding never sets ok=False / never raises
    assert "ok = False" not in src and "ok=False" not in src


def test_grounding_suppresses_on_net_new_and_carries_freshness():
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator._ground_contracts)
    assert "sibling_creates" in src           # net-new-in-spec suppression
    assert "_route_fresh" in src              # freshness gate on producer routes
    # 2026-09-05: the exact-title `create_titles` match became
    # v2.contracts.intent (coverage row / todo text / creation verb / known
    # resource) — a new action on an existing controller is no longer "invented".
    assert "_producer_creates(" in src        # CREATE-todo evidence → intended_new
    assert "contract_intended_new" in src     # and it says why (structured log)


def test_invented_endpoint_is_detected_and_repaired_directly():
    # The previously-silent `model_guess`+no-change drop now surfaces the
    # INVENTED class and REPAIRS it in place (prod spec_3eb1b632 wrong-method
    # graft). Direct activation (no-shadow-during-core): no flag, always applies.
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator._ground_contracts)
    assert "grounding_status(" in src            # detect the invented class
    assert "repair_invented_endpoint(" in src    # evidence-based repair
    assert "contract_invented" in src            # structured observability signal
    # Direct: rewrite happens whenever a repair exists — no flag gate.
    assert '"SQ_" + "CONTRACT_REPAIR_INVENTED"' not in src
    assert "if _fix:" in src
    # Never a print (that ratchet is full) — structured logger only.
    assert "get_logger(" in src


def test_invented_endpoint_gets_cross_spec_registry_second_opinion():
    # Contract-Engine Tier 2 (slice 2): before treating an atlas-invented
    # endpoint as a ghost, consult the cross-spec contract registry. A POSITIVE
    # hit (another spec of this tenant already produces it) keeps the endpoint
    # as-declared; absence says nothing (I1-safe — a young registry never turns
    # a real endpoint into a ghost).
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator._ground_contracts)
    assert "find_producers_for_endpoint(" in src        # registry consulted
    assert "contract_grounded_by_registry" in src       # structured signal
    # positive-only + short-circuit: the registry check runs BEFORE the atlas
    # repair, and a hit `continue`s (keeps the declared endpoint).
    assert src.index("find_producers_for_endpoint(") < src.index("repair_invented_endpoint(")
    # tenant-scoped read (cross-spec memory must never leak across tenants)
    assert "tenant_id, ep.get(\"method\")" in src
    # structured logger only — the print ratchet stays flat
    assert "get_logger(" in src
