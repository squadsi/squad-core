"""test_projects_inventory_report — two audiences from ONE data set (R4.5) +
versioned diff."""
from __future__ import annotations

import re

from initiatives import inventory_report as r


def _items():
    return [
        {"key": "k1", "level": "file", "repo": "acmev1", "repo_label": "acmev1",
         "file": "ACA.Services/Services/TamaraGatewayService.cs", "line": 17,
         "providers": ["tamara"], "role": "integration", "relevance": 0.96,
         "health": "working", "health_confidence": 0.8,
         "signals": [{"signal": "git_fresh", "detail": "last commit 2026-10-13 (12 d)"}],
         "evidence": ["class TamaraGateway @17: public class TamaraGateway : ITamara"]},
        {"key": "k2", "level": "file", "repo": "Website", "repo_label": "Website",
         "file": "src/app/views/stripe/stripe-element/stripe-element.component.html",
         "providers": ["stripe"], "role": "checkout_ui", "relevance": 0.76, "health": "dead",
         "health_confidence": 0.8, "signals": [{"signal": "git_stale"},
                                                {"signal": "unreachable"}]},
        {"key": "k3", "level": "file", "repo": "Panel", "repo_label": "Panel",
         "file": "src/app/views/coupons/coupon.component.ts", "providers": [],
         "relevance": 0.11},
        {"key": "k4", "level": "symbol", "repo": "v1API", "file": "MAS.APII/Controllers/API.cs",
         "line": 654, "providers": ["tamara"], "relevance": 0.9},
    ]


def _report(items=None, prev=None):
    items = items or _items()
    conflicts = [{"rule": "multiple_webhook_receivers", "provider": "stripe",
                  "repos": ["acmev1", "sso", "v2"],
                  "places": ["acmev1/FunnelPaymentsController.cs:402", "sso/S.cs:28",
                             "v2/urls.py:433"]}]
    repos = [{"repo_name": "acmev1", "label": "Acme Backend V1", "nodes": 10,
              "last_indexed": "2026-10-24T00:00:00+00:00", "stale_index": False},
             {"repo_name": "Website", "label": "Website", "stale_index": True}]
    s = r.summarize(items, conflicts, 0.5, repos)
    return {"initiative_id": "ini_1", "version": 2, "capability": "Payments",
            "capability_label": "online payments", "repos": repos, "items": items,
            "conflicts": conflicts, "summary": s, "diff": r.diff(prev, items, 0.5),
            "stats": {"jev_calls": 4, "tokens_in": 4000, "tokens_out": 800}}


def test_summary_counts():
    s = _report()["summary"]
    assert s["relevant_files"] == 2 and s["relevant_symbols"] == 1
    assert s["confirmed_by_squad"] == 1 and s["health"] == {"working": 1, "dead": 1}
    assert s["providers"] == ["stripe", "tamara"] and s["stale_repos"] == ["Website"]


def test_plain_has_no_paths_ids_or_numbers():
    txt = r.render_plain(_report(), "en")
    assert "Tamara" in txt and "Stripe" in txt and "Acme Backend V1" in txt
    assert "webhooks" in txt and "nothing gets deleted automatically" in txt
    for bad in (".cs", ".ts", ".html", "/", "ini_1", "0.96", "rel "):
        assert bad not in txt, bad
    ar = r.render_plain(_report(), "ar")
    assert "شغّال" in ar and ".cs" not in ar


def test_technical_appendix_has_file_line_evidence_confidence():
    txt = r.render(_report(), technical=True)
    assert "acmev1/ACA.Services/Services/TamaraGatewayService.cs:17" in txt
    assert "rel 0.96" in txt and "git_fresh" in txt and "multiple_webhook_receivers" in txt
    assert txt.index("stripe-element") < txt.index("TamaraGatewayService")  # dead first
    assert "coupon" not in txt  # below threshold → not in the chat appendix


def test_public_view_audiences():
    rep = _report()
    plain = r.public_view(rep, technical=False)
    assert "items" not in plain and "stats" not in plain
    assert not re.search(r"\.(cs|ts|html)", str(plain))
    tech = r.public_view(rep, technical=True)
    assert len(tech["items"]) == 4 and tech["conflicts"][0]["places"]


def test_diff_between_versions():
    prev = [dict(i) for i in _items()]
    prev[0]["health"] = "partial"
    prev.append({"key": "k9", "level": "file", "repo": "x", "file": "gone.cs", "relevance": 0.9})
    d = _report(prev=prev)["diff"]
    assert d["added"] == 0 and d["removed"] == 1 and d["health_changed"] == 1
    assert d["removed_items"] == ["x/gone.cs"]
    assert _report()["diff"] == {"first_run": True}
    txt = r.render_plain(_report(prev=prev), "en")
    assert "Since last time: 0 new, 1 gone, 1 changed." in txt


def test_components_group_provider_by_app():
    comps = r.components(_items(), 0.5)
    assert {(c["provider"], c["app"], c["health"]) for c in comps} == {
        ("tamara", "acmev1", "working"), ("stripe", "Website", "dead")}


def test_plain_conflict_lines_are_deduplicated_and_clones_counted():
    rep = _report()
    rep["conflicts"] = [{"rule": "multiple_versions", "repos": ["acmev1"], "places": ["a"]},
                        {"rule": "multiple_versions", "repos": ["acmev1"], "places": ["b"]},
                        {"rule": "cloned_code", "repos": ["Studyportal", "b2b"], "files": 14,
                         "places": ["x"]}]
    txt = r.render_plain(rep, "en")
    assert txt.count("Several versions of the same step") == 1
    assert "The same code (14 files) is copied in 2 apps" in txt
