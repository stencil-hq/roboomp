"""`robomp init`: scaffold a ready-to-check robomp project directory.

Writes `robomp.toml` (bot identity, forge access mode, agent defaults, a
`[gateway]` (real or a commented template), one stack profile per distinct
stack layered on a `builtin:<stack>` preset, and one entry per repo), a
secrets-only `.env.example`, optionally a filled-in `.env` (mode 0600),
starter prompt fragments, and a `docker-compose.yml` that runs the prebuilt
robomp image with the config mounted at `/config` (no Dockerfile). Nothing
is written when any target file already exists unless `force=True`.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

STACK_PRESETS: tuple[str, ...] = ("generic", "python-uv", "rust-cargo", "node-bun", "go")
MODES: tuple[str, ...] = ("direct", "proxy")

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LOGIN_RE = re.compile(r"^@?[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")
_EMAIL_RE = re.compile(r"^[^@\s\"\\]+@[^@\s\"\\]+\.[^@\s\"\\]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]+$")
_BARE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./+=:@,-]*$")
_URL_RE = re.compile(r"^https?://[^/\s]+\S*$")

DEFAULT_MODEL = "anthropic/claude-opus-5-5"
GATEWAY_TYPES: tuple[str, ...] = ("omp-gateway", "openai-compat", "anthropic-compat")
_DEFAULT_GATEWAY_TOKEN_ENV = "ROBOMP_GATEWAY_TOKEN"
_PROXY_PORT = 8081
_IMAGE = "ghcr.io/stencil-hq/roboomp"
# Stacks whose builds commonly compile native code get the `dev` image (C
# toolchain + -dev headers); everything else runs on the slimmer `latest`.
_DEV_IMAGE_STACKS = frozenset({"rust-cargo"})


@dataclass(slots=True, frozen=True)
class GatewaySpec:
    """`[gateway]` the scaffold renders uncommented."""

    type: str
    url: str
    token_env: str | None = _DEFAULT_GATEWAY_TOKEN_ENV


@dataclass(slots=True, frozen=True)
class ProjectSpec:
    """Everything `scaffold_project` renders."""

    repos: Mapping[str, str]  # "owner/repo" -> stack preset, declaration order kept
    bot_login: str
    author_email: str
    author_name: str | None = None
    maintainers: tuple[str, ...] = ()
    mode: Literal["direct", "proxy"] = "direct"
    model: str = DEFAULT_MODEL
    provider: str | None = None
    gateway: GatewaySpec | None = None
    with_docker: bool = False
    with_prompts: bool = False

    @property
    def stacks(self) -> list[str]:
        """Distinct stacks in first-seen order."""
        return list(dict.fromkeys(self.repos.values()))


def _q(value: str) -> str:
    """TOML basic string (JSON string escapes are a subset TOML accepts)."""
    return json.dumps(value, ensure_ascii=False)


def _image_for(stacks: list[str]) -> str:
    return f"{_IMAGE}:{'dev' if any(stack in _DEV_IMAGE_STACKS for stack in stacks) else 'latest'}"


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


def _render_gateway(gateway: GatewaySpec | None) -> str:
    if gateway is None:
        return _GATEWAY_TEMPLATE
    token_line = (
        f"token_env = {_q(gateway.token_env)}   # forwarded to agents by name; set it in .env\n"
        if gateway.token_env
        else ""
    )
    return f"""\
# ---------------------------------------------------------------------------
# Model gateway: rendered into omp's models.yml at boot (`robomp provision`).
# Agents reach models through it instead of calling providers directly.
# ---------------------------------------------------------------------------

[gateway]
type = {_q(gateway.type)}
url = {_q(gateway.url)}
{token_line}"""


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


def _render_config(spec: ProjectSpec) -> str:
    bot_login = spec.bot_login
    author_line = (
        f"git_author_name = {_q(spec.author_name)}"
        if spec.author_name
        else f'# git_author_name = "{bot_login.removesuffix("[bot]")}"'
    )
    if spec.mode == "proxy":
        proxy_host = "gh-proxy" if spec.with_docker else "127.0.0.1"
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
    maintainers_line = (
        f"maintainers = [{', '.join(_q(login) for login in spec.maintainers)}]"
        if spec.maintainers
        else '# maintainers = ["alice", "bob"]'
    )
    provider_line = f"provider = {_q(spec.provider)}" if spec.provider else '# provider = "anthropic"'
    prompts_line = (
        '# Prompt overrides and fragments (prompts/fragments/<name>.md).\nprompts_dir = "./prompts"\n'
        if spec.with_prompts
        else '# prompts_dir = "./prompts"   # template overrides + prompts/fragments/<name>.md\n'
    )
    stacks = spec.stacks
    profiles = "\n".join(_render_profile(stack) for stack in stacks)
    repos = "\n".join(
        f"[repos.{_q(repo)}]\nprofile = {_q(stack)}\n{prompts_line}" for repo, stack in spec.repos.items()
    )
    return f"""\
# roboomp configuration (generated by roboomp).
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
git_author_email = {_q(spec.author_email)}
# Logins allowed to steer the bot from issue comments.
{maintainers_line}

[github]
{github_mode}
platform = "github"
api_url = "https://api.github.com"
web_url = "https://github.com"

[agent]
model = {_q(spec.model)}
thinking = "high"   # off | low | medium | high | xhigh | max
{provider_line}

# [runtime]
# max_concurrency = 8
# task_timeout_seconds = 2400

{_render_gateway(spec.gateway)}
# ---------------------------------------------------------------------------
# Profiles: reusable per-stack policy (toolchains, bootstrap, caches, gates, labels).
# ---------------------------------------------------------------------------

{profiles}
# Label taxonomy for triage (create the labels with `robomp labels sync`), e.g.:
# [profiles.{stacks[0]}.triage]
# area_labels = ["api", "cli", "docs"]

# ---------------------------------------------------------------------------
# Repositories the bot serves (also the repo allowlist).
# ---------------------------------------------------------------------------

{repos}"""


def _render_env(*, mode: str, with_docker: bool, gateway_token_env: str | None) -> str:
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
    if gateway_token_env:
        gateway = f"""\
# --- Model gateway ---
# Token for the model gateway ([gateway].token_env in robomp.toml).
{gateway_token_env}=

"""
        optional_gateway = ""
    else:
        gateway = ""
        optional_gateway = """\
# Token for the model gateway, when robomp.toml sets [gateway].token_env.
# ROBOMP_GATEWAY_TOKEN=
"""
    return f"""\
# roboomp secrets. Copy to .env and fill in: `cp .env.example .env`.
# Everything that is not a secret belongs in robomp.toml.

{access}
# --- Webhook ---
# Must match the secret configured on the repository webhook
# (e.g. `openssl rand -hex 32`).
GITHUB_WEBHOOK_SECRET=

{gateway}# --- Optional ---
{optional_gateway}# Model provider keys, when the agent talks to providers directly.
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# Optional lock on the operator console (e.g. `openssl rand -hex 32`). Required
# outside Docker, where no firewall keeps agents off the console.
# ROBOMP_REPLAY_TOKEN=
"""


def _render_compose(*, stacks: list[str], mode: str, with_prompts: bool, gateway_token_env: str | None) -> str:
    image = _image_for(stacks)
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
    if gateway_token_env and gateway_token_env != _DEFAULT_GATEWAY_TOKEN_ENV:
        common_env += f"      {gateway_token_env}: ${{{gateway_token_env}:-}}\n"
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
# roboomp deployment (generated by roboomp). No Dockerfile: the prebuilt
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
    # The entrypoint blocks agents from private addresses, then drops this.
    cap_add: [NET_ADMIN]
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
    # The entrypoint blocks agents from private addresses, then drops this.
    cap_add: [NET_ADMIN]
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


def _validate_repo(repo: str, stack: str) -> None:
    if not _REPO_RE.match(repo) or any(part in {".", ".."} for part in repo.split("/")):
        raise ValueError(f"repo must look like 'owner/repo', got {repo!r}")
    if stack not in STACK_PRESETS:
        raise ValueError(f"unknown stack {stack!r} (choose from: {', '.join(STACK_PRESETS)})")


def _validate_login(what: str, login: str) -> None:
    if not _LOGIN_RE.match(login):
        raise ValueError(f"{what} must be a GitHub login (letters, digits, '-'), got {login!r}")


def _validate_token(what: str, value: str) -> None:
    if not _TOKEN_RE.match(value):
        raise ValueError(f"{what} must be non-empty without whitespace or control characters, got {value!r}")


def _validate(spec: ProjectSpec) -> None:
    if not spec.repos:
        raise ValueError("at least one repo is required")
    for repo, stack in spec.repos.items():
        _validate_repo(repo, stack)
    _validate_login("bot login", spec.bot_login)
    for login in spec.maintainers:
        _validate_login("maintainer", login)
    if not _EMAIL_RE.match(spec.author_email) or _CONTROL_RE.search(spec.author_email):
        raise ValueError(f"author email must look like 'name@example.com', got {spec.author_email!r}")
    if spec.author_name is not None and (not spec.author_name.strip() or _CONTROL_RE.search(spec.author_name)):
        raise ValueError(f"author name must be a non-empty single line, got {spec.author_name!r}")
    if spec.mode not in MODES:
        raise ValueError(f"unknown mode {spec.mode!r} (choose from: {', '.join(MODES)})")
    _validate_token("model", spec.model)
    if spec.provider is not None:
        _validate_token("provider", spec.provider)
    gateway = spec.gateway
    if gateway is not None:
        if gateway.type not in GATEWAY_TYPES:
            raise ValueError(f"unknown gateway type {gateway.type!r} (choose from: {', '.join(GATEWAY_TYPES)})")
        if not _URL_RE.match(gateway.url):
            raise ValueError(f"gateway url must be http(s)://host..., got {gateway.url!r}")
        if gateway.token_env is not None and not _ENV_NAME_RE.match(gateway.token_env):
            raise ValueError(f"gateway token_env must match {_ENV_NAME_RE.pattern}, got {gateway.token_env!r}")


def _env_value(key: str, value: str) -> str:
    if _BARE_ENV_VALUE_RE.match(value):
        return value
    if "'" in value or _CONTROL_RE.search(value):
        raise ValueError(f"value for {key} must not contain quotes, newlines or control characters")
    return f"'{value}'"


def _render_dotenv(template: str, env: Mapping[str, str]) -> str:
    """`.env.example` with the `KEY=` / `# KEY=` lines for keys in `env` filled in."""
    rendered = {}
    for key, value in env.items():
        if not _ENV_NAME_RE.match(key):
            raise ValueError(f"env name must match {_ENV_NAME_RE.pattern}, got {key!r}")
        rendered[key] = _env_value(key, value)
    seen: set[str] = set()
    lines = []
    for line in template.splitlines():
        key = line.removeprefix("# ").removesuffix("=")
        if line.endswith("=") and key in rendered and _ENV_NAME_RE.match(key):
            line = f"{key}={rendered[key]}"
            seen.add(key)
        lines.append(line)
    extra = [f"{key}={value}" for key, value in rendered.items() if key not in seen]
    if extra:
        lines += ["", "# --- Additional ---", *extra]
    return "\n".join(lines) + "\n"


def scaffold_project(
    spec: ProjectSpec,
    *,
    target_dir: Path,
    env: Mapping[str, str] | None = None,
    force: bool = False,
) -> list[Path]:
    """Write the scaffold into `target_dir` and return the written paths.

    `env` additionally writes `.env` (mode 0600): `.env.example` with those
    keys filled in, unknown keys appended. Raises `ValueError` on invalid
    inputs and `FileExistsError` (before writing anything) when a target file
    exists and `force` is false.
    """
    spec = replace(
        spec,
        repos=dict(spec.repos),
        bot_login=spec.bot_login.removeprefix("@"),
        author_name=spec.author_name.strip() if spec.author_name is not None else None,
        maintainers=tuple(login.removeprefix("@") for login in spec.maintainers),
    )
    _validate(spec)
    token_env = spec.gateway.token_env if spec.gateway else None
    env_example = _render_env(mode=spec.mode, with_docker=spec.with_docker, gateway_token_env=token_env)
    files: dict[Path, str] = {
        target_dir / "robomp.toml": _render_config(spec),
        target_dir / ".env.example": env_example,
    }
    secret = target_dir / ".env"
    if env is not None:
        files[secret] = _render_dotenv(env_example, env)
    if spec.with_prompts:
        fragments = target_dir / "prompts" / "fragments"
        files[fragments / "philosophy.md"] = _PHILOSOPHY
        files[fragments / "triage_rules.md"] = _TRIAGE_RULES
        files[fragments / "pr_review_rubric.md"] = _PR_REVIEW_RUBRIC
    if spec.with_docker:
        files[target_dir / "docker-compose.yml"] = _render_compose(
            stacks=spec.stacks, mode=spec.mode, with_prompts=spec.with_prompts, gateway_token_env=token_env
        )

    for path in files:
        if path.is_dir() or (path.exists() and not force):
            raise FileExistsError(f"{path} already exists (use --force to overwrite)")

    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path == secret:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        else:
            path.write_text(content, encoding="utf-8")
    return list(files)


__all__ = [
    "DEFAULT_MODEL",
    "GATEWAY_TYPES",
    "MODES",
    "STACK_PRESETS",
    "GatewaySpec",
    "ProjectSpec",
    "scaffold_project",
]
