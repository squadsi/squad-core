"""job_queue/heavy_parse.py — CPU-heavy parsing runs in a CHILD PROCESS with a hard
wall-clock kill (freezefix 2026-11-09, owner 20:05; forensic
out/forensic-worker-freeze-2026-11-09.md).

Why: the worker indexed Example Studyportal (4158 Angular files) and ran the
route-truth PR-head extraction in THREADS. A regex / C call that never releases
the GIL starved the whole process — event loop, heartbeat cron, even the deadman
thread — for 240+ s, and the deadman os._exit()ed the worker (6 restarts on
11-09, 56 since 10-11). A child process has its own GIL: the worker loop, the
heartbeat and the deadman keep running whatever the child does, and the child is
SIGKILLed (whole process group) at its wall-clock budget.

  * heavy-parse-subprocess on (default) | off = old in-thread path. Read through
    flags.env_or_flag (env > feature_flags row, 60 s cache) — no restart needed.
  * Only allowlisted, module-level platform functions are isolated (_ALLOWED);
    anything else (a test double, a lambda) runs in-process exactly as before.
  * The child is OUR code (trusted, same image) and needs the worker's env (DB,
    AWS, GitHub App): it gets os.environ, unlike workspace/child_env which is for
    untrusted repository/LLM commands. The payload travels through a private
    mkdtemp dir (0700) and is deleted afterwards.
  * The child arms faulthandler a few seconds before its kill, so a timeout prints
    every thread's stack to the worker log — the stall names its code.
  * Costs: the child re-enters the caller's billing context (cost.context ids +
    source) and installs the cost hook, so its LLM / embedding calls are recorded.
"""
from __future__ import annotations

import asyncio
import os
import pickle
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.heavy_parse")

_OFF = {"0", "false", "no", "off"}
# module -> function names that may run isolated (module-level, picklable args).
_ALLOWED = {
    "indexer.scanner": frozenset({"index_repo"}),
    "v2.contracts.route_truth": frozenset({"_fetch_repo_facts_local"}),
}
_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Timeout(Exception):
    """The child ran past its wall-clock budget and was killed."""


class ChildFailed(Exception):
    """The child crashed / was killed (OOM) / raised — message says which."""


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the caller
        _log.debug("heavy_parse.flag_read_failed", error=type(e).__name__)
        return True


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, "") or default))
    except ValueError:
        _log.warning("heavy_parse.env_invalid", name=name)
        return default


def index_timeout_s() -> int:
    """SQ_INDEX_SUBPROCESS_TIMEOUT_S — generous but bounded (default 90 min: the
    slowest healthy Studyportal incremental was ~21 min; the heavy gate may queue)."""
    return _int_env("SQ_INDEX_SUBPROCESS_TIMEOUT_S", 5400, 300)


def isolatable(fn: Any) -> bool:
    """True only for the real allowlisted platform function (never a test double)."""
    mod, name = getattr(fn, "__module__", "") or "", getattr(fn, "__name__", "") or ""
    if name not in _ALLOWED.get(mod, ()):
        return False
    m = sys.modules.get(mod)
    return m is not None and getattr(m, name, None) is fn


def _attribution() -> dict:
    try:
        from cost import context as _cc  # noqa: PLC0415
        return {"ids": _cc.attribution_snapshot(), "source": _cc.get().source or ""}
    except Exception as e:  # noqa: BLE001 — attribution is enrichment
        _log.debug("heavy_parse.attribution_failed", error=type(e).__name__)
        return {}


def _role() -> str:
    try:
        from security import decision_actor as _da  # noqa: PLC0415
        return _da.service_role()
    except Exception as e:  # noqa: BLE001
        _log.debug("heavy_parse.role_failed", error=type(e).__name__)
        return ""


def _relay(path: str, pos: int, cb: Optional[Callable]) -> int:
    """Hand the new progress lines the child wrote to the caller's callback."""
    if cb is None:
        return pos
    try:
        with open(path, "rb") as f:
            f.seek(pos)
            chunk = f.read()
    except OSError as e:      # no progress file yet
        _log.debug("heavy_parse.progress_unread", error=type(e).__name__)
        return pos
    done = chunk.rfind(b"\n") + 1
    for line in chunk[:done].decode("utf-8", errors="replace").splitlines():
        try:
            cb(line)
        except Exception as e:  # noqa: BLE001 — a progress sink never breaks the run
            _log.debug("heavy_parse.progress_cb_failed", error=type(e).__name__)
    return pos + done


def _kill(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError as e:
        _log.debug("heavy_parse.killpg_failed", error=type(e).__name__)
        p.kill()
    p.wait()


def run_isolated(fn: Callable, args: tuple, kwargs: dict, *, timeout_s: float,
                 label: str, progress: Optional[Callable] = None) -> Any:
    """Run fn(*args, **kwargs) in a child; blocking (call it from a thread). Raises
    Timeout past timeout_s (child process group SIGKILLed) or ChildFailed."""
    tmp = tempfile.mkdtemp(prefix="sq-hp-")
    p_in, p_out, p_prog = (os.path.join(tmp, n) for n in ("in.pkl", "out.pkl", "progress.txt"))
    t0 = time.monotonic()
    try:
        with open(p_in, "wb") as f:
            pickle.dump({"mod": fn.__module__, "name": fn.__name__, "args": args, "kwargs": kwargs,
                         "progress": p_prog if progress else "", "timeout_s": float(timeout_s),
                         "attr": _attribution(), "role": _role(), "label": label}, f)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(x for x in (_AGENT_ROOT, env.get("PYTHONPATH", "")) if x)
        p = subprocess.Popen([sys.executable, "-m", "job_queue.heavy_parse", tmp], cwd=_AGENT_ROOT,
                             env=env, stdin=subprocess.DEVNULL, start_new_session=True)
        pos = 0
        while True:
            try:
                rc = p.wait(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                pos = _relay(p_prog, pos, progress)
                if time.monotonic() - t0 > timeout_s:
                    _kill(p)
                    _log.warning("heavy_parse.timeout", label=label, timeout_s=int(timeout_s))
                    raise Timeout(f"{label}: killed after {int(timeout_s)} s") from None
        _relay(p_prog, pos, progress)
        try:
            with open(p_out, "rb") as f:
                out = pickle.load(f)
        except (OSError, EOFError, pickle.UnpicklingError) as e:
            _log.warning("heavy_parse.child_died", label=label, rc=rc, error=type(e).__name__)
            raise ChildFailed(f"{label}: child exited {rc} without a result") from None
        _log.info("heavy_parse.done", label=label, ok=bool(out.get("ok")),
                  ms=int((time.monotonic() - t0) * 1000))
        if out.get("ok"):
            return out.get("value")
        raise ChildFailed(f"{label}: {out.get('error', 'child raised')}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def call(fn: Callable, *args, timeout_s: float, label: str, **kwargs) -> Any:
    """Isolated when the flag is on and fn is allowlisted; else in-process (old path).
    A callable progress_callback kwarg is relayed line by line from the child."""
    if not (isolatable(fn) and enabled()):
        return fn(*args, **kwargs)
    cb = kwargs.pop("progress_callback", None)
    if cb is not None and not callable(cb):
        kwargs["progress_callback"], cb = cb, None
    return run_isolated(fn, args, kwargs, timeout_s=timeout_s, label=label, progress=cb)


async def acall(fn: Callable, *args, timeout_s: float, label: str, **kwargs) -> Any:
    return await asyncio.to_thread(call, fn, *args, timeout_s=timeout_s, label=label, **kwargs)


# ── the indexer ──────────────────────────────────────────────────────────

def _book_index_failure(project_id: str, repo_name: str, kind: str, msg: str) -> None:
    try:
        from workspace.index_events import emit as _ev  # noqa: PLC0415
        from workspace.status import complete_repo_indexing  # noqa: PLC0415
        complete_repo_indexing(project_id, repo_name, 0, msg[:500])
        _ev(project_id, kind, repo_name=repo_name, level="error", message=msg[:300])
    except Exception as e:  # noqa: BLE001 — bookkeeping is best effort, logged
        _log.warning("heavy_parse.index_book_failed", error=type(e).__name__)


def index_repo_bounded(index_fn: Callable, project_id: str, repo_name: str, full_repo: str,
                       **kw) -> dict:
    """indexer.scanner.index_repo in a child with a hard kill. On timeout the work
    already written stays (partial index) and the repo is marked errored."""
    t = index_timeout_s()
    try:
        return call(index_fn, project_id, repo_name, full_repo, timeout_s=t,
                    label=f"index:{full_repo}", **kw)
    except Timeout:
        _log.warning("index.timeout", project=project_id[:14], repo=full_repo, timeout_s=t)
        msg = f"Indexing stopped after {t // 60} min (repo too heavy); the files indexed so far are kept"
        _book_index_failure(project_id, repo_name, "index.timeout", msg)
        return {"ok": False, "files_indexed": 0, "message": "⏱ " + msg, "timeout": True}
    except ChildFailed as e:
        _log.warning("index.child_failed", project=project_id[:14], repo=full_repo, error=str(e)[:200])
        _book_index_failure(project_id, repo_name, "index.child_failed", str(e))
        return {"ok": False, "files_indexed": 0, "message": f"❌ Indexing failed: {str(e)[:200]}"}


async def aindex_repo(index_fn: Callable, project_id: str, repo_name: str, full_repo: str,
                      **kw) -> dict:
    return await asyncio.to_thread(index_repo_bounded, index_fn, project_id, repo_name, full_repo, **kw)


# ── child side ───────────────────────────────────────────────────────────

class _ProgressFile:
    def __init__(self, path: str):
        self._path = path

    def __call__(self, msg: str) -> None:
        with open(self._path, "a", encoding="utf-8") as f:
            f.write(str(msg).replace("\n", " ") + "\n")


def _child_setup(payload: dict) -> Any:
    import faulthandler  # noqa: PLC0415
    t = float(payload.get("timeout_s") or 0)
    if t > 10:   # print every thread's stack just before the parent's kill
        faulthandler.dump_traceback_later(max(5.0, t - 5.0), repeat=False, file=sys.stderr)
    if payload.get("role"):
        from security import decision_actor as _da  # noqa: PLC0415
        _da.mark_service(payload["role"])
    try:
        from cost import context as _cc  # noqa: PLC0415
        from cost import install_hook  # noqa: PLC0415
        install_hook()
        _cc.install_thread_propagation()
        attr = payload.get("attr") or {}
        return _cc.entry_scope(attr.get("source") or "heavy_parse:" + payload.get("label", ""),
                               attr.get("ids") or {})
    except Exception as e:  # noqa: BLE001 — never block the parse on cost metering
        _log.warning("heavy_parse.child_cost_setup_failed", error=type(e).__name__)
        return None


def _child_main(tmp: str) -> int:
    import contextlib  # noqa: PLC0415
    import importlib  # noqa: PLC0415
    os.environ["SQCAP_CHILD"] = "1"   # already isolated: utils.capped_proc never nests another child here
    with open(os.path.join(tmp, "in.pkl"), "rb") as f:
        payload = pickle.load(f)
    scope = _child_setup(payload) or contextlib.nullcontext()
    kwargs = dict(payload.get("kwargs") or {})
    if payload.get("progress"):
        kwargs["progress_callback"] = _ProgressFile(payload["progress"])
    try:
        fn = getattr(importlib.import_module(payload["mod"]), payload["name"])
        with scope:
            out = {"ok": True, "value": fn(*payload.get("args", ()), **kwargs)}
    except BaseException as e:  # noqa: BLE001 — reported to the parent too
        _log.warning("heavy_parse.child_raised", label=payload.get("label", ""), error=type(e).__name__)
        out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
    tmp_out = os.path.join(tmp, "out.pkl.tmp")
    with open(tmp_out, "wb") as f:
        pickle.dump(out, f)
    os.replace(tmp_out, os.path.join(tmp, "out.pkl"))
    return 0


if __name__ == "__main__":
    sys.exit(_child_main(sys.argv[1]))
