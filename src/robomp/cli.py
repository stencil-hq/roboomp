"""Command-line interface."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import click
import uvicorn

from robomp import config as config_module
from robomp import host_tools, persona
from robomp.artifact_cache import ArtifactCache
from robomp.backlog import BacklogItem, sweep_backlog
from robomp.config import Settings, load_settings
from robomp.db import INACTIVE_EVENT_STATES, Database, get_database
from robomp.doctor import run_doctor
from robomp.github_backend import GitHubBackend
from robomp.host_tools import ReleaseToolContext, ToolBindings
from robomp.init_cmd import DEFAULT_MODEL, STACK_PRESETS, ProjectSpec, scaffold_project
from robomp.labels_sync import sync_repo_labels
from robomp.logging_config import configure_logging
from robomp.manual_triage import (
    InvalidIssueRef,
    ManualTriageError,
    ManualTriageTimeout,
    await_terminal_state,
    enqueue_manual_triage,
    parse_issue_ref,
)
from robomp.provision import provision_all
from robomp.repo_build import resolve_repo_build
from robomp.repo_config import FileConfig, GatewayConfig, ManifestSet, RepoProfile, load_file_config
from robomp.sandbox import GitTransport, SandboxManager
from robomp.server import _build_github_and_transport, create_app
from robomp.setup_wizard import run_setup

_DEFAULT_CONFIG_NAME = "robomp.toml"


def _resolve_config_paths(explicit: tuple[Path, ...]) -> tuple[Path, ...]:
    """`--config` (repeatable, each may be an `os.pathsep` list), then `ROBOMP_CONFIG`,
    then `./robomp.toml`, then `/config/robomp.toml`, then `/config/*/robomp.toml`.

    `ROBOMP_CONFIG=""` disables the container defaults under `/config`.
    """
    if explicit:
        return tuple(path for entry in explicit for path in config_module.split_config_paths(str(entry)))
    raw = os.environ.get("ROBOMP_CONFIG")
    if raw is not None and raw.strip():
        return config_module.split_config_paths(raw)
    local = Path.cwd() / _DEFAULT_CONFIG_NAME
    if local.is_file():
        return (local,)
    return config_module.default_config_paths() if raw is None else ()


def _config_paths() -> tuple[Path, ...]:
    obj = click.get_current_context().find_root().obj
    return obj.get("config_paths", ()) if isinstance(obj, dict) else ()


_SETUP_HINT = (
    "Run `robomp setup` for a guided install, or `robomp init` to scaffold a robomp.toml.\n"
    'With Docker: docker run --rm -it -v "$PWD:/work" -w /work --user "$(id -u):$(id -g)" '
    "ghcr.io/stencil-hq/roboomp robomp setup"
)


def _missing_manifest_hint(paths: tuple[Path, ...]) -> str:
    """Why no repo is served, and how to get a manifest: `robomp setup` for operators who have none."""
    where = (
        f"no repositories are configured in {', '.join(map(str, paths))}"
        if paths
        else "no robomp.toml found ($ROBOMP_CONFIG, ./robomp.toml, /config/robomp.toml, /config/*/robomp.toml)"
    )
    return f"{where}.\n{_SETUP_HINT}"


def _settings_or_die() -> Settings:
    paths = _config_paths()
    try:
        return load_settings(*paths)
    except Exception as exc:
        click.echo(f"configuration error: {exc}", err=True)
        if not paths:
            click.echo(f"\n{_missing_manifest_hint(paths)}", err=True)
        sys.exit(2)


def _build_github(cfg: Settings) -> GitHubBackend:
    """Forge backend for one-shot CLI commands; same mode rules as `serve`."""
    github, _transport = _build_github_and_transport(cfg)
    return github


def _default_wait_timeout(cfg: Settings) -> float:
    return cfg.task_timeout_seconds + cfg.task_timeout_hard_grace_seconds + 30.0


@click.group()
@click.option(
    "--config",
    "config_paths",
    type=click.Path(path_type=Path, dir_okay=False),
    multiple=True,
    help=(
        "robomp.toml manifest; repeat (or join with the path separator) to serve several manifests "
        "(default: $ROBOMP_CONFIG, else ./robomp.toml, else /config/robomp.toml, else /config/*/robomp.toml)."
    ),
)
@click.pass_context
def main(ctx: click.Context, config_paths: tuple[Path, ...]) -> None:
    """roboomp control surface."""
    ctx.ensure_object(dict)
    ctx.obj["config_paths"] = _resolve_config_paths(config_paths)


@main.command()
def serve() -> None:
    """Run the webhook receiver + worker pool."""
    cfg = _settings_or_die()
    if not cfg.repo_allowlist:
        raise click.ClickException(_missing_manifest_hint(_config_paths()))
    configure_logging(cfg.log_dir)
    cfg.ensure_paths()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.bind_host, port=cfg.bind_port, log_config=None)


@main.command()
@click.argument("issue_ref")
@click.option(
    "--wait-timeout",
    type=click.FloatRange(min=0.1),
    default=None,
    help="Seconds to wait for a terminal state before returning non-zero (default: task timeout + hard grace + 30).",
)
def triage(issue_ref: str, wait_timeout: float | None) -> None:
    """Fetch a live issue and queue it as if a webhook arrived.

    ISSUE_REF is `owner/repo#NN`.
    """
    cfg = _settings_or_die()
    configure_logging(cfg.log_dir)
    cfg.ensure_paths()
    try:
        repo_full, number = parse_issue_ref(issue_ref, web_url=cfg.forge_web_url)
    except InvalidIssueRef as exc:
        click.echo(str(exc), err=True)
        sys.exit(2)
    if not cfg.allows(repo_full):
        click.echo(f"refusing: {repo_full} not in ROBOMP_REPO_ALLOWLIST", err=True)
        sys.exit(2)

    async def _go() -> None:
        github = _build_github(cfg)
        db = get_database(cfg.sqlite_path)
        try:
            delivery = await enqueue_manual_triage(
                db=db,
                github=github,
                repo_full=repo_full,
                number=number,
            )
        except ManualTriageError as exc:
            click.echo(f"refusing: {exc}", err=True)
            sys.exit(2)
        # The dispatcher loop lives in the long-running `serve` process; we
        # only watch the row land in a terminal state. Wake latency is
        # bounded by `WorkerPool._dispatch_loop`'s 10s `_wakeup.wait()` fallback.
        click.echo(json.dumps({"delivery": delivery, "state": "queued"}, indent=2))
        timeout = wait_timeout if wait_timeout is not None else _default_wait_timeout(cfg)
        try:
            final = await await_terminal_state(db, delivery, timeout=timeout)
        except ManualTriageTimeout as exc:
            click.echo(
                json.dumps(
                    {"delivery": delivery, "state": exc.state, "timed_out": True, "error": str(exc)},
                    indent=2,
                ),
                err=True,
            )
            sys.exit(1)
        if final is None:
            click.echo(json.dumps({"delivery": delivery, "state": "missing"}, indent=2))
            return
        click.echo(
            json.dumps(
                {"delivery": delivery, "state": final.state, "error": final.last_error},
                indent=2,
            )
        )

    asyncio.run(_go())


@main.command()
@click.argument("repo")
@click.option("--dry-run", is_flag=True, help="Report what would be queued without queueing anything.")
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON.")
def backlog(repo: str, dry_run: bool, as_json: bool) -> None:
    """Queue REPO's open issues and PRs that roboomp has not handled yet.

    For items opened before the webhook existed. Each is routed like a webhook
    delivery (drafts, bot authors and handled items are skipped) and gets a 👀;
    the running `serve` process works through them, oldest first.
    """
    cfg = _settings_or_die()
    configure_logging(cfg.log_dir)
    cfg.ensure_paths()
    repo = repo.strip()
    if not cfg.allows(repo):
        click.echo(f"refusing: {repo} is not served by any manifest", err=True)
        sys.exit(2)

    async def run() -> list[BacklogItem]:
        return await sweep_backlog(
            settings=cfg, db=get_database(cfg.sqlite_path), github=_build_github(cfg), repo=repo, dry_run=dry_run
        )

    items = asyncio.run(run())
    if as_json:
        click.echo(json.dumps({"dry_run": dry_run, "items": [asdict(item) for item in items]}, indent=2))
        return
    for item in items:
        status = ("would queue" if dry_run else "queued") if item.queued else "skip"
        click.echo(f"{status:<12} #{item.number:<6} {item.kind:<5} {item.reason:<22} {item.title}")
    queued = sum(item.queued for item in items)
    click.echo(f"{repo}: {queued} {'would be ' if dry_run else ''}queued, {len(items) - queued} skipped")


@main.command()
@click.argument("delivery_id")
@click.option(
    "--wait-timeout",
    type=click.FloatRange(min=0.1),
    default=None,
    help="Seconds to wait for a terminal state before returning non-zero (default: task timeout + hard grace + 30).",
)
def replay(delivery_id: str, wait_timeout: float | None) -> None:
    """Re-enqueue a stored event so the running `serve` pool can pick it up."""
    cfg = _settings_or_die()
    configure_logging(cfg.log_dir)
    cfg.ensure_paths()
    db = get_database(cfg.sqlite_path)
    row = db.get_event(delivery_id)
    if row is None:
        click.echo(f"unknown delivery: {delivery_id}", err=True)
        sys.exit(2)
    if not db.requeue_event(delivery_id, from_states=INACTIVE_EVENT_STATES):
        click.echo(
            f"delivery {delivery_id} is {row.state}; only inactive events can be replayed",
            err=True,
        )
        sys.exit(2)

    async def _wait() -> None:
        timeout = wait_timeout if wait_timeout is not None else _default_wait_timeout(cfg)
        try:
            final = await await_terminal_state(db, delivery_id, timeout=timeout)
        except ManualTriageTimeout as exc:
            click.echo(
                json.dumps(
                    {"delivery": delivery_id, "state": exc.state, "timed_out": True, "error": str(exc)},
                    indent=2,
                ),
                err=True,
            )
            sys.exit(1)
        if final is None:
            click.echo(json.dumps({"delivery": delivery_id, "state": "missing"}, indent=2))
            return
        click.echo(
            json.dumps(
                {"delivery": delivery_id, "state": final.state, "error": final.last_error},
                indent=2,
            )
        )

    asyncio.run(_wait())


@main.command()
def status() -> None:
    """Dump issue and release state."""
    cfg = _settings_or_die()
    cfg.ensure_paths()
    db = get_database(cfg.sqlite_path)
    issue_rows = db.list_issues()
    for row in issue_rows:
        click.echo(
            f"{row.key:<40} state={row.state:<12} pr={row.pr_number or '-'} "
            f"branch={row.branch or '-'} updated={row.updated_at}"
        )
    release_rows = db.list_releases()
    if release_rows:
        if issue_rows:
            click.echo()
        click.echo("Releases:")
    for row in release_rows:
        error = f" error={row.last_error}" if row.last_error else ""
        click.echo(
            f"{row.key:<40} state={row.state:<12} rounds={row.rounds:<2} "
            f"sha={row.current_sha[:12]} updated={row.updated_at}{error}"
        )


@main.command()
@click.option("--skip-toolchains", is_flag=True, help="Skip mise / rustup installs and shims.")
@click.option("--dry-run", is_flag=True, help="Report what would be provisioned without touching disk.")
@click.option("--json", "as_json", is_flag=True, help="Emit the report as JSON.")
def provision(skip_toolchains: bool, dry_run: bool, as_json: bool) -> None:
    """Prepare shared caches, toolchains and the agent HOME from robomp.toml.

    Runs as root in the container entrypoint before `robomp serve`.
    """
    cfg = _settings_or_die()
    try:
        report = provision_all(cfg, skip_toolchains=skip_toolchains, dry_run=dry_run)
    except Exception as exc:
        click.echo(f"provision failed: {exc}", err=True)
        sys.exit(1)
    data = report.to_dict()
    if as_json:
        click.echo(json.dumps(data, indent=2, sort_keys=True))
        return
    prefix = "would provision" if dry_run else "provisioned"
    click.echo(f"{prefix}:")
    click.echo(f"  shared caches: {', '.join(data['shared_caches']) or '-'}")
    tools = ", ".join(f"{name}={path}" for name, path in sorted(data["installed_tools"].items()))
    click.echo(f"  tools: {tools or '-'}")
    click.echo(f"  rustup: {'yes' if data['rustup_installed'] else 'no'}")
    click.echo(f"  shims: {', '.join(data['shims']) or '-'}")
    click.echo(f"  gateway: {data['gateway_mode'] or '-'}  models.yml: {data['models_yml_path'] or '-'}")
    click.echo(f"  staged home files: {len(data['staged_files'])}")


@main.command()
@click.option("--online", is_flag=True, help="Also probe the model gateway and the forge over the network.")
@click.option("--json", "as_json", is_flag=True, help="Emit the report as JSON.")
def doctor(online: bool, as_json: bool) -> None:
    """Preflight checks: config, prompts, omp, gateway, toolchains (and, `--online`, gateway + forge).

    Exits 0 when no check errors, 2 otherwise.
    """
    cfg = _settings_or_die()
    report = asyncio.run(run_doctor(cfg, online=online))
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        for check in report.checks:
            click.echo(f"[{check.status:>5}] {check.name}: {check.detail}")
        errors = sum(check.status == "error" for check in report.checks)
        warnings = sum(check.status == "warn" for check in report.checks)
        click.echo("OK" if report.ok else f"{errors} error(s)", nl=False)
        click.echo(f", {warnings} warning(s)" if warnings else "")
    sys.exit(0 if report.ok else 2)


@main.group("labels")
def labels_group() -> None:
    """Manage the labels repo profiles apply."""


@labels_group.command("sync")
@click.argument("repo", required=False)
@click.option("--dry-run", is_flag=True, help="Report what would change without writing labels.")
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON.")
def labels_sync(repo: str | None, dry_run: bool, as_json: bool) -> None:
    """Create / recolor every label REPO's taxonomy uses (default: every allowlisted repo)."""
    cfg = _settings_or_die()
    repos = [repo.strip().lower()] if repo else sorted(cfg.repo_allowlist)
    if not repos:
        click.echo("no repos configured", err=True)
        sys.exit(2)
    github = _build_github(cfg)

    async def run() -> dict[str, Any]:
        results: dict[str, Any] = {}
        for name in repos:
            try:
                rows = await sync_repo_labels(github, name, cfg.for_repo(name), dry_run=dry_run)
            except Exception as exc:
                results[name] = {"error": str(exc)}
            else:
                results[name] = {"labels": rows}
        return results

    results = asyncio.run(run())
    failed = any("error" in result for result in results.values())
    if as_json:
        click.echo(json.dumps({"dry_run": dry_run, "repos": results}, indent=2, sort_keys=True))
        sys.exit(1 if failed else 0)
    for name, result in results.items():
        if "error" in result:
            click.echo(f"{name}: error: {result['error']}", err=True)
            continue
        rows = result["labels"]
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["action"]] = counts.get(row["action"], 0) + 1
        click.echo(f"{name}: " + " ".join(f"{action}={count}" for action, count in sorted(counts.items())))
        for row in rows:
            if row["action"] != "unchanged":
                click.echo(f"  {row['action']:<12} {row['name']} #{row['color']}")
    sys.exit(1 if failed else 0)


@main.group("cache")
def cache_group() -> None:
    """Manage build-artifact caches."""


def _has_buildable_caches(profile: RepoProfile) -> bool:
    return any(spec.from_repo or spec.build_command for spec in profile.artifact_caches)


async def _warm_repo(
    cfg: Settings,
    *,
    repo: str,
    github: GitHubBackend,
    transport: GitTransport,
    sandbox: SandboxManager,
    cache: ArtifactCache,
    db: Database,
) -> list[dict[str, Any]]:
    """Check out `origin/<default>` in the repo's release worktree, bootstrap it, build missing caches."""
    repo_info = await github.get_repo(repo)
    profile = await resolve_repo_build(github, repo, cfg.for_repo(repo))
    workspace = await asyncio.to_thread(
        sandbox.ensure_release_workspace,
        profile=profile,
        repo=repo,
        clone_url=repo_info.clone_url,
        default_branch=repo_info.default_branch,
        tag="_cache-warm",
        author_name=cfg.resolved_author_name,
        author_email=cfg.git_author_email,
    )
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=transport,
        repo=repo_info,
        issue=None,
        workspace=workspace,
        loop=asyncio.get_running_loop(),
        author_name=cfg.resolved_author_name,
        author_email=cfg.git_author_email,
        settings=cfg,
        repo_profile=profile,
        release=ReleaseToolContext(
            repo=repo,
            tag="_cache-warm",
            version="",
            key=f"{repo}#cache-warm",
            expected_sha="",
            default_branch=repo_info.default_branch,
        ),
    )
    await asyncio.to_thread(host_tools.bootstrap_workspace, bindings)
    return await asyncio.to_thread(
        host_tools.build_missing_artifact_caches, bindings, artifact_cache=cache, force_build_on_miss=True
    )


@cache_group.command("warm")
@click.argument("repo", required=False)
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON.")
def cache_warm(repo: str | None, as_json: bool) -> None:
    """Build every missing artifact cache for REPO (default: every repo with a cache `build_command`).

    Builds from a fresh `origin/<default branch>` checkout. Exits 1 if any build failed.
    """
    cfg = _settings_or_die()
    if repo:
        target = repo.strip().lower()
        if not _has_buildable_caches(cfg.for_repo(target)):
            click.echo(f"{target}: no artifact cache declares a build_command", err=True)
            sys.exit(2)
        repos = [target]
    else:
        repos = [
            name
            for name in sorted(cfg.repo_allowlist)
            if (profile := cfg.for_repo(name)).enabled and _has_buildable_caches(profile)
        ]
        if not repos:
            click.echo("no enabled repo declares an artifact cache with a build_command", err=True)
            sys.exit(2)
    configure_logging(cfg.log_dir)
    cfg.ensure_paths()
    github, transport = _build_github_and_transport(cfg)
    cache = ArtifactCache(cfg.artifact_cache_root)
    sandbox = SandboxManager(
        cfg.workspace_root,
        transport=transport,
        artifact_cache=cache,
        profile_resolver=cfg.for_repo,
        slot_group=cfg.slot_group,
    )
    db = get_database(cfg.sqlite_path)

    async def run() -> dict[str, Any]:
        results: dict[str, Any] = {}
        for name in repos:
            try:
                caches = await _warm_repo(
                    cfg, repo=name, github=github, transport=transport, sandbox=sandbox, cache=cache, db=db
                )
            except Exception as exc:
                results[name] = {"error": str(exc)}
            else:
                results[name] = {"caches": caches}
        return results

    results = asyncio.run(run())
    failed = any(
        "error" in result or any(entry.get("status") == "failed" for entry in result["caches"])
        for result in results.values()
    )
    if as_json:
        click.echo(json.dumps({"repos": results}, indent=2, sort_keys=True))
    else:
        for name, result in results.items():
            if "error" in result:
                click.echo(f"{name}: error: {result['error']}", err=True)
                continue
            for entry in result["caches"]:
                key = f" key={entry['key']}" if entry.get("key") else ""
                click.echo(f"{name} {entry['name']}: {entry['status']}{key}")
                if entry.get("error"):
                    click.echo(f"  {entry['error']}", err=True)
    sys.exit(1 if failed else 0)


@main.command()
@click.argument("issue_key")
def cleanup(issue_key: str) -> None:
    """Force-remove the workspace for an issue (does not touch the remote)."""
    cfg = _settings_or_die()
    cfg.ensure_paths()
    db = get_database(cfg.sqlite_path)
    row = db.get_issue(issue_key)
    if row is None:
        click.echo(f"unknown issue: {issue_key}", err=True)
        sys.exit(2)
    sandbox = SandboxManager(cfg.workspace_root)
    sandbox.remove_workspace(repo=row.repo, number=row.number)
    db.set_issue_state(issue_key, "abandoned")
    click.echo(f"cleaned up {issue_key}")


@main.command("init")
@click.option(
    "--dir",
    "target_dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=Path("."),
    show_default=True,
    help="Directory to scaffold into (created if missing).",
)
@click.option(
    "--repo",
    "repos",
    multiple=True,
    required=True,
    help="Repository the bot serves (owner/repo); repeat for several.",
)
@click.option("--bot-login", default="my-bot", show_default=True, help="GitHub login the bot acts as.")
@click.option("--email", default="bot@example.com", show_default=True, help="Git author email for bot commits.")
@click.option("--author-name", default=None, help="Git author name for bot commits (default: the bot login).")
@click.option(
    "--stack",
    type=click.Choice(STACK_PRESETS),
    default="generic",
    show_default=True,
    help="Toolchain preset for every repo's profile (bootstrap, caches, gates).",
)
@click.option("--model", default=DEFAULT_MODEL, show_default=True, help="Default agent model.")
@click.option("--maintainer", "maintainers", multiple=True, help="Login allowed to steer the bot; repeatable.")
@click.option(
    "--mode",
    type=click.Choice(["direct", "proxy"]),
    default="direct",
    show_default=True,
    help="direct: roboomp holds GITHUB_TOKEN; proxy: the token lives in gh-proxy only.",
)
@click.option("--with-docker", is_flag=True, help="Also write a docker-compose.yml using the prebuilt roboomp image.")
@click.option("--with-prompts", is_flag=True, help="Also write starter prompt fragments under prompts/fragments/.")
@click.option("--force", is_flag=True, help="Overwrite existing files.")
def init(
    target_dir: Path,
    repos: tuple[str, ...],
    bot_login: str,
    email: str,
    author_name: str | None,
    stack: str,
    model: str,
    maintainers: tuple[str, ...],
    mode: str,
    with_docker: bool,
    with_prompts: bool,
    force: bool,
) -> None:
    """Scaffold robomp.toml, .env.example and optional prompts / Docker files."""
    try:
        spec = ProjectSpec(
            repos=dict.fromkeys(repos, stack),
            bot_login=bot_login,
            author_email=email,
            author_name=author_name,
            maintainers=maintainers,
            mode="proxy" if mode == "proxy" else "direct",
            model=model,
            with_docker=with_docker,
            with_prompts=with_prompts,
        )
        written = scaffold_project(spec, target_dir=target_dir, force=force)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    except FileExistsError as exc:
        raise click.ClickException(str(exc)) from exc
    for path in written:
        click.echo(f"created {path}")
    prefix = "" if target_dir.resolve() == Path.cwd().resolve() else f"cd {target_dir}\n  "
    if with_docker:
        steps = (
            f"{prefix}cp .env.example .env   # fill in the secrets\n"
            "  docker compose pull\n"
            "  docker compose run --rm robomp robomp config check\n"
            "  docker compose up -d"
        )
    else:
        steps = f"{prefix}cp .env.example .env   # fill in the secrets\n  robomp config check\n"
        if mode == "proxy":
            steps += (
                "  # gh-proxy runs as its own process and is the only one holding the token:\n"
                "  GITHUB_TOKEN=... ROBOMP_GH_PROXY_HMAC_KEY=... python -m robomp.proxy serve &\n"
            )
        steps += "  robomp serve"
    click.echo(f"\nNext steps:\n  {steps}")


@main.command("setup")
@click.option(
    "--dir",
    "target_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Project directory (asked when omitted).",
)
def setup(target_dir: Path | None) -> None:
    """Guided install: answer a few questions, get a configured (and started) roboomp.

    Checks the bot token and repo access, detects each repo's stack, verifies
    the model key or gateway, generates every secret into a 0600 .env, writes
    robomp.toml (+ docker-compose.yml), then creates labels and webhooks.
    """
    run_setup(target_dir=target_dir, docker_bin=shutil.which("docker"))


@main.group("config")
def config_group() -> None:
    """Inspect and validate robomp.toml."""


def _missing_executable(command: tuple[str, ...]) -> str | None:
    if not command:
        return None  # The recipe is resolved online from the forge.
    exe = command[0]
    return None if shutil.which(exe) is not None else exe


def _check_gateway(gateway: GatewayConfig | None, warnings: list[str]) -> None:
    if gateway is None:
        return
    if gateway.token_env is not None and not os.environ.get(gateway.token_env, "").strip():
        warnings.append(f"gateway: token_env {gateway.token_env} is not set in this environment")
    if gateway.models_file is not None and not gateway.models_file.is_file():
        warnings.append(f"gateway: models_file {gateway.models_file} does not exist")


def _check_profile(repo: str, profile: RepoProfile, warnings: list[str], errors: list[str]) -> dict[str, Any]:
    for prompts_dir in profile.prompts_dirs:
        if not prompts_dir.is_dir():
            errors.append(f"{repo}: prompts_dir {prompts_dir} does not exist")
    for step in profile.workspace.bootstrap:
        if (exe := _missing_executable(step.command)) is not None:
            warnings.append(f"{repo}: bootstrap step {step.name!r} executable {exe!r} not found on PATH")
    for gate in profile.gates:
        if (exe := _missing_executable(gate.command)) is not None:
            warnings.append(f"{repo}: gate {gate.name!r} executable {exe!r} not found on PATH")
    return {
        "enabled": True,
        "prompts_dirs": [str(p) for p in profile.prompts_dirs],
        "bootstrap": [step.name for step in profile.workspace.bootstrap],
        "gates": {stage: [g.name for g in profile.gates_for_stage(stage)] for stage in ("push", "open_pr", "retag")},
        "artifact_caches": [cache.name for cache in profile.artifact_caches],
        "pr_review_enabled": profile.pr_review.enabled,
        "release_enabled": profile.release.enabled,
    }


@config_group.command("check")
@click.option("--json", "as_json", is_flag=True, help="Emit the summary as JSON.")
def config_check(as_json: bool) -> None:
    """Validate settings, robomp.toml, and every configured repo profile.

    Exits 0 when valid, 2 on errors. Missing gate/bootstrap executables are
    warnings only: they may exist inside the agent sandbox image.
    """
    config_paths = _config_paths()
    errors: list[str] = []
    warnings: list[str] = []
    file_cfgs: list[FileConfig] = []
    manifests: ManifestSet | None = None
    cfg: Settings | None = None

    for config_path in config_paths:
        try:
            file_cfgs.append(load_file_config(config_path))
        except Exception as exc:
            errors.append(f"{config_path}: {exc}")
    if file_cfgs and len(file_cfgs) == len(config_paths):
        try:
            manifests = ManifestSet(file_cfgs)
        except Exception as exc:
            errors.append(f"manifests: {exc}")
    try:
        cfg = load_settings(*config_paths)
    except Exception as exc:
        errors.append(f"settings: {exc}")

    summary: dict[str, Any] = {"config_paths": [str(path) for path in config_paths]}
    if manifests is not None:
        summary["manifests"] = [
            {
                "path": str(manifest.source_path),
                "lane": lane.name,
                "capacity": lane.capacity,
                "repos": sorted(lane.repos),
            }
            for manifest, lane in zip(manifests.manifests, manifests.lanes(), strict=True)
        ]
    if cfg is not None:
        try:
            github_mode: str | None = cfg.resolved_github_mode
        except Exception as exc:
            github_mode = None
            errors.append(f"github mode: {exc}")
        summary.update(
            github_mode=github_mode,
            forge_platform=cfg.forge_platform,
            forge_api_url=cfg.forge_api_url,
            forge_web_url=cfg.forge_web_url,
            brand_name=cfg.brand_name,
        )
        if cfg.prompts_dir is not None and not cfg.prompts_dir.is_dir():
            errors.append(f"prompts_dir {cfg.prompts_dir} does not exist")

    _check_gateway(cfg.gateway if cfg is not None else manifests.gateway if manifests is not None else None, warnings)

    repos: set[str] = set()
    resolve: Callable[[str], RepoProfile] | None = None
    if manifests is not None:
        repos |= manifests.all_declared_repos()
        resolve = manifests.resolve_repo
    if cfg is not None:
        repos |= cfg.repo_allowlist
        resolve = cfg.for_repo  # runtime path: what `serve` will actually use
    repo_summaries: dict[str, Any] = {}
    for repo in sorted(repos) if resolve is not None else ():
        try:
            profile = resolve(repo)
        except Exception as exc:
            errors.append(f"{repo}: {exc}")
            continue
        if not profile.enabled:
            repo_summaries[repo] = {"enabled": False}
            continue
        repo_summaries[repo] = _check_profile(repo, profile, warnings, errors)
        errors.extend(f"{repo}: {msg}" for msg in persona.validate_prompts(profile))
    summary["repos"] = repo_summaries
    summary["warnings"] = warnings
    summary["errors"] = errors
    summary["valid"] = not errors

    for warning in warnings:
        click.echo(f"warning: {warning}", err=True)
    if as_json:
        click.echo(json.dumps(summary, indent=2, sort_keys=True))
    else:
        click.echo(f"config: {', '.join(summary['config_paths']) or '(none; env only)'}")
        for manifest_info in summary.get("manifests", ()):
            capacity = manifest_info["capacity"] if manifest_info["capacity"] is not None else "shared"
            click.echo(
                f"lane {manifest_info['lane']}: capacity={capacity} "
                f"repos={', '.join(manifest_info['repos']) or '(none)'}  ({manifest_info['path']})"
            )
        if cfg is not None:
            click.echo(f"github mode: {summary['github_mode']}  forge: {cfg.forge_platform} {cfg.forge_web_url}")
        for repo, info in repo_summaries.items():
            if not info["enabled"]:
                click.echo(f"{repo:<40} disabled")
                continue
            gates = ", ".join(f"{stage}={len(names)}" for stage, names in info["gates"].items())
            click.echo(
                f"{repo:<40} gates[{gates}] bootstrap={len(info['bootstrap'])} "
                f"pr_review={info['pr_review_enabled']} release={info['release_enabled']}"
            )
        for error in errors:
            click.echo(f"error: {error}", err=True)
        click.echo("OK" if not errors else f"{len(errors)} error(s)")
    sys.exit(0 if not errors else 2)


if __name__ == "__main__":
    main()
