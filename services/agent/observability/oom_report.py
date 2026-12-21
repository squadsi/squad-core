"""observability/oom_report.py — a container OOM kill becomes an Ops Attention item.

2026-10-29 outage guard. The worker container now has a hard memory cap
(docker-compose.yml: mem_limit / memswap_limit). When the kernel OOM-kills
inside it, Docker restarts the container (restart: unless-stopped) and nothing
in the app would notice. The EB host watcher (.platform/hooks/prebuild/
01-sq-mem-guard.sh, cron every minute) reads "docker events --filter event=oom"
and calls:

    docker exec -w /app current-agent-1 python -m observability.oom_report <container> <iso_time>

which (1) prints a greppable CONTAINER_OOM_KILL line and (2) upserts a
log_incidents row (source=host, project _platform) — Ops Attention lists every
status='new' incident, so the kill shows up there until someone resolves it.
Re-kills of the same service bump the same row's count (one item, not a flood).
"""
from __future__ import annotations

import re
import sys
from typing import Optional

PLATFORM_PROJECT = "_platform"


def emit(line: str) -> None:
    # CLI output for the host oom-watch cron (greppable plain line, not JSON).
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def service_of(container: str) -> str:
    """current-worker-1 → worker; anything unrecognised is returned trimmed."""
    name = (container or "").strip().lstrip("/")
    m = re.match(r"^[a-z0-9]+-([a-z0-9_-]+?)-\d+$", name)
    return (m.group(1) if m else name or "unknown")[:40]


def build_signal(container: str, when: str = "", detail: str = "") -> tuple[str, str, dict]:
    svc = service_of(container)
    fingerprint = f"container_oom:{svc}"
    title = f"Container OOM kill — {svc} hit its memory cap and was restarted"
    sample = (f"{when or '?'} {container}: kernel OOM-killed a process in the "
              f"'{svc}' container (docker-compose mem_limit). Docker restarts it "
              f"(restart: unless-stopped); orphaned indexing jobs re-run at worker "
              f"start. Check what was running (heavy re-index? builds?) and whether "
              f"the cap needs tuning. {detail}").strip()
    return fingerprint, title, {"pattern": fingerprint, "sample": sample[:2000],
                                "level": "error", "count": 1}


def record_container_oom(container: str, when: str = "", detail: str = "",
                         *, upsert=None) -> Optional[str]:
    """Log + upsert the Ops Attention incident. Never raises; returns the fingerprint."""
    fingerprint, title, signal = build_signal(container, when, detail)
    emit(f"[oom_report] CONTAINER_OOM_KILL container={container} service={service_of(container)} "
          f"at={when or '?'}")
    try:
        if upsert is None:
            from v2.live_logs.incidents import upsert_incident as upsert  # noqa: PLC0415
        return upsert("", PLATFORM_PROJECT, signal, source="host",
                      fingerprint=fingerprint, title=title)
    except Exception as e:  # noqa: BLE001
        emit(f"[oom_report] incident upsert failed: {type(e).__name__}")
        return None


def main(argv: list[str]) -> int:
    if not argv:
        emit("usage: python -m observability.oom_report <container> [<iso_time>] [detail...]")
        return 2
    fp = record_container_oom(argv[0], argv[1] if len(argv) > 1 else "",
                              " ".join(argv[2:]))
    return 0 if fp else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
