"""Executor build budget — stop one hung build from costing every todo 20 min.

Incident 2026-11-01 (spec_cb367f5ca8044a19): each todo's executor ran its own
`dotnet build` through the bash tool. On that solution the Roslyn
compiler (VBCSCompiler, then the in-proc csc fallback) aborts with SIGABRT in
the 3 GiB builder sandbox, the host spends 4-5 min of CPU writing each
~2.5 GB core dump, and the call only ends at the model-chosen 1200 s timeout.
Three todos -> three identical 20-min silent gaps, result always "timed out",
i.e. zero verification value. The owner had already switched the build check
(preflight) off.

Two bounded rules, applied only to build/test-class shell commands:

1. Memo: once a build-class command TIMED OUT in a workspace (git root of the
   cwd), further build-class commands in that workspace are answered
   instantly for SQ_EXEC_BUILD_MEMO_TTL_S (default 6 h) instead of re-running
   the same hang. Persisted in <git_dir>/_squadcode_build_timeouts.json (never
   committed) so it survives worker restarts and is shared by the next todo
   of the spec, which reuses the same persistent workspace.
2. Cap: when the owner disabled the build check (preflight_enabled=false), a
   build-class command's timeout is capped at
   SQ_EXEC_BUILD_CAP_NO_PREFLIGHT_S (default 600 s).

.

2026-11-02 (project slowness forensics, every V1 step lost 10 min to a 600 s
timeout): the slow_call line logged only the first 160 chars, i.e. the
`cat > X.cs <<'EOF'` heredoc head, never the dotnet command after it. Prod
evidence (builder /proc, zombie CPU times): no pipe hold - the build tree kept
both vCPUs busy for the whole 600 s (one late dotnet process started 4.5-7 min
in, ~1.9 cores, still running at SIGTERM). Cause of the heavy CPU unproven, so:

3. Detail: a call >= SQ_EXEC_SLOW_DETAIL_S (default 120 s, 0 = off) or timed
   out also logs the FULL command (secrets masked, heredoc bodies elided, the
   text after each terminator kept, <= 4000 chars) and the builder's snapshot
   of the command's process tree (pid, elapsed, CPU, masked cmdline) taken at
   the slow mark and right before the kill.
4. Tighter cap: a NON-test build command (dotnet build / tsc / ng build ...,
   not dotnet test / npm test / pytest ...) with the build check off is capped
   at SQ_EXEC_BUILD_CAP_NOCHECK_S (default 300 s, 0 = off -> back to the
   600 s cap above).

2026-11-04 (owner, migration step 2/12 exhausted 3/3 with 0 files each:
`dotnet ef migrations add` ran 757 s, then `dotnet build` timed out at 300 s,
then three turns of `sleep 200..270; tail /tmp/ef.log` waiting on a
background ef run). exec-scaffold-guard (default on; split 2026-11-09 off
migration-authoring, which is now default OFF and only gates the hand-write
planner/executor rules in v2/agents/planning/migration_authoring.py):

5. Scaffolding tools (dotnet ef, rails g migration, alembic revision, prisma
   migrate, makemigrations, ...) get a DEDICATED budget
   SQ_EXEC_SCAFFOLD_TIMEOUT_S (default 1200 s) - not the model's guess, not
   the 300 s no-check build cap - and a scaffold run that timed out in this
   workspace is not re-run (its own memo; the build memo is untouched).
6. A build/test/scaffold run started as a BACKGROUND job (`&`, nohup,
   setsid, disown) is refused: run it once in the foreground.
7. `sleep N` with N >= SQ_EXEC_SLEEP_MAX_S (default 20 s) is refused when
   the call would really wait (N < its timeout) - a `sleep 200; tail log`
   polling loop burns the step's time and turns.
8. Evidence: every timeout / slow call / refusal is appended to
   <git_dir>/_squadcode_tool_evidence.json (last 20) so a retry after a
   zero-change attempt can tell the planner WHY it wrote nothing
   (v2/orchestration/zero_change_replan.py).
Off (exec-scaffold-guard off; env, or a flag-store row — no restart) =
exactly the behaviour above.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)
_MEMO_FILE = "_squadcode_build_timeouts.json"
_MEM: dict = {}

_BUILD_RE = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"dotnet\s+(?:build|test|publish|msbuild|run)\b"
    r"|msbuild\b"
    r"|(?:npx\s+)?ng\s+(?:build|test)\b"
    r"|(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:build|test)\b"
    r"|\.?/?mvnw?\b|\.?/?gradlew?\b"
    r"|cargo\s+(?:build|test)\b"
    r"|go\s+(?:build|test)\b"
    r"|(?:npx\s+)?tsc\b"
    r")",
    re.IGNORECASE,
)


# Commands that START a server / watcher: they never exit on their own, so a
# blocking bash call only ends at its timeout (an app started by the executor
# to "check it runs" held 10 min per todo). An explicit `timeout N` prefix is
# left alone.
_SERVER_RE = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"dotnet\s+(?:run|watch)\b"
    r"|(?:npx\s+)?ng\s+serve\b"
    r"|(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:start|dev|serve|watch)\b"
    r"|(?:npx\s+)?next\s+dev\b"
    r"|flask\s+run\b|manage\.py\s+runserver\b"
    r")",
    re.IGNORECASE,
)
_TIMEOUT_PREFIX_RE = re.compile(r"(?:^|[\s;&|(])timeout\s+-?\S*\s*\d+", re.IGNORECASE)


# Scaffolding / migration generators: they build the whole solution first and
# can take 10+ min on a loaded host (2026-11-04: 757 s for `dotnet ef
# migrations add`).
_SCAFFOLD_RE = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"dotnet[\s-]+ef\b|dotnet-ef\b"
    r"|(?:bin/)?rails\s+g(?:enerate)?\s+migration\b"
    r"|alembic\s+revision\b"
    r"|prisma\s+migrate\b"
    r"|manage\.py\s+makemigrations\b"
    r"|knex\s+migrate:make\b"
    r"|typeorm\b[^\n;&|]*\bmigration:(?:generate|create)\b"
    r"|sequelize(?:-cli)?\s+migration:(?:generate|create)\b"
    r"|artisan\s+make:migration\b"
    r")",
    re.IGNORECASE,
)
_SLEEP_RE = re.compile(r"(?:^|[\s;&|(])sleep\s+(\d+(?:\.\d+)?)([smh]?)(?![\w.])", re.IGNORECASE)
# A background job: `cmd &` (not `&&`, `2>&1`, `&>`), nohup / setsid / disown.
_BG_RE = re.compile(r"\bnohup\b|\bsetsid\b|\bdisown\b|(?<![&>|<])&(?![&>])")


_OFF = {"0", "false", "no", "off"}


def scaffold_guard_enabled() -> bool:
    """Rules 5-8 above (scaffold budget, no background long jobs, no sleep
    polling, evidence notes). Default ON; env > flag store > default."""
    return True


def is_scaffold_command(cmd: str) -> bool:
    return bool(cmd) and bool(_SCAFFOLD_RE.search(cmd))


def scaffold_timeout_s() -> int:
    return _int_env("SQ_EXEC_SCAFFOLD_TIMEOUT_S", 1200)


def sleep_max_s() -> int:
    return _int_env("SQ_EXEC_SLEEP_MAX_S", 20)


def longest_sleep_s(cmd: str) -> float:
    """The longest `sleep N` in the command, in seconds (0 when none)."""
    best = 0.0
    for m in _SLEEP_RE.finditer(cmd or ""):
        n = float(m.group(1))
        n *= {"m": 60, "h": 3600}.get((m.group(2) or "").lower(), 1)
        best = max(best, n)
    return best


def is_background(cmd: str) -> bool:
    return bool(cmd) and bool(_BG_RE.search(cmd))


SLEEP_REFUSED = (
    "[refused] Waiting with `sleep {n}` is not allowed: polling a log with sleep "
    "loops burns this step's time and turns and writes nothing. Do not start "
    "long tools in the background and wait for them. Make the code change "
    "directly with the file tools (for a database migration: write the migration "
    "file(s) by hand following the repo's existing migrations), or run a needed "
    "command ONCE in the foreground."
)
# migration-authoring off (default since 2026-11-09): the guards stay on
# but never tell the executor to hand-write a migration
# — migration_autogen generates it after the step.
SLEEP_REFUSED_AUTOGEN = (
    "[refused] Waiting with `sleep {n}` is not allowed: polling a log with sleep "
    "loops burns this step's time and turns and writes nothing. Do not start "
    "long tools in the background and wait for them. Make the code change "
    "directly with the file tools (for a database migration: change the entity / "
    "model only - Squad generates the migration right after this step), or run a "
    "needed command ONCE in the foreground."
)
BACKGROUND_REFUSED = (
    "[refused] Long tools (build / test / migration scaffolding) may not run as "
    "a background job (`&`, nohup, setsid): nobody can wait for them and the "
    "step ends with no files. Run it ONCE in the foreground (it gets a dedicated "
    "time budget) - or better, write the files directly with the file tools."
)


def scaffold_skip_message(rec: dict) -> str:
    return (
        "[skipped] Not re-running: a migration/scaffolding tool already timed "
        f"out in this workspace after {rec.get('seconds')}s "
        f"(`{(rec.get('cmd') or '')[:120]}`). Do not write the migration by hand: "
        "make the entity / model changes this step needs - Squad runs the "
        "framework's generator right after this step and tells the owner if it "
        "cannot."
    )


def is_server_command(cmd: str) -> bool:
    return bool(cmd) and bool(_SERVER_RE.search(cmd)) and not _TIMEOUT_PREFIX_RE.search(cmd)


def server_cap_s() -> int:
    return _int_env("SQ_EXEC_SERVER_CMD_CAP_S", 300)


def enabled() -> bool:
    return True


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        log.warning("exec_build_budget.bad_env", name=name)
        return default


def memo_ttl_s() -> int:
    return _int_env("SQ_EXEC_BUILD_MEMO_TTL_S", 6 * 3600)


def cap_no_preflight_s() -> int:
    return _int_env("SQ_EXEC_BUILD_CAP_NO_PREFLIGHT_S", 600)


def is_build_command(cmd: str) -> bool:
    return bool(cmd) and bool(_BUILD_RE.search(cmd))


_TEST_RE = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"dotnet\s+test\b|dotnet\s+vstest\b"
    r"|(?:npx\s+)?ng\s+test\b"
    r"|(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b"
    r"|(?:npx\s+)?(?:jest|vitest|karma|mocha)\b"
    r"|(?:cargo|go)\s+test\b"
    r"|\.?/?mvnw?\s+(?:\S+\s+)*?(?:test|verify)\b|\.?/?gradlew?\s+(?:\S+\s+)*?test\b"
    r"|(?:python3?\s+-m\s+)?pytest\b"
    r")",
    re.IGNORECASE,
)


def is_test_command(cmd: str) -> bool:
    """A command that RUNS tests (it may build first). Never capped below the
    no-build-check cap: a hung test host is a different failure class."""
    return bool(cmd) and bool(_TEST_RE.search(cmd))


def cap_nocheck_s() -> int:
    return _int_env("SQ_EXEC_BUILD_CAP_NOCHECK_S", 300)


def slow_detail_s() -> int:
    return _int_env("SQ_EXEC_SLOW_DETAIL_S", 120)


_HEREDOC_RE = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
CMD_LOG_CAP = 4000


def elide_heredocs(cmd: str, *, keep: int = 3, max_body: int = 400) -> str:
    """Shorten every heredoc BODY longer than max_body chars to its first/last
    lines; the opener line, the terminator and EVERYTHING after it are kept
    verbatim (the real build/test command follows the heredoc). Pure."""
    text = cmd or ""
    out: list[str] = []
    pos = 0
    while True:
        m = _HEREDOC_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        nl = text.find("\n", m.end())
        if nl < 0:
            out.append(text[pos:])
            break
        term = re.compile(r"^[ \t]*" + re.escape(m.group(2)) + r"[ \t]*$", re.M)
        tm = term.search(text, nl + 1)
        if not tm:   # unterminated: never hide text that may be the real command
            out.append(text[pos:])
            break
        body = text[nl + 1:tm.start()]
        out.append(text[pos:nl + 1])
        if len(body) > max_body:
            lines = body.splitlines()
            head, tail = lines[:keep], lines[-2:] if len(lines) > keep + 2 else []
            hidden = len(body) - sum(len(x) + 1 for x in head + tail)
            out.append("\n".join(head) + f"\n…[heredoc body elided: {len(lines)} lines, "
                       f"{hidden} chars]…\n" + ("\n".join(tail) + "\n" if tail else ""))
        else:
            out.append(body)
        pos = tm.start()
    return "".join(out)


def full_cmd_for_log(cmd: str, cap: int = CMD_LOG_CAP) -> str:
    """The masked, heredoc-elided command, capped; over the cap the TAIL wins
    (that is where the real command sits)."""
    s = elide_heredocs(_redact(cmd or ""))
    if len(s) <= cap:
        return s
    head = cap // 3
    return s[:head] + f"\n…[{len(s) - cap} chars elided]…\n" + s[-(cap - head):]


def procs_for_log(snapshot, limit: int = 12) -> list[str]:
    """Builder process-tree snapshot -> compact masked lines. [] when none."""
    rows = snapshot if isinstance(snapshot, list) else []
    out: list[str] = []
    for r in rows[:limit]:
        if not isinstance(r, dict):
            continue
        out.append(f"pid={r.get('pid')} ppid={r.get('ppid')} el={r.get('el_s')}s "
                   f"cpu={r.get('cpu_s')}s {_redact(str(r.get('cmd') or ''))[:300]}")
    if len(rows) > limit:
        out.append(f"+{len(rows) - limit} more")
    return out


def _git_root(cwd: str) -> Optional[str]:
    p = os.path.abspath(cwd or ".")
    for _ in range(12):
        if os.path.isdir(os.path.join(p, ".git")):
            return p
        nxt = os.path.dirname(p)
        if nxt == p:
            break
        p = nxt
    return None


def _key(cwd: str) -> str:
    return _git_root(cwd) or os.path.abspath(cwd or ".")


_SCAFFOLD_MEMO_FILE = "_squadcode_scaffold_timeouts.json"


def _memo_path(cwd: str, kind: str = "build") -> Optional[str]:
    root = _git_root(cwd)
    name = _SCAFFOLD_MEMO_FILE if kind == "scaffold" else _MEMO_FILE
    return os.path.join(root, ".git", name) if root else None


def _mem_key(cwd: str, kind: str) -> str:
    return _key(cwd) if kind == "build" else f"{kind}:{_key(cwd)}"


def record_timeout(cwd: str, cmd: str, seconds: float, *, now: Optional[float] = None,
                   kind: str = "build") -> None:
    """Remember that a build-class (or, kind='scaffold', a scaffolding) command
    hung in this workspace."""
    rec = {"ts": float(now if now is not None else time.time()),
           "seconds": int(seconds or 0), "cmd": (cmd or "")[:200],
           "cmd_full": full_cmd_for_log(cmd, 1000)}
    _MEM[_mem_key(cwd, kind)] = rec
    path = _memo_path(cwd, kind)
    if path:
        try:
            with open(path, "w") as f:
                json.dump(rec, f)
        except OSError as e:
            log.warning("exec_build_budget.memo_write_failed", error=str(e)[:120])


def recent_timeout(cwd: str, *, now: Optional[float] = None, kind: str = "build") -> Optional[dict]:
    """The still-fresh timeout record for this workspace, else None."""
    t = float(now if now is not None else time.time())
    rec = _MEM.get(_mem_key(cwd, kind))
    if rec is None:
        path = _memo_path(cwd, kind)
        if path and os.path.isfile(path):
            try:
                with open(path) as f:
                    rec = json.load(f)
            except (OSError, ValueError) as e:
                log.warning("exec_build_budget.memo_read_failed", error=str(e)[:120])
                rec = None
            if isinstance(rec, dict):
                _MEM[_mem_key(cwd, kind)] = rec
            else:
                rec = None
    if not rec:
        return None
    if t - float(rec.get("ts") or 0) > memo_ttl_s():
        return None
    return rec


def skip_message(rec: dict, *, now: Optional[float] = None) -> str:
    t = float(now if now is not None else time.time())
    ago = max(0, int((t - float(rec.get("ts") or t)) // 60))
    return (
        "[skipped] Not re-running: a build/test command in this workspace "
        f"already timed out after {rec.get('seconds')}s {ago} min ago "
        f"(`{(rec.get('cmd') or '')[:120]}`). The build cannot complete in "
        "the sandbox, so running it again only burns the same time. Do NOT "
        "retry builds/tests; verify your change by reading the code you "
        "touched (signatures, usings, call sites) and finish the task."
    )


def effective_timeout(cmd: str, requested: int, *, preflight_enabled: Optional[bool]) -> int:
    """Cap a build-class command when the owner turned the build check off
    (non-test builds at the tighter SQ_EXEC_BUILD_CAP_NOCHECK_S)."""
    if preflight_enabled is False and is_build_command(cmd):
        cap = cap_no_preflight_s()
        nocheck = cap_nocheck_s()
        if nocheck > 0 and not is_test_command(cmd):
            cap = min(cap, nocheck) if cap > 0 else nocheck
        if cap > 0:
            return min(int(requested), cap)
    return int(requested)


def preflight_flag(project: Optional[dict]) -> Optional[bool]:
    """Owner's build-check toggle for this project (None = unknown → no cap)."""
    try:
        from v2.preflight_policy import is_preflight_enabled  # noqa: PLC0415
        return bool(is_preflight_enabled(
            project=project, tenant_id=(project or {}).get("tenant_id") or "",
        ))
    except Exception as e:  # noqa: BLE001
        log.warning("exec_build_budget.preflight_lookup_failed", error=str(e)[:120])
        return None


def guard(cmd: str, cwd: str, timeout: int, bctx: Optional[dict]) -> tuple[Optional[str], int, bool]:
    """Call before running an executor shell command.

    Returns (skip_message, timeout, tracked): a non-None skip_message is the
    tool result to return instead of running; `tracked` says whether a
    timeout of this command must be reported via note_timeout()."""
    if scaffold_guard_enabled():
        pre = _authoring_guard(cmd, cwd, timeout)
        if pre is not None:
            return pre
    if is_server_command(cmd):
        # never "finishes": bounded, and its timeout is NOT a build hang (no memo)
        t2 = min(int(timeout), server_cap_s()) if server_cap_s() > 0 else int(timeout)
        log.info("exec_build_budget.server_cap", requested_s=int(timeout), capped_s=t2,
                 cmd=_redact(cmd)[:120])
        return None, t2, False
    if not is_build_command(cmd):
        return None, int(timeout), False
    rec = recent_timeout(cwd)
    if rec:
        log.info("exec_build_budget.skip_rerun", cwd=cwd[-60:], prior_timeout_s=rec.get("seconds"))
        return skip_message(rec), int(timeout), False
    t2 = effective_timeout(cmd, timeout, preflight_enabled=(bctx or {}).get("preflight_enabled"))
    if t2 != int(timeout):
        log.info("exec_build_budget.cap", requested_s=int(timeout), capped_s=t2,
                 test=is_test_command(cmd))
    return None, t2, True


def _authoring_guard(cmd: str, cwd: str, timeout: int):
    """exec-scaffold-guard part of guard: sleep polling, background long
    tools, scaffolding budget. None = fall through to the legacy rules."""
    n = longest_sleep_s(cmd)
    if sleep_max_s() > 0 and n >= sleep_max_s() and n < int(timeout or 0):
        log.info("exec_build_budget.sleep_refused", sleep_s=n, cmd=_redact(cmd)[:120])
        note_evidence(cwd, {"kind": "sleep_poll_refused", "cmd": _redact(cmd)[:160], "seconds": int(n)})
        msg = SLEEP_REFUSED_AUTOGEN
        return msg.format(n=int(n)), int(timeout), False
    scaffold = is_scaffold_command(cmd)
    if (scaffold or is_build_command(cmd) or is_test_command(cmd)) and is_background(cmd):
        log.info("exec_build_budget.background_refused", cmd=_redact(cmd)[:120])
        note_evidence(cwd, {"kind": "background_refused", "cmd": _redact(cmd)[:160]})
        return BACKGROUND_REFUSED, int(timeout), False
    if scaffold:
        rec = recent_timeout(cwd, kind="scaffold")
        if rec:
            log.info("exec_build_budget.scaffold_skip_rerun", prior_timeout_s=rec.get("seconds"))
            note_evidence(cwd, {"kind": "scaffold_skipped", "cmd": _redact(cmd)[:160],
                                "seconds": int(rec.get("seconds") or 0)})
            return scaffold_skip_message(rec), int(timeout), False
        budget = scaffold_timeout_s()
        t2 = budget if budget > 0 else int(timeout)
        log.info("exec_build_budget.scaffold_budget", requested_s=int(timeout), budget_s=t2)
        return None, t2, True
    return None


_EVIDENCE_FILE = "_squadcode_tool_evidence.json"
EVIDENCE_KEEP = 20


def _evidence_path(cwd: str) -> Optional[str]:
    root = _git_root(cwd)
    return os.path.join(root, ".git", _EVIDENCE_FILE) if root else None


def note_evidence(cwd: str, rec: dict, *, now: Optional[float] = None) -> None:
    """Append one tool-evidence record (timeout / slow call / refusal) for this
    workspace; keeps the last EVIDENCE_KEEP. Never raises."""
    try:
        path = _evidence_path(cwd)
        if not path:
            return
        items = read_evidence(path)
        items.append({**rec, "ts": float(now if now is not None else time.time())})
        with open(path, "w") as f:
            json.dump(items[-EVIDENCE_KEEP:], f)
    except Exception as e:  # noqa: BLE001
        log.warning("exec_build_budget.evidence_write_failed", error=str(e)[:120])


def read_evidence(path_or_ws: str) -> list:
    """The stored evidence list (a workspace dir or the file itself). Never raises."""
    try:
        path = path_or_ws
        if path and os.path.isdir(path):
            path = _evidence_path(path) or ""
        if not path or not os.path.isfile(path):
            return []
        with open(path) as f:
            items = json.load(f)
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    except Exception as e:  # noqa: BLE001
        log.debug("exec_build_budget.evidence_read_failed", error=str(e)[:120])
        return []


def clear_evidence(ws: str) -> None:
    try:
        path = _evidence_path(ws)
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError as e:
        log.warning("exec_build_budget.evidence_clear_failed", error=str(e)[:120])


def note_watchdog_timeout(tracked: bool, cwd: str, cmd: str, timeout: int) -> None:
    """Local-run watchdog kill: the timeout memo + (flag on) the evidence record."""
    note_timeout(tracked, cwd, cmd, timeout)
    if scaffold_guard_enabled():
        note_evidence(cwd, {"kind": "timeout", "cmd": _redact(cmd)[:160], "seconds": int(timeout),
                            "timeout_s": int(timeout), "scaffold": is_scaffold_command(cmd),
                            "build": is_build_command(cmd)})


def note_timeout(tracked: bool, cwd: str, cmd: str, seconds: float) -> None:
    if tracked:
        kind = "scaffold" if (scaffold_guard_enabled() and is_scaffold_command(cmd)) else "build"
        record_timeout(cwd, cmd, seconds, kind=kind)


SLOW_CALL_S = 60.0


def after_builder_run(tracked: bool, cwd: str, cmd: str, res, timeout: int) -> bool:
    """After an executor shell command ran in the builder: remember a build
    timeout (memo) and LOG every slow / timed-out call with the command head,
    so a silent 10-min gap in a todo names its command (2026-11-01: 57 of 146
    Acme project todos had a >=5 min silent tool gap, none said which
    command). Returns True when the command timed out. Never raises."""
    timed_out = bool(getattr(res, "timed_out", False))
    dur = float(getattr(res, "duration_s", 0) or 0)
    if timed_out:
        note_timeout(tracked, cwd, cmd, dur or timeout)
    if scaffold_guard_enabled() and (timed_out or dur >= SLOW_CALL_S):
        note_evidence(cwd, {"kind": "timeout" if timed_out else "slow",
                            "cmd": _redact(cmd)[:160], "seconds": int(dur or timeout or 0),
                            "timeout_s": int(timeout or 0), "rc": getattr(res, "returncode", None),
                            "scaffold": is_scaffold_command(cmd), "build": is_build_command(cmd)})
    if timed_out or dur >= SLOW_CALL_S:
        extra: dict = {}
        detail = slow_detail_s()
        if timed_out or (detail > 0 and dur >= detail):
            # 2026-11-02: name the REAL command (after the heredoc) + what was running
            snap = getattr(res, "proc_snapshot", None) or {}
            snap = snap if isinstance(snap, dict) else {}
            extra = {"cmd_full": full_cmd_for_log(cmd),
                     "procs_at_kill": procs_for_log(snap.get("at_kill")),
                     "procs_at_slow": procs_for_log(snap.get("at_slow")),
                     "slow_mark_s": snap.get("slow_mark_s")}
        log.info("exec_build_budget.slow_call", cmd=_redact(cmd)[:160], seconds=round(dur, 1),
                 timeout_s=int(timeout or 0), timed_out=timed_out,
                 rc=getattr(res, "returncode", None), build_class=is_build_command(cmd),
                 test=is_test_command(cmd), cwd=(cwd or "")[-60:], **extra)
    return timed_out


_SECRET_RE = re.compile(r"(?i)((?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)\S+")


def _redact(cmd: str) -> str:
    return _SECRET_RE.sub(r"\1***", cmd or "")


def _reset_for_tests() -> None:
    _MEM.clear()
