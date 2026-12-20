"""`robomp init`: scaffold a ready-to-check robomp project directory.

Writes `robomp.toml` (bot identity, forge access mode, agent defaults, a
commented `[gateway]` template, one stack profile layered on a
`builtin:<stack>` preset, and one repo entry), a secrets-only `.env.example`,
and optionally starter prompt fragments plus a `docker-compose.yml` that runs
the prebuilt robomp image with the config mounted at `/config` (no
Dockerfile). Nothing is written when any target file already exists unless
`force=True`.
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
_IMAGE = "ghcr.io/stencil-hq/roboomp"
# Stacks whose builds commonly compile native code get the `dev` image (C
# toolchain + -dev headers); everything else runs on the slimmer `latest`.
_DEV_IMAGE_STACKS = frozenset({"rust-cargo"})


def _q(value: str) -> str:
    """TOML basic string (JSON string escapes are a subset TOML accepts)."""
    return json.dumps(value, ensure_ascii=False)


def _image_for(stack: str) -> str:
    return f"{_IMAGE}:{'dev' if stack in _DEV_IMAGE_STACKS else 'latest'}"


# ---------------------------------------------------------------------------
# Stack profiles (`[profiles.<stack>]`)
# ---------------------------------------------------------------------------

_GENERIC_PROFILE = """\
[profiles.generic]
# No toolchain preset: the agent works on a plain checkout. Start from a
# preset with `extends = "builtin:<stack>"` (python-uv, rust-cargo, node-bun,
# go), or add setup steps and pre-publish gates for your project, e.g.:
#
# [profiles.generic.toolchains]
# tools = { node = "22" }   # mise tools, installed by `robomp provision`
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

# What each `builtin:<stack>` preset supplies, for the generated comment.
_PRESET_SUMMARIES: dict[str, str] = {
    "python-uv": """\
# uv (installed by `robomp provision`), a `uv sync --frozen` bootstrap, `.venv`
# reclaim, a shared UV_CACHE_DIR, and the `ruff format` (amended into HEAD) /
# `ruff check` (every push / PR / retag) / `pytest` (opening a PR) gates.""",
    "rust-cargo": """\
# the rustup launcher (the toolchain is fetched on first use, honouring
# rust-toolchain.toml), cargo registry / target / rustup caches shared across
# agent slots, and the `cargo fmt` (amended into HEAD) / `cargo clippy`
# (every push / PR / retag) / `cargo test` (opening a PR) gates.""",
    "node-bun": """\
# Bun (with a `node` fallback shim), a copyfile `.bunfig.toml` for agent slots,
# `bun install --frozen-lockfile --ignore-scripts`, `node_modules` reclaim, a
# workspace-private Bun cache, and the `bun run fix` (amended into HEAD) /
# `check` (every push / PR / retag) / `test` (opening a PR) gates, each only
# when package.json defines the script.""",
    "go": """\
# Go (installed by `robomp provision`), shared GOMODCACHE / GOCACHE, and the
# `gofmt -w` (amended into HEAD) / `go vet` (every push / PR / retag) /
# `go test` (opening a PR) gates.""",
}


def _render_profile(stack: str) -> str:
    if stack == "generic":
        return _GENERIC_PROFILE
    return f"""\
# `builtin:{stack}` supplies
{_PRESET_SUMMARIES[stack]}
[profiles.{stack}]
extends = "builtin:{stack}"

# Layer project extras on the preset. Tables (`toolchains`, `workspace`, `env`,
# ...) deep-merge key by key; a list you set (`gates`, `workspace.bootstrap`,
# `artifact_caches`, ...) replaces the preset's list wholesale, e.g.:
#
# [profiles.{stack}.workspace]
# env = {{ EXAMPLE_FLAG = "1" }}
"""


_GATEWAY_TEMPLATE = """\
# ---------------------------------------------------------------------------
# Model gateway: rendered into omp's models.yml at boot (`robomp provision`).
# Without it, agents call providers directly (ANTHROPIC_API_KEY, ... in .env).
# ---------------------------------------------------------------------------

# [gateway]
# type = "omp-gateway"   # omp-gateway | openai-compat | anthropic-compat | omp-broker | models-file
# url = "http://host.docker.internal:4000"
# token_env = "ROBOMP_GATEWAY_TOKEN"   # forwarded to agents by name; set it in .env
"""

# ---------------------------------------------------------------------------
# Prompt fragment starters (`prompts/fragments/<name>.md`)
# ---------------------------------------------------------------------------

_PHILOSOPHY = """\
<!--
Project design philosophy and things to avoid, injected into BOTH the issue
triage/fix prompt and the PR review prompt under "Repository philosophy &
things to avoid". Keep it short and imperative; delete this file to disable
it. Replace the examples below with your project's principles.
-->
- Fix the root cause with the smallest change that does it; no speculative abstractions.
- Clean cutovers: delete obsolete code in the same change instead of adding compatibility shims.
- Never change default behaviour without explicit maintainer sign-off.
"""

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
#   top-level defaults <- env / .env <- [profiles.<name>] (and what it extends)
#   <- [repos."owner/repo"]
# Environment variables (ROBOMP_*) still override the global tables below.
# Secrets never go here: they live in .env (see .env.example).
#
# Validate with: robomp config check   (`robomp doctor` checks the toolchains)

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

{_GATEWAY_TEMPLATE}
# ---------------------------------------------------------------------------
# Profile: reusable per-stack policy (toolchains, bootstrap, caches, gates, labels).
# ---------------------------------------------------------------------------

{_render_profile(stack)}
# Label taxonomy for triage (create the labels with `robomp labels sync`), e.g.:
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
# Token for the model gateway, when robomp.toml sets [gateway].token_env.
# ROBOMP_GATEWAY_TOKEN=
# Model provider keys, when the agent talks to providers directly.
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# Token for the dashboard's replay button (unset = replay disabled).
# ROBOMP_REPLAY_TOKEN=
"""


def _render_compose(*, stack: str, mode: str, with_prompts: bool) -> str:
    image = _image_for(stack)
    # Config files only, never `.`: .env sits next to them and must not become
    # readable inside the containers.
    config_mounts = "      - ./robomp.toml:/config/robomp.toml:ro\n"
    if with_prompts:
        config_mounts += "      - ./prompts:/config/prompts:ro\n"
    common_env = """\
      GITHUB_WEBHOOK_SECRET: ${GITHUB_WEBHOOK_SECRET:?GITHUB_WEBHOOK_SECRET must be set in .env}
      ROBOMP_GATEWAY_TOKEN: ${ROBOMP_GATEWAY_TOKEN:-}
      ANTHROPIC_API_KEY: ${ANTHROPIC_API_KEY:-}
      OPENAI_API_KEY: ${OPENAI_API_KEY:-}
      ROBOMP_REPLAY_TOKEN: ${ROBOMP_REPLAY_TOKEN:-}
"""
    robomp_tail = """\
    # Lets a [gateway] on the Docker host be reached as http://host.docker.internal:<port>.
    extra_hosts:
      - "host.docker.internal:host-gateway"
    ports:
      - "8080:8080"
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8080/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3
      # First boot installs the profile's toolchains before serving.
      start_period: 10m
"""
    header = f"""\
# robomp deployment (generated by `robomp init`). No Dockerfile: the prebuilt
# image ({image}) provisions the toolchains declared in robomp.toml at boot,
# which is auto-discovered at /config/robomp.toml.
#
#     cp .env.example .env    # fill in the secrets
#     docker compose run --rm robomp robomp config check
#     docker compose up -d
#
# Need extra system packages? Build `FROM {image}`, add your
# `RUN apt-get install ...`, and swap `image:` below for `build: .`.
#
# `env_file:` is intentionally absent: compose reads .env only for `${{VAR}}`
# interpolation, and each service receives an explicit allowlist of variables.
"""
    if mode == "proxy":
        return f"""\
{header}
services:
  robomp:
    image: {image}
    restart: unless-stopped
    stop_grace_period: 30s
    environment:
{common_env}      # gh-proxy channel (proxy_url is set in robomp.toml). No GITHUB_TOKEN here.
      ROBOMP_GH_PROXY_HMAC_KEY: ${{ROBOMP_GH_PROXY_HMAC_KEY:?ROBOMP_GH_PROXY_HMAC_KEY must be set in .env}}
    depends_on:
      gh-proxy:
        condition: service_healthy
    networks:
      - default
      - robomp_internal
    volumes:
      - robomp_data:/data
{config_mounts}{robomp_tail}
  # The only container holding GITHUB_TOKEN; reachable from robomp over the
  # internal network only (no host port). Needs no toolchain: base image.
  gh-proxy:
    image: {_IMAGE}:latest
    restart: unless-stopped
    command: ["python", "-m", "robomp.proxy", "serve"]
    environment:
      GITHUB_TOKEN: ${{GITHUB_TOKEN:?GITHUB_TOKEN must be set in .env}}
      ROBOMP_GH_PROXY_HMAC_KEY: ${{ROBOMP_GH_PROXY_HMAC_KEY:?ROBOMP_GH_PROXY_HMAC_KEY must be set in .env}}
      ROBOMP_GH_PROXY_BIND_HOST: 0.0.0.0
      ROBOMP_GH_PROXY_BIND_PORT: {_PROXY_PORT}
    networks:
      - default
      - robomp_internal
    volumes:
      - robomp_data:/data
      # Forge URLs and the repo allowlist come from the same robomp.toml.
      - ./robomp.toml:/config/robomp.toml:ro
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:{_PROXY_PORT}/healthz"]
      interval: 15s
      timeout: 5s
      retries: 3
      start_period: 20s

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
    image: {image}
    restart: unless-stopped
    stop_grace_period: 30s
    environment:
{common_env}      GITHUB_TOKEN: ${{GITHUB_TOKEN:?GITHUB_TOKEN must be set in .env}}
    volumes:
      - robomp_data:/data
{config_mounts}{robomp_tail}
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
        files[fragments / "philosophy.md"] = _PHILOSOPHY
        files[fragments / "triage_rules.md"] = _TRIAGE_RULES
        files[fragments / "pr_review_rubric.md"] = _PR_REVIEW_RUBRIC
    if with_docker:
        files[target_dir / "docker-compose.yml"] = _render_compose(stack=stack, mode=mode, with_prompts=with_prompts)

    for path in files:
        if path.is_dir() or (path.exists() and not force):
            raise FileExistsError(f"{path} already exists (use --force to overwrite)")

    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return list(files)


__all__ = ["MODES", "STACK_PRESETS", "scaffold_project"]
