"""
test_finalize_asset_gate.py — Increment 1 of the compile-gate: static
referenced-asset existence. Reproduces the newpanel #29 NG2008 break (a
component's templateUrl/styleUrl points at a file that was never written).
"""
from __future__ import annotations

import importlib

g = importlib.import_module("v2.finalize_asset_gate")

# The exact decorator shape that broke (missing .html + .scss).
_BROKEN = """
@Component({
  selector: 'app-ticketingsystem',
  templateUrl: './ticketingsystem.component.html',
  styleUrl: './ticketingsystem.component.scss',
})
export class TicketingsystemComponent {}
"""

_OK = """
@Component({
  selector: 'app-ok',
  templateUrl: './ok.component.html',
  styleUrls: ['./ok.component.scss'],
})
export class OkComponent {}
"""


def test_missing_template_and_style_detected():
    present = {"src/app/other.html"}
    miss = g.find_missing_asset_refs(
        "src/app/views/system/ticketingsystem/ticketingsystem.component.ts",
        _BROKEN, lambda p: p in present)
    assert "src/app/views/system/ticketingsystem/ticketingsystem.component.html" in miss
    assert "src/app/views/system/ticketingsystem/ticketingsystem.component.scss" in miss


def test_present_assets_pass():
    present = {
        "src/app/ok.component.html",
        "src/app/ok.component.scss",
    }
    miss = g.find_missing_asset_refs("src/app/ok.component.ts", _OK,
                                     lambda p: p in present)
    assert miss == []


def test_scan_flags_only_broken():
    files = [
        ("src/a/broken.component.ts", _BROKEN),
        ("src/b/ok.component.ts", _OK),
    ]
    present = {"src/b/ok.component.html", "src/b/ok.component.scss"}
    viols = g.scan(files, lambda p: p in present)
    assert len(viols) == 1
    assert viols[0]["file"] == "src/a/broken.component.ts"


def test_inline_template_not_flagged():
    inline = "@Component({ template: '<div>hi</div>', styles: [':host{}'] })"
    assert g.find_missing_asset_refs("x.component.ts", inline, lambda p: False) == []


def test_bare_module_specifier_ignored():
    """Non-relative refs (e.g. a package) are not local assets."""
    src = "@Component({ templateUrl: 'some-lib/x.html' })"
    assert g.find_missing_asset_refs("a/b.component.ts", src, lambda p: False) == []


def test_default_is_enforce_now(monkeypatch):
    m = g.measure([("a.component.ts", _BROKEN)], lambda p: False, spec_id="spec_x")
    assert m is not None and m["state"] == "enforce"


def test_never_raises(monkeypatch):
    assert g.measure(None, lambda p: False) is None
    assert g.scan([("x.ts", None), (None, "y")], lambda p: False) == []
