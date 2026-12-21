"""Scope Contract — explicit-scope detection for the spec pipeline.

WHY THIS EXISTS
---------------
Incident 2026-06-24: a backend-only task ("3 bundle endpoints") fanned out to
4–5 projects, burned 1.14M input tokens, and the user's explicit reply
"I only want the endpoints !" was overridden by the add-only cross-project
audit. Root cause: the pipeline has no structured notion of "the user has
explicitly narrowed scope" — narrowing lived only as prose the audit re-inferred
(and truncated) away.

This module is the deterministic-first half of Phase 1: it turns a user message
+ the workspace project catalog into a structured ScopeContract that later
stages (discovery affects→role mapping, cross-project audit, URL-coverage gate)
treat as a HARD signal. No LLM call here — pure, cheap, testable. The intent
router folds this in; the LLM is only consulted for genuine ambiguity (handled
by the caller, not here).

INVARIANT consumers must honor: when `lock_source == USER_EXPLICIT`, a stage may
NOT silently add a project outside `locked_project_ids` — it must raise a
clarifying question instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum


class ScopeLockKind(str, Enum):
    NONE = "none"                 # no explicit narrowing detected
    EXPLICIT_NARROW = "explicit"  # user explicitly narrowed (only/just/exclude)


class LockSource(str, Enum):
    NONE = "none"
    INFERRED = "inferred"          # heuristic guess; soft
    USER_EXPLICIT = "user_explicit"  # user said it in words; HARD


class Surface(str, Enum):
    BACKEND = "backend"
    FRONTEND = "frontend"
    ADMIN = "admin"
    UNKNOWN = "unknown"


@dataclass
class ScopeContract:
    """Structured scope, threaded intake → discovery → audit → url-coverage."""
    lock_kind: ScopeLockKind = ScopeLockKind.NONE
    lock_source: LockSource = LockSource.NONE
    locked_project_ids: set[str] = field(default_factory=set)
    # Surfaces the user mentioned as CONTEXT (where data is shown/configured)
    # but did NOT ask to change — e.g. "shown on the landing page".
    context_surfaces: set[str] = field(default_factory=set)
    # Surfaces the user explicitly excluded ("don't touch the admin").
    excluded_surfaces: set[Surface] = field(default_factory=set)
    included_surfaces: set[Surface] = field(default_factory=set)
    # When a narrowing signal is present but we can't resolve it to a concrete
    # project set, the caller should ASK rather than guess-and-fan.
    needs_clarification: bool = False
    clarification_reason: str = ""
    evidence: str = ""             # the phrase that triggered the lock

    def is_hard_lock(self) -> bool:
        return (
            self.lock_kind == ScopeLockKind.EXPLICIT_NARROW
            and self.lock_source == LockSource.USER_EXPLICIT
            and bool(self.locked_project_ids)
        )


# ─────────────────────────────────────────────────────────────────────
# Text signal detection (multilingual: EN + AR)
# ─────────────────────────────────────────────────────────────────────

# Surface vocabulary → which Surface a hint word points at.
_SURFACE_TERMS: dict[Surface, tuple[str, ...]] = {
    Surface.BACKEND: (
        "endpoint", "endpoints", "api", "apis", "backend", "back-end",
        "back end", "server", "service", "controller", "route", "routes",
        # Arabic
        "الباك", "باك", "السيرفر", "الايبياي", "الإندبوينت", "ابي",
    ),
    Surface.FRONTEND: (
        "frontend", "front-end", "front end", "landing", "landing page",
        "ui", "website", "web", "portal", "client", "page", "header",
        # Arabic
        "الفرونت", "فرونت", "الواجهة", "الموقع", "الصفحة",
    ),
    Surface.ADMIN: (
        "admin", "admin panel", "dashboard", "back office", "backoffice",
        # Arabic
        "الأدمن", "الادمن", "لوحة",
    ),
}

# "only / just" narrowing tokens (EN + AR). The surface a narrowing applies to
# may sit on EITHER side ("only the endpoints" / "endpoints only").
_ONLY_TOKENS_EN = ("only", "just", "nothing but", "solely", "exclusively")
_ONLY_TOKENS_AR = ("فقط", "بس", "بدي بس", "ما بدي غير", "ما بدي إلا", "بس بدي")

# Exclusion constructs ("don't touch X", "without X", "skip X"). The excluded
# surface follows the construct, so we scan only the window AFTER the token.
# Bare "no" is deliberately excluded — too noisy ("no, do Y").
_EXCLUDE_TOKENS_EN = (
    "don't touch", "do not touch", "without", "skip", "leave out",
    "not the", "except",
)
_EXCLUDE_TOKENS_AR = ("لا تلمس", "بلا", "بدون", "ما عدا", "إلا")


def _iter_token_spans(text: str, tokens: tuple[str, ...]):
    """Yield (start, end) for every occurrence of any token. Latin tokens are
    word-boundary matched (case-insensitive); Arabic tokens are substring."""
    low = text.lower()
    for t in tokens:
        if not t:
            continue
        if re.search(r"[a-zA-Z]", t):
            for m in re.finditer(rf"(?<![a-z]){re.escape(t.lower())}(?![a-z])", low):
                yield m.start(), m.end()
        else:
            i = 0
            while True:
                j = text.find(t, i)
                if j < 0:
                    break
                yield j, j + len(t)
                i = j + len(t)


def _surfaces_mentioned(text: str) -> set[Surface]:
    found: set[Surface] = set()
    low = text.lower()
    for surface, terms in _SURFACE_TERMS.items():
        for term in terms:
            if re.search(r"[a-zA-Z]", term):
                if re.search(rf"(?<![a-zA-Z]){re.escape(term)}(?![a-zA-Z])", low):
                    found.add(surface)
                    break
            elif term in text:
                found.add(surface)
                break
    return found


def _surfaces_near(
    text: str, tokens: tuple[str, ...], *, before: int, after: int
) -> set[Surface]:
    """Surfaces appearing in a window around each token occurrence — positional,
    so 'add the api but don't touch the admin' attributes only `admin` to the
    exclusion, not `api`."""
    found: set[Surface] = set()
    for start, end in _iter_token_spans(text, tokens):
        window = text[max(0, start - before): end + after]
        found |= _surfaces_mentioned(window)
    return found


@dataclass
class ScopeSignal:
    has_only: bool = False
    has_exclude: bool = False
    included: set[Surface] = field(default_factory=set)
    excluded: set[Surface] = field(default_factory=set)
    evidence: str = ""


def detect_scope_signal(message: str) -> ScopeSignal:
    """Pure text detection of explicit scope-narrowing. No project catalog.

    Returns which surfaces the user included via an 'only/just' construct and
    which they excluded via a 'don't touch / without' construct. Deterministic.
    """
    if not message or not message.strip():
        return ScopeSignal()
    text = message.strip()

    # 'only/just' surface may be on either side; exclusion surface follows.
    only_tokens = _ONLY_TOKENS_EN + _ONLY_TOKENS_AR
    excl_tokens = _EXCLUDE_TOKENS_EN + _EXCLUDE_TOKENS_AR
    included = _surfaces_near(text, only_tokens, before=30, after=30)
    excluded = _surfaces_near(text, excl_tokens, before=0, after=30)

    # Exclusion wins (e.g. "only the api, don't touch the admin").
    included -= excluded

    evidence_bits: list[str] = []
    if included:
        evidence_bits.append("narrowing(only/just)")
    if excluded:
        evidence_bits.append("exclusion")

    return ScopeSignal(
        has_only=bool(included),
        has_exclude=bool(excluded),
        included=included,
        excluded=excluded,
        evidence=", ".join(evidence_bits),
    )


# ─────────────────────────────────────────────────────────────────────
# Project surface classification (uses the workspace catalog)
# ─────────────────────────────────────────────────────────────────────

def classify_project_surface(project: dict) -> Surface:
    """Heuristic: what kind of surface is this project? Uses atlas symbol
    counts + name/domain hints. Backend = has endpoints/db_tables; admin =
    name/domain says admin; frontend = UI framework / domain / 'portal'."""
    name = (project.get("name") or project.get("id") or "").lower()
    domains = " ".join(project.get("domain_urls") or project.get("domains") or []).lower()
    repos = " ".join((project.get("repos") or {}).keys()).lower() if isinstance(
        project.get("repos"), dict
    ) else " ".join(project.get("repos") or []).lower()
    blob = f"{name} {domains} {repos}"

    top_kinds = dict(project.get("atlas_top_kinds") or [])
    n_endpoints = int(top_kinds.get("endpoint", 0) or 0)
    n_tables = int(top_kinds.get("db_table", 0) or 0)

    if "admin" in blob or "back office" in blob or "backoffice" in blob:
        return Surface.ADMIN
    if any(k in blob for k in ("portal", "website", "landing", "angular", "next", "react", "vue")):
        return Surface.FRONTEND
    # Atlas symbol counts are the strongest signal when present…
    if n_endpoints > 0 or n_tables > 0:
        return Surface.BACKEND
    # …but the orchestrator's project catalog often omits atlas_top_kinds, so
    # fall back to name/repo hints. A project literally named "Backend v1" must
    # still classify as BACKEND or the incident lock ("only the endpoints")
    # would resolve to nothing and silently fail open.
    if any(k in blob for k in (
        "backend", "back-end", "back end", "api", "server", "core-api",
    )):
        return Surface.BACKEND
    return Surface.UNKNOWN


def resolve_scope_contract(
    *,
    message: str,
    projects: list[dict],
    explicit_user_reply: bool = False,
) -> ScopeContract:
    """Combine the text signal with the project catalog into a ScopeContract.

    `explicit_user_reply=True` means this message is a direct user reply during
    an active task (e.g. "I only want the endpoints!") — its narrowing is
    USER_EXPLICIT (hard). For a first-message description, narrowing is still
    honored but marked INFERRED unless unambiguous.
    """
    signal = detect_scope_signal(message)
    contract = ScopeContract(evidence=signal.evidence)

    if not signal.has_only and not signal.has_exclude:
        return contract  # NONE — no explicit narrowing

    contract.included_surfaces = set(signal.included)
    contract.excluded_surfaces = set(signal.excluded)

    # Map surfaces → concrete project ids via the catalog.
    by_surface: dict[Surface, set[str]] = {}
    for p in projects or []:
        pid = p.get("id")
        if not pid:
            continue
        by_surface.setdefault(classify_project_surface(p), set()).add(pid)

    locked: set[str] = set()
    if signal.included:
        for s in signal.included:
            locked |= by_surface.get(s, set())
    elif signal.excluded:
        # Pure exclusion: lock = everything NOT in an excluded surface.
        all_ids = {p.get("id") for p in (projects or []) if p.get("id")}
        excluded_ids: set[str] = set()
        for s in signal.excluded:
            excluded_ids |= by_surface.get(s, set())
        locked = all_ids - excluded_ids

    contract.lock_kind = ScopeLockKind.EXPLICIT_NARROW
    contract.lock_source = (
        LockSource.USER_EXPLICIT if explicit_user_reply else LockSource.INFERRED
    )
    contract.locked_project_ids = locked

    # Could not resolve the narrowing to any concrete project → ASK, don't guess.
    if not locked:
        contract.needs_clarification = True
        contract.clarification_reason = (
            "User narrowed scope but no workspace project matches the named "
            f"surface(s) {[s.value for s in (signal.included or signal.excluded)]}."
        )
    return contract
