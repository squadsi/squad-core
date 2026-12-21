"""test_honesty_static — the static honesty ratchet (harvest W1a).

Idea harvested from ruvnet/ruflo's "honesty tests" genre: a fabricated metric
is the cheapest lie a pipeline tells. A hardcoded `confidence = 0.95` or a
`{"quality_score": 0.87}` presented to a customer LOOKS measured and is not.
This AST scan blocks new ones from entering the surfaces where customer-facing
numbers are assembled — dependency-free (no imports of the app), so it runs in
the fast blocking `unit` job.

WHAT IT FLAGS (over ``v2/orchestration/``, ``v2/spec.py``, ``cost/``):
  * a numeric literal (≠ 0 / 0.0) bound to a ``confidence|quality|score`` name
    — assignment target, attribute, annotated assign, dict string-key, or kwarg;
  * randomness (``random.*``) bound to such a name — a metric must never be
    rolled from dice.
Honest fallbacks are explicitly allowed: the plan's rule is "fallback metric
values must be 0/None", so 0 / 0.0 never trip.

WHAT IT DOES NOT FLAG (principled, evidence-backed exemptions):
  * threshold / config constants (ALL_CAPS names, or names carrying
    MIN/MAX/THRESHOLD/RATIO/FLOOR/CEIL/CUTOFF/LIMIT/WEIGHT/DEFAULT) — a knob
    that gates a decision is not a reported metric (e.g. ``MIN_CONFIDENCE``);
  * the message classifier's ``ClassificationResult(confidence=…)`` — that
    number is an INTERNAL project-routing signal (consumed by ``if confidence
    >= x`` and structlog, never surfaced to a customer), verified 2026-07-04.

The BASELINE below grandfathers any *known* residual customer-facing offender
(≤5, each carrying an ``issue`` ref so amnesty is tracked, not permanent). It
is empty today because the customer-facing surfaces are clean — the ratchet's
job is to keep them that way. That the scan is not vacuous is proved by the
positive controls below (it flags synthetic offenders) and the negative
controls (it leaves honest fallbacks / thresholds / routing signals alone).
"""
from __future__ import annotations

import ast
import pathlib
import re

import pytest

pytestmark = pytest.mark.unit

AGENT = pathlib.Path(__file__).resolve().parent.parent  # services/agent
TARGETS = ("v2/orchestration", "v2/spec.py", "cost")

_METRIC_WORDS = {"confidence", "quality", "score"}
_THRESHOLD_WORDS = {
    "min", "max", "threshold", "ratio", "floor", "ceil", "cutoff",
    "limit", "weight", "default", "cap",
}
_RANDOM_FUNCS = {
    "random", "uniform", "randint", "randrange", "gauss", "choice",
    "normalvariate", "betavariate", "rand", "random_sample",
}
# Internal signals whose numeric confidence is routing, not a customer metric.
_EXEMPT_CONSTRUCTORS = {"ClassificationResult"}
_SAFE_NUMERIC = {0, 0.0}  # honest fallbacks (plan: "must be 0/None")

# Grandfathered customer-facing offenders. Keep ≤5; each MUST carry an issue
# ref. Match is by (file suffix, name). Empty = the surfaces are clean today.
BASELINE: list[dict] = []


# ── identifier analysis ──────────────────────────────────────────────────

def _words(ident: str) -> set[str]:
    """Snake + camel case → lowercase word set. 'qualityScore' → {quality,score}."""
    parts = re.split(r"[^A-Za-z0-9]+", ident)
    out: set[str] = set()
    for p in parts:
        for w in re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z]+", p):
            out.add(w.lower())
    return out


def _is_metric_name(ident: str | None) -> bool:
    if not ident or ident.lower() in {"underscore", "underscored", "underscores"}:
        return False
    return bool(_words(ident) & _METRIC_WORDS)


def _is_threshold_name(ident: str | None) -> bool:
    if not ident:
        return False
    if len(ident) >= 2 and ident.isupper() and any(c.isalpha() for c in ident):
        return True
    return bool(_words(ident) & _THRESHOLD_WORDS)


def _numeric(node: ast.AST):
    """The literal value if node is a real int/float constant, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return node.value
    # unary minus on a literal (e.g. -1.0)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) \
            and isinstance(node.operand, ast.Constant) \
            and isinstance(node.operand.value, (int, float)) \
            and not isinstance(node.operand.value, bool):
        return -node.operand.value
    return None


def _is_random_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Attribute) and f.attr in _RANDOM_FUNCS:
        return True
    if isinstance(f, ast.Name) and f.id in _RANDOM_FUNCS:
        return True
    return False


# ── the scan ─────────────────────────────────────────────────────────────

def _scan_source(src: str, filename: str) -> list[dict]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    v: list[dict] = []

    def record(name: str, lineno: int, kind: str, detail: str):
        v.append({"file": filename, "name": name, "line": lineno,
                  "kind": kind, "detail": detail})

    def consider(name: str | None, value: ast.AST, lineno: int):
        if not _is_metric_name(name) or _is_threshold_name(name):
            return
        num = _numeric(value)
        if num is not None and num not in _SAFE_NUMERIC:
            record(name, lineno, "hardcoded_metric", f"{name} = {num}")
        elif _is_random_call(value):
            record(name, lineno, "random_metric", f"{name} = <random>")

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                nm = tgt.id if isinstance(tgt, ast.Name) else (
                    tgt.attr if isinstance(tgt, ast.Attribute) else None)
                consider(nm, node.value, node.lineno)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            t = node.target
            nm = t.id if isinstance(t, ast.Name) else (
                t.attr if isinstance(t, ast.Attribute) else None)
            consider(nm, node.value, node.lineno)
        elif isinstance(node, ast.Dict):
            for k, val in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    consider(k.value, val, getattr(val, "lineno", node.lineno))
        elif isinstance(node, ast.Call):
            ctor = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else None)
            if ctor in _EXEMPT_CONSTRUCTORS:
                continue
            for kw in node.keywords:
                if kw.arg:
                    consider(kw.arg, kw.value, getattr(kw.value, "lineno", node.lineno))
    return v


def _target_files():
    for t in TARGETS:
        p = AGENT / t
        if p.is_file():
            yield p
        elif p.is_dir():
            for f in sorted(p.rglob("*.py")):
                if "__pycache__" in f.parts or f.name.startswith("test_"):
                    continue
                yield f


def _scan_tree() -> list[dict]:
    out: list[dict] = []
    for f in _target_files():
        out.extend(_scan_source(f.read_text(encoding="utf-8"),
                                str(f.relative_to(AGENT))))
    return out


def _is_baselined(hit: dict) -> bool:
    return any(hit["file"].endswith(b["file"]) and hit["name"] == b["name"]
               for b in BASELINE)


# ── the ratchet ──────────────────────────────────────────────────────────

def test_no_new_fabricated_metrics():
    """No hardcoded / random confidence·quality·score in customer-facing
    surfaces beyond the tracked baseline."""
    new = [h for h in _scan_tree() if not _is_baselined(h)]
    assert not new, (
        "FABRICATED METRIC(S) in a customer-facing surface — make it a real "
        "measurement, use 0/None as the honest fallback, or (if truly legit) "
        "add a tracked BASELINE entry with an issue ref:\n  "
        + "\n  ".join(f"{h['file']}:{h['line']}  {h['kind']}  {h['detail']}"
                      for h in new)
    )


def test_baseline_is_small_tracked_and_live():
    assert len(BASELINE) <= 5, "grandfather baseline must stay ≤5 — fix debt, don't grow amnesty"
    current = _scan_tree()
    for b in BASELINE:
        assert re.fullmatch(r"#\d+", b.get("issue", "")), (
            f"baseline entry {b!r} needs an issue ref like '#123'"
        )
        assert b.get("reason"), f"baseline entry {b!r} needs a reason"
        assert any(h["file"].endswith(b["file"]) and h["name"] == b["name"]
                   for h in current), (
            f"stale baseline entry {b!r} — the offender is gone; delete the entry"
        )


# ── positive controls: the scanner really bites ──────────────────────────

def test_flags_hardcoded_confidence():
    hits = _scan_source("result = {'confidence': 0.95}\n", "fake.py")
    assert any(h["kind"] == "hardcoded_metric" for h in hits)


def test_flags_hardcoded_quality_score_assignment():
    hits = _scan_source("quality_score = 0.87\n", "fake.py")
    assert hits and hits[0]["kind"] == "hardcoded_metric"


def test_flags_kwarg_and_attribute_metrics():
    assert _scan_source("report(score=0.8)\n", "fake.py")
    assert _scan_source("self.quality = 0.6\n", "fake.py")


def test_flags_randomness_in_metric():
    hits = _scan_source("import random\nconfidence = random.uniform(0.7, 0.9)\n", "fake.py")
    assert any(h["kind"] == "random_metric" for h in hits)


# ── negative controls: honest code is left alone ─────────────────────────

def test_allows_zero_and_none_fallbacks():
    assert _scan_source("confidence = 0.0\nscore = 0\nquality = None\n", "fake.py") == []


def test_ignores_threshold_constants():
    src = "MIN_CONFIDENCE = 0.4\nSCORE_THRESHOLD = 0.7\nmax_quality = 0.9\n"
    assert _scan_source(src, "fake.py") == []


def test_ignores_internal_classification_result():
    src = "ClassificationResult(project_id='p', confidence=0.95, reasoning='x')\n"
    assert _scan_source(src, "fake.py") == []


def test_non_metric_numbers_untouched():
    assert _scan_source("timeout = 0.95\nretries = 3\nunderscore = 0.5\n", "fake.py") == []


# ── the ⊆-baseline mechanism itself works ────────────────────────────────

def test_baseline_covers_only_its_entry():
    global BASELINE
    saved = BASELINE
    try:
        BASELINE = [{"file": "fake.py", "name": "confidence",
                     "issue": "#123", "reason": "unit-test fixture"}]
        covered = {"file": "x/fake.py", "name": "confidence", "line": 1,
                   "kind": "hardcoded_metric", "detail": ""}
        uncovered = {"file": "x/fake.py", "name": "score", "line": 2,
                     "kind": "hardcoded_metric", "detail": ""}
        assert _is_baselined(covered) and not _is_baselined(uncovered)
    finally:
        BASELINE = saved
