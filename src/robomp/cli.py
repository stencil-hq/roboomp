"""Command-line interface."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
import uvicorn

from robomp import persona
from robomp.config import Settings, load_settings
from robomp.db import INACTIVE_EVENT_STATES, get_database
from robomp.github_backend import GitHubBackend
from robomp.init_cmd import STACK_PRESETS, scaffold_project
from robomp.logging_config import configure_logging
from robomp.manual_triage import (
    InvalidIssueRef,
    ManualTriageError,
    ManualTriageTimeout,
    await_terminal_state,
    enqueue_manual_triage,
    parse_issue_ref,
)
from robomp.repo_config import FileConfig, RepoProfile, load_file_config
from robomp.sandbox import SandboxManager
from robomp.server import _build_github_and_transport, create_app

_DEFAULT_CONFIG_NAME = "robomp.toml"


def _resolve_config_path(explicit: Path | None) -> Path | None:
    """`--config`, then `ROBOMP_CONFIG`, then `./robomp.toml` if present."""
    if explicit is not None:
        return explicit
    env_value = os.environ.get("ROBOMP_CONFIG", "").strip()
    if env_value:
        return Path(env_value)
    local = Path.cwd() / _DEFAULT_CONFIG_NAME
    return local if local.is_file() else None


def _config_path() -> Path | None:
    obj = click.get_current_context().find_root().obj
    return obj.get("config_path") if isinstance(obj, dict) else None


def _settings_or_die() -> Settings:
    try:
        return load_settings(_config_path())
    except Exception as exc:
        click.echo(f"configuration error: {exc}", err=True)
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
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Path to robomp.toml (default: $ROBOMP_CONFIG, else ./robomp.toml if present).",
)
@click.pass_context
def main(ctx: click.Context, config_path: Path | None) -> None:
    """roboomp control surface."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = _resolve_config_path(config_path)


@main.command()
def serve() -> None:
    """Run the webhook receiver + worker pool."""
    cfg = _settings_or_die()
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
@click.option("--repo", default="owner/repo", show_default=True, help="Repository the bot serves (owner/repo).")
@click.option("--bot-login", default="my-bot", show_default=True, help="GitHub login the bot acts as.")
@click.option("--email", default="bot@example.com", show_default=True, help="Git author email for bot commits.")
@click.option("--author-name", default=None, help="Git author name for bot commits (default: the bot login).")
@click.option(
    "--stack",
    type=click.Choice(STACK_PRESETS),
    default="generic",
    show_default=True,
    help="Toolchain preset for the repo profile (bootstrap, caches, gates).",
)
@click.option(
    "--mode",
    type=click.Choice(["direct", "proxy"]),
    default="direct",
    show_default=True,
    help="direct: roboomp holds GITHUB_TOKEN; proxy: the token lives in gh-proxy only.",
)
@click.option("--with-docker", is_flag=True, help="Also write a derived Dockerfile and docker-compose.yml.")
@click.option("--with-prompts", is_flag=True, help="Also write starter prompt fragments under prompts/fragments/.")
@click.option("--force", is_flag=True, help="Overwrite existing files.")
def init(
    target_dir: Path,
    repo: str,
    bot_login: str,
    email: str,
    author_name: str | None,
    stack: str,
    mode: str,
    with_docker: bool,
    with_prompts: bool,
    force: bool,
) -> None:
    """Scaffold robomp.toml, .env.example and optional prompts / Docker files."""
    try:
        written = scaffold_project(
            target_dir=target_dir,
            repo=repo,
            bot_login=bot_login,
            author_email=email,
            author_name=author_name,
            stack=stack,
            mode="proxy" if mode == "proxy" else "direct",
            with_docker=with_docker,
            with_prompts=with_prompts,
            force=force,
        )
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
            "  docker build -t robomp:latest <robomp checkout>   # base image, once\n"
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


@main.group("config")
def config_group() -> None:
    """Inspect and validate robomp.toml."""


def _missing_executable(command: tuple[str, ...]) -> str | None:
    exe = command[0]
    return None if shutil.which(exe) is not None else exe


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
    config_path = _config_path()
    errors: list[str] = []
    warnings: list[str] = []
    file_cfg: FileConfig | None = None
    cfg: Settings | None = None

    if config_path is not None:
        try:
            file_cfg = load_file_config(config_path)
        except Exception as exc:
            errors.append(f"{config_path}: {exc}")
    try:
        cfg = load_settings(config_path)
    except Exception as exc:
        errors.append(f"settings: {exc}")

    summary: dict[str, Any] = {"config_path": str(config_path) if config_path is not None else None}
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

    repos: set[str] = set()
    resolve: Callable[[str], RepoProfile] | None = None
    if file_cfg is not None:
        repos |= file_cfg.configured_repos()
        resolve = file_cfg.resolve_repo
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
        click.echo(f"config: {summary['config_path'] or '(none; env only)'}")
        if cfg is not None:
            click.echo(f"github mode: {summary['github_mode']}  forge: {cfg.forge_platform} {cfg.forge_web_url}")
        for repo, info in repo_summaries.items():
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
