"""sq-e2e-followalong r13 (acmeapp#135 f27 on ed3cd739): the visitor ui step named the thank-you step's new
control by its visible label — {"رجوع للأكاديمية": ["back to academy", "button"]} — and the control check searched the
hints only (English words on an Arabic page + the generic word "button"), never the key, so the rendered
<app-button><button>رجوع للأكاديمية</button></app-button> was reported "no control". Reproduced in headless chromium
on a copy of the thank-you pane markup (before: no rendered control; after: action «رجوع للأكاديمية» (button)).
journey-label-field (default on)."""
import pathlib

from v2.journey import walk


def test_label_key_is_searched_first_and_generic_hints_dropped():
    out = walk.browser_fields({"رجوع للأكاديمية": ["back to academy", "button"]})
    assert out == {"رجوع للأكاديمية": ["رجوع للأكاديمية", "back to academy"]}
    assert walk.browser_fields({"Back to academy": ["Link"]}) == {"Back to academy": ["Back to academy"]}


def test_body_field_names_unchanged():
    assert walk.browser_fields({"email": ["Email"], "backToAcademy": ["رجوع"]}) == \
        {"email": ["Email"], "backToAcademy": ["رجوع"]}
    assert walk.browser_fields({"title": None}) == {"title": []}
    assert walk.browser_fields({"x": ["زر"]}) == {"x": []}


def _make_ctx(browser):
    return walk.Ctx(api_url="http://x", front_url="http://h", browser=browser, storage=[{"key": "t", "value": "v"}])


def test_browser_js_folds_arabic_and_vendor_in_sync():
    here = pathlib.Path(__file__).resolve().parents[1]
    vend = (here / "v2/journey/journey_flow.vendor").read_text()
    assert "arg.__sqj" in vend and "\\u0671" in vend and '"fold": bool(req.get("fold"))' in vend
    br = here.parent / "browser" / "journey_flow.py"
    if br.exists():
        assert br.read_text() == vend
        assert "fold: bool = False" in (here.parent / "browser" / "server.py").read_text()
