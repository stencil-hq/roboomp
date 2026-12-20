# syntax=docker/dockerfile:1
#
# Standalone robomp image: the Python orchestrator + gh-proxy, the bundled web
# console, and the prebuilt `omp` CLI. No target-repo toolchains (Rust, Bun,
# Node, ...) are baked in — layer those on top for the repos you automate
# (see examples/*/Dockerfile).
#
#     docker build -t robomp:latest .
#     docker build -t robomp:latest --build-arg OMP_VERSION=19.7.1 .
#     docker build -t robomp:latest --build-arg OMP_VERSION=skip .   # bring your own omp

# ─── Stage 1: web console bundle ────────────────────────────────────────────
FROM oven/bun:1.4.5-slim AS web-builder

WORKDIR /work/web
COPY web/package.json web/bun.lock ./
RUN bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

# ─── Stage 2: runtime ───────────────────────────────────────────────────────
FROM python:3.12-slim-bookworm AS runtime

ARG TARGETARCH
# `omp` CLI install:
#   OMP_VERSION=latest   newest signed release binary from the installer
#   OMP_VERSION=<x.y.z>  pinned release (installer `--binary --ref v<x.y.z>`)
#   OMP_VERSION=skip     install nothing; supply your own `omp` (mount it at
#                        /usr/local/bin/omp, or set ROBOMP_OMP_COMMAND)
# OMP_INSTALL_URL points at the installer script (override for mirrors).
ARG OMP_VERSION=latest
ARG OMP_INSTALL_URL=https://omp.sh/install.sh
# pip requirement spec for the omp RPC client library.
ARG OMP_RPC_SPEC=omp-rpc>=0.1.0

# Container-fixed paths shared by the entrypoint (which provisions them) and
# robomp's Settings, so a plain `docker run` agrees with compose.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ROBOMP_WORKSPACE_ROOT=/data/workspaces \
    ROBOMP_SQLITE_PATH=/data/robomp.sqlite \
    ROBOMP_LOG_DIR=/data/logs \
    ROBOMP_ARTIFACT_CACHE_ROOT=/data/artifact-cache \
    ROBOMP_AGENT_HOME_DIR=/srv/agent-home

# openssl: the omp installer verifies the release manifest signature with it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git curl ca-certificates openssh-client tini sqlite3 tar gzip openssl \
    && rm -rf /var/lib/apt/lists/*

# The installer resolves the platform from `uname -m` (TARGETARCH under
# buildx), verifies the signed sha256, and drops the binary at
# $PI_INSTALL_DIR/omp.
RUN set -eu; \
    if [ "$OMP_VERSION" = "skip" ]; then \
        echo "OMP_VERSION=skip: not installing omp (target arch: ${TARGETARCH:-native})"; \
    else \
        if [ "$OMP_VERSION" = "latest" ]; then set -- --binary; \
        else set -- --binary --ref "v${OMP_VERSION#v}"; fi; \
        curl -fsSL "$OMP_INSTALL_URL" -o /tmp/omp-install.sh; \
        PI_INSTALL_DIR=/usr/local/bin sh /tmp/omp-install.sh "$@"; \
        rm -f /tmp/omp-install.sh; \
        /usr/local/bin/omp --version; \
    fi

COPY LICENSE THIRD-PARTY-NOTICES.txt /usr/share/doc/robomp/

WORKDIR /opt/robomp
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=web-builder /work/web/dist/ ./src/robomp/static/
# Dependencies come straight from pyproject.toml; OMP_RPC_SPEC only lets the
# build pin/override the omp-rpc client.
RUN pip install --no-cache-dir "${OMP_RPC_SPEC}" . \
    && rm -rf /opt/robomp/build

# Agent HOME template. The entrypoint copies operator-provided config from
# /srv/agent-home-stage (mount models.yml, AGENTS.md, rules, ... there) into
# root-owned files under /srv/agent-home at boot.
RUN mkdir -p /srv/agent-home/.omp/agent /srv/agent-home-stage/.omp/agent

COPY entrypoint.sh /usr/local/bin/robomp-entrypoint
RUN chmod +x /usr/local/bin/robomp-entrypoint

WORKDIR /data
VOLUME ["/data"]
EXPOSE 8080 8081

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/robomp-entrypoint"]
CMD ["python", "-m", "robomp", "serve"]
