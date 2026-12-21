"""Research validator — truth-not-transcription gates (pure, no DB/network).

Covers each gate (provenance/transcription/authority/freshness/entailment),
cross-check (mirror rejection), the two-part recommendation gate (incl. the AWS
"valid facts + wrong leap" non-sequitur), and code-derived new-vendor detection.
"""
from __future__ import annotations

from v2.research.schema import Finding, ResearchResult
from v2.research.validator import detect_new_vendor, validate

NOW = "2026-06-28"
_AWS = "https://docs.aws.amazon.com/acm/limits.html"
_AWS2 = "https://docs.aws.amazon.com/elasticloadbalancing/listeners.html"
_CF = "https://developers.cloudflare.com/cloudflare-for-saas/"

# entailment fakes
YES = lambda *_: True
NO = lambda *_: False


def _f(id, url, quote, kind, **kw):
    return Finding(id=id, claim=kw.pop("claim", f"claim-{id}"), source_url=url,
                   quote=quote, kind=kind, **kw)


def _res(findings, rec="", from_ids=None, crosses=None):
    return ResearchResult(
        recommended_approach=rec, recommended_from_finding_ids=from_ids or [],
        findings=findings, crosses_threshold=crosses or [])


def _fetched(*pairs):
    return {u: t for u, t in pairs}


# ── per-finding gates ──────────────────────────────────────────────────
def test_clean_best_practice_survives():
    f = _f("a", _AWS, "use SaaS Manager", "best_practice", source_date="2025-06")
    v = validate(_res([f]), _fetched((_AWS, "you should use SaaS Manager for scale")),
                 entail_fn=YES, now_iso=NOW)
    assert [x.id for x in v.findings] == ["a"]


def test_provenance_drop_when_url_not_fetched():
    f = _f("a", _AWS, "x", "best_practice")
    v = validate(_res([f]), _fetched(), entail_fn=YES, now_iso=NOW)
    assert not v.findings and "provenance" in v.dropped[0][1]


def test_transcription_drop_when_quote_absent():
    f = _f("a", _AWS, "NOT ON PAGE", "best_practice")
    v = validate(_res([f]), _fetched((_AWS, "totally different text")),
                 entail_fn=YES, now_iso=NOW)
    assert not v.findings and "transcription" in v.dropped[0][1]


def test_authority_drop_for_limit_off_allowlist():
    bad = "https://stackoverflow.com/a/123"
    f = _f("a", bad, "limit is 25", "limit", source_date="2025-06")
    v = validate(_res([f]), _fetched((bad, "the limit is 25 certs")),
                 entail_fn=YES, now_iso=NOW)
    assert not v.findings and "authority" in v.dropped[0][1]


def test_best_practice_off_allowlist_is_allowed():
    blog = "https://martinfowler.com/x"
    f = _f("a", blog, "prefer keyset", "best_practice")
    v = validate(_res([f]), _fetched((blog, "prefer keyset pagination")),
                 entail_fn=YES, now_iso=NOW)
    assert [x.id for x in v.findings] == ["a"]   # authority gate is limit/constraint only


def test_freshness_drops_stale_limit():
    f = _f("a", _AWS, "limit 25", "limit", source_date="2023-01")  # >18mo
    v = validate(_res([f]), _fetched((_AWS, "the limit 25")), entail_fn=YES, now_iso=NOW)
    assert not v.findings and "freshness" in v.dropped[0][1]


def test_entailment_drop():
    f = _f("a", _AWS, "use SaaS Manager", "best_practice")
    v = validate(_res([f]), _fetched((_AWS, "use SaaS Manager")), entail_fn=NO, now_iso=NOW)
    assert not v.findings and "entailment" in v.dropped[0][1]


# ── cross-check (mirror rejection) ─────────────────────────────────────
def test_single_source_limit_dropped():
    f = _f("a", _AWS, "limit 25", "limit", source_date="2025-06")
    v = validate(_res([f]), _fetched((_AWS, "limit 25")), entail_fn=YES, now_iso=NOW)
    assert not v.findings and "cross-check" in v.dropped[0][1]


def test_two_independent_sources_corroborate():
    a = _f("a", _AWS, "default is 25 certs", "limit", source_date="2025-06")
    b = _f("b", "https://learn.microsoft.com/x", "default quota is 25 certificates",
           "limit", source_date="2025-05")
    v = validate(_res([a, b]),
                 _fetched((_AWS, "default is 25 certs"),
                          ("https://learn.microsoft.com/x", "default quota is 25 certificates")),
                 entail_fn=YES, now_iso=NOW)
    assert {x.id for x in v.findings} == {"a", "b"}


def test_mirror_same_quote_does_not_corroborate():
    # two distinct hosts but near-duplicate quotes ⇒ still a mirror ⇒ no corroboration
    a = _f("a", _AWS, "the default limit is 25 certificates per balancer", "limit",
           source_date="2025-06")
    b = _f("b", "https://learn.microsoft.com/x",
           "the default limit is 25 certificates per balancer", "limit", source_date="2025-06")
    v = validate(_res([a, b]),
                 _fetched((_AWS, "the default limit is 25 certificates per balancer"),
                          ("https://learn.microsoft.com/x",
                           "the default limit is 25 certificates per balancer")),
                 entail_fn=YES, now_iso=NOW)
    assert not v.findings   # both dropped: mirrors don't corroborate


# ── recommendation gate ────────────────────────────────────────────────
def test_recommendation_valid_when_corroborated_bp_and_entailed():
    a = _f("a", _AWS, "SaaS Manager issues on-demand certs", "best_practice",
           source_date="2025-06")
    b = _f("b", "https://learn.microsoft.com/x", "managed cert issuance scales", "best_practice",
           source_date="2025-06")
    v = validate(_res([a, b], rec="Use AWS CloudFront SaaS Manager", from_ids=["a", "b"]),
                 _fetched((_AWS, "SaaS Manager issues on-demand certs"),
                          ("https://learn.microsoft.com/x", "managed cert issuance scales")),
                 entail_fn=YES, now_iso=NOW, repo_hosts=["aws.amazon.com"])
    assert v.recommendation_valid and v.recommended_approach == "Use AWS CloudFront SaaS Manager"
    assert "new_vendor" not in v.crosses_threshold   # CloudFront is in-stack (AWS)


def test_aws_non_sequitur_fails_closed():
    # The motivating failure: real, corroborated ACM-quota facts → WRONG "shard ALB" leap.
    a = _f("a", _AWS, "default is 25 certs, raisable via Service Quotas", "limit",
           source_date="2025-06", claim="ACM default cert quota is 25, raisable")
    b = _f("b", "https://learn.microsoft.com/x", "quota of 25 certificates by default", "limit",
           source_date="2025-06", claim="cert quota default 25")
    # facts entail their quotes (per-finding YES) but the LEAP to sharding is NOT entailed.
    def entail(support, claim):
        return "shard" not in claim.lower()   # reject the recommendation leap only
    v = validate(_res([a, b], rec="Therefore shard ALB listeners across accounts",
                       from_ids=["a", "b"]),
                 _fetched((_AWS, "default is 25 certs, raisable via Service Quotas"),
                          ("https://learn.microsoft.com/x", "quota of 25 certificates by default")),
                 entail_fn=entail, now_iso=NOW)
    assert v.findings                       # the FACTS survive
    assert not v.recommendation_valid       # the LEAP is rejected
    assert v.recommended_approach is None and v.must_ask is True


def test_recommendation_invalid_when_no_best_practice_cited():
    a = _f("a", _AWS, "limit 25", "limit", source_date="2025-06")
    b = _f("b", "https://learn.microsoft.com/x", "quota 25 default", "limit", source_date="2025-06")
    v = validate(_res([a, b], rec="do X", from_ids=["a", "b"]),
                 _fetched((_AWS, "limit 25"),
                          ("https://learn.microsoft.com/x", "quota 25 default")),
                 entail_fn=YES, now_iso=NOW)
    assert not v.recommendation_valid and v.must_ask   # no best_practice anchor


# ── new-vendor / threshold detection ───────────────────────────────────
def test_new_vendor_from_prose_forces_ask():
    a = _f("a", _CF, "Cloudflare for SaaS handles thousands of hostnames", "best_practice",
           source_date="2025-06")
    b = _f("b", "https://docs.aws.amazon.com/y", "managed issuance", "best_practice",
           source_date="2025-06")
    v = validate(_res([a, b], rec="Adopt Cloudflare for SaaS", from_ids=["a", "b"]),
                 _fetched((_CF, "Cloudflare for SaaS handles thousands of hostnames"),
                          ("https://docs.aws.amazon.com/y", "managed issuance")),
                 entail_fn=YES, now_iso=NOW, repo_hosts=["aws.amazon.com"])
    assert "new_vendor" in v.crosses_threshold and v.must_ask


def test_detect_new_vendor_units():
    cf = _f("a", _CF, "q", "best_practice")
    assert "new_vendor" in detect_new_vendor("use Cloudflare", [cf], ["aws.amazon.com"])
    assert "security_boundary" in detect_new_vendor(
        "move TLS termination to the edge", [], [])
    # in-stack host + no vendor prose ⇒ no flag
    aws = _f("a", _AWS, "q", "best_practice")
    assert detect_new_vendor("raise the AWS quota", [aws], ["aws.amazon.com"]) == set()
