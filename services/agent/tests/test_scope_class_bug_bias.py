"""scope_class → pipeline behavior wiring (2026-07-09).

Reconnects brain's `scope_class` (bug / task / feature / …) axis to
actual pipeline behavior. It was computed but never branched the
pipeline; a single-project backend BUG got over-scoped into a 2-project
FEATURE (coupon `applyCoupon` incident, session 8a50d8f7): discovery
marked BOTH the backend and the Panel "affected" because the coupon
concept ALSO appears in the Panel UI, spec_gen added a redundant Panel
todo, 2 projects → `multi_project_requires_contracts` → 11-min reject.

These tests lock the CONSERVATIVE bias:
  • bug + confidence → discovery gets the localization guidance, spec_gen
    gets the minimal-fix hint, and the snap trims stray non-affected tags.
  • a genuine cross-project bug (both sides truly affected) still covers
    both — NO under-scoping.
  • feature / task / low-confidence / absent → behavior byte-for-byte
    unchanged (no bias).
"""
from __future__ import annotations

from v2.agents.discovery.models import WorkspaceProject
from v2.agents.discovery.prompt_builder import (
    BUG_LOCALIZATION_GUIDANCE,
    build_user_prompt,
)
from v2.agents.spec_generator import (
    _build_bug_scope_hint,
    _discovery_is_bug_scope,
    _snap_single_project_todos,
)
from v2.orchestration.spec_orchestrator import _effective_bug_scope

# ── Discovery prompt threading ────────────────────────────────────────

def _projects():
    return [
        WorkspaceProject.from_raw({"id": "proj_api", "name": "v1API", "repos": {}}),
        WorkspaceProject.from_raw({"id": "proj_panel", "name": "Panel", "repos": {}}),
    ]


def test_discovery_prompt_has_bug_guidance_when_scope_bug():
    prompt = build_user_prompt(
        message="coupon applyCoupon returns 'No Details'",
        projects=_projects(), language="en", scope_class="bug",
    )
    assert BUG_LOCALIZATION_GUIDANCE.split("\n")[0] in prompt
    assert "Localize the DEFECT" in prompt
    # The guidance explicitly preserves genuine cross-project bugs.
    assert "producer→consumer" in prompt


def test_discovery_prompt_unchanged_for_feature_task_unknown():
    base = build_user_prompt(
        message="add a unified coupons center",
        projects=_projects(), language="en",
    )
    for sc in ("feature", "task", "unknown", "question", "chat", ""):
        p = build_user_prompt(
            message="add a unified coupons center",
            projects=_projects(), language="en", scope_class=sc,
        )
        assert p == base, f"scope_class={sc!r} must not alter the prompt"
        assert "Localize the DEFECT" not in p


def test_discovery_prompt_scope_class_case_insensitive():
    p = build_user_prompt(
        message="x", projects=_projects(), language="en", scope_class="BUG",
    )
    assert "Localize the DEFECT" in p


# ── spec_gen bug-scope gate + hint ────────────────────────────────────

def test_discovery_is_bug_scope_gate():
    # bug + high confidence → True
    assert _discovery_is_bug_scope(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.75})
    # bug + low confidence → False (never force single-project on a guess)
    assert not _discovery_is_bug_scope(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.2})
    # non-bug scopes → False
    for sc in ("feature", "task", "unknown", "question", ""):
        assert not _discovery_is_bug_scope(
            {"discovery_scope_class": sc, "discovery_scope_confidence": 0.99})
    # absent / garbage → False, never raises
    assert not _discovery_is_bug_scope(None)
    assert not _discovery_is_bug_scope({})
    assert not _discovery_is_bug_scope("not a dict")


def test_bug_scope_hint_present_only_for_confident_bug():
    hint = _build_bug_scope_hint(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.75})
    assert "MINIMAL, TARGETED FIX" in hint
    assert "Hard Rule 7b still" in hint  # doesn't weaken the coverage rule
    # feature / low-confidence / absent → empty (no bias)
    assert _build_bug_scope_hint(
        {"discovery_scope_class": "feature", "discovery_scope_confidence": 0.9}) == ""
    assert _build_bug_scope_hint(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.1}) == ""
    assert _build_bug_scope_hint(None) == ""


# ── snap: bug-scope trims stray non-affected tags (Path B) ────────────

def _spec(todos):
    return {"todos": todos}


def test_snap_bug_trims_stray_panel_tag_the_coupon_case():
    """The reproducer: discovery correctly marked ONLY the backend
    affected, but spec_gen tagged a todo with the Panel too (the coupon
    UI that already exists). scope=bug → the stray Panel tag is trimmed,
    keeping the spec single-project so the multi_project gate can't fire.
    NOTE: discovery named exactly one project here → Path A already
    handles it; this asserts the end state regardless of path."""
    parsed = _spec([
        {"title": "fix applyCoupon", "edit_project_ids": ["proj_api"]},
        {"title": "coupon UI", "edit_project_ids": ["proj_api", "proj_panel"]},
    ])
    disc = {
        "discovery_affected_project_ids": ["proj_api"],
        "discovery_scope_class": "bug",
        "discovery_scope_confidence": 0.75,
    }
    _snap_single_project_todos(parsed, disc)
    pids = {p for t in parsed["todos"] for p in t["edit_project_ids"]}
    assert pids == {"proj_api"}


def test_snap_bug_trims_stray_tag_when_discovery_named_two_projects():
    """Path B: discovery named TWO real projects (api + billing) but a
    todo ALSO tagged a THIRD, non-affected project (panel). scope=bug →
    trim only the stray panel tag; the two genuinely-affected projects
    survive on their todos. This is the case Path A (single-project) can
    NOT reach — it only fires when discovery named exactly one."""
    parsed = _spec([
        {"title": "backend fix", "edit_project_ids": ["proj_api", "proj_panel"]},
        {"title": "billing fix", "edit_project_ids": ["proj_billing"]},
    ])
    disc = {
        "discovery_affected_project_ids": ["proj_api", "proj_billing"],
        "discovery_scope_class": "bug",
        "discovery_scope_confidence": 0.75,
    }
    n = _snap_single_project_todos(parsed, disc)
    assert n == 1
    assert parsed["todos"][0]["edit_project_ids"] == ["proj_api"]  # panel trimmed
    assert parsed["todos"][1]["edit_project_ids"] == ["proj_billing"]


def test_snap_bug_never_empties_a_todo_no_under_scoping():
    """SAFETY: a genuine cross-project bug where a todo names ONLY a
    non-affected project must be LEFT INTACT — trimming it to [] would
    under-scope (drop a project the model believed needed work). The
    downstream coercion/gate weighs it, not this snap."""
    parsed = _spec([
        {"title": "api fix", "edit_project_ids": ["proj_api"]},
        {"title": "sibling-only", "edit_project_ids": ["proj_other"]},
    ])
    disc = {
        "discovery_affected_project_ids": ["proj_api"],
        "discovery_scope_class": "bug",
        "discovery_scope_confidence": 0.75,
    }
    # discovery named exactly one → Path A. Todo 2 names only proj_other
    # (does NOT include proj_api) → Path A leaves it intact.
    _snap_single_project_todos(parsed, disc)
    assert parsed["todos"][1]["edit_project_ids"] == ["proj_other"]


def test_snap_genuine_cross_project_bug_covers_both_sides():
    """A real producer→consumer bug: the fix must change an endpoint the
    backend implements AND the frontend calls. Discovery marked BOTH
    affected; each todo tags its real project. scope=bug must NOT collapse
    this — both projects stay covered (no under-scoping)."""
    parsed = _spec([
        {"title": "backend endpoint", "edit_project_ids": ["proj_api"]},
        {"title": "frontend caller", "edit_project_ids": ["proj_panel"]},
    ])
    disc = {
        "discovery_affected_project_ids": ["proj_api", "proj_panel"],
        "discovery_scope_class": "bug",
        "discovery_scope_confidence": 0.75,
    }
    n = _snap_single_project_todos(parsed, disc)
    assert n == 0  # nothing trimmed — both tags are genuinely affected
    pids = {p for t in parsed["todos"] for p in t["edit_project_ids"]}
    assert pids == {"proj_api", "proj_panel"}


def test_snap_feature_scope_does_not_trigger_path_b():
    """A feature spanning many projects: discovery named 2, a todo tags a
    3rd. Because scope != bug, Path B does NOT run — the broad multi-
    project flow is unchanged (the stray tag is left for the general
    coercion, exactly as before this change)."""
    parsed = _spec([
        {"title": "a", "edit_project_ids": ["proj_api", "proj_extra"]},
        {"title": "b", "edit_project_ids": ["proj_panel"]},
    ])
    disc = {
        "discovery_affected_project_ids": ["proj_api", "proj_panel"],
        "discovery_scope_class": "feature",
        "discovery_scope_confidence": 0.9,
    }
    n = _snap_single_project_todos(parsed, disc)
    assert n == 0
    assert parsed["todos"][0]["edit_project_ids"] == ["proj_api", "proj_extra"]


# ── orchestrator gate: _effective_bug_scope ───────────────────────────

def test_effective_bug_scope_gate():
    def sess(sc, conf):
        return {"data": {"discovery_scope_class": sc,
                         "discovery_scope_confidence": conf}}
    assert _effective_bug_scope(sess("bug", 0.75)) == "bug"
    assert _effective_bug_scope(sess("bug", 0.2)) == ""      # low conf → no bias
    assert _effective_bug_scope(sess("feature", 0.99)) == ""  # not a bug
    assert _effective_bug_scope(sess("unknown", 0.0)) == ""
    assert _effective_bug_scope({"data": {}}) == ""
    assert _effective_bug_scope({}) == ""
    assert _effective_bug_scope(None) == ""


def test_effective_bug_scope_survives_json_string_data():
    import json
    sess = {"data": json.dumps(
        {"discovery_scope_class": "bug", "discovery_scope_confidence": 0.8})}
    assert _effective_bug_scope(sess) == "bug"


# ── End-to-end threading: brain decision → persisted → discovery prompt ─

def test_classify_and_persist_scope_writes_bug_and_flows_to_discovery(monkeypatch):
    """The full chain: a bug-worded message → _classify_and_persist_scope
    persists scope on session.data → _effective_bug_scope reads "bug" →
    a DiscoveryAgent built with that scope emits the localization
    guidance in its prompt. This is the reconnection the change makes."""
    from v2.orchestration import spec_orchestrator as orch

    writes: dict = {}

    def _fake_update(sid, **kwargs):
        writes.update(kwargs)

    monkeypatch.setattr(orch.session_manager, "update", _fake_update)

    session: dict = {"data": {}}
    orch._classify_and_persist_scope(
        "sid123", "the applyCoupon button is broken — returns an error",
        session,
    )

    # Persisted to the DB (session_manager.update) under discovery_* keys.
    assert writes["data"]["discovery_scope_class"] == "bug"
    assert writes["data"]["discovery_scope_confidence"] >= 0.6
    # Mirrored onto the local session dict (so the async discovery job,
    # which reads the same dict, sees it without a DB round-trip).
    assert session["data"]["discovery_scope_class"] == "bug"

    # The orchestrator gate now returns "bug" for this session…
    scope = orch._effective_bug_scope(session)
    assert scope == "bug"

    # …and a DiscoveryAgent built with it carries the localization bias.
    from v2.agents.discovery.agent import DiscoveryAgent
    agent = DiscoveryAgent(
        message="the applyCoupon button is broken",
        projects=[{"id": "proj_api", "name": "v1API", "repos": {}}],
        language="en", scope_class=scope,
    )
    assert agent.scope_class == "bug"
    prompt = build_user_prompt(
        message=agent.message, projects=agent.projects, language=agent.language,
        caller=agent.caller, index_evidence="", scope_class=agent.scope_class,
    )
    assert "Localize the DEFECT" in prompt


def test_classify_and_persist_scope_feature_message_no_bias(monkeypatch):
    """A feature-worded message persists a non-bug scope → the gate
    returns "" → discovery keeps its broad multi-project behavior."""
    from v2.orchestration import spec_orchestrator as orch

    writes: dict = {}
    monkeypatch.setattr(
        orch.session_manager, "update",
        lambda sid, **kw: writes.update(kw))

    session: dict = {"data": {}}
    orch._classify_and_persist_scope(
        "sid456", "add a new unified coupons center with a redesign", session)

    assert writes["data"]["discovery_scope_class"] == "feature"
    assert orch._effective_bug_scope(session) == ""


def test_classify_and_persist_scope_never_raises_on_bad_update(monkeypatch):
    """If the DB write raises, scope classification must degrade to
    no-bias — never break task creation."""
    from v2.orchestration import spec_orchestrator as orch

    def _boom(sid, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(orch.session_manager, "update", _boom)
    session: dict = {"data": {}}
    # Must not raise.
    orch._classify_and_persist_scope("sid789", "something broken", session)
    # No scope persisted onto the local dict → no bias downstream.
    assert orch._effective_bug_scope(session) == ""


def test_discovery_agent_defaults_to_no_scope():
    """Constructing without scope_class keeps today's behavior (empty)."""
    from v2.agents.discovery.agent import DiscoveryAgent
    agent = DiscoveryAgent(
        message="x", projects=[{"id": "p", "name": "P", "repos": {}}],
        language="en",
    )
    assert agent.scope_class == ""


# ── Signal-triggered diagnosis (2026-07-10, coupon spec_e6ced29d) ──────
# The fragile keyword heuristic mislabelled a PERFECT bug report (endpoint
# + pasted response + payload) as "unknown"/"feature", so the whole
# diagnosis + reproduce-verify chain was skipped. A concrete reproducible
# SYMPTOM is now a stronger bug trigger than any keyword.

_COUPON_MSG = (
    'the create coupon endpoint POST /v1/coupon/MC26 with body '
    '{"code":"MC26"} returns {"status":"No Details"} — doesn\'t work'
)


def test_detect_failure_signal_on_concrete_symptom():
    """Endpoint + pasted failure response → a verifiable bug signal, even
    though the message says 'create' (which the keyword heuristic reads as
    a feature)."""
    from v2.orchestration.spec_orchestrator import _detect_failure_signal

    is_bug, sig = _detect_failure_signal(_COUPON_MSG)
    assert is_bug is True
    assert sig.get("endpoint") == "/v1/coupon/MC26"
    # A verifiable signal by the SAME predicate the reproduce-verify gate
    # applies downstream (input anchor + observable failure).
    from v2.reproduce_verify import signal_is_verifiable
    assert signal_is_verifiable(sig) is True


def test_detect_failure_signal_no_concrete_symptom():
    """A plain feature request and a vague 'it's broken' carry NO concrete
    reproducible symptom → not a bug signal (today's behaviour preserved)."""
    from v2.orchestration.spec_orchestrator import _detect_failure_signal

    for msg in (
        "add a new unified coupons center with a redesign",
        "the coupon is broken please fix it",
        "please add caching to GET /api/users",  # endpoint but no failure
    ):
        is_bug, sig = _detect_failure_signal(msg)
        assert is_bug is False, f"{msg!r} must not be a bug signal"


def test_detect_failure_signal_never_raises():
    from v2.orchestration.spec_orchestrator import _detect_failure_signal
    for bad in (None, "", "   ", 123):  # type: ignore[arg-type]
        is_bug, sig = _detect_failure_signal(bad)  # type: ignore[arg-type]
        assert is_bug is False and isinstance(sig, dict)


def test_classify_signal_override_forces_bug_despite_feature_keyword(monkeypatch):
    """THE KEY FIX: a message the keyword heuristic labels 'feature'
    (contains 'create') but which carries a concrete reproducible symptom
    → scope FORCED to 'bug' above the floor + `discovery_failure_signal`
    persisted → the diagnosis + reproduce-verify chain fires."""
    from v2.agents.diagnosis import root_cause_gate_open
    from v2.orchestration import spec_orchestrator as orch
    from v2.reproduce_verify import signal_is_verifiable

    writes: dict = {}
    monkeypatch.setattr(
        orch.session_manager, "update",
        lambda sid, **kw: writes.update(kw))

    # Sanity: the keyword heuristic alone would NOT call this a bug.
    from v2.orchestration.message_classifier import infer_scope_class_heuristic
    assert infer_scope_class_heuristic(_COUPON_MSG) != "bug"

    session: dict = {"data": {}}
    orch._classify_and_persist_scope("sidC", _COUPON_MSG, session)

    d = writes["data"]
    assert d["discovery_scope_class"] == "bug"
    assert d["discovery_scope_confidence"] >= _SCOPE_BUG_FLOOR()
    assert d["discovery_scope_source"] == "signal"
    # The symptom anchor is persisted at arrival so the gate can build a
    # probe (not `probe_none`) even if diagnosis is later skipped.
    assert signal_is_verifiable(d["discovery_failure_signal"]) is True

    # Downstream gates now open on the same session.
    assert orch._effective_bug_scope(session) == "bug"
    assert root_cause_gate_open(session["data"]) is True


def test_classify_no_signal_keeps_heuristic_behavior_bytewise(monkeypatch):
    """No concrete symptom → the signal override does NOT fire; scope,
    confidence and source are exactly what the keyword heuristic produced,
    and NO failure_signal is persisted (today's behaviour byte-for-byte)."""
    from v2.orchestration import spec_orchestrator as orch

    def run(msg):
        writes: dict = {}
        monkeypatch.setattr(
            orch.session_manager, "update",
            lambda sid, **kw: writes.update(kw))
        orch._classify_and_persist_scope("s", msg, {"data": {}})
        return writes["data"]

    feat = run("add a new unified coupons center with a redesign")
    assert feat["discovery_scope_class"] == "feature"
    assert feat["discovery_scope_confidence"] == 0.75
    assert feat["discovery_scope_source"] == "heuristic"
    assert "discovery_failure_signal" not in feat

    # A keyword 'bug' with no concrete anchor stays heuristic (0.75), NOT
    # promoted to the signal confidence, and persists no signal.
    vague = run("the coupon is broken please fix it")
    assert vague["discovery_scope_class"] == "bug"
    assert vague["discovery_scope_confidence"] == 0.75
    assert vague["discovery_scope_source"] == "heuristic"
    assert "discovery_failure_signal" not in vague


def test_signal_override_at_least_as_conservative_as_keyword():
    """The signal path never LOOSENS the bug-bias: its forced confidence
    clears the shared floor (so the gate opens) and its trigger is STRICTER
    than a keyword (requires an input anchor AND an observable failure).
    A keyword like 'broken' alone — with no reproducible anchor — does NOT
    trip the signal override."""
    from v2.orchestration.spec_orchestrator import (
        _SCOPE_SIGNAL_BUG_CONF,
        _detect_failure_signal,
    )
    assert _SCOPE_SIGNAL_BUG_CONF >= _SCOPE_BUG_FLOOR()
    is_bug, _ = _detect_failure_signal("broken error fails not working")
    assert is_bug is False  # keywords without a concrete anchor → no override


def _SCOPE_BUG_FLOOR() -> float:
    from v2.orchestration.spec_orchestrator import _SCOPE_BUG_BIAS_CONF_FLOOR
    return _SCOPE_BUG_BIAS_CONF_FLOOR
