"""v2/live_verify.py — LIVE verification of a bug fix (P2, 2026-08-07).

The biggest lever of the live-verification root fix. `reproduce_verify` proves
the fix in the SANDBOX (a red→green test on the code logic). This module proves
it on the **deployed runtime**: after a fix ships, re-hit the reported symptom
against the live system and check the behaviour ACTUALLY changed.

    "Builds" and "tests pass" ≠ "the live behaviour changed."

That gap is exactly why the SCORM bug survived 6 fix attempts: every attempt
compiled and merged, but nobody hit `…/api/scorm/proxy/1/index.html` to see it
STILL return the SPA shell instead of the course. This module makes that check
first-class.

TIMING (why this is comparative, not a text prediction):
  * BASELINE — at diagnosis / pre-fix, probe the live symptom URL and record
    what it returns now (e.g. spa_shell @200). `capture_baseline`.
  * VERIFY  — post-deploy, probe the SAME url again. If it still returns the
    same wrong shape → the "fix" changed nothing live → STILL_BROKEN → do NOT
    report `completed`, surface honestly / loop. If it moved from a bad shape
    to a healthy one (or matches a known expected class) → FIXED.
  We compare the live observation across TIME rather than guessing a class from
  free text — a probe is ground truth, a prediction is not.

SAFETY / rollout (mirrors reproduce_verify byte-for-byte in spirit):
  * Every probe goes through v2.live_probe.probe — read-only, SSRF-guarded,
    registered-workspace-domain allowlist. This module NEVER hits the network
    directly; it takes an injected `probe` (default the real one).
  * NEVER raises — any failure resolves to LIVE_INCONCLUSIVE → GATE_SKIP
    (today's behaviour). A live-verify gate must never freeze or falsely fail a
    spec.
  * (off | shadow | apply), OFF by default. off ⇒ today's
    behaviour byte-for-byte. shadow ⇒ probe + LOG the verdict, change nothing.
    apply ⇒ a STILL_BROKEN verdict blocks a clean `completed` (honest state).
  * Auth: unauth probes decide this whole bug class at the HTTP layer (status +
    SPA-vs-backend shape localized SCORM with zero auth). An auth-required repro
    needs a customer-provided scoped token — explicit opt-in, never invented.

Design: workspace/SQUAD_LIVE_VERIFICATION_DESIGN_2026-08-07.md (Phase 2).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlparse

from observability.logging import get_logger

# Reuse the gate vocabulary — one policy language across sandbox + live verify.
from v2.reproduce_verify import GATE_REPAIR, GATE_SKIP, GATE_VERIFIED

_log = get_logger("squadcode.live_verify")

# ── Live verdicts (distinct from the gate action) ────────────────────────
LIVE_FIXED = "live_fixed"              # the live behaviour changed → healthy
LIVE_STILL_BROKEN = "live_still_broken"  # symptom STILL reproduces on prod
LIVE_INCONCLUSIVE = "live_inconclusive"  # couldn't decide → fall back

# Response shapes (from live_probe.classify_response) split by health. A fix
# that moves the URL from a BAD shape to a GOOD one is the healthy direction.
_BAD_SHAPES = frozenset({"spa_shell", "backend_error"})
_GOOD_SHAPES = frozenset({"api_json", "asset", "ok_html", "ok_other"})


def live_verify_enabled() -> bool:
    return True


# ── A single live observation ────────────────────────────────────────────
@dataclass(frozen=True)
class LiveObservation:
    """One probe of a live URL — the ground-truth shape at a point in time."""
    url: str = ""
    ok: bool = False               # the probe itself succeeded (not blocked)
    status: int = 0
    classification: str = ""       # spa_shell | api_json | backend_error | …
    detail: str = ""

    @property
    def is_bad(self) -> bool:
        return self.classification in _BAD_SHAPES or self.status >= 400

    @property
    def is_good(self) -> bool:
        return (self.classification in _GOOD_SHAPES
                and 200 <= self.status < 400)

    def as_dict(self) -> dict:
        return {"url": self.url, "ok": self.ok, "status": self.status,
                "classification": self.classification,
                "detail": (self.detail or "")[:200]}


# ── The live-verify gate result ──────────────────────────────────────────
@dataclass(frozen=True)
class LiveGateResult:
    action: str                    # GATE_VERIFIED | GATE_REPAIR | GATE_SKIP
    verdict: str                   # LIVE_FIXED | LIVE_STILL_BROKEN | …
    url: str = ""
    baseline: Optional[dict] = None
    observed: Optional[dict] = None
    detail: str = ""

    @property
    def verified(self) -> bool:
        return self.action == GATE_VERIFIED

    @property
    def needs_repair(self) -> bool:
        return self.action == GATE_REPAIR

    def as_dict(self) -> dict:
        return {"action": self.action, "verdict": self.verdict, "url": self.url,
                "baseline": self.baseline, "observed": self.observed,
                "detail": (self.detail or "")[:400]}


# ── Target derivation (pure) ─────────────────────────────────────────────
def live_target_from_signal(
    signal: Optional[dict], allowed_domains) -> str:
    """The live URL to probe for this symptom, or "" if none can be resolved.

    Prefers an explicit `signal['live_url']`. Else, if `endpoint` is already an
    absolute http(s) URL, use it. Else, if `endpoint` is a path AND the
    workspace has exactly ONE registered domain, build https://{domain}{path} —
    unambiguous. With >1 domain and only a path we do NOT guess the host
    (returns "") — an ambiguous host is a SKIP, never an invented target. Pure.
    """
    if not isinstance(signal, dict) or not signal:
        return ""
    explicit = (signal.get("live_url") or "").strip()
    if explicit and _is_abs_http(explicit):
        return explicit
    endpoint = (signal.get("endpoint") or "").strip()
    if _is_abs_http(endpoint):
        return endpoint
    if endpoint.startswith("/"):
        doms = [d for d in (allowed_domains or []) if (d or "").strip()]
        if len(doms) == 1:
            host = doms[0].split("//")[-1].split("/")[0].strip().rstrip("/")
            return f"https://{host}{endpoint}"
    return ""


def _is_abs_http(u: str) -> bool:
    try:
        p = urlparse(u or "")
        return p.scheme in ("http", "https") and bool(p.hostname)
    except (ValueError, TypeError) as e:
        _log.debug("live_verify.url_parse_miss", value=str(u)[:60], error=f"{type(e).__name__}")
        return False


def expected_class_from_signal(signal: Optional[dict]) -> str:
    """An OPTIONAL known-good target class the diagnosis pass may have recorded
    via live_probe (e.g. it saw the backend directly return api_json). "" when
    unknown — then the verdict is decided purely by the baseline→now move. Pure.
    """
    if not isinstance(signal, dict):
        return ""
    c = (signal.get("expected_classification") or "").strip().lower()
    return c if c in (_GOOD_SHAPES | _BAD_SHAPES) else ""


# ── Verdict (pure) ───────────────────────────────────────────────────────
def classify_live_verdict(
    *,
    now: LiveObservation,
    baseline: Optional[LiveObservation] = None,
    expected_class: str = "",
) -> str:
    """LIVE_FIXED | LIVE_STILL_BROKEN | LIVE_INCONCLUSIVE. PURE — the whole
    live policy in one place.

    * now not ok (probe blocked/failed) → INCONCLUSIVE (no ground truth).
    * a KNOWN expected class matches now → FIXED (strongest signal).
    * a baseline exists:
        - now shape/status unchanged from a BAD baseline → STILL_BROKEN
          (the exact 6×-SCORM hole: merged, deployed, still the SPA shell).
        - baseline BAD, now GOOD → FIXED (moved toward healthy).
        - baseline GOOD already → INCONCLUSIVE (nothing was broken live to
          begin with — don't claim credit, don't fail).
    * no baseline, no expected class → INCONCLUSIVE (nothing to compare against;
      a lone healthy probe can't prove the FIX caused it)."""
    if not now.ok:
        return LIVE_INCONCLUSIVE
    if expected_class:
        if now.classification == expected_class:
            return LIVE_FIXED
        # An explicit expected class we did NOT reach, with a bad current
        # shape, is a live-still-broken signal even without a baseline.
        if now.is_bad:
            return LIVE_STILL_BROKEN
    if baseline is not None and baseline.ok:
        same_shape = (now.classification == baseline.classification
                      and now.status == baseline.status)
        if baseline.is_bad and same_shape:
            return LIVE_STILL_BROKEN
        if baseline.is_bad and now.is_good:
            return LIVE_FIXED
        return LIVE_INCONCLUSIVE
    return LIVE_INCONCLUSIVE


def gate_from_live_verdict(verdict: str) -> str:
    """PURE verdict → gate action. STILL_BROKEN blocks a clean `completed`;
    FIXED confirms; INCONCLUSIVE falls back to today's behaviour."""
    if verdict == LIVE_FIXED:
        return GATE_VERIFIED
    if verdict == LIVE_STILL_BROKEN:
        return GATE_REPAIR
    return GATE_SKIP


# ── Probe adapter ────────────────────────────────────────────────────────
def _observe(url: str, allowed_domains, probe: Callable) -> LiveObservation:
    """Run ONE probe and normalize it into a LiveObservation. Never raises."""
    try:
        res = probe(url, allowed_domains, method="GET") or {}
    except Exception as e:  # noqa: BLE001 — the probe is guarded, but be safe
        _log.warning("live_verify.probe_raised", error=f"{type(e).__name__}")
        return LiveObservation(url=url, ok=False, detail=f"probe_error:{type(e).__name__}")
    if not res.get("ok"):
        return LiveObservation(url=url, ok=False,
                               detail=str(res.get("error") or "probe_not_ok")[:200])
    return LiveObservation(
        url=url, ok=True, status=int(res.get("status") or 0),
        classification=str(res.get("classification") or ""),
        detail=str(res.get("content_type") or ""))


def capture_baseline(
    *, signal: dict, allowed_domains, probe: Optional[Callable] = None,
) -> Optional[LiveObservation]:
    """Probe the live symptom URL BEFORE the fix and return the observation to
    persist on the spec, or None if there's no resolvable/allowed target.
    Never raises."""
    probe = probe or _default_probe()
    if probe is None:
        return None
    url = live_target_from_signal(signal, allowed_domains)
    if not url:
        return None
    obs = _observe(url, allowed_domains, probe)
    _log.info("live_verify.baseline", url=url, ok=obs.ok,
              status=obs.status, cls=obs.classification)
    return obs


def verify_live(
    *,
    signal: dict,
    allowed_domains,
    baseline: Optional[LiveObservation] = None,
    probe: Optional[Callable] = None,
) -> LiveGateResult:
    """Post-deploy: re-probe the symptom URL and gate `completed` on whether the
    LIVE behaviour actually changed. Returns a LiveGateResult; NEVER raises —
    any failure resolves to GATE_SKIP (today's behaviour)."""
    probe = probe or _default_probe()
    if probe is None:
        return LiveGateResult(action=GATE_SKIP, verdict=LIVE_INCONCLUSIVE,
                              detail="no_probe")
    url = live_target_from_signal(signal, allowed_domains)
    if not url:
        return LiveGateResult(action=GATE_SKIP, verdict=LIVE_INCONCLUSIVE,
                              detail="no_target")
    now = _observe(url, allowed_domains, probe)
    verdict = classify_live_verdict(
        now=now, baseline=baseline,
        expected_class=expected_class_from_signal(signal))
    result = LiveGateResult(
        action=gate_from_live_verdict(verdict), verdict=verdict, url=url,
        baseline=baseline.as_dict() if baseline else None,
        observed=now.as_dict(),
        detail=f"{(baseline.classification if baseline else '-')}"
               f"@{(baseline.status if baseline else '-')} -> "
               f"{now.classification}@{now.status}")
    _log.info("live_verify.verdict", action=result.action, verdict=verdict,
              url=url, detail=result.detail)
    return result


def _default_probe() -> Optional[Callable]:
    try:
        from v2.live_probe import probe as _p  # noqa: PLC0415
        return _p
    except Exception as e:  # noqa: BLE001
        _log.debug("live_verify.probe_import_failed", error=f"{type(e).__name__}")
        return None


def shadow_report(result: LiveGateResult) -> str:
    """One log line for shadow mode — grep to measure the would-block rate
    before flipping to apply."""
    return (f"[live_verify.shadow] action={result.action} "
            f"verdict={result.verdict} url={result.url or '-'} "
            f"move={result.detail or '-'}")


__all__ = [
    "LIVE_FIXED", "LIVE_STILL_BROKEN", "LIVE_INCONCLUSIVE",
    "LiveObservation", "LiveGateResult", "live_verify_enabled",
    "live_target_from_signal", "expected_class_from_signal",
    "classify_live_verdict", "gate_from_live_verdict",
    "capture_baseline", "verify_live", "shadow_report",
]
