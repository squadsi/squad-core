# Reproducible build (docs/ops/dependencies.md): base image pinned by tag AND
# digest; Python deps installed ONLY from the hashed lock (--no-deps
# --require-hashes) so nothing is resolved at build time; toolchains pinned to
# exact versions. Bump any of these deliberately, in a PR that passes CI's
# "Agent image smoke" job — never by letting a rebuild float.
# python:3.11.17-slim-trixie == python:3.11-slim as of 2026-10-09 (index digest).

# ── Stage 1: build dependencies ──────────────────────────────────────
FROM python:3.11.17-slim-trixie@sha256:e88e9763f943ec1834f992a4b51e0f24500486803e8bc534e5767af9ea65f6ce AS builder

WORKDIR /build

# Install build deps (psycopg2 needs libpq headers)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# requirements.lock = every transitive dep, exact version + sha256 hashes
# (generated from requirements.txt by scripts/deps/lock.sh). --no-deps: pip
# installs exactly the lock and resolves nothing; --require-hashes: a re-uploaded
# or tampered artifact fails the build. Test-only deps are NOT in this lock.
COPY requirements.lock .
RUN pip install --no-cache-dir --prefix=/install --no-deps --require-hashes -r requirements.lock


# ── Stage 2: runtime ─────────────────────────────────────────────────
FROM python:3.11.17-slim-trixie@sha256:e88e9763f943ec1834f992a4b51e0f24500486803e8bc534e5767af9ea65f6ce

# Runtime deps + build tools for project verification
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 git curl gnupg \
    && rm -rf /var/lib/apt/lists/*

# Node.js 20 (Angular, Next.js, React, Vue, Svelte) — exact NodeSource build.
ARG NODEJS_DEB_VERSION=20.20.2-1nodesource1
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends "nodejs=${NODEJS_DEB_VERSION}" \
    && rm -rf /var/lib/apt/lists/*

# NOTE (2026-12-13): the Claude Code CLI (single-agent executor) is NOT installed
# here on purpose — this container's uid can read /run/sq-secrets. It runs in
# the builder as a demoted /run child (services/builder/sa_bedrock.py).

# .NET SDK — 10.0 (LTS) + 8.0 side by side, exact SDK versions (what prod runs
# as of 2026-10-20; --channel floated to whatever was newest at build time).
# 10.0 SDK can build 8.0, 9.0, and 10.0 projects
# squad-core: language toolchains for local build checks are optional
# (INSTALL_DOTNET / INSTALL_GO build args, default 1 = same as before).
ARG INSTALL_DOTNET=1
RUN if [ "$INSTALL_DOTNET" = "1" ]; then curl -fsSL https://dot.net/v1/dotnet-install.sh -o /tmp/dotnet-install.sh \
    && chmod +x /tmp/dotnet-install.sh \
    && /tmp/dotnet-install.sh --version 10.0.402 --install-dir /usr/share/dotnet \
    && /tmp/dotnet-install.sh --version 8.0.426 --install-dir /usr/share/dotnet \
    && ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet \
    && rm /tmp/dotnet-install.sh; fi
ENV DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
ENV DOTNET_NOLOGO=1
ENV DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1

# uv (Astral, pinned by version + digest): repos whose pre-commit hooks / tests run through «uv run»
# (MCP python-sdk #156: «Executable `uv` not found» — the repo's own checks never ran). Same pin as scripts/deps/lock.sh.
COPY --from=ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 /uv /uvx /usr/local/bin/
ENV UV_NO_PROGRESS=1 UV_LINK_MODE=copy

# Go 1.22.5 (Go projects) — checksum-verified.
ARG INSTALL_GO=1
RUN if [ "$INSTALL_GO" = "1" ]; then curl -fsSL https://go.dev/dl/go1.22.5.linux-amd64.tar.gz -o /tmp/go.tgz \
    && echo "904b924d435eaea086515bc63235b192ea441bd8c9b198c507e85009e6e4c7f0  /tmp/go.tgz" | sha256sum -c - \
    && tar -C /usr/local -xzf /tmp/go.tgz \
    && rm /tmp/go.tgz; fi
ENV PATH="/usr/local/go/bin:${PATH}"

# graphify — deterministic tree-sitter code-graph. The `graphify` CLI builds a
# graph.json per repo for the WIRED discovery grounding (v2/graphify_discovery);
# the query side is pure Python (v2/graphify_grounding). graphifyy +
# tree-sitter-sql (and their deps) now come from requirements.lock (stage 1),
# the CLI lands in /usr/local/bin via the /install prefix copy below.

# Non-root user. uid/gid pinned to 999 (what `-r` already allocated on this
# base): the EB host guard hook grants the host-provisioned secrets dir
# (/var/app/secrets/agent, mounted at /run/sq-secrets) to gid 999 only.
RUN groupadd -r -g 999 squadcode && useradd -r -u 999 -g squadcode -d /app -s /sbin/nologin squadcode

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /install /usr/local
# Fail the build (not prod) if the locked set is internally inconsistent.
RUN python -m pip check

# Copy application code
COPY --chown=squadcode:squadcode . .

# Create data + SDK cache directories (writable by non-root user)
RUN mkdir -p /workspaces /app/data /app/logs /app/.squadcode \
    /app/.dotnet /app/.nuget \
    /app/.cache/go-build /app/go \
    /app/.cargo /app/.rustup \
    /app/.m2 /app/.gradle \
    /app/.npm /app/.cache \
    && chown -R squadcode:squadcode /workspaces /app

# W1 security: every Python process in this image (uvicorn master + workers,
# arq worker, any child python) marks itself non-dumpable at interpreter start,
# so a same-uid agent/build subprocess cannot read the platform's secrets from
# /proc/<pid>/environ. Kill switch: SQ_PROCESS_NONDUMPABLE=off. See
# security/process_hardening.py.
RUN cp /app/security/sq_nondumpable.pth \
    "$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/zz_sq_nondumpable.pth"

# SDK home directories — all writable by squadcode user
ENV DOTNET_CLI_HOME=/app/.dotnet
ENV NUGET_PACKAGES=/app/.nuget
ENV GOPATH=/app/go
ENV GOCACHE=/app/.cache/go-build
ENV CARGO_HOME=/app/.cargo
ENV RUSTUP_HOME=/app/.rustup
ENV MAVEN_USER_HOME=/app/.m2
ENV GRADLE_USER_HOME=/app/.gradle
ENV NPM_CONFIG_CACHE=/app/.npm
ENV HOME=/app

USER squadcode

ENV PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "3"]
