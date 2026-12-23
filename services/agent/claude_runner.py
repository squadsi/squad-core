"""
claude_runner.py — Runs Claude with real tool_use (read/write/bash) on a cloned repo.

Flow:
  1. Clone the repo locally
  2. Run Claude with tool_use (bash, read_file, write_file, list_dir)
  3. Claude reads and edits files directly
  4. Commit + push + open PR on GitHub
"""

import asyncio
import datetime
import os
import random
import shutil
import string
import tempfile
from contextvars import ContextVar as _ContextVar
from datetime import timezone

import httpx

import exec_build_budget as _ebb
from entitlements import billing_gate, reservation_scope
from githost import auth_clone_url as _repo_url  # noqa: E402 — SQ_GIT_HOST: where origin points
from memory.fix_memory import format_memory_block, save_fix, search_similar
from observability.log_privacy import sha8
from pr_lifecycle import pii_guard as _pii  # commits/titles/bodies/branches
from pr_lifecycle.branch import ascii_branch_slug as _ascii_branch_slug  # 2026-12-13: ASCII-only head branches
from security import squadcode_artifacts as _sq_artifacts
from security import superadmin_deploy as _sa_deploy
from v2 import docs_create as _docs_create  # 2026-11-09 planned docs may be created
from v2 import no_tests_guard as _no_tests_guard  # 2026-11-09: plan/shell/commit backstop
from v2 import test_policy as _test_policy  # 2026-11-03: tests only on request
from v2 import tool_refusal as _tool_refusal  # 2026-11-09 tool-refusal-reason
from v2 import write_guard_ctx as _write_guard_ctx  # per-run write-guard context
from v2.attachment_context import materialise as materialise_attachments
from workspace.child_env import build_child_env, git_auth_env, scrubbed_create_subprocess_exec
from workspace.safe_subprocess import safe_run

GITHUB_TOKEN      = os.environ.get("GITHUB_TOKEN", "")
ANTHROPIC_API_KEY   = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_BACKUP    = os.environ.get("ANTHROPIC_BACKUP_KEY", "")
AWS_ACCESS_KEY      = os.environ.get("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_KEY      = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
AWS_REGION          = os.environ.get("AWS_REGION", "us-east-1")

MAX_TOOL_ROUNDS   = 40    # max tool_use rounds before stopping (execution stage default)


def _execution_max_tool_rounds() -> int:
    """Live cap for the execution tool-use loop (ops-tunable via
    v2/stage_rounds, stage 'execution'); falls back to MAX_TOOL_ROUNDS so
    behaviour is identical when no ops flag is set. Read at call time."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("execution")
        return v if v is not None else MAX_TOOL_ROUNDS
    except Exception:
        return MAX_TOOL_ROUNDS
MAX_FILE_BYTES    = 80_000  # max file size to read in one chunk
AGENT_TIMEOUT_SEC = 600   # 10 minutes

# ── Lean-executor mode (P0 cost lever, 2026-07-16) ─────────────────────
# The leaked lean agents (Codex/Cursor/Windsurf) NEVER read a whole file or
# rewrite one whole — they read RANGES and edit with DIFFS. Our tools already
# support both (read_file offset/limit; write_file old_str/new_str), but the
# DEFAULTS are heavy: no `limit` → whole file; `content` → whole-file rewrite.
# Those two defaults are the executor's #1 token driver + 90% cache re-read
# signature. This mode flips the defaults to lean WITHOUT new machinery.
# Live-tunable via the `lean_executor` flag; default ON since the 2026-07-18
# lock-in (prod ran it globally since 07-16 on a DB row only — this pins the
# live truth in code). The flag remains the kill switch. Fully reversible.
LEAN_READ_DEFAULT_LINES   = 250   # default read window when the model gives no `limit`
LEAN_FULL_WRITE_MAX_LINES = 40    # above this, an existing file must be patched, not rewritten


def _lean_executor_on() -> bool:
    """True when lean-executor mode is enabled (ranged-read default +
    patch-only edits for existing files). Live flag, default ON (locked in
    2026-07-18), never raises — a flag-store hiccup falls back to the
    locked-in default, not to the heavy legacy mode."""
    try:
        from flags import is_on
        return is_on("lean_executor", default=True)
    except Exception:
        return True

# Keys to strip from bash subprocess env — prevent prompt injection exfiltration
# MUST include ALL secrets/tokens/credentials — agent can run `env` or `echo $VAR`
_BLOCKED_ENV_KEYS = frozenset({
    "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BACKUP_KEY",
    "ANTHROPIC_OAUTH_REFRESH", "ANTHROPIC_OAUTH_CLIENT_ID",
    "OPENAI_API_KEY", "GOOGLE_API_KEY",
    "INTERNAL_WA_SECRET", "ADMIN_WEB_TOKEN", "ADMIN_JWT_SECRET",
    "DATABASE_URL", "DB_PASSWORD", "POSTGRES_PASSWORD",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
    "SENTRY_DSN", "ADMIN_PHONES",
    "LINEAR_API_KEY", "JIRA_TOKEN", "SLACK_BOT_TOKEN",
    "GOOGLE_DRIVE_CREDENTIALS", "FIGMA_ACCESS_TOKEN",
})
# W1 security: the bash-tool env is an ALLOWLIST (workspace/child_env), not
# os.environ minus a denylist — the denylist above missed GitHub App / Slack /
# Coolify / ops secrets. It is kept only as a belt-and-braces assertion.
_CLEAN_ENV = {k: v for k, v in build_child_env({
    "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
    "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
    "DOTNET_NOLOGO": "1",
    "DOTNET_CLI_HOME": os.environ.get("DOTNET_CLI_HOME", "/app/.dotnet"),
    "NUGET_PACKAGES": os.environ.get("NUGET_PACKAGES", "/app/.nuget"),
    "GOPATH": os.environ.get("GOPATH", "/app/go"),
    "GOCACHE": os.environ.get("GOCACHE", "/app/.cache/go-build"),
    "CARGO_HOME": os.environ.get("CARGO_HOME", "/app/.cargo"),
    "MAVEN_USER_HOME": os.environ.get("MAVEN_USER_HOME", "/app/.m2"),
    "GRADLE_USER_HOME": os.environ.get("GRADLE_USER_HOME", "/app/.gradle"),
    "NPM_CONFIG_CACHE": os.environ.get("NPM_CONFIG_CACHE", "/app/.npm"),
    "HOME": os.environ.get("HOME", "/app"),
}).items() if k not in _BLOCKED_ENV_KEYS}


# ── Tool definitions ──────────────────────────────────────────────────

TOOLS = [
    {
        "name": "bash",
        "description": (
            "Run a shell command in the project directory. The command "
            "runs in a pre-provisioned builder sandbox with dotnet "
            "6/7/8/9, node 20, @angular/cli, pnpm, and git pre-installed. "
            "Use for builds, tests, restores, greps, running local CLIs. "
            "Builds are slow: `dotnet restore` 2–5 min, `dotnet build` "
            "1–3 min, `ng build` 1–3 min, `npm ci` 1–2 min — always pass "
            "timeout>=600 for build-like commands. For Angular projects "
            "prefer `npm ci && npx ng build` (project-local CLI) over "
            "`ng` in PATH."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to run"},
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Timeout in seconds (default 600, max 3600). Pass "
                        "900+ for build/restore/ng build. Short greps can "
                        "use 60."
                    ),
                    "default": 600,
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read file contents. Supports offset/limit for reading chunks of large files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path":   {"type": "string", "description": "Relative path to the file"},
                "offset": {"type": "integer", "description": "Line number to start reading from (1-indexed)"},
                "limit":  {"type": "integer", "description": "Number of lines to read"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write or edit a file. Use old_str/new_str for precise edits, or content to overwrite the entire file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path":    {"type": "string", "description": "Relative path to the file"},
                "content": {"type": "string", "description": "Full file content (for complete overwrite)"},
                "old_str": {"type": "string", "description": "Exact text to find (for precise edit)"},
                "new_str": {"type": "string", "description": "Replacement text (for precise edit)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_dir",
        "description": "List contents of a directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path (default: project root)"},
            },
        },
    },
]


# Screenshot-into-the-loop tool. Wired separately from the static
# TOOLS list so the import order doesn't depend on httpx/playwright
# at module load. Appended to the LLM-visible tool set inside
# `run_claude_code` after the existing tools.
def _capture_diff_per_file(tmpdir: str, run_fn) -> dict:
    """Build {path: unified_diff_text} from the staged (cached) diff.

    2026-06-12 — the finalize cross-todo contract verifier
    (verify_spec_finalize) compares each todo's per-file diff to detect
    producer/consumer endpoint divergence. It reads milestone.diff_per_file,
    which NOTHING produced — so the gate never ran on real data. This
    captures it just before the commit (cached == what's about to land).

    Size-capped: adapters only need the added route/call lines near each
    hunk top, so head-truncation per file is safe. Best-effort — returns
    {} on any failure; telemetry-only, never blocks a commit. `run_fn` is
    the module's safe_run (passed in to avoid import-order coupling)."""
    _PER_FILE_CAP = 32_000     # bytes per file
    _TOTAL_CAP = 512_000       # bytes aggregate
    _MAX_FILES = 200
    out: dict[str, str] = {}
    try:
        # `-c diff.noprefix=false -c diff.mnemonicPrefix=false -c core.quotePath
        # =false`: the extractors key on a literal `+++ b/<path>` header
        # (v2/contracts/diff_capture.py, 2026-09-06 audit).
        from v2.contracts.diff_capture import git_diff_cached_cmd  # noqa: PLC0415
        _names = run_fn(git_diff_cached_cmd("--name-only"), cwd=tmpdir, deadline_seconds=60)
        total = 0
        for path in (_names.stdout or "").splitlines():
            path = path.strip()
            if not path:
                continue
            if len(out) >= _MAX_FILES or total >= _TOTAL_CAP:
                break
            _one = run_fn(git_diff_cached_cmd("--", path), cwd=tmpdir, deadline_seconds=60)
            text = (_one.stdout or "")[:_PER_FILE_CAP]
            if text:
                out[path] = text
                total += len(text)
    except Exception as _e:  # noqa: BLE001
        print(
            f"[claude_runner] per-file diff capture failed (non-fatal): "
            f"{type(_e).__name__}: {str(_e)[:120]}",
            flush=True,
        )
        return {}
    return out


def _screenshot_tool_def() -> dict:
    """Return the Anthropic-format tool definition for `screenshot`.
    Sourced from `v2.tools.screenshot_tool` so claude_runner and
    unified.py share one schema."""
    try:
        from v2.tools.screenshot_tool import (
            SCREENSHOT_TOOL_DESCRIPTION,
            SCREENSHOT_TOOL_INPUT_SCHEMA,
            SCREENSHOT_TOOL_NAME,
        )
        return {
            "name": SCREENSHOT_TOOL_NAME,
            "description": SCREENSHOT_TOOL_DESCRIPTION,
            "input_schema": SCREENSHOT_TOOL_INPUT_SCHEMA,
        }
    except Exception:
        return {}


# ── Bedrock-hosted model temperature quirks ───────────────────────────
def _safe_temperature(model: str, temperature: float) -> float:
    """Model-specific temperature floors for Bedrock-hosted models.

    All LLM traffic is Bedrock (see memory: feedback_bedrock_only).
    Bedrock proxies the underlying provider, so model-level temperature
    quirks still apply by model name:

    - Gemini 3 (bedrock/...gemini-3...): requires temperature >= 1.0
      to avoid empty responses.
    - Kimi K-series (kimi-k2-*, kimi-k2.*, kimi-k3, …): the thinking
      variants reject anything but temperature == 1.0. Observed 2026-04-22
      (K2, spec_generator came back empty) and 2026-07-16 (K3 via
      moonshot_direct hard-400'd `invalid temperature: only 1 is allowed`
      on the provider-test probe). Match by `kimi-k` substring so every
      Kimi K-generation (K2/K3/…) inherits the pin.
    - Claude Sonnet 5 (bedrock/us.anthropic.claude-sonnet-5): rejects
      temperature != 1 with UnsupportedParamsError. Observed 2026-07-06 —
      every spec_generation call on sonnet-5 hard-errored at temp=0 and the
      chain silently walked to the next model, so sonnet-5 never actually ran.
      Match by `sonnet-5` substring (does NOT match sonnet-4-6).
    - Claude Haiku 5.x (global.anthropic.claude-haiku-5-5): same rejection
      ("Only temperature=1 is supported"). Observed 2026-10-20 on routing,
      executor metadata and conversation-summary calls (all fell back/failed).
    """
    _m = (model or "").lower()
    if "gemini-3" in _m and temperature < 1.0:
        return 1.0
    if "kimi-k" in _m:
        return 1.0
    if "sonnet-5" in _m or "haiku-5" in _m:
        return 1.0
    # Data, not names: models.json "temperature": "omit" / "fixed_1" (e.g. Claude Opus 5.6,
    # which rejects temperature=0). "omit" models get 1.0 here and the LiteLLM wrapper
    # (model_params.apply) drops the parameter before the request is sent.
    try:
        import model_params

        if model_params.temperature_policy(model) in ("omit", "fixed_1"):
            return 1.0
    except Exception as e:  # noqa: BLE001 - never block a call on the capability list
        print(f"[claude_runner] temperature policy unavailable: {type(e).__name__}", flush=True)
    return temperature


# model_out_limit + _model_out_limit_uncapped moved to the neutral
# contracts.model_limits (API edge ↔ Core boundary, Priority #2). Re-exported
# here so claude_runner's importers and internal call sites keep working.
import model_capabilities as _mcap  # noqa: E402 — per-model capabilities (models.json), not name matching
from contracts.model_limits import _model_out_limit_uncapped, model_out_limit  # noqa: E402,F401

# ── LiteLLM Model Resolution ─────────────────────────────────────────
#
# SINGLE SOURCE OF TRUTH: `stage_model_config` table (see migration 030
# + 037 for the seed). Operators set the per-stage model order from
# the admin Models panel; the resolver below reads that order and uses
# nothing else. The previous `_MODEL_PLANS` dict, `MODEL_PLAN` env var,
# `SQ_MODEL_<TASK>` per-task env overrides, `SONNET_PLAN` flag, and
# the `_plan_override_var` per-request canary contextvar were ripped
# out 2026-05-05 — every one of them was a back door past the DB and
# made the founder's "what model does X use" question genuinely hard
# to answer.
#
# Two contextvars survive intentionally:
#   - `_model_override_var`  — eval harness hard-pin (for /eval routes
#                              that need to A/B a specific model
#                              independent of DB state).
#
# If the DB is unreachable or has no row for a stage, we log loudly
# and fall back to a single hardcoded last-resort: Sonnet 4.6 on
# Bedrock. Loud enough to be noticed, conservative enough to keep the
# pipeline alive while the operator restores config.
# Last-resort emergency model used ONLY when the DB chain is empty
# (table missing, stage unseeded, or every entry's credentials missing
# from this container's env). Picked to match the operator-approved
# spec_generation primary so an empty DB still produces sane behavior.
# squad-core: no hidden emergency model — see model_policy.py.
from model_policy import ModelNotConfigured  # noqa: E402,F401
from model_policy import explicit_default_model as _explicit_default_model  # noqa: E402
from model_policy import model_fallback_on as _model_fallback_on  # noqa: E402
from model_policy import not_usable as _not_usable  # noqa: E402

_EMERGENCY_MODEL: tuple[str, str] = ("", "")

import os as _os_cr  # noqa: F401  # kept for compat with downstream getenv calls

# Per-call model override — used by the eval harness to pin a specific
# model ID for every _get_litellm_model() call in this async context,
# regardless of DB state. Format: "<provider>/<model-id>" e.g.
# "bedrock/us.anthropic.claude-sonnet-4-6". Empty string = no override.
_model_override_var: _ContextVar[str] = _ContextVar("sq_model_override", default="")

# Cross-model retry escalation — set by the per-todo auto-retry path
# (spec_pipeline_v2). Holds the attempt offset: 0 = first attempt
# (chain priority 1), 1 = second attempt (priority 2), 2 = third
# (priority 3). `_get_litellm_model` reads it so each retry of a
# failed todo runs on a DIFFERENT model in the stage chain — three
# independent shots, not three repeats of the same mistake.
# Opt-in: env `SQ_CROSS_MODEL_RETRY` (default OFF in squad-core).
_retry_priority_var: _ContextVar[int] = _ContextVar("sq_retry_priority", default=0)

# Once-per-(task_type, model, source) log dedup so we say it the first
# time and stop spamming after that.
_resolved_logged: set[tuple[str, str, str]] = set()


# 2026-06-10 — founder rule: DeepSeek / GLM / Kimi run ONLY through
# their native direct providers, never bedrock / bedrock_mantle.
_DIRECT_ONLY_FAMILY_PROVIDER: dict[str, str] = {
    "deepseek": "deepseek_direct",
    "glm": "zhipu_direct",
    "kimi": "moonshot_direct",
}


def _is_forbidden_family_routing(model_str: str, provider: str) -> bool:
    """Optional operator policy: DeepSeek / GLM / Kimi only through their own
    direct API. OFF in squad-core (serve any model from any provider you
    trust); enable with SQ_DIRECT_ONLY_FAMILIES=on."""
    if os.getenv("SQ_DIRECT_ONLY_FAMILIES", "off").strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    lo = (model_str or "").lower()
    fam = None
    if "deepseek" in lo:
        fam = "deepseek"
    elif "glm" in lo:
        fam = "glm"
    elif "kimi" in lo or "moonshot" in lo:
        fam = "kimi"
    if not fam:
        return False
    required = _DIRECT_ONLY_FAMILY_PROVIDER[fam]
    p = (provider or "").strip().lower()
    if lo.startswith("bedrock/") or lo.startswith("bedrock_mantle/"):
        return True
    return bool(p) and p != required


def _provider_creds_present(provider: str) -> bool:
    """True if the credentials needed to call this provider are set in env.

    Post-053 resolution order:
      1. Registry lookup — `provider` is treated as a `provider_id`
         (FK into llm_providers). If a row exists, check the env var
         named in its `api_key_env` column. This is the path direct
         providers like DeepSeek take.
      2. Legacy fallback — when no registry row matches `provider`,
         treat it as a kind string (`bedrock` / `bedrock_mantle`) and
         apply the original 2-provider check. Pre-053 stage_model_config
         rows resolve through this branch.

    If a provider's creds are absent the resolver skips that row and the
    DB chain walks past it — so a missing key simply means the chain
    falls through to the next priority rather than failing the stage.

    ── 2026-05-18 (Phase G: G16) ──
    Pre-fix accepted EITHER `AWS_ACCESS_KEY_ID` OR
    `AWS_WEB_IDENTITY_TOKEN_FILE`. Squad's Bedrock path is in the
    000000000000 account, reached via env-var creds (per memory
    `project_aws_accounts_topology`); IMDS web-identity points at the
    000000000000 EB account which has NO Bedrock access. The "or"
    branch was an over-permissive heuristic that masked the real
    requirement. Now: require AWS_ACCESS_KEY_ID specifically.
    """
    if not provider:
        return False
    # 1) Registry lookup (provider_id → api_key_env in llm_providers).
    try:
        from v2.provider_adapter import adapter_for_provider_id
        prow, _ = adapter_for_provider_id(provider)
        if prow and prow.enabled:
            # Keyless providers (local Ollama / vLLM / LM Studio): no api_key_env.
            if not (prow.api_key_env or "").strip() or prow.api_key_env.strip().lower() == "none":
                return True
            # Special-case: bedrock kind authenticates via boto3 SigV4
            # using AWS_ACCESS_KEY_ID (the row's api_key_env points at
            # it but the cred isn't a bearer token — boto reads the
            # full env set internally). Same check either way.
            return bool(os.getenv(prow.api_key_env))
    except Exception:
        pass
    # 2) Legacy fallback — treat `provider` as a kind string.
    if provider == "bedrock":
        return bool(os.getenv("AWS_ACCESS_KEY_ID"))
    if provider == "bedrock_mantle":
        return bool(os.getenv("BEDROCK_MANTLE_API_KEY"))
    return False


def _log_resolved_model(task_type: str, model: str, provider: str, source: str) -> None:
    """Once-per-(task_type,model,source) log so the operator can see the
    REAL model that ran. Source is one of:
        'eval-pin' | 'db' | 'db-fallback' | 'emergency'.
    Cached so we don't reprint on every call.
    """
    if "/" in model:
        display = model
    else:
        display = f"{provider}/{model}"
    key = (task_type, display, source)
    if key in _resolved_logged:
        return
    _resolved_logged.add(key)
    print(
        f"[models] resolved {task_type:<15} → {display}  (source: {source})",
        flush=True,
    )


# Boot-time confirmation that DB is the single source of truth. The
# actual per-stage model is reported on first resolve via
# _log_resolved_model above.
print(
    "[models] resolver: DB-only (stage_model_config); no hidden fallback "
    f"(chain fallback {'ON' if _model_fallback_on() else 'off'}, "
    f"explicit default {'set' if _explicit_default_model()[0] else 'unset'})",
    flush=True,
)


def _get_litellm_model(task_type: str = "execution") -> tuple[str, str]:
    """Resolve the active model for this stage from `stage_model_config`.

    Resolution order:
      1. Eval harness hard-pin (contextvar) — used by /eval routes.
      2. DB-backed `stage_model_config`, walked in priority order;
         first entry whose provider credentials are present wins.
      3. Explicit operator default (SQ_DEFAULT_MODEL) when the
         DB chain is missing or every entry's credentials are absent.

    No process-local memo. v2.stage_models has its own 60s cache for the
    DB read; that's the only memo in the path. The previous 5-minute
    `_litellm_working_models` cache poisoned the resolver: a single
    transient `_provider_creds_present` blip would lock priority 2 in
    for 5 minutes, and the pipeline never goes idle long enough for the
    TTL to expire (2026-06-08 FAQ-spec incident — every planning call
    ran on DeepSeek for 90 min after one Bedrock blip caused Sonnet to
    be skipped). The chain-walker also cannot recover from poisoning
    because `_get_litellm_fallback` walks FORWARD from the cached pick.
    """
    # 1) Eval harness hard-pin
    _direct_model = _model_override_var.get()
    if _direct_model:
        if "/" in _direct_model:
            _provider, _mid = _direct_model.split("/", 1)
            _log_resolved_model(task_type, _mid, _provider, "eval-pin")
            return f"{_provider}/{_mid}", _provider
        _log_resolved_model(task_type, _direct_model, "bedrock", "eval-pin")
        return _direct_model, "bedrock"

    # ── Cross-model retry escalation ── `_retry_priority_var` holds the
    # attempt offset — pick the Nth chain model so each retry runs on a
    # DIFFERENT model (kill switch SQ_CROSS_MODEL_RETRY). planning_deescalation
    # (flag, OFF) clamps planning/analysis to their plan-side rung.
    _rp = _retry_priority_var.get()
    from v2.orchestration.planning_deescalation import adjust as _pd_adjust  # noqa: PLC0415
    _rp = _pd_adjust(task_type, _rp)
    _cross_model_retry = _rp > 0 and (
        os.getenv("SQ_CROSS_MODEL_RETRY", "false").strip().lower()
        in {"1", "true", "yes", "on"}
    )

    # 2) DB chain
    db_chain: list[tuple[str, str]] = []
    try:
        from v2.stage_models import get_stage_models as _gsm
        db_chain = list(_gsm(task_type))
    except Exception as _sm_err:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "stage_models lookup failed for %s: %s", task_type, _sm_err
        )

    # 2026-06-10 founder rule (defense-in-depth): DeepSeek / GLM / Kimi
    # run ONLY through their native direct providers. Even though the
    # admin upsert validator now rejects bad combos, a row could slip
    # in via migration, direct SQL, or a pre-existing DB state — so we
    # ALSO skip the forbidden combo here at resolve time. A skipped row
    # just chain-walks to the next priority, same as a missing-cred row.
    db_chain = [
        (m, p) for (m, p) in db_chain
        if not _is_forbidden_family_routing(m, p)
    ]

    _avail = [(m, p) for (m, p) in db_chain if _provider_creds_present(p)]
    if _cross_model_retry or _model_fallback_on():  # walk past models lacking a needed capability (models.json)
        _avail = [(m, p) for (m, p) in _avail if _mcap.capable(task_type, m, p)] or _avail
    if db_chain and _avail and _avail[0] != db_chain[0] and not _cross_model_retry and not _model_fallback_on():
        raise _not_usable(task_type, db_chain, primary_only=True)  # never a silent swap
    if _avail:
        if _cross_model_retry:
            # Nth available model in the chain (clamped to chain length).
            model_str, provider = _avail[min(_rp, len(_avail) - 1)]
            _mcap.require(task_type, model_str, provider)
            _log_resolved_model(
                task_type, model_str, provider, f"cross-model-retry:p{_rp}"
            )
            return model_str, provider
        model_str, provider = _avail[0]
        _mcap.require(task_type, model_str, provider)  # clear error when the stage needs a capability it lacks
        source = "db" if (db_chain and db_chain[0] == _avail[0]) else "db-fallback"
        _log_resolved_model(task_type, model_str, provider, source)
        return model_str, provider

    # 3) Explicit operator default (SQ_DEFAULT_MODEL) — never a hidden one.
    em_model, em_provider = _explicit_default_model()
    if em_model and _provider_creds_present(em_provider):
        _mcap.require(task_type, em_model, em_provider)
        _log_resolved_model(task_type, em_model, em_provider, "explicit-default")
        return em_model, em_provider
    raise _not_usable(task_type, db_chain)


def _get_litellm_fallback(current_model: str, task_type: str = "execution") -> tuple[str, str]:
    """Get the next available model in the DB chain after `current_model`.

    CALLER-LOCAL fallback — does NOT update the resolver memo. The
    previous version cache-poisoned cross-call siblings on a single
    stall (2026-04-22 incident: a Sonnet stall flipped Nova into the
    sibling analyses); never reintroduce that.

    Walks the priority-ordered DB chain for `task_type` until it finds
    a model AFTER `current_model` whose provider credentials are
    present. Returns ("", "") when the chain is exhausted.

    squad-core: OFF unless SQ_MODEL_FALLBACK=on (returns ("", "")).
    """
    if not _model_fallback_on():
        return "", ""
    db_chain: list[tuple[str, str]] = []
    try:
        from v2.stage_models import get_stage_models as _gsm
        db_chain = list(_gsm(task_type))
    except Exception as _sm_err:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "stage_models lookup failed for fallback %s: %s", task_type, _sm_err
        )
        return "", ""

    found = False
    for model_str, provider in db_chain:
        if found:
            if not _provider_creds_present(provider):
                continue
            return model_str, provider
        if model_str == current_model:
            found = True
    return "", ""


def _glm_kwargs(model: str, provider: str, task_type: str = "") -> dict:
    """Per-call extra-kwargs builder. Dispatches via the ProviderAdapter
    registered for `provider` (treated as a `provider_id` post-053).

    For Bedrock kinds the adapter returns {} — boto3 reads
    AWS_ACCESS_KEY_ID/SECRET / litellm reads BEDROCK_MANTLE_API_KEY
    directly from the env; nothing to inject.

    For direct API kinds (`openai_compatible`, `anthropic_direct`)
    the adapter injects `api_base` + `api_key` from the
    `llm_providers` row so litellm routes to the right endpoint with
    the right bearer token. This is the seam that makes DeepSeek-
    direct, OpenAI-direct, Together, Groq, etc. work without code
    changes — once a row exists in `llm_providers` the chain picks
    it up.

    Name kept as `_glm_kwargs` for backward compat with the brain.py,
    unified.py, api_client.py call sites — pre-053 superseded
    `feedback_bedrock_only` (see [feedback_llm_provider_registry] in
    user memory) by allowing direct providers via the registry; the
    old "never reintroduce direct branches here" comment no longer
    applies because the adapter contract enforces uniformity.
    """
    if not provider:
        return {}
    try:
        from v2.provider_adapter import adapter_for_provider_id
        prow, adapter = adapter_for_provider_id(provider)
        if prow and adapter:
            return adapter.build_kwargs(prow, model, {}, task_type) or {}
    except Exception:
        # Registry lookup failed (table missing pre-053, network error,
        # etc.) — fall through to the legacy empty-kwargs default. The
        # call still works for Bedrock kinds.
        pass
    return {}


def _extract_response(resp) -> str:
    """Extract text from response — handles GLM reasoning_content."""
    text = resp.choices[0].message.content or ""
    if text:
        return text
    # GLM reasoning models put answer in reasoning_content
    try:
        raw = resp.to_dict()
        rc = raw.get("choices", [{}])[0].get("message", {}).get("reasoning_content", "")
        if not rc:
            rc = raw.get("choices", [{}])[0].get("message", {}).get("provider_specific_fields", {}).get("reasoning_content", "")
        if rc:
            return rc
    except Exception:
        pass
    return text


def _is_transient_llm_error(exc: BaseException) -> bool:
    """Return True when `exc` is a transient Bedrock/LLM error worth
    falling back to the next model in `stage_model_config`. Mirrors the
    discovery agent's `_retryable_fragments` list.

    Permanent errors (validation, schema, auth, bad-model) return False
    so the chain walk stops immediately — retrying with a different
    model would fail the same way."""
    err_name = type(exc).__name__
    err_str = str(exc).lower()
    if "Timeout" in err_name or "RateLimit" in err_name:
        return True
    for frag in (
        "serviceunavailable", "service unavailable",
        "throttlingexception", "throttling",
        "overloaded", "modelerrorexception",
        "internalservererror", "internal server error",
        "bedrockexception", "unable to process your request",
        "503", "502", "504",
        # DeepSeek API rate-limiter: returns 401 with body
        # "Authentication Fails (governor)" when the per-key short-
        # window quota trips. Wrapped by litellm as AuthenticationError
        # which would otherwise be classified as permanent and skip the
        # chain walk. The "(governor)" suffix is DeepSeek-specific
        # enough that we can safely treat it as transient — real auth
        # failures (rotated key, deleted key) come back without it.
        "authentication fails (governor)", "(governor)",
        # 429 across direct providers — OpenAI / DeepSeek / Together
        # generally use this for soft rate-limit. Walk the chain.
        "429", " rate limit", "rate_limit_exceeded",
    ):
        if frag in err_str:
            return True
    return False


def quick_llm(messages: list, task_type: str = "metadata", max_tokens: int = 500, temperature: float = 0,
              *, cost_stage: str | None = None, model_pin: tuple[str, str] | None = None) -> str:
    """Quick LLM call that walks the FULL `stage_model_config` chain.

    Returns response text or empty string when all priorities are
    exhausted (or on a permanent non-transient error — retrying with a
    different model would fail the same way).
    ── 2026-05-18 fix ── walks the full DB chain via repeated `_get_litellm_fallback`
    calls (pre-fix: one hop max, so a blip on priorities 1 + 2 returned "").
    docshaiku 2026-11-11: cost_stage = the costs.stage tag when it differs from the
    task_type; model_pin = (model, provider) run ONCE, no chain walk ("" on error).
    """
    import litellm
    model, provider = model_pin or _get_litellm_model(task_type)
    if not model:
        return ""

    while model:
        try:
            kwargs = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": _safe_temperature(model, temperature),
                "messages": messages,
            }
            kwargs.update(_glm_kwargs(model, provider, task_type))
            # ── 2026-05-25 explicit-charge (Option B) ──
            from cost.explicit_charge import (  # noqa: PLC0415
                charge_completion,
                mark_skip_hook_charge,
            )
            mark_skip_hook_charge(kwargs)
            import time as _t_ql  # noqa: PLC0415
            _t0_ql = _t_ql.perf_counter()
            # 2026-06-09 — tag the cost row with task_type so admin
            # views don't accumulate quick_llm cost under "(untagged)".
            # quick_llm callers (memory lookup, workspace summary,
            # CLAUDE.md updater, fix-memory bump) pass meaningful
            # task_types ("metadata", "conversation_summary", etc.)
            # but pre-fix this function never propagated them into
            # cost.context — so charge_completion read ctx.stage=None
            # and every row landed unstaged. Last 48h: 1,451 untagged
            # calls = $2.56 invisible to per-stage cost reports.
            from cost import context as _cost_ctx_ql  # noqa: PLC0415
            with _cost_ctx_ql.scope(stage=cost_stage or task_type):
                resp = litellm.completion(**kwargs)
                charge_completion(
                    kwargs=kwargs,
                    resp=resp,
                    latency_ms=int((_t_ql.perf_counter() - _t0_ql) * 1000),
                )
            text = _extract_response(resp)
            # ── 2026-05-18 (Phase G: G15) ──
            # Log to llm_decisions so admin observability shows per-call
            # detail (founder rule `feedback_full_llm_logs`). Memory /
            # workspace / summary / CLAUDE-md-update calls were previously
            # invisible in the admin Decisions view. Best-effort — never
            # block the call path on telemetry failure.
            try:
                import db as _db_ql  # noqa: PLC0415
                _usage = getattr(resp, "usage", None) or {}
                _in_tok = 0
                _out_tok = 0
                if hasattr(_usage, "prompt_tokens"):
                    _in_tok = int(getattr(_usage, "prompt_tokens", 0) or 0)
                    _out_tok = int(getattr(_usage, "completion_tokens", 0) or 0)
                elif isinstance(_usage, dict):
                    _in_tok = int(_usage.get("prompt_tokens", 0) or 0)
                    _out_tok = int(_usage.get("completion_tokens", 0) or 0)
                _db_ql.log_llm_decision(
                    kind="quick_llm",
                    task_type=task_type,
                    model=model,
                    provider=provider or "",
                    response_raw=(text or "")[:2000],
                    input_tokens=_in_tok,
                    output_tokens=_out_tok,
                )
            except Exception:
                pass
            return text
        except Exception as e:
            if not _is_transient_llm_error(e):
                # Permanent error (schema, auth, validation) — chain
                # walk won't help. Bail with empty string so callers
                # can fall back to their heuristic path.
                return ""
            fb_model, fb_provider = (None, None) if model_pin else _get_litellm_fallback(model, task_type)
            if not fb_model:
                # Chain exhausted.
                return ""
            from observability import pipeline_events as _pe  # noqa: PLC0415 harvest-W0
            _pe.record_model_substitution(model, fb_model, task_type=task_type, error=e)
            model, provider = fb_model, fb_provider
    return ""


def _convert_tools_to_openai(anthropic_tools: list) -> list:
    """Convert Anthropic tool format to OpenAI function calling format (LiteLLM standard)."""
    openai_tools = []
    for tool in anthropic_tools:
        schema = tool.get("input_schema", {})
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": {
                    "type": schema.get("type", "object"),
                    "properties": schema.get("properties", {}),
                    "required": schema.get("required", []),
                },
            },
        })
    return openai_tools


# ── Build verification after edits ────────────────────────────────────

def _new_build_context() -> dict:
    """Create a fresh, isolated build context per execution."""
    return {
        "build_cmd": None,
        "restore_done": False,
        "edits_since_check": 0,
        "last_build_ok": True,
        "total_edits": 0,
        "edit_history": [],
    }


# ── Stuckness detector ──────────────────────────────────────────────
#
# Detects three executor failure patterns the unified loop would
# otherwise run through repeatedly before giving up:
#
#   1. Brute-force retry — same bash command N+ times with no state
#      change between attempts (classic symptom: grep API.cs /
#      find API.cs / grep -r 'API.cs' . from the 2026-04-21 incident).
#   2. File-not-found spiral — 3+ consecutive read_file / write_file
#      calls where the tool returned "File not found" or "File not
#      found for patch". Signals the model is hallucinating paths.
#   3. Edit-revert loop — write_file to X producing content Y, then
#      write_file to X producing the original content (oscillation).
#
# On trigger, the detector returns a neutral intervention message
# the caller injects into the conversation so the model swaps
# strategy. One trigger per pattern per run — we don't spam.
#
# Derived from the PUA repo's failure-pattern catalog, stripped of
# corporate-motivational rhetoric. See CLAUDE.md Law #6 (Fail Loud)
# + Law #3 (Evidence > Assumption): a looping executor is operating
# on assumed paths / assumed commands, and silence is the wrong
# response — surface the loop and redirect.

_STUCK_SAME_CMD_THRESHOLD = 3          # same bash cmd N+ times → trigger
_STUCK_NOT_FOUND_THRESHOLD = 3          # N+ consecutive not-found → trigger
_STUCK_HISTORY_WINDOW = 10              # rolling window size per counter


def _norm_repo_path(p: str) -> str:
    """Normalize a repo-relative path for comparison:
    - strip leading ./
    - strip leading /
    - collapse \\ to /
    - lower-case (git is case-sensitive by default but Windows/macOS
      clones often aren't; be lenient here to avoid false positives)
    """
    if not p:
        return ""
    q = p.strip().replace("\\", "/")
    while q.startswith("./"):
        q = q[2:]
    q = q.lstrip("/")
    return q.lower()


def _plan_verify_enabled() -> bool:
    """gates the deterministic plan-vs-reality
    verifier (Pillar 2 — contract TRUTH).

    Default OFF → zero behavior change. When OFF the executor runs
    exactly as before. When ON, before the executor LLM loop starts we
    verify the planner's structured `machine_plan` against the on-disk
    clone: every `files_to_modify[*].path` and `files_to_delete[*].path`
    MUST exist in the checked-out repo. A plan that cites a file which
    does not exist is a contract-truth violation (it would produce a
    broken patch the customer discovers); we FAIL the milestone with a
    specific, re-plannable reason instead of executing a doomed plan.

    `files_to_create` are NOT checked for existence (they are supposed
    to be absent) — verifying the combined `expected_files` list would
    false-positive on every legitimately-new file, which is exactly why
    this check reads the raw machine_plan buckets and not the flattened
    `expected_files`.

    NEVER blocks execution on a verifier bug: the whole check is wrapped
    in try/except at the call site; on any internal error it logs and
    proceeds as before.
    """
    return True


def _plan_allow_create_reclassify() -> bool:
    """A missing `files_to_modify` target with NO close real-file match is
    almost always a NEW file the planner mis-filed under modify instead of
    files_to_create (docs/config/new-artifact todos, e.g. spec_0f25e2eb's
    `.ebextensions/*.config` + `docs/*.md` → 3× cascade-abort on a legit
    create). When on (default), reclassify those as creates and PROCEED; a
    missing path that RESEMBLES a real file stays a true hallucination and
    still fails. Env. Never raises."""
    return True


def _partition_missing_plan_paths(
    missing: list[str],
    suggestions: dict[str, list[str]],
) -> tuple[list[str], list[str]]:
    """Split missing modify/delete targets into (new_files, true_hallucinations).
    A path with a close real-file suggestion is a true hallucination (the planner
    invented a plausible name for code that exists elsewhere); one with none is a
    NEW file mis-filed under modify (a legit create). Pure."""
    new_files = [m for m in missing if m not in suggestions]
    true_halluc = [m for m in missing if m in suggestions]
    return new_files, true_halluc


def _plan_verify_relpath_candidates(rel: str) -> list[str]:
    """On-disk repo-relative forms to TRY for a cited plan path before ruling it
    'missing'. Discovery/analysis hand the PLANNER evidence paths shaped
    ``proj_<hex>/<repo-label>/<repo-relative>`` and the planner frequently copies
    that prefixed shape verbatim into ``machine_plan.files_to_modify`` (the
    reuse_existing.py note documents the same "copies proj_<id>/… into
    files_to_modify" trap #492 first hit). The executor clones a SINGLE project
    into ``repo_root``, so a still-prefixed path never resolves at
    ``repo_root/<raw>`` even though the file genuinely EXISTS — a FALSE
    ``plan_verify_failed`` that gets bucketed ``plan_hallucinated_files`` and
    burns the whole retry ladder (live: Example national-day report, a
    cross-project spec). This mirrors the planner_preread path-prefix root fixed
    in #492 (``_candidate_relpaths``): try the path as authored, then — ONLY when
    the ``proj_<hex>/`` id prefix was present — the same with that id prefix
    dropped (repo-label kept) and with the leading repo-label segment ALSO
    dropped.

    Purely additive false-positive reducer: a genuinely invented path resolves
    under NONE of these forms, so real hallucinations still fail. The label strip
    fires ONLY when the ``proj_`` prefix was present, so a legitimate bare
    repo-relative path (e.g. ``src/Missing.cs``) is never over-stripped — no
    false negative on same-repo invented paths.

    KNOWN LIMITATION (cross-repo, accepted): once the prefix is stripped the
    remainder is repo-AGNOSTIC. In a multi-project workspace the executor sees
    only ONE clone, so — unlike planner_preread's ``_aliases_label_first``
    repo-identity retry — a path mis-tagged under the WRONG project whose relpath
    coincidentally exists in THIS clone will resolve (a narrow, rare false
    negative). The real ROOT is planner-side: normalize the discovery prefix out
    of ``machine_plan`` once at plan materialization (a companion planner-scoped
    change, out of executor scope here). This gate is the symptom half. Pure.
    """
    out: list[str] = []

    def _push(x: str) -> None:
        x = (x or "").lstrip("/")
        if x and x not in out:
            out.append(x)

    _push(rel)
    # Detect a leading ``proj_<hex>/`` id prefix without a regex import (same
    # shape as planner_preread._PROJ_PREFIX = r"^proj_[0-9a-f]+/").
    first, sep, remainder = rel.partition("/")
    had_proj = bool(
        sep and first.startswith("proj_") and len(first) > 5
        and all(c in "0123456789abcdef" for c in first[5:])
    )
    if had_proj:
        _push(remainder)                    # proj_<id>/ dropped, repo-label kept
        _, sep2, after_label = remainder.partition("/")
        if sep2:
            _push(after_label)              # leading repo-label segment ALSO dropped
    return out


def _verify_plan_against_repo(
    repo_root: str,
    plan_machine: dict | None,
) -> list[str]:
    """Deterministic plan-vs-reality check (Pillar 2 — contract TRUTH).

    Returns the list of cited paths that violate on-disk reality:
      - `files_to_modify[*].path` that does NOT exist on disk
      - `files_to_delete[*].path` that does NOT exist on disk

    Returns an empty list when the plan is truthful, when there is no
    structured machine_plan (nothing deterministic to verify), or when
    `repo_root` is not a resolvable directory (conservative — never flag
    on an unverifiable path).

    `files_to_create` are intentionally NOT verified for existence — a
    create target is supposed to be absent. The caller decides whether a
    non-empty return blocks execution (gated by `_plan_verify_enabled`).
    """
    if not isinstance(plan_machine, dict):
        return []
    if not repo_root or not os.path.isdir(repo_root):
        # Can't resolve the on-disk repo — stay conservative, flag
        # nothing. Honesty over guessing (Pillar-2 doctrine).
        return []

    missing: list[str] = []
    seen: set[str] = set()
    # Only buckets whose paths MUST already exist on disk.
    for bucket_key in ("files_to_modify", "files_to_delete"):
        entries = plan_machine.get(bucket_key) or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                raw = (entry.get("path") or "").strip()
            elif isinstance(entry, str):
                raw = entry.strip()
            else:
                continue
            # Skip placeholders / absolute paths — same guard as the
            # planner's _extract_plan_file_paths Source-1 filter.
            if not raw or "<" in raw or ">" in raw or raw.startswith("/"):
                continue
            # Clean to a repo-relative path for the on-disk join. Do NOT
            # lower-case for the filesystem check (git is case-sensitive;
            # the join must use the path as authored).
            rel = raw.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            rel = rel.lstrip("/")
            if not rel:
                continue
            key = rel.lower()
            if key in seen:
                continue
            seen.add(key)
            # A discovery-prefixed path (proj_<id>/<label>/<rel>) that the
            # planner copied verbatim into machine_plan will NOT resolve at
            # repo_root/<raw> against the single-project clone. Treat the path
            # as PRESENT if ANY prefix-stripped candidate resolves, so a real
            # file is never mis-flagged as a hallucination (#492 shape). A
            # genuinely invented path resolves under no candidate → still flagged.
            if not any(
                os.path.exists(os.path.join(repo_root, cand))
                for cand in _plan_verify_relpath_candidates(rel)
            ):
                missing.append(raw)
    return missing


def _suggest_real_paths(
    repo_root: str,
    missing: list[str],
    limit: int = 3,
) -> dict[str, list[str]]:
    """For each hallucinated path, the closest REAL repo file(s) by basename
    similarity — so a plan-verify retry can point the planner AT reality
    ("ScormPackageProcessingService.cs → CuzFilesUploadingController.cs")
    instead of only naming what is absent (which lets the planner re-hallucinate
    the same plausible name, the spec_dbca437 cascade). Best-effort; {} on any
    failure — a suggestion is a bonus, never a blocker."""
    import difflib  # noqa: PLC0415

    from workspace.child_env import scrubbed_run  # noqa: PLC0415
    if not missing or not repo_root or not os.path.isdir(repo_root):
        return {}
    try:
        out = scrubbed_run(["git", "ls-files"], cwd=repo_root,
                             capture_output=True, text=True, timeout=30)
        real = [f for f in out.stdout.splitlines() if f.strip()]
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("claude_runner").debug(
            "suggest_real_paths_failed", error=str(e)[:120])
        return {}
    if not real:
        return {}
    by_base: dict[str, list[str]] = {}
    for f in real:
        by_base.setdefault(_path_basename_no_ext(f), []).append(f)
    bases = list(by_base.keys())
    sugg: dict[str, list[str]] = {}
    for m in missing:
        mb = _path_basename_no_ext(m)
        if not mb:
            continue
        picks: list[str] = []
        seen: set[str] = set()
        for cb in difflib.get_close_matches(mb, bases, n=limit, cutoff=0.4):
            for p in by_base.get(cb, [])[:1]:
                if p not in seen:
                    seen.add(p)
                    picks.append(p)
        if picks:
            sugg[m] = picks[:limit]
    return sugg


def _path_basename_no_ext(path: str) -> str:
    """Return the lowercased basename of a path with its extension
    stripped. e.g. `src/app/Tokens.ts` → `tokens`. Empty string for
    falsy inputs."""
    if not path:
        return ""
    base = path.rsplit("/", 1)[-1]
    if "." in base:
        base = base.rsplit(".", 1)[0]
    return base.lower()


def _path_immediate_parent(path: str) -> str:
    """Return the lowercased immediate parent directory of a path.
    Empty string for top-level files or empty input.

    e.g. `src/app/core/tokens/design-tokens.ts` → `tokens`
         `package.json`                          → ``
         `src/foo.ts`                            → `src`
    """
    if not path:
        return ""
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return ""
    return parts[-2].lower()


def _diff_plan_vs_actual(
    expected_files: list[str], changed_files: list[str],
) -> list[str]:
    """Return the list of expected files that are NOT present in
    changed_files. Two-tier matching:

      1. Exact match — actual path equals expected, or actual path
         ends with `/expected` (handles planner-emitted relative paths
         when the repo root is the same directory).

      2. Fuzzy match — actual path's basename (sans extension)
         equals the expected basename AND the actual path shares at
         least ONE parent directory component with the expected path.
         This accepts reasonable path drift (e.g. planner says
         `design-tokens.ts`, executor writes `design-tokens.scss`
         in the same `tokens/` dir; or planner says
         `src/components/Card.tsx`, executor writes
         `src/components/card.tsx` with case mismatch).

    Without fuzzy match (added 2026-05-06), customers with todos like
    "extract the design system" hit the plan-completion gate at 67%
    missing because the executor legitimately interpreted file paths
    differently than the planner specified — e.g. plan said
    `design-tokens.ts`, executor produced `design-tokens.scss` plus
    a tailwind config, all in `src/app/core/tokens/`. Same intent,
    different exact paths. The gate now accepts this as a match.

    Deduplicated, original order of expected_files preserved.
    """
    if not expected_files:
        return []
    actual_norm = [_norm_repo_path(c) for c in (changed_files or [])]
    # Pre-compute basename + immediate-parent for the fuzzy pass.
    actual_meta = [
        (a, _path_basename_no_ext(a), _path_immediate_parent(a))
        for a in actual_norm
    ]
    missing: list[str] = []
    seen: set[str] = set()
    for raw in expected_files:
        exp = _norm_repo_path(raw)
        if not exp or exp in seen:
            continue
        seen.add(exp)

        # Tier 1 — exact / suffix match.
        hit = any(a == exp or a.endswith("/" + exp) for a, _, _ in actual_meta)
        if hit:
            continue

        # Tier 2 — fuzzy: same basename (sans extension) AND same
        # immediate parent directory. Using the IMMEDIATE parent (not
        # any shared dir) is what distinguishes "same intent, drifted
        # extension" from "common filename in unrelated subtrees".
        # Top-level files (no parent at all) match on basename alone.
        exp_base = _path_basename_no_ext(exp)
        exp_parent = _path_immediate_parent(exp)
        if exp_base:
            for _a, a_base, a_parent in actual_meta:
                if a_base != exp_base:
                    continue
                if exp_parent == a_parent:
                    hit = True
                    break
        if not hit:
            missing.append(raw)
    return missing


def _plan_gate_should_block(
    *,
    expected_count: int,
    missing_count: int,
    changed_count: int,
    block_ratio: float = 0.5,
) -> bool:
    """Decide whether a partially-applied plan should BLOCK the push.

    A plan is "broken/incomplete" (block) when the executor edited NONE of
    the planned files, produced literally nothing, or missed a MAJORITY
    (miss_ratio > block_ratio) of them. Below that threshold it's treated as
    benign over-scope (planner over-listed; executor edited fewer) → warn,
    not block — handled by the caller.

    2026-06-17 fix: a green build is NOT a reason to ship a majority-miss.
    Pre-fix the high-miss breach was excused when preflight was green, which
    shipped a real no-op (1 of 3 files edited, still compiled, textarea never
    rendered). "Builds" != "plan satisfied" (CLAUDE.md Law #6). So build
    color is intentionally NOT an input here.

    Pure function so the decision is unit-testable in isolation.
    """
    if changed_count == 0:
        return True  # catastrophic — executor produced nothing
    if expected_count <= 0:
        return False
    edited_from_expected = expected_count - missing_count
    miss_ratio = missing_count / expected_count
    return edited_from_expected == 0 or miss_ratio > block_ratio


def _plan_verifiability_gate(plan_machine: dict) -> dict | None:
    """Thin seam wrapper for the plan-verifiability gate (plan-verifiability,
    DARK — slice 2). All logic + the fail-open live in the PURE
    ``plan_verifiability.gate_plan_machine``; here we only turn a BLOCK into the
    runner's PLAN_VERIFY_FAILED result shape (so an unverifiable plan takes the
    identical PLAN_REPAIR path). Returns None to PROCEED (the inert default).
    FAIL-OPEN: any error → None — the gate is never worse than today."""
    try:
        from v2 import plan_verifiability as _pv  # noqa: PLC0415 (lazy, pure)
        blocked = _pv.gate_plan_machine(plan_machine)
        if blocked is None:
            return None
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("claude_runner").warning(
            "plan_verifiability_gate_block", reason=str(blocked["reason"])[:200])
        return {
            "error": blocked["error"],
            "result": {
                "ok": False, "response": blocked["response"],
                "pr_url": None, "branch": None, "files_changed": [],
                "error": blocked["error"],
                "error_code": blocked["error_code"],
            },
        }
    except Exception as e:  # noqa: BLE001 — gate bug must NEVER block execution
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("claude_runner").debug(
            "plan_verifiability_gate_skip", error=str(e)[:160])
        return None


def _new_stuck_context() -> dict:
    return {
        "bash_history": [],        # list[str] — normalized recent bash cmds
        "fs_failures": [],         # list[str] — recent read/write "not found" paths
        "fired": set(),            # which patterns already triggered (names)
        "np_calls": [],            # list[tuple] — recent (tool, args-sig) for no-progress (P4)
        "np_idle": 0,              # tool-calls since the last write_file (P4)
    }


def _normalize_bash(cmd: str) -> str:
    """Collapse whitespace and drop a trailing ` | head -N` noise so
    near-identical commands cluster under one signature."""
    if not cmd:
        return ""
    c = " ".join(cmd.strip().split())
    # head/tail truncation is incidental — strip it for clustering.
    for suffix in (" | head", "| head", " | tail", "| tail"):
        idx = c.find(suffix)
        if idx > 0:
            c = c[:idx].rstrip()
            break
    return c.lower()


def _conversation_path(workspace_path: str) -> str:
    """Live INSIDE .git/ so git status / git add never sees this file.
    Critical: do NOT put it at the workspace root — `git add -A` would
    stage it and ship it as part of the customer's PR.
    .git/ is ignored by git itself; survives across `git reset --hard`
    (auto-retry rollback) which only touches tracked files. Cleanup
    happens with the workspace dir at spec finalize."""
    git_dir = os.path.join(workspace_path, ".git")
    if os.path.isdir(git_dir):
        return os.path.join(git_dir, "_squadcode_conversation.json")
    # Fallback during very-first call before clone (.git doesn't exist
    # yet). Use a hidden sibling that we'll also gitignore.
    return os.path.join(workspace_path, ".squadcode_conversation.json")


def _estimate_message_tokens(messages: list[dict]) -> int:
    """Rough token estimate: ~4 chars/token over the JSON-serialized
    body of every message. Generous overcount; trimming uses this as
    a soft budget, not a precise measurement."""
    try:
        import json as _ej
        return sum(len(_ej.dumps(m, ensure_ascii=False)) // 4 for m in messages)
    except Exception:
        return 0


def _trim_messages(messages: list[dict], max_tokens_estimate: int = 150_000) -> list[dict]:
    """Keep the system message + most recent rounds. Drops oldest
    non-system messages first (typically early file reads + their
    tool_results) until estimated tokens fit the budget. Anthropic's
    context window is 200K; we trim to 150K so cache breakpoints +
    new task injection have headroom."""
    if not messages:
        return messages
    sys_msg = messages[0] if messages[0].get("role") == "system" else None
    rest = list(messages[1:] if sys_msg else messages)
    while rest and _estimate_message_tokens(([sys_msg] if sys_msg else []) + rest) > max_tokens_estimate:
        rest.pop(0)
    return ([sys_msg] if sys_msg else []) + rest


# ── In-loop context compaction (P0 cost lever, 2026-07-16) ─────────────
# The executor re-sends the ENTIRE growing message history every round, so a
# 30-round loop pays for the same early file dumps 30 times — quadratic token
# growth (measured: execution input climbs 12.8K→17.3K tok/round on one spec).
# The leaked lean agents COMPACT ("when context fills, it's summarised — you
# don't start over"). This does the safe version: when the running context
# balloons past a trigger, replace the CONTENT of the OLDEST tool-result
# messages with a short stub (keeping the most recent ones full). Every
# message is preserved — so tool_use/tool_result pairing stays intact for
# Anthropic — only stale tool-output BODIES shrink. Live flag, default OFF.
_COMPACT_TRIGGER_TOKENS   = 50_000   # 2026-07-18: 110K→50K. Founder cost review
                                     # of the Acme 3-repo spec (16.9M exec
                                     # tokens): median exec call = 51K tokens, so
                                     # at the old 110K trigger 80% of the 273
                                     # rounds NEVER compacted and re-sent stale
                                     # tool/file bodies every round. 50K engages
                                     # on the median while KEEPING the last N
                                     # tool-results full (the model can re-read a
                                     # range). Ops-tunable live (no redeploy) via
                                     # `executor_compaction_trigger`.
_COMPACT_KEEP_RECENT_TOOL = 6        # keep the last N tool-results full
_COMPACT_TRIGGER_BOUNDS   = (20_000, 200_000)  # clamp: never gut every round
_COMPACT_STUB = (
    "[older tool output elided to save context — re-read the file/range "
    "with read_file if you need it again]"
)


def _executor_compaction_on() -> bool:
    """True when in-loop executor compaction is enabled. Live flag, default
    ON (locked in 2026-07-18 — prod ran it on a DB row since 07-17; this pins
    the live truth in code). The flag remains the kill switch; a flag-store
    hiccup falls back to the locked-in default. Never raises."""
    try:
        from flags import is_on
        return is_on("executor_compaction", default=True)
    except Exception:
        return True


def _executor_compaction_trigger() -> int:
    """Token threshold above which stale tool bodies are stubbed. Ops-tunable
    (`executor_compaction_trigger`), clamped to a safe range so it can never be
    set to 0 (which would stub every round and starve the executor). Never
    raises."""
    try:
        from flags import get as _flag_get
        raw = _flag_get("executor_compaction_trigger", default=str(_COMPACT_TRIGGER_TOKENS))
        val = int(str(raw).strip())
    except Exception:
        return _COMPACT_TRIGGER_TOKENS
    lo, hi = _COMPACT_TRIGGER_BOUNDS
    return max(lo, min(hi, val))


def _compact_executor_messages(messages: list[dict]) -> list[dict]:
    """Stub the oldest tool-result bodies once the running context exceeds the
    trigger budget, keeping the most recent ones full. Preserves message count
    and structure (only shrinks stale tool-output strings). Mutates in place
    and returns the list. Flag-gated, never raises."""
    if not messages or not _executor_compaction_on():
        return messages
    try:
        if _estimate_message_tokens(messages) <= _executor_compaction_trigger():
            return messages
        tool_idxs = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if len(tool_idxs) <= _COMPACT_KEEP_RECENT_TOOL:
            return messages
        for i in tool_idxs[:-_COMPACT_KEEP_RECENT_TOOL]:  # all but the last N
            c = messages[i].get("content")
            if isinstance(c, str) and len(c) > len(_COMPACT_STUB) and c != _COMPACT_STUB:
                messages[i]["content"] = _COMPACT_STUB
    except Exception:
        return messages
    return messages


def _load_persistent_conversation(workspace_path: str) -> list[dict] | None:
    """Load saved messages from the workspace. Returns None when no
    file exists (= first todo for this spec/project) OR when the file
    is corrupt (caller falls back to fresh conversation)."""
    p = _conversation_path(workspace_path)
    if not os.path.isfile(p):
        return None
    try:
        import json as _lj
        with open(p) as f:
            data = _lj.load(f)
        msgs = data.get("messages") if isinstance(data, dict) else None
        if isinstance(msgs, list) and msgs:
            return msgs
        return None
    except Exception as _le:
        print(f"[claude_runner] persistent conversation load failed (treating as fresh): {_le}", flush=True)
        return None


def _save_persistent_conversation(workspace_path: str, messages: list[dict]) -> None:
    """Atomically write the trimmed conversation back to the workspace.
    Caller (workspace_pool.cleanup_workspace) deletes the whole
    workspace dir after spec finalize — this file goes with it."""
    if not messages:
        return
    try:
        import json as _sj
        trimmed = _trim_messages(messages)
        payload = {
            "version":  1,
            "saved_at": datetime.datetime.now(timezone.utc).isoformat(),
            "messages": trimmed,
        }
        p = _conversation_path(workspace_path)
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            _sj.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, p)
        print(
            f"[claude_runner] persistent conversation saved: {len(trimmed)} messages "
            f"(~{_estimate_message_tokens(trimmed):,} est tokens) → {p}",
            flush=True,
        )
    except Exception as _se:
        print(f"[claude_runner] persistent conversation save failed (non-fatal): {_se}", flush=True)


async def _collapse_conversation_for_completed_todo(
    *,
    workspace_path: str,
    prior_message_count: int,
    all_messages: list[dict],
    todo_description: str,
    user_feedback: str,
    files_changed: list[str],
    branch: str,
    commit_sha: str,
    error: str,
    ok: bool,
    spec_id: str | None,
    project_id: str | None,
    tenant_id: str | None,
    todo_id: str | None,
) -> None:
    """A3 (founder rule 2026-05-12): collapse THIS todo's new messages
    into one summary system message before persisting.

    Without this, every successive todo loads the full transcript of all
    prior todos — observed on spec_3f87754809a2415b: 43 → 336 messages
    / ~117K tokens by todo 10, multiplying every executor round's Bedrock
    input.

    The summary MUST contain (founder requirement):
      • What the todo was (description)
      • All user feedback (revise/approval/redirect)
      • The result (files changed, branch, error)
    Plus 3-5 LLM-generated bullets on key decisions for the next todo.

    Code state lives in workspace files, not the transcript — dropping
    raw tool calls does NOT lose what was done, only what was discussed.

    On any error, the prior full-save remains intact (caller saved it
    already). Non-fatal — never raises.
    """
    try:
        if prior_message_count is None or prior_message_count >= len(all_messages):
            return  # nothing new to collapse

        new_messages = all_messages[prior_message_count:]
        if not new_messages:
            return

        # ── Deterministic header (facts that don't need an LLM) ──
        lines: list[str] = [f"## Todo summary — {todo_id or '?'}"]
        if todo_description:
            lines.append(f"**Description:** {todo_description.strip()[:600]}")
        if user_feedback:
            lines.append(f"**User feedback:** {user_feedback.strip()[:2000]}")
        lines.append(f"**Result:** {'success' if ok else 'failed'}")
        if files_changed:
            _flist = ", ".join(files_changed[:25])
            lines.append(f"**Files changed ({len(files_changed)}):** {_flist}")
        elif ok:
            lines.append("**Files changed:** none (no edits needed for this project)")
        if branch:
            lines.append(f"**Branch:** {branch}")
        if commit_sha:
            lines.append(f"**Commit:** {commit_sha[:12]}")
        if error:
            lines.append(f"**Error:** {error.strip()[:600]}")

        # ── Optional LLM bullets: key decisions / patterns ──
        # Cheap metadata-stage model — won't add real cost.
        try:
            import litellm

            from cost import context as _cost_ctx_sum

            # Concatenate just assistant text + user (intervention) text;
            # drop tool calls/results which carry no decision content.
            _slice = []
            for m in new_messages:
                role = m.get("role")
                if role not in ("assistant", "user"):
                    continue
                c = m.get("content")
                if isinstance(c, str) and c.strip():
                    _slice.append(f"{role}: {c[:800]}")
                elif isinstance(c, list):
                    for block in c:
                        if isinstance(block, dict) and block.get("type") == "text":
                            _slice.append(f"{role}: {(block.get('text') or '')[:800]}")
            conv_text = "\n\n".join(_slice)[:12000]

            if conv_text:
                _model, _provider = _get_litellm_model("metadata")
                _tok = _cost_ctx_sum.set_context(
                    spec_id=spec_id, todo_id=todo_id,
                    project_id=project_id, tenant_id=tenant_id,
                    stage="conversation_summary",
                )
                try:
                    # ── 2026-05-25 explicit-charge (Option B) ──
                    from cost.explicit_charge import (  # noqa: PLC0415
                        charge_completion,
                        mark_skip_hook_charge,
                    )
                    _summary_kwargs = {
                        "model": _model,
                        "max_tokens": model_out_limit(_model),
                        # Kimi K2 thinking variants 400 on temperature != 1.0;
                        # _safe_temperature pins kimi-k2* to 1.0, others to 0.
                        "temperature": _safe_temperature(_model, 0),
                        "messages": [{
                            "role": "user",
                            "content": (
                                "Summarize this coding session's key decisions in 3–5 short bullets. "
                                "Focus on: architectural choices, conventions discovered, code patterns, "
                                "constraints learned. Drop file lists, tool noise, refusals, prompts.\n\n"
                                f"{conv_text}"
                            ),
                        }],
                    }
                    mark_skip_hook_charge(_summary_kwargs)
                    import time as _t_sum  # noqa: PLC0415
                    _t0_sum = _t_sum.perf_counter()
                    _summary_req = await litellm.acompletion(**_summary_kwargs)
                    charge_completion(
                        kwargs=_summary_kwargs,
                        resp=_summary_req,
                        latency_ms=int(
                            (_t_sum.perf_counter() - _t0_sum) * 1000
                        ),
                    )
                finally:
                    _cost_ctx_sum.reset(_tok)
                _bullets = ""
                try:
                    _bullets = (_summary_req.choices[0].message.content or "").strip()
                except Exception:
                    _bullets = ""
                if _bullets:
                    lines.append("**Key decisions:**")
                    lines.append(_bullets[:1800])
        except Exception as _llm_err:
            print(f"[summary] LLM bullets failed (non-fatal): {_llm_err}", flush=True)

        # ── Replace this todo's new messages with one summary system msg ──
        summary_msg = {
            "role": "system",
            "content": "\n".join(lines),
        }
        collapsed = list(all_messages[:prior_message_count]) + [summary_msg]
        _save_persistent_conversation(workspace_path, collapsed)
        print(
            f"[summary] collapsed {len(new_messages)} msgs → 1 summary "
            f"(workspace={workspace_path[-40:]} ok={ok} files={len(files_changed)})",
            flush=True,
        )
    except Exception as _e:
        print(f"[summary] collapse failed (non-fatal, full save kept): {_e}", flush=True)


def _truncate_tool_args_for_log(args: dict, max_value_chars: int = 500) -> dict:
    """Cap each arg value at max_value_chars so a write_file with a 50KB
    body doesn't bloat llm_decisions. Founder rule: log args, but persist
    a forensically-useful preview, not the full payload."""
    if not isinstance(args, dict):
        return {}
    out: dict = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) > max_value_chars:
            out[k] = v[:max_value_chars] + f"… (+{len(v) - max_value_chars} chars)"
        else:
            out[k] = v
    return out


def _detect_stuck_patterns(
    sctx: dict, tool_name: str, tool_inputs: dict, tool_result: str,
) -> str | None:
    """Update rolling counters and return an intervention message if a
    pattern fires (once per pattern per run). Returns None otherwise.

    The intervention is factual and strategy-oriented — no corporate
    rhetoric, no blame. It states what was observed and lists
    concrete alternative approaches the model should try.
    """
    result_text = (tool_result or "")[:400].lower()
    fired = sctx["fired"]

    # ── 1. brute-force retry on bash ─────────────────────────────
    if tool_name == "bash" and "brute_force_bash" not in fired:
        norm = _normalize_bash(tool_inputs.get("command", ""))
        if norm:
            hist = sctx["bash_history"]
            hist.append(norm)
            if len(hist) > _STUCK_HISTORY_WINDOW:
                del hist[:-_STUCK_HISTORY_WINDOW]
            count_same = sum(1 for c in hist if c == norm)
            if count_same >= _STUCK_SAME_CMD_THRESHOLD:
                fired.add("brute_force_bash")
                return (
                    "⚠️ Stuck-pattern detected: you have run the same "
                    f"bash command {count_same} times in this run:\n\n"
                    f"    {tool_inputs.get('command', '')[:200]}\n\n"
                    "The result has not changed. Repeating it will not "
                    "help. Try a different approach:\n"
                    "- List the directory first (`list_dir`) to see "
                    "what actually exists.\n"
                    "- Use `read_file` on a file you have already "
                    "confirmed exists, and trace from there.\n"
                    "- Widen your search (drop filters, use `find . "
                    "-type f -name '*keyword*'` or `git ls-files | "
                    "grep keyword`).\n"
                    "- If you were looking for a file by name, search "
                    "for a unique string inside it instead (`grep -rn "
                    "'ClassName' .`).\n"
                    f"Do NOT run the same command a {count_same + 1}th time."
                )

    # ── 2. file-not-found spiral on read/write ───────────────────
    if tool_name in ("read_file", "write_file") and "fs_not_found" not in fired:
        is_not_found = (
            "file not found" in result_text
            or "file not found for patch" in result_text
        )
        path = tool_inputs.get("path") or tool_inputs.get("file_path") or ""
        if is_not_found and path:
            sctx["fs_failures"].append(path)
            if len(sctx["fs_failures"]) > _STUCK_HISTORY_WINDOW:
                del sctx["fs_failures"][:-_STUCK_HISTORY_WINDOW]
            if len(sctx["fs_failures"]) >= _STUCK_NOT_FOUND_THRESHOLD:
                recent = sctx["fs_failures"][-_STUCK_NOT_FOUND_THRESHOLD:]
                fired.add("fs_not_found")
                return (
                    f"⚠️ Stuck-pattern detected: {len(sctx['fs_failures'])} "
                    "consecutive read/write calls returned 'file not "
                    "found'. Most recent paths tried:\n\n"
                    + "\n".join(f"  - {p}" for p in recent)
                    + "\n\nYou are guessing paths. Stop and discover "
                    "them first:\n"
                    "- `list_dir` on the project root, then drill down.\n"
                    "- `git ls-files | grep <keyword>` to find files "
                    "by fragment of their name.\n"
                    "- `grep -rn '<classname or unique string>' .` to "
                    "find a file by its contents.\n"
                    "Do NOT attempt another `read_file` or `write_file` "
                    "until you have confirmed the path with `list_dir` "
                    "or `git ls-files`."
                )
        else:
            # Reset the streak when a read/write succeeds — not-found
            # pattern is about *consecutive* failures.
            if not is_not_found:
                sctx["fs_failures"].clear()

    return None


# ── No-progress early-stop (P4) ───────────────────────────────────────
# The nudge-only stuck detector above misses the classic 40-round thrash:
# re-reading/re-grepping files that DO exist, never editing. That burns a full
# round budget then fails the zero-file-change gate → a retry that thrashes
# again. This catches it and breaks fast. Gated by SQ_NO_PROGRESS_STOP (default
# OFF — flip ON on staging to capture the ~35-50 min/build saving). Both signals
# are nothing-to-lose, so breaking discards no real work.
_NO_PROGRESS_STOP_ENABLED = (
    (os.getenv("SQ_NO_PROGRESS_STOP", "") or "").strip().lower()
    in {"1", "true", "yes", "on"}
)
_NO_PROGRESS_MAX_IDLE = 14    # tool-calls with zero write_file → exploring, not editing
_NO_PROGRESS_MAX_REPEAT = 4   # identical (tool, args) call repeated → pure waste

# ── Per-round executor LLM-call timeout (watchdog) ──────────────────
# Was a hardcoded 180s. Reasoning models (GLM-5.2, Kimi-K2.7,
# DeepSeek-reasoner) spend a large, variable share of each round on
# `reasoning_content` before emitting tool-calls/edits. On hard todos a
# single legitimate round exceeds 180s → the watchdog killed it every
# cycle → repeated "LLM timeout on round N — retrying" → 0 productive
# rounds → no PR. Confirmed 2026-06-21: every failed Acme funnel
# todo (2 & 4) was 4× back-to-back 180s timeouts (exactly 180s apart),
# last one ~1s before the rounds=0 result. 600s gives the reasoning
# tail room while still bounding a truly hung call. Env-overridable.
try:
    _EXECUTOR_LLM_TIMEOUT = int(os.getenv("SQ_EXECUTOR_LLM_TIMEOUT", "600") or "600")
except ValueError:
    _EXECUTOR_LLM_TIMEOUT = 600


def _no_progress_reason(sctx: dict, *, max_idle: int = _NO_PROGRESS_MAX_IDLE,
                        max_repeat: int = _NO_PROGRESS_MAX_REPEAT) -> str | None:
    """Return a reason to STOP a thrashing executor early, else None (P4).

    Two safe signals (both mean nothing-to-lose, so breaking discards no work):
      • the same (tool, args) call repeated >= max_repeat times — pure waste;
      • >= max_idle consecutive tool-calls with zero write_file — explored,
        never wrote (the dominant cause of the 39-40 round thrash-to-cap).
    Pure + unit-tested; the call site is gated by SQ_NO_PROGRESS_STOP."""
    calls = sctx.get("np_calls") or []
    if calls:
        last = calls[-1]
        if sum(1 for c in calls if c == last) >= max_repeat:
            return (f"repeated the same {last[0]} call {max_repeat}+ times "
                    "with no new outcome")
    if int(sctx.get("np_idle") or 0) >= max_idle:
        return (f"{sctx.get('np_idle')} consecutive tool-calls without writing "
                "any file (exploring, not editing)")
    return None


def _quick_build_check(cwd: str, bctx: dict) -> str | None:
    """Run a quick build check. Returns error string or None if OK."""
    cmd = bctx.get("build_cmd")
    if not cmd:
        return None

    result = safe_run(cmd, cwd=cwd, deadline_seconds=1800)
    if result.watchdog_fired:
        bctx["last_build_ok"] = False
        return "Build watchdog fired — build command is hung (likely pipe-deadlock)."
    if result.returncode == 0:
        bctx["last_build_ok"] = True
        return None
    bctx["last_build_ok"] = False
    # "executable not found" surfaces via safe_run's error field; bail silently
    # like the old FileNotFoundError branch did.
    if "executable not found" in (result.error or ""):
        return None
    return (result.stderr or result.stdout)[-800:]


# ── Tool execution ────────────────────────────────────────────────────

def _rails_hook(surface: str, *args, **kwargs) -> None:
    """A+++ 2.4 destructive-action rails, SHADOW mode — log-only, never
    blocks. Fail-open backstop: a rail (or even its import) crashing must
    never affect execution. All logic lives in v2/exec_rails.py."""
    try:
        from v2 import exec_rails  # noqa: PLC0415 — lazy: avoids import cycle
        getattr(exec_rails, surface)(*args, **kwargs)
    except Exception as _rails_err:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("exec_rails").warning(
            "exec_rails_hook_swallowed", surface=surface,
            error=f"{type(_rails_err).__name__}: {str(_rails_err)[:200]}",
        )


def _exec_tool(name: str, inputs: dict, cwd: str, bctx: dict = None) -> str:
    try:
        # ── Screenshot-into-the-loop tool ──────────────────────────────
        # Captures a live preview URL via Playwright + runs vision-LLM
        # analysis. Gives the agent eyes on what its changes actually
        # look like, instead of guessing from code alone.
        if name == "screenshot":
            try:
                import asyncio as _ss_asyncio  # noqa: PLC0415

                from v2.tools.screenshot_tool import screenshot_url  # noqa: PLC0415
                _url = (inputs.get("url") or "").strip()
                _route = (inputs.get("route") or "").strip()
                _wait = (inputs.get("wait_for") or "").strip() or None
                _brand = (inputs.get("brand_reference") or "").strip() or None
                if not _url:
                    return "[screenshot tool error: url is required]"
                # _exec_tool runs in a sync context inside a running event
                # loop (claude_runner uses asyncio.get_event_loop in the
                # outer loop). Use asyncio.run_coroutine_threadsafe-style
                # safe execution via a dedicated thread + new loop, OR
                # detect the loop and use create_task. Simplest: run
                # the coroutine in a new event loop in a thread.
                import concurrent.futures as _cf  # noqa: PLC0415

                def _run() -> str:
                    return _ss_asyncio.run(
                        screenshot_url(
                            _url,
                            route=_route,
                            wait_for=_wait,
                            brand_reference=_brand,
                        )
                    )
                with _cf.ThreadPoolExecutor(max_workers=1) as _ex:
                    return _ex.submit(_run).result(timeout=180)
            except Exception as _screen_err:
                return (
                    f"[screenshot tool failed: "
                    f"{type(_screen_err).__name__}: {str(_screen_err)[:200]}]"
                )

        # ── Cross-project atlas tools ─────────────────────────────────
        # Atlas tools (atlas_lookup, atlas_endpoint, atlas_table) are
        # built at runtime by `run_claude_code` and stashed on bctx.
        # They give the executor the same cross-project knowledge graph
        # the analyzer/planner have — without it, the executor relies
        # solely on grep/read_file in the local clone and cannot see
        # sibling-project endpoints/tables/files.
        if name.startswith("atlas_") and isinstance(bctx, dict):
            _atlas_tools = bctx.get("atlas_tools_by_name") or {}
            _at = _atlas_tools.get(name)
            if _at is not None:
                try:
                    return _at.invoke(inputs)
                except Exception as _atlas_err:
                    return (
                        f"[error] atlas tool {name} failed: "
                        f"{type(_atlas_err).__name__}: {str(_atlas_err)[:200]}"
                    )
            # Atlas tool name but no binding — bctx wasn't populated.
            return f"[error] atlas tool {name} not bound in this run"
        if name == "bash":
            cmd     = inputs.get("command", "")
            # Default 1800s (30→600→1800: cold .NET+Angular builds took 905s,
            # 2026-04-22); builder hard cap 7200s. exec_build_budget: no rerun of
            # a build that already hung here; 600s cap when build check is off.
            timeout = int(inputs.get("timeout", 1800))
            _ebb_skip, timeout, _ebb_on = _ebb.guard(cmd, cwd, timeout, bctx)
            if _ebb_skip:
                return _ebb_skip
            # BLOCK git commit/push/add — only the runner controls git operations
            _cmd_lower = cmd.lower().strip()
            # ── No-deletion rule (founder 2026-05-21) ─────────────────
            # SquadCode never deletes or moves files. `git rm` / `git mv` would carry a file
            # removal into the PR. Old code is SUPERSEDED, not deleted — build the new path,
            # mark the old dead (@deprecated/[Obsolete]) and retire its entry point (route →
            # 404), leaving the file on disk. Backstopped again at commit (staged deletions are
            # restored), but reject here so the executor doesn't waste a round on it.
            if "git rm" in _cmd_lower or "git mv" in _cmd_lower:
                return ("⛔ BLOCKED: Squad never deletes or moves "
                        "files. To retire old code, SUPERSEDE it: build "
                        "the new path, switch callers, mark the old dead "
                        "(@deprecated/[Obsolete]) and retire its entry "
                        "point (route returns 404 / unexported). The file "
                        "and its body stay on disk — never deleted.")
            # Block git write operations
            if any(blocked in _cmd_lower for blocked in [
                "git commit", "git push", "git add", "git stash",
                "git reset --hard", "git checkout -b",
            ]):
                return "⛔ BLOCKED: Git operations are handled by the system after build passes. Focus on editing files and verifying the build."
            # Block credential exfiltration attempts
            if any(leak in _cmd_lower for leak in [
                "git remote -v", "git remote get-url", "cat .git/config",
                ".git/config", "git config --get", "credential",
            ]):
                return "⛔ BLOCKED: Git configuration is managed by the system."
            if (_ntb := _no_tests_guard.shell_block(cmd, bctx)): return _ntb  # 2026-11-09: no test file via shell

            # Builder sandbox path (authenticated). Agent + builder share the
            # /workspaces volume. W1 security: a sandbox failure FAILS the call
            # — no silent local run in the secrets-holding agent container —
            # unless SQ_BUILDER_LOCAL_FALLBACK=true. BUILDER_URL unset ⇒ local.
            from integrations import builder_client as _bc
            from utils import tool_output as _toc
            if _bc.should_use_builder(cwd):
                try:
                    _res = _bc.run_routed(cmd, cwd, timeout, caller="claude_runner.bash")
                except _bc.BuilderUnavailable as _bu:
                    return f"[error] {_bc.unavailable_message(_bu)}"
                if _res is not None:
                    if _ebb.after_builder_run(_ebb_on, cwd, cmd, _res, timeout):
                        return f"[error] Command timed out after {_res.duration_s or timeout}s (builder sandbox)"
                    _out, _err = _toc.clip(_res.stdout, 3000), _toc.clip(_res.stderr, 1000)  # head+tail+outcome lines
                    if _err and not _out:
                        return f"[stderr]\n{_err}"
                    return f"{_out}\n[stderr]\n{_err}" if _err else (_out or "(no output)")

            result = safe_run(
                cmd, shell=True, cwd=cwd,
                env=_CLEAN_ENV,  # strip credentials from subprocess environment
                deadline_seconds=timeout,
            )
            if result.watchdog_fired:
                _ebb.note_watchdog_timeout(_ebb_on, cwd, cmd, timeout)
                return f"[error] Command timed out after {timeout}s (killed by deadlock watchdog)"
            out = _toc.clip(result.stdout, 3000)  # head+tail+outcome lines
            err = _toc.clip(result.stderr, 1000)
            if err and not out:
                return f"[stderr]\n{err}"
            if err:
                return f"{out}\n[stderr]\n{err}"
            return out or "(no output)"

        elif name == "read_file":
            path    = inputs.get("path", "")
            _rails_hook("observe_read", path, ctx=bctx)  # A+++ 2.4 secrets rail (shadow)
            full    = os.path.normpath(os.path.join(cwd, path.lstrip("/")))
            if not full.startswith(os.path.normpath(cwd)):
                return f"⛔ BLOCKED: Path traversal detected: {path}"
            if not os.path.isfile(full):
                return f"❌ File not found: {path}"
            with open(full, "r", errors="replace") as f:
                lines = f.readlines()
            # Bug #74: protocol is 1-indexed; pre-fix offset=0 became -1
            # → lines[-1:] read the last line first. Clamp at 0 minimum.
            offset = max(0, int(inputs.get("offset", 1)) - 1)
            _limit_arg = inputs.get("limit")
            if _limit_arg is not None:
                limit = int(_limit_arg)          # explicit range — always honoured
            elif _lean_executor_on():
                # Lean mode: no `limit` given → page instead of dumping the
                # whole file (the #1 token/cache-thrash driver). The model can
                # ask for more with offset/limit, or grep for the exact symbol.
                limit = LEAN_READ_DEFAULT_LINES
            else:
                limit = len(lines)               # legacy heavy default
            chunk  = lines[offset:offset + limit]
            content = "".join(chunk)
            if len(content) > MAX_FILE_BYTES:
                content = content[:MAX_FILE_BYTES] + f"\n... [truncated at {MAX_FILE_BYTES} bytes]"
            # Lean paging hint: if we showed a window and there's more, say so
            # and tell the model the cheap way to continue.
            _shown_end = offset + len(chunk)
            if _lean_executor_on() and _shown_end < len(lines):
                content += (
                    f"\n... [ranged read: showing lines {offset + 1}-{_shown_end} "
                    f"of {len(lines)}. Call read_file(offset={_shown_end + 1}) to "
                    f"continue, or grep/search for the exact symbol instead of "
                    f"reading the whole file.]"
                )
            return content or "(empty file)"

        elif name == "write_file":
            path    = inputs.get("path", "")
            _rails_hook("observe_write", path, cwd, ctx=bctx)  # A+++ 2.4 write-confinement rail (shadow)
            full    = os.path.normpath(os.path.join(cwd, path.lstrip("/")))
            if not full.startswith(os.path.normpath(cwd)):
                return f"⛔ BLOCKED: Path traversal detected: {path}"

            # New .md: only a planned doc / a docs step's doc; stray .md + unplanned README overwrite refused
            if _dcb := _docs_create.write_guard(path, full, inputs, bctx):
                return _dcb
            _tb = _test_policy.write_block(path, bctx, exists=os.path.isfile(full))  # 2026-11-03
            if _tb:
                return _tb

            # ── 2026-05-09 HARD RULE — infrastructure files are forbidden ──
            # Memory `feedback_infra_files_forbidden.md`. Founder reaction
            # to repair-loop autonomously editing Dockerfile + nginx.conf
            # on a CourseCard-rebuild todo: "those files are major! if
            # the user doesn't ask very clearly and directly to edit them
            # then they're forbidden". Apply the guard here so EVERY
            # write_file call is checked, regardless of which tool / loop
            # invoked it.
            #
            # Allow ONLY if the original user task description explicitly
            # mentions the file by name OR contains a clear infra-edit
            # phrase. Otherwise refuse loud — the agent reads the refusal
            # and must stop trying.
            _infra_forbidden_patterns = (
                "dockerfile",          # Dockerfile, Dockerfile.*, *.Dockerfile
                "docker-compose",      # docker-compose*.yml
                "compose.yml",         # compose.yml (newer convention)
                "nginx.conf",          # nginx config
                ".github/workflows",   # CI/CD
                "/k8s/", "kubernetes/", "helm/", "chart.yaml",
                ".tf", ".tfvars",      # terraform
                "serverless.yml", "sam.yaml", "app.yaml",
                "procfile", "buildspec.yml",
            )
            _path_lc = path.lower().replace("\\", "/")
            _matched_infra = next(
                (p for p in _infra_forbidden_patterns if p in _path_lc),
                None,
            )
            # Also match top-level Dockerfile (case-sensitive, exact basename)
            _basename = _path_lc.rsplit("/", 1)[-1]
            if not _matched_infra and (
                _basename == "dockerfile"
                or _basename.startswith("dockerfile.")
                or _basename.endswith(".dockerfile")
            ):
                _matched_infra = "Dockerfile"
            if _matched_infra:
                _user_task = ""
                if isinstance(bctx, dict):
                    _user_task = (bctx.get("user_task") or "").lower()
                # Authorize only if the user task EXPLICITLY mentions
                # the file (by basename) OR an explicit infra-edit phrase.
                _explicit_phrases = (
                    "dockerfile", "docker-compose", "nginx", "k8s",
                    "kubernetes", "terraform", "github action", "github workflow",
                    "ci pipeline", "cd pipeline", "infra", "infrastructure",
                    "deploy config", "deployment config",
                    # Arabic
                    "البنية التحتية", "نشر", "دوكر",
                )
                _authorized = (
                    _basename and _basename in _user_task
                ) or any(p in _user_task for p in _explicit_phrases)
                if not _authorized:
                    print(
                        f"[write_file] BLOCKED infra file {path} — user task "
                        f"did not explicitly authorize infra edits. Pattern "
                        f"matched: {_matched_infra}",
                        flush=True,
                    )
                    return (
                        f"⛔ BLOCKED: `{path}` is an infrastructure file "
                        f"(Dockerfile / nginx / docker-compose / CI/CD / IaC). "
                        f"Editing these files requires the customer to "
                        f"EXPLICITLY name the file or request an infra "
                        f"change. The current task does not authorize this. "
                        f"DO NOT retry this edit. If you believe an infra "
                        f"change is necessary to complete the task, STOP "
                        f"and surface the diagnosis in your response so the "
                        f"customer can decide — do not edit silently."
                    )

            os.makedirs(os.path.dirname(full), exist_ok=True)

            # Save old content for rollback
            _old_content = ""
            if os.path.isfile(full):
                with open(full, "r", errors="replace") as f:
                    _old_content = f.read()

            old_str = inputs.get("old_str")
            new_str = inputs.get("new_str", "")
            content = inputs.get("content")

            if old_str is not None:
                # precise edit — search & replace
                if os.path.isfile(full):
                    with open(full, "r", errors="replace") as f:
                        existing = f.read()
                    if old_str not in existing:
                        # Factual, actionable hint. The common failure
                        # mode is the model guessing `old_str` from
                        # memory rather than from what the file
                        # currently contains (whitespace drift, prior
                        # edit already changed the region, wrong line
                        # ending). Tell the model exactly how to
                        # recover so it stops retrying the same miss.
                        # The stuck-detector still catches 3+ misses
                        # in a row; this hint prevents needing to.
                        _first_line = (old_str.splitlines() or [""])[0][:80]
                        return (
                            f"❌ old_str not found in {path}. No changes made.\n"
                            f"Your old_str starts with: {_first_line!r}\n"
                            f"Recovery: call read_file on {path} (with offset/limit "
                            f"if large) to see the CURRENT exact bytes, then "
                            f"copy the target region verbatim into old_str. "
                            f"Do NOT retype old_str from memory — whitespace, "
                            f"line endings, or a prior edit may have shifted it."
                        )
                    new_content = existing.replace(old_str, new_str, 1)
                else:
                    return (
                        f"❌ File not found for patch: {path}\n"
                        f"Recovery: the path does not exist in the working "
                        f"tree. Use list_dir on the parent directory, or "
                        f"`git ls-files | grep <name>`, to find the real "
                        f"location before writing. Do NOT guess another "
                        f"similarly-named path."
                    )
            elif content is not None:
                # Lean mode: a whole-file overwrite of an EXISTING non-trivial
                # file pays output tokens for every UNCHANGED line and defeats
                # prompt caching. Force the targeted old_str/new_str patch path.
                # New files and tiny files (≤ LEAN_FULL_WRITE_MAX_LINES) may
                # still be written whole — patching them buys nothing.
                if _lean_executor_on() and os.path.isfile(full):
                    _existing_lines = _old_content.count("\n") + 1
                    if _existing_lines > LEAN_FULL_WRITE_MAX_LINES:
                        return (
                            f"❌ Whole-file overwrite blocked (lean mode): {path} "
                            f"already exists ({_existing_lines} lines). Rewriting "
                            f"it pays for every unchanged line. Make a TARGETED "
                            f"edit instead: call write_file with old_str (the "
                            f"exact current text to replace, copied verbatim from "
                            f"a read_file) and new_str (the replacement). For "
                            f"several changes, make several targeted calls. "
                            f"Read the region first if you need the exact bytes."
                        )
                new_content = content
            else:
                return "❌ Provide either content or old_str/new_str"

            with open(full, "w") as f:
                f.write(new_content)

            # ── Post-edit: hook + record history + build check ──────
            # Run post-edit hook (lint/syntax check)
            try:
                from v2.hooks import run_post_edit_hook
                _hook_err = run_post_edit_hook(path, cwd)
                if _hook_err:
                    # Revert the edit — hook failed
                    with open(full, "w") as _rf:
                        _rf.write(_old_content)
                    return f"❌ {path} edit reverted — lint/syntax error:\n{_hook_err}\n\nFix the issue and try again."
            except ImportError:
                pass

            bctx["total_edits"] += 1
            bctx["edits_since_check"] += 1
            _edit_record = {"path": path, "old_content": _old_content, "new_content": new_content, "build_ok": None}
            bctx["edit_history"].append(_edit_record)

            # Check build every 2 edits (not every single one — too slow)
            if bctx["edits_since_check"] >= 2 and bctx.get("build_cmd"):
                bctx["edits_since_check"] = 0
                _berr = _quick_build_check(cwd, bctx)
                if _berr:
                    _edit_record["build_ok"] = False
                    return (
                        f"✅ {path} updated\n\n"
                        f"⚠️ BUILD FAILED after this edit. This edit (or the previous one) likely caused it.\n"
                        f"Fix the error below. If you can't fix it, revert this file by writing back the original content.\n"
                        f"```\n{_berr}\n```"
                    )
                else:
                    _edit_record["build_ok"] = True
                    return f"✅ {path} updated (build OK ✓)"

            return f"✅ {path} updated"

        elif name == "list_dir":
            path = inputs.get("path", ".")
            full = os.path.normpath(os.path.join(cwd, path.lstrip("/")))
            if not full.startswith(os.path.normpath(cwd)):
                return f"⛔ BLOCKED: Path traversal detected: {path}"
            if not os.path.isdir(full):
                return f"❌ Not a directory: {path}"
            items = sorted(os.listdir(full))
            lines = []
            for item in items[:100]:
                item_path = os.path.join(full, item)
                suffix    = "/" if os.path.isdir(item_path) else ""
                lines.append(f"{item}{suffix}")
            return "\n".join(lines) or "(empty)"

        else:
            return f"❌ Unknown tool: {name}"

    except Exception as e:
        return f"❌ Tool error: {str(e)[:200]}"


# ── Main runner ───────────────────────────────────────────────────────

def _tfu_runner_branch(branch: str, base_branch: str, task_id: str, project_id: str) -> tuple:
    """Thread follow-up on an OPEN PR (v2/thread_followup.py): work on that PR's
    branch (also the base) so the new commits land on the same PR."""
    from v2.thread_followup import runner_branch  # noqa: PLC0415
    return runner_branch(branch, base_branch, task_id, project_id)


def _gen_branch(short_name: str = "") -> str:
    from datetime import timezone as _tz
    ts = datetime.datetime.now(_tz.utc).strftime("%Y%m%d-%H%M%S")
    if slug := _ascii_branch_slug(short_name):  # ASCII [a-z0-9_] only (isalnum kept Arabic)
        return __import__("branding").branch(f"{ts}-{__import__('v2.same_repo', fromlist=['_']).unique_slug(slug)}")
    rand = ''.join(random.choices(string.ascii_lowercase, k=4))
    return __import__("branding").branch(f"{ts}-{rand}")


def _generate_task_metadata(task: str) -> dict:
    """
    Generate short_name, title, description from task text.
    Returns: {short_name, title, description}
    """
    # 2026-05-25 cleanup — drop the legacy _LitellmAnthropicShim and
    # call litellm.completion directly with the OpenAI-shape tool. The
    # shim was Anthropic-shape → OpenAI-shape translation scaffolding
    # for code that used to use the real Anthropic SDK; every call
    # already routes through litellm + stage_model_config, so removing
    # the indirection is a pure refactor. The tool schema lives in
    # v2.tool_schemas for parity with planner/spec_gen/analyzer/discovery.
    import litellm  # noqa: PLC0415

    from v2.tool_schemas import (  # noqa: PLC0415
        SUBMIT_METADATA_TOOL,
        reconstruct_metadata,
    )

    _model, _provider = _get_litellm_model("metadata")
    if not _model:
        return {"short_name": "", "title": "", "description": ""}

    # 2026-06-03 attribution fix: this function is called from inside
    # run_claude_code, which has set the billing context stage to
    # "execution". Without overriding, every cost row produced by THIS
    # call (success + failure) was logged as stage=execution even
    # though the model picked was the "metadata" chain. The admin
    # cost table then surfaced rows like
    #   `deepseek-v4-flash | failed | execution | 0 | 0 | — | $0`
    # confusingly attributing metadata-chain failures to the execution
    # stage. Push a child context here so the rows are honest.
    from cost import context as _cost_ctx_md  # noqa: PLC0415
    _md_stage_token = _cost_ctx_md.update(stage="metadata")
    try:
        from cost.explicit_charge import (  # noqa: PLC0415
            charge_completion,
            mark_skip_hook_charge,
        )
        # 2026-06-05 fix: thinking-mode models reject forced tool_choice
        # (verified live via DeepSeek direct API:
        #   `{"error": "Thinking mode does not support this tool_choice"}`
        # in 0.39s — full input charged, zero output).
        # tool_schemas.py:12 already documented this rule. Detect the
        # affected providers and drop to tool_choice="auto" + a
        # strong system message so the model still calls submit_metadata
        # without the 400. Bedrock Anthropic + Bedrock Mantle accept
        # forced tool_choice, so keep it for those.
        # 2026-06-10 — NEVER force tool_choice for metadata. The
        # provider/model-name allowlist (deepseek/kimi/glm-4.6/...) kept
        # missing cases (GLM-5, future thinking SKUs, model IDs that
        # don't string-match) → "Thinking mode does not support this
        # tool_choice" 400s (20 in the last 7 days). Forcing buys
        # nothing here: the strong system message already compels the
        # call, and metadata is a cheap, low-stakes output. tool_choice=
        # "auto" is accepted by EVERY provider. Zero-failed-call rule:
        # remove the entire failure class by removing the forcing.
        _md_messages = [
            {"role": "system", "content": (
                "You MUST call submit_metadata exactly once. Do not "
                "write any prose — the tool call IS your answer."
            )},
            {"role": "user", "content": (
                "Generate branch_name + commit_title + PR_description "
                "for this task. Call submit_metadata.\n\nTask:\n"
                f"{task[:2000]}"
            )},
        ]
        _md_tool_choice = "auto"
        _md_kwargs = {
            "model": _model,
            "max_tokens": model_out_limit(_model),
            # Kimi K2 thinking variants 400 on temperature != 1.0;
            # _safe_temperature pins kimi-k2* to 1.0, others to 0.
            "temperature": _safe_temperature(_model, 0),
            "messages": _md_messages,
            "tools": [SUBMIT_METADATA_TOOL],
            "tool_choice": _md_tool_choice,
            "stream": False,
        }
        try:
            _md_kwargs.update(_glm_kwargs(_model, _provider, "metadata"))
        except Exception:
            pass
        mark_skip_hook_charge(_md_kwargs)
        import time as _t_md  # noqa: PLC0415
        _t0_md = _t_md.perf_counter()
        resp = litellm.completion(**_md_kwargs)
        charge_completion(
            kwargs=_md_kwargs,
            resp=resp,
            latency_ms=int((_t_md.perf_counter() - _t0_md) * 1000),
        )

        # OpenAI tool_calls shape: resp.choices[0].message.tool_calls[]
        # → .function.name + .function.arguments (JSON string).
        msg = resp.choices[0].message
        for tc in (getattr(msg, "tool_calls", None) or []):
            fn = getattr(tc, "function", None)
            if not fn or getattr(fn, "name", "") != "submit_metadata":
                continue
            raw = getattr(fn, "arguments", "") or "{}"
            try:
                import json as _json  # noqa: PLC0415
                args = _json.loads(raw)
            except Exception:
                args = {}
            if isinstance(args, dict):
                return reconstruct_metadata(args)

        # Defensive — forced tool_choice should make this unreachable.
        print("[claude_runner] metadata generation: tool not called (using empty defaults)")
        return {"short_name": "", "title": "", "description": ""}
    except Exception as _e:
        print(f"[claude_runner] metadata generation failed: {_e}")
        return {"short_name": "", "title": "", "description": ""}
    finally:
        try:
            _cost_ctx_md.reset(_md_stage_token)
        except Exception:
            pass


def _realign_llm_call(messages: list) -> dict | None:
    """One focused completion that returns submit_realign tool args (or
    None) for the consumer→contract auto-realign at the commit gate.

    Modeled on the metadata call: resolve the execution model chain, force
    nothing (tool_choice=auto + a strong system message), charge the row
    under the execution stage, parse the single tool call. NEVER raises —
    a failed realign call must never block a commit (I1)."""
    try:
        import litellm  # noqa: PLC0415

        from v2.contracts.realign import REALIGN_TOOL  # noqa: PLC0415

        _model, _provider = _get_litellm_model("execution")
        if not _model:
            return None
        from cost import context as _cost_ctx_rl  # noqa: PLC0415
        _rl_token = _cost_ctx_rl.update(stage="execution")
        try:
            from cost.explicit_charge import (  # noqa: PLC0415
                charge_completion,
                mark_skip_hook_charge,
            )
            _rl_kwargs = {
                "model": _model,
                "max_tokens": model_out_limit(_model),
                "temperature": _safe_temperature(_model, 0),
                "messages": messages,
                "tools": [REALIGN_TOOL],
                "tool_choice": "auto",
                "stream": False,
            }
            try:
                _rl_kwargs.update(_glm_kwargs(_model, _provider, "execution"))
            except Exception:
                pass
            mark_skip_hook_charge(_rl_kwargs)
            import time as _t_rl  # noqa: PLC0415
            _t0_rl = _t_rl.perf_counter()
            resp = litellm.completion(**_rl_kwargs)
            charge_completion(
                kwargs=_rl_kwargs,
                resp=resp,
                latency_ms=int((_t_rl.perf_counter() - _t0_rl) * 1000),
            )
            msg = resp.choices[0].message
            for tc in (getattr(msg, "tool_calls", None) or []):
                fn = getattr(tc, "function", None)
                if not fn or getattr(fn, "name", "") != "submit_realign":
                    continue
                raw = getattr(fn, "arguments", "") or "{}"
                try:
                    import json as _json  # noqa: PLC0415
                    args = _json.loads(raw)
                except Exception:
                    return None
                return args if isinstance(args, dict) else None
            return None
        finally:
            try:
                _cost_ctx_rl.reset(_rl_token)
            except Exception:
                pass
    except Exception as _rl_e:  # noqa: BLE001
        print(
            f"[claude_runner] realign llm-call failed (non-fatal): "
            f"{type(_rl_e).__name__}: {str(_rl_e)[:160]}",
            flush=True,
        )
        return None


def _sibling_endpoints_block(tenant_id: str, workspace_id: str,
                             project_id: str, limit: int = 12) -> str:
    """A sample of the routes THIS repo already serves, pulled from atlas — so
    the executor CLONES the repo's real routing convention (attribute vs
    convention routing, controller prefix, casing, naming) instead of inventing
    one. 2026-07-23 experiment: when the executor sees the actual sibling
    endpoints it emits the contract route in the repo's exact style on the first
    try; prose alone left the style to a guess. Language-agnostic (atlas indexes
    every language's `kind='endpoint'` nodes). Best-effort; '' on any miss."""
    if not (tenant_id and workspace_id and project_id):
        return ""
    try:
        from atlas.db import producer_routes_for  # noqa: PLC0415
        rows = producer_routes_for(
            tenant_id, workspace_id=workspace_id, project_id=project_id,
            limit=200) or []
    except Exception:
        return ""
    seen: set[str] = set()
    lines: list[str] = []
    for r in rows:
        m = (r.get("method") or "").upper()
        p = r.get("path") or ""
        if not (m and p):
            continue
        key = f"{m} {p}"
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"  {key}")
        if len(lines) >= limit:
            break
    if not lines:
        return ""
    return (
        "EXISTING ENDPOINTS THIS REPO ALREADY SERVES (from the live index) — "
        "declare your new endpoint the SAME way these are declared: match their "
        "routing mechanism (attribute route vs convention), any controller/base "
        "prefix, the path casing, and the method-naming style. Do NOT introduce "
        "a routing style this repo doesn't already use:\n"
        + "\n".join(lines) + "\n\n"
    )


def _contract_law_for_executor(pr_meta: dict | None, project_id: str,
                               project: dict | None = None) -> str:
    """The exact-route CONTRACT LAW block for this repo's todo — prepended to
    the executor's task so it builds the contracted endpoints on the FIRST try
    and never diverges.

    2026-07-23 founder directive: the cross-repo contract is produced BEFORE any
    execution, so there must be no wrong execution to catch at finalize (which
    wastes a whole task's tokens then re-does). route_lock is the safety net;
    THIS is prevention — the executor sees the exact method+path as law AND the
    repo's real sibling endpoints to clone, before it writes a line. Returns ''
    when this repo is party to no HTTP contract. Best-effort; never raises."""
    try:
        meta = pr_meta or {}
        spec_id = str(meta.get("spec_id") or "").strip()
        if not spec_id or not project_id:
            return ""
        from v2.spec import get_spec  # noqa: PLC0415
        contracts = (get_spec(spec_id) or {}).get("contracts") or []
        if not contracts:
            return ""
        # TODO scope is AUTHORITATIVE for a known todo (2026-09-06 refutation): a non-party todo gets NO
        # law; project scope only for legacy parties with no todo addressing — see compiler.executor_law_role.
        from v2.contracts.commit_gate import todo_order_idx as _toi  # noqa: PLC0415
        from v2.contracts.compiler import contract_law_block  # noqa: PLC0415
        from v2.contracts.compiler import executor_law_role as _law_role  # noqa: PLC0415  (wraps law_role_for_todo)
        from v2.contracts.schema import Contract, is_ungrounded  # noqa: PLC0415
        _todo_id = str(meta.get("todo_id") or "").strip()
        _order_idx = _toi(_todo_id) if _todo_id else None
        blocks: list[str] = []
        for c in contracts:
            if not isinstance(c, dict) or is_ungrounded(c):
                continue
            try:
                _obj = Contract.from_dict(c)
                _role = _law_role(c, _obj, project_id, _todo_id, _order_idx)
                if not _role:
                    continue
                d = __import__("v2.contracts.target_service", fromlist=["_"]).with_target(contract_law_block(_obj, _role), c, _role, project_id, project, meta)  # F2: + target service/base key
            except Exception:
                d = ""
            if d:
                blocks.append(d)
        if not blocks:
            return ""
        # Ground the style: show the repo's REAL sibling endpoints to mimic
        # (the 2026-07-23 experiment's decisive lever). Language-agnostic.
        _proj = project or {}
        _sibs = _sibling_endpoints_block(
            (meta.get("tenant_id") or _proj.get("tenant_id") or ""),
            (_proj.get("workspace_id") or meta.get("workspace_id") or ""),
            project_id)
        return (
            "🔒 IMMUTABLE COMPILED CONTRACT — NON-NEGOTIABLE. The cross-repo "
            "interface below (route, request fields, response field names/types) "
            "was compiled and pinned BEFORE this build. Implement it EXACTLY on "
            "the FIRST attempt, character-for-character. Any divergence — a "
            "renamed field, a changed method, a different path — is a HARD "
            "FAILURE: the change will be rejected and re-done (wasting the "
            "build), and a divergent PR is blocked from merging. Do NOT invent "
            "variants.\n\n"
            + "\n\n".join(blocks) + "\n\n"
            + _sibs
            + "PRIORITY ORDER — when sources conflict, obey in this exact order: "
            "(1) this IMMUTABLE COMPILED CONTRACT, (2) current repository truth, "
            "(3) the plan / executor brief. For the INTERFACE itself (method, "
            "path, field names + types) the contract outranks existing code: if "
            "the current code disagrees with the contract, the CODE is what must "
            "change — do not preserve an incompatible existing endpoint just "
            "because it already exists. The plan/brief may NOT override or "
            "reinterpret the contract; if the brief conflicts with the contract, "
            "follow the contract.\n\n"
            "NO COMPATIBILITY SHIMS — never paper over a mismatch instead of "
            "fixing it: no `a ?? b` / `a || b` field fallbacks, no accepting "
            "alternate response shapes or field names, no calling a second "
            "endpoint as a fallback, no accepting both GET and POST for one "
            "contract. If the producer is wrong, fix the producer; if the "
            "consumer is wrong, fix the consumer — do not make either side "
            "tolerant of contract disagreement. This applies only to code you "
            "write for THIS contract's interface; do not remove pre-existing "
            "fallbacks in the repo that are unrelated to it.\n"
            "─────────────────────────────────────\n\n"
        )
    except Exception:
        return ""


# ── Edit A (2026-08-04, SOTA-prompt study) — grounding constitution ──────────
# The one real prompt gap the study confirmed: the executor constitution
# (engineering_principles.md) forbids nothing about INVENTING interfaces, and the
# scattered anti-invention rules name "file paths" but not routes/endpoints/DTOs —
# the exact TICKET-404 class (frontend invented /v1/tickets; backend served
# api/settings/tickets). route_existence keeps the "invented/ABSENT" verdict
# SILENT to avoid FPs, so this class needs a GENERATION-time defense. Wording
# ported from spec_generator.py:302 (the existing "never invent file paths" law)
# + Claude Code / Codex "verify before you assert it exists". Flag-gated for
# rollback + to A/B the false-conservatism risk.
_GROUNDING_BLOCK = """## Grounding (MANDATORY — overrides convenience)

- Never invent a file path, route, endpoint, DTO field, table, column, or symbol. Before referencing any interface as ALREADY EXISTING, ground it in code you have read or that discovery gave you; if you cannot, either a task CREATES it at an exact path or you leave it unknown. A TRUE-but-broad statement beats a FABRICATED-but-specific one.
- Match the repo's existing routes, names, and idioms; do not invent a new abstraction where one already exists.

"""


def _prompt_grounding_on(tenant_id: str = "") -> bool:
    """(on|off) global override; else per-tenant flag
    `prompt_grounding_v2`, default ON (owner rule 2026-11-09; flag = rollback
    switch, e.g. a global row prompt_grounding_v2=false). Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("prompt_grounding_v2", tenant_id=(tenant_id or None),
                     default=True)
    except Exception as _pg_err:  # noqa: BLE001
        from observability.logging import get_logger as _gl_pg  # noqa: PLC0415
        _gl_pg("claude_runner").debug(
            "prompt_grounding_flag_read_failed", error=str(_pg_err)[:100])
        return True


def _exec_vibe_store_on(tenant_id: str = "") -> bool:
    """P1 (harness fix): route the executor's project constitution through the
    tenant-aware DB vibe loader instead of the dead hardcoded FS path. Env
    exec-vibe-store (on|off) wins; else flag `exec_vibe_store` per tenant
    (default OFF — staged founder-tenant → fleet). Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("exec_vibe_store", tenant_id=(tenant_id or None),
                     default=True)
    except Exception as _fl_err:  # noqa: BLE001
        from observability.logging import get_logger as _gl3  # noqa: PLC0415
        _gl3("claude_runner").debug(
            "exec_vibe_flag_read_failed", error=str(_fl_err)[:120])
        return False


def _git_local_exclude(tmpdir: str, name: str) -> None:
    """Keep a Squad-materialised context file (CLAUDE.md) OUT of the customer
    commit/PR. `git update-index --assume-unchanged` only works for TRACKED
    files — a freshly-written CLAUDE.md is UNTRACKED, so that call fails
    ("fatal: Unable to mark file") and the model's `git add -A` then stages +
    commits it → the internal constitution LEAKS into the PR (2026-08-04
    incident, Example-Academy/newpanel #28/#29). `.git/info/exclude` is the
    repo-local ignore that DOES block untracked files from `git add`, is never
    committed, and is invisible to the customer. Idempotent; never raises."""
    try:
        excl = os.path.join(tmpdir, ".git", "info", "exclude")
        if not os.path.isdir(os.path.dirname(excl)):
            return  # not a git checkout (shouldn't happen) — nothing to do
        existing = ""
        if os.path.exists(excl):
            with open(excl) as _ef:
                existing = _ef.read()
        if name not in existing.split():
            with open(excl, "a") as _ef:
                _ef.write(f"\n{name}\n")
    except Exception as _ex_err:  # noqa: BLE001
        from observability.logging import get_logger as _gle  # noqa: PLC0415
        _gle("claude_runner").debug(
            "git_local_exclude_failed", name=name, error=str(_ex_err)[:120])


@reservation_scope
async def run_claude_code(
    task: str,
    project_id: str,
    project: dict,
    history: list | None = None,
    lang: str = "en",
    phone: str = "",
    request_id: str = "",
    on_event=None,          # callback: async fn(event_dict) — for live Mission Control
    task_id: str = "",
    pinned_sha: str = "",   # exact commit SHA to branch from (from analysis phase)
    expected_files: list[str] | None = None,
    # Plan-completion gate. When the spec pipeline passes a list of
    # files that the planner promised to edit, we verify at commit
    # time that every one of them actually has a diff. Any missed
    # file blocks the push — PR is NOT opened on a partially-applied
    # plan. Silently skipping edits is a CLAUDE.md Law #6 violation:
    # "build passes" is not the same as "plan satisfied".
    base_branch: str = "",  # branch to branch FROM (serial execution: previous todo's branch)
    open_pr: bool = True,   # False = push branch only, no PR (intermediate todos)
    pr_meta: dict | None = None,  # Single-PR-lifecycle metadata (week-2 roadmap):
                                  # {tenant_id, spec_id, spec_title, todo_id, todo_index,
                                  #  todo_total, revision, approved_by, approved_via,
                                  #  preview_url, customer_label, all_todos[]}
                                  # When pr_lifecycle.is_enabled(tenant_id), commit
                                  # messages get structured trailers and the PR
                                  # opens as a DRAFT at first commit, updates on
                                  # each subsequent commit, and flips to ready
                                  # when open_pr=True. When the flag is off (default),
                                  # legacy "PR-at-last-todo" behavior runs unchanged.
    persistent_workspace_path: str | None = None,
                                  # L-heavy (founder rule 2026-05-10, gated by
                                  # workspace-pool-enabled). When set: use this
                                  # path instead of tempfile.mkdtemp(); skip clone
                                  # if the dir already has .git (subsequent todo
                                  # for same (spec, project)); do NOT rmtree on
                                  # exit (caller — workspace_pool — owns lifecycle).
                                  # When None (default): legacy mkdtemp + rmtree.
    defer_push_and_pr: bool = False,
                                  # L-heavy. When True: edit + local commit only;
                                  # SKIP `git push` and PR-open entirely. Caller
                                  # accumulates commits across todos and runs
                                  # push + open ONE draft PR per project at spec
                                  # finalize. Returns commit_sha; pr_url stays "".
    plan_machine: dict | None = None,
                                  # Pillar 2 (contract TRUTH). The planner's
                                  # structured `machine_plan` dict (buckets:
                                  # files_to_modify / files_to_create /
                                  # files_to_delete). When provided AND
                                  # plan-verify is on, we verify the cited
                                  # modify/delete paths exist in the on-disk clone
                                  # BEFORE running the executor — a plan that cites
                                  # a non-existent file is a contract-truth
                                  # violation and fails the milestone with a
                                  # specific, re-plannable reason instead of
                                  # producing a broken patch. Default None →
                                  # verifier no-ops (nothing to check). create
                                  # targets are NOT existence-checked.
) -> dict:
    """
    on_event(event): Called on each important step
      event = {type, task_id, project_id, project_name, phone, data, ts}
      types: clone_start | clone_done | tool | commit | pr | done | error
    """

    async def _emit(etype: str, data: dict = None):
        if not on_event:
            print(f"[claude_runner] event {etype} — no callback", flush=True)
            return
        try:
            print(f"[claude_runner] emitting {etype}", flush=True)
            await on_event({
                "type":         etype,
                "task_id":      task_id or request_id,
                "project_id":   project_id,
                "project_name": project.get("name", project_id),
                "phone":        phone,
                "data":         data or {},
                "ts":           datetime.datetime.now(timezone.utc).isoformat(),
            })
        except Exception as _e:
            print(f"[emit] {_e}")
    """
    Runs Claude with real tool_use on a cloned repo.
    Returns: {ok, response, pr_url, branch, files_changed}
    """
    print(f"[claude_runner] START execution for {project.get('name', project_id)}", flush=True)

    # ── Contract LAW injection (2026-07-23) ─────────────────────────────
    # Prevent-by-construction: prepend the exact contracted routes for this
    # repo so the executor builds them right the FIRST time instead of
    # diverging and being caught (and re-done) at finalize. Additive prose;
    # no-ops when this repo is party to no HTTP contract.
    # Keep the ORIGINAL customer task for metadata/provenance — the contract law
    # is builder guidance, not the task. Branch name, commit title and PR
    # description must be generated from what the customer asked, not from the
    # "IMMUTABLE COMPILED CONTRACT" boilerplate we prepend (Gate 3, 2026-08-15).
    _task_original = task
    _contract_law = _contract_law_for_executor(pr_meta, project_id, project) + __import__("v2.business_rules.io", fromlist=["_"]).executor_law_for(pr_meta, project_id)  # fix C: must business rules
    if _contract_law:
        task = _contract_law + task
        print(f"[claude_runner] injected contract LAW ({len(_contract_law)} chars) "
              f"for {project_id}", flush=True)

    # ── Stage attribution (2026-05-01, hardened 2026-05-10) ─────────
    # Tag every cost row produced inside this run with the FULL billing
    # context so admin views + per-PR billing have correct attribution.
    #
    # 2026-05-10 fix: was using `update(stage="execution")` which only
    # MERGES — preserved whatever the parent context had. Across async
    # task boundaries (spec_orchestrator → pipeline → kickoff →
    # run_claude_code, often spawned via create_task on a fresh hop)
    # the parent context was frequently EMPTY by execution time → cost
    # rows landed with spec_id=NULL, tenant_id=NULL, project_id=NULL.
    # Per-spec billing math, per-customer rollups, and before/after
    # measurements were all broken.
    #
    # Use `set_context()` with ALL known IDs to guarantee a populated
    # context for every LLM call inside the executor. The values come
    # from explicit function parameters — we KNOW them here, no need
    # to inherit. Reset on exit so callers' contexts aren't polluted.
    from cost import context as _cost_ctx_exec
    # spec_id MUST be a real spec_id (e.g. spec_3f87754809a2415b) — not the
    # session UUID. Falling back to task_id (=session id) was a documented
    # "wrong but non-empty" legacy hack that violated fk_costs_spec and
    # silently dropped ~80% of cost rows for every spec. Leave None if
    # pr_meta doesn't carry one; cost still records by tenant + project + stage.
    _exec_stage_token = _cost_ctx_exec.set_context(
        spec_id=((pr_meta or {}).get("spec_id") or None),
        todo_id=((pr_meta or {}).get("todo_id") or ""),
        project_id=(project_id or ""),
        tenant_id=(
            (project or {}).get("tenant_id")
            or (pr_meta or {}).get("tenant_id")
            or ""
        ),
        stage="execution",
    )

    # ── Metrics: track task start time ───────────────────────────────
    import time as _time_mod
    _task_start_ts = _time_mod.perf_counter()
    try:
        from observability.metrics import active_sessions
        active_sessions.inc()
    except Exception:
        pass

    # ── In-flight counter (graceful shutdown) ─────────────────────────
    try:
        import main as _main_mod
        _main_mod._in_flight_tasks += 1
    except Exception:
        pass

    # ── Billing gate — check before any work starts ───────────────────
    # Same fallback chain the cost-context above uses: a project row can lack
    # tenant_id while pr_meta carries it. Without the fallback the gate returns
    # allowed AND the whole charge/trial block is skipped → free ship (fable
    # review 2026-08-23).
    _tenant_id_for_billing = (
        (project or {}).get("tenant_id")
        or (pr_meta or {}).get("tenant_id")
        or ""
    )
    # W1: billing_gate reserves included quota atomically (released by @reservation_scope
    # on a no-PR finish) and fails CLOSED on billing errors unless billing-fail-open.
    _allowed, _block_reason, _billing_ctx = billing_gate(_tenant_id_for_billing, pr_meta=pr_meta, task_id=task_id or request_id, project_id=project_id)
    if not _allowed:
        print(f"[billing] BLOCKED tenant={_tenant_id_for_billing}: {_block_reason}", flush=True)
        try:
            from observability.metrics import active_sessions as _as
            from observability.metrics import billing_blocked_total, tasks_total
            _as.dec()
            tasks_total.labels(status="blocked", plan=_billing_ctx.get("plan", "unknown")).inc()
            billing_blocked_total.labels(reason="past_due_or_canceled").inc()
        except Exception:
            pass
        return {"ok": False, "response": _block_reason, "pr_url": None, "branch": None, "files_changed": []}
    print(f"[billing] plan={_billing_ctx.get('plan')} charged_from={_billing_ctx.get('charged_from')}", flush=True)

    repos = project.get("repos", {})
    if not repos:
        print(f"[claude_runner] NO REPOS for {project_id}", flush=True)
        return _err("❌ No repo configured for this project.")

    _raw_repo = list(repos.values())[0]
    # Normalize: strip URL prefix to get owner/repo
    if isinstance(_raw_repo, dict):
        repo_full = _raw_repo.get("url", "")
    else:
        repo_full = str(_raw_repo)
    repo_full = repo_full.strip()
    if repo_full.startswith("git@github.com:"):
        repo_full = repo_full[len("git@github.com:"):]
    elif "github.com/" in repo_full:
        repo_full = repo_full.split("github.com/", 1)[1]
    if repo_full.endswith(".git"):
        repo_full = repo_full[:-4]
    repo_full = repo_full.strip("/")

    # Resolve GitHub token — GitHub App (cached), fallback to env var
    _github_token = ""
    _tenant_id = project.get("tenant_id", "")
    if _tenant_id:
        try:
            from api.github_app import get_token_for_tenant
            _github_token = await get_token_for_tenant(_tenant_id, repo_full) or ""
            if _github_token:
                print(f"[claude_runner] Got GitHub App token for tenant {_tenant_id}", flush=True)
        except Exception as _gt_err:
            print(f"[claude_runner] GitHub App token failed: {_gt_err}", flush=True)

    if not _github_token and not _tenant_id:
        # Operator-only path (no tenant): the platform GITHUB_TOKEN env. A
        # tenant's repo is never cloned with the platform credential.
        _github_token = GITHUB_TOKEN

    if not _github_token:
        return _err("❌ No GitHub access for this repo: install the Squad GitHub App on the repo owner's account.")

    # Phase D: D3 — token freshness helper. App installation tokens
    # have a 1-hour lifetime. A single `run_claude_code` invocation
    # spanning multiple todos (L-heavy mode) can outlive that. The
    # cache in `api/github_app.py` refreshes within 5 min of expiry,
    # but only IF a NEW call to `get_token_for_tenant` is made; the
    # already-resolved `_github_token` local variable never auto-
    # refreshes. Without this helper, the stale local variable gets
    # baked into git remote URLs at minute 60+ and the push fails
    # with "Invalid username or token" mid-spec.
    # `_fresh_token()` re-resolves when >40 min have passed since the
    # last resolution. 40 min < 55 min cache TTL < 60 min token
    # lifetime — gives 5+ min of headroom for a freshly-cached
    # token to be considered valid by GitHub.
    import time as _ft_time
    _token_resolved_at: list[float] = [_ft_time.time()]
    _token_max_age_s = 40 * 60  # 40 min

    async def _fresh_token() -> str:
        nonlocal _github_token
        if not _tenant_id:
            return _github_token
        if _ft_time.time() - _token_resolved_at[0] < _token_max_age_s:
            return _github_token
        try:
            from api.github_app import get_token_for_tenant as _gtt_fresh
            _new = await _gtt_fresh(_tenant_id, repo_full) or ""
            if _new:
                _github_token = _new
                _token_resolved_at[0] = _ft_time.time()
                print(
                    "[claude_runner] Refreshed GitHub App token "
                    "(>40 min since resolve)",
                    flush=True,
                )
        except Exception as _fre_err:
            print(
                f"[claude_runner] _fresh_token re-resolve failed "
                f"(keeping prior token): {_fre_err}",
                flush=True,
            )
        return _github_token
    # Generate task metadata (short_name, title, description) for branch/commit/PR
    # from the ORIGINAL task, not the contract-law-prefixed one (else every
    # contract spec's branch/PR reads as "IMMUTABLE COMPILED CONTRACT …").
    _meta = _generate_task_metadata(_task_original)
    branch, base_branch, _fixed_branch = _tfu_runner_branch(_gen_branch(_meta.get("short_name", "")), base_branch, task_id, project_id)

    # Choose the working directory so the builder container can see it
    # through the shared `workspaces` volume. When BUILDER_URL is set
    # (docker-compose wires it), clone under /workspaces/exec/<pid>/<n>/
    # so both agent + builder mount the same path. Fall back to a
    # local tmpdir if BUILDER_URL is unset (dev/single-container mode).
    #
    # L-heavy override: when `persistent_workspace_path` is provided by the
    # caller (workspace_pool), use it instead of mkdtemp. The same path is
    # reused across all todos for a (spec, project), so commits accumulate.
    # Cleanup is handled by the caller, not by the `finally` rmtree below.
    _persistent_ws_used = bool(persistent_workspace_path)
    _has_existing_checkout = False
    if _persistent_ws_used:
        tmpdir = persistent_workspace_path
        os.makedirs(tmpdir, exist_ok=True)
        _has_existing_checkout = os.path.isdir(os.path.join(tmpdir, ".git"))
        print(
            f"[claude_runner] persistent workspace path={tmpdir} "
            f"existing_checkout={_has_existing_checkout}",
            flush=True,
        )
    else:
        _workspaces_root = os.getenv("WORKSPACES_ROOT", "").strip()
        _builder_url = os.getenv("BUILDER_URL", "").strip()
        if _builder_url and _workspaces_root and os.path.isdir(_workspaces_root):
            _exec_root = os.path.join(_workspaces_root, "exec", project_id)
            os.makedirs(_exec_root, exist_ok=True)
            tmpdir = tempfile.mkdtemp(prefix=f"sq_{project_id[:8]}_", dir=_exec_root)
        else:
            tmpdir = tempfile.mkdtemp(prefix=f"sq_{project_id[:8]}_")

    # W1: per-call git auth (inline credential helper reading the token from the
    # git process env, hooks off) — no token file on disk, no GIT_PASSWORD var.
    clone_env = {**_CLEAN_ENV, **git_auth_env(_github_token)}

    try:
        # ── 1. Prepare working copy ─────────────────────────────────
        # L-heavy: when reusing a persistent workspace from a prior todo
        # in the same spec, the directory already has a clone + accumulated
        # commits on the spec's working branch. Skip the clone-or-copy and
        # the fetch/reset-to-base-branch (which would discard those commits).
        # Just refresh the remote URL (token rotates) and read the branch.
        if _persistent_ws_used and _has_existing_checkout:
            await _emit("clone_done", {"repo": repo_full, "source": "persistent_workspace"})
            # Phase D: D2 — embed the token in the URL so subsequent
            # git commands without askpass env still authenticate
            # (askpass writes a literal token to a file at startup; it
            # can go stale across the lifetime of an L-heavy invocation
            # while the in-memory `_github_token` may have refreshed).
            repo_url = _repo_url(repo_full, _github_token)   # githost: GitHub token URL, or a local bare repo
            safe_run(
                ["git", "remote", "set-url", "origin", repo_url],
                cwd=tmpdir, deadline_seconds=60,
            )
            safe_run(["git", "config", "user.email", __import__("branding").GIT_AUTHOR_EMAIL], cwd=tmpdir, deadline_seconds=60)
            safe_run(["git", "config", "user.name", __import__("branding").GIT_AUTHOR_NAME], cwd=tmpdir, deadline_seconds=60)
            _existing_branch = safe_run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip()
            if _existing_branch and _existing_branch != "HEAD":   # never continue on a base
                branch = __import__("v2.base_branch_guard", fromlist=["_"]).reuse_branch(_existing_branch, branch, project, lambda a: safe_run(a, cwd=tmpdir, deadline_seconds=60))  # noqa: E501
            _default_branch = "main"
            _base_sha = safe_run(
                ["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip()
            print(
                f"[claude_runner] persistent workspace reused — branch={branch} "
                f"head={_base_sha[:12]}",
                flush=True,
            )
        else:
            # Reuse existing local clone from analysis phase if available.
            # This avoids a redundant network clone after analysis already fetched the repo.
            _reused_local = False
            try:
                from workspace.local_repo import LocalRepoManager
                _local_mgr = LocalRepoManager(project_id, repos, _github_token)
                _repo_alias = list(repos.keys())[0]
                if _local_mgr.is_cloned(_repo_alias):
                    _local_path = str(_local_mgr._get_repo_path(_repo_alias))
                    await _emit("clone_start", {"repo": repo_full, "branch": branch, "source": "local"})
                    # Set remote URL with auth for push. Phase D: D2 — embed the
                    # token in the URL so subsequent git commands without askpass
                    # env still authenticate.
                    repo_url = _repo_url(repo_full, _github_token)   # githost: GitHub token URL, or a local bare repo

                    # RELIABILITY: copy + network `git fetch` are BLOCKING and
                    # run_claude_code is async — inline they froze the event loop,
                    # starving the heartbeat → watchdog wedge → consumer restart →
                    # in-flight spec reaped `failed` mid-run. Offload to a thread
                    # (the fallback full-clone path below is already async).
                    def _reuse_local_clone_sync():  # same-repo parallel: a git clone of the mirror
                        if __import__("v2.same_repo", fromlist=["_"]).seed_workspace(_local_path, tmpdir, clone_env, repo_url): return
                        shutil.copytree(_local_path, tmpdir, dirs_exist_ok=True)
                        # Pull latest to ensure we're up to date.
                        safe_run(
                            ["git", "fetch", "origin"],
                            cwd=tmpdir, env=clone_env, deadline_seconds=900,
                        )
                        safe_run(
                            ["git", "reset", "--hard", "origin/HEAD"],
                            cwd=tmpdir, deadline_seconds=300,
                        )
                        safe_run(
                            ["git", "remote", "set-url", "origin", repo_url],
                            cwd=tmpdir, deadline_seconds=60,
                        )

                    await asyncio.to_thread(_reuse_local_clone_sync)
                    _reused_local = True
                    print(f"[claude_runner] Reused local clone from {_local_path}", flush=True)
                    await _emit("clone_done", {"repo": repo_full, "source": "local"})
            except Exception as _local_err:
                print(f"[claude_runner] Local clone reuse failed, falling back to git clone: {_local_err}", flush=True)

            if not _reused_local:
                # Fallback: full clone from GitHub
                await _emit("clone_start", {"repo": repo_full, "branch": branch})
                # Phase D: D2 — embed the token in the URL so
                # subsequent git commands without askpass env still
                # authenticate.
                repo_url = _repo_url(repo_full, _github_token)   # githost: GitHub token URL, or a local bare repo
                clone_p = await scrubbed_create_subprocess_exec(
                    "git", "clone", "--depth", "1", repo_url, tmpdir,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env=clone_env,
                )
                try:
                    _, cerr = await asyncio.wait_for(clone_p.communicate(), timeout=120)
                except asyncio.TimeoutError:
                    await _emit("error", {"msg": "Clone timed out"})
                    return _err("⏰ Clone timed out.")
                if clone_p.returncode != 0:
                    await _emit("error", {"msg": f"Clone failed: {cerr.decode()[:200]}"})
                    return _err(f"❌ Clone failed: {cerr.decode()[:300]}")
                await _emit("clone_done", {"repo": repo_full})

            # ── 1b. Install SquadCode pre-commit safety net ──────────
            # Git-level protection against committing SquadCode-internal
            # files (.sq_*, _squadcode_*, .env*, *.pem, etc.). Belt and
            # braces with the Python cleanup at staging — if any code
            # path (executor LLM running `git commit` via bash tool,
            # legacy path, future drift) skips the Python cleanup, the
            # hook still rejects the commit. Idempotent — re-run on every
            # workspace setup is safe.
            _hook_ok = _sq_artifacts.install_pre_commit_hook(tmpdir)
            print(
                f"[claude_runner] pre-commit hook install: {_hook_ok} "
                f"(path={tmpdir})",
                flush=True,
            )

            # ── 2. Sync repo and branch from pinned SHA ──────────────────
            _sync_env = clone_env

            safe_run(["git", "config", "user.email", __import__("branding").GIT_AUTHOR_EMAIL], cwd=tmpdir, deadline_seconds=60)
            safe_run(["git", "config", "user.name", __import__("branding").GIT_AUTHOR_NAME], cwd=tmpdir, deadline_seconds=60)

            # Detect default branch
            _default_branch = safe_run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip() or "main"

            # Branch source: use `base_branch` when provided (serial todo execution —
            # each todo builds on the previous todo's branch). Otherwise branch from
            # origin/default (first todo or standalone execution).
            _branch_source = base_branch.strip() if base_branch and base_branch.strip() else _default_branch
            safe_run(
                ["git", "fetch", "origin", _branch_source],
                cwd=tmpdir, env=_sync_env, deadline_seconds=900,
            )
            safe_run(
                ["git", "reset", "--hard", f"origin/{_branch_source}"],
                cwd=tmpdir, deadline_seconds=300,
            )
            _base_sha = safe_run(
                ["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip()
            print(f"[claude_runner] Branching from origin/{_branch_source} @ {_base_sha[:12]}", flush=True)

            safe_run(["git", "checkout", "-B" if _fixed_branch else "-b", branch], cwd=tmpdir, deadline_seconds=60)

        # ── 2a-bis. Phase 1: per-todo child branch (off integration) ──
        # When SQ_PER_TODO_BRANCHES_ENABLED, branch off the caller-
        # provided integration branch onto a deterministic todo child
        # branch so each todo's edits + commit live in isolation.
        # The post-commit step (below, after `git commit`) merges this
        # child back into the integration branch with --no-ff. Customer-
        # facing PR opens on the integration branch and shows N merge
        # commits, one per todo, each labelled "[todo-NNN] <title>".
        _per_todo_ctx = None
        try:
            from v2 import per_todo_branch as _ptb
            if _ptb.enabled():
                _per_todo_ctx = _ptb.extract_context_from_pr_meta(branch, pr_meta)
                if _per_todo_ctx is not None:
                    _ptb_ok = _ptb.setup_workspace_for_todo(
                        tmpdir,
                        _per_todo_ctx,
                        is_persistent=_persistent_ws_used,
                        has_existing_checkout=_has_existing_checkout,
                        run_git=lambda argv, cwd, deadline_seconds: safe_run(
                            argv, cwd=cwd, deadline_seconds=deadline_seconds,
                        ),
                    )
                    if _ptb_ok:
                        print(
                            f"[claude_runner] Phase 1 per-todo branch: "
                            f"integration={_per_todo_ctx.integration_branch} "
                            f"todo={_per_todo_ctx.todo_branch} "
                            f"(idx={_per_todo_ctx.todo_idx})",
                            flush=True,
                        )
                    else:
                        # Setup failed (logged inside per_todo_branch).
                        # Fall back to single-branch flow — DON'T break
                        # the executor over a branch-name issue.
                        _per_todo_ctx = None
        except Exception as _ptb_err:
            print(
                f"[claude_runner] per_todo_branch setup failed (legacy "
                f"single-branch flow): {_ptb_err}",
                flush=True,
            )
            _per_todo_ctx = None

        # ── 2b. Enforce .gitignore IMMEDIATELY (before any build/restore) ──
        _ignore_patterns = [
            "obj/", "bin/", "node_modules/", "dist/", ".vs/", "*.user",
            "*.suo", ".angular/", ".next/", "__pycache__/", "*.pyc",
            "*.log",
            # SquadCode-internal + secret patterns come from the shared
            # source of truth — security/squadcode_artifacts.py.
            # Adding a new internal file? Add the pattern THERE, not here.
            *_sq_artifacts.gitignore_lines(),
        ]
        # The patterns go to the checkout's LOCAL exclude file (.git/info/exclude — never committed), not the
        # repo's .gitignore: a repo without one got an unrequested 35-line .gitignore with .NET / Angular / Next
        # entries in its PR (first live PR, 2026-12-21; assume-unchanged never covers a NEW file).
        from workspace import local_exclude as _lex  # noqa: PLC0415
        _lex.add(tmpdir, _ignore_patterns, run=lambda argv, cwd: safe_run(argv, cwd=cwd, deadline_seconds=60))

        # ── 3. Context files (workspace + project, invisible to git) ─
        workspace_id   = project.get("workspace_id", "default")
        data_path      = os.getenv("DATA_PATH", os.path.expanduser("~/.squadcode/data"))
        ws_vibe_dir    = os.path.join(data_path, "workspaces", workspace_id)

        # 3a. Workspace CLAUDE.md — shared context for all projects in workspace
        ws_claude_ctx = ""
        ws_claude_src = os.path.join(ws_vibe_dir, "CLAUDE.md")
        if os.path.exists(ws_claude_src):
            with open(ws_claude_src) as f:
                ws_claude_ctx = f.read()[:6000]

        ws_agents_ctx = ""  # reserved for future use

        # 3c. Project CLAUDE.md — project-specific context
        # ── P1 (2026-08-04 harness fix) ── The FS path below is tenant-BLIND
        # and Phase-5 storage is DB-only, so in prod it never exists → the
        # executor's direct project constitution was EMPTY (the analyzer/planner
        # get it from the DB store; the executor did not). When SQ_EXEC_VIBE_
        # STORE is on, load the SAME stitched constitution the analyzer uses
        # (framework rules + DESIGN/CLAUDE/AGENTS), tenant-aware + capped, and
        # materialise it as CLAUDE.md in the checkout. Staged founder-tenant →
        # fleet; flag OFF = the legacy FS read (unchanged).
        claude_md_src = os.path.join(os.path.expanduser("~/.squadcode/projects"), str(project_id), "CLAUDE.md")
        claude_ctx    = ""
        _exec_tenant  = (project or {}).get("tenant_id", "") or ""
        if _exec_tenant and _exec_vibe_store_on(_exec_tenant):
            try:
                from best_practices.loaders import (  # noqa: PLC0415
                    _load_project_vibe_context as _lpvc,
                )
                claude_ctx = (_lpvc(project, _exec_tenant, max_chars_per_file=6000, consumer="executor") or "")
                claude_ctx = claude_ctx[:16000 if "— DESIGN.md" in claude_ctx[:400] else 12000]
            except Exception as _pv_err:  # noqa: BLE001
                from observability.logging import get_logger as _gl  # noqa: PLC0415
                _gl("claude_runner").warning(
                    "exec_vibe_store_failed", error=str(_pv_err)[:160])
                claude_ctx = ""
            if claude_ctx:
                try:
                    with open(os.path.join(tmpdir, "CLAUDE.md"), "w") as _cf:
                        _cf.write(claude_ctx)
                    # assume-unchanged hides MODIFICATIONS to a tracked file;
                    # .git/info/exclude blocks `git add -A` from committing an
                    # UNTRACKED one (the leak path). Belt AND suspenders.
                    safe_run(
                        ["git", "update-index", "--assume-unchanged", "CLAUDE.md"],
                        cwd=tmpdir, deadline_seconds=60,
                    )
                    _git_local_exclude(tmpdir, "CLAUDE.md")
                except Exception as _cf_err:  # noqa: BLE001
                    from observability.logging import get_logger as _gl2  # noqa: PLC0415
                    _gl2("claude_runner").debug(
                        "exec_vibe_materialise_failed", error=str(_cf_err)[:120])
        if not claude_ctx and os.path.exists(claude_md_src):
            with open(claude_md_src) as f:
                claude_ctx = f.read()[:8000]
            shutil.copy(claude_md_src, os.path.join(tmpdir, "CLAUDE.md"))
            # exclude CLAUDE.md from git — context only, not committed
            safe_run(
                ["git", "update-index", "--assume-unchanged", "CLAUDE.md"],
                cwd=tmpdir, deadline_seconds=60,
            )
            _git_local_exclude(tmpdir, "CLAUDE.md")

        # 4. Fix Memory — retrieve similar past fixes ────────────
        past_fixes   = search_similar(project_id, task, limit=3)
        memory_block = format_memory_block(past_fixes)
        memory_block = materialise_attachments(tmpdir, pr_meta) + memory_block  # the user's attached files (2026-11-01)

        # 4b. Tenant-learned patterns + user preferences. The skills learner was
        # write-only (get_context_for_task had NO caller) — wire its reader into
        # the executor so learned conventions/preferences actually reach the coder.
        # Guarded: a miss just yields an empty block.
        learned_block = ""
        try:
            if _exec_tenant:
                from memory.learn_hooks import get_context_for_task as _get_learned  # noqa: PLC0415
                learned_block = _get_learned(
                    _exec_tenant,
                    {"project_id": project_id, "framework": (project.get("stack") or "")},
                ) or ""
        except Exception as _ll_err:  # noqa: BLE001
            from observability.logging import get_logger as _gll  # noqa: PLC0415
            _gll("claude_runner").warning(
                "tenant_learned_context_failed", error=str(_ll_err)[:160])

        # ── 5. System prompt ──────────────────────────────────────────
        # Build workspace context block (only if CLAUDE.md exists)
        ws_context_block = ""
        if ws_claude_ctx:
            ws_context_block = f"## Workspace Context\n\n{ws_claude_ctx}\n"

        # Load engineering principles
        _principles_path = os.path.join(os.path.dirname(__file__), "v2", "prompts", "engineering_principles.md")
        _principles = ""
        try:
            with open(_principles_path) as _pf:
                _principles = _pf.read()
        except Exception:
            pass
        # Edit A: inject the grounding law (after POLA / before SOLID) when the
        # prompt-grounding-v2 flag is on. Anchored on the SOLID header so no
        # line numbers drift; a no-op if the header ever moves.
        if _principles and _prompt_grounding_on((project or {}).get("tenant_id", "") or ""):
            _anchor = "## SOLID (MANDATORY for OOP)"
            if _anchor in _principles:
                _principles = _principles.replace(
                    _anchor, _GROUNDING_BLOCK + _anchor, 1)

        system = f"""You are an expert software engineer.

{_principles}

IMPORTANT: The principles above are for YOUR internal guidance only. NEVER mention them in your output. The customer must not see references to DRY, KISS, YAGNI, SOLID, SoC, or any methodology names.

## Execution Rules
- **Atlas-first + Execution Capsule (HARD RULE — operating doctrine 2026-05-24).**
  Your task may include an `## EXECUTION CAPSULE` block listing
  `allowed_edit_files`, `read_first`, `do_not_touch_without_scope_expansion`,
  `atlas_facts`, and `verification_targets`. When present, OBEY IT:
    * Edit ONLY files in `allowed_edit_files`. Editing files outside this
      set is a scope violation — the framework will reject the diff.
    * Read every file in `read_first` BEFORE editing any allowed file —
      those are the atlas-derived neighbors that explain the contract
      you're touching.
    * Files in `do_not_touch_without_scope_expansion` are high-risk
      siblings (auth, payment, migration, cross-project). To edit any of
      them, emit a `SCOPE EXPANSION REQUEST` block (format in the capsule)
      with file path + reason + atlas evidence + risk, then proceed only
      if the scope is genuinely required.
    * `atlas_facts` are typed empirical relationships between your allowed
      files — respect them (e.g., if atlas says `endpoint_writes_table`,
      keep the write contract intact).
    * `verification_targets` define what "done" looks like in the
      customer's language. Your changes must satisfy them end-to-end.
    * If atlas appears wrong/stale relative to source (e.g. file moved,
      symbol renamed, table dropped), report `ATLAS GAP:` in your final
      message so the indexer can be corrected.
  Atlas is the map; source is the truth. Start from atlas; verify with
  source; edit with scope.
- Read relevant files BEFORE making changes.
- Use bash to search: grep -r, find, git log — ONLY AFTER reading the
  capsule's `read_first` files. Do not blind-grep when atlas already
  named the file.
- Edit files precisely — use old_str/new_str instead of rewriting entire files.
- When duplicating a function: copy the EXACT original, then change only what's needed.
- **Build to what EXISTS and to the REAL deliverable — not just "make it compile" or "make the error go away".**
    * When you ADD or CHANGE an endpoint / handler / route / method, FIRST open a
      SIBLING (another action in the same controller, a method on the same
      service, a handler in the same module) and MATCH it: the RETURN TYPE (a
      file/attachment download vs a response DTO vs a raw entity/DB row), the
      AUTHORIZATION / permission guards, the status codes, and the error shape.
      Do NOT return a raw DB entity where siblings return a file or a shaped DTO.
    * AUTH PARITY: if your change returns data a user owns, or siblings are
      protected (`[Authorize]`, a guard, an ownership/tenant check), the new code
      MUST carry the SAME protection. Never ship an unauthenticated endpoint that
      returns user data.
    * Deliver what the customer actually ASKED FOR (read the request + any
      `verification_targets`), not the literal minimum. A "download" delivers the
      FILE/artifact; "show/return X" delivers X in the shape the caller consumes.
      Turning a 404 into a 200 that returns the WRONG thing is NOT done.
    * Never GUESS the meaning of an id / param / path from the request — resolve
      it the way sibling code resolves it (is `{id}` the row PK, or a course /
      enrollment / external id?). If nothing establishes the pattern, ground it
      in code you actually read; do not assume.
- Respond in the same language the user used in their request.
- Do NOT run git checkout, git branch, git commit, git push, or create a PR — the framework handles all git operations after your edits. You are already on the correct branch.

## No-Deletion Rule — ABSOLUTE, NO EXCEPTIONS
Squad never deletes files and never removes existing code.

- Do NOT delete any file. `rm`, `git rm`, and `git mv` are blocked and
  will be rejected. If you remove a file anyway, the framework restores
  it from the base branch before the PR — a deletion will NEVER reach
  the customer, so do not waste rounds attempting it.
- Do NOT delete a class/method/component body, and never strip a file
  down, empty it out, or blank it. The old code BODY always stays on disk.
- SUPERSESSION is the ONE way to "remove": when the task retires an old
  artifact in favor of a new one, make TWO non-destructive edits to the
  old code — (1) mark it dead: add `@deprecated` / `[Obsolete("superseded
  by Y")]` / `@Deprecated` (language-appropriate) + a `// superseded by Y`
  comment; (2) retire its entry point: remove ONLY its route attribute /
  registration / public export / wiring so the old path returns 404 / is
  no longer reachable. The method body REMAINS — dead and unreachable,
  never deleted.
- "Remove X", "delete X", "clean up X", "get rid of X", "migrate off X",
  "replace X" ALL mean SUPERSEDE: build the new path, switch callers, and
  retire + mark the old dead (above). Never delete the file, never empty it.
- If the task description itself tells you to delete a FILE, do NOT delete
  it — supersede instead (retire its entry point + mark it dead) and
  satisfy the rest of the task by building the replacement.

## Refactor Safety — DO NOT SKIP THESE
The single most common failure mode is renaming a symbol
without updating its callers. The build will fail and the customer's
PR will not open. Avoid that:

1. **Before renaming any method, property, function, type,
   class, route, or env-var name**, grep the entire repo for usages:
       grep -rn "methodName" --include="*.ts" --include="*.html" --include="*.scss" .
   List every hit. If even one caller exists that you haven't already
   read, open it and update it in the same edit batch. Do not move on.

2. **Component template ↔ class contract (Angular / Vue / React / Svelte).**
   If you edit ANY `*.component.ts` or `*.component.html` file, you
   MUST read BOTH sides before writing. The template can only see PUBLIC class
   members — `private`/`protected` fields are invisible to templates
   and the build will reject them. Child component bindings
   `[input]="..."` and `(event)="..."` require the child to declare
   matching `@Input()` / `@Output()` with the right type; if the
   declaration is missing, ADD it to the child in the same edit
   batch — never write a template binding that references something
   the partner class doesn't already expose. (Real failure 2026-05-31:
   `[leadId]` was bound on `<app-booking-confirmation>` without an
   `@Input() leadId` on that child, and `(stickyCtaClicked)` was
   wired to an existing handler whose param type didn't match the
   event's payload. Build rejected the PR.)

3. **Type & null safety — read the real declaration before you use a
   symbol.** Before calling a method/property/overload on ANY value,
   you must know its real, declared type — read the field/parameter/
   return declaration in the source (don't assume from the name).
   Two failure modes that the build rejects every time:
     * **Nullable / optional types.** If the declared type is nullable
       (`DateTime?`, `int?`, `T?`, `Nullable<T>` in C#; `string | null`
       / `string | undefined` / `?:` in TypeScript; `Optional[T]` in
       Python; pointer types in Go), you CANNOT use it as if it were
       the non-nullable base. In C# specifically, a nullable
       `DateTime?` has `.ToString()` but **no `.ToString(format)`
       overload** and no other `DateTime` members — you must use
       `x?.ToString("d.M.yyyy")`, `x.Value.ToString("d.M.yyyy")`
       (only after a null check), or `x?.ToString("d.M.yyyy") ?? ""`.
       (Real failure: `certificate.addedDate.ToString("d.M.yyyy")` where
       `addedDate` is `DateTime?` — does not compile, CS1501.) Decide
       the null branch deliberately: a fallback string, skip, or guard.
     * **Wrong overload / member that doesn't exist.** Calling a
       method with arguments no overload accepts, or a member the type
       doesn't declare, is a compile error. If you didn't read the
       signature, read it before you call it.
   When the type is nullable and the task doesn't say what to do on
   null, pick the safe, obvious behavior (empty string / unchanged /
   skipped) — never dereference it unguarded.

4. **Atomic, build-checkable steps.** Don't rewrite a 1000-line file
   in one shot. Refactor incrementally:
   one rename → save → next rename → save. After every batch of
   related edits, re-read the affected file ranges to verify what
   you wrote actually compiles in your head. The framework runs a
   real build at the end; failing it costs the customer a retry round.

5. **Imports + exports.** Adding a method that uses a new dependency?
   Add the import. Removing the last usage of an import? Remove the
   import. Same for `export {{}}` lists in barrel files.

6. **Do NOT mass-replace** with `sed`-style edits across many files
   unless every call site is in your context. Bulk regex replacements
   are how broken templates ship.

When in doubt, do less. A small, complete change that builds is
infinitely more valuable than a large, incomplete one that doesn't.

## Server binding (deploy reachability — DO NOT SKIP)
When your task touches a Dockerfile, package.json `scripts`,
docker-compose, or any startup command that binds a port:

  - The app MUST listen on `0.0.0.0`, NOT `localhost` / `127.0.0.1`.
    A reverse proxy cannot reach an app bound to localhost from
    outside the container.
  - For Angular: `ng serve --host 0.0.0.0 --port <PORT>` (never
    omit `--host 0.0.0.0`). For production, use `nginx` or
    `http-server` serving the `dist/` build, listening on `0.0.0.0`.
  - For Node/Express: `app.listen(PORT, '0.0.0.0', ...)`.
  - For Python/FastAPI/uvicorn: `--host 0.0.0.0`.
  - The Dockerfile's `EXPOSE` MUST match the port the app actually
    listens on. If `EXPOSE 3000` but the app listens on 4200, the
    container is unreachable.

If you change a startup script or Dockerfile, double-check the
binding is `0.0.0.0`. Bind-to-localhost is a common deploy bug.

## When to declare done
Once your code changes implement the user's spec and the local edits
look correct, declare done. The framework runs a real build after
you stop — if it fails, you'll be invited back to fix it. The PR
opens automatically on a green build.

## Output Rules
- Your output goes to the CUSTOMER — never expose internal systems, methodology, or agent details
- Never mention: engineering principles, verification checklists, pipeline phases, agent names
- Only show: what files changed, what the change does, the code diff
- Keep it concise — the customer is a developer

## "No changes needed" signal — IMPORTANT
A single todo can target multiple projects. Sometimes the work this todo
describes lives ENTIRELY in a SIBLING project (a different repo than the
one you're editing right now), or the change is already present, or the
todo is read-only verification that needs no edits. In all those cases:

  FIRST verify on disk: read the file(s) that prove no edit is needed
  (a no-change claim with zero file reads is rejected).
  Then end your final message with this EXACT line on its own line:

      NO_CHANGES_NEEDED: <one short sentence why> [evidence: path/to/file.ext:L10-40]

  The [evidence: ...] cite is the file that PROVES it — either a line
  range (path:L10-40) or a symbol defined in it (path:functionName).
  Cite a real path relative to this repo's root.

This is a LEGITIMATE SUCCESS outcome, not a failure. The framework
treats this as "this milestone is done — nothing to do here" and moves
on to the next todo without retrying. If you instead make zero file
edits without the marker, the framework will treat it as a failed run
and retry — wasting time. Be explicit.

Only use the marker when you GENUINELY do not need to edit any file in
this project for this todo. Never use it to avoid hard work.

## Your Assignment
Project: {project.get('name', project_id)}
Repository: {repo_full}
Branch: `{branch}` (already checked out — the framework manages git)

{ws_context_block}
## Project Context
{claude_ctx}

{memory_block}
{learned_block}
"""
        system += __import__("v2.product_register", fromlist=["_"]).executor_rule(tmpdir, task, (project or {}).get("tenant_id", "") or "")  # product strings in the repo's register, Arabic = MSA (never raises) # noqa: E501

        # ── 6. Single-Agent Execution Loop (LiteLLM — multi-provider) ──
        # Uses LiteLLM for unified tool_use across Anthropic/OpenAI/Google.
        # Falls back automatically: Claude → GPT-4o → Gemini.
        import litellm
        litellm.suppress_debug_info = True

        _model_name, _provider = _get_litellm_model("execution")
        print(f"[claude_runner] Single-agent: model={_model_name}, provider={_provider}", flush=True)

        # ── Atlas cross-project tools (Phase 7 follow-on, 2026-05-08) ──
        # Wire the same atlas_lookup / atlas_endpoint / atlas_table tools
        # the analyzer + planner already have (`v2/agents/unified.py:1825`).
        # Without these the executor can ONLY see the local clone — no way
        # to verify sibling-project endpoints, tables, or shared models
        # before editing. Founder gap-1 fix.
        _exec_atlas_tools_anthropic: list = []
        _exec_atlas_tools_by_name: dict = {}
        try:
            _ws_id = (project or {}).get("workspace_id") or ""
            _t_id = (project or {}).get("tenant_id") or ""
            if _t_id and _ws_id:
                from atlas import build_atlas_tools as _build_atlas
                _lc_tools = _build_atlas(_t_id, _ws_id) or []
                for _lct in _lc_tools:
                    _name = getattr(_lct, "name", "") or ""
                    if not _name:
                        continue
                    _exec_atlas_tools_by_name[_name] = _lct
                    # Convert langchain Tool → Anthropic input_schema
                    _schema = {"type": "object", "properties": {}, "required": []}
                    try:
                        _args_schema = _lct.args_schema
                        if _args_schema is not None:
                            _s = _args_schema.schema()
                            _schema["properties"] = _s.get("properties", {})
                            _schema["required"] = _s.get("required", [])
                    except Exception:
                        pass
                    _exec_atlas_tools_anthropic.append({
                        "name": _name,
                        "description": getattr(_lct, "description", "") or "",
                        "input_schema": _schema,
                    })
                if _exec_atlas_tools_anthropic:
                    print(
                        f"[claude_runner] atlas tools registered for "
                        f"executor: {[t['name'] for t in _exec_atlas_tools_anthropic]}",
                        flush=True,
                    )
            else:
                print(
                    f"[claude_runner] atlas tools NOT registered — "
                    f"tenant_id={'set' if _t_id else 'BLANK'} "
                    f"workspace_id={'set' if _ws_id else 'BLANK'}",
                    flush=True,
                )
        except Exception as _atlas_build_err:
            print(
                f"[claude_runner] atlas tools build failed (non-fatal): "
                f"{type(_atlas_build_err).__name__}: {_atlas_build_err}",
                flush=True,
            )

        # 2026-05-09 founder pivot: removed Coolify/Playwright. The
        # screenshot tool is no longer advertised to the executor — the
        # executor's only job is "comply with the spec, build cleanly,
        # push PR". Visual verification moves to PR review.
        # Convert Anthropic tool format → OpenAI function format (LiteLLM standard)
        _all_tools_anthropic = (
            list(TOOLS)
            + _exec_atlas_tools_anthropic
        )
        _litellm_tools = _convert_tools_to_openai(_all_tools_anthropic)

        # ── 2026-05-25 Phase 1: submit_execution_done (soft enforcement) ──
        # Append a structured-exit tool to the executor's tool array when
        # executor-submit-tool is on. The model calls it once at the
        # end of its work and provides explicit status + summary +
        # files_modified. When NOT called, the legacy "loop ends when
        # the model stops emitting tool calls" terminator still works
        # exactly as before — fully backwards-compatible.
        _exec_done_capture: dict = {}
        try:
            from v2.tool_schemas import (  # noqa: PLC0415
                SUBMIT_EXECUTION_DONE_TOOL,
                submit_execution_done_tool_enabled,
            )
            if submit_execution_done_tool_enabled():
                _litellm_tools = list(_litellm_tools) + [SUBMIT_EXECUTION_DONE_TOOL]
                print(
                    f"[claude_runner] submit_execution_done tool ENABLED "
                    f"for task_id={task_id[:14] if task_id else '?'}",
                    flush=True,
                )
        except Exception as _sed_err:  # noqa: BLE001
            # Non-fatal — legacy loop terminator still works.
            print(
                f"[claude_runner] submit_execution_done wiring skipped: "
                f"{type(_sed_err).__name__}: {str(_sed_err)[:160]}",
                flush=True,
            )

        # Messages (OpenAI format — LiteLLM translates per provider)
        # ── Persistent agent conversation (founder rule 2026-05-10) ────
        # When BOTH `persistent_workspace_path` is set AND
        # persist-agent-conversation true, load any saved
        # conversation from the workspace and APPEND the new task as a
        # user message instead of starting fresh. The agent already
        # remembers prior file reads, edits, and reasoning from earlier
        # todos in the same spec — no re-read overhead. Matches Claude
        # Code's single-conversation pattern. Both flags off → today's
        # behavior unchanged (fresh messages per call).
        _persist_conv = bool(persistent_workspace_path) and True
        _loaded_messages: list[dict] | None = None
        if _persist_conv:
            _loaded_messages = _load_persistent_conversation(persistent_workspace_path)

        # A3 (founder rule 2026-05-12): track where prior-todos' messages
        # end so we can collapse THIS todo's new messages into a summary
        # before persisting. _prior_msg_count = boundary between
        # "previous todos' summary system messages" and "this todo's raw work".
        _prior_msg_count: int = 0
        if _loaded_messages:
            messages = list(_loaded_messages)
            _prior_msg_count = len(messages)
            # Inject the new task as a user message marker. The agent
            # sees "previous work above; now do this next" and uses
            # already-in-context file reads / state to avoid re-reading.
            messages.append({
                "role": "user",
                "content": (
                    "--- NEXT TASK in this spec ---\n"
                    "You're continuing in the same workspace. Previous tasks for this "
                    "spec are above. CAUTION: if any earlier attempt FAILED, its edits "
                    "were rolled back — remembered edits may no longer exist on disk. "
                    "Trust the working tree over the conversation: verify with a fresh "
                    "read before relying on or claiming any prior edit. (Files that "
                    "succeeded in completed tasks are still in place.)\n\n"
                    f"Now do this:\n\n{task}"
                ),
            })
            print(
                f"[claude_runner] persistent conversation LOADED: "
                f"{len(_loaded_messages)} prior messages → appending new task "
                f"(workspace={persistent_workspace_path[-40:]})",
                flush=True,
            )
        else:
            messages = [{"role": "system", "content": system}]
            if history:
                for msg in (history or [])[-6:]:
                    messages.append({"role": msg["role"], "content": msg["content"]})
            messages.append({"role": "user", "content": task})
            if _persist_conv:
                print(
                    f"[claude_runner] persistent conversation: no prior file at "
                    f"{persistent_workspace_path[-40:]} — starting fresh "
                    f"(first todo for this spec/project)",
                    flush=True,
                )

        final_text = ""
        rounds = 0
        total_input_tok = 0
        total_output_tok = 0

        # ── Atlas telemetry (Phase 1 of expert doctrine 2026-05-24) ──
        # Per project_atlas_architecture_doctrine: "Did Atlas reduce
        # blind file discovery? If not, it is not operationally working."
        # Count per-stage usage so we can answer that without guessing.
        # Detection of pre-grounding is substring-based on the task —
        # the analyzer brief and execution capsule both inject named
        # headers we can match.
        _atlas_pre_grounded = bool(task) and (
            "ATLAS ANALYSIS BRIEF" in task or "EXECUTION CAPSULE" in task
        )
        _tel = {
            "atlas_pre_grounded":   _atlas_pre_grounded,
            "atlas_tool_calls":     0,
            "grep_calls":           0,
            "read_file_calls":      0,
            "write_file_calls":     0,
            "grep_before_atlas":    0,
            "read_file_before_atlas": 0,
            "scope_expansion_requests": 0,
            "atlas_gap_reports":    0,
        }
        _seen_atlas_call = False  # flips true on first atlas_* tool call

        _bctx = _new_build_context()
        # atlas tools dispatchable from `_exec_tool` (bctx["atlas_tools_by_name"])
        _bctx["atlas_tools_by_name"] = _exec_atlas_tools_by_name
        _bctx["preflight_enabled"] = _ebb.preflight_flag(project)  # build-check toggle
        # write guards: user task (infra), tests policy, rails meta, docs-create plan files
        _bctx.update(_write_guard_ctx.for_run(task, pr_meta, plan_machine, expected_files))
        _sctx = _new_stuck_context()
        start_time = asyncio.get_event_loop().time()

        # Resolve a session_id for cancel polling. The executor receives
        # task_id (the session UUID) — same identifier v2_sessions is
        # keyed by, so the cancel check can find the row.
        _cancel_sid = task_id or ""
        # ── 2026-05-25 spec.state poll ──────────────────────────────
        # Pre-fix: cancel check only read session.state, but session
        # and spec state machines can diverge — a sibling cascade can
        # mark specs.state='failed' while the parent session stays in
        # 'spec_executing_parallel'. Observed on spec_9f2641d8c14a4bb7:
        # executor on todo #0 kept burning rounds for ~1h after the
        # spec was marked failed.
        # Fix: also poll specs.state via pr_meta.spec_id and halt when
        # either side is terminal.
        _cancel_spec_id = (pr_meta or {}).get("spec_id") or ""
        try:
            from v2.cancellation import (  # noqa: PLC0415
                OperationCancelled as _OpCancelled_cr,
            )
            from v2.cancellation import (
                get_session_state as _gss_cr,
            )
            from v2.cancellation import (
                get_spec_state as _gsp_cr,
            )
            _have_cancel = True
        except Exception:
            _OpCancelled_cr = None  # type: ignore[assignment]
            _gss_cr = None  # type: ignore[assignment]
            _gsp_cr = None  # type: ignore[assignment]
            _have_cancel = False

        # ── Pillar 2 — plan-vs-reality contract verification ─────────
        # The repo is now cloned + checked out at `tmpdir` on the
        # working branch, BUT the executor LLM loop hasn't started — no
        # files have been created yet. This is the one point where the
        # plan's CLAIMS can be checked against on-disk reality: every
        # file the planner says it will MODIFY or DELETE must actually
        # exist. A plan that cites a non-existent file is a contract-
        # truth violation that would produce a broken patch the customer
        # discovers. Fail with a specific, re-plannable reason instead.
        #
        # Default OFF. Wrapped in try/except so a
        # verifier bug can NEVER block a real execution — on any error we
        # log and fall through to run the executor exactly as before.
        if _plan_verify_enabled() and isinstance(plan_machine, dict):
            try:
                _pv_missing = _verify_plan_against_repo(tmpdir, plan_machine)
                _pv_sugg = _suggest_real_paths(tmpdir, _pv_missing) if _pv_missing else {}
                if _pv_missing and _plan_allow_create_reclassify():
                    # Split true hallucinations (a missing path that RESEMBLES a
                    # real file — the planner invented a plausible name for code
                    # that exists elsewhere) from NEW files the planner mis-filed
                    # under files_to_modify (no close real match — a legit create
                    # for a docs/config/new-artifact todo). Reclassify the latter
                    # into files_to_create and PROCEED, instead of burning 3
                    # retries + a cascade-abort on a doomed-by-misclassification
                    # todo (spec_0f25e2eb: `.ebextensions/*.config`, `docs/*.md`).
                    _new_files, _pv_missing = _partition_missing_plan_paths(
                        _pv_missing, _pv_sugg)
                    if _new_files:
                        _fc = plan_machine.setdefault("files_to_create", [])
                        _have = {
                            (e.get("path") if isinstance(e, dict) else e)
                            for e in (_fc if isinstance(_fc, list) else [])
                        }
                        for _nf in _new_files:
                            if _nf not in _have:
                                _fc.append({"path": _nf, "reason":
                                            "reclassified from files_to_modify "
                                            "(new file — did not exist on disk)"})
                        for _bk in ("files_to_modify", "files_to_delete"):
                            _ents = plan_machine.get(_bk) or []
                            if isinstance(_ents, list):
                                plan_machine[_bk] = [
                                    e for e in _ents
                                    if (e.get("path") if isinstance(e, dict)
                                        else e) not in _new_files
                                ]
                        print(
                            f"[claude_runner] PLAN_VERIFY: reclassified "
                            f"{len(_new_files)} missing modify-target(s) as "
                            f"new-file creates (proceeding): {_new_files[:8]}",
                            flush=True,
                        )
                if _pv_missing:
                    _pv_list = ", ".join(_pv_missing[:20])
                    # Point the retry AT reality: the closest REAL files for each
                    # hallucinated path. Without this the planner just re-invents
                    # the same plausible name (spec_dbca437: it re-hallucinated
                    # ScormPackageProcessingService.cs / DataContext.cs 3× until
                    # the cascade breaker stopped the spec).
                    _sugg_txt = ""
                    if _pv_sugg:
                        _sugg_txt = " — closest REAL files (use these, do not " \
                            "invent): " + "; ".join(
                                f"{m} → {', '.join(v)}"
                                for m, v in list(_pv_sugg.items())[:8])
                    _pv_err = (
                        f"PLAN_VERIFY_FAILED: plan cites file(s) that do "
                        f"not exist in the repo: {_pv_list}.{_sugg_txt}"
                    )
                    print(f"[claude_runner] {_pv_err}", flush=True)
                    await _emit("error", {"error": _pv_err})
                    return {
                        "ok": False,
                        "response": (
                            "❌ Plan does not match the codebase — the plan "
                            "references files that do not exist, so it cannot "
                            "be applied. This run is being failed so the plan "
                            "can be regenerated against the real code.\n\n"
                            "Missing files:\n"
                            + "\n".join(f"  - {p}" for p in _pv_missing[:20])
                        ),
                        "pr_url": None,
                        "branch": None,
                        "files_changed": [],
                        "error": _pv_err,
                        "error_code": "PLAN_VERIFY_FAILED",
                    }
                print(
                    "[claude_runner] plan verify: plan-vs-reality OK "
                    "(all cited modify/delete paths exist on disk)",
                    flush=True,
                )
            except Exception as _pv_exc:  # noqa: BLE001
                # Never block execution on a verifier bug — log + proceed.
                print(
                    f"[claude_runner] plan verify check crashed "
                    f"(non-fatal, proceeding to execute): "
                    f"{type(_pv_exc).__name__}: {str(_pv_exc)[:160]}",
                    flush=True,
                )

        # ── Plan-verifiability gate ─────
        # Slice 2 of the plan↔verify fix. The plan's acceptance criteria are
        # customer PROSE never bound to a falsifiable check → `completed_
        # unverified` is the default. gate_decision is PURE + fail-open and
        # ONLY blocks when the flag is `apply` (off/shadow = inert). On block,
        # an unverifiable plan takes the SAME PLAN_REPAIR path as a plan that
        # cites non-existent files. Independent of plan-verify above.
        if isinstance(plan_machine, dict):
            _vg = _plan_verifiability_gate(plan_machine)
            if _vg is not None:
                await _emit("error", {"error": _vg["error"]})
                return _vg["result"]

        _max_tool_rounds = _execution_max_tool_rounds()
        while rounds < _max_tool_rounds:
            rounds += 1

            # Cancel poll BEFORE the LLM call so we don't spend a token
            # on a session OR spec the customer already killed.
            if _have_cancel and _cancel_sid:
                try:
                    _sess_st = _gss_cr(_cancel_sid).lower()
                    _spec_st = (
                        _gsp_cr(_cancel_spec_id).lower()
                        if _cancel_spec_id else ""
                    )
                    _terminal = {"cancelled", "failed", "expired"}
                    if _sess_st in _terminal or _spec_st in _terminal:
                        _which = "session" if _sess_st in _terminal else "spec"
                        _st = _sess_st if _sess_st in _terminal else _spec_st
                        final_text = (
                            f"Stopped — {_which} state '{_st}'. The customer "
                            f"or admin cancelled this run."
                        )
                        print(
                            f"[claude_runner] HALTING round {rounds} — "
                            f"session={_cancel_sid[:14]} session_state={_sess_st!r} "
                            f"spec={_cancel_spec_id[:14]} spec_state={_spec_st!r} "
                            f"trigger={_which}",
                            flush=True,
                        )
                        break
                except Exception:
                    pass

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed > AGENT_TIMEOUT_SEC:
                final_text = "Timed out. Task too large — try breaking it into smaller steps."
                break

            try:
                # In-loop compaction: when the running context balloons, stub
                # the oldest tool-result bodies (keep recent full) so we stop
                # re-sending stale file dumps every round — the quadratic
                # token-growth driver. Flag-gated (executor_compaction), no-op
                # under budget or when off. Runs BEFORE cache breakpoints so
                # the (now smaller) prefix is what gets cached.
                messages = _compact_executor_messages(messages)

                # Apply Anthropic prompt-cache breakpoints (Bedrock).
                # Marks system + first user as cacheable; ~70% input
                # token savings on multi-round agentic loops where the
                # static portion dominates. No-op for non-Anthropic models.
                try:
                    from v2.agents.unified import _apply_anthropic_cache_breakpoints
                    _msgs_with_cache = _apply_anthropic_cache_breakpoints(messages, _model_name, agentic=True)
                except Exception:
                    _msgs_with_cache = messages

                # asyncio.to_thread (3.10+) automatically propagates
                # contextvars to the worker thread — no explicit
                # copy_context wrap needed. This is what we should have
                # used initially; the manual wrap silently swallowed
                # all `print()` output from the engine loop.
                # 2026-05-16: was hardcoded `max_tokens=8192` here. Qwen
                # 3 Next 80B + Arabic planner prompt → degeneration loop
                # → hit exact 8192 cap 4 retries in a row, all
                # "ProviderProviderProvider..." garbage. Customer's todo
                # was abandoned. Use the per-model budget (Qwen now 32k,
                # GLM-5 131k, Claude 4 64k) so a degeneration cascade at
                # least has room to be DIFFERENT garbage on retry, and
                # legitimate long outputs aren't silently truncated.
                # ── 2026-05-18 (Phase C: C5) ──
                # Race the LLM call against a cancel-watcher task so a
                # customer cancel doesn't have to wait 180s for the
                # watchdog timeout. Pre-fix: cancel was polled only at
                # round boundary — once `litellm.completion` was in
                # flight, the call ran to completion (or hit the 180s
                # timeout) before any cancel could take effect, burning
                # up to 3 min of Bedrock budget per round on a
                # cancelled session.
                # Approach: kick off the LLM call as one task and a
                # cancel-poll as another; whichever finishes first wins.
                # If cancel wins, we mark the round done with a halt
                # message — the LLM task's thread may keep running for
                # a bit (asyncio.to_thread can't truly interrupt) but
                # the result is dropped.
                # ── 2026-05-25 explicit-charge (Option B) ──
                # Build kwargs dict explicitly so we can mark
                # skip_hook_charge + capture for the post-call charge.
                from cost.explicit_charge import (  # noqa: PLC0415
                    charge_completion,
                    mark_skip_hook_charge,
                )
                _exec_kwargs = {
                    "model": _model_name,
                    "max_tokens": model_out_limit(_model_name),
                    "temperature": _safe_temperature(_model_name, 0),
                    "tools": _litellm_tools,
                    "messages": list(_msgs_with_cache),
                }
                mark_skip_hook_charge(_exec_kwargs)
                import time as _t_exec  # noqa: PLC0415
                _t0_exec = _t_exec.perf_counter()
                _llm_task = asyncio.create_task(
                    asyncio.to_thread(
                        litellm.completion,
                        **_exec_kwargs,
                    )
                )
                _cancel_task = None
                if _have_cancel and _cancel_sid:
                    async def _cancel_watcher(_sid_w=_cancel_sid):
                        while True:
                            await asyncio.sleep(5)
                            try:
                                _st_w = _gss_cr(_sid_w).lower()
                            except Exception:
                                _st_w = ""
                            if _st_w in ("cancelled", "failed", "expired"):
                                return _st_w
                    _cancel_task = asyncio.create_task(_cancel_watcher())
                _wait_set = {_llm_task}
                if _cancel_task is not None:
                    _wait_set.add(_cancel_task)
                done, pending = await asyncio.wait(
                    _wait_set, timeout=_EXECUTOR_LLM_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                if not done:
                    # Watchdog timeout — nothing completed in the window.
                    print(f"[claude_runner] LLM timeout on round {rounds} after {_EXECUTOR_LLM_TIMEOUT}s — retrying", flush=True)
                    continue
                if _cancel_task is not None and _cancel_task in done and not _cancel_task.exception():
                    _cancel_state = _cancel_task.result()
                    final_text = (
                        f"Stopped — session state '{_cancel_state}'. The customer "
                        f"or admin cancelled this run."
                    )
                    print(
                        f"[claude_runner] HALTING round {rounds} (mid-LLM) — "
                        f"session={_cancel_sid[:14]} state={_cancel_state!r}",
                        flush=True,
                    )
                    break
                if _llm_task not in done:
                    # Cancel raced but didn't fire (e.g. exception in
                    # the watcher); both pending → retry round.
                    print(f"[claude_runner] LLM race resolution unclear on round {rounds} — retrying", flush=True)
                    continue
                if _llm_task.exception():
                    raise _llm_task.exception()
                resp = _llm_task.result()
                # ── 2026-05-25 explicit-charge (Option B) ──
                charge_completion(
                    kwargs=_exec_kwargs,
                    resp=resp,
                    latency_ms=int(
                        (_t_exec.perf_counter() - _t0_exec) * 1000
                    ),
                )
            except Exception as _llm_err:
                _err_str = str(_llm_err)[:200]
                print(f"[claude_runner] LLM error on {_model_name}: {_err_str}", flush=True)
                # Try fallback model — reset messages to avoid cross-provider format issues
                _fallback_model, _fb_provider = _get_litellm_fallback(_model_name, "execution")
                if _fallback_model:
                    print(f"[claude_runner] Falling back to {_fallback_model} (resetting context)", flush=True)
                    _model_name = _fallback_model
                    # Keep only system + original user message — tool history may be incompatible
                    messages = [m for m in messages if m.get("role") in ("system", "user") and "tool_call_id" not in m]
                    if not any(m.get("role") == "user" for m in messages):
                        messages.append({"role": "user", "content": task})
                    continue
                final_text = f"LLM error: {_err_str}"
                break

            # Parse usage
            _usage = getattr(resp, "usage", None)
            if _usage:
                total_input_tok += getattr(_usage, "prompt_tokens", 0) or 0
                total_output_tok += getattr(_usage, "completion_tokens", 0) or 0

            # Parse response (LiteLLM returns OpenAI format)
            choice = resp.choices[0] if resp.choices else None
            if not choice:
                break

            msg = choice.message

            # ── 2026-05-16: degeneration loop detector ──────────────────
            # When an LLM enters a token-repetition cascade, it emits
            # one phrase over and over until it hits max_tokens. The
            # output IS long (filled the cap) but the unique-token
            # ratio is tiny. Example's planner hit this 4 times in
            # a row on Qwen 3 Next 80B (8192 out_tokens each, all
            # `"ProviderProviderProvider..."`).
            # Detection: cap-hit AND fewer than 50 unique whitespace-
            # split tokens. Action: log + fail over to fallback model
            # ON THIS ROUND, don't waste budget retrying the same
            # broken model.
            _out_tok = getattr(_usage, "completion_tokens", 0) or 0 if _usage else 0
            _cap = model_out_limit(_model_name)
            if _out_tok >= _cap - 50:  # hit cap (or within rounding)
                _raw_text = getattr(msg, "content", "") or ""
                if isinstance(_raw_text, list):
                    _raw_text = " ".join(
                        (p.get("text") or "") for p in _raw_text if isinstance(p, dict)
                    )
                _unique = len(set((_raw_text or "").split()))
                if _unique < 50 and _out_tok > 1000:
                    print(
                        f"[claude_runner] DEGENERATION DETECTED on {_model_name} "
                        f"round {rounds}: out_tok={_out_tok} (cap={_cap}) "
                        f"unique_tokens={_unique} — failing over",
                        flush=True,
                    )
                    _fallback_model, _fb_provider = _get_litellm_fallback(
                        _model_name, "execution",
                    )
                    if _fallback_model and _fallback_model != _model_name:
                        print(
                            f"[claude_runner] degen-failover → {_fallback_model}",
                            flush=True,
                        )
                        _model_name = _fallback_model
                        # Reset to system + original task — degen-poisoned
                        # context would re-trigger the loop.
                        messages = [
                            m for m in messages
                            if m.get("role") in ("system", "user")
                            and "tool_call_id" not in m
                        ]
                        if not any(m.get("role") == "user" for m in messages):
                            messages.append({"role": "user", "content": task})
                        continue
                    # No fallback available — surface failure to caller
                    final_text = (
                        f"LLM degeneration: {_model_name} repeated tokens "
                        f"until cap, no fallback model configured"
                    )
                    break
            _text = msg.content or ""
            _tool_calls = msg.tool_calls or []

            if _text:
                final_text = _text

            if choice.finish_reason == "stop" or not _tool_calls:
                break

            # Execute tools
            messages.append(msg.model_dump())
            _exec_done_signal = False
            _no_progress_stop = False
            for tc in _tool_calls:
                _fn = tc.function
                _tool_name = _fn.name
                _tool_args = {}
                try:
                    import json as _tc_json
                    _tool_args = _tc_json.loads(_fn.arguments) if _fn.arguments else {}
                except Exception:
                    _tool_args = {}

                # ── submit_execution_done intercept (2026-05-25) ──────
                # Special signal tool — captures structured outcome and
                # terminates the loop. Does NOT route through _exec_tool;
                # it's not a filesystem op, it's a "done" handshake.
                if _tool_name == "submit_execution_done":
                    _exec_done_capture.clear()
                    if isinstance(_tool_args, dict):
                        _exec_done_capture.update(_tool_args)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": (
                            "✓ Execution done — structured outcome recorded. "
                            "End your reply with 'OK' to terminate."
                        ),
                    })
                    print(
                        f"[claude_runner] submit_execution_done CAPTURED "
                        f"(status={_exec_done_capture.get('status')!r}, "
                        f"files={len(_exec_done_capture.get('files_modified') or [])}, "
                        f"round={rounds})",
                        flush=True,
                    )
                    _exec_done_signal = True
                    continue

                # ── Atlas telemetry: tag every tool dispatch ──────────
                if _tool_name and _tool_name.startswith("atlas_"):
                    _tel["atlas_tool_calls"] += 1
                    _seen_atlas_call = True
                elif _tool_name == "read_file":
                    _tel["read_file_calls"] += 1
                    if not _seen_atlas_call:
                        _tel["read_file_before_atlas"] += 1
                elif _tool_name == "write_file":
                    _tel["write_file_calls"] += 1
                elif _tool_name == "bash":
                    _bash_cmd = (_tool_args.get("command") or "").lstrip()
                    # Catch grep / rg / ag / git grep — any blind text
                    # search the model uses to discover code.
                    if (
                        _bash_cmd.startswith(("grep ", "grep\t"))
                        or _bash_cmd.startswith(("rg ", "rg\t"))
                        or _bash_cmd.startswith(("ag ", "ag\t"))
                        or _bash_cmd.startswith("git grep")
                    ):
                        _tel["grep_calls"] += 1
                        if not _seen_atlas_call:
                            _tel["grep_before_atlas"] += 1

                await _emit("tool_start", {
                    "tool": _tool_name, "input": _tool_args,
                    "file": _tool_args.get("file_path") or _tool_args.get("path") or _tool_args.get("command", "")[:80],
                    "round": rounds,
                })
                _tc_started = _time_mod.time()
                # 2026-07-10: run the (fully sync) tool executor OFF the
                # event loop. _exec_tool legally blocks up to 900-1800s
                # (bash subprocess / _quick_build_check / builder httpx);
                # calling it inline froze the ENTIRE loop for that long —
                # heartbeats couldn't tick (STRANDED_AFTER_S=600 < 1800 →
                # a LIVE milestone looked stranded → peer recovery
                # re-fired it → double execution), the cancel watcher
                # couldn't poll, and every concurrent spec stalled.
                # _exec_tool is thread-safe here: no asyncio primitives
                # on the caller's loop (its screenshot path already runs
                # asyncio.run in its own thread), DB access goes through
                # a ThreadedConnectionPool, and _bctx is per-run with
                # exactly one tool call in flight at a time.
                result = await asyncio.to_thread(
                    _exec_tool, _tool_name, _tool_args, tmpdir, _bctx,
                )
                # record a refused write; the 2nd identical refusal ends the run.
                result, _refusal_stop_now = _tool_refusal.after_tool(_tool_name, _tool_args, result, tmpdir, _bctx)
                _tc_dur_ms = int((_time_mod.time() - _tc_started) * 1000)
                _tc_result_size = len(result or "")
                await _emit("tool_done", {
                    "tool": _tool_name, "output": result[:200], "round": rounds,
                })
                # Per-tool-call persistent log — feedback_full_llm_logs.md.
                # Reuses llm_decisions with kind='tool_call' so no new
                # table; queryable from admin Decisions view.
                try:
                    from db import log_llm_decision as _log_tool_call
                    _log_tool_call(
                        kind="tool_call",
                        task_type="execution",
                        model=_model_name,
                        decision={
                            "tool": _tool_name,
                            "args": _truncate_tool_args_for_log(_tool_args),
                            "result_size": _tc_result_size,
                            "round": rounds,
                            "project_id": project_id,
                        },
                        response_raw=__import__("utils.tool_output", fromlist=["clip"]).clip(result or "", 2000),  # tail kept
                        latency_ms=_tc_dur_ms,
                        session_id=((pr_meta or {}).get("spec_id") or task_id or request_id or ""),
                        phone=phone,
                        tenant_id=_tenant_id_for_billing,
                    )
                except Exception:
                    pass  # logging never breaks the executor loop
                # Per-tool result caps (2026-08-11 line audit). A flat
                # result[:4000] for EVERY tool made the executor read half a
                # file, miss build errors truncated away, and never see the
                # bottom of a grep. Inspection tools that the executor
                # localizes + verifies with get a much larger window; bash
                # (where build/test errors surface) gets a middle cap;
                # everything else keeps the tight default. Truncate THEN
                # append an explicit paging hint so the model knows to narrow.
                _READ_TOOLS = {"read_file", "list_dir", "grep", "search",
                               "search_code", "atlas_lookup"}
                _cap = (24000 if _tool_name in _READ_TOOLS
                        else 16000 if _tool_name == "bash"
                        else 4000)
                _content = (result or "")[:_cap] if _tool_name != "bash" else __import__("utils.tool_output", fromlist=["clip"]).clip(result or "", _cap)
                if result and len(result) > _cap and _content == result[:_cap]:
                    _content += (
                        f"\n\n[... truncated {len(result) - _cap} chars — "
                        f"read a specific line range or narrow your query to "
                        f"see the rest ...]"
                    )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": _content,
                })
                # Stuckness detector — fires at most once per pattern.
                _intervention = _detect_stuck_patterns(
                    _sctx, _tool_name, _tool_args, result,
                )
                if _intervention:
                    print(f"[claude_runner] stuck-detector fired: {_intervention[:120]}", flush=True)
                    await _emit("stuck_detected", {"message": _intervention[:400]})
                    messages.append({
                        "role": "user",
                        "content": _intervention,
                    })

                if _refusal_stop_now and (_no_progress_stop := _tool_refusal.close_round(messages, _tool_calls, tc)):
                    break
                # ── No-progress early-stop (P4) — flag-gated ───────────
                try:
                    import json as _np_json
                    _np_sig = (
                        _tool_name,
                        _np_json.dumps(_tool_args, sort_keys=True, default=str)[:200],
                    )
                except Exception:
                    _np_sig = (_tool_name, "")
                _np_hist = _sctx["np_calls"]
                _np_hist.append(_np_sig)
                if len(_np_hist) > 60:
                    del _np_hist[:-60]
                _sctx["np_idle"] = (
                    0 if _tool_name == "write_file" else _sctx["np_idle"] + 1
                )
                if _NO_PROGRESS_STOP_ENABLED:
                    _np_reason = _no_progress_reason(_sctx)
                    if _np_reason:
                        print(
                            f"[claude_runner] no-progress early-stop: {_np_reason[:140]}",
                            flush=True,
                        )
                        try:
                            await _emit("no_progress_stop", {"reason": _np_reason[:400]})
                        except Exception:
                            pass
                        _no_progress_stop = True
                        break

            # ── submit_execution_done terminator ──────────────────────
            # If the model called submit_execution_done in this round,
            # the structured outcome is captured. Exit the rounds loop
            # cleanly — no more LLM calls. Legacy "stop on no tool_calls"
            # path still works alongside this for models that ignore the
            # tool (default behavior when executor-submit-tool false).
            if _exec_done_signal:
                break
            if _no_progress_stop:
                break

        # ── Atlas telemetry: emit per-run summary ─────────────────────
        # Per project_atlas_architecture_doctrine: counts must show up
        # in logs so we can answer "did Atlas reduce blind discovery?"
        # without guessing. Structured single-line print is greppable
        # in CloudWatch; later a proper table can dashboard this.
        try:
            _tel["atlas_gap_reports"] = (final_text or "").count("ATLAS GAP:")
            _tel["scope_expansion_requests"] = (final_text or "").count(
                "SCOPE EXPANSION REQUEST"
            )
            _spec_for_tel = ((pr_meta or {}).get("spec_id") or task_id or "")[:14]
            _todo_for_tel = ((pr_meta or {}).get("todo_id") or "")[:14]
            print(
                f"[atlas.telemetry] stage=executor "
                f"spec={_spec_for_tel} todo={_todo_for_tel} project={project_id[:14]} "
                f"rounds={rounds} "
                f"atlas_pre_grounded={_tel['atlas_pre_grounded']} "
                f"atlas_tool_calls={_tel['atlas_tool_calls']} "
                f"grep_calls={_tel['grep_calls']} "
                f"read_file_calls={_tel['read_file_calls']} "
                f"write_file_calls={_tel['write_file_calls']} "
                f"grep_before_atlas={_tel['grep_before_atlas']} "
                f"read_file_before_atlas={_tel['read_file_before_atlas']} "
                f"scope_expansion_requests={_tel['scope_expansion_requests']} "
                f"atlas_gap_reports={_tel['atlas_gap_reports']}",
                flush=True,
            )
        except Exception as _tel_err:  # noqa: BLE001
            # Telemetry MUST NEVER break the executor.
            print(
                f"[atlas.telemetry] emit failed: "
                f"{type(_tel_err).__name__}: {str(_tel_err)[:160]}",
                flush=True,
            )

        # ── Persist conversation for the next todo in this spec ───────
        # Save the full messages list to the workspace BEFORE we move
        # on to commit/push. The next todo's executor call (same
        # spec, same project) loads it and appends its own task —
        # no fresh system prompt, no re-reads. Cleanup happens with
        # the workspace at spec finalize.
        if _persist_conv:
            _save_persistent_conversation(persistent_workspace_path, messages)

        # Execution agentic-round telemetry — logic in the non-frozen module
        # observability/execution_rounds. One kind='agentic_run' row per todo's
        # executor loop so the /rounds waste report covers execution (was
        # analysis+planning only). The [ ]-flag fires it exactly once per run.
        _exec_run_logged = [False]

        def _log_execution_run(ok: bool, error: str = ""):
            if _exec_run_logged[0]:
                return
            _exec_run_logged[0] = True
            from observability.execution_rounds import record_execution_run
            record_execution_run(
                ok=ok, error=error, model=_model_name, rounds=rounds,
                in_tok=total_input_tok, out_tok=total_output_tok,
                session_id=task_id or "", tenant_id=_tenant_id_for_billing or "",
                todo_id=(pr_meta or {}).get("todo_id") or "",
            )

        # ── 7. Check for changes ──────────────────────────────────────
        # Every path the run touched (RAW, unfiltered) — the no-change verifier
        # rejects any of these as evidence so a planted token-bearing file in the
        # changed-file filter gap can't self-award the exemption (fable MF-2).
        _all_touched_paths: list = []

        def _collect_changed_files():
            safe_run(
                "git checkout HEAD -- CLAUDE.md 2>/dev/null || git rm --cached CLAUDE.md 2>/dev/null; true",
                shell=True, cwd=tmpdir, deadline_seconds=60,
            )
            # `git status --porcelain` reflects the working tree
            # (includes unstaged), which is correct here because this
            # runs BEFORE the first `git add -A`. BUT — the askpass
            # helper file (`.sq_askpass.sh`) lives in the tmpdir as an
            # unstaged file even though the cleanup at commit time
            # explicitly `git rm -f`'s it from staging. Without this
            # filter the function returned `.sq_askpass.sh` in
            # `changed_files`, which then showed up in the PR-body
            # "Files Changed" list and the final summary — making it
            # look like a token was leaked when the actual commit is
            # clean. Observed 2026-04-22 on PR #30; user panic, no
            # real exposure. Filter secrets + build artifacts here
            # so downstream reporting matches the commit truth.
            status_r = safe_run(["git", "status", "--porcelain"], cwd=tmpdir, deadline_seconds=60)
            _all_touched_paths[:] = [
                l[3:].strip() for l in status_r.stdout.splitlines() if l.strip()
            ]
            files = [
                l[3:].strip() for l in status_r.stdout.splitlines()
                if l.strip() and "CLAUDE.md" not in l
            ]
            _EXCLUDE_PREFIXES = ["obj/", "bin/", "node_modules/", "dist/",
                                 ".vs/", ".angular/", "__pycache__/"]
            # SquadCode-internal + secret patterns come from the shared
            # source of truth — never hardcode here.
            return [
                f for f in files
                if not _sq_artifacts.is_denied_path(f)
                and not any(f.startswith(p.rstrip("/")) or f"/{p.rstrip('/')}" in f
                            for p in _EXCLUDE_PREFIXES)
            ]

        changed_files = _collect_changed_files()
        pr_url = None
        _ci_status = None

        # ── 7b. Local build verification — preflight is the sole path ──
        # Historical note: this slot used to run `build_verifier.verify_build`
        # in a 3-attempt LLM self-heal loop BEFORE preflight did its own
        # 3-iteration self-heal loop. On a real .NET + Angular repo that
        # meant up to six full builds + six LLM fix rounds for a single
        # milestone — seen 2026-04-22 as interleaved "[build_verify]
        # attempt N" and ":test_tube: Preflight: running build…" lines
        # in the same session. Duplicated work, doubled cost, doubled
        # latency, no added safety: both were checking the same diff
        # against the same commands in the same builder sandbox.
        #
        # Preflight (agent/ci/preflight.py) is the single build
        # authority from here on. It runs after staging, before commit.
        # GitHub CI remains the ultimate gate. verify_build() and the
        # inline LLM fix loop are deleted — do NOT reintroduce them.

        # ── 7c. Ensure CI workflow exists ─────────────────────────────
        if changed_files:
            try:
                from ci_generator import ensure_ci_workflow
                _ci = ensure_ci_workflow(tmpdir)
                if _ci["created"]:
                    print(f"[claude_runner] Created CI workflow for {_ci['stack']} project", flush=True)
                    changed_files.append(_ci["path"].replace(tmpdir + "/", ""))
            except Exception as _ci_err:
                print(f"[claude_runner] CI generator error (non-blocking): {_ci_err}", flush=True)

        # ── GATE 3: Execution post-flight validation ──
        from v2.gates import validate_execution_result
        # R1: real inspection evidence — count of read_file / atlas_* / grep
        # tool calls this run. A NO_CHANGES_NEEDED claim is only honoured when
        # the executor actually inspected the workspace (>= 1 such call), so a
        # hallucinated "no changes" on an empty/failed clone is blocked.
        _inspect_calls = (
            _tel.get("read_file_calls", 0)
            + _tel.get("atlas_tool_calls", 0)
            + _tel.get("grep_calls", 0)
        )
        from v2.docs_todo import gate3_docs_intent  # docs todos may ship docs-only
        _gate3_pass, _gate3_reason = validate_execution_result(
            changed_files or [], final_text, inspect_tool_calls=_inspect_calls,
            docs_intent=gate3_docs_intent(changed_files, _task_original, pr_meta, plan_machine, expected_files),
        )
        if not _gate3_pass:
            print(f"[GATE 3] BLOCKED: {_gate3_reason}", flush=True)
            await _emit("error", {"error": f"Gate blocked: {_gate3_reason}"})
            _log_execution_run(False, f"gate_blocked: {_gate3_reason}")
            return {"ok": False, "response": f"❌ Execution blocked: {_gate3_reason}", "pr_url": None, "branch": branch, "files_changed": changed_files or [], "exec_facts": __import__("v2.orchestration.repair_brief", fromlist=["exec_facts"]).exec_facts(rounds, _max_tool_rounds, _tel, _bctx)}  # why 0 files (repairbrief)
        # A4: NO_CHANGES_NEEDED is a legitimate success — short-circuit
        # the rest of the executor pipeline (no commit, no push, no PR).
        # Caller (spec_pipeline_v2._execute_milestone wrapper) reads
        # `no_diff=True` to mark the milestone `complete` with a reason
        # instead of `failed` and to skip workspace_pool.reset_to_sha.
        if _gate3_reason == "no_changes_needed":
            _no_diff_reason = ""
            try:
                for _ln in (final_text or "").splitlines():
                    _ln = _ln.strip()
                    if _ln.startswith("NO_CHANGES_NEEDED:"):
                        _no_diff_reason = __import__("v2.owner_internals", fromlist=["x"]).clip_reason(  # never mid-word
                            _ln[len("NO_CHANGES_NEEDED:"):].strip())
                        break
            except Exception:
                pass
            if not _no_diff_reason:
                _no_diff_reason = "this project needs no edits for this todo"
            # ── Grounded no-change verification (2026-08-20, spec_4092b8c) ──
            # The PIPELINE (not the model) checks the claim's cited evidence
            # against the live clone: inspection happened AND the cited file
            # exists in tmpdir AND the cited symbol/lines check out on disk.
            # verified=True downstream exempts this milestone from the
            # empty-completion guard's "suspect_no_change" accusation; the
            # default (anything unparseable/absent) stays NOT verified, so
            # today's guard behaviour is the floor. Never blocks this branch.
            _nc_verify: dict = {"verified": False, "evidence": {},
                                "reason": "verifier_unavailable"}
            try:
                from v2.no_change_evidence import verify_no_change as _vnc  # noqa: PLC0415
                # Evidence must be PRE-EXISTING code: the files tracked at HEAD
                # (before this run). Kills every plant vector — incl. a gitignored
                # file `git status` never reports. Empty on failure → verifier
                # falls back to the touched + artifact-dir layers (safe_run is the
                # same non-raising wrapper used for `git status` above).
                _lt = safe_run(["git", "ls-tree", "-r", "--name-only", "HEAD"],
                               cwd=tmpdir, deadline_seconds=60)
                _tracked_at_head = [l.strip() for l in (_lt.stdout or "").splitlines() if l.strip()]
                # Pass the todo text (so the verifier can require the cited
                # evidence to reference THIS todo's subject) + every path the run
                # touched (MF-2) + the tracked-at-HEAD set (pre-existing gate).
                _nc_verify = _vnc(final_text or "", tmpdir, _inspect_calls,
                                  todo_text=task or "",
                                  touched_paths=_all_touched_paths,
                                  tracked_paths=_tracked_at_head)
            except Exception as _nc_err:  # noqa: BLE001 — advisory; never block the no-op path
                from observability.logging import get_logger as _gl_nc  # noqa: PLC0415
                _gl_nc("claude_runner").debug(
                    "no_change_verify_error", error=type(_nc_err).__name__)
            print(
                f"[GATE 3] NO_CHANGES_NEEDED: {_no_diff_reason} "
                f"(grounded_verify={_nc_verify.get('verified')} "
                f"reason={_nc_verify.get('reason')})",
                flush=True,
            )
            await _emit("preflight_status", __import__("v2.owner_internals", fromlist=["x"]).no_change_event(  # one plain line
                project.get('name', project_id), _no_diff_reason))
            _log_execution_run(True, "")
            _nc_result = {
                "ok":              True,
                "no_diff":         True,
                "no_diff_reason":  _no_diff_reason,
                "response":        final_text or "",
                "pr_url":          "",
                "branch":          "",
                "commit_sha":      "",
                "files_changed":   [],
                "diff_stat":       "",
                "diff":            "",
                "preview_url":     "",
                "tokens":          {
                    "input":  total_input_tok,
                    "output": total_output_tok,
                    "total":  total_input_tok + total_output_tok,
                    "rounds": rounds,
                },
            }
            # PIPELINE-stamped grounding flag — set ONLY from the disk
            # verifier's result, never from model self-report (the tripwire
            # test test_no_change_verified_grounding_tripwire.py walls this).
            if _nc_verify.get("verified") is True:
                _nc_result["no_change_verified"] = True
                _nc_result["no_change_evidence"] = _nc_verify.get("evidence") or {}
            return _nc_result
        print(f"[GATE 3] PASSED: {len(changed_files)} {'doc files (documentation todo)' if _gate3_reason == 'ok_docs' else 'code files'}", flush=True)

        # ── PROOF-OF-WORK GATE (per expert review 2026-05-04) ─────────
        # Hard-fail when the executor returned without doing the work
        # it was supposed to do. Catches the failure mode that ate
        # spec S-Y7DNWH on 2026-05-04: the planner emitted a perfect
        # plan, the regex extractor hit a markdown edge case and
        # produced expected_files=[], the plan-completion gate (which
        # only fires when expected_files is non-empty) was bypassed,
        # the executor LLM ran 0 rounds / 0 tool calls / 0 file
        # changes, and the pipeline marked the milestone `complete`
        # with no PR. The customer saw a branch name and nothing else.
        #
        # Two failure shapes blocked here:
        #
        #   (a) plan listed files (expected_files non-empty) but
        #       executor changed zero — broken run (token cap, silent
        #       tool skip, refusal), NOT a real "no changes needed".
        #
        #   (b) executor was asked to ship (open_pr=True) but made
        #       zero tool rounds AND zero file changes — independent
        #       of expected_files this is "executor never tried".
        #       The previous shape says nothing about whether the LLM
        #       was ever invoked; this shape catches that.
        #
        # Forensic logging on either path so the next investigation
        # has the rounds count, final_text preview, and counts to
        # diagnose without rerunning the prompt.
        _pow_failed = False
        _pow_reason = ""
        if expected_files and not changed_files:
            _pow_failed = True
            _pow_reason = (
                f"EXECUTOR_ZERO_FILE_CHANGE: plan listed "
                f"{len(expected_files)} file(s) to modify but executor "
                f"changed zero. Likely broken run (token cap, silent "
                f"tool skip, or refusal). Plan files: "
                f"{', '.join(expected_files[:6])}"
            )
        elif rounds == 0 and open_pr and not changed_files:
            _pow_failed = True
            _pow_reason = (
                "EXECUTOR_ZERO_ROUNDS: executor was asked to ship "
                "(open_pr=True) but made zero tool calls. The LLM "
                "received an empty/malformed prompt or finished its "
                "turn without invoking any tool."
            )

        # ── Framework-specific validators removed 2026-05-28 ──
        # The previous EF Core unpaired-migration regex policer is
        # gone. Reason: SquadCode targets every framework
        # (EF, Django, Alembic, Rails, Prisma, Sequelize, Knex,
        # golang-migrate, Flyway, Liquibase, Goose, Diesel, …) and
        # every model. Hard-coding regex policers per ORM is a losing
        # game and contradicts the founder principle "trust the LLM
        # but help it, don't write code for it". The right shape is:
        #   - Builder routing (`_BUILDER_ROUTED_CLIS` in
        #     `v2/tools/local_tools.py`) gives the executor real
        #     access to the framework CLI it needs.
        #   - A framework-agnostic prompt rule in `v2/agents/unified.py`
        #     tells the model to use the CLI for migrations and stop
        #     rather than hand-author files when the CLI fails.

        if _pow_failed:
            print(
                f"[claude_runner] PROOF-OF-WORK FAIL: {_pow_reason}",
                flush=True,
            )
            print(
                f"[claude_runner] forensic: rounds={rounds} "
                f"expected_files={len(expected_files or [])} "
                f"changed_files={len(changed_files)} "
                f"final_text_len={len(final_text or '')} "
                f"final_text_sha={sha8(final_text or '')}",
                flush=True,
            )
            await _emit("error", {"error": _pow_reason})
            _log_execution_run(False, _pow_reason)
            return {
                "ok": False,
                "response": (
                    "❌ Executor produced no work despite being asked "
                    "to ship. Not pushing.\n\n" + _pow_reason
                ),
                "pr_url": None,
                "branch": None,
                "repo_full": repo_full,
                "files_changed": changed_files or [],
                "error_code": "EXECUTOR_PROOF_OF_WORK",
                "tokens": {
                    "input": total_input_tok,
                    "output": total_output_tok,
                    "rounds": rounds,
                },
            }

        # Reached only after GATE 3 passed and proof-of-work passed, so the
        # execution reasoning loop succeeded (the failure/no-change paths above
        # already emitted + returned). Record it once before the git steps —
        # commit/push outcomes belong to later stages, not the agentic loop.
        _log_execution_run(bool(changed_files), "" if changed_files else "no_changes_uncaught")

        if changed_files:
            # Agent finished — proceed to commit
            print(f"[claude_runner] Committing {len(changed_files)} files", flush=True)

            # .gitignore already enforced at step 2b — just reset and re-add
            safe_run(["git", "reset", "HEAD"], cwd=tmpdir, deadline_seconds=120)
            safe_run(["git", "add", "-A"], cwd=tmpdir, deadline_seconds=300)

            # Double-check: forcefully unstage any obj/bin that slipped through
            for _artifact_dir in ["obj", "bin", "node_modules", "dist", ".vs", ".angular", "__pycache__"]:
                safe_run(["git", "rm", "-r", "--cached", "--ignore-unmatch", _artifact_dir],
                         cwd=tmpdir, deadline_seconds=120)

            # Remove SquadCode-internal + secret files from repo before
            # commit. Walks the staged list and removes anything that
            # matches the deny module (.sq_*, _squadcode_*, .env*, *.pem,
            # *.key, plus exact names like credentials.json / id_rsa).
            # Glob match means we catch FUTURE internal files without
            # touching this code.
            try:
                _staged = safe_run(["git", "diff", "--cached", "--name-only"],
                                   cwd=tmpdir, deadline_seconds=60)
                _staged_paths = [p.strip() for p in (_staged.stdout or "").splitlines() if p.strip()]
                # Files already at HEAD — so the deploy/junk guard below strips
                # only NEWLY-ADDED sensitive files, never a pre-existing edit.
                _head_ls = safe_run(["git", "ls-tree", "-r", "HEAD", "--name-only"],
                                    cwd=tmpdir, deadline_seconds=60)
                _head_files = {p.strip() for p in (_head_ls.stdout or "").splitlines() if p.strip()}
            except Exception:
                _staged_paths = []
                _head_files = set()
            # Plus any working-tree files matching the pattern that
            # weren't yet staged (defense in depth — they'll be picked
            # up by the next `git add -A`).
            try:
                _wt = safe_run(["git", "ls-files", "--others", "--exclude-standard"],
                               cwd=tmpdir, deadline_seconds=60)
                _wt_paths = [p.strip() for p in (_wt.stdout or "").splitlines() if p.strip()]
            except Exception:
                _wt_paths = []
            _rails_hook("observe_commit", _staged_paths + _wt_paths, ctx=_bctx)  # A+++ 2.4 secrets rail (shadow)
            # denied_in = secrets/internal (ALWAYS strip). sensitive_deploy_in =
            # deploy/CI/infra + IDE/OS junk a code fix must not ADD to a customer
            # repo (the 2026-09-08 EB-hijack incident) — new files only.
            _sensitive_now = [p for p in _sq_artifacts.sensitive_deploy_in(_staged_paths + _wt_paths)
                              if p not in _head_files]
            # Super-admin requester: keep them, audited.
            _sensitive_now, _sa_kept = _sa_deploy.split_for_commit(
                _sensitive_now, session_id=task_id or request_id, pr_meta=pr_meta, repo_full=repo_full,
                branch=branch, default_branch=_default_branch)
            _meta["superadmin_deploy_warning"] = _sa_deploy.pr_warning_for_session(  # sticky across chained todos
                (task_id or request_id) if (_sa_kept or base_branch or _persistent_ws_used) else None, extra=_sa_kept)
            _denied_now = _sq_artifacts.denied_in(_staged_paths + _wt_paths) + _sensitive_now
            for _secret_file in _denied_now:
                safe_run(["git", "rm", "-f", "--ignore-unmatch", _secret_file],
                         cwd=tmpdir, deadline_seconds=60)

            # Re-add after cleanup (picks up the .gitignore changes). Defense in depth: AFTER
            # re-add, `git rm --cached` again for matched staged paths (tracked files bypass .gitignore).
            safe_run(["git", "add", "-A"], cwd=tmpdir, deadline_seconds=300)
            try:
                _staged_after = safe_run(["git", "diff", "--cached", "--name-only"],
                                         cwd=tmpdir, deadline_seconds=60)
                _after_paths = [p.strip() for p in (_staged_after.stdout or "").splitlines() if p.strip()]
                _denied_after = (_sq_artifacts.denied_in(_after_paths)
                                 + [p for p in _sq_artifacts.sensitive_deploy_in(_after_paths)
                                    if p not in _head_files and p not in _sa_kept])
            except Exception:
                _denied_after = []
            for _secret_file in _denied_after:
                safe_run(["git", "rm", "-f", "--cached", "--ignore-unmatch", _secret_file],
                         cwd=tmpdir, deadline_seconds=60)
            if _denied_now or _denied_after:
                print(
                    f"[claude_runner] safety net stripped denied files "
                    f"(pre-stage={_denied_now}, post-stage={_denied_after})",
                    flush=True,
                )

            # ── EF Core migration ID guard (founder rule 2026-06-03) ──
            # The executor model sometimes scaffolds an EF Core migration
            # file with a short timestamp prefix (`20260603_Name.cs`
            # instead of the EF convention `yyyyMMddHHmmss_Name.cs`).
            # That breaks the customer's migration ordering FOREVER
            # because ASCII `_` (0x5F) sorts AFTER every digit (0x30-
            # 0x39) — the next normally-scaffolded migration on the
            # same day would run BEFORE the short-prefix one. Detect +
            # rename at commit time so the customer's repo never sees
            # the malformed ID. See v2/migration_id_guard.py for the
            # exact rules.
            try:
                from v2.migration_id_guard import enforce_migration_id_convention
                _staged_now = [
                    p.strip()
                    for p in (_staged_after.stdout or "").splitlines()
                    if p.strip()
                ] if "_staged_after" in dir() else None
                _mig_renamed = enforce_migration_id_convention(
                    tmpdir, staged_files=_staged_now,
                )
                if _mig_renamed:
                    # Re-add so the renamed + content-rewritten files
                    # are picked up by the imminent commit.
                    safe_run(["git", "add", "-A"], cwd=tmpdir, deadline_seconds=300)
                    print(
                        f"[claude_runner] migration_id_guard renamed "
                        f"{len(_mig_renamed)} EF Core migration file(s): "
                        f"{_mig_renamed}",
                        flush=True,
                    )
            except Exception as _mig_err:
                # Never block a commit on a guard failure — log loud
                # and let the (possibly mis-named) migration ship.
                print(
                    f"[claude_runner] migration_id_guard skipped: "
                    f"{type(_mig_err).__name__}: {str(_mig_err)[:160]}",
                    flush=True,
                )

            # ── No-deletion guarantee (founder rule 2026-05-21) ───────
            # SquadCode never deletes files. If the executor removed or
            # renamed-away any tracked file, restore it from HEAD so it
            # survives into the PR — unused/legacy code is left in
            # place, never deleted. The ONLY allowed removals are the
            # SquadCode-internal / secret files stripped just above
            # (they stay in the deny set and are skipped here).
            try:
                _ns = safe_run(["git", "diff", "--cached", "--name-status"],
                               cwd=tmpdir, deadline_seconds=60)
                _restored: list[str] = []
                for _line in (_ns.stdout or "").splitlines():
                    _parts = _line.split("\t")
                    if len(_parts) < 2:
                        continue
                    _status = _parts[0].strip()
                    if _status.startswith("D"):
                        _del_path = _parts[-1].strip()
                    elif _status.startswith("R"):
                        # Rename = old path deleted + new path added.
                        # Restore the old path so both survive.
                        _del_path = _parts[1].strip()
                    else:
                        continue
                    if not _del_path or _sq_artifacts.denied_in([_del_path]):
                        continue  # secret / internal file — stays removed
                    safe_run(["git", "checkout", "HEAD", "--", _del_path],
                             cwd=tmpdir, deadline_seconds=60)
                    _restored.append(_del_path)
                if _restored:
                    safe_run(["git", "add", "-A"], cwd=tmpdir, deadline_seconds=300)
                    print(
                        f"[claude_runner] no-deletion guarantee restored "
                        f"{len(_restored)} file(s) the executor removed: "
                        f"{_restored}",
                        flush=True,
                    )
            except Exception as _nde:
                print(
                    f"[claude_runner] no-deletion restore step failed: "
                    f"{type(_nde).__name__}: {str(_nde)[:160]}",
                    flush=True,
                )

            # 2026-11-09 the step's own new/modified test files leave the commit unless asked
            changed_files = _no_tests_guard.commit_step(tmpdir, safe_run, pr_meta, task, changed_files, _meta)
            # ── Option G (founder rule 2026-05-10): per-todo skips preflight ──
            # When `defer_push_and_pr=True`, the per-todo preflight + plan-gate
            # are also skipped. ONE preflight runs at spec finalize against the
            # accumulated branch in the persistent workspace; the per-project
            # finalize push opens the draft PR only when that preflight is green.
            #
            # Defaults below ensure variables that the original preflight block
            # set (e.g. `_commit_title`) are still defined for the commit-message
            # builder + downstream code that runs even when defer=True.
            _commit_title = _meta.get("title", "")[:72] or (
                "update " + ", ".join(f[:20] for f in changed_files[:3])
            )
            _diff_stat = ""
            _diff_full = ""
            _diff_per_file: dict[str, str] = {}
            if defer_push_and_pr:
                print(
                    "[claude_runner] defer_push_and_pr=True — skipping per-todo "
                    "preflight; ONE build runs at spec finalize on the accumulated "
                    "branch. Saves ~7min × N todos.",
                    flush=True,
                )
                # Still report WHAT is being committed: the post-exec Jev judge read an
                # empty diff_stat for every deferred todo -> false "not delivered" verdicts.
                _diff_stat = (safe_run(["git", "diff", "--cached", "--stat"], cwd=tmpdir,
                                       deadline_seconds=120).stdout or "")[:2000]
            else:
                # ── Preflight: local build + test before push ─────────────
                # Same self-heal loop as the post-CI ratchet, but runs in the
                # executor's working tree before the branch is ever pushed.
                # If it stays red after max iterations, we still push (option A)
                # — remote CI is the ultimate gate, and integration tests that
                # require external services (SQL Server, Redis, HTTP) will
                # always fail locally inside the agent container.
                #
                # Fail-loud contract (Gap 6.1, 2026-04-18): we scope exception
                # handling tightly. Module-level import failures (preflight
                # module missing) are tolerated so pre-rollout environments
                # still push. Runtime errors INSIDE run_preflight — the thing
                # whose job is to catch build/test bugs — must surface. A
                # blanket try/except: pass was masking real regressions (the
                # whole point of preflight is to block broken pushes).
                try:
                    from agent.ci.preflight import run_preflight
                except ImportError as _pf_imp_err:
                    print(
                        f"[claude_runner] Preflight module not available, skipping: {_pf_imp_err}",
                        flush=True,
                    )
                    run_preflight = None  # type: ignore

                if run_preflight is not None:
                    async def _preflight_status(_msg: str):
                        await _emit("preflight_status", {"msg": _msg})

                    # B3: book wall-clock to costs. spec_id MUST be a real
                    # spec_id — don't fall back to task_id (session UUID),
                    # same fix shape as B1's cost.meter fix.
                    _pf_spec_id = (pr_meta or {}).get("spec_id") or None
                    _pf_tenant_id = (pr_meta or {}).get("tenant_id") or ""
                    import time as _t_pf
                    _pf_start_ts = _t_pf.perf_counter()
                    _pf = await run_preflight(
                        cwd=tmpdir,
                        project=project,
                        project_id=project_id,
                        original_task=task,
                        on_status=_preflight_status,
                        # WS3 (2026-06-13): per-todo preflight uses 2 self-heal
                        # iterations, not 3. The convergence rule already aborts
                        # on 2 consecutive identical errors, so a 3rd cold build
                        # on a genuinely-stuck todo is usually wasted wall-clock
                        # (~one full CodeBuild). Finalize keeps the default 3.
                        max_iterations=2,
                        spec_id=_pf_spec_id,
                        tenant_id=_pf_tenant_id,
                        todo_idx=(pr_meta or {}).get("todo_index"),
                    )
                    _pf_elapsed = _t_pf.perf_counter() - _pf_start_ts
                    try:
                        from cost.meter import charge as _b3_charge
                        _b3_outcome = (
                            "green" if getattr(_pf, "green", False)
                            else ("skipped" if getattr(_pf, "skipped", False)
                                  else ("setup_failure" if getattr(_pf, "setup_failure", False)
                                        else "red"))
                        )
                        _b3_charge(
                            spec_id=_pf_spec_id, project_id=project_id,
                            tenant_id=_pf_tenant_id,
                            todo_id=(pr_meta or {}).get("todo_id") or None,
                            kind="build_minutes", build_seconds=_pf_elapsed,
                            metadata={
                                "stage": "build", "phase": "per_todo_preflight",
                                "outcome": _b3_outcome,
                                "iterations": int(getattr(_pf, "iterations", 0) or 0),
                            },
                        )
                    except Exception as _b3_err:
                        print(f"[claude_runner] B3 cost.meter failed (non-fatal): {_b3_err}", flush=True)

                    if _pf.files_changed:
                        # Self-heal edited files — re-stage before commit
                        safe_run(["git", "add", "-A"], cwd=tmpdir, deadline_seconds=300)
                        for _nf in _pf.files_changed:
                            if _nf not in changed_files:
                                changed_files.append(_nf)

                    if _pf.setup_failure:
                        # Builder sandbox is missing the tool required to
                        # run the build (e.g. `ng`, `dotnet`, `npm`).
                        # Preflight never actually verified anything —
                        # pushing here would open a PR that CI can't
                        # triage either, because the missing tool is the
                        # builder sandbox's problem, not the remote CI's.
                        # Fail loud; do NOT push. Observed 2026-04-22 on
                        # PR #30 (Studyportal / Angular): `ng: not found`
                        # slipped through the old "same error twice →
                        # push anyway" fallback and shipped an orphan PR.
                        _pf_err_msg = (_pf.last_error or "")[:300].replace("\n", " ")
                        # W1 final: plain-language reason (sandbox down vs
                        # tool missing) — see builder_client.setup_failure_text.
                        from integrations.builder_client import setup_failure_text as _sft
                        _pf_why = _sft(_pf.missing_tool)
                        await _emit("preflight_status", {"msg": f"❌ {_pf_why}"})
                        return {
                            "ok": False,
                            "response": (
                                f"❌ Preflight setup failure: {_pf_why}\n\n"
                                f"Raw error:\n{_pf_err_msg}"
                            ),
                            "pr_url":        None,
                            "branch":        None,
                            "files_changed": changed_files,
                            "error":         f"preflight_setup_failure: missing {_pf.missing_tool}",
                        }

                    if not _pf.green and not _pf.skipped:
                        _pf_err_msg = (_pf.last_error or "")[:1500].replace("\n", " ")
                        await _emit("preflight_status", {
                            "msg": (
                                f"❌ Preflight failed after {_pf.iterations} iteration(s) "
                                f"(`{_pf.failed_command}`). Blocking push — build must be green before merging. "
                                f"Last error: {_pf_err_msg}"
                            ),
                        })
                        return {
                            "ok": False,
                            "response": (
                                f"❌ Build failed after {_pf.iterations} self-heal attempt(s) and is still red. "
                                f"Not pushing — a broken build should not become a PR.\n\n"
                                f"Fix the build error and re-send the task.\n\n"
                                f"Last error:\n{(_pf.last_error or '')[:2000]}"
                            ),
                            "pr_url":        None,
                            "branch":        None,
                            "files_changed": changed_files,
                            "error":         f"preflight_red: {(_pf.last_error or '')[:300]}",
                        }

                # ── Plan-completion threshold gate ──────────────────────
                # Three-tier policy (refined 2026-05-06 after the framework
                # best-practices layer landed):
                #
                #   - PASS (warning only) when preflight build was green
                #     AND the executor produced ≥1 file. The work compiles,
                #     so a path mismatch with the planner is "planner
                #     over-prediction" — not a broken run. The framework
                #     best-practices layer (see indexer/best_practices/*.md)
                #     deliberately steers the executor away from planner-
                #     prescribed paths when those paths conflict with
                #     framework conventions (e.g. planner says
                #     `design-tokens.ts`, angular.md says SCSS only,
                #     executor writes `.scss`). Blocking the push there
                #     punishes the executor for following project conventions.
                #
                #   - BLOCK when coverage is catastrophic: zero expected
                #     files got edited AND the executor produced 0 files
                #     overall (genuinely broken — token limit mid-loop,
                #     silent tool skip, regex bug in the extractor).
                #
                #   - BLOCK when ratio>plan-gate-block-ratio AND preflight
                #     did NOT verify the build green. Preserves the
                #     2026-04-22 PR #30 safeguard for cases where preflight
                #     was skipped or unavailable.
                #
                #   - WARN otherwise. Customer sees promised-vs-actual list
                #     in the PR body.
                #
                # Threshold tunable (default 0.5).
                # 2026-05-06: customer's Studyportal todo had preflight green +
                # 4 expected files / 0 produced (planner predicted .js + .ts
                # paths, executor wrote .scss + .ts variants). Old logic blocked.
                # New logic: preflight green + 3 files committed → push.
                # Retained for telemetry / the warn branch's context only.
                # NO LONGER part of the block decision (2026-06-17): a green
                # build must not excuse a majority-miss — see the breach logic
                # below. `noqa` since it's intentionally informational now.
                _preflight_verified_green = (  # noqa: F841
                    run_preflight is not None
                    and "_pf" in locals()
                    and bool(getattr(_pf, "green", False))
                )
                _planner_missing_files: list[str] = []
                if expected_files:
                    _planner_missing_files = _diff_plan_vs_actual(
                        expected_files, changed_files,
                    )
                    if _planner_missing_files:
                        _miss_n = len(_planner_missing_files)
                        _exp_n = len(expected_files)
                        _miss_ratio = _miss_n / _exp_n if _exp_n else 0.0
                        _edited_from_expected = _exp_n - _miss_n
                        # ── 2026-06-17 fix: a GREEN BUILD does not mean the
                        # FEATURE is complete. ──────────────────────────────
                        # Pre-fix, the high-miss breach was excused whenever
                        # preflight was green. That shipped real partials: a
                        # contact-form-message spec planned 3 files, the
                        # executor edited 1 (a constants/.ts file that still
                        # COMPILES), preflight went green, the gate said "ship"
                        # → customer got a no-op PR (1 of 3 files, textarea
                        # never rendered). Editing 1 of N files almost always
                        # still builds; "builds" ≠ "plan satisfied" (CLAUDE.md
                        # Law #6). The decision is now in the pure helper
                        # _plan_gate_should_block — build color is NOT an input.
                        # The green-preflight escape survives only as the
                        # low-ratio over-scope case (handled by the warn branch
                        # below, which runs when should_block is False).
                        _should_block = _plan_gate_should_block(
                            expected_count=_exp_n,
                            missing_count=_miss_n,
                            changed_count=len(changed_files),
                            block_ratio=0.5,
                        )

                        _missing_display = ", ".join(_planner_missing_files[:8])
                        if _miss_n > 8:
                            _missing_display += f", … (+{_miss_n - 8} more)"

                        if _should_block:
                            print(
                                f"[claude_runner] plan-completion gate BLOCKED — "
                                f"{_miss_n}/{_exp_n} files missing "
                                f"({_miss_ratio:.0%}); ratio>{0.5:.0%} "
                                f"is treated as a broken run, not over-scope. "
                                f"Not pushing. Missing: {_missing_display}",
                                flush=True,
                            )
                            await _emit("plan_incomplete_block", {
                                "missing": _planner_missing_files[:20],
                                "expected": _exp_n,
                                "edited_from_expected": _edited_from_expected,
                                "ratio": _miss_ratio,
                            })
                            return {
                                "ok": False,
                                "response": (
                                    f"❌ Plan coverage too low to ship — "
                                    f"{_miss_n} of {_exp_n} files the planner "
                                    f"listed were NOT edited "
                                    f"({_miss_ratio:.0%} missing). This looks "
                                    f"like a broken run (rate limit, token "
                                    f"cap, or silent tool skip), not a real "
                                    f"partial fix. Not pushing.\n\n"
                                    f"Missing files:\n"
                                    + "\n".join(f"  - {p}" for p in _planner_missing_files[:20])
                                ),
                                "pr_url":        None,
                                "branch":        None,
                                "files_changed": changed_files,
                                "error":         f"plan_incomplete_block: {_missing_display}",
                            }

                        # Below threshold — treat as over-scope, warn only.
                        print(
                            f"[claude_runner] plan-completion WARNING — "
                            f"{_miss_n}/{_exp_n} files missing "
                            f"({_miss_ratio:.0%}); under {0.5:.0%} "
                            f"block threshold, surfaced in PR body.",
                            flush=True,
                        )
                        await _emit("plan_incomplete_warning", {
                            "missing": _planner_missing_files[:20],
                            "expected": _exp_n,
                            "edited": len(changed_files),
                        })
                        try:
                            _meta["planner_missing_files"] = list(_planner_missing_files)
                            _meta["planner_expected_count"] = _exp_n
                        except Exception:
                            pass

                # Verify no build artifacts or secrets are staged
                _staged = safe_run(["git", "diff", "--cached", "--name-only"], cwd=tmpdir, deadline_seconds=120)
                _bad_files = [f for f in _staged.stdout.splitlines() if any(
                    f.startswith(d) or f"/{d}" in f for d in ["obj/", "bin/", "node_modules/", "dist/"]
                ) or _sq_artifacts.is_denied_path(f)]
                if _bad_files:
                    print(f"[claude_runner] WARNING: build artifacts still staged, removing: {_bad_files[:5]}", flush=True)
                    for _bf in _bad_files:
                        safe_run(["git", "reset", "HEAD", "--", _bf], cwd=tmpdir, deadline_seconds=60)

                # Capture diff BEFORE committing (for user preview)
                _diff_r = safe_run(["git", "diff", "--cached", "--stat"], cwd=tmpdir, deadline_seconds=120)
                _diff_stat = _diff_r.stdout[:2000] if _diff_r.stdout else ""
                _diff_full_r = safe_run(["git", "diff", "--cached"], cwd=tmpdir, deadline_seconds=120)
                _diff_full = _diff_full_r.stdout[:8000] if _diff_full_r.stdout else ""

                _commit_title = _meta.get("title", "")[:72] or "update " + ", ".join(f[:20] for f in changed_files[:3])

                # ── Preview build + deploy (BEFORE commit/push) ─────────────
                # Build a Docker image from the working tree (uncommitted
                # changes are what the customer is reviewing), push to ECR,
                # tell Coolify to pull + run, get back a preview URL.
                #
                # Semantics:
                #   - status="built"        → preview is live, URL saved to
                #                             _meta["preview_result"], pipeline
                #                             continues to commit+push.
                #   - status="skipped"      → no preview config for this repo,
                #                             or SQ_PREVIEW_ENABLED=false. Fall
                #                             through to normal push (unchanged
                #                             behaviour).
                #   - status="build_failed" → image didn't build. Don't push,
                #                             don't open PR, no billing.
                #                             Return failure with build log tail.
                #   - status="deploy_failed"→ image built but Coolify couldn't
                #                             run it. Treat as hard failure —
                #                             if it can't run, customer can't
                #                             approve.
                #   - status="error"        → builder/Coolify unreachable. Block
                #                             push on the safe side.
                _preview_result = None
                if not _meta.get("skip_solo_verify"):
                    try:
                        from v2.orchestration import preview_phases as _pp
                        _preview_result = await _pp.build_preview_for_workspace(
                            workspace_path=tmpdir,
                            repo=repo_full,
                            branch=branch,
                            session_id=task_id or request_id,
                            milestone_id=_meta.get("milestone_id"),
                            tag_prefix=branch,
                            tenant_id=project.get("tenant_id", "") or "",
                            project_id=project_id,
                        )
                        _meta["preview_result"] = {
                            "status":      _preview_result.status,
                            "preview_url": _preview_result.preview_url,
                            "image_uri":   _preview_result.image_uri,
                            "error":       _preview_result.error,
                            "duration_s":  _preview_result.duration_s,
                        }
                        await _emit("preview_phase", {
                            "status":      _preview_result.status,
                            "preview_url": _preview_result.preview_url,
                            "image_uri":   _preview_result.image_uri,
                            "duration_s":  _preview_result.duration_s,
                            "error":       _preview_result.error,
                        })
                        print(
                            f"[claude_runner] preview phase → status={_preview_result.status} "
                            f"url={_preview_result.preview_url or '-'} "
                            f"duration={_preview_result.duration_s:.1f}s",
                            flush=True,
                        )
                    except Exception as _perr:
                        print(f"[claude_runner] preview phase crashed: {_perr}", flush=True)
                        _preview_result = None

                if _preview_result is not None and _preview_result.status in ("build_failed", "deploy_failed", "error"):
                    # The preview phase's `error` already contains a tail of
                    # the docker stderr (preview_phases.py composes it that
                    # way as of 2026-05-02). Use it directly so the
                    # customer + operator see WHY the build failed, not
                    # just "build failed".
                    _stderr_tail = (
                        _preview_result.build_stderr_tail
                        or _preview_result.build_stdout_tail
                        or ""
                    ).strip()
                    _msg = (
                        f"❌ Preview {_preview_result.status.replace('_', ' ')} — not pushing.\n\n"
                        f"Reason: {_preview_result.error or 'unknown'}\n\n"
                        + (f"Build stderr tail:\n```\n{_stderr_tail[-2000:]}\n```"
                           if _stderr_tail else "")
                    )
                    await _emit("preview_blocked", {
                        "status":      _preview_result.status,
                        "error":       _preview_result.error,
                        "image_uri":   _preview_result.image_uri,
                        # Surface the stderr tail so callers (Slack/WA
                        # bridge, admin panel, audit log) can show the
                        # operator what actually broke.
                        "stderr_tail": _stderr_tail[-2000:] if _stderr_tail else "",
                    })
                    return {
                        "ok":            False,
                        "response":      _msg,
                        "pr_url":        None,
                        "branch":        None,
                        "files_changed": changed_files,
                        "error":         f"preview_{_preview_result.status}: {(_preview_result.error or '')[:200]}",
                        # Also attach to the result dict so the spec_pipeline
                        # caller can render it in the customer-facing
                        # serial-chain rollup message.
                        "preview_stderr_tail": _stderr_tail[-2000:] if _stderr_tail else "",
                    }

            # Commit message: when single-PR lifecycle is enabled for this
            # tenant, build a structured message with RFC-5322 trailers
            # (Spec/Todo/Approved-by/Preview/Cost-cents). When off, fall
            # back to the legacy single-line message.
            _commit_msg = __import__("branding").commit_subject(
                _pii.scrub(_commit_title, [(pr_meta or {}).get('approved_by')]), (pr_meta or {}).get("commit_type") or "")
            try:
                from pr_lifecycle import build_commit_message as _prl_msg
                from pr_lifecycle import is_enabled as _prl_enabled
                _prm = pr_meta or {}
                if _prl_enabled(_prm.get("tenant_id")):
                    _commit_msg = _prl_msg(
                        title=_commit_title or "update",
                        commit_type=(_prm.get("commit_type") or "feat"),
                        spec_id=_prm.get("spec_id") or task_id or request_id,
                        todo_id=_prm.get("todo_id"),
                        todo_index=_prm.get("todo_index"),
                        todo_total=_prm.get("todo_total"),
                        revision=int(_prm.get("revision") or 1),
                        approved_by=_prm.get("approved_by"),
                        approved_via=_prm.get("approved_via"),
                        preview_url=(
                            _prm.get("preview_url")
                            or (_meta.get("preview_result") or {}).get("preview_url")
                        ),
                        cost_cents=_prm.get("cost_cents"),
                    )
            except Exception as _trailer_err:
                print(f"[claude_runner] commit-trailer build failed (using legacy msg): {_trailer_err}", flush=True)

            # Executor-discipline: wrong-method grafts the commit gate flags,
            # propagated to the caller's repair loop. Init here (always runs on
            # the commit path) so the success return can never NameError.
            _graft_records: list = []
            # ── Phase 5: contract-aware commit-time gate ─────────────────
            # When the spec contains cross-todo contracts (Phase 1), each
            # todo's diff MUST conform to every contract this todo
            # participates in (as producer OR consumer). The gate runs
            # AFTER staging is finalized but BEFORE git commit — if a
            # violation is detected in strict mode, we skip the commit
            # entirely and return a customer-visible reason. Shadow mode
            # (default) logs the violation but still commits so the team
            # can see real failure rates before enforcing.
            #
            # Diff is extracted per-file from `git diff --cached` so the
            # adapters see the exact bytes git is about to commit.
            try:
                from v2.contracts.commit_gate import (
                    load_gate_inputs as _lgi,  # noqa: PLC0415  # durable inputs (2026-09-06)
                )
                from v2.contracts.schema import (
                    resolve_contract_todo_ids as _resolve_ids,
                )
                from v2.contracts.verifier import (  # noqa: PLC0415
                    verify_contracts_locked as _verify_locked,
                )
                from v2.contracts.verifier import (
                    verify_todo_against_contracts as _verify_todo,
                )
                _ct_contracts, _ct_idx0, _ct_todo_id_g = _lgi(pr_meta)
                _ct_todo_idx = (_ct_idx0 + 1) if _ct_idx0 is not None else None
                # Stamp the stable todo_id onto each contract party from
                # the spec's ordered todo list (0-based order == the
                # contract's authoring todo_idx). This is the bridge
                # between spec-authoring (idx) and execution (stable id).
                _ct_all_todos = (pr_meta or {}).get("all_todos") or []
                if _ct_contracts and isinstance(_ct_all_todos, list) and _ct_all_todos:
                    _ct_idx_to_id = {
                        i: (t.get("id") or t.get("todo_id") or "")
                        for i, t in enumerate(_ct_all_todos)
                        if isinstance(t, dict) and (t.get("id") or t.get("todo_id"))
                    }
                    if _ct_idx_to_id:
                        _ct_contracts = _resolve_ids(_ct_contracts, _ct_idx_to_id)
                if _ct_contracts and _ct_todo_idx is not None:
                    # ── Status-locking gate (2026-06-11) ──────────────
                    # Executor only builds against `locked` contracts.
                    # Shadow by default — logs +
                    # allows in-flight `proposed` contracts; strict blocks.
                    _lk_result = _verify_locked(
                        contracts=_ct_contracts,
                        tenant_id=((pr_meta or {}).get("tenant_id") or ""),
                    )
                    if _lk_result.verdicts:
                        print(
                            f"[claude_runner] contract-lock gate "
                            f"mode={_lk_result.enforce_mode} "
                            f"ok={_lk_result.ok} "
                            f"unlocked={len(_lk_result.verdicts)}",
                            flush=True,
                        )
                    if not _lk_result.ok:
                        # I1 (structural, 2026-06-28): NEVER block a commit on
                        # contract lock state — blocking = failing the task =
                        # forbidden. Recorded for the operator; the commit
                        # proceeds and self-heals at finalize. (Was: a strict
                        # early-return that refused the commit.)
                        print(
                            f"[claude_runner] contract-lock divergence "
                            f"(mode={_lk_result.enforce_mode}, non-blocking "
                            f"per I1): {_lk_result.error_message[:160]}",
                            flush=True,
                        )
                    # Collect per-file staged diffs.
                    _ct_files_out = safe_run(
                        ["git", "diff", "--cached", "--name-only"],
                        cwd=tmpdir, deadline_seconds=60,
                    )
                    _ct_changed = [
                        p.strip()
                        for p in (_ct_files_out.stdout or "").splitlines()
                        if p.strip()
                    ]
                    _ct_diffs: dict[str, str] = {}
                    for _path in _ct_changed:
                        try:
                            _ct_one = safe_run(
                                ["git", "diff", "--cached", "--", _path],
                                cwd=tmpdir, deadline_seconds=120,
                            )
                            _ct_diffs[_path] = _ct_one.stdout or ""
                        except Exception:
                            continue
                    # pr_meta.todo_index is 1-BASED (idx+1); contract
                    # parties author todo_idx 0-BASED. Convert for the
                    # idx-fallback path. The stable todo_id (already in
                    # pr_meta) is the primary join key and is skew-free.
                    _ct_todo_id = (pr_meta or {}).get("todo_id") or ""
                    _ct_result = _verify_todo(
                        contracts=_ct_contracts,
                        todo_idx=int(_ct_todo_idx) - 1,
                        todo_id=str(_ct_todo_id),
                        project=project,
                        diff_files=_ct_diffs,
                        tenant_id=((pr_meta or {}).get("tenant_id") or ""),
                    )
                    if _ct_result.contract_ids_checked:
                        print(
                            f"[claude_runner] contract gate "
                            f"mode={_ct_result.enforce_mode} "
                            f"ok={_ct_result.ok} "
                            f"checked={_ct_result.contract_ids_checked} "
                            f"verdicts={len(_ct_result.verdicts)}",
                            flush=True,
                        )
                    # Surface any wrong-method graft to the caller's repair loop.
                    _graft_records = list(getattr(_ct_result, "grafts", None) or [])
                    if not _ct_result.ok:
                        # I1 (structural, 2026-06-28): NEVER block a commit on
                        # a contract-conformance divergence — blocking =
                        # failing the task = forbidden. Recorded for the
                        # operator; the commit proceeds and self-heals at
                        # finalize (reconcile + P3 realign). (Was: a strict
                        # early-return that refused the commit.)
                        print(
                            f"[claude_runner] contract divergence "
                            f"(mode={_ct_result.enforce_mode}, non-blocking "
                            f"per I1): {_ct_result.error_message[:160]}",
                            flush=True,
                        )
                        # ── P3-corrective: consumer→contract auto-realign ──
                        # The consumer's staged call drifted from the locked
                        # contract (the GET↔POST class). CONFORM it here —
                        # PRE-commit, PRE-PR — so no PR carries the bad call
                        # and the task never fails. Conservative + bounded:
                        # only an unambiguous method-drift is patched, the
                        # LLM returns a minimal {old,new} substring, and the
                        # apply is deterministic. Shadow by default
                        # (SQ_CONTRACT_REALIGN); `apply` writes + re-stages.
                        try:
                            from v2.contracts import realign as _realign  # noqa: PLC0415
                            _rl_adapter = _realign.resolve_adapter(_ct_diffs, project)   # files-first (2026-09-06)
                            _rl_targets = _realign.realign_targets(
                                contracts=_ct_contracts,
                                verdicts=_ct_result.verdicts,
                                diff_files=_ct_diffs,
                                adapter=_rl_adapter,
                                project_id=project.get("id", ""),
                            ) if _rl_adapter is not None else []
                            if _rl_targets:
                                _rl_apply = os.getenv(
                                    "SQ_CONTRACT_REALIGN", "shadow"
                                ).strip().lower() == "apply"

                                def _rl_read(_rel):
                                    with open(
                                        os.path.join(tmpdir, _rel),
                                        encoding="utf-8",
                                    ) as _fh:
                                        return _fh.read()

                                def _rl_write(_rel, _txt):
                                    with open(
                                        os.path.join(tmpdir, _rel), "w",
                                        encoding="utf-8",
                                    ) as _fh:
                                        _fh.write(_txt)

                                def _rl_git_add(_rel):
                                    safe_run(
                                        ["git", "add", "--", _rel],
                                        cwd=tmpdir, deadline_seconds=60,
                                    )

                                _rl_records = _realign.run_realign(
                                    _rl_targets,
                                    read_file=_rl_read,
                                    write_file=_rl_write,
                                    git_add=_rl_git_add,
                                    llm_call=_realign_llm_call,
                                    apply=_rl_apply,
                                    log=lambda _r: print(
                                        f"[claude_runner] contract-realign "
                                        f"{'APPLY' if _rl_apply else 'shadow'} "
                                        f"{_r}", flush=True,
                                    ),
                                )
                                # If we actually patched, re-verify ONCE on
                                # the new staged diff so the gate + finalize
                                # observe conformance.
                                if _rl_apply and any(
                                    _r.get("applied") for _r in _rl_records
                                ):
                                    _rv_files = safe_run(
                                        ["git", "diff", "--cached", "--name-only"],
                                        cwd=tmpdir, deadline_seconds=60,
                                    )
                                    _rv_changed = [
                                        _p.strip()
                                        for _p in (_rv_files.stdout or "").splitlines()
                                        if _p.strip()
                                    ]
                                    _rv_diffs: dict[str, str] = {}
                                    for _rp in _rv_changed:
                                        try:
                                            _rv_diffs[_rp] = safe_run(
                                                ["git", "diff", "--cached", "--", _rp],
                                                cwd=tmpdir, deadline_seconds=120,
                                            ).stdout or ""
                                        except Exception:
                                            continue
                                    _rv_result = _verify_todo(
                                        contracts=_ct_contracts,
                                        todo_idx=int(_ct_todo_idx) - 1,
                                        todo_id=str(_ct_todo_id),
                                        project=project,
                                        diff_files=_rv_diffs,
                                        tenant_id=((pr_meta or {}).get("tenant_id") or ""),
                                    )
                                    print(
                                        f"[claude_runner] contract-realign "
                                        f"re-verify ok={_rv_result.ok} "
                                        f"checked={_rv_result.contract_ids_checked}",
                                        flush=True,
                                    )
                        except Exception as _rl_err:
                            print(
                                f"[claude_runner] contract-realign skipped "
                                f"(non-fatal): {type(_rl_err).__name__}: "
                                f"{str(_rl_err)[:200]}",
                                flush=True,
                            )
            except Exception as _ct_err:
                # Verifier crashed — log loud but never block a commit
                # on the verifier itself. Shadow telemetry will pick up
                # the gap.
                print(
                    f"[claude_runner] contract gate crashed "
                    f"(non-fatal): {type(_ct_err).__name__}: "
                    f"{str(_ct_err)[:200]}",
                    flush=True,
                )

            # ── S6: content-level secret scan (block secrets INSIDE files) ──
            # The filename deny-list (above) catches .env/*.pem/etc., but a
            # secret hardcoded inside an otherwise-permitted source file would
            # still ship. Scan the staged ADDED lines for high-confidence
            # secrets and refuse to commit/push if any are found.
            # SQ_ALLOW_SECRETS_IN_DIFF=true overrides (escape hatch).
            try:
                _cached_for_scan = safe_run(
                    ["git", "diff", "--cached", "--unified=0"],
                    cwd=tmpdir, deadline_seconds=120,
                ).stdout or ""
                from v2.agents.deep_analysis.safety import find_secrets_in_diff as _find_secrets
                _secret_hits = _find_secrets(_cached_for_scan)
            except Exception as _s6_err:
                print(f"[claude_runner] S6 secret scan skipped: {_s6_err}", flush=True)
                _secret_hits = []
            if _secret_hits and os.getenv("SQ_ALLOW_SECRETS_IN_DIFF", "").lower() not in ("1", "true", "yes"):
                _hit_preview = "; ".join(_secret_hits[:5])
                print(
                    f"[claude_runner] S6 BLOCK — secret-like content in diff: {_hit_preview}",
                    flush=True,
                )
                await _emit("error", {"msg": "Secret-like content detected in the diff — not committing."})
                return _err(
                    "🔒 Blocked: the change appears to add secret-like content to a "
                    f"file ({_hit_preview}). Not committing or pushing. Remove the "
                    "hardcoded secret (use env / a secret manager), or set "
                    "SQ_ALLOW_SECRETS_IN_DIFF=true to override."
                )

            await __import__("v2.product_register", fromlist=["_"]).check_and_repair_staged(tmpdir, safe_run=safe_run, tenant_id=(project or {}).get("tenant_id", "") or "")  # dialect in ADDED product strings → ONE MSA repair pass, re-staged; residue logged + PR-body note; never raises / blocks # noqa: E501
            # Capture the per-file diff for the finalize contract verifier NOW — `--cached` reflects exactly what's
            # about to be committed (both the defer and non-defer paths converge here). After the commit, --cached is empty.
            _diff_per_file = _capture_diff_per_file(tmpdir, safe_run)

            # ── ORM migration check (#618 force, don't block + 2026-11-08 M1–M4) ──────────
            # Generate an additive migration for an entity change in a migrations repo (staged
            # into THIS commit), defer when a later todo of the request is the migration, keep +
            # classify a generator failure, ONE plain message or the end-of-request owner card.
            # Never blocks the todo; never raises. v2/migration_check.py.
            try:
                from v2 import migration_check as _mchk  # noqa: PLC0415
                _mig_step = await _mchk.run_step(tmpdir=tmpdir, changed_files=list(changed_files or []),
                                     diff_per_file=_diff_per_file, commit_title=_commit_title,
                                     emit=_emit, safe_run=safe_run, pr_meta=pr_meta,
                                     project_id=project_id, branch=branch)
            except Exception as _ma_outer:  # noqa: BLE001
                print(f"[claude_runner] migration check skipped: {type(_ma_outer).__name__}", flush=True)

            # ── Commit-integrity invariant (2026-10-15, Acme spec_8ff6878b) ──
            # If there IS a staged diff but the commit does NOT advance HEAD, the
            # commit was REJECTED (e.g. the pre-commit secret hook) or otherwise
            # failed — the executor's work is being SILENTLY dropped. Pre-fix the
            # defer path below just re-read HEAD (the stale PARENT sha) and
            # reported success → empty push → GitHub 422 "No commits between" →
            # the spec mislabeled no_changes and the customer got NOTHING. Fail
            # LOUDLY here so the todo surfaces the real reason (and retries),
            # never shipping a stale branch as if work landed. A genuine no-op
            # (nothing staged) is NOT caught — HEAD-unchanged is correct there.
            _head_pre_commit = safe_run(
                ["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip()
            _had_staged = safe_run(
                ["git", "diff", "--cached", "--quiet"], cwd=tmpdir, deadline_seconds=60,
            ).returncode == 1  # --quiet: exit 1 ⇔ a staged diff exists
            _commit_res = safe_run(
                ["git", "commit", "-m", _commit_msg], cwd=tmpdir, deadline_seconds=300,
            )
            _head_post_commit = safe_run(
                ["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60,
            ).stdout.strip()
            if _had_staged and _head_post_commit and _head_post_commit == _head_pre_commit:
                _commit_err = (
                    _commit_res.stderr or _commit_res.error or _commit_res.stdout or ""
                ).strip()[:600]
                from observability.logging import get_logger as _gl_ci  # noqa: PLC0415
                _gl_ci(__name__).error(
                    "commit_integrity_fail",
                    head=_head_pre_commit[:12],
                    staged=True,
                    detail=_commit_err[:300],
                )
                await _emit("error", {
                    "msg": "Changes were produced but the commit was rejected — "
                           "not shipping an empty branch.",
                })
                return _err(
                    "❌ The changes were made but could NOT be committed (a git "
                    "pre-commit hook or the commit step rejected them), so nothing "
                    "was pushed. Reason: "
                    f"{_commit_err or 'git commit produced no new commit'}"
                )

            # ── Phase 2: L1 cheap per-todo validation ───────────────────
            # When SQ_PER_TODO_VALIDATE_ENABLED, run a stack-appropriate
            # cheap typecheck (tsc --noEmit / dotnet build --no-restore /
            # go vet / py_compile) against the workspace BEFORE merging
            # the todo branch into integration. Catches "wrong import"
            # / "type mismatch" / "syntax error" class breaks in ~30s
            # instead of waiting for the 5-10 min full CodeBuild at
            # finalize. Per BUILD_STRATEGY.md Phase 2.
            #
            # On fail: skip the Phase 1 merge so the integration branch
            # stays green. Mark `_l1_validation_failed` so the executor's
            # result downstream signals failure → existing auto-retry
            # in spec_pipeline_v2 re-runs the todo with this validation
            # output as feedback.
            #
            # On skip (unknown stack, prereqs missing, builder
            # unreachable): proceed to merge as if nothing happened —
            # L1 is bonus signal, never a gate when we can't run it.
            _l1_validation_failed = False
            _l1_validation_error = ""
            try:
                from v2 import per_todo_validate as _ptv
                if _ptv.enabled() and _per_todo_ctx is not None:
                    try:  # the todo's own message shows 🧪 while we verify
                        from v2 import todo_messages as _tmsg
                        await _tmsg.mark_current(_tmsg.VERIFYING)
                    except Exception as _tm_err:  # noqa: BLE001
                        print(f"[claude_runner] todo verifying mark skipped: {_tm_err}", flush=True)
                    # off the event loop: the builder build can take minutes
                    # (a sync call wedged the worker past its deadman)
                    _l1_result = await asyncio.to_thread(_ptv.run_validation, tmpdir)
                    if _l1_result.skipped:
                        print(
                            f"[claude_runner] Phase 2 L1 validation "
                            f"skipped (stack={_l1_result.stack} "
                            f"reason={_l1_result.skip_reason!r})",
                            flush=True,
                        )
                    elif _l1_result.ok:
                        print(
                            f"[claude_runner] Phase 2 L1 validation "
                            f"PASSED (stack={_l1_result.stack} "
                            f"duration={_l1_result.duration_s:.1f}s)",
                            flush=True,
                        )
                    else:
                        _l1_validation_failed = True
                        _l1_validation_error = _l1_result.error_output
                        print(
                            f"[claude_runner] Phase 2 L1 validation "
                            f"FAILED (stack={_l1_result.stack} "
                            f"duration={_l1_result.duration_s:.1f}s) — "
                            f"skipping merge, propagating failure",
                            flush=True,
                        )
                        print(
                            f"[claude_runner] L1 validation error tail:\n"
                            f"{_l1_validation_error[:1500]}",
                            flush=True,
                        )
            except Exception as _ptv_err:
                # Don't let validation infrastructure failures break the
                # executor — log + fall through.
                print(
                    f"[claude_runner] Phase 2 L1 validation infrastructure "
                    f"failed (proceeding without): {_ptv_err}",
                    flush=True,
                )

            # ── Compile-gate Increment 1 (shadow) ── static referenced-asset
            # check: an Angular component whose templateUrl/styleUrl points at a
            # file that was never written won't compile (NG2008) — a class plain
            # `tsc --noEmit` (the L1 validator above) MISSES. This was the
            # 2026-08-04 newpanel #29 break: spec finalized + opened a PR with a
            # component missing its template. Log-only until flag `compile_gate`
            # → enforce. Reads staged .ts from the checkout disk; never blocks.
            try:
                from observability.logging import get_logger as _fgl  # noqa: PLC0415
                _fag_log = _fgl("claude_runner")
                from v2 import finalize_asset_gate as _fag  # noqa: PLC0415
                _fag_files = []
                for _fp in (_diff_per_file or {}):
                    if not _fp.endswith(".ts"):
                        continue
                    try:
                        with open(os.path.join(tmpdir, _fp),
                                  encoding="utf-8", errors="ignore") as _fh:
                            _fag_files.append((_fp, _fh.read()))
                    except OSError as _rfe:
                        _fag_log.debug("compile_gate: unreadable %s: %s", _fp, _rfe)
                        continue
                if _fag_files:
                    _fag.measure(
                        _fag_files,
                        lambda _rp: os.path.exists(os.path.join(tmpdir, _rp)),
                        tenant_id=(project or {}).get("tenant_id", "") or "",
                    )
            except Exception as _fag_err:  # noqa: BLE001
                _fag_log.debug("compile_gate shadow skipped: %s", _fag_err)

            # ── Phase 1: merge per-todo branch into integration ─────────
            # If setup created a per-todo child branch (flag-gated +
            # pr_meta has todo_index), checkout integration + merge the
            # child --no-ff so the integration history has one clean
            # merge commit per todo. Stay on the integration branch so
            # the push/PR logic below operates on the right ref.
            #
            # On merge failure: log + fall back. The commit already
            # landed on the todo branch; we just leave HEAD there and
            # the legacy push path pushes the todo branch instead.
            # Customer still sees the work via the PR (just without the
            # clean per-todo merge structure).
            #
            # When _l1_validation_failed=True (Phase 2 gate): SKIP the
            # merge. The integration branch stays at its prior tip
            # (clean / unaffected by this todo's bad commit). Caller
            # will see the executor failure and auto-retry.
            if _per_todo_ctx is not None and not _l1_validation_failed:
                try:
                    from v2 import per_todo_branch as _ptb
                    _merge_ok = _ptb.merge_todo_into_integration(
                        tmpdir,
                        _per_todo_ctx,
                        run_git=lambda argv, cwd, deadline_seconds: safe_run(
                            argv, cwd=cwd, deadline_seconds=deadline_seconds,
                        ),
                    )
                    if _merge_ok:
                        print(
                            f"[claude_runner] Phase 1 merge: "
                            f"{_per_todo_ctx.todo_branch} --no-ff into "
                            f"{_per_todo_ctx.integration_branch} ok",
                            flush=True,
                        )
                    else:
                        print(
                            f"[claude_runner] Phase 1 merge FAILED — "
                            f"falling back to single-branch flow "
                            f"(commit stays on {_per_todo_ctx.todo_branch})",
                            flush=True,
                        )
                except Exception as _merge_err:
                    print(
                        f"[claude_runner] Phase 1 merge crashed: {_merge_err}",
                        flush=True,
                    )

            # ── L-heavy: defer push + PR to spec finalize ───────────────
            # When `defer_push_and_pr=True` (founder rule 2026-05-10),
            # caller (workspace_pool / spec_pipeline_v2._finalize_per_todo_pipeline_v2)
            # accumulates commits across todos and runs ONE push + ONE
            # draft PR per project at spec end. Skip the entire push +
            # PR-open + spec_library + CI block here.
            if defer_push_and_pr:
                _commit_sha_now = safe_run(
                    ["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60,
                ).stdout.strip()
                print(
                    f"[claude_runner] defer_push_and_pr=True — local commit "
                    f"{_commit_sha_now[:12]} on branch {branch}, NOT pushing. "
                    f"Caller (workspace_pool) will push + open PR at spec finalize.",
                    flush=True,
                )
                await _emit("commit_local", {
                    "sha": _commit_sha_now, "branch": branch,
                    "files": changed_files,
                })
            else:

                # Phase D: D2 + D3 — re-resolve the App token before
                # push. Pre-fix: `_github_token` was resolved once at
                # function entry; a long-running invocation (L-heavy
                # multi-todo spec) could land here after the token had
                # already expired (1h lifetime), and `git push` then
                # got "Invalid username or token" from GitHub on a
                # token that USED to be valid.
                _push_token = await _fresh_token()
                if _push_token and repo_full:
                    fresh_url = _repo_url(repo_full, _push_token)
                    safe_run(["git", "remote", "set-url", "origin", fresh_url],
                             cwd=tmpdir, deadline_seconds=60)

                # Push + PR — retry with backoff, persist on permanent failure.
                # W1: the token is NOT written into .git/config as a credential
                # helper any more; it rides only this push's env (hooks off).

                # Retry classifier: decide if an error is worth retrying.
                # Retryable: transient network/server problems (timeout,
                # 5xx, connection reset, DNS flake). Permanent: authz / rules
                # / rejected-by-server — retrying won't help, persist instead.
                def _is_retryable(err_text: str) -> bool:
                    t = (err_text or "").lower()
                    if not t:
                        return True  # empty = unknown — try again
                    permanent_markers = (
                        "permission denied", "authentication failed", "403", "401",
                        "denied by", "protected branch", "cannot force-push",
                        "signed commits are required", "forbidden",
                    )
                    if any(m in t for m in permanent_markers):
                        return False
                    retryable_markers = (
                        "timed out", "timeout", "502", "503", "504",
                        "connection reset", "connection refused", "could not resolve host",
                        "temporary failure", "tls handshake", "eof", "broken pipe",
                    )
                    if any(m in t for m in retryable_markers):
                        return True
                    # Unknown — be conservative and retry once.
                    return True

                push_r = __import__("v2.base_branch_guard", fromlist=["_"]).refused_result(branch, project, repo_full, _default_branch)  # noqa: E501 — None = may push
                _push_attempts = 0
                _push_backoff = [5, 15, 45]  # seconds between attempts
                for _attempt_idx in range(0 if push_r is not None else len(_push_backoff) + 1):
                    _push_attempts = _attempt_idx + 1
                    push_r = safe_run(["git", "push", "origin", branch], cwd=tmpdir,
                                      env={**_CLEAN_ENV, **git_auth_env(_push_token)}, deadline_seconds=900)
                    if push_r.ok:
                        break
                    _err_text = (push_r.stderr or push_r.error or "")[:500]
                    print(
                        f"[claude_runner] Push attempt {_push_attempts} FAILED: {_err_text[:200]}",
                        flush=True,
                    )
                    if not _is_retryable(_err_text):
                        print("[claude_runner] Push error is permanent — not retrying", flush=True)
                        break
                    if _attempt_idx >= len(_push_backoff):
                        break
                    _wait = _push_backoff[_attempt_idx]
                    print(f"[claude_runner] Retrying push in {_wait}s...", flush=True)
                    await _emit("push_retry", {
                        "attempt": _push_attempts, "wait_seconds": _wait,
                        "error": _err_text[:200], "branch": branch,
                    })
                    await asyncio.sleep(_wait)

                if not push_r.ok:
                    _final_err = (push_r.stderr or push_r.error or "")[:500]
                    print(
                        f"[claude_runner] Push FAILED after {_push_attempts} attempt(s): {_final_err[:300]}",
                        flush=True,
                    )

                    # Persist the branch + full file contents so a later replay
                    # can push it again without needing the tmpdir. Keeps the
                    # diff from vanishing with the disposable working tree.
                    try:
                        import base64 as _pp_b64

                        import db as _pp_db
                        _files_payload = []
                        _TOTAL_CAP = 5 * 1024 * 1024  # 5 MB aggregate cap
                        _total = 0
                        for _f in changed_files:
                            try:
                                _full = os.path.normpath(os.path.join(tmpdir, _f.lstrip("/")))
                                if not _full.startswith(os.path.normpath(tmpdir)):
                                    continue  # path traversal guard
                                if not os.path.isfile(_full):
                                    # Deleted file — mark with None so replay can remove it
                                    _files_payload.append({"path": _f, "content": None})
                                    continue
                                _size = os.path.getsize(_full)
                                if _total + _size > _TOTAL_CAP:
                                    print(
                                        f"[claude_runner] pending_push payload would exceed cap "
                                        f"({_total + _size} > {_TOTAL_CAP}) — truncating",
                                        flush=True,
                                    )
                                    break
                                with open(_full, "rb") as _fh:
                                    _content_bytes = _fh.read()
                                _total += len(_content_bytes)
                                # Store as base64 so binary files round-trip.
                                _files_payload.append({
                                    "path": _f,
                                    "content_b64": _pp_b64.b64encode(_content_bytes).decode("ascii"),
                                })
                            except Exception as _file_err:
                                print(f"[claude_runner] pending_push read {_f} failed: {_file_err}", flush=True)

                        _pp_db.save_workflow_payload(
                            task_id=task_id or request_id or branch,
                            state="push_pending",
                            payload={
                                "repo_full": repo_full,
                                "branch": branch,
                                "default_branch": _default_branch,
                                "commit_title": _commit_title,
                                "task_text": _task_original[:2000] if _task_original else "",
                                "project_id": project_id,
                                "phone": phone,
                                "attempts": _push_attempts,
                                "last_error": _final_err[:500],
                                "files": _files_payload,
                                "files_total_bytes": _total,
                                "changed_files_list": list(changed_files),
                            },
                        )
                        print(
                            f"[claude_runner] Saved push_pending payload for {branch} "
                            f"({len(_files_payload)} files, {_total} bytes)",
                            flush=True,
                        )
                    except Exception as _persist_err:
                        print(
                            f"[claude_runner] Failed to persist pending push: {_persist_err}",
                            flush=True,
                        )

                    await _emit("push_failed", {
                        "error": _final_err[:300],
                        "branch": branch,
                        "attempts": _push_attempts,
                        "persisted": True,
                    })
                if push_r.ok:
                    _ARTIFACT_PREFIXES = ("obj/", "bin/", "node_modules/", "dist/", ".vs/", ".angular/", "__pycache__/")
                    _filtered_files = [
                        f for f in changed_files
                        if not _sq_artifacts.is_denied_path(f)
                        and not any(f.startswith(p) or f"/{p.rstrip('/')}" in f for p in _ARTIFACT_PREFIXES)
                    ]

                    # ── Single-PR lifecycle path (week-2 feature flag) ────
                    # When enabled: open DRAFT PR after every push (idempotent
                    # update if already open), and flip to READY when this is
                    # the last todo (open_pr=True). When disabled: legacy
                    # "PR-at-last-todo" path runs unchanged below.
                    _prl_path_used = False
                    try:
                        from pr_lifecycle import (
                            is_enabled as _prl_enabled,
                        )
                        from pr_lifecycle import (
                            mark_ready_for_review as _prl_ready,
                        )
                        from pr_lifecycle import (
                            open_or_update_draft_pr as _prl_open,
                        )
                        from pr_lifecycle import render_pr_body as _prl_body
                        from v2.orchestration.success_gate import keep_draft_for_pr as _sg_keep_draft
                        _prm = pr_meta or {}
                        if _prl_enabled(_prm.get("tenant_id")):
                            _prl_path_used = True
                            _spec_id_for_pr = _prm.get("spec_id") or task_id or request_id
                            _spec_title = _prm.get("spec_title") or _commit_title or "Squad update"
                            # The orchestrator's pr_meta was assembled BEFORE this
                            # milestone executed, so its `all_todos` row for the
                            # current milestone has files_changed=0, commits=0,
                            # status="in_review". The user just saw "0 of 1 todos"
                            # despite the executor committing a file. Patch this
                            # todo's row with the real numbers we just produced
                            # before rendering the body.
                            _this_idx = _prm.get("todo_index")
                            _files_now = len(_filtered_files or [])
                            _all_todos = []
                            for _t in (_prm.get("all_todos") or []):
                                _row = dict(_t or {})
                                if _row.get("index") == _this_idx:
                                    _row["files_changed"] = _files_now
                                    _row["commits"] = 1 if _files_now else 0
                                    _row["status"] = (
                                        "auto_approved" if open_pr and _files_now
                                        else ("in_review" if _files_now else "failed")
                                    )
                                _all_todos.append(_row)
                            _preview_url = (
                                _prm.get("preview_url")
                                or (_meta.get("preview_result") or {}).get("preview_url")
                                or ""
                            )
                            _draft_status = "🟡 Draft — work in progress" if not open_pr else "🔎 Ready for review — ⚠️ build not verified yet"
                            _title_prefix = "" if open_pr else "[draft] "
                            # ── 2026-06-02 PR body fix ──
                            # Pre-fix `change_summary` was never passed.
                            # render_pr_body skips its "What changed"
                            # section when change_summary is empty, so
                            # single-todo PRs shipped with bodies that
                            # had only the spec header + footer — no
                            # explanation of what the PR did. Customers
                            # rightfully called the PR description
                            # "empty". The submit_metadata LLM already
                            # produces a `description` field (2-3
                            # sentences explaining the change); thread
                            # it through. Falls back to the diff stat
                            # when description is empty, then to "Auto-
                            # generated by SquadCode" so the PR body
                            # is never blank.
                            _change_summary = (
                                _meta.get("description") or ""
                            ).strip()
                            if not _change_summary and _diff_stat:
                                _change_summary = (
                                    f"```\n{_diff_stat[:1500]}\n```"
                                )
                            if not _change_summary:
                                _change_summary = (
                                    "_Detailed change summary not "
                                    "available; see the diff for the "
                                    "exact edits._"
                                )
                            _body = _prl_body(
                                spec_title=_spec_title,
                                spec_id=_spec_id_for_pr or "",
                                change_summary=_change_summary,
                                customer_label=_prm.get("customer_label", ""),
                                triggered_by=_prm.get("triggered_by", ""),
                                preview_url=_preview_url,
                                todos=_all_todos,
                                final=open_pr,
                            )
                            _body = _sa_deploy.prepend_warning(_body, _meta.get("superadmin_deploy_warning", ""))
                            _pr_ref = await _prl_open(
                                repo_full=repo_full,
                                branch=branch,
                                base=_default_branch or "main",
                                title=f"{_title_prefix}{_spec_title}"[:255],
                                body=_body,
                                spec_id=_spec_id_for_pr,
                            )
                            if _pr_ref and open_pr and not _sg_keep_draft(_prm.get("tenant_id") or "", _prm.get("spec_id") or "", project_id) and __import__("v2.orchestration.pr_ready_gate", fromlist=["_"]).may_flip_at_open(_prm.get("spec_id") or "", project_id, tenant_id=_prm.get("tenant_id") or ""):
                                ok = await _prl_ready(repo_full=repo_full, pr_number=_pr_ref.number)
                                if not ok:
                                    print(f"[claude_runner] mark_ready PR #{_pr_ref.number} failed — leaving draft", flush=True)
                            if _pr_ref:
                                await _emit("pr", {
                                    "pr_url": _pr_ref.url, "files": _filtered_files,
                                    "branch": branch, "draft": (_pr_ref.is_draft and not open_pr),
                                })
                                pr_url = _pr_ref.url
                                try:
                                    save_fix(
                                        project_id=project_id,
                                        issue_text=task,
                                        fix_summary=final_text[:1500] if final_text else "",
                                        files_changed=_filtered_files,
                                        pr_url=pr_url,
                                    )
                                except Exception as _me:
                                    print(f"[fix_memory] save error: {_me}")
                                if open_pr:
                                    _ci_status = await _check_ci_status(repo_full, branch, _github_token)
                    except Exception as _prl_err:
                        print(f"[claude_runner] pr_lifecycle path failed (falling back to legacy): {_prl_err}", flush=True)
                        _prl_path_used = False

                    # ── Legacy path: only fires if lifecycle path didn't ──
                    if not _prl_path_used:
                        if not open_pr:
                            # Intermediate todo in a serial chain — branch is pushed,
                            # next todo will branch from it. No PR yet.
                            print(f"[claude_runner] open_pr=False — branch {branch} pushed, no PR (next todo will build on it)", flush=True)
                            await _emit("branch_pushed", {"branch": branch, "files": _filtered_files})
                        else:
                            # Preview was already built + deployed BEFORE push (see
                            # the block above the commit). If it failed, we returned
                            # early and never got here. If we're here, preview is
                            # live and its URL is in _meta["preview_result"].
                            changed_files = _filtered_files
                            pr_url = await _create_pr(repo_full, branch, task, changed_files, _meta, _github_token, _default_branch)
                            if pr_url:
                                await _emit("pr", {"pr_url": pr_url, "files": changed_files, "branch": branch})
                                try:
                                    save_fix(
                                        project_id    = project_id,
                                        issue_text    = task,
                                        fix_summary   = final_text[:1500] if final_text else "",
                                        files_changed = changed_files,
                                        pr_url        = pr_url,
                                    )
                                except Exception as _me:
                                    print(f"[fix_memory] save error: {_me}")

                                # ── Spec library auto-extract ──────────────
                                # Once a PR opens successfully, materialize a
                                # template from the source spec so the next
                                # similar task can offer reuse. Fail-soft —
                                # NEVER block the PR-open success path. See
                                # v2/spec_library.py for the data model.
                                try:
                                    _spec_id = (pr_meta or {}).get("spec_id") or ""
                                    if _spec_id:
                                        from v2.spec_library import extract_from_spec
                                        extract_from_spec(_spec_id, pr_url=pr_url, triggered_by="agent")
                                except Exception as _le:
                                    print(f"[spec_library] extract failed (non-fatal): {_le}")

                                # ── CI Status Check (wait up to 60s for initial status) ──
                                _ci_status = await _check_ci_status(repo_full, branch, _github_token)
                            else:
                                # R7: commit + push succeeded but opening the PR
                                # returned None (every failure path in _create_pr
                                # already logs the reason). Do NOT fall through to
                                # the "done" event as a silent success — surface it
                                # so the customer knows the code is on the branch
                                # but no PR exists yet.
                                print(
                                    f"[claude_runner] PR creation FAILED for "
                                    f"{repo_full}@{branch} after a successful push — "
                                    f"reporting failure (not a silent 'done')",
                                    flush=True,
                                )
                                await _emit("error", {"error": (
                                    f"Pushed branch `{branch}`, but opening the PR "
                                    f"failed. The code is on the branch — re-run to "
                                    f"retry the PR."
                                )})
                                return {
                                    "ok": False,
                                    "response": (
                                        f"⚠️ Pushed `{branch}` but PR creation failed. "
                                        f"Re-run to open the PR."
                                    ),
                                    "pr_url": None,
                                    "branch": branch,
                                    "files_changed": changed_files or [],
                                }

        # ── log token usage ──────────────────────────────────────────
        try:
            from stats.tracker import track_tokens
            track_tokens(
                project_id   = project_id,
                phone        = phone,
                request_id   = request_id or branch or "",
                model        = _model_name,
                input_tokens = total_input_tok,
                output_tokens= total_output_tok,
                rounds       = rounds,
            )
            print(f"[tokens] {project_id} — in:{total_input_tok} out:{total_output_tok} rounds:{rounds}")
        except Exception as e:
            print(f"[tokens] tracking error: {e}")

        await _emit("done", {
            "response":      (final_text or "")[:300],
            "pr_url":        pr_url,
            "files_changed": changed_files,
            "rounds":        rounds,
            "tokens":        total_input_tok + total_output_tok,
        })

        # ── Record billable fix (only when a PR was opened with real changes) ──
        # No PR = no charge. 0 files changed = no charge (empty/garbage PR).
        # Analysis-only tasks, failures, and no-op runs are always free. The
        # charge / trial / record logic lives in billing.settlement (kept OUT of
        # this god-file). Best-effort — never breaks a completed ship.
        if pr_url and changed_files and _tenant_id_for_billing:
            from entitlements import settle_shipped_pr
            # Thread the real spec_id so pricing-v2 credit-weighting counts the
            # right build's projects (costs rows are keyed by spec_id). Falls back
            # to task_id inside settlement if absent.
            _billing_ctx["spec_id"] = (pr_meta or {}).get("spec_id") or (task_id or request_id)
            settle_shipped_pr(
                tenant_id=_tenant_id_for_billing,
                billing_ctx=_billing_ctx,
                pr_url=pr_url,
                task_id=task_id or request_id,
                project_id=project_id,
                phone=phone,
                repo=repo_full,
                branch=branch or "",
                files_changed=len(changed_files),
                tokens_input=total_input_tok,
                tokens_output=total_output_tok,
            )

        # ── Emit success metrics ──────────────────────────────────────
        try:
            from observability.metrics import (
                active_sessions as _as,
            )
            from observability.metrics import (
                fixes_total,
                task_duration_seconds,
                tasks_total,
                tokens_total,
            )
            _plan = _billing_ctx.get("plan", "unknown")
            _duration = _time_mod.perf_counter() - _task_start_ts
            _as.dec()
            tasks_total.labels(status="success", plan=_plan).inc()
            task_duration_seconds.labels(plan=_plan).observe(_duration)
            tokens_total.labels(direction="input").inc(total_input_tok)
            tokens_total.labels(direction="output").inc(total_output_tok)
            if pr_url and changed_files:
                fixes_total.labels(
                    plan=_plan,
                    charged_from=_billing_ctx.get("charged_from", "included"),
                ).inc()
        except Exception:
            pass

        # Get commit SHA for CI monitoring
        _commit_sha = ""
        if changed_files and pr_url:
            try:
                _sha_r = safe_run(["git", "rev-parse", "HEAD"], cwd=tmpdir, deadline_seconds=60)
                _commit_sha = _sha_r.stdout.strip()
            except Exception:
                pass

        _preview_url_out = ""
        if _meta.get("preview_result"):
            _preview_url_out = (_meta["preview_result"].get("preview_url") or "")

        # A3: collapse THIS todo's raw messages into a summary system
        # message before the next todo loads. Required fields per founder
        # rule: description + user feedback + result. Cost is metered to
        # spec_id under stage='conversation_summary' so admin can see how
        # much summarization costs.
        if _persist_conv and persistent_workspace_path:
            try:
                _user_fb = (pr_meta or {}).get("revise_feedback") or ""
                await _collapse_conversation_for_completed_todo(
                    workspace_path=persistent_workspace_path,
                    prior_message_count=_prior_msg_count,
                    all_messages=messages,
                    todo_description=task,
                    user_feedback=_user_fb,
                    files_changed=changed_files,
                    branch=branch if changed_files else "",
                    commit_sha=_commit_sha or "",
                    error="",
                    ok=True,
                    spec_id=(pr_meta or {}).get("spec_id") or None,
                    project_id=project_id,
                    tenant_id=(pr_meta or {}).get("tenant_id") or None,
                    todo_id=(pr_meta or {}).get("todo_id") or None,
                )
            except Exception as _sum_err:
                print(f"[claude_runner] A3 collapse failed (non-fatal): {_sum_err}", flush=True)

        # ── Phase 2: surface L1 validation failure ──────────────────
        # When the cheap typecheck failed earlier in this run, the
        # executor's RAW output may have looked fine (LLM wrote code,
        # committed) but the code doesn't actually compile. Mark this
        # run as ok=False so spec_pipeline_v2's auto-retry kicks in
        # with the validation error as feedback for the next attempt.
        # Without this override, the executor would silently succeed
        # despite broken code, and the failure would only surface at
        # the much-more-expensive finalize CodeBuild.
        _ok_value = True
        _response_value = final_text or "(No text response — check logs)"
        try:
            if _l1_validation_failed:
                _ok_value = False
                _response_value = (
                    "L1 validation (cheap typecheck) failed — code committed "
                    "but does not compile. The integration branch was NOT "
                    "updated; this attempt's commits live on the todo "
                    "branch for debug. Auto-retry will attempt to fix the "
                    "errors below:\n\n" + (_l1_validation_error or "")
                )
        except NameError:
            # _l1_validation_failed wasn't defined on this code path
            # (no commit happened, or executor early-returned). Use
            # the default ok=True/response=final_text.
            pass

        # ── Structured executor outcome (2026-05-25, flag-gated) ──
        # When executor-submit-tool is on AND the model called
        # submit_execution_done, this carries the model's self-reported
        # status (complete/partial/blocked) + files_modified + customer
        # summary + acknowledged gaps. Empty dict when the legacy path
        # ran (model didn't call the tool, or flag is off) — downstream
        # readers must handle the empty case.
        _execution_outcome: dict = {}
        if _exec_done_capture:
            try:
                from v2.tool_schemas import reconstruct_execution_outcome  # noqa: PLC0415
                _execution_outcome = reconstruct_execution_outcome(_exec_done_capture)
            except Exception as _eo_err:
                print(
                    f"[claude_runner] reconstruct_execution_outcome failed "
                    f"(non-fatal): {_eo_err}",
                    flush=True,
                )

        return {
            "ok":            _ok_value,
            "response":      _response_value,
            "pr_url":        pr_url,
            "branch":        branch if changed_files else None,
            "repo_full":     repo_full,
            "commit_sha":    _commit_sha,
            "files_changed": changed_files,
            "diff_stat":     _diff_stat if changed_files else "",
            "diff":          _diff_full if changed_files else "",
            "diff_per_file": _diff_per_file if changed_files else {},
            "grafts":        _graft_records,
            "migration_integrity": (locals().get("_mig_step") or {}).get("integrity") or [],   # migration-integrity-gate
            "ci_status":     _ci_status if changed_files and pr_url else None,
            "preview_url":   _preview_url_out,
            "execution_outcome": _execution_outcome,
            "tokens": {
                "input":  total_input_tok,
                "output": total_output_tok,
                "total":  total_input_tok + total_output_tok,
                "rounds": rounds,
            },
        }

    except Exception as e:
        print(f"[claude_runner] error: {e}")
        import traceback
        traceback.print_exc()
        await _emit("error", {"msg": str(e)[:200]})
        return _err(f"❌ Error: {str(e)[:300]}")

    finally:
        # L-heavy: when running on a persistent workspace, the caller
        # (workspace_pool / spec_pipeline_v2._finalize_per_todo_pipeline_v2)
        # owns the lifecycle and cleans up after the spec's PR opens.
        # Don't rmtree here or the next todo's executor finds an empty dir.
        if not _persistent_ws_used:
            shutil.rmtree(tmpdir, ignore_errors=True)
        # Decrement in-flight counter regardless of outcome
        try:
            import main as _main_mod
            _main_mod._in_flight_tasks = max(0, _main_mod._in_flight_tasks - 1)
        except Exception:
            pass
        # Restore prior cost.context stage (set above to "execution")
        try:
            _cost_ctx_exec.reset(_exec_stage_token)
        except Exception:
            pass


async def _create_pr(repo_full: str, branch: str, task: str, files: list, meta: dict = None, github_token: str = "", base_branch: str = "main") -> str | None:
    meta = meta or {}
    files_list = "\n".join(f"- `{f}`" for f in files[:15])

    # Human, expressive title (keeps the "Squad" mark, names the project)
    # plus PII-safe provenance, shared with the pr_lifecycle renderer.
    try:
        from pr_lifecycle.pr import (
            _looks_like_phone as _is_phone,
        )
        from pr_lifecycle.pr import (
            _scrub_pii as _scrub,
        )
        from pr_lifecycle.pr import (
            human_pr_title as _human_pr_title,
        )
    except Exception:
        _human_pr_title = None
        def _scrub(s):
            return s or ""
        def _is_phone(s):
            return False

    _raw_title = meta.get("title", "") or ", ".join(f[:20] for f in files[:3])
    _pr_title = (
        _human_pr_title(_raw_title, meta.get("project_name", ""))
        if _human_pr_title else f"Squad — {_raw_title[:70]}"
    )

    _description = meta.get("description", "")

    # Provenance: who asked (NAME only, never phone) + their original words.
    _req_name = (meta.get("requested_by_name") or "").strip()
    _orig_task = _scrub(meta.get("original_task") or task or "").strip()

    # Build PR body
    from v2.orchestration.success_gate import draft_unverified, keep_draft  # B3 (2026-11-02)
    _draft = keep_draft(meta.get("tenant_id") or "") or __import__("v2.orchestration.pr_ready_gate", fromlist=["_"]).enabled(meta.get("tenant_id") or "")   # draft until build/gate pass
    _body_parts = [*filter(None, [meta.get("superadmin_deploy_warning")]), "🤖 **Auto-generated by Squad**", *([f"> **{draft_unverified()}**"] if _draft else [])]
    if _req_name and not _is_phone(_req_name):
        _body_parts.append(f"\n**Requested by:** {_scrub(_req_name)}")
    if _orig_task:
        _quoted = "\n".join(
            f"> {ln}" if ln.strip() else ">" for ln in _orig_task.splitlines()
        )
        _body_parts.append(f"\n## Original request\n{_quoted}")
    if _description:
        _body_parts.append(f"\n## Summary\n{_description}")
    _body_parts.append(f"\n## Files Changed\n{files_list}")

    # ── Highlight sensitive changes for reviewer ──
    _warnings = []

    _ignore_files = [f for f in files if any(f.endswith(p) for p in
        [".gitignore", ".dockerignore", ".eslintignore", ".prettierignore", ".npmignore"])]
    if _ignore_files:
        _warnings.append(f"**Ignore files modified:** {', '.join(f'`{f}`' for f in _ignore_files)}")

    _deploy_patterns = ["Dockerfile", "docker-compose", "nginx", ".github/workflows", "Jenkinsfile",
                        "Procfile", ".ebextensions", ".platform", "k8s/", "helm/", "terraform",
                        "cloudformation", "deploy", "ci/", ".gitlab-ci"]
    _deploy_files = [f for f in files if any(p.lower() in f.lower() for p in _deploy_patterns)]
    if _deploy_files:
        _warnings.append(f"**Deployment/infrastructure changes:** {', '.join(f'`{f}`' for f in _deploy_files)}")

    _dep_patterns = ["package.json", "package-lock.json", "yarn.lock", "pnpm-lock",
                     "requirements.txt", "Pipfile", "poetry.lock", "setup.py", "pyproject.toml",
                     ".csproj", "packages.config", "Directory.Build.props",
                     "pom.xml", "build.gradle", "go.mod", "go.sum",
                     "Gemfile", "Gemfile.lock", "composer.json", "composer.lock"]
    _dep_files = [f for f in files if any(f.endswith(p) or p in f for p in _dep_patterns)]
    if _dep_files:
        _warnings.append(f"**Dependency changes:** {', '.join(f'`{f}`' for f in _dep_files)}")

    # Plan-completion advisory: files the planner said it would edit
    # but that show zero diff in this commit. Demoted from a hard
    # gate to a PR-body warning 2026-04-22. Could mean (a) the work
    # was unnecessary and the planner over-scoped, (b) the model
    # silently skipped the file, or (c) the path extraction in
    # spec_pipeline._PLAN_FILE_RE garbled the name. Human reviewer
    # decides which.
    _missing_planned = meta.get("planner_missing_files") or []
    if _missing_planned:
        _expected = int(meta.get("planner_expected_count", 0) or 0)
        _display = ", ".join(f"`{p}`" for p in _missing_planned[:8])
        if len(_missing_planned) > 8:
            _display += f", … (+{len(_missing_planned) - 8} more)"
        _warnings.append(
            f"**Planner promised to edit these files but the diff "
            f"shows them unchanged** ({len(_missing_planned)} of "
            f"{_expected}): {_display}. Either the scope was wider "
            f"than needed, the model skipped them, or the path "
            f"extraction garbled the name — please verify the intent "
            f"before merging."
        )

    if _warnings:
        _body_parts.append("\n## ⚠️ Reviewer Attention Required\n" + "\n".join(f"- {w}" for w in _warnings))

    # ── Preview (Coolify image deploy) ──
    # Preview was built + deployed from the working tree BEFORE the
    # PR was opened. If it's present here, the deploy succeeded —
    # otherwise claude_runner would have returned early with a
    # preview_build_failed error. Surface the URL so the customer
    # can click through and verify visually.
    _preview = meta.get("preview_result") or {}
    if _preview and _preview.get("preview_url"):
        _p_url = _preview["preview_url"]
        _body_parts.append(
            f"\n## 🌐 Preview\n\n"
            f"**Click to review before merging:** {_p_url}\n\n"
            f"The change was built as a Docker image and deployed to a "
            f"disposable Coolify environment. This preview reflects the "
            f"EXACT code in this PR. If it looks right, merge. If not, "
            f"close this PR and send a follow-up task."
        )

    # Add analysis in collapsible section
    _analysis = ""
    if "## Approved Analysis" in task:
        _analysis = task.split("## Approved Analysis")[1].split("## User Request")[0].strip()[:3000]
    if _analysis:
        _body_parts.append(f"\n<details><summary>Full Analysis</summary>\n\n{_analysis}\n</details>")

    # 2026-05-18 Apple Pay incident fix: caller might pass "" or "main"
    # without knowing the repo's actual default branch. Resolve it via
    # GitHub API (cached) so we don't 422 on repos whose default is
    # master/develop/custom.
    _resolved_base = base_branch
    if not _resolved_base or _resolved_base == "main":
        try:
            from pr_lifecycle.pr import resolve_default_branch
            _resolved_base = await resolve_default_branch(repo_full, github_token)
        except Exception as _rb_err:
            print(f"[claude_runner] default-branch resolve failed: {_rb_err}", flush=True)
            _resolved_base = base_branch or "main"

    # 2026-05-18: dedupe before opening. Pre-fix this function had no
    # check — a transient 502 from GitHub during the POST would retry
    # at the call site and end up opening a second PR for the same
    # branch (or, on 422 "A pull request already exists", silently
    # return None which the caller treated as "no PR was opened" and
    # tried to push again). Billing fires per PR, so duplicates are
    # real money. Match the pr_lifecycle.open_or_update_draft_pr
    # behavior: if an open PR for `head=branch` already exists,
    # return its URL instead of opening a second one.
    if __import__("githost").is_local(): return await __import__("githost").open_pr_url(repo_full, branch, _resolved_base, _pii.scrub(_pr_title), _pii.scrub_markdown("\n".join(_body_parts)), bool(_draft))  # SQ_GIT_HOST=local
    try:
        from pr_lifecycle.pr import (  # noqa: PLC0415
            PRLookupNetworkError,
            _find_open_pr,
        )
        _existing = await _find_open_pr(repo_full, branch, github_token)
        if _existing and _existing.url:
            print(
                f"[claude_runner] PR for {repo_full}@{branch} already "
                f"open at {_existing.url} — returning existing (dedupe)",
                flush=True,
            )
            return _existing.url
    except PRLookupNetworkError as _net_err:
        # ── 2026-05-18 (Phase E: E13) ──
        # Transport failure on the dedupe lookup. Pre-fix this was
        # caught by the broad `except Exception` below and treated as
        # "no PR exists" → POST below opened a SECOND PR on a network
        # blip. Now we bail entirely; caller can retry later.
        print(
            f"[claude_runner] _find_open_pr network error — refusing to "
            f"POST (would risk duplicate PR): {_net_err}",
            flush=True,
        )
        return None
    except Exception as _fe:
        # Other lookup failures (5xx, malformed JSON) — still safer to
        # proceed than to permanently fail PR-create. Log loud.
        print(f"[claude_runner] _find_open_pr lookup failed (continuing): {_fe}", flush=True)

    # Phase D: D12 — retry on 422 "head ref not found" (GitHub's read replica can lag behind the push by seconds).
    # Immediate PR-create after a successful push then sees 422
    # "Head sha can't be blank" / "head ref not found" → caller
    # interprets as failure even though the push succeeded.
    # Retry up to 3 times with 5s backoff. Other 422 codes (base
    # invalid, already exists, etc.) bail immediately.
    _pr_post_attempts = 3
    _pr_attempt = 0
    while True:
        _pr_attempt += 1
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.post(
                    f"https://api.github.com/repos/{repo_full}/pulls",
                    headers={"Authorization": f"token {github_token}", "Accept": "application/vnd.github.v3+json"},
                    json={
                        "title": _pii.scrub(_pr_title),
                        "body":  _pii.scrub_markdown("\n".join(_body_parts)),
                        "head":  branch,
                        "base":  _resolved_base,
                        **({"draft": True} if _draft else {}),
                    },
                )
            if r.status_code == 422 and _draft and "draft" in (r.text or "").lower():
                _draft = False   # the repo's plan has no draft PRs → a normal PR (header says it)
                continue
            if r.status_code == 201:
                return r.json()["html_url"]
            _body_lower = (r.text or "").lower()
            # 422 with "already exists" body = race won by another caller
            # between our _find_open_pr above and this POST. Re-lookup
            # rather than reporting failure.
            if r.status_code == 422 and "already exists" in _body_lower:
                try:
                    from pr_lifecycle.pr import _find_open_pr  # noqa: PLC0415
                    _existing = await _find_open_pr(repo_full, branch, github_token)
                    if _existing and _existing.url:
                        print(
                            f"[claude_runner] PR 422 'already exists' — re-found "
                            f"at {_existing.url} (race resolved as dedupe)",
                            flush=True,
                        )
                        return _existing.url
                except Exception:
                    pass
                print(f"[claude_runner] PR failed: {r.status_code} {r.text[:200]}")
                return None
            # 422 with "head ref" body = read-replica lag (Phase D: D12).
            # Retry with backoff.
            if r.status_code == 422 and "head ref" in _body_lower and _pr_attempt < _pr_post_attempts:
                print(
                    f"[claude_runner] PR-create 422 'head ref' (attempt "
                    f"{_pr_attempt}/{_pr_post_attempts}) — retrying in 5s "
                    f"(read replica lag)",
                    flush=True,
                )
                await asyncio.sleep(5)
                continue
            # 422 with "base" / "invalid" wording = stale default-branch
            # cache. Invalidate + bail; caller can re-fire from cleanup.
            if r.status_code == 422 and ("base" in _body_lower or "invalid" in _body_lower):
                try:
                    from pr_lifecycle.pr import invalidate_default_branch  # noqa: PLC0415
                    invalidate_default_branch(repo_full)
                    print(
                        f"[claude_runner] PR-create 422 base/invalid — "
                        f"invalidated default-branch cache for {repo_full}",
                        flush=True,
                    )
                except Exception:
                    pass
            print(f"[claude_runner] PR failed: {r.status_code} {r.text[:200]}")
            return None
        except Exception as e:
            print(f"[claude_runner] PR error: {e}")
            return None


async def _check_ci_status(repo_full: str, branch: str, github_token: str) -> dict | None:
    """
    Check CI/check status for a branch. Waits up to 60s for initial status.
    Returns: {state: "success"|"failure"|"pending"|"unknown", details: str} or None
    """
    if not github_token:
        return None

    try:
        import asyncio as _aio
        for _attempt in range(6):  # 6 * 10s = 60s max wait
            await _aio.sleep(10)
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(
                    f"https://api.github.com/repos/{repo_full}/commits/{branch}/status",
                    headers={"Authorization": f"token {github_token}", "Accept": "application/vnd.github.v3+json"},
                )
                if r.status_code != 200:
                    return {"state": "unknown", "details": f"API error: {r.status_code}"}

                data = r.json()
                state = data.get("state", "unknown")  # success, failure, pending

                if state == "pending" and _attempt < 5:
                    continue  # Wait more
                if state == "pending":
                    return {"state": "pending", "details": "CI still running after 60s"}

                # Get details from statuses
                statuses = data.get("statuses", [])
                _details = []
                for s in statuses[:5]:
                    _details.append(f"{s.get('context','')}: {s.get('state','')}")

                return {"state": state, "details": "\n".join(_details) if _details else state}

    except Exception as e:
        print(f"[claude_runner] CI check error: {e}", flush=True)
        return None


def _err(msg: str) -> dict:
    try:
        from observability.metrics import active_sessions as _as
        from observability.metrics import tasks_total
        _as.dec()
        tasks_total.labels(status="failure", plan="unknown").inc()
    except Exception:
        pass
    return {"ok": False, "response": msg, "pr_url": None, "branch": None, "files_changed": []}
