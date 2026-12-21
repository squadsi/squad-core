"""Output safety for the deep analyzer.

The deep engine READS source code, so its report can contain two classes
of sensitive data that must NEVER reach a chat message:

  1. SECRETS — API keys, tokens, connection strings, private keys, etc.
     the model may quote out of a file. Policy (owner decision 2026-06-15):
     ALWAYS mask, for EVERY role including owner/super_admin. The raw value
     never enters Slack/WhatsApp/Telegram history; an owner can still read
     it in the code itself.
  2. INTERNAL IDENTIFIERS — project ids (`proj_xxxx`), workspace ids
     (`ws_xxxx`), etc. Only the PUBLIC project name may be shown. File
     paths are emitted as `<project_id>/<repo>/<path>`, so the id leaks in
     every edit target / finding / contract unless rewritten.

This is a single sanitization chokepoint: `sanitize_text(...)` runs both
passes, and the renderer pipes EVERY output line through it before
returning. One place to audit; no field can bypass it.

Pure functions, no I/O. Conservative: when in doubt, mask. Masking the
occasional false positive (a non-secret that looks like a key) is far
cheaper than leaking one real credential.
"""
from __future__ import annotations

import re

_MASK = "••••••"  # what a masked secret is replaced with

# ── secret detectors ──────────────────────────────────────────────────
# Each entry: (compiled regex, group-to-mask). We mask the SECRET portion
# and keep any human-meaningful prefix (e.g. "sk_live_") so the reader
# knows WHAT was redacted without seeing the value. Ordered most-specific
# first. `re.IGNORECASE` only where the token is case-insensitive.
_SECRET_PATTERNS: list[re.Pattern] = [
    # Private key PEM blocks (multi-line) — collapse the whole block.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    # Connection strings with inline credentials:
    #   postgres://user:password@host  →  postgres://user:••••••@host
    re.compile(
        r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:@/]+:)(?P<pw>[^\s@/]+)(?P<at>@)"
    ),
    # Stripe-style live/test keys: sk_live_…, sk_test_…, rk_live_…, pk_live_…
    # Keep the meaningful prefix (group 1), mask the random body.
    re.compile(r"\b((?:sk|rk|pk|whsec)_(?:live|test)_)[A-Za-z0-9]{8,}"),
    # AWS access key id (AKIA/ASIA + body) — keep the 4-char prefix.
    re.compile(r"\b((?:AKIA|ASIA))[A-Z0-9]{12,}"),
    # AWS secret access key in an assignment — mask the value (group 1=key).
    re.compile(
        r"(?i)\b(aws_secret_access_key)\b\s*[=:]\s*['\"]?[A-Za-z0-9/+=]{30,}"
    ),
    # GitHub tokens: ghp_, gho_, … and github_pat_ — keep prefix, mask body.
    re.compile(r"\b((?:ghp|gho|ghu|ghs|ghr)_)[A-Za-z0-9]{20,}"),
    re.compile(r"\b(github_pat_)[A-Za-z0-9_]{20,}"),
    # OpenAI / Anthropic style provider keys — keep "sk-"/"sk-proj-" prefix.
    re.compile(r"\b(sk-(?:proj-|ant-)?)[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(AIza)[A-Za-z0-9_\-]{30,}"),  # Google API key
    re.compile(r"\b(xox[baprs]-)[A-Za-z0-9\-]{10,}"),  # Slack tokens
    # JWTs: three base64url segments separated by dots (mask whole match).
    re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
    # Generic "secret/token/password/api_key = <value>" assignments. The
    # KEY name stays; the value is masked. Catches .env-style leaks.
    re.compile(
        r"(?i)\b(?P<k>(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?token|"
        r"auth[_-]?token|client[_-]?secret|password|passwd|pwd|private[_-]?key|"
        r"bearer))\b(?P<sep>\s*[=:]\s*|\s+)(?P<q>['\"]?)(?P<v>[^\s'\"]{6,})(?P=q)"
    ),
]

# Internal-identifier shapes. We replace these with the public project name
# when we can resolve it, else a neutral placeholder (never the raw id).
#   proj_<hex>, ws_<hex>, an_<hex>, sess_<hex>, tenant_<hex>, spec ids, etc.
_ID_TOKEN = re.compile(
    r"\b(?P<kind>proj|ws|workspace|an|sess|session|tenant|spec|todo|milestone)"
    r"_[A-Za-z0-9]{3,}\b"
)


def mask_secrets(text: str) -> str:
    """Mask anything that looks like a secret. Always applied, all roles."""
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups == 0:
            # whole-match patterns (PEM, JWT) → replace entirely
            out = pat.sub(_MASK, out)
        elif "pw" in (pat.groupindex or {}):
            out = pat.sub(lambda m: m.group("scheme") + _MASK + m.group("at"), out)
        elif "v" in (pat.groupindex or {}):
            # keyed assignment → keep key + separator, mask value
            out = pat.sub(
                lambda m: f"{m.group('k')}{m.group('sep')}{m.group('q')}{_MASK}{m.group('q')}",
                out,
            )
        else:
            # keep the meaningful prefix (group 1), mask the rest
            out = pat.sub(lambda m: m.group(1) + _MASK, out)
    return out


def _name_for(raw_id: str, id_to_name: dict[str, str]) -> str:
    """Public name for an internal id, or a neutral placeholder. Never
    returns the raw id."""
    name = (id_to_name or {}).get(raw_id)
    if name and name != raw_id:
        return name
    # Unknown id (or name == id): use a neutral label by kind so we still
    # never expose the raw token.
    kind = raw_id.split("_", 1)[0]
    return {
        "proj": "a project",
        "ws": "a workspace",
        "workspace": "a workspace",
    }.get(kind, "an item")


def strip_project_ids(text: str, id_to_name: dict[str, str]) -> str:
    """Replace every internal id token (proj_/ws_/…) with the PUBLIC project
    name (or a neutral placeholder). Covers both bare ids and ids embedded
    in `<project_id>/<repo>/<path>` file paths."""
    if not text:
        return text
    return _ID_TOKEN.sub(lambda m: _name_for(m.group(0), id_to_name), text)


def sanitize_text(text: str, id_to_name: dict[str, str] | None = None) -> str:
    """The single output chokepoint: mask secrets (all roles) AND strip
    internal ids → public names. Order: secrets first (so a masked value
    can't accidentally re-expose an id), then ids."""
    if not text:
        return text
    return strip_project_ids(mask_secrets(text), id_to_name or {})


# High-confidence secret detectors for scanning a diff before commit. We drop
# the LAST pattern (the broad `key=value` assignment) — it's great for masking
# OUTPUT but too noisy to BLOCK a commit on (matches `password = form.value`,
# test fixtures, etc.).
#
# 2026-07-19 (spec_ccea7931): Stripe PUBLISHABLE keys (pk_live_/pk_test_)
# are PUBLIC BY DESIGN — they belong in frontend code. Masking them in chat
# OUTPUT is harmless-conservative, but BLOCKING a commit on them broke a
# legitimate customer task ("replace the public stripe key…"): execution
# succeeded, S6 blocked the commit, 3× per todo → exhausted → retry loop.
# The diff-BLOCK scanner therefore uses a secret-only Stripe pattern
# (sk/rk/whsec — pk excluded); the masking list keeps the broad one.
_STRIPE_SECRET_ONLY = re.compile(
    r"\b((?:sk|rk|whsec)_(?:live|test)_)[A-Za-z0-9]{8,}"
)
_STRIPE_BROAD_SRC = r"\b((?:sk|rk|pk|whsec)_(?:live|test)_)[A-Za-z0-9]{8,}"
_DIFF_SECRET_PATTERNS = [
    _STRIPE_SECRET_ONLY if p.pattern == _STRIPE_BROAD_SRC else p
    for p in _SECRET_PATTERNS[:-1]
]


def find_secrets_in_diff(diff_text: str) -> list[str]:
    """Scan the ADDED lines of a unified diff for high-confidence secrets.

    Returns short MASKED descriptions of each distinct hit (never the raw
    value). Used to BLOCK a commit that introduces a credential INSIDE an
    otherwise-permitted source file — something the filename deny-list cannot
    catch.
    """
    if not diff_text:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        # Only newly-added content; skip the `+++ b/file` header line.
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for pat in _DIFF_SECRET_PATTERNS:
            if pat.search(added):
                masked = mask_secrets(added.strip())[:100]
                if masked not in seen:
                    seen.add(masked)
                    hits.append(masked)
                break
        if len(hits) >= 20:
            break
    return hits
