"""Claude Code headless runner for the single-agent executor.

Security (2026-12-13 hardening; W1 parity with workspace/child_env + builder /run):
  * the CLI never runs in the agent/worker containers (their uid can read
    /run/sq-secrets). It runs in the BUILDER as an untrusted /run child
    (POST /agent-session): demoted uid, no supplementary groups, allowlisted
    env, no platform secrets mounted;
  * Bedrock: the agent assumes the dedicated role sq-single-agent-bedrock
    (acct 000000000000; InvokeModel/stream on global Sonnet 5.5 + Haiku 5.5
    only; 1h; trusted only for the squadcode EB instance role, ExternalId) with
    the EB role credentials - never the container's Bedrock key. Those creds go
    to the builder SERVER, which keeps them in memory and SigV4-signs the
    CLI's calls on a loopback, model-allowlisted, call-capped grant. The CLI
    process and its Bash tool get no AWS credential at all (bubblewrap - needed
    by the CLI's own env scrub - cannot run under Docker's default seccomp);
  * WebFetch / WebSearch / sub-agents are disabled; the workspace has no push
    credential (tokens are scrubbed from .git/config by workspace_pool).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.single_agent")

MODEL = "global.anthropic.claude-sonnet-5-5"   # same Bedrock model as Squad's executor
SMALL_MODEL = "global.anthropic.claude-haiku-5-5"   # the CLI's background model (titles, summaries)
BUDGET_USD = {"S": 2.0, "M": 4.0, "L": 8.0}      # per-request caps (spike report)
TIMEOUT_S = {"S": 1200, "M": 1800, "L": 2700}
DISALLOWED = ["WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit"]
READ_ONLY_EXTRA = ["Edit", "Write", "MultiEdit"]
ALLOWED = ["Read", "Glob", "Grep", "LS", "Bash", "TodoWrite", "Edit", "Write", "MultiEdit"]
# squad-core: optional. Only used when the single-agent executor
# runs Claude Code on Bedrock with an assumed role. Requires the builder image built with
# INSTALL_CLAUDE_CODE=1 (opt-in; never shipped prebuilt).
ROLE_ARN = None
EXTERNAL_ID = "squadcode-single-agent"
SESSION_S = 3600
REFRESH_AFTER_S = 900   # re-mint before a later turn (repair round) so a turn never outlives its creds
_CRED_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION")


class Unavailable(RuntimeError):
    """The CLI or its credentials are not available — caller falls back."""


@dataclass
class RunResult:
    ok: bool
    session_id: str = ""
    cost_usd: float = 0.0
    turns: int = 0
    text: str = ""
    error: str = ""
    secs: float = 0.0
    usage: dict = field(default_factory=dict)


def _builder_url() -> str:
    return os.getenv("BUILDER_URL", "").strip().rstrip("/")


def binary() -> str:
    """'claude' when sessions can run (they run in the builder); '' otherwise."""
    return "claude" if _builder_url() else ""


def size_of(n_todos: int, n_repos: int, recorded: str = "") -> str:
    """S / M / L — the recorded spec size when present, else from the shape."""
    r = (recorded or "").strip().upper()[:1]
    if r in BUDGET_USD:
        return r
    if n_todos <= 2 and n_repos <= 1:
        return "S"
    return "M" if n_todos <= 5 else "L"


def bedrock_env(region: str = "") -> dict:
    """Short-lived, Bedrock-only credentials (role sq-single-agent-bedrock, assumed
    with the squadcode EB instance-role credentials). Never the container's own
    Bedrock key: no EB role session -> Unavailable (the staged path runs)."""
    region = region or os.getenv("AWS_BEDROCK_REGION") or os.getenv("AWS_REGION") or "us-east-1"
    try:
        from integrations import aws_eb_account  # noqa: PLC0415
        sess = aws_eb_account.session()
        if sess is None:
            raise Unavailable("bedrock credentials: no squadcode EB role session (role file / IMDS)")
        tok = sess.client("sts", region_name=region).assume_role(
            RoleArn=ROLE_ARN, RoleSessionName="sq-single-agent", ExternalId=EXTERNAL_ID,
            DurationSeconds=SESSION_S,
        )["Credentials"]
    except Unavailable:
        raise
    except Exception as e:  # noqa: BLE001 - no role / denied -> no single agent
        raise Unavailable(f"bedrock credentials: {type(e).__name__}: {str(e)[:160]}") from e
    return {
        "AWS_ACCESS_KEY_ID": tok["AccessKeyId"],
        "AWS_SECRET_ACCESS_KEY": tok["SecretAccessKey"],
        "AWS_SESSION_TOKEN": tok["SessionToken"],
        "AWS_REGION": region,
        "_minted_at": str(time.time()),
    }


def _fresh(creds: dict) -> dict:
    """Re-mint creds that are older than REFRESH_AFTER_S (mutates + returns)."""
    minted = creds.get("_minted_at")
    if minted and time.time() - float(minted) > REFRESH_AFTER_S:
        creds.update(bedrock_env(creds.get("AWS_REGION", "")))
    return creds


def cli_env(config_dir: str) -> dict:
    """Non-secret env for the CLI. No AWS credential and no Bedrock endpoint:
    the builder adds its loopback signing proxy (and drops any AWS_* sent here)."""
    return {
        "CLAUDE_CONFIG_DIR": config_dir,
        "DISABLE_TELEMETRY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": MODEL,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": SMALL_MODEL,
        "ANTHROPIC_SMALL_FAST_MODEL": SMALL_MODEL,
    }


def build_argv(exe: str, prompt: str, *, system: str, budget: float,
               resume: str = "", read_only: bool = False, model: str = MODEL) -> list:
    argv = [exe, "-p", prompt, "--model", model, "--output-format", "stream-json",
            "--verbose", "--max-budget-usd", f"{budget:.2f}",
            "--dangerously-skip-permissions", "--append-system-prompt", system,
            "--allowedTools", *[t for t in ALLOWED if not (read_only and t in READ_ONLY_EXTRA)],
            "--disallowedTools", *(DISALLOWED + (READ_ONLY_EXTRA if read_only else []))]
    if resume:
        argv += ["--resume", resume]
    return argv


def _json_or_none(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError) as e:   # non-JSON noise lines on stdout
        _log.debug("single_agent.stream_line_skipped", error=type(e).__name__)
        return None


def parse_stream(lines) -> RunResult:
    """Fold Claude Code stream-json lines into a RunResult (pure)."""
    res = RunResult(ok=False)
    for raw in lines:
        ev = _json_or_none(raw)
        if not isinstance(ev, dict):
            continue
        if ev.get("session_id") and not res.session_id:
            res.session_id = str(ev["session_id"])
        if ev.get("type") == "result":
            res.session_id = str(ev.get("session_id") or res.session_id)
            res.cost_usd = float(ev.get("total_cost_usd") or 0.0)
            res.turns = int(ev.get("num_turns") or 0)
            res.text = str(ev.get("result") or "")
            res.usage = ev.get("usage") or {}
            res.ok = not ev.get("is_error") and ev.get("subtype") in ("success", None)
            if not res.ok:
                res.error = str(ev.get("subtype") or "error")
    if not res.ok and not res.error:
        res.error = "no result event"
    return res


async def run(cwd: str, prompt: str, *, system: str, size: str = "M", creds: dict,
              config_dir: str, resume: str = "", read_only: bool = False,
              budget: Optional[float] = None, timeout: Optional[int] = None) -> RunResult:
    """One CLI turn (a fresh session, or `--resume` of an earlier one), run in the builder."""
    url = _builder_url()
    if not url:
        raise Unavailable("BUILDER_URL not set - the CLI only runs in the builder")
    import httpx  # noqa: PLC0415

    from integrations.builder_client import auth_headers  # noqa: PLC0415
    os.makedirs(config_dir, exist_ok=True)
    budget = budget if budget is not None else BUDGET_USD.get(size, 4.0)
    timeout = timeout or TIMEOUT_S.get(size, 1800)
    creds = _fresh(creds)
    body = {
        "argv": build_argv("claude", prompt, system=system, budget=budget, resume=resume, read_only=read_only),
        "cwd": cwd, "timeout": int(timeout), "env": cli_env(config_dir),
        "bedrock": {k: str(creds.get(k) or "") for k in _CRED_KEYS},
        "models": [MODEL, SMALL_MODEL],
    }
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout + 120) as client:
            r = await client.post(f"{url}/agent-session", json=body, headers=auth_headers())
    except httpx.TimeoutException:
        _log.warning("single_agent.cli_timeout", secs=timeout, resume=bool(resume))
        return RunResult(ok=False, error="timeout", secs=time.monotonic() - t0)
    except httpx.HTTPError as e:
        raise Unavailable(f"builder: {type(e).__name__}: {str(e)[:160]}") from e
    if r.status_code in (401, 404, 503):
        raise Unavailable(f"builder /agent-session {r.status_code}: {r.text[:160]}")
    if r.status_code != 200:
        return RunResult(ok=False, error=f"builder {r.status_code}: {r.text[:200]}", secs=time.monotonic() - t0)
    d = r.json()
    if d.get("timed_out"):
        _log.warning("single_agent.cli_timeout", secs=timeout, resume=bool(resume))
        return RunResult(ok=False, error="timeout", secs=time.monotonic() - t0)
    res = parse_stream(str(d.get("stdout") or "").splitlines())
    res.secs = time.monotonic() - t0
    rc = int(d.get("returncode") or 0)
    if rc and not res.ok:
        res.error = f"{res.error}; rc={rc}; {str(d.get('stderr') or '')[-300:]}"
    _log.info("single_agent.cli_done", ok=res.ok, cost_usd=round(res.cost_usd, 4),
              turns=res.turns, secs=round(res.secs, 1), resume=bool(resume), error=res.error[:200],
              bedrock_calls=d.get("bedrock_calls"), bedrock_denied=d.get("bedrock_denied"))
    return res
