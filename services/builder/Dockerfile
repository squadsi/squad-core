# SquadCode Builder — the sandbox where code actually gets built.
#
# The agent container handles orchestration (LLM calls, DB, messaging,
# git clone, PR creation). Real build work — `dotnet build`, `ng build`,
# `npm run test`, etc. — happens HERE, with the right SDKs and toolchains
# pre-installed, a warm package cache in a persistent volume, and no
# 30-second deadlock watchdog truncating legitimate long builds.
#
# Agent and builder share a volume mounted at /workspaces. Agent writes
# the cloned repo there; builder runs commands against the same path
# via the HTTP shim in runner.py.

# Reproducible build (docs/ops/dependencies.md): base image pinned by tag AND
# digest, Python deps installed only from the hashed lock, toolchains pinned to
# the exact versions prod runs (2026-10-20). Bump deliberately, never by rebuild.
# python:3.11.17-slim-trixie == python:3.11-slim as of 2026-10-09 (index digest).
FROM python:3.11.17-slim-trixie@sha256:e88e9763f943ec1834f992a4b51e0f24500486803e8bc534e5767af9ea65f6ce

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1

# ── Base tooling ──────────────────────────────────────────────────────
# libpq-dev: parity with the agent image (libpq5 at runtime + headers) so a
# customer Python project can `pip install psycopg2` / run DB-client tests here.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates gnupg git unzip \
    build-essential \
    libicu-dev libssl-dev \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# ── Docker CLI + AWS CLI v2 + Nixpacks ────────────────────────────────
# Builder needs to build Docker images from customer repo clones and push
# them to ECR so Coolify can deploy them as previews. Uses the host's
# Docker daemon via /var/run/docker.sock (mounted by compose).
# Nixpacks produces Dockerfiles for repos that don't have one.
# Exact Docker CLI/buildx package versions (what prod runs, 2026-10-20).
ARG DOCKER_CLI_VERSION=5:29.9.1-1~debian.13~trixie
ARG DOCKER_BUILDX_VERSION=0.38.0-1~debian.13~trixie
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
    && chmod a+r /etc/apt/keyrings/docker.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian $(. /etc/os-release && echo $VERSION_CODENAME) stable" > /etc/apt/sources.list.d/docker.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        "docker-ce-cli=${DOCKER_CLI_VERSION}" \
        "docker-buildx-plugin=${DOCKER_BUILDX_VERSION}" \
    && rm -rf /var/lib/apt/lists/*

# squad-core: AWS CLI is optional (only for pushing preview images to a registry).
ARG INSTALL_AWSCLI=0
ARG AWSCLI_VERSION=2.38.2
RUN if [ "$INSTALL_AWSCLI" = "1" ]; then \
      curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m)-${AWSCLI_VERSION}.zip" -o /tmp/awscliv2.zip \
      && unzip -q /tmp/awscliv2.zip -d /tmp \
      && /tmp/aws/install \
      && rm -rf /tmp/aws /tmp/awscliv2.zip; \
    fi

ARG NIXPACKS_VERSION=1.41.0
RUN curl -sSL https://nixpacks.com/install.sh | NIXPACKS_VERSION="${NIXPACKS_VERSION}" bash

# ── .NET SDKs — 6.0 / 7.0 / 8.0 / 9.0 / 10.0 side-by-side ─────────────
# Older SDKs are available when a project's global.json or target framework
# requires them; with no global.json the host picks the HIGHEST SDK (10.0).
# History: 2026-04-21 we deliberately skipped 10.0 while it was a PREVIEW
# (Microsoft.PackageDependency errors on net8.0 projects). 10.0 is now the GA
# LTS channel (`--channel 10.0` resolves to the latest GA 10.0.x SDK, never a
# preview) and the agent image (SDK 10 + 8) is where every dotnet command ran
# while the builder was unreachable (pre-W1 local fallback) — so 10.0 as the
# default here is parity with what prod actually ran (W1 final).
# 2026-10-20: exact SDK versions (what prod runs) instead of --channel, which
# silently moved to the newest SDK on every rebuild.
RUN curl -fsSL https://dot.net/v1/dotnet-install.sh -o /tmp/dotnet-install.sh \
    && chmod +x /tmp/dotnet-install.sh \
    && /tmp/dotnet-install.sh --version 10.0.402 --install-dir /usr/share/dotnet \
    && /tmp/dotnet-install.sh --version 9.0.319 --install-dir /usr/share/dotnet \
    && /tmp/dotnet-install.sh --version 8.0.426 --install-dir /usr/share/dotnet \
    && /tmp/dotnet-install.sh --version 7.0.410 --install-dir /usr/share/dotnet \
    && /tmp/dotnet-install.sh --version 6.0.428 --install-dir /usr/share/dotnet \
    && ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet \
    && rm /tmp/dotnet-install.sh
# ── dotnet-ef (EF Core migrations CLI) ────────────────────────────────
# Installed to a SHARED tool-path (not --global, which lands in root's HOME
# and is unreadable by the non-root `runner`) so the sandbox can run
# `dotnet ef migrations add …`. Required by the migration-autogen FORCE step
# (spec_1fcf4528: a new EF entity shipped with no migration → runtime crash).
# Backward-compatible with EF Core 6/7/8/9 projects. Pinned (was "latest").
ARG DOTNET_EF_VERSION=10.0.13
RUN dotnet tool install dotnet-ef --version "${DOTNET_EF_VERSION}" --tool-path /usr/local/share/dotnet-tools \
    && ln -s /usr/local/share/dotnet-tools/dotnet-ef /usr/local/bin/dotnet-ef
ENV PATH="/usr/local/share/dotnet-tools:${PATH}"
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
ENV DOTNET_NOLOGO=1
ENV DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1

# ── Go 1.22 — parity with the agent image (W1) ───────────────────────
# Until W1 every builder call 401'd and ALL commands ran in the agent image,
# which ships Go 1.22. Now that commands really run here, `go build/test`
# must keep working. Additive; does not change any other default.
# Checksum-verified per arch.
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
        amd64) sum=904b924d435eaea086515bc63235b192ea441bd8c9b198c507e85009e6e4c7f0 ;; \
        arm64) sum=8d21325bfcf431be3660527c1a39d3d9ad71535fabdf5041c826e44e31642b5a ;; \
        *) echo "unsupported arch $arch" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://go.dev/dl/go1.22.5.linux-${arch}.tar.gz" -o /tmp/go.tgz \
    && echo "${sum}  /tmp/go.tgz" | sha256sum -c - \
    && tar -C /usr/local -xzf /tmp/go.tgz \
    && rm /tmp/go.tgz
ENV PATH="/usr/local/go/bin:${PATH}"

# ── Node.js 20 + Angular CLI (global) ─────────────────────────────────
# Exact NodeSource build + exact global CLIs (were @latest — re-resolved on every
# rebuild). Versions = what the 2026-10-20 builder image resolved.
# NOTE: @angular/cli 22.x declares engines.node ^22.22.3 || ^24.15 — the GLOBAL
# `ng` may refuse to run on Node 20; repo-local `npx ng` is unaffected. Kept
# as-is for prod parity; fixing it (ng 21.x or Node 22) is a separate change.
ARG NODEJS_DEB_VERSION=20.20.2-1nodesource1
ARG ANGULAR_CLI_VERSION=22.2.3
ARG TYPESCRIPT_VERSION=7.0.2
ARG PNPM_VERSION=12.14.0
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends "nodejs=${NODEJS_DEB_VERSION}" \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g --loglevel=error --no-audit --no-fund \
        "@angular/cli@${ANGULAR_CLI_VERSION}" \
        "typescript@${TYPESCRIPT_VERSION}" \
        "pnpm@${PNPM_VERSION}" \
    && npm cache clean --force

# ── Claude Code CLI ─────
# Runs ONLY as an untrusted /agent-session child (demoted uid, no groups,
# allowlisted env) with NO AWS credentials: Bedrock calls go through this
# server's loopback signing proxy (sa_bedrock.py). Pinned.
# squad-core: OPT-IN. Claude Code is proprietary (Anthropic commercial terms):
# it is never included in published images. Build locally with
#   docker compose build --build-arg INSTALL_CLAUDE_CODE=1 builder
# only if you enable the single-agent executor and accept Anthropic's terms.
ARG INSTALL_CLAUDE_CODE=0
ARG CLAUDE_CODE_VERSION=2.1.346
RUN if [ "$INSTALL_CLAUDE_CODE" = "1" ]; then \
      npm install -g --loglevel=error --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
      && npm cache clean --force \
      && claude --version; \
    fi

# ── Python runner dependencies + test toolchain ───────────────────────
# requirements.lock = requirements.txt (runner: fastapi/uvicorn/pydantic) +
# requirements-test-tools.txt (pytest & co. for customer repos), every
# transitive dep pinned with hashes; nothing is resolved at build time.
COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.lock \
    && python -m pip check

# ── uv (Astral, pinned by version + digest) ──────────────────────────
# Repos whose pre-commit hooks / tests run through «uv run» (MCP python-sdk #156: «Executable `uv` not found»,
# so the repo's pyright hook never ran). Same pin as scripts/deps/lock.sh. Cache + managed Pythons live in the
# builder-cache volume (UV_CACHE_DIR / UV_PYTHON_INSTALL_DIR below).
COPY --from=ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 /uv /uvx /usr/local/bin/

# ── Python test toolchain (W1 final: builder ⊇ agent for build/test) ──────
# Python 3.11 + pip + venv come from the base image (same as the agent). The
# agent image never shipped pytest; it only had the platform's OWN libraries
# (fastapi, sqlalchemy, httpx, numpy, ...) which are not a contract for
# customer repos. Here the common test runners are installed explicitly so
# `pytest` / `python -m pytest` work out of the box; projects still install
# their own requirements (pip --user or a venv — /run children get a private
# writable HOME). ~15 MB. Installed above from requirements.lock (exact pins).

# ── Non-root user + writable cache dirs ───────────────────────────────
# Caches live under /home/runner so they persist via the Docker
# named volume `builder-cache` mounted at /home/runner/.caches.
RUN groupadd -r runner && useradd -r -g runner -d /home/runner -s /bin/bash runner \
    && mkdir -p /home/runner /workspaces \
        /home/runner/.caches/nuget \
        /home/runner/.caches/dotnet \
        /home/runner/.caches/npm \
        /home/runner/.caches/go-build \
        /home/runner/.caches/uv \
    && chown -R runner:runner /home/runner /workspaces

ENV HOME=/home/runner
ENV NUGET_PACKAGES=/home/runner/.caches/nuget
ENV DOTNET_CLI_HOME=/home/runner/.caches/dotnet
ENV NPM_CONFIG_CACHE=/home/runner/.caches/npm
ENV GOCACHE=/home/runner/.caches/go-build
ENV UV_CACHE_DIR=/home/runner/.caches/uv
ENV UV_PYTHON_INSTALL_DIR=/home/runner/.caches/uv/python
ENV UV_NO_PROGRESS=1 UV_LINK_MODE=copy

WORKDIR /app
COPY --chown=runner:runner runner.py /app/runner.py
COPY --chown=runner:runner sa_bedrock.py /app/sa_bedrock.py

# NOTE: the SERVER runs as root (no `USER runner`) because /build-preview
# shells out to `docker build` via the host's Docker socket, and the host's
# docker-group GID varies across environments (EB AMI vs. local dev).
# W1 security: UNTRUSTED /run commands do NOT run as root — runner.py demotes
# each /run child to the workspace owner's uid (else `runner`) with no
# supplementary groups, so it cannot use docker.sock or read the server's
# environment; /run children also get an allowlisted env (no SQ_BUILDER_TOKEN).
# /healthz reports run_as_root=false; agents refuse a builder that doesn't.
# Remaining (infra decision): /build-preview still drives the host daemon as
# root — move it to CodeBuild / rootless BuildKit to drop docker.sock entirely.

EXPOSE 8500

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8500/healthz || exit 1

CMD ["uvicorn", "runner:app", "--host", "0.0.0.0", "--port", "8500", "--workers", "1"]
