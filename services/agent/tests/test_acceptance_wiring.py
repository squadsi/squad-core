"""Red→green proof for the resurrected per-todo acceptance shadow gate.

Prod defect (0/N todos ever carried `data.acceptance_verdict`): the shadow
acceptance check + the red→green probe fed `criteria_for_todo` the FLATTENED
plain-string `spec.acceptance_criteria` and a non-existent `todo.title`, so the
grader (which needs structured dicts matched by title) always returned []. The
structured dicts actually live on `spec.analysis.acceptance_coverage`, and the
real todo title is `todo.data.title`.

`acceptance_criteria_for_todo` sources both correctly. These tests are RED at
parent (the helper module does not exist) and GREEN at HEAD, and they lock in
the exact prod shapes + the deliberate no-description-fallback matching.
"""
from v2.agents.acceptance_wiring import acceptance_criteria_for_todo
from v2.feature_acceptance import criteria_for_todo


def _spec():
    # Mirrors prod spec_d70647e5aa634d31: structured dicts on
    # analysis.acceptance_coverage, flattened plain strings on acceptance_criteria.
    return {
        "analysis": {
            "acceptance_coverage": [
                {
                    "criterion": "Admins can search users in the New Panel",
                    "covered_by_todo_titles": ["Add user search to Backend v1"],
                },
                {
                    "criterion": "Admins can suspend a user",
                    "covered_by_todo_titles": ["Add suspend action to Backend v1"],
                },
            ],
        },
        "acceptance_criteria": [
            "Admins can search users in the New Panel",
            "Admins can suspend a user",
        ],
    }


def test_helper_binds_structured_criteria_by_data_title():
    spec = _spec()
    todo = {
        "description": "irrelevant free text",
        "data": {"title": "Add user search to Backend v1"},
    }

    # GREEN: the design criterion bound to THIS todo is resolved.
    got = acceptance_criteria_for_todo(spec, todo)
    assert got == ["Admins can search users in the New Panel"], got


def test_old_wiring_was_a_noop():
    """Documents the exact prod bug the helper fixes: the pre-fix call —
    plain-string acceptance_criteria + todo.get('title') — yields nothing."""
    spec = _spec()
    todo = {
        "description": "irrelevant free text",
        "data": {"title": "Add user search to Backend v1"},
    }
    old = criteria_for_todo(
        spec.get("acceptance_criteria") or [],
        todo.get("title") or todo.get("description") or "",
    )
    assert old == [], old


def test_description_is_never_used_for_matching():
    """The description fallback was deliberately dropped (fable revision): a
    long description must not containment-match another todo's short title."""
    spec = _spec()
    # No data.title at all → [] even though description equals a bound title.
    todo = {"description": "Add user search to Backend v1"}
    assert acceptance_criteria_for_todo(spec, todo) == []


def test_unbound_title_returns_empty():
    spec = _spec()
    todo = {"data": {"title": "Some unrelated todo"}}
    assert acceptance_criteria_for_todo(spec, todo) == []


def test_defensive_structured_on_acceptance_criteria():
    """If a path ever carries the structured dicts directly on
    acceptance_criteria (no analysis blob), the helper still resolves them."""
    spec = {
        "acceptance_criteria": [
            {
                "criterion": "Report page loads",
                "covered_by_todo_titles": ["Build report page"],
            },
        ],
    }
    todo = {"data": {"title": "Build report page"}}
    assert acceptance_criteria_for_todo(spec, todo) == ["Report page loads"]


def test_non_dict_inputs_do_not_raise():
    assert acceptance_criteria_for_todo(None, None) == []
    assert acceptance_criteria_for_todo({}, {}) == []
