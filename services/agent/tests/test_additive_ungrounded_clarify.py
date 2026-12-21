"""2026-10-15 — stop the ungrounded-clarify "locate it" question on ADDITIVE requests.

Example clar_8aa9d500 (Slack): request = "في لوحة التحكم فقط في بطاقة المدرب نريد
اضافة حقل جديد هو اسم المدرب بالانجليزي" ("in the control panel, trainer card, ADD
a new English-name field"). Crystal clear + net-new. Discovery couldn't ground it
in code — BECAUSE THE FIELD DOESN'T EXIST YET — so the ungrounded-clarify
fallback (#564) fired and asked the customer "which page/screen/diploma?" instead
of building it. For an additive request, under-grounding is EXPECTED; the net-new
scaffold path (#610-#612) builds it. So the gate must NOT synthesise the "locate
it" fallback when the request is additive.
"""
from __future__ import annotations

import os

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_real_example_request_is_detected_additive():
    # the detector (module imports only os+re) must fire on the real request, so
    # the gate's `not _is_additive` suppresses the "locate it" fallback.
    import importlib.util
    p = os.path.join(_AGENT_DIR, "v2", "agents", "planning", "additive_todo.py")
    s = importlib.util.spec_from_file_location("additive_todo", p)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    assert m.is_additive_todo(
        "في لوحة التحكم فقط في بطاقة المدرب نريد اضافة حقل جديد هو اسم المدرب بالانجليزي"
    ) is True
    # a genuine modify/fix request still clarifies (not suppressed)
    assert m.is_additive_todo("صلّح الباگ في تصدير الشهادة") is False
