# Builder sandbox — how builds and tests run, and the Docker options

The **builder** (`services/builder`, compose service `builder`, profile
`builder`) is the only place where code from a repository is executed:
installs, builds, tests and linters requested by the agent go to
`POST /run`. It is built locally from `services/builder/Dockerfile`; nothing
is pulled from a private registry.

## What isolates a `/run`

| Layer | What it does |
|---|---|
| Container | Separate filesystem, its own process namespace; only the `workspaces` volume is shared with the agent. |
| Path clamp | `cwd` must resolve inside `WORKSPACES_ROOT`; Dockerfile paths too. |
| Demoted user | The server is root (it needs to manage the sandbox), but every `/run` child runs as uid `runner` with **no supplementary groups** — so not in `docker`, cannot read the Docker socket even when one is mounted. |
| Allowlisted env | Children get a fixed env; `SQ_BUILDER_TOKEN`, `AWS_*` and other server secrets never reach them. |
| Limits | Timeouts kill the whole process group; stdout/stderr are capped and secret-shaped strings redacted; concurrency + memory admission; `ulimit core 0`. |
| Auth | Every endpoint except `/healthz` needs `Authorization: Bearer $SQ_BUILDER_TOKEN`; with no token set the builder **fails closed** (401) unless `SQ_ALLOW_UNSAFE_BUILDER=true` (local testing only). |

What is **not** isolated by default: network egress (package installs need
it — put the builder on an egress-filtered network if your policy requires),
CPU/RAM beyond Docker's defaults (set `deploy.resources.limits` for the
service), and the kernel (a container escape is a kernel bug away — see the
gVisor / Sysbox notes below).

## Docker inside the builder (preview images) — opt-in, three options

Running tests needs no Docker. Building **preview images** (`/build-preview`)
does. Pick one; the default is **none**.

| Option | File | Security | Cost |
|---|---|---|---|
| **None** (default) | — | No Docker daemon reachable at all. | No preview images. |
| **Rootless Docker-in-Docker sidecar** (recommended) | `docker-compose.builder-dind.yml` | A separate daemon running as uid 1000 inside a sidecar; the host socket is never mounted. The sidecar needs `privileged: true` for user namespaces + overlayfs — an escape from a build container lands as that unprivileged user inside the sidecar, not as host root. With **Sysbox** on the host (`DIND_RUNTIME=sysbox-runc`) `privileged` can be dropped. | Own image cache (slower first build), ~200 MB RAM. |
| **Host Docker socket** | `docker-compose.builder-docker.yml` | `/var/run/docker.sock` is **root-equivalent on the host**: whoever can talk to it can start a privileged container and own the machine. Only the builder server process uses it (`/run` children are demoted without the docker group). Use only on a single-purpose host you trust. | Shares the host image cache (fastest). |

```bash
# rootless sidecar
docker compose -f docker-compose.yml -f docker-compose.builder-dind.yml --profile builder up -d
# host socket (understand the risk first)
docker compose -f docker-compose.yml -f docker-compose.builder-docker.yml --profile builder up -d
```

**Podman** instead of Docker: run the stack with `podman compose`; the builder
then talks to a rootless Podman service (`podman system service`) — mount
`$XDG_RUNTIME_DIR/podman/podman.sock` the way the host-socket file mounts
docker.sock. A rootless Podman socket is NOT root-equivalent on the host (it
is equivalent to your user), which makes the "host socket" row much safer.

**gVisor** (`runsc`): set `runtime: runsc` on the `builder` service for a
user-space kernel between build commands and the host kernel. Slower I/O;
Docker-in-Docker does not work under gVisor.

## Claude Code CLI

Not in the image. The single-agent executor (single-agent-exec, default
off) needs it: `--build-arg INSTALL_CLAUDE_CODE=1` (Anthropic commercial
terms apply; it then runs as a demoted `/run` child with no AWS credentials).

## Proving it locally

`scripts/ci/builder_smoke.sh` builds the image (without Claude Code), starts
it with a token, and runs a real build + test of a tiny Python project through
`POST /run`: the command runs as the demoted user, cannot see
`SQ_BUILDER_TOKEN`, cannot leave the workspace, and is killed at its timeout.
