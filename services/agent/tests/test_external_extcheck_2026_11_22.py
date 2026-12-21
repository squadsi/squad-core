"""sq-extcheck (owner 2026-11-22: «does Squad see Orbit and Atlas correctly?»).

1. A long external-services list is cut, never the RULES (no step / PR in a source repo; a new thing inside a service is
   an owner action) - before, the planner section of Example (15 services) lost its rules at the 4200-char cap.
2. Owner notes keep 600 chars (deployment facts were cut mid-sentence at 300).
3. Journeys: a 5xx / no answer from a route that hands the call to a REGISTERED external service (/orbit/...) is
   "not checkable on the local copy", never a product failure.
"""
from __future__ import annotations

from v2.external_services import registry as xr
from v2.journey import outbound as ob


def _big_doc(n=16):
    doc = xr.empty()
    doc = xr.upsert_owner(doc, "Orbit", {"what": "practice/test engine " + "x" * 400, "aliases": ["مدار"],
                                         "notes": "N" * 700, "source_repo": "acme-org/demo-app"}, by="owner", now=1.0)
    for i in range(n):
        doc = xr.upsert_owner(doc, f"Service{i}", {"what": "some provider " + "y" * 300}, by="owner", now=1.0)
    return doc


def test_rules_survive_a_long_list():
    doc = _big_doc()
    for lim in (xr.MAX_SECTION, 3000):
        sec = xr.section(doc, "زيد على تمارين مدار نوع جديد", limit=lim)
        assert len(sec) <= lim
        assert sec.rstrip().endswith(xr._SRC_RULE)
        assert xr._RULES in sec and xr._CUT in sec
        assert sec.index("- Orbit") < sec.index(xr._CUT)          # the named service comes first, in full


def test_short_list_unchanged():
    doc = xr.upsert_owner(xr.empty(), "Orbit", {"what": "engine"}, by="o", now=1.0)
    sec = xr.section(doc, "مدار")
    assert xr._CUT not in sec and sec.endswith(xr._RULES)


def test_notes_keep_600_chars():
    doc = xr.upsert_owner(xr.empty(), "Orbit", {"what": "engine", "notes": "a" * 590 + "TAIL" + "b" * 100}, by="o",
                          now=1.0)
    assert "TAIL" in xr.detail(xr.find(doc, "Orbit"), doc=doc)


def test_external_reason_path_and_answer():
    names = ("Orbit", "مدار", "Tap Payments")
    step = {"kind": "api", "method": "GET", "path": "/orbit/units/{seed.unit_id}/test", "app": "Super Agent"}
    assert "«Orbit»" in ob.external_reason(step, 502, "", names)
    assert "«Orbit»" in ob.external_reason(step, 0, "", names)
    assert ob.external_reason(step, 404, "", names) == ""          # a 4xx is a real answer
    assert ob.external_reason(step, 200, "", names) == ""
    other = {"kind": "api", "method": "GET", "path": "/v1/progress"}
    assert ob.external_reason(other, 500, "Orbit request failed: timeout", names)
    assert ob.external_reason(other, 500, "خطأ من مدار", names)
    assert ob.external_reason(other, 500, "NullReferenceException", names) == ""
    assert ob.external_reason({"path": "/orbitx/a"}, 500, "", names) == ""   # whole segment only
    assert ob.external_reason(step, 500, "", ()) == ""


def test_unreachable_reason_uses_run_externals(monkeypatch):
    monkeypatch.setattr(ob, "_EXTERNALS", ob.contextvars.ContextVar("t", default=("Orbit",)))
    st = {"kind": "api", "method": "POST", "path": "/orbit/activities/1/attempts"}
    assert "external service «Orbit»" in ob.unreachable_reason(st, 500, "Internal Server Error")
    assert ob.unreachable_reason({"path": "/v1/x"}, 500, "Internal Server Error") == ""
