# syntax=docker/dockerfile:1
#
# robomp image: the Python orchestrator + gh-proxy, the bundled web console,
# the prebuilt `omp` CLI and a static `mise`. Target-repo toolchains (Rust,
# Bun, Node, uv, ...) are NOT baked in: declare them in robomp.toml
# `[toolchains]` and `robomp provision` (run by the entrypoint) installs them
# into /data/toolchains on first boot.
#
# Targets:
#   base  minimal runtime                         → ghcr.io/<owner>/roboomp:latest
#   dev   base + C/C++ toolchain and -dev headers → ghcr.io/<owner>/roboomp:dev
#         (default target; repos with native builds, e.g. oh-my-pi, need no
#         custom Dockerfile)
#
#     docker build -t robomp:dev .                                   # = --target dev
#     docker build -t robomp:latest --target base .
#     docker build -t robomp:dev --build-arg OMP_VERSION=19.7.1 .
#     docker build -t robomp:dev --build-arg OMP_VERSION=skip .      # bring your own omp
#     docker build -t robomp:dev --build-arg MISE_VERSION=latest .

# ─── Stage 1: web console bundle ────────────────────────────────────────────
FROM oven/bun:1.4.5-slim AS web-builder

WORKDIR /work/web
COPY web/package.json web/bun.lock ./
# `@stencil-hq/ui` is a `file:` dependency on the vendored copy, so it has to be there before the install.
COPY web/vendor/ ./vendor/
RUN bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

# ─── Stage 2: base runtime ──────────────────────────────────────────────────
FROM python:3.12-slim-bookworm AS base

ARG TARGETARCH
# `omp` CLI install:
#   OMP_VERSION=latest   newest signed release binary from the installer
#   OMP_VERSION=<x.y.z>  pinned release (installer `--binary --ref v<x.y.z>`)
#   OMP_VERSION=skip     install nothing; supply your own `omp` (mount it at
#                        /usr/local/bin/omp, or set ROBOMP_OMP_COMMAND)
# OMP_INSTALL_URL points at the installer script (override for mirrors).
ARG OMP_VERSION=latest
ARG OMP_INSTALL_URL=https://omp.sh/install.sh
# `mise` (installs robomp.toml `[toolchains]` at boot):
#   MISE_VERSION=<x.y.z>  pinned release
#   MISE_VERSION=latest   whatever https://mise.run currently ships
#   MISE_VERSION=skip     install nothing (`[toolchains]` then needs your own mise)
ARG MISE_VERSION=2026.12.13
ARG MISE_INSTALL_URL=https://mise.run
# pip requirement spec for the omp RPC client library. omp-rpc is not on PyPI,
# so the default builds it from the oh-my-pi monorepo; pin a commit with
# `--build-arg OMP_RPC_SPEC="omp-rpc @ git+https://github.com/can1357/oh-my-pi@<sha>#subdirectory=sdk/python/omp-rpc"`.
ARG OMP_RPC_SPEC="omp-rpc @ git+https://github.com/can1357/oh-my-pi@main#subdirectory=sdk/python/omp-rpc"

# Container-fixed paths shared by the entrypoint / `robomp provision` (which
# prepare them) and robomp's Settings, so a plain `docker run` agrees with
# compose.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ROBOMP_WORKSPACE_ROOT=/data/workspaces \
    ROBOMP_SQLITE_PATH=/data/robomp.sqlite \
    ROBOMP_LOG_DIR=/data/logs \
    ROBOMP_ARTIFACT_CACHE_ROOT=/data/artifact-cache \
    ROBOMP_TOOLCHAINS_ROOT=/data/toolchains \
    ROBOMP_AGENT_HOME_DIR=/srv/agent-home

# openssl: the omp installer verifies the release manifest signature with it.
# xz-utils: mise unpacks .tar.xz toolchain archives.
# iptables: the entrypoint keeps agents off the console port.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git curl ca-certificates openssh-client tini sqlite3 tar gzip xz-utils openssl iptables \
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

# Static mise binary; the installer picks the platform from `uname -m` and
# verifies the release checksum.
RUN set -eu; \
    if [ "$MISE_VERSION" = "skip" ]; then \
        echo "MISE_VERSION=skip: not installing mise (target arch: ${TARGETARCH:-native})"; \
    else \
        curl -fsSL "$MISE_INSTALL_URL" -o /tmp/mise-install.sh; \
        if [ "$MISE_VERSION" = "latest" ]; then \
            MISE_INSTALL_PATH=/usr/local/bin/mise sh /tmp/mise-install.sh; \
        else \
            MISE_INSTALL_PATH=/usr/local/bin/mise MISE_VERSION="v${MISE_VERSION#v}" sh /tmp/mise-install.sh; \
        fi; \
        rm -f /tmp/mise-install.sh; \
        chmod 0755 /usr/local/bin/mise; \
        /usr/local/bin/mise --version; \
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

# /config: operator bundle (robomp.toml, prompts/, agent/), mounted read-only.
# Agent HOME: `robomp provision` rebuilds root-owned files under
# /srv/agent-home at boot from /srv/agent-home-stage, /config/agent,
# `workspace.home_files` and `[gateway]`.
RUN mkdir -p /config /srv/agent-home/.omp/agent /srv/agent-home-stage/.omp/agent

COPY entrypoint.sh /usr/local/bin/robomp-entrypoint
RUN chmod 0755 /usr/local/bin/robomp-entrypoint

WORKDIR /data
VOLUME ["/data"]
EXPOSE 8080 8081

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/robomp-entrypoint"]
CMD ["python", "-m", "robomp", "serve"]

# ─── Stage 3: dev (default) ─────────────────────────────────────────────────
# Native build prerequisites for target repos that compile C/C++/Rust-sys
# crates (openssl-sys, bindgen, cmake-driven builds, ...). Language toolchains
# still come from `[toolchains]`.
FROM base AS dev

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential pkg-config libssl-dev clang libclang-dev cmake make ninja-build unzip \
    && rm -rf /var/lib/apt/lists/*

# kache, a compile cache for Rust. Off until a manifest sets `RUSTC_WRAPPER`
# (README.md, "Compile cache"). Builders and agents MUST run the same version:
# older ones key units differently.
RUN set -eu; \
    case "$(uname -m)" in \
        x86_64) sum=8777f1ed84f04a5951e1d556599e5ab5fbd25ce7f547e324a9392b7c82db958f ;; \
        aarch64) sum=5e7e27f5fedf0370003ea36f1c18b5493d58f0802830026a6d818fd2748cf7f0 ;; \
        *) echo "no kache build for $(uname -m)" >&2; exit 1 ;; \
    esac; \
    curl -fsSLo /tmp/kache.tar.gz "https://github.com/kunobi-ninja/kache/releases/download/v2.6.0/kache-$(uname -m)-unknown-linux-musl.tar.gz"; \
    echo "$sum  /tmp/kache.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/kache.tar.gz -C /usr/local/bin --no-same-owner kache kache-engine; \
    rm /tmp/kache.tar.gz
