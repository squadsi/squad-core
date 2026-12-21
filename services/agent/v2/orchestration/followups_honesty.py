"""v2/orchestration/followups_honesty.py — surface REQUIRED-BUT-EXTERNAL steps.

The SCORM lesson (2026-07-30): Squad's fix was correct CODE, but only HALF the
job — it needed a CloudFront behavior (infra, out of the repo) to actually work.
Squad KNEW this (it wrote it in a code comment) yet the customer-facing result
read as "done", so the founder shipped a half-fix. A completion that hides a
step the customer still has to do is a dishonest completion.

This is the twin of `coverage_honesty` (which surfaces UNDELIVERED acceptance
criteria); here we surface DELIVERED-but-INERT-without-an-external-step work:
infra (CDN/DNS/reverse-proxy/LB), config (env var / secret / feature flag),
migrations to run, or a third-party dashboard to configure. When the spec or the
produced change explicitly calls for such a step, we echo it PROMINENTLY into the
PR body + the customer message — never buried.

Deterministic + high-precision (no LLM): a line is surfaced only when it carries
an explicit out-of-scope marker, OR an infra/config/migration topic together
with an action verb. Pure core (`extract_followups`) is unit-tested; the two
`append_*` wiring helpers mirror coverage_honesty (flag-gated, never raise,
input unchanged on failure).
"""
from __future__ import annotations

import re

from observability.logging import get_logger

_log = get_logger("squadcode.followups_honesty")

# Strong, sufficient-on-their-own markers that a step is outside this PR/repo.
_EXPLICIT = (
    "[infra", "not squad", "outside this pr", "outside the repo", "manual step",
    "manually", "our team", "infra team", "ops team", "devops", "by hand",
    "you must", "you need to", "requires you", "action required",
)

# Out-of-repo TOPICS — surfaced only when paired with an action verb (below),
# so an incidental mention of a word never trips the caveat.
_TOPIC = (
    "cloudfront", "cloud front", " cdn", "distribution behavior", "reverse proxy",
    "nginx", "load balancer", "route 53", "route53", "dns record", "dns entry",
    "environment variable", "env var", "env-var", "feature flag", "secret ",
    "run the migration", "database migration", "db migration", "alembic",
    "backfill", "stripe dashboard", "revenuecat", "oauth app", "webhook url",
    "api key", "ssl cert", "certificate on", "same-origin", "proxy /",
)

_ACTION = (
    "add", "create", "configure", "set up", "setup", "set ", "forward", "point",
    "run ", "must ", "need", "require", "enable", "provision", "deploy", "route",
    "install", "update the", "change the",
)

_SPLIT = re.compile(r"[\n\r]+|(?<=[.!؟])\s+")
_MAX_LINES = 6
_MAX_LEN = 240


def _line_is_followup(line: str) -> bool:
    low = line.lower()
    if any(m in low for m in _EXPLICIT):
        return True
    if any(t in low for t in _TOPIC) and any(a in low for a in _ACTION):
        return True
    return False


def extract_followups(*texts: str) -> list[str]:
    """PURE. From the given text(s) (original task + change summary), return the
    distinct lines/sentences that describe a REQUIRED step OUTSIDE this PR. Empty
    list when none — the safe default (no caveat, no noise)."""
    out: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        for raw in _SPLIT.split(str(text)):
            line = raw.strip().strip("-*•> ").strip()
            if not line or len(line) > _MAX_LEN:
                continue
            key = re.sub(r"\s+", " ", line.lower())
            if key in seen:
                continue
            if _line_is_followup(line):
                seen.add(key)
                out.append(line)
                if len(out) >= _MAX_LINES:
                    return out
    return out


# A LOCKED contract's `notes` can carry a hard BEHAVIORAL directive that the
# schema can't encode — e.g. scorm_proxy_content: "the frontend must use the
# absolute URL … never routing it through the Angular router". A change that
# alters that behavior conflicts with the locked contract, but the DTO/schema
# engine won't catch a prose invariant. Surfacing the directive at finalize
# lets a human UPDATE the (now-stale) contract instead of Squad silently
# reverting the correct fix to "restore compliance" (the SCORM NG04002 loop).
_CONTRACT_DIRECTIVE = re.compile(
    r"\b(must not|must|never|always|only|do not|shall|required to|has to)\b",
    re.IGNORECASE)


def extract_contract_conflicts(contracts: list) -> list[str]:
    """PURE. For each LOCKED contract whose notes carry a hard behavioral
    directive, return one 'governed-by' line (contract id + the directive
    sentence). Empty when none — the safe default (no reminder, no noise)."""
    out: list[str] = []
    seen: set[str] = set()
    for c in contracts or []:
        if not isinstance(c, dict) or str(c.get("status", "")).lower() != "locked":
            continue
        cid = str(c.get("id") or "contract")
        for raw in _SPLIT.split(str(c.get("notes") or "")):
            line = raw.strip()
            if not line or len(line) > _MAX_LEN or not _CONTRACT_DIRECTIVE.search(line):
                continue
            key = cid + "|" + re.sub(r"\s+", " ", line.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append(f"`{cid}` requires: {line}")
            break  # one directive per contract is enough
        if len(out) >= _MAX_LINES:
            break
    return out


def render(followups: list[str], conflicts: list[str] | None = None) -> str:
    """The honest, prominent caveat block(s). Empty string when nothing to say."""
    conflicts = conflicts or []
    blocks: list[str] = []
    if followups:
        b = ["⚠️ *Action required to finish this — outside this PR:*"]
        b += [f"- {f}" for f in followups]
        b.append("_(The code above is done, but it will not take effect until "
                 "the step(s) above are completed.)_")
        blocks.append("\n".join(b))
    if conflicts:
        b = ["🔒 *This change is governed by a LOCKED contract — confirm it "
             "complies, or UPDATE the contract. Do NOT revert the change to "
             "satisfy a stale contract:*"]
        b += [f"- {c}" for c in conflicts]
        blocks.append("\n".join(b))
    return "\n\n".join(blocks)


def enabled(tenant_id: str = "") -> bool:
    """Live flag; default ON — the whole point is that the customer SEES the
    caveat. Detection is conservative, so false positives are rare. Never raises."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("followups_flag_read_failed", error=str(e)[:120])
        return True


def _resolve_spec(session: dict, spec: dict | None) -> dict:
    """The spec dict (given, else resolved from the session) — carries both the
    original task and the contracts. Never raises; {} on miss."""
    if spec:
        return spec
    try:
        from v2.spec import list_specs_for_session  # noqa: PLC0415
        sid = ((session or {}).get("id") or "").strip()
        for sp in (list_specs_for_session(sid) if sid else []) or []:
            return sp or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("followups_spec_resolve_failed", error=str(e)[:120])
    return {}


def _caveat(session: dict, spec: dict | None, extra_text: str) -> str:
    """Shared: resolve the spec, extract external-followups (task + extra_text)
    AND locked-contract conflicts, render the combined caveat block ('' if none)."""
    sp = _resolve_spec(session, spec)
    task = str(sp.get("user_message") or sp.get("original_task") or "")
    fu = extract_followups(task, extra_text or "")
    cc = extract_contract_conflicts(sp.get("contracts") or [])
    section = render(fu, cc)
    if section:
        _log.info("followups_surfaced", followups=len(fu), conflicts=len(cc))
    return section


def append_pr_section(change_summary: str, session: dict,
                      spec: dict | None = None) -> str:
    """Finalize hook: append the followups + locked-contract caveat to the PR
    body's change summary. Never raises; input unchanged on any failure."""
    try:
        if not enabled(((session or {}).get("tenant_id") or "").strip()):
            return change_summary
        section = _caveat(session, spec, change_summary or "")
        if not section:
            return change_summary
        return f"{change_summary}\n\n{section}" if change_summary else section
    except Exception as e:  # noqa: BLE001
        _log.warning("followups_pr_section_skipped", error=str(e)[:160])
        return change_summary


def append_customer_block(msg: str, session: dict, spec: dict | None) -> str:
    """Finalize hook: append the followups + locked-contract caveat to the
    customer's completion message. Never raises; input unchanged on failure."""
    try:
        if not enabled(((session or {}).get("tenant_id") or "").strip()):
            return msg
        section = _caveat(session, spec, msg or "")
        if not section:
            return msg
        return f"{msg}\n\n{section}" if msg else section
    except Exception as e:  # noqa: BLE001
        _log.warning("followups_customer_block_skipped", error=str(e)[:160])
        return msg
