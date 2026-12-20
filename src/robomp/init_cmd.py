"""`robomp init`: scaffold a ready-to-check robomp project directory.

Writes `robomp.toml` (bot identity, forge access mode, agent defaults, one
stack profile and one repo entry), a secrets-only `.env.example`, and
optionally starter prompt fragments plus a derived `Dockerfile` /
`docker-compose.yml`. Nothing is written when any target file already exists
unless `force=True`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

STACK_PRESETS: tuple[str, ...] = ("generic", "python-uv", "rust-cargo", "node-bun", "go")
MODES: tuple[str, ...] = ("direct", "proxy")

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LOGIN_RE = re.compile(r"^@?[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")
_EMAIL_RE = re.compile(r"^[^@\s\"\\]+@[^@\s\"\\]+\.[^@\s\"\\]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_DEFAULT_MODEL = "anthropic/claude-sonnet-4-6"
_PROXY_PORT = 8081


def _q(value: str) -> str:
    """TOML basic string (JSON string escapes are a subset TOML accepts)."""
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Stack profiles (`[profiles.<stack>]` body, `{p}` = table prefix)
# ---------------------------------------------------------------------------

_GENERIC_PROFILE = """\
[profiles.generic]
# No toolchain preset: the agent works on a plain checkout. Add setup steps and
# pre-publish gates for your project, e.g.:
#
# [[profiles.generic.workspace.bootstrap]]
# name = "deps"
# command = ["make", "deps"]
# when_files = ["Makefile"]
#
# [[profiles.generic.gates]]
# name = "test"
# command = ["make", "test"]
# on = ["open_pr"]          # any of "push", "open_pr", "retag"
# when_files = ["Makefile"]
"""

_PYTHON_UV_PROFILE = """\
[profiles.python-uv.workspace]
# `uv sync` recreates the virtualenv; reclaim it when a workspace is released.
reclaim_dirs = [".venv"]

# Install the locked environment before the agent starts. `--frozen` never
# rewrites uv.lock; best-effort so a stale lockfile cannot block the session.
[[profiles.python-uv.workspace.bootstrap]]
name = "uv-sync"
command = ["uv", "sync", "--frozen"]
when_files = ["pyproject.toml", "uv.lock"]
timeout = 600
best_effort = true

# uv's cache is per-workspace so agent slots never fight over its permissions.
[[profiles.python-uv.workspace.private_caches]]
name = "uv"
relpath = "uv"
env = "UV_CACHE_DIR"

# Pre-publish gates: formatter output is amended into HEAD (`mutates`), lint
# guards every push / PR / retag, and the test suite gates opening a PR.
[[profiles.python-uv.gates]]
name = "format"
command = ["uv", "run", "--frozen", "ruff", "format", "."]
mutates = true
on = ["push", "open_pr", "retag"]
when_files = ["pyproject.toml"]
timeout = 300

[[profiles.python-uv.gates]]
name = "lint"
command = ["uv", "run", "--frozen", "ruff", "check", "."]
on = ["push", "open_pr", "retag"]
when_files = ["pyproject.toml"]
timeout = 300

[[profiles.python-uv.gates]]
name = "test"
command = ["uv", "run", "--frozen", "pytest"]
on = ["open_pr"]
when_files = ["pyproject.toml"]
timeout = 1800
"""

_RUST_CARGO_PROFILE = """\
# Build output lives in the shared CARGO_TARGET_DIR, so nothing per-checkout
# needs reclaiming.

# Warm the registry before the agent starts (best-effort: offline or a stale
# lockfile must not block the session).
[[profiles.rust-cargo.workspace.bootstrap]]
name = "cargo-fetch"
command = ["cargo", "fetch", "--locked"]
when_files = ["Cargo.toml", "Cargo.lock"]
timeout = 600
best_effort = true

# Registry, build artifacts and toolchains are shared across agent slots (cargo
# and rustup lock them). The robomp image entrypoint provisions these dirs
# group-writable; outside Docker, create them yourself.
[[profiles.rust-cargo.workspace.shared_caches]]
name = "cargo"
path = "/data/cache/cargo"
env = "CARGO_HOME"

[[profiles.rust-cargo.workspace.shared_caches]]
name = "cargo-target"
path = "/data/cache/cargo-target"
env = "CARGO_TARGET_DIR"

[[profiles.rust-cargo.workspace.shared_caches]]
name = "rustup"
path = "/data/cache/rustup"
env = "RUSTUP_HOME"

# Pre-publish gates: `cargo fmt` output is amended into HEAD, clippy guards
# every push / PR / retag, and the test suite gates opening a PR.
[[profiles.rust-cargo.gates]]
name = "fmt"
command = ["cargo", "fmt", "--all"]
mutates = true
on = ["push", "open_pr", "retag"]
when_files = ["Cargo.toml"]
timeout = 300

[[profiles.rust-cargo.gates]]
name = "clippy"
command = ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"]
on = ["push", "open_pr", "retag"]
when_files = ["Cargo.toml"]
timeout = 1800

[[profiles.rust-cargo.gates]]
name = "test"
command = ["cargo", "test"]
on = ["open_pr"]
when_files = ["Cargo.toml"]
timeout = 3600
"""

_NODE_BUN_PROFILE = """\
[profiles.node-bun.workspace]
# Dependencies are reinstalled per workspace; reclaim them on release.
reclaim_dirs = ["node_modules"]

# Install dependencies before the agent starts (best-effort: a stale lockfile
# must not block the session).
[[profiles.node-bun.workspace.bootstrap]]
name = "bun-install"
command = ["bun", "install", "--frozen-lockfile"]
when_files = ["package.json"]
timeout = 600
best_effort = true

# Bun may chmod its cache root, so it must stay workspace-private.
[[profiles.node-bun.workspace.private_caches]]
name = "bun"
relpath = "bun"
env = "BUN_INSTALL_CACHE_DIR"

# Pre-publish gates run package.json scripts only when the repo defines them:
# `format` output is amended into HEAD, `lint` / `typecheck` guard every push /
# PR / retag, and `test` gates opening a PR.
[[profiles.node-bun.gates]]
name = "format"
command = ["bun", "run", "format"]
mutates = true
on = ["push", "open_pr", "retag"]
when_package_json_script = "format"
timeout = 300

[[profiles.node-bun.gates]]
name = "lint"
command = ["bun", "run", "lint"]
on = ["push", "open_pr", "retag"]
when_package_json_script = "lint"
timeout = 600

[[profiles.node-bun.gates]]
name = "typecheck"
command = ["bun", "run", "typecheck"]
on = ["push", "open_pr", "retag"]
when_package_json_script = "typecheck"
timeout = 600

[[profiles.node-bun.gates]]
name = "test"
command = ["bun", "run", "test"]
on = ["open_pr"]
when_package_json_script = "test"
timeout = 1800
"""

_GO_PROFILE = """\
# Module and build caches are per-workspace: the module cache is written
# read-only, which breaks sharing it across agent slot users.
[[profiles.go.workspace.private_caches]]
name = "go-mod"
relpath = "go-mod"
env = "GOMODCACHE"

[[profiles.go.workspace.private_caches]]
name = "go-build"
relpath = "go-build"
env = "GOCACHE"

# Download modules before the agent starts (best-effort).
[[profiles.go.workspace.bootstrap]]
name = "go-mod-download"
command = ["go", "mod", "download"]
when_files = ["go.mod"]
timeout = 600
best_effort = true

# Pre-publish gates: gofmt output is amended into HEAD, `go vet` guards every
# push / PR / retag, and the test suite gates opening a PR.
[[profiles.go.gates]]
name = "fmt"
command = ["gofmt", "-w", "."]
mutates = true
on = ["push", "open_pr", "retag"]
when_files = ["go.mod"]
timeout = 300

[[profiles.go.gates]]
name = "vet"
command = ["go", "vet", "./..."]
on = ["push", "open_pr", "retag"]
when_files = ["go.mod"]
timeout = 900

[[profiles.go.gates]]
name = "test"
command = ["go", "test", "./..."]
on = ["open_pr"]
when_files = ["go.mod"]
timeout = 1800
"""

_PROFILES: dict[str, str] = {
    "generic": _GENERIC_PROFILE,
    "python-uv": _PYTHON_UV_PROFILE,
    "rust-cargo": _RUST_CARGO_PROFILE,
    "node-bun": _NODE_BUN_PROFILE,
    "go": _GO_PROFILE,
}

# ---------------------------------------------------------------------------
# Dockerfile toolchain layers per stack
# ---------------------------------------------------------------------------

_DOCKER_LAYERS: dict[str, str] = {
    "generic": """\
# No toolchain preset. Install what your repo's bootstrap steps and gates need:
#
# RUN apt-get update \\
#     && apt-get install -y --no-install-recommends build-essential \\
#     && rm -rf /var/lib/apt/lists/*
""",
    "python-uv": """\
# uv (Python itself ships with the base image).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
""",
    "rust-cargo": """\
# Cargo/rustup homes mirror the profile's `workspace.shared_caches` under /data
# (provisioned by the entrypoint). Only the rustup launcher is baked in; the
# toolchain is fetched into RUSTUP_HOME on first use (honours rust-toolchain.toml).
ENV CARGO_HOME=/data/cache/cargo \\
    CARGO_TARGET_DIR=/data/cache/cargo-target \\
    RUSTUP_HOME=/data/cache/rustup \\
    PATH=/usr/local/cargo/bin:${PATH}

RUN apt-get update \\
    && apt-get install -y --no-install-recommends build-essential pkg-config libssl-dev \\
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://sh.rustup.rs -o /tmp/rustup-init.sh \\
    && CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup-bootstrap \\
       sh /tmp/rustup-init.sh -y --no-modify-path --default-toolchain none --profile minimal \\
    && rm -rf /tmp/rustup-init.sh /usr/local/rustup-bootstrap \\
    && /usr/local/cargo/bin/rustup --version
""",
    "node-bun": """\
# Bun, plus a `node` shim (last on PATH) so `#!/usr/bin/env node` bins work.
ARG BUN_VERSION=1.4.5
ENV BUN_INSTALL=/opt/bun \\
    PATH=/opt/bun/bin:${PATH}:/usr/local/bun-node-fallback-bin

RUN apt-get update \\
    && apt-get install -y --no-install-recommends unzip \\
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://bun.sh/install | bash -s "bun-v${BUN_VERSION}" \\
    && mkdir -p /usr/local/bun-node-fallback-bin \\
    && ln -sf /opt/bun/bin/bun /usr/local/bun-node-fallback-bin/node \\
    && /opt/bun/bin/bun --version

# Bun's hardlink/clonefile install backend breaks across the clone pool and the
# slot-owned workspaces; copy files instead.
RUN mkdir -p /srv/agent-home \\
    && printf '[install]\\nbackend = "copyfile"\\n' > /srv/agent-home/.bunfig.toml
""",
    "go": """\
# Go toolchain from the official image.
COPY --from=golang:1.24-bookworm /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:${PATH}
""",
}

# ---------------------------------------------------------------------------
# Prompt fragment starters (`prompts/fragments/<name>.md`)
# ---------------------------------------------------------------------------

_TRIAGE_RULES = """\
<!--
Repository-specific triage rules, appended to the agent's system prompt under
"Repository-specific rules". Keep it short and imperative; delete this file to
disable it. Replace the examples below with your project's conventions.
-->
- Read `CONTRIBUTING.md` and `AGENTS.md` (when present) before proposing a fix.
- Usage questions answered by existing docs or config → `question`; link the exact doc section.
- Feature requests that change default behaviour → `proposal`; never implement without maintainer sign-off.
"""

_PR_REVIEW_RUBRIC = """\
<!--
Repository-specific PR review rubric, appended to the PR review prompt. List
the conventions a reviewer should check and how violations affect ranking;
delete this file to disable it. Replace the examples below.
-->
- Every behaviour change ships with a test that fails without it.
- User-visible changes update the docs and the changelog.
- No unrelated refactors or formatting churn mixed into a fix.
"""


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def _render_config(
    *,
    repo: str,
    bot_login: str,
    author_email: str,
    author_name: str | None,
    stack: str,
    mode: str,
    with_docker: bool,
    with_prompts: bool,
) -> str:
    author_line = (
        f"git_author_name = {_q(author_name)}"
        if author_name
        else f'# git_author_name = "{bot_login.removesuffix("[bot]")}"'
    )
    if mode == "proxy":
        proxy_host = "gh-proxy" if with_docker else "127.0.0.1"
        github_mode = f"""\
# "proxy": every GitHub call goes through gh-proxy (`python -m robomp.proxy serve`),
# the only process that holds GITHUB_TOKEN. roboomp authenticates to it with
# ROBOMP_GH_PROXY_HMAC_KEY and must NOT see GITHUB_TOKEN itself.
mode = "proxy"
proxy_url = {_q(f"http://{proxy_host}:{_PROXY_PORT}")}"""
    else:
        github_mode = (
            '# "direct": roboomp talks to GitHub itself with GITHUB_TOKEN from .env.\n'
            '# Switch to "proxy" to keep the token in a separate gh-proxy process.\n'
            'mode = "direct"'
        )
    prompts_line = (
        '# Prompt overrides and fragments (prompts/fragments/<name>.md).\nprompts_dir = "./prompts"\n'
        if with_prompts
        else '# prompts_dir = "./prompts"   # template overrides + prompts/fragments/<name>.md\n'
    )
    return f"""\
# robomp configuration (generated by `robomp init`).
#
# Policy layering, lowest -> highest precedence:
#   top-level defaults <- env / .env <- [profiles.<name>] <- [repos."owner/repo"]
# Environment variables (ROBOMP_*) still override the global tables below.
# Secrets never go here: they live in .env (see .env.example).
#
# Validate with: robomp config check

[bot]
# GitHub account the bot acts as.
login = {_q(bot_login)}
# Commit identity for the bot's commits.
{author_line}
git_author_email = {_q(author_email)}
# Logins allowed to steer the bot from issue comments.
# maintainers = ["alice", "bob"]

[github]
{github_mode}
platform = "github"
api_url = "https://api.github.com"
web_url = "https://github.com"

[agent]
model = {_q(_DEFAULT_MODEL)}
thinking = "high"   # off | low | medium | high | xhigh | max
# provider = "anthropic"

# [runtime]
# max_concurrency = 8
# task_timeout_seconds = 2400

# ---------------------------------------------------------------------------
# Profile: reusable per-stack policy (bootstrap, caches, gates, labels).
# ---------------------------------------------------------------------------

{_PROFILES[stack]}
# Label taxonomy for triage, e.g.:
# [profiles.{stack}.triage]
# area_labels = ["api", "cli", "docs"]

# ---------------------------------------------------------------------------
# Repositories the bot serves (also the repo allowlist).
# ---------------------------------------------------------------------------

[repos.{_q(repo)}]
profile = {_q(stack)}
{prompts_line}"""


def _render_env(*, mode: str, with_docker: bool) -> str:
    if mode == "proxy":
        if with_docker:
            token = """\
# Personal access token for gh-proxy. docker-compose.yml hands it ONLY to the
# gh-proxy container; the robomp container never sees it.
GITHUB_TOKEN=
"""
        else:
            token = """\
# GITHUB_TOKEN belongs to the gh-proxy process only. Do NOT set it in this file:
# roboomp refuses to start in proxy mode when it can see the token. Export it
# in gh-proxy's own environment:
#   GITHUB_TOKEN=... ROBOMP_GH_PROXY_HMAC_KEY=... python -m robomp.proxy serve
"""
        access = f"""\
# --- GitHub access: proxy mode ---
{token}
# Shared HMAC key between roboomp and gh-proxy (e.g. `openssl rand -hex 32`).
ROBOMP_GH_PROXY_HMAC_KEY=
"""
    else:
        access = """\
# --- GitHub access: direct mode ---
# Personal access token (or app token) for the bot account: repo contents,
# issues and pull requests read/write.
GITHUB_TOKEN=
"""
    return f"""\
# roboomp secrets. Copy to .env and fill in: `cp .env.example .env`.
# Everything that is not a secret belongs in robomp.toml.

{access}
# --- Webhook ---
# Must match the secret configured on the repository webhook
# (e.g. `openssl rand -hex 32`).
GITHUB_WEBHOOK_SECRET=

# --- Optional ---
# Model provider keys, when the agent talks to providers directly.
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# Token for the dashboard's replay button (unset = replay disabled).
# ROBOMP_REPLAY_TOKEN=
"""


def _render_dockerfile(stack: str) -> str:
    return f"""\
# robomp image with the {stack} toolchain layered on top of the generic image.
# Build the base first, from a robomp checkout:
#     docker build -t robomp:latest .
FROM robomp:latest

USER root

{_DOCKER_LAYERS[stack]}"""


def _render_compose(*, mode: str, with_prompts: bool) -> str:
    config_mounts = "      - ./robomp.toml:/etc/robomp/robomp.toml:ro\n"
    if with_prompts:
        config_mounts += "      - ./prompts:/etc/robomp/prompts:ro\n"
    agent_home = """\
      # Agent config (models.yml, AGENTS.md, rules) is copied from this stage
      # dir into the agent HOME at boot, e.g.:
      # - ${HOME}/.omp/agent/models.yml:/srv/agent-home-stage/.omp/agent/models.yml:ro
"""
    common_env = """\
      ROBOMP_CONFIG: /etc/robomp/robomp.toml
      ROBOMP_WORKSPACE_ROOT: /data/workspaces
      ROBOMP_SQLITE_PATH: /data/robomp.sqlite
      ROBOMP_LOG_DIR: /data/logs
      GITHUB_WEBHOOK_SECRET: ${GITHUB_WEBHOOK_SECRET:?GITHUB_WEBHOOK_SECRET must be set in .env}
      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY:-}
      OPENAI_API_KEY: ${OPENAI_API_KEY:-}
      ROBOMP_REPLAY_TOKEN: ${ROBOMP_REPLAY_TOKEN:-}
"""
    header = """\
# robomp deployment (generated by `robomp init`).
#
#     cp .env.example .env    # fill in the secrets
#     docker compose run --rm robomp robomp config check
#     docker compose up -d
#
# `env_file:` is intentionally absent: compose reads .env only for `${VAR}`
# interpolation, and each service receives an explicit allowlist of variables.
"""
    if mode == "proxy":
        return f"""\
{header}
services:
  robomp:
    build: .
    image: robomp-local:latest
    restart: unless-stopped
    stop_grace_period: 30s
    environment:
{common_env}      # gh-proxy channel (proxy_url is set in robomp.toml). No GITHUB_TOKEN here.
      ROBOMP_GH_PROXY_HMAC_KEY: ${{ROBOMP_GH_PROXY_HMAC_KEY:?ROBOMP_GH_PROXY_HMAC_KEY must be set in .env}}
    depends_on:
      - gh-proxy
    networks:
      - default
      - robomp_internal
    volumes:
{config_mounts}      - robomp_data:/data
{agent_home}    ports:
      - "8080:8080"

  # The only container holding GITHUB_TOKEN; reachable from robomp over the
  # internal network only (no host port). Needs no toolchain: base image.
  gh-proxy:
    image: robomp:latest
    restart: unless-stopped
    command: ["python", "-m", "robomp.proxy", "serve"]
    environment:
      GITHUB_TOKEN: ${{GITHUB_TOKEN:?GITHUB_TOKEN must be set in .env}}
      ROBOMP_GH_PROXY_HMAC_KEY: ${{ROBOMP_GH_PROXY_HMAC_KEY:?ROBOMP_GH_PROXY_HMAC_KEY must be set in .env}}
      ROBOMP_GH_PROXY_BIND_HOST: 0.0.0.0
      ROBOMP_GH_PROXY_BIND_PORT: {_PROXY_PORT}
      ROBOMP_WORKSPACE_ROOT: /data/workspaces
      ROBOMP_LOG_DIR: /data/logs
    networks:
      - default
      - robomp_internal
    volumes:
      - robomp_data:/data

networks:
  default: {{}}
  # robomp <-> gh-proxy only: no egress, no ingress from outside the project.
  robomp_internal:
    internal: true

volumes:
  robomp_data: {{}}
"""
    return f"""\
{header}#
# Direct mode: roboomp holds GITHUB_TOKEN itself. To isolate the token in a
# gh-proxy container instead, re-run `robomp init --mode proxy --with-docker`.

services:
  robomp:
    build: .
    image: robomp-local:latest
    restart: unless-stopped
    stop_grace_period: 30s
    environment:
{common_env}      GITHUB_TOKEN: ${{GITHUB_TOKEN:?GITHUB_TOKEN must be set in .env}}
    volumes:
{config_mounts}      - robomp_data:/data
{agent_home}    ports:
      - "8080:8080"

volumes:
  robomp_data: {{}}
"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _validate(*, repo: str, bot_login: str, author_email: str, author_name: str | None, stack: str, mode: str) -> None:
    if not _REPO_RE.match(repo) or any(part in {".", ".."} for part in repo.split("/")):
        raise ValueError(f"repo must look like 'owner/repo', got {repo!r}")
    if not _LOGIN_RE.match(bot_login):
        raise ValueError(f"bot login must be a GitHub login (letters, digits, '-'), got {bot_login!r}")
    if not _EMAIL_RE.match(author_email) or _CONTROL_RE.search(author_email):
        raise ValueError(f"author email must look like 'name@example.com', got {author_email!r}")
    if author_name is not None and (not author_name.strip() or _CONTROL_RE.search(author_name)):
        raise ValueError(f"author name must be a non-empty single line, got {author_name!r}")
    if stack not in STACK_PRESETS:
        raise ValueError(f"unknown stack {stack!r} (choose from: {', '.join(STACK_PRESETS)})")
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r} (choose from: {', '.join(MODES)})")


def scaffold_project(
    *,
    target_dir: Path,
    repo: str,
    bot_login: str,
    author_email: str,
    author_name: str | None = None,
    stack: str = "generic",
    mode: Literal["direct", "proxy"] = "direct",
    with_docker: bool = False,
    with_prompts: bool = False,
    force: bool = False,
) -> list[Path]:
    """Write the scaffold into `target_dir` and return the written paths.

    Raises `ValueError` on invalid inputs and `FileExistsError` (before
    writing anything) when a target file exists and `force` is false.
    """
    _validate(
        repo=repo, bot_login=bot_login, author_email=author_email, author_name=author_name, stack=stack, mode=mode
    )
    bot_login = bot_login.removeprefix("@")
    files: dict[Path, str] = {
        target_dir / "robomp.toml": _render_config(
            repo=repo,
            bot_login=bot_login,
            author_email=author_email,
            author_name=author_name.strip() if author_name else None,
            stack=stack,
            mode=mode,
            with_docker=with_docker,
            with_prompts=with_prompts,
        ),
        target_dir / ".env.example": _render_env(mode=mode, with_docker=with_docker),
    }
    if with_prompts:
        fragments = target_dir / "prompts" / "fragments"
        files[fragments / "triage_rules.md"] = _TRIAGE_RULES
        files[fragments / "pr_review_rubric.md"] = _PR_REVIEW_RUBRIC
    if with_docker:
        files[target_dir / "Dockerfile"] = _render_dockerfile(stack)
        files[target_dir / "docker-compose.yml"] = _render_compose(mode=mode, with_prompts=with_prompts)

    for path in files:
        if path.is_dir() or (path.exists() and not force):
            raise FileExistsError(f"{path} already exists (use --force to overwrite)")

    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return list(files)


__all__ = ["MODES", "STACK_PRESETS", "scaffold_project"]
