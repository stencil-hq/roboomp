# oh-my-pi toolchain layered on the generic robomp image: Bun (plus a `node`
# shim), the rustup launcher, and the native build dependencies the
# omp-natives napi crate needs. Pair with examples/oh-my-pi/robomp.toml.
#
#     docker build -t robomp:latest .                                # generic image (repo root)
#     docker build -t robomp-oh-my-pi -f examples/oh-my-pi/Dockerfile examples/oh-my-pi
FROM robomp:latest

ARG BUN_VERSION=1.4.5

USER root

# CARGO_HOME / CARGO_TARGET_DIR / RUSTUP_HOME mirror the profile's
# `workspace.shared_caches` so orchestrator-side commands and agent slots share
# the same /data caches (created by the entrypoint).
ENV BUN_INSTALL=/opt/bun \
    CARGO_HOME=/data/cache/cargo \
    CARGO_TARGET_DIR=/data/cache/cargo-target \
    RUSTUP_HOME=/data/cache/rustup \
    PATH=/opt/bun/bin:/usr/local/cargo/bin:${PATH}:/usr/local/bun-node-fallback-bin

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl ca-certificates unzip \
        build-essential pkg-config libssl-dev clang libclang-dev cmake make ninja-build \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://bun.sh/install | bash -s "bun-v${BUN_VERSION}" \
    && /opt/bun/bin/bun --version

# `node` → bun, last on PATH, so `#!/usr/bin/env node` package bins (oxlint,
# oxfmt, …) run for every uid. Bun's own fallback is a /tmp/bun-node-<hash>
# dir created 0700 by its first user; the build runs as root, so it would bake
# a dir no slot user can enter.
RUN mkdir -p /usr/local/bun-node-fallback-bin \
    && ln -sf /opt/bun/bin/bun /usr/local/bun-node-fallback-bin/node

# Rustup launcher only: the real toolchain is fetched lazily into RUSTUP_HOME
# on first cargo invocation, driven by oh-my-pi's `rust-toolchain.toml`.
RUN curl -fsSL https://sh.rustup.rs -o /tmp/rustup-init.sh \
    && CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup-bootstrap \
       sh /tmp/rustup-init.sh -y --no-modify-path --default-toolchain none --profile minimal \
    && rm -f /tmp/rustup-init.sh \
    && rm -rf /usr/local/rustup-bootstrap \
    && /usr/local/cargo/bin/rustup --version

# Agent HOME template: Bun's default hardlink/clonefile install backend breaks
# across the clone pool and the slot-owned workspaces; copy files instead.
RUN mkdir -p /srv/agent-home \
    && printf '[install]\nbackend = "copyfile"\n' > /srv/agent-home/.bunfig.toml
