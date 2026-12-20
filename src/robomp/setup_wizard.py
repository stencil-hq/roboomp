"""`robomp setup`: guided first install for operators without a robomp.toml.

Asks for the bot account's GitHub token, the repositories to serve, how robomp
will run and how agents reach a model. Derives the commit identity from the
token, accepts the bot's pending collaborator invitations, checks write access
and detects each repo's stack from its root files, verifies the model key or
gateway, generates the webhook / replay / gh-proxy secrets, and writes the
project through `init_cmd.scaffold_project` (robomp.toml, a filled 0600
`.env`, `.env.example`, optional compose file and prompt fragments). It then
creates the triage labels and repository webhooks and can start the compose
stack.

Prompts are plain click prompts, so `click.testing.CliRunner` drives the whole
flow; every network call goes through the optional httpx `transport`.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import subprocess
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import click
import httpx

from robomp.doctor import probe_gateway
from robomp.github_client import GitHubClient, GitHubError, RepoAccess, UserInfo
from robomp.init_cmd import DEFAULT_MODEL, GATEWAY_TYPES, STACK_PRESETS, GatewaySpec, ProjectSpec, scaffold_project
from robomp.labels_sync import sync_repo_labels
from robomp.repo_config import GatewayConfig, load_file_config

WEBHOOK_PATH = "/webhook/github"
WEBHOOK_EVENTS: tuple[str, ...] = (
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "workflow_run",
)
"""The events robomp consumes; `ensure_webhook` subscribes exactly these."""

# Root entries that identify a preset, strongest first. A bare package.json is
# not node-bun: the preset installs with `bun install --frozen-lockfile`.
_STACK_MARKERS: tuple[tuple[str, frozenset[str]], ...] = (
    ("node-bun", frozenset({"bun.lock", "bun.lockb"})),
    ("rust-cargo", frozenset({"Cargo.toml"})),
    ("go", frozenset({"go.mod"})),
    ("python-uv", frozenset({"uv.lock", "pyproject.toml"})),
)
_MARKER_FILES: frozenset[str] = frozenset().union(*(markers for _, markers in _STACK_MARKERS))


@dataclass(frozen=True, slots=True)
class _Provider:
    env: str
    model: str
    models_url: str


_PROVIDERS: dict[str, _Provider] = {
    "anthropic": _Provider("ANTHROPIC_API_KEY", DEFAULT_MODEL, "https://api.anthropic.com/v1/models"),
    "openai": _Provider("OPENAI_API_KEY", "openai/gpt-5.5", "https://api.openai.com/v1/models"),
}
_GATEWAY_TOKEN_ENV = "ROBOMP_GATEWAY_TOKEN"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HTTP_TIMEOUT = httpx.Timeout(15.0, connect=10.0)
_SCAFFOLD_FILES = ("robomp.toml", ".env", ".env.example", "docker-compose.yml")


def detect_stacks(root_files: Collection[str]) -> tuple[str, ...]:
    """Presets whose marker files sit at the repo root, strongest first (empty: none matched)."""
    names = set(root_files)
    return tuple(stack for stack, markers in _STACK_MARKERS if names & markers)


def parse_repo(text: str) -> str | None:
    """`owner/repo` from `owner/repo` or a github.com web / clone URL; None when it is neither."""
    value = text.strip().removesuffix("/").removesuffix(".git")
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:", "github.com/"):
        if value.startswith(prefix):
            value = value.removeprefix(prefix)
            break
    parts = value.split("/")
    if len(parts) != 2 or any(not _NAME_RE.match(part) or part in {".", ".."} for part in parts):
        return None
    return value


def webhook_url(public_url: str) -> str:
    """Delivery URL for a robomp reachable at `public_url`: `/webhook/github` appended once.

    Raises `ValueError` unless `public_url` is an http(s) URL with a host.
    """
    url = public_url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or any(ch.isspace() for ch in url):
        raise ValueError(f"expected an http(s) URL such as https://robomp.example.com, got {public_url!r}")
    return url if parts.path.endswith(WEBHOOK_PATH) else url + WEBHOOK_PATH


def container_url(url: str) -> str:
    """`url` as seen from inside the robomp container: loopback hosts become `host.docker.internal`."""
    parts = urlsplit(url)
    if parts.hostname not in _LOOPBACK_HOSTS:
        return url
    netloc = "host.docker.internal" + (f":{parts.port}" if parts.port is not None else "")
    return urlunsplit(parts._replace(netloc=netloc))


def generate_secrets(*, proxy: bool) -> dict[str, str]:
    """Fresh webhook and dashboard-replay secrets, plus the gh-proxy HMAC key in proxy mode."""
    out = {"GITHUB_WEBHOOK_SECRET": secrets.token_hex(32), "ROBOMP_REPLAY_TOKEN": secrets.token_hex(32)}
    if proxy:
        out["ROBOMP_GH_PROXY_HMAC_KEY"] = secrets.token_hex(32)
    return out


async def ensure_webhook(client: GitHubClient, repo: str, *, url: str, secret: str) -> Literal["created", "updated"]:
    """Point one JSON webhook on `repo` at `url`; a hook already delivering there is reconfigured, never duplicated."""
    existing = next((hook for hook in await client.list_hooks(repo) if hook.url == url), None)
    await client.upsert_hook(
        repo, url=url, secret=secret, events=WEBHOOK_EVENTS, hook_id=None if existing is None else existing.id
    )
    return "created" if existing is None else "updated"


async def check_provider_key(
    provider: str, key: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> str | None:
    """None when `provider` ("anthropic" / "openai") lists models for `key`, else why not."""
    spec = _PROVIDERS[provider]
    headers = (
        {"x-api-key": key, "anthropic-version": "2023-06-01"}
        if provider == "anthropic"
        else {"Authorization": f"Bearer {key}"}
    )
    try:
        async with httpx.AsyncClient(transport=transport, timeout=_HTTP_TIMEOUT) as client:
            response = await client.get(spec.models_url, headers=headers)
    except httpx.HTTPError as exc:
        return f"GET {spec.models_url} failed: {exc.__class__.__name__}: {exc}"
    if response.is_success:
        return None
    if response.status_code in (401, 403):
        return f"key rejected (HTTP {response.status_code})"
    return f"GET {spec.models_url} -> HTTP {response.status_code}"


async def check_gateway(
    gateway: GatewaySpec, token: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> list[str]:
    """What `doctor --online` would flag for `gateway` with `token` (empty: reachable, token accepted)."""
    config = GatewayConfig.model_validate({"type": gateway.type, "url": gateway.url, "token_env": gateway.token_env})
    env = {gateway.token_env: token} if gateway.token_env is not None and token else {}
    async with httpx.AsyncClient(transport=transport, timeout=_HTTP_TIMEOUT) as client:
        # Every GATEWAY_TYPES type requires a url, so validation guarantees one.
        results = await probe_gateway(client, config, str(config.url), env)
    return [f"{result.name}: {result.detail}" for result in results if result.status != "ok"]


# ---------------------------------------------------------------------------
# Interactive flow
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ModelAccess:
    model: str
    gateway: GatewaySpec | None
    env: dict[str, str]


def _step(number: int, title: str) -> None:
    click.echo()
    click.secho(f"[{number}/6] {title}", bold=True)


def _warn(message: str) -> None:
    click.secho(f"  ! {message}", fg="yellow")


def _error(message: str) -> None:
    click.secho(f"  x {message}", fg="red")


def _env_or_prompt(name: str, label: str) -> str:
    """`name` from the environment when the operator accepts it, else a hidden prompt."""
    current = os.environ.get(name, "").strip()
    if current and click.confirm(f"  Use {name} from the environment?", default=True):
        return current
    return click.prompt(f"  {label}", hide_input=True).strip()


def _ask_target_dir(target_dir: Path | None) -> tuple[Path, bool]:
    """Project directory, and whether the operator agreed to overwrite an earlier scaffold there."""
    while True:
        chosen = target_dir or Path(click.prompt("Project directory", default="."))
        existing = [name for name in _SCAFFOLD_FILES if (chosen / name).exists()]
        if not existing:
            return chosen, False
        if click.confirm(f"{chosen} already has {', '.join(existing)}; overwrite?", default=False):
            return chosen, True
        target_dir = None


def _ask_account(transport: httpx.BaseTransport | None) -> tuple[str, GitHubClient, UserInfo]:
    click.echo(
        "  roboomp acts as the account that owns the token and ignores events that account\n"
        "  authors, so use a dedicated bot account rather than your own. A classic token\n"
        "  with the `repo` scope (plus `workflow` to edit CI files) covers everything."
    )
    offered_env = False
    while True:
        env_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if env_token and not offered_env and click.confirm("  Use GITHUB_TOKEN from the environment?", default=True):
            token = env_token
        else:
            token = click.prompt("  GitHub token for the bot account", hide_input=True).strip()
        offered_env = True
        client = GitHubClient(token, transport=transport)
        try:
            user = asyncio.run(client.get_authenticated_user())
        except (GitHubError, httpx.HTTPError) as exc:
            _error(f"token check failed: {exc}")
            continue
        click.echo(f"  authenticated as {user.login}")
        return token, client, user


def _ask_identity(user: UserInfo) -> tuple[str, str]:
    name = click.prompt("  Commit author name", default=user.name or user.login).strip()
    email = click.prompt("  Commit author email", default=user.noreply_email, value_proc=_email).strip()
    return name, email


def _email(value: str) -> str:
    if not _EMAIL_RE.match(value.strip()):
        raise click.BadParameter(f"{value!r} is not an email address")
    return value


async def _inspect_repos(
    client: GitHubClient, repos: list[str]
) -> tuple[dict[str, RepoAccess], dict[str, frozenset[str]], list[str], list[str]]:
    """Accept the bot's pending invitations to `repos`, then probe access and root files.

    Returns (access, root files, notes, problems); a repo is a problem when it
    is missing or the bot cannot push to it.
    """
    notes: list[str] = []
    try:
        invitations = await client.list_repo_invitations()
    except GitHubError as exc:
        invitations = []
        notes.append(f"could not list pending invitations ({exc.message}); accept them on github.com")
    wanted = {repo.casefold() for repo in repos}
    for invitation in invitations:
        if invitation.repo.casefold() not in wanted:
            continue
        try:
            await client.accept_repo_invitation(invitation.id)
        except GitHubError as exc:
            notes.append(f"could not accept the invitation to {invitation.repo} ({exc.message})")
            continue
        notes.append(f"accepted the pending invitation to {invitation.repo}")
    access: dict[str, RepoAccess] = {}
    files: dict[str, frozenset[str]] = {}
    problems: list[str] = []
    for repo in repos:
        try:
            info = await client.get_repo_access(repo)
        except GitHubError as exc:
            if exc.status != 404:
                raise
            problems.append(f"{repo}: not found, or the bot was never invited to it")
            continue
        if not info.can_push:
            problems.append(f"{info.full_name}: the bot has no write access; invite it as a collaborator with Write")
            continue
        access[info.full_name] = info
        files[info.full_name] = await client.list_root_files(info.full_name)
    return access, files, notes, problems


def _ask_repos(client: GitHubClient) -> tuple[dict[str, RepoAccess], dict[str, str]]:
    """Repos the bot can push to, each with its chosen stack preset."""
    while True:
        raw = click.prompt("  Repositories to serve (owner/repo, comma-separated)")
        pieces = [piece for piece in re.split(r"[,\s]+", raw) if piece]
        parsed = {piece: parse_repo(piece) for piece in pieces}
        if invalid := [piece for piece, repo in parsed.items() if repo is None]:
            _error(f"not a repository: {', '.join(invalid)}")
            continue
        repos = list(dict.fromkeys(repo for repo in parsed.values() if repo is not None))
        try:
            access, files, notes, problems = asyncio.run(_inspect_repos(client, repos))
        except (GitHubError, httpx.HTTPError) as exc:
            _error(f"GitHub request failed: {exc}")
            continue
        for note in notes:
            click.echo(f"  {note}")
        if problems:
            for problem in problems:
                _error(problem)
            continue
        break
    stacks: dict[str, str] = {}
    for repo, root in files.items():
        detected = detect_stacks(root)
        found = ", ".join(sorted(root & _MARKER_FILES))
        click.echo(f"  {repo}: " + (f"found {found}" if found else "no known build files at the root"))
        stacks[repo] = click.prompt(
            f"  Stack for {repo}", type=click.Choice(STACK_PRESETS), default=detected[0] if detected else "generic"
        )
    return access, stacks


def _ask_maintainers() -> tuple[str, ...]:
    raw = click.prompt(
        "  Maintainers who may steer the bot from comments (comma-separated logins, blank for none)",
        default="",
        show_default=False,
    )
    return tuple(dict.fromkeys(login.lstrip("@") for login in re.split(r"[,\s]+", raw) if login.lstrip("@")))


def _ask_deployment() -> tuple[bool, bool, bool]:
    """(docker, proxy mode, starter prompt fragments)."""
    click.echo(
        "  docker  prebuilt image + docker-compose.yml; toolchains are installed at boot\n"
        "  local   `robomp serve` on this machine (needs `omp` on PATH)"
    )
    docker = click.prompt("  Run roboomp with", type=click.Choice(["docker", "local"]), default="docker") == "docker"
    proxy = docker and click.confirm(
        "  Keep the GitHub token in a separate gh-proxy container (recommended)?", default=True
    )
    if not docker and shutil.which("omp") is None:
        _warn("`omp` is not on PATH; install oh-my-pi before `robomp serve`")
    prompts = click.confirm("  Add starter prompt fragments (philosophy, triage rules, review rubric)?", default=False)
    return docker, proxy, prompts


def _ask_model_access(*, docker: bool, transport: httpx.BaseTransport | None) -> _ModelAccess:
    click.echo(
        "  anthropic  Anthropic API key\n"
        "  openai     OpenAI API key\n"
        "  gateway    a model gateway you already run (omp gateway, OpenAI- or Anthropic-compatible)\n"
        "  later      add keys to .env or a [gateway] to robomp.toml yourself"
    )
    choice = click.prompt(
        "  Agents reach models via", type=click.Choice([*_PROVIDERS, "gateway", "later"]), default="anthropic"
    )
    async_transport = transport if isinstance(transport, httpx.AsyncBaseTransport) else None
    if choice in _PROVIDERS:
        provider = _PROVIDERS[choice]
        while True:
            key = _env_or_prompt(provider.env, f"{provider.env} (hidden)")
            problem = asyncio.run(check_provider_key(choice, key, transport=async_transport))
            if problem is None:
                click.echo("  key accepted")
                break
            _error(problem)
            if click.confirm("  Keep this key anyway?", default=False):
                break
        model = click.prompt("  Model", default=provider.model).strip()
        return _ModelAccess(model=model, gateway=None, env={provider.env: key})
    if choice == "gateway":
        while True:
            kind = click.prompt("  Gateway type", type=click.Choice(GATEWAY_TYPES), default="openai-compat")
            url = click.prompt("  Gateway URL (e.g. http://localhost:4000)").strip()
            token = click.prompt(
                "  Gateway token (hidden, blank for none)", default="", hide_input=True, show_default=False
            )
            token = token.strip()
            gateway = GatewaySpec(type=kind, url=url, token_env=_GATEWAY_TOKEN_ENV if token else None)
            try:
                problems = asyncio.run(check_gateway(gateway, token, transport=async_transport))
            except ValueError as exc:
                _error(str(exc))
                continue
            for problem in problems:
                _error(problem)
            if not problems or click.confirm("  Keep this gateway anyway?", default=False):
                break
        if docker and (inner := container_url(gateway.url)) != gateway.url:
            click.echo(f"  the container reaches it as {inner}")
            gateway = GatewaySpec(type=gateway.type, url=inner, token_env=gateway.token_env)
        model = click.prompt("  Model", default=DEFAULT_MODEL).strip()
        return _ModelAccess(model=model, gateway=gateway, env={_GATEWAY_TOKEN_ENV: token} if token else {})
    _warn("agents cannot run until .env has a provider key or robomp.toml a [gateway]")
    return _ModelAccess(model=DEFAULT_MODEL, gateway=None, env={})


async def _sync_labels(client: GitHubClient, config: Path, repos: Collection[str]) -> None:
    file_config = load_file_config(config)
    for repo in repos:
        try:
            rows = await sync_repo_labels(client, repo, file_config.resolve_repo(repo))
        except (GitHubError, httpx.HTTPError) as exc:
            _error(f"{repo}: label sync failed ({exc}); retry with `robomp labels sync {repo}`")
            continue
        changed = sum(row["action"] != "unchanged" for row in rows)
        click.echo(f"  {repo}: {changed} labels created or updated, {len(rows) - changed} already in place")


def _manual_webhook(repos: Collection[str], url: str, env_path: Path) -> None:
    click.echo(
        f"  Add a webhook to {', '.join(repos)} (Settings > Webhooks > Add webhook):\n"
        f"    Payload URL   {url}\n"
        "    Content type  application/json\n"
        f"    Secret        GITHUB_WEBHOOK_SECRET from {env_path}\n"
        "    Events        Issues, Issue comments, Pull requests, Pull request reviews,\n"
        "                  Pull request review comments, Workflow runs"
    )


def _setup_webhooks(client: GitHubClient, access: Mapping[str, RepoAccess], secret: str, env_path: Path) -> None:
    click.echo(f"  GitHub must reach roboomp over the internet; it listens on port 8080, path {WEBHOOK_PATH}.")
    while True:
        public = click.prompt(
            "  Public URL of roboomp (e.g. https://robomp.example.com; blank to add the webhook later)",
            default="",
            show_default=False,
        ).strip()
        if not public:
            _manual_webhook(list(access), f"https://<your-host>{WEBHOOK_PATH}", env_path)
            return
        try:
            url = webhook_url(public)
        except ValueError as exc:
            _error(str(exc))
            continue
        break
    manual = [repo for repo, info in access.items() if not info.can_admin]
    for repo in (repo for repo, info in access.items() if info.can_admin):
        try:
            action = asyncio.run(ensure_webhook(client, repo, url=url, secret=secret))
        except (GitHubError, httpx.HTTPError) as exc:
            _error(f"{repo}: webhook setup failed ({exc})")
            manual.append(repo)
            continue
        click.echo(f"  {repo}: webhook {action} -> {url}")
    if manual:
        _warn("the bot is not an admin of every repo, so a repo admin must add these webhooks")
        _manual_webhook(manual, url, env_path)


def run_setup(*, target_dir: Path | None, docker_bin: str | None, transport: httpx.BaseTransport | None = None) -> None:
    """Run the interactive wizard; `docker_bin` (the `docker` executable, if any) enables starting the stack.

    Raises `click.Abort` when the operator aborts a prompt (Ctrl-C / EOF).
    """
    click.secho("roboomp setup: a few questions, then a ready-to-run roboomp project.", bold=True)
    project_dir, force = _ask_target_dir(target_dir)

    _step(1, "Bot account")
    token, client, user = _ask_account(transport)
    author_name, author_email = _ask_identity(user)

    _step(2, "Repositories")
    access, stacks = _ask_repos(client)
    maintainers = _ask_maintainers()

    _step(3, "Deployment")
    docker, proxy, with_prompts = _ask_deployment()

    _step(4, "Model access")
    model_access = _ask_model_access(docker=docker, transport=transport)

    _step(5, "Writing the project")
    env = {"GITHUB_TOKEN": token, **generate_secrets(proxy=proxy), **model_access.env}
    spec = ProjectSpec(
        repos=stacks,
        bot_login=user.login,
        author_email=author_email,
        author_name=author_name,
        maintainers=maintainers,
        mode="proxy" if proxy else "direct",
        model=model_access.model,
        gateway=model_access.gateway,
        with_docker=docker,
        with_prompts=with_prompts,
    )
    try:
        written = scaffold_project(spec, target_dir=project_dir, env=env, force=force)
    except (ValueError, FileExistsError) as exc:
        raise click.ClickException(str(exc)) from exc
    for path in written:
        click.echo(f"  wrote {path}")

    _step(6, "GitHub labels and webhooks")
    if click.confirm("  Create roboomp's triage labels on the repositories now?", default=True):
        asyncio.run(_sync_labels(client, project_dir / "robomp.toml", list(access)))
    _setup_webhooks(client, access, env["GITHUB_WEBHOOK_SECRET"], project_dir / ".env")

    click.echo()
    started = False
    if docker and docker_bin is not None and click.confirm("Start roboomp now (docker compose up -d)?", default=True):
        result = subprocess.run([docker_bin, "compose", "up", "-d"], cwd=project_dir, check=False)
        started = result.returncode == 0
        if not started:
            _warn(f"`docker compose up -d` exited with {result.returncode}")
    steps = [] if project_dir.resolve() == Path.cwd().resolve() else [f"cd {project_dir}"]
    if docker:
        steps += [] if started else ["docker compose up -d"]
        steps += [
            "docker compose logs -f robomp   # first boot installs toolchains",
            "docker compose exec robomp robomp doctor --online",
        ]
    else:
        steps += ["robomp doctor --online", "robomp serve"]
    click.secho("Done." + (" roboomp is starting." if started else ""), bold=True)
    click.echo("Next:\n" + "\n".join(f"  {step}" for step in steps) + "\nDashboard: http://localhost:8080/")


__all__ = [
    "WEBHOOK_EVENTS",
    "WEBHOOK_PATH",
    "check_gateway",
    "check_provider_key",
    "container_url",
    "detect_stacks",
    "ensure_webhook",
    "generate_secrets",
    "parse_repo",
    "run_setup",
    "webhook_url",
]
