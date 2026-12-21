# SquadCode Browser — Playwright-in-a-box for the verify/reproduce phases.
#
# The agent delegates every browser interaction to this service. It runs
# Playwright with Chromium pre-installed, exposes HTTP endpoints for
# visit/assert/scenario, and captures console logs + network failures +
# screenshots so failures feed back into self-heal with real signals.
#
# Mirrors the builder service pattern: FastAPI on a fixed port, agent talks
# to it over the internal Docker network via BROWSER_URL.

# Pinned by tag AND index digest (reproducible rebuilds; docs/ops/dependencies.md).
# Note: this base is Ubuntu 22.04 / CPython 3.10 — requirements.lock is compiled
# for 3.10 (scripts/deps/lock.sh).
FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy@sha256:6bbd515848db4042068571135979b6ee6d330a794b28e037e3a6ccd7f2abfa26

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Fully pinned + hashed lock; nothing is resolved at build time.
COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.lock

# Non-root user for runtime. Playwright's base image uses /home/pwuser.
RUN mkdir -p /home/pwuser/artifacts /workspaces \
    && chown -R pwuser:pwuser /home/pwuser /workspaces

COPY --chown=pwuser:pwuser server.py ssrf_proxy.py goal_flow.py diag_flow.py journey_flow.py /app/

USER pwuser

EXPOSE 8600

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8600/healthz || exit 1

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8600", "--workers", "1"]
