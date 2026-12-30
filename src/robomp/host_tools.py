"""Host tools exposed to the agent through `omp_rpc.host_tool`.

The agent uses these for any side effect that touches GitHub, the
reproduction transcript store, or the orchestrator's bookkeeping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import unquote

from omp_rpc import HostTool, HostToolContext, RpcCommandError, host_tool

from robomp import blame, code_user, notes, persona
from robomp.artifact_cache import ArtifactCache, _match_required_files
from robomp.artifact_cache import compute_key as artifact_compute_key
from robomp.config import Settings
from robomp.db import Database, IssueState, issue_key
from robomp.git_ops import GitCommandError, HeadDriftError, git_env, secret_env_keys
from robomp.github_backend import GitHubBackend
from robomp.github_client import IMAGE_EXTENSIONS, GitHubError, IssueInfo, PullRequestFileInfo, RepoInfo
from robomp.intake import public_forbidden_tokens, resolve_intake_runtime
from robomp.issue_index import entry_state, parse_search_query
from robomp.repo_config import ArtifactCacheSpec, CustomLabelDimension, GateSpec, GateStage, RepoProfile
from robomp.sandbox import (
    GitTransport,
    Workspace,
    _prepare_slot_runtime_env,
    _safe_directory_env,
    _slot_permissions_active,
    _slot_subprocess_kwargs,
    build_guard_env,
    is_pr_head_branch,
    populate_artifact_caches,
    rename_workspace_branch,
    slot_session_env,
    validate_branch_slug,
    write_as_slot,
)
from robomp.trace_summary import check_public_text_for_leaks

log = logging.getLogger(__name__)
_AGENT_HOME = Path("/srv/agent-home")
_PRE_PR_CHECK_MAX_OUTPUT = 12_000
_PR_CHECK_TIMEOUT = 120.0
# Provider keys that agents without a `[gateway]` inherit. Repo commands have no
# use for them; a repo whose tests do sets its own in `workspace.env`.
_MODEL_CREDENTIAL = re.compile(r"\w+_API_KEY|OMP_AUTH_BROKER_TOKEN|ANTHROPIC_(AUTH|OAUTH)_TOKEN")
_DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(slots=True)
class AbortController:
    """Mutable handoff between the `abort_task` host tool and the worker.

    `signal()` is called from the host-tool thread to request an irrecoverable
    teardown of the omp subprocess. The worker pre-populates `stop` with a
    thread-safe terminator (the same one used for queue cancellation and the
    hard-timeout watchdog), and inspects `triggered` after `prompt_and_wait`
    unblocks to decide whether the resulting `RpcError` is an intentional
    abort (swallow, mark event `done`) vs an actual failure (propagate).
    """

    triggered: bool = False
    reason: str = ""
    stop: Callable[[], None] | None = None
    build_slot_requested: bool = False
    """The agent of a light run called `request_build_slot`."""
    handover: bool = False
    """The worker stopped a light run because it needs a regular slot."""

    def signal(self, reason: str) -> None:
        # Idempotent. Only the first call records its reason; later calls are
        # silent no-ops so a retry inside the tool can't overwrite the
        # original diagnosis with a generic follow-up message.
        if self.triggered:
            return
        self.triggered = True
        self.reason = reason
        if self.stop is not None:
            self.stop()


@dataclass(slots=True, frozen=True)
class ReleaseToolContext:
    """Release identity and remote-drift snapshot for host tools."""

    repo: str
    tag: str
    version: str
    key: str
    expected_sha: str
    default_branch: str


@dataclass(slots=True)
class IntakeToolContext:
    """Per-task state and outcome handoff for crash/performance diagnostic runs."""

    key: str
    kind: str
    repo: str
    workspace_id: str
    draft_pr: bool = False
    forbidden_tokens: tuple[str, ...] = ()
    pr_number: int | None = None
    pr_url: str | None = None
    pr_title: str | None = None
    dismissed_resolution: str | None = None
    dismissed_reason: str | None = None


@dataclass(slots=True, frozen=True)
class ToolBindings:
    """Per-task closure that the host tools capture."""

    db: Database
    github: GitHubBackend
    git_transport: GitTransport
    repo: RepoInfo
    issue: IssueInfo | None
    workspace: Workspace
    loop: asyncio.AbstractEventLoop
    author_name: str
    author_email: str
    settings: Settings | None = None
    # Resolved per-repo policy: workspace bootstrap steps, pre-publish gates,
    # branch prefix. The default profile configures no bootstrap and no gates.
    repo_profile: RepoProfile = field(default_factory=RepoProfile)
    # Number of the GitHub thread the inbound webhook arrived on. For an
    # issue comment this is the issue; for a PR conversation or review
    # comment it's the PR. `gh_post_comment` defaults its target here so
    # the agent's reply lands on the thread the human is actually reading.
    # `None` for tasks with no inbound thread (e.g. initial triage), in
    # which case the originating issue is used.
    inbound_thread_number: int | None = None
    # True iff the inbound thread is a pull request. Triage tools
    # (`classify_issue`, `set_issue_labels`) are not exposed on PR threads
    # — the originating issue has already been classified and the PR
    # itself does not carry triage labels.
    inbound_is_pr: bool = False
    # True only for incoming-PR review tasks. Review tools require it; mutating
    # branch/PR publication tools reject when it is set.
    review_mode: bool = False
    # Current task is driven by an allowlist/OWNER maintainer directive that
    # authorizes implementation. Gates first-PR creation on non-bug/doc issues.
    impl_authorized: bool = False
    # Runs in a light slot, where native builds are blocked.
    light: bool = False
    slot_uid: int | None = None
    # `workspace` is the copy for a contributor's code and `slot_uid` the user
    # that runs it (`robomp.code_user`). Only `run_code` makes such bindings.
    code_lease: code_user.Lease | None = None
    artifact_cache: ArtifactCache | None = None
    # Set by the worker before launching omp. Carries the abort-task signal
    # back out to the worker; `None` for unit tests that exercise tools
    # without a live RpcClient.
    abort: AbortController | None = None
    release: ReleaseToolContext | None = None
    intake: IntakeToolContext | None = None
    # Tool call ids whose `execute()` was entered, recorded by the wrapper in
    # `build`. The worker consults it on an errored `tool_execution_end` to
    # tell calls rejected before `execute()` (no audit row yet) from failures
    # `execute()` already audited, then drops the id.
    entered_tool_calls: set[str] = field(default_factory=set)
    # Repo-note IDs already surfaced during this task (Turn-0 kickoff,
    # `search_notes`, or pre-push advisory) so the pre-publish advisory never
    # repeats for the same note.
    consulted_note_ids: set[int] = field(default_factory=set)

    @property
    def issue_key(self) -> str:
        if self.release is not None:
            return self.release.key
        if self.intake is not None:
            return self.intake.key
        issue = _require_issue(self)
        return issue_key(issue.repo, issue.number)

    @property
    def default_comment_number(self) -> int:
        issue = _require_issue(self)
        return self.inbound_thread_number if self.inbound_thread_number is not None else issue.number


def _run_coro(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    """Block the agent thread until an async call completes on the worker loop."""
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


def _tool_description(bindings: ToolBindings, tool_name: str) -> str:
    return persona.host_tool_description(
        tool_name, profile=bindings.repo_profile, default_branch=bindings.repo.default_branch
    )


def _param_description(bindings: ToolBindings, tool_name: str, parameter_name: str) -> str:
    return persona.host_tool_parameter_description(
        tool_name, parameter_name, profile=bindings.repo_profile, default_branch=bindings.repo.default_branch
    )


def _issue_needs_info(bindings: ToolBindings) -> bool:
    row = bindings.db.get_issue(bindings.issue_key)
    return row is not None and row.state == "needs_info"


def _optional_label_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _remove_needs_info_label(bindings: ToolBindings) -> bool:
    label = bindings.repo_profile.triage.needs_info_label
    if label is None:
        return True
    try:
        _run_coro(
            bindings.loop,
            bindings.github.remove_issue_label(bindings.repo.full_name, _require_issue(bindings).number, label),
        )
    except GitHubError as exc:
        if exc.status == 404:
            return True
        log.warning("needs-info label cleanup failed", extra={"issue": bindings.issue_key, "err": str(exc)})
        return False
    except Exception as exc:  # noqa: BLE001 - best-effort optional label cleanup
        log.warning(
            "needs-info label cleanup failed",
            extra={"issue": bindings.issue_key, "err": _optional_label_error(exc)},
        )
        return False
    return True


def _advance_needs_info(bindings: ToolBindings, state: IssueState) -> bool:
    if not _issue_needs_info(bindings):
        return False
    label_cleared = _remove_needs_info_label(bindings)
    bindings.db.set_issue_state(bindings.issue_key, state)
    return label_cleared


def _audit(
    bindings: ToolBindings, name: str, args: Mapping[str, Any], result: Any | None = None, error: str | None = None
) -> None:
    bindings.db.log_tool_call(
        issue_key=bindings.issue_key,
        tool=name,
        args=args,
        result=result if isinstance(result, Mapping) else ({"value": result} if result is not None else None),
        error=error,
    )


def _raise_command(message: str) -> NoReturn:
    raise RpcCommandError(message, error={"message": message})


def _require_issue(bindings: ToolBindings) -> IssueInfo:
    if bindings.issue is None:
        _raise_command("this tool requires issue context")
    return bindings.issue


def _require_release(bindings: ToolBindings) -> ReleaseToolContext:
    if bindings.release is None:
        _raise_command("this tool requires release context")
    return bindings.release


def _git_identity_env(author_name: str, author_email: str) -> dict[str, str]:
    """Environment forcing agent git commits to use the configured bot identity."""
    return {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }


def _repo_command_env(bindings: ToolBindings) -> dict[str, str]:
    """Environment for repo-owned commands (bootstrap steps, gates, local git).

    These commands execute code from the checked-out repository, so they must
    not inherit GitHub credentials from the orchestrator. They also need the
    exact same HOME/XDG/TMP/cache paths as the agent process; otherwise
    host-side pre-publish gates validate a different machine than the agent saw.
    """
    if bindings.code_lease is not None:
        overlay = _prepare_slot_runtime_env(
            bindings.workspace,
            bindings.slot_uid,
            workspace_config=bindings.repo_profile.workspace,
            toolchains=bindings.repo_profile.toolchains,
            toolchains_root=bindings.settings.toolchains_root if bindings.settings is not None else None,
        )
        # The code user is another account: the slot's runtime directory is closed to it.
        session = slot_session_env(code_user.code_uid(bindings.code_lease.slot_uid))
        return code_user.command_env(bindings.workspace, overlay | session)
    env = os.environ.copy()
    for key in (*secret_env_keys(), *filter(_MODEL_CREDENTIAL.fullmatch, env)):
        env[key] = ""
    settings = bindings.settings
    agent_home = settings.agent_home_dir if settings is not None and settings.agent_home_dir else _AGENT_HOME
    if agent_home.is_dir():
        env["HOME"] = str(agent_home)
    env.update(
        _prepare_slot_runtime_env(
            bindings.workspace,
            bindings.slot_uid,
            workspace_config=bindings.repo_profile.workspace,
            toolchains=bindings.repo_profile.toolchains,
            toolchains_root=settings.toolchains_root if settings is not None else None,
        )
    )
    env.update(_safe_directory_env(bindings.workspace.repo_dir))
    env.update(_git_identity_env(bindings.author_name, bindings.author_email))
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_repo_command(
    bindings: ToolBindings,
    cmd: list[str] | tuple[str, ...],
    *,
    timeout: float | None = None,
    extra_env: Mapping[str, str] | None = None,
    git_identity: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a repo-local command with agent-equivalent permissions and env.

    `git_identity=False` leaves the bot's `GIT_AUTHOR_*` and `GIT_COMMITTER_*`
    out: they override the identities a test suite gives its own repositories.
    """
    if bindings.code_lease is not None:
        return code_user.run(
            bindings.code_lease,
            cmd,
            cwd=bindings.workspace.repo_dir,
            env=lambda: _repo_command_env(bindings) | dict(extra_env or {}),
            timeout=timeout,
        )
    env = _repo_command_env(bindings)
    if not git_identity:
        for key in _git_identity_env(bindings.author_name, bindings.author_email):
            del env[key]
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        list(cmd),
        cwd=str(bindings.workspace.repo_dir),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        **_slot_subprocess_kwargs(
            bindings.slot_uid,
            slot_group=_slot_group(bindings),
            caches=not is_pr_head_branch(bindings.workspace.branch),
        ),
    )


def _slot_group(bindings: ToolBindings) -> str:
    return bindings.settings.slot_group if bindings.settings is not None else "omp"


_PACKAGE_JSON_LIMIT = 4 * 1024 * 1024


def _has_package_json_script(repo_dir: Path, name: str) -> bool:
    """Return True iff `package.json` defines a `scripts.<name>` entry.

    A malformed or unreadable `package.json` is treated as "present" so the
    repository-native error surfaces from the gate command instead of being
    silently swallowed here.
    """
    # The slot can put anything here while root reads it: a symlink, a FIFO, gigabytes.
    try:
        fd = os.open(repo_dir / "package.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with open(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        content = file.read(_PACKAGE_JSON_LIMIT)
    try:
        package = json.loads(content)
    except ValueError:
        return True
    if not isinstance(package, Mapping):
        return True
    scripts = package.get("scripts")
    return isinstance(scripts, Mapping) and isinstance(scripts.get(name), str)


def _missing_files(repo_dir: Path, relpaths: tuple[str, ...]) -> bool:
    return any(not (repo_dir / relpath).exists() for relpath in relpaths)


def _gate_applies(repo_dir: Path, gate: GateSpec) -> bool:
    """True iff the gate's `when_files` all exist and its `package.json` script (if any) is defined."""
    if _missing_files(repo_dir, gate.when_files):
        return False
    return gate.when_package_json_script is None or _has_package_json_script(repo_dir, gate.when_package_json_script)


def _format_process_output(stdout: Any, stderr: Any) -> str:
    parts: list[str] = []
    for stream in (stdout, stderr):
        if isinstance(stream, bytes):
            text = stream.decode(errors="replace")
        elif isinstance(stream, str):
            text = stream
        elif stream is None:
            continue
        else:
            text = str(stream)
        text = text.strip()
        if text:
            parts.append(text)
    output = "\n".join(parts)
    if not output:
        return "(no output)"
    if len(output) <= _PRE_PR_CHECK_MAX_OUTPUT:
        return output
    return (
        f"... output truncated to last {_PRE_PR_CHECK_MAX_OUTPUT} characters ...\n{output[-_PRE_PR_CHECK_MAX_OUTPUT:]}"
    )


def _open_shared_caches(bindings: ToolBindings) -> None:
    """Let a run on a contributor's PR read the shared caches whose `pr_check` passes in its checkout.

    Only slot isolation keeps such a run from writing them.
    """
    workspace = bindings.workspace
    if not is_pr_head_branch(workspace.branch) or not _slot_permissions_active(bindings.slot_uid):
        return
    for cache in bindings.repo_profile.workspace.shared_caches:
        if cache.pr_check is None:
            continue
        without = workspace.readable_caches - {cache.name}
        workspace.readable_caches = without | {cache.name}
        try:
            proc = _run_repo_command(bindings, ["sh", "-c", cache.pr_check], timeout=_PR_CHECK_TIMEOUT)
            passed, output = proc.returncode == 0, _format_process_output(proc.stdout, proc.stderr)
        except (OSError, subprocess.SubprocessError) as exc:
            passed, output = False, str(exc)
        if not passed:
            workspace.readable_caches = without
            log.info(
                "pull request needs its own cache",
                extra={"issue": bindings.issue_key, "cache": cache.name, "output": output},
            )


def bootstrap_workspace(bindings: ToolBindings) -> None:
    """Open the shared caches a PR may read, then run the profile's `workspace.bootstrap` steps, before the agent starts.

    A per-issue worktree is a bare source checkout; dependency installs,
    toolchain links and similar setup must happen before the agent's first
    build/test or every verification it attempts fails for reasons unrelated
    to its change. Steps run in order with the same scrubbed, slot-owned env
    as the pre-publish gates, on every launch (including `--continue`
    resumes), so an earlier half-finished step self-heals instead of being
    skipped forever.

    A step whose `when_files` are not all present in the checkout is skipped.
    A failing `best_effort` step is logged and the next step runs; any other
    failure raises `RuntimeError` so the task does not start on a broken
    workspace.
    """
    _open_shared_caches(bindings)
    repo_dir = bindings.workspace.repo_dir
    for step in bindings.repo_profile.workspace.bootstrap:
        if _missing_files(repo_dir, step.when_files):
            continue
        extra: dict[str, Any] = {"issue": bindings.issue_key, "step": step.name}
        failure: str
        try:
            proc = _run_repo_command(bindings, step.command, timeout=step.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            # FileNotFoundError (missing executable) is an OSError.
            extra["err"] = str(exc)
            failure = f"bootstrap step {step.name!r} failed: {exc}"
        else:
            if proc.returncode == 0:
                log.info("workspace bootstrap step ok", extra=extra)
                continue
            output = _format_process_output(proc.stdout, proc.stderr)
            extra["code"] = proc.returncode
            extra["output"] = output
            failure = f"bootstrap step {step.name!r} exited {proc.returncode}:\n{output}"
        if not step.best_effort:
            raise RuntimeError(failure)
        log.warning("workspace bootstrap step failed", extra=extra)


def _workspace_has_outputs(output_dir: Path, spec: ArtifactCacheSpec) -> bool:
    try:
        return _match_required_files(output_dir, spec) is not None
    except OSError:
        return False


def build_missing_artifact_caches(
    bindings: ToolBindings,
    *,
    artifact_cache: ArtifactCache | None,
    force_build_on_miss: bool = False,
) -> list[dict[str, Any]]:
    """Build and capture artifact caches whose key misses, before the agent starts.

    Runs each spec's `build_command` in the checkout (same scrubbed, slot-owned
    env as bootstrap/gates) when the cache has no entry for the current source
    state and the spec opts in via `build_on_miss` (or `force_build_on_miss`,
    used by `robomp cache warm`). A hit is (re)populated into the worktree if
    its outputs are missing. Best-effort: build/capture failures are logged and
    reported as `failed` entries, never raised, so the agent can still start
    and recover the build itself.
    """
    if artifact_cache is None:
        return []
    repo = bindings.repo.full_name
    repo_dir = bindings.workspace.repo_dir
    slot_active = _slot_permissions_active(bindings.slot_uid)
    owner = (bindings.slot_uid, bindings.slot_uid) if slot_active and bindings.slot_uid is not None else None
    results: list[dict[str, Any]] = []
    for spec in bindings.repo_profile.artifact_caches:
        if not spec.build_command:
            results.append({"name": spec.name, "status": "no_build_command"})
            continue
        if not force_build_on_miss and not spec.build_on_miss:
            continue
        extra: dict[str, Any] = {"workspace": bindings.workspace.workspace_key, "repo": repo, "cache": spec.name}
        try:
            key = artifact_compute_key(repo_dir, spec, slot_uid=bindings.slot_uid)
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            log.warning("artifact_cache build key compute failed", extra={**extra, "err": str(exc)})
            results.append({"name": spec.name, "status": "failed", "error": f"key compute failed: {exc}"})
            continue
        extra["key"] = key
        output_dir = repo_dir / spec.output_dir
        if artifact_cache.lookup(spec, repo, key) is not None:
            if not _workspace_has_outputs(output_dir, spec):
                try:
                    artifact_cache.populate_workspace(spec, repo, key, output_dir, owner=owner)
                except OSError as exc:
                    log.warning("artifact_cache populate failed", extra={**extra, "err": str(exc)})
            results.append({"name": spec.name, "key": key, "status": "hit"})
            continue
        error: str
        try:
            proc = _run_repo_command(bindings, spec.build_command, timeout=spec.build_timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            # FileNotFoundError (missing executable) is an OSError; TimeoutExpired a SubprocessError.
            error = str(exc)
        else:
            if proc.returncode == 0:
                try:
                    stored = artifact_cache.capture(
                        spec,
                        repo,
                        key,
                        output_dir,
                        source_workspace=bindings.workspace.workspace_key,
                        expected_uid=bindings.slot_uid if slot_active else None,
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    error = f"capture failed: {exc}"
                else:
                    if stored is not None:
                        log.info("artifact_cache built", extra={**extra, "cache_dir": str(stored)})
                        results.append({"name": spec.name, "key": key, "status": "built"})
                        continue
                    error = f"build succeeded but {spec.output_dir!r} lacks the required outputs"
            else:
                output = _format_process_output(proc.stdout, proc.stderr)
                extra["output"] = output
                error = f"build command exited {proc.returncode}:\n{output}"
        log.warning("artifact_cache build failed", extra={**extra, "err": error})
        results.append({"name": spec.name, "key": key, "status": "failed", "error": error})
    return results


def _publish_base(bindings: ToolBindings, args: Mapping[str, Any]) -> str:
    """Branch the publish gates diff against: `gh_open_pr`'s `base` override, else the repo default.

    Every pre-publish range (`origin/<base>..HEAD`) — formatter amend, commit
    message repair, identity gate — and the PR itself must agree on this
    branch; otherwise a non-default base drags its whole history into the
    bot-only checks.
    """
    return str(args.get("base") or bindings.repo.default_branch)


def _run_pre_publish_gates(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    *,
    tool_name: str,
    stage: GateStage,
    stage_label: str,
) -> list[str]:
    """Run the repo profile's gates for `stage`, in configured order; returns the names of skipped gates.

    Gates whose `when_files` / `when_package_json_script` preconditions are
    not met are skipped. Any failure (missing executable, timeout, nonzero
    exit) comes back to the agent as a `RpcCommandError` instead of becoming
    a red PR or a broken remote ref.

    A `mutates` gate (formatter, autofixer) may rewrite the tree: anything it
    touches is amended into the agent's HEAD commit so the downstream
    cleanliness gate sees a pristine worktree without littering PR history
    with standalone `style:` commits. Amending an already-pushed HEAD is
    safe: the push transport uses `--force-with-lease`. When no commit may
    safely absorb the diff — HEAD sits on `origin/<base>` (pre-existing
    drift) or is foreign-authored — the tool refuses with instructions
    instead of guessing.

    `tool_name` is the host tool calling this (audit attribution);
    `stage_label` is the human-readable verb used in error wording.

    `args["skip_gates"]` is the agent-supplied escape hatch for breakage the
    agent's diff did not cause: it names the gates to bypass, every other
    gate still runs, and each skip is audited. Names that are not `stage`
    gates are refused. The dirty-tree check in front of a mutating gate
    still runs — uncommitted changes never leak into a remote ref.
    """
    skips = _skip_gates(bindings, args, tool_name=tool_name, stage=stage, stage_label=stage_label)
    repo_dir = bindings.workspace.repo_dir
    active_gates = [gate for gate in bindings.repo_profile.gates_for_stage(stage) if _gate_applies(repo_dir, gate)]
    skipped: list[str] = []
    for gate in active_gates:
        cmd_str = " ".join(gate.command)
        if gate.mutates:
            # Dirty-tree gate BEFORE the mutating command so any pre-existing
            # uncommitted edit isn't silently swept into the amend by the
            # `git add -A` below. The agent owns the worktree end-to-end; any
            # diff not already in a commit is a workflow bug it must resolve
            # before we mutate the tree further.
            pre_status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
            if pre_status.stdout.strip():
                dirty = "\n  ".join(pre_status.stdout.strip().splitlines())
                msg = (
                    f"refusing to {stage_label}: dirty worktree before `{cmd_str}`.\n  "
                    f"{dirty}\n"
                    f"Commit (or `git stash`) every change before the `{gate.name}` gate runs — "
                    "anything left uncommitted would be amended into your HEAD commit "
                    "and silently land in the PR."
                )
                _audit(bindings, tool_name, args, error=msg)
                _raise_command(msg)
        if gate.name in skips:
            _audit(bindings, tool_name, args, result={"skipped": gate.name, "command": cmd_str, "reason": "skip_gates"})
            skipped.append(gate.name)
            continue
        try:
            proc = _run_repo_command(bindings, gate.command, timeout=gate.timeout, git_identity=False)
        except FileNotFoundError:
            msg = (
                f"refusing to {stage_label}: the `{gate.name}` gate (`{cmd_str}`) is required before "
                f"{stage_label}, but `{gate.command[0]}` is not on PATH."
            )
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)
        except subprocess.TimeoutExpired as exc:
            output = _format_process_output(exc.stdout, exc.stderr)
            msg = (
                f"refusing to {stage_label}: the `{gate.name}` gate (`{cmd_str}`) timed out after "
                f"{gate.timeout:.0f}s.\n"
                f"{output}\n\n"
                f"Investigate the hang, rerun `{cmd_str}`, commit any resulting changes, and retry."
            )
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)
        if proc.returncode != 0:
            output = _format_process_output(proc.stdout, proc.stderr)
            msg = (
                f"refusing to {stage_label}: the `{gate.name}` gate (`{cmd_str}`) failed before "
                f"{stage_label} (exit {proc.returncode}).\n"
                f"{output}\n\n"
                f"Fix the reported failures, rerun `{cmd_str}` successfully, commit any resulting "
                f"changes, and retry."
            )
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)
        if gate.mutates:
            _amend_gate_changes(bindings, args, tool_name=tool_name, stage_label=stage_label, gate=gate)
    return skipped


def _skip_gates(
    bindings: ToolBindings, args: Mapping[str, Any], *, tool_name: str, stage: GateStage, stage_label: str
) -> frozenset[str]:
    """The gate names in `args["skip_gates"]`; refuses a malformed list or a name that is not a `stage` gate."""
    names = args.get("skip_gates") or []
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        msg = f"refusing to {stage_label}: `skip_gates` must be a list of gate names."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    configured = [gate.name for gate in bindings.repo_profile.gates_for_stage(stage)]
    unknown = [name for name in names if name not in configured]
    if unknown:
        known = (
            f"The {stage_label} gates are {', '.join(f'`{name}`' for name in configured)}."
            if configured
            else f"No gates run before {stage_label}."
        )
        msg = f"refusing to {stage_label}: unknown gate in `skip_gates`: {', '.join(f'`{name}`' for name in unknown)}. {known}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    return frozenset(names)


def _skip_gates_param(bindings: ToolBindings, tool_name: str) -> dict[str, Any]:
    """JSON schema of `skip_gates`, the per-gate bypass shared by the gated publishing tools."""
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": _param_description(bindings, tool_name, "skip_gates"),
    }


def _amend_gate_changes(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    *,
    tool_name: str,
    stage_label: str,
    gate: GateSpec,
) -> None:
    """Fold a mutating gate's working-tree diff into the agent's HEAD commit.

    Only when HEAD is a bot-authored commit not already on the base branch:
    amending a commit `origin/<base>` contains would rewrite shared history;
    amending a foreign-authored commit would bury our diff in someone else's
    work.
    """
    status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
    if not status.stdout.strip():
        return
    cmd_str = " ".join(gate.command)
    base = _publish_base(bindings, args)
    ahead = _run_repo_command(bindings, ["git", "rev-list", "-n", "1", f"origin/{base}..HEAD"])
    if ahead.returncode != 0 or not ahead.stdout.strip():
        msg = (
            f"refusing to {stage_label}: `{cmd_str}` changed files, but there is no commit of "
            f"yours to fold them into — the checkout matches `origin/{base}`, so the "
            f"drift pre-exists on `{base}`. Inspect with `git status` / `git diff`; "
            "either commit the output yourself or discard it "
            f'(`git checkout -- . && git clean -fd`) and retry with `skip_gates=["{gate.name}"]`, '
            "documenting the bypass."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    head_identity = _run_repo_command(bindings, ["git", "log", "-1", "--format=%an%x1f%ae", "HEAD"])
    if head_identity.returncode != 0 or head_identity.stdout.strip("\n").split("\x1f") != [
        bindings.author_name,
        bindings.author_email,
    ]:
        author = head_identity.stdout.strip("\n").replace("\x1f", " <") + ">"
        msg = (
            f"refusing to {stage_label}: `{cmd_str}` changed files, but HEAD is authored by "
            f"{author} — refusing to fold its diff into a foreign commit. "
            "Fix the identity first (`git commit --amend --reset-author --no-edit`) and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    add = _run_repo_command(bindings, ["git", "add", "-A"])
    if add.returncode != 0:
        err = (add.stderr or add.stdout).strip()
        msg = f"refusing to {stage_label}: `git add -A` failed after `{cmd_str}`: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    commit = _run_repo_command(bindings, ["git", "commit", "--amend", "--no-edit"])
    if commit.returncode != 0:
        err = (commit.stderr or commit.stdout).strip()
        msg = f"refusing to {stage_label}: failed to amend `{cmd_str}` changes into HEAD: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)


_AUTOCLOSE_INELIGIBLE_STATES: frozenset[str] = frozenset({"closed", "merged", "needs_info", "abandoned"})


def _should_schedule_autoclose(bindings: ToolBindings, target_number: int) -> float | None:
    """Return the configured close window (hours) when this comment should
    schedule the question auto-close job: feature enabled, same issue,
    classified as `question`, and the issue is not already in a terminal or
    waiting-for-reporter state.
    """
    settings = bindings.settings
    if settings is None or not settings.question_autoclose_enabled:
        return None
    hours = float(settings.question_autoclose_hours)
    if hours <= 0:
        return None
    if target_number != _require_issue(bindings).number:
        return None
    if bindings.inbound_is_pr:
        return None
    row = bindings.db.get_issue(bindings.issue_key)
    if row is None or row.classification != "question":
        return None
    if row.state in _AUTOCLOSE_INELIGIBLE_STATES:
        return None
    return hours


def _schedule_autoclose(bindings: ToolBindings, *, comment_id: int, hours: float) -> str | None:
    """Insert (or refresh) a `pending_closures` row for the bot's answer.

    Failures are logged but never poisoned back to the agent — the human has
    already seen the comment and the orchestrator's bookkeeping shouldn't
    surface as a tool error.
    """
    close_at_dt = datetime.now(UTC) + timedelta(hours=hours)
    close_at = close_at_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        bindings.db.upsert_pending_closure(
            issue_key=bindings.issue_key,
            repo=_require_issue(bindings).repo,
            number=_require_issue(bindings).number,
            comment_id=comment_id,
            issue_author=_require_issue(bindings).author,
            close_at=close_at,
        )
    except Exception as exc:  # pragma: no cover - defensive
        log.exception(
            "autoclose schedule failed",
            extra={"issue_key": bindings.issue_key, "comment_id": comment_id, "error": str(exc)},
        )
        return None
    return close_at


# Image references in a markdown body: `![alt](target)` / `![alt](target "title")`
# and `<img ... src="target">`. Group `target` spans exactly the link target.
_MD_IMAGE_RE = re.compile(r"!\[[^\]\n]*\]\(\s*(?P<target>[^\s)]+)(?:\s+\"[^\"\n]*\")?\s*\)")
_HTML_IMG_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*(?P<quote>[\"'])(?P<target>[^\"'>]*)(?P=quote)", re.IGNORECASE)
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _image_magic_ok(ext: str, data: bytes) -> bool:
    if ext == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _is_local_image_target(target: str) -> bool:
    return bool(target) and not target.startswith(("#", "//")) and not _URL_SCHEME_RE.match(target)


def _publish_body_images(bindings: ToolBindings, tool_name: str, args: Mapping[str, Any], body: str) -> str:
    """Upload worktree images `body` references and return it with links rewritten.

    Every local reference is validated (inside the repo dir after resolving
    symlinks, regular file, allowed extension with matching magic bytes, size
    cap) before the first upload, so a bad reference fails the tool with
    nothing published. Each distinct file uploads once.
    """
    matches = [m for regex in (_MD_IMAGE_RE, _HTML_IMG_RE) for m in regex.finditer(body)]
    targets = list(dict.fromkeys(m["target"] for m in matches if _is_local_image_target(m["target"])))
    if not targets:
        return body

    def reject(target: str, reason: str) -> NoReturn:
        msg = f"{tool_name}: image {target!r} {reason}; nothing was posted."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    repo_root = os.path.realpath(bindings.workspace.repo_dir)
    max_bytes = bindings.repo_profile.media.max_image_bytes
    resolved: dict[str, str] = {}
    contents: dict[str, bytes] = {}
    for target in targets:
        real = os.path.realpath(os.path.join(repo_root, unquote(target)))
        if os.path.commonpath((repo_root, real)) != repo_root:
            reject(target, "resolves outside the workspace repository")
        try:
            st = os.stat(real)
        except OSError as exc:
            reject(target, f"cannot be read from the workspace repository ({exc.strerror or exc})")
        if not stat.S_ISREG(st.st_mode):
            reject(target, "is not a regular file")
        ext = os.path.splitext(real)[1].lower()
        if ext not in IMAGE_EXTENSIONS:
            reject(target, f"is not an image (allowed extensions: {', '.join(sorted(IMAGE_EXTENSIONS))})")
        if st.st_size > max_bytes:
            reject(target, f"is {st.st_size} bytes, over the {max_bytes}-byte image limit")
        resolved[target] = real
        if real not in contents:
            data = Path(real).read_bytes()
            if not _image_magic_ok(ext, data):
                reject(target, f"content does not match its {ext} extension")
            contents[real] = data

    urls: dict[str, str] = {}
    for real, data in contents.items():
        try:
            urls[real] = _run_coro(
                bindings.loop,
                bindings.github.upload_image(
                    bindings.repo.full_name,
                    name=os.path.basename(real),
                    content=data,
                ),
            )
        except GitHubError as exc:
            target = next(t for t, r in resolved.items() if r == real)
            msg = f"{tool_name}: uploading image {target!r} failed: {exc.status} {exc.message}; nothing was posted."
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)

    def rewrite(match: re.Match[str]) -> str:
        real = resolved.get(match["target"])
        if real is None:
            return match[0]
        start, end = match.span("target")
        return f"{match.string[match.start() : start]}{urls[real]}{match.string[end : match.end()]}"

    return _HTML_IMG_RE.sub(rewrite, _MD_IMAGE_RE.sub(rewrite, body))


# ---------- gh_post_comment ----------
def _build_post_comment(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            _raise_command("gh_post_comment requires a non-empty 'body'.")
        _enforce_public_text(bindings, "gh_post_comment", args, body)
        body = _publish_body_images(bindings, "gh_post_comment", args, body)
        target_number = bindings.default_comment_number
        if isinstance(args.get("number"), int):
            target_number = int(args["number"])
        # If this comment answers the originating question issue, append the
        # 👎-to-keep-open suffix so the auto-close scheduler has a reaction
        # surface to consult.
        schedule_close = _should_schedule_autoclose(bindings, target_number)
        body_to_post = body
        if schedule_close is not None:
            suffix = persona.question_autoclose_suffix(schedule_close, profile=bindings.repo_profile)
            body_to_post = f"{body.rstrip()}\n\n{suffix}"
        try:
            comment = _run_coro(
                bindings.loop,
                bindings.github.post_comment(bindings.repo.full_name, target_number, body_to_post),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_post_comment", args, error=str(exc))
            _raise_command(f"GitHub rejected comment: {exc.status} {exc.message}")
        audit_result: dict[str, Any] = {"comment_id": comment.id}
        if schedule_close is not None:
            scheduled_at = _schedule_autoclose(
                bindings,
                comment_id=comment.id,
                hours=schedule_close,
            )
            if scheduled_at is not None:
                audit_result["scheduled_close_at"] = scheduled_at
        _audit(bindings, "gh_post_comment", args, result=audit_result)
        return f"comment posted: id={comment.id}"

    return host_tool(
        name="gh_post_comment",
        description=_tool_description(bindings, "gh_post_comment"),
        parameters={
            "type": "object",
            "properties": {
                "body": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_post_comment", "body"),
                },
                "number": {
                    "type": "integer",
                    "description": _param_description(bindings, "gh_post_comment", "number"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _repair_message_escapes(message: str) -> str | None:
    """Convert shell-literal ``\\n`` escapes in a commit message to newlines.

    Agents regularly run ``git commit -m 'subject\\n\\nbody'`` with single
    quotes, recording the two-character backslash-n sequence instead of a
    newline — the message then renders as one line of ``\\n``-littered text on
    GitHub. Escapes inside backtick code spans (`` `\\n` ``) are genuine
    content and are preserved.

    Returns the repaired message, or ``None`` when nothing needs repair.
    """
    if "\\n" not in message:
        return None
    parts = message.split("`")
    changed = False
    for i in range(0, len(parts), 2):  # even indexes sit outside code spans
        fixed = parts[i].replace("\\r\\n", "\n").replace("\\n", "\n")
        if fixed != parts[i]:
            parts[i] = fixed
            changed = True
    return "`".join(parts) if changed else None


def _repair_commit_message_escapes(bindings: ToolBindings, args: Mapping[str, Any], *, tool_name: str) -> None:
    """Rewrite unpushed commits whose messages carry literal ``\\n`` escapes.

    Rebuilds ``origin/<base>..HEAD`` with ``git commit-tree``, preserving
    every tree, parent topology, identity, and date — only messages change.
    Safe against already-pushed commits: the push transport uses
    ``--force-with-lease``. Once a broken message is detected the repair is
    mandatory — a git failure mid-rewrite refuses the push (the branch ref
    itself only ever moves via the compare-and-swap ``update-ref`` at the
    very end, so a refusal never leaves partial state).
    """
    base = _publish_base(bindings, args)

    def fail(step: str, proc: subprocess.CompletedProcess[str]) -> NoReturn:
        err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        msg = (
            f"refusing to push: commit messages contain literal `\\n` escapes and the "
            f"automatic repair failed at `{step}`: {err}\n"
            "Reword the affected commits yourself (`git rebase -i origin/"
            + base
            + "`, real newlines via `git commit -F <file>` or multiple `-m` flags) and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    rev_list = _run_repo_command(bindings, ["git", "rev-list", "--reverse", f"origin/{base}..HEAD"])
    if rev_list.returncode != 0:
        return
    shas = rev_list.stdout.split()
    if not shas:
        return
    messages: dict[str, str] = {}
    repaired: list[str] = []
    for sha in shas:
        show = _run_repo_command(bindings, ["git", "log", "-1", "--format=%B", sha])
        if show.returncode != 0:
            if repaired:
                fail("git log", show)
            return
        message = show.stdout
        fixed = _repair_message_escapes(message)
        if fixed is not None:
            message = fixed
            repaired.append(sha)
        messages[sha] = message
    if not repaired:
        return

    needs_fix = set(repaired)
    rewritten: dict[str, str] = {}
    for sha in shas:
        meta = _run_repo_command(
            bindings,
            ["git", "log", "-1", "--format=%T%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI", sha],
        )
        if meta.returncode != 0:
            fail("git log", meta)
        fields = meta.stdout.strip("\n").split("\x1f")
        if len(fields) != 8:
            fail("git log", meta)
        tree, parents_raw, a_name, a_email, a_date, c_name, c_email, c_date = fields
        parents_old = parents_raw.split()
        parents_new = [rewritten.get(p, p) for p in parents_old]
        if sha not in needs_fix and parents_new == parents_old:
            rewritten[sha] = sha
            continue
        cmd = ["git", "commit-tree", tree]
        for parent in parents_new:
            cmd += ["-p", parent]
        cmd += ["-m", messages[sha].rstrip("\n")]
        made = _run_repo_command(
            bindings,
            cmd,
            extra_env={
                "GIT_AUTHOR_NAME": a_name,
                "GIT_AUTHOR_EMAIL": a_email,
                "GIT_AUTHOR_DATE": a_date,
                "GIT_COMMITTER_NAME": c_name,
                "GIT_COMMITTER_EMAIL": c_email,
                "GIT_COMMITTER_DATE": c_date,
            },
        )
        if made.returncode != 0 or not made.stdout.strip():
            fail("git commit-tree", made)
        rewritten[sha] = made.stdout.strip()

    old_head, new_head = shas[-1], rewritten[shas[-1]]
    update = _run_repo_command(
        bindings,
        ["git", "update-ref", "-m", "robomp: repaired commit message escapes", "HEAD", new_head, old_head],
    )
    if update.returncode != 0:
        fail("git update-ref", update)
    _audit(bindings, tool_name, args, result={"repaired_commit_messages": [sha[:12] for sha in repaired]})
    log.info(
        "repaired commit message escapes",
        extra={"issue": bindings.issue_key, "commits": [sha[:12] for sha in repaired]},
    )


def _guarded_push_branch(bindings: ToolBindings, args: Mapping[str, Any], tool_name: str, branch: str) -> str:
    if bindings.review_mode:
        msg = "refusing to push: PR review worktrees are read-only."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if branch != bindings.workspace.branch:
        _raise_command(
            f"refusing to push: branch={branch!r} does not match workspace branch {bindings.workspace.branch!r}."
        )
    # Cosmetic repair BEFORE the head snapshot: commits whose messages carry
    # shell-literal `\n` escapes are rewritten in place (message-only).
    _repair_commit_message_escapes(bindings, args, tool_name=tool_name)
    repo_dir_path = bindings.workspace.repo_dir
    head_proc = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"])
    if head_proc.returncode != 0:
        err = (head_proc.stderr or head_proc.stdout).strip() or f"exit {head_proc.returncode}"
        _audit(bindings, tool_name, args, error=err)
        _raise_command(f"git rev-parse failed: {err}")
    head_sha = head_proc.stdout.strip()

    # Identity gate: every commit between the base branch and HEAD must
    # carry the configured author. Refuse to push otherwise so the agent
    # fixes it (`git commit --amend --reset-author --no-edit`).
    base = _publish_base(bindings, args)
    identities = _run_repo_command(
        bindings,
        ["git", "log", "--format=%H%x09%ae%x09%an", f"origin/{base}..HEAD"],
    )
    if identities.returncode != 0:
        err = (identities.stderr or identities.stdout).strip()
        msg = f"refusing to push: could not inspect commit authors for origin/{base}..HEAD: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    offending: list[str] = []
    for line in (identities.stdout or "").strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        sha, email, name = parts[0], parts[1], parts[2]
        if email != bindings.author_email or name != bindings.author_name:
            offending.append(f"{sha[:12]} {name} <{email}>")
    if offending:
        details = "\n  ".join(offending)
        msg = (
            "refusing to push: commit author identity mismatch. "
            f"Expected `{bindings.author_name} <{bindings.author_email}>`. "
            f"Offending commits:\n  {details}\n"
            "Amend each commit with `git commit --amend --reset-author --no-edit` "
            "(or rebase with `git rebase -i origin/" + base + " --exec "
            "'git commit --amend --reset-author --no-edit'`) and try again."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    # Working-tree cleanliness gate. Any uncommitted change (edits the agent
    # forgot to `git add && git commit`, files dropped by package managers, etc.)
    # would silently land in the PR review delta but not in the commit history.
    # Reject so the agent either commits or stashes them.
    status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
    if status.stdout.strip():
        dirty = "\n  ".join(status.stdout.strip().splitlines())
        msg = (
            "refusing to push: working tree is dirty.\n  "
            f"{dirty}\n"
            "Commit (or `git stash`) every change before pushing — anything in the "
            "worktree that isn't in a commit won't appear in the PR."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    _check_unconsulted_notes(bindings, args, tool_name, base)

    try:
        result = bindings.git_transport.push_branch(
            repo=bindings.repo.full_name,
            repo_dir=repo_dir_path,
            branch=branch,
            expected_head=head_sha,
            slot_uid=bindings.slot_uid,
        )
    except HeadDriftError:
        msg = (
            "refusing to push: HEAD changed between preflight and push "
            "(another commit landed; rerun the gate by re-issuing the push)."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    except GitCommandError as exc:
        err = (exc.stderr or exc.stdout).strip() or f"exit {exc.returncode}"
        _audit(bindings, tool_name, args, error=err)
        _raise_command(f"git push failed: {err}")
    except GitHubError as exc:
        msg = f"gh-proxy rejected push: {exc.status} {exc.message}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    _audit(bindings, tool_name, args, result={"head": result.head, "branch": result.branch})
    return result.head


def _check_unconsulted_notes(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    tool_name: str,
    base: str,
) -> None:
    """Surface unconsulted path-matched repository notes once before pushing a branch.

    If active `repo_notes` match files changed in `origin/<base>..HEAD` and
    have not yet been shown to this issue (via Turn-0 kickoff, `search_notes`,
    or an earlier advisory), record them as consulted and raise once so the
    agent verifies invariants and sibling code paths before publishing.
    """
    notes_cfg = bindings.repo_profile.notes
    if not notes_cfg.enabled or not notes_cfg.pre_push_advisory or notes_cfg.max_injected_notes <= 0:
        return
    repo_dir = Path(bindings.workspace.repo_dir)
    touched = blame.changed_files_between(repo_dir, f"origin/{base}", "HEAD", slot_uid=bindings.slot_uid)
    if not touched:
        return
    matched = notes.relevant_notes_for_paths(
        bindings.db,
        bindings.repo.full_name,
        touched,
        limit=notes_cfg.max_injected_notes,
    )
    if not matched:
        return
    seen = bindings.consulted_note_ids | bindings.db.consulted_note_ids_for_issue(bindings.issue_key)
    unseen = [note for note in matched if note.id not in seen]
    if not unseen:
        return
    advised_ids = [note.id for note in unseen]
    bindings.consulted_note_ids.update(advised_ids)
    bindings.db.increment_note_hits(advised_ids)
    rendered = notes.render_notes_markdown(unseen)
    msg = (
        f"pre-publish repository notes advisory for `{tool_name}`: your diff touches files with "
        f"{len(unseen)} active repository note(s) not yet consulted on this issue.\n\n"
        f"{rendered}\n\n"
        "Verify your diff honors every applicable invariant and sibling code path above. "
        f"If changes are needed, commit them first; otherwise re-run `{tool_name}` — "
        "this advisory will not repeat for these notes."
    )
    _audit(bindings, tool_name, args, result={"advised_note_ids": advised_ids}, error="pre-publish notes advisory")
    _raise_command(msg)


_NON_FAILURE_JOB_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


# ---------- release_ci_status ----------
def _build_release_ci_status(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        release = _require_release(bindings)
        try:
            runs = _run_coro(
                bindings.loop,
                bindings.github.list_workflow_runs(release.repo, head_sha=release.expected_sha),
            )
            rendered_runs: list[dict[str, Any]] = []
            for run in runs:
                jobs = _run_coro(
                    bindings.loop,
                    bindings.github.list_workflow_jobs(release.repo, run.id),
                )
                failed_jobs = [
                    {
                        "id": job.id,
                        "name": job.name,
                        "conclusion": job.conclusion,
                        "failed_steps": list(job.failed_steps),
                        "url": job.html_url,
                    }
                    for job in jobs
                    if job.conclusion not in _NON_FAILURE_JOB_CONCLUSIONS
                ]
                rendered_runs.append(
                    {
                        "id": run.id,
                        "name": run.name,
                        "status": run.status,
                        "conclusion": run.conclusion,
                        "url": run.html_url,
                        "failed_jobs": failed_jobs,
                    }
                )
        except GitHubError as exc:
            msg = f"GitHub Actions lookup failed: {exc.status} {exc.message}"
            _audit(bindings, "release_ci_status", args, error=msg)
            _raise_command(msg)
        result = {"sha": release.expected_sha, "runs": rendered_runs}
        _audit(bindings, "release_ci_status", args, result=result)
        return json.dumps(result)

    return host_tool(
        name="release_ci_status",
        description=_tool_description(bindings, "release_ci_status"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=execute,
    )


# ---------- release_job_log ----------
def _build_release_job_log(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        release = _require_release(bindings)
        job_id = args.get("job_id")
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            _raise_command("release_job_log requires an integer 'job_id'.")
        tail_raw = args.get("tail_lines", 200)
        if not isinstance(tail_raw, int) or isinstance(tail_raw, bool):
            _raise_command("release_job_log 'tail_lines' must be an integer.")
        tail_lines = max(1, min(tail_raw, 1000))
        try:
            log_tail = _run_coro(
                bindings.loop,
                bindings.github.get_job_log_tail(release.repo, job_id, tail_lines=tail_lines),
            )
        except GitHubError as exc:
            msg = f"GitHub Actions log lookup failed: {exc.status} {exc.message}"
            _audit(bindings, "release_job_log", args, error=msg)
            _raise_command(msg)
        _audit(
            bindings,
            "release_job_log",
            args,
            result={"job_id": job_id, "tail_lines": tail_lines, "returned_lines": len(log_tail.splitlines())},
        )
        return log_tail

    return host_tool(
        name="release_job_log",
        description=_tool_description(bindings, "release_job_log"),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "integer",
                    "description": _param_description(bindings, "release_job_log", "job_id"),
                },
                "tail_lines": {
                    "type": "integer",
                    "description": _param_description(bindings, "release_job_log", "tail_lines"),
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- release_retag ----------
def _build_release_retag(bindings: ToolBindings) -> HostTool[Any, Any]:
    def refuse(args: Mapping[str, Any], message: str) -> NoReturn:
        _audit(bindings, "release_retag", args, error=message)
        _raise_command(message)

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> dict[str, Any]:
        release = _require_release(bindings)
        summary = args.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            _raise_command("release_retag requires a non-empty 'summary'.")
        summary = summary.strip()
        if bindings.workspace.branch != release.default_branch:
            refuse(
                args,
                "refusing to retag: workspace branch "
                f"{bindings.workspace.branch!r} does not match release branch {release.default_branch!r}.",
            )

        _run_pre_publish_gates(bindings, args, tool_name="release_retag", stage="retag", stage_label="retag")

        status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
        if status.returncode != 0:
            err = (status.stderr or status.stdout).strip() or f"exit {status.returncode}"
            refuse(args, f"refusing to retag: could not inspect working tree: {err}")
        if status.stdout.strip():
            dirty = "\n  ".join(status.stdout.strip().splitlines())
            refuse(
                args,
                "refusing to retag: working tree is dirty.\n  "
                f"{dirty}\n"
                "Commit (or `git stash`) every change before retagging.",
            )

        identities = _run_repo_command(
            bindings,
            ["git", "log", "--format=%H%x09%ae%x09%an", f"origin/{release.default_branch}..HEAD"],
        )
        if identities.returncode != 0:
            err = (identities.stderr or identities.stdout).strip() or f"exit {identities.returncode}"
            refuse(
                args,
                f"refusing to retag: could not inspect commit authors for origin/{release.default_branch}..HEAD: {err}",
            )
        offending: list[str] = []
        for line in identities.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            sha, email, name = parts[0], parts[1], parts[2]
            if email != bindings.author_email or name != bindings.author_name:
                offending.append(f"{sha[:12]} {name} <{email}>")
        if offending:
            details = "\n  ".join(offending)
            refuse(
                args,
                "refusing to retag: commit author identity mismatch. "
                f"Expected `{bindings.author_name} <{bindings.author_email}>`. "
                f"Offending commits:\n  {details}\n"
                "Amend each commit with `git commit --amend --reset-author --no-edit` "
                f"(or rebase with `git rebase -i origin/{release.default_branch} --exec "
                "'git commit --amend --reset-author --no-edit'`) and try again.",
            )

        subject_proc = _run_repo_command(bindings, ["git", "log", "-1", "--format=%s"])
        if subject_proc.returncode != 0:
            err = (subject_proc.stderr or subject_proc.stdout).strip() or f"exit {subject_proc.returncode}"
            refuse(args, f"refusing to retag: could not inspect HEAD subject: {err}")
        prefix = bindings.settings.release_commit_prefix if bindings.settings is not None else "chore: bump version to "
        if not subject_proc.stdout.strip().startswith(prefix):
            refuse(
                args,
                f"refusing to retag: HEAD subject must start with {prefix!r} — "
                "CI's release concurrency group keys on it (#2564); reword the body, not the subject.",
            )

        head_proc = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"])
        if head_proc.returncode != 0:
            err = (head_proc.stderr or head_proc.stdout).strip() or f"exit {head_proc.returncode}"
            refuse(args, f"refusing to retag: git rev-parse failed: {err}")
        new_head = head_proc.stdout.strip()
        if new_head == release.expected_sha:
            refuse(args, "refusing to retag: HEAD still points at the failing release sha; commit the fix first.")

        try:
            remote_tag_sha = _run_coro(
                bindings.loop,
                bindings.github.get_tag_sha(release.repo, release.tag),
            )
        except GitHubError as exc:
            refuse(args, f"GitHub tag lookup failed: {exc.status} {exc.message}")
        if remote_tag_sha != release.expected_sha:
            refuse(args, "refusing to retag: tag moved remotely — a human intervened; aborting.")

        try:
            pushed = bindings.git_transport.push_release(
                repo=release.repo,
                repo_dir=bindings.workspace.repo_dir,
                branch=release.default_branch,
                tag=release.tag,
                expected_head=new_head,
                slot_uid=bindings.slot_uid,
            )
        except HeadDriftError:
            refuse(
                args,
                "refusing to retag: HEAD changed between preflight and push "
                "(another commit landed; rerun the gate by re-issuing release_retag).",
            )
        except GitCommandError as exc:
            err = (exc.stderr or exc.stdout).strip() or f"exit {exc.returncode}"
            refuse(args, f"git push failed: {err}")
        except GitHubError as exc:
            refuse(args, f"gh-proxy rejected push: {exc.status} {exc.message}")

        row = bindings.db.get_release(release.key)
        if row is None:
            refuse(args, f"release state missing for {release.key}")
        bindings.db.set_release_sha(release.key, pushed.head)
        bindings.db.set_release_state(release.key, "awaiting_ci")
        result: dict[str, Any] = {
            "pushed": pushed.head,
            "tag": release.tag,
            "round": row.rounds,
        }
        _audit(bindings, "release_retag", args, result={**result, "summary": summary})
        return result

    return host_tool(
        name="release_retag",
        description=_tool_description(bindings, "release_retag"),
        parameters={
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": _param_description(bindings, "release_retag", "summary"),
                },
                "skip_gates": _skip_gates_param(bindings, "release_retag"),
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- gh_push_branch ----------
def _build_push_branch(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        if bindings.review_mode:
            msg = "refusing to push: PR review worktrees are read-only."
            _audit(bindings, "gh_push_branch", args, error=msg)
            _raise_command(msg)
        _enforce_impl_authorization(bindings, "gh_push_branch", args, action="push branch")
        branch = str(args.get("branch") or bindings.workspace.branch)
        # The repo's `push` gates run before bytes leave the workstation, so
        # CI doesn't blow up on a follow-up commit. A mutating gate's diff is
        # amended into HEAD so the push includes it. `skip_gates` bypasses
        # the named gates (e.g. one `main` itself fails); the rest still run,
        # and so does the dirty-tree check in front of a mutating gate.
        _enforce_public_text(bindings, "gh_push_branch", args, commits=True)
        skipped = _run_pre_publish_gates(bindings, args, tool_name="gh_push_branch", stage="push", stage_label="push")
        head = _guarded_push_branch(bindings, args, "gh_push_branch", branch)
        suffix = f" (skipped gates: {', '.join(skipped)})" if skipped else ""
        return f"pushed {branch} at {head[:12]} as {bindings.author_name} <{bindings.author_email}>{suffix}"

    return host_tool(
        name="gh_push_branch",
        description=_tool_description(bindings, "gh_push_branch"),
        parameters={
            "type": "object",
            "properties": {
                "branch": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_push_branch", "branch"),
                },
                "base": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_push_branch", "base"),
                },
                "skip_gates": _skip_gates_param(bindings, "gh_push_branch"),
            },
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- gh_open_pr ----------
def _build_open_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        if bindings.review_mode:
            msg = "refusing to open PR: PR review tasks are read-only."
            _audit(bindings, "gh_open_pr", args, error=msg)
            _raise_command(msg)
        _enforce_impl_authorization(bindings, "gh_open_pr", args, action="open PR")
        title = args.get("title")
        body = args.get("body")
        if not isinstance(title, str) or not title.strip():
            _raise_command("gh_open_pr requires a non-empty 'title'.")
        if not isinstance(body, str) or not body.strip():
            _raise_command("gh_open_pr requires a non-empty 'body'.")
        template = bindings.repo_profile.pr_template
        row = bindings.db.get_issue(bindings.issue_key)
        for required in template.sections_for(row.classification if row is not None else None):
            if required not in body:
                _raise_command(
                    f"PR body missing required section header {required!r}. "
                    "Follow the template in the system prompt verbatim."
                )
        if bindings.intake is not None:
            _enforce_public_text(bindings, "gh_open_pr", args, title, body, commits=True)
        elif template.require_closing_keyword:
            # GitHub closes the linked issue on merge only when one of
            # `Fixes / Closes / Resolves #<n>` is present in the PR body.
            n = _require_issue(bindings).number
            accepted = [f"{kw} #{n}" for kw in ("Fixes", "Closes", "Resolves", "fixes", "closes", "resolves")]
            if not any(form in body for form in accepted):
                _raise_command(
                    f"PR body must include `Fixes #{n}` (or `Closes #{n}` / `Resolves #{n}`) so "
                    "GitHub auto-closes the issue when the PR merges. Put it at the end of the "
                    "PR body per the template."
                )
        body = _publish_body_images(bindings, "gh_open_pr", args, body)
        # Gates run against the tree that is actually published, after any
        # mutating gate's amend, so a red PR cannot be created.
        _run_pre_publish_gates(bindings, args, tool_name="gh_open_pr", stage="open_pr", stage_label="open PR")
        # Make sure the branch is pushed (idempotent) using the same preflight as gh_push_branch.
        _guarded_push_branch(bindings, args, "gh_open_pr", bindings.workspace.branch)
        base = _publish_base(bindings, args)
        was_needs_info = False if bindings.intake is not None else _issue_needs_info(bindings)
        default_draft = bindings.intake.draft_pr if bindings.intake is not None else False
        try:
            pr = _run_coro(
                bindings.loop,
                bindings.github.open_pull_request(
                    repo=bindings.repo.full_name,
                    head=bindings.workspace.branch,
                    base=base,
                    title=title,
                    body=body,
                    draft=bool(args.get("draft", default_draft)),
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_open_pr", args, error=str(exc))
            _raise_command(f"GitHub rejected PR: {exc.status} {exc.message}")
        if bindings.intake is not None:
            bindings.intake.pr_number = pr.number
            bindings.intake.pr_url = pr.html_url
            bindings.intake.pr_title = title
            bindings.db.upsert_issue(
                key=issue_key(bindings.repo.full_name, pr.number),
                repo=bindings.repo.full_name,
                number=pr.number,
                state="opened",
                branch=bindings.workspace.branch,
                session_dir=str(bindings.workspace.session_dir),
                pr_number=pr.number,
            )
            needs_info_label_cleared = False
        else:
            bindings.db.set_issue_pr(bindings.issue_key, pr.number)
            bindings.db.set_issue_state(bindings.issue_key, "opened")
            needs_info_label_cleared = _remove_needs_info_label(bindings) if was_needs_info else False
        artifact = bindings.workspace.artifacts_dir / "pr.json"
        write_as_slot(
            artifact,
            json.dumps(
                {
                    "repo": pr.repo,
                    "number": pr.number,
                    "url": pr.html_url,
                    "head": pr.head_ref,
                    "base": pr.base_ref,
                },
                indent=2,
            ),
            bindings.slot_uid,
            slot_group=_slot_group(bindings),
        )
        result: dict[str, Any] = {"pr_number": pr.number, "url": pr.html_url}
        if needs_info_label_cleared:
            result["cleared_needs_info"] = True
        _audit(bindings, "gh_open_pr", args, result=result)
        return f"opened #{pr.number}: {pr.html_url}"

    return host_tool(
        name="gh_open_pr",
        description=_tool_description(bindings, "gh_open_pr"),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_open_pr", "body"),
                },
                "base": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_open_pr", "base"),
                },
                "draft": {"type": "boolean", "default": False},
                "skip_gates": _skip_gates_param(bindings, "gh_open_pr"),
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- gh_request_review ----------
def _build_request_review(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        reviewers = args.get("reviewers") or []
        assignees = args.get("assignees") or []
        if not isinstance(reviewers, list) or not isinstance(assignees, list):
            _raise_command("gh_request_review expects 'reviewers' and 'assignees' to be arrays of logins.")
        if bindings.intake is not None and bindings.intake.pr_number is not None:
            pr_number = bindings.intake.pr_number
        else:
            issue_row = bindings.db.get_issue(bindings.issue_key)
            pr_number = issue_row.pr_number if issue_row else None
        if pr_number is None:
            _raise_command("no PR recorded for this issue yet; call gh_open_pr first.")
        try:
            if reviewers:
                _run_coro(
                    bindings.loop,
                    bindings.github.request_reviewers(
                        repo=bindings.repo.full_name,
                        pr_number=pr_number,
                        reviewers=[str(r) for r in reviewers],
                    ),
                )
            if assignees:
                _run_coro(
                    bindings.loop,
                    bindings.github.add_assignees(
                        bindings.repo.full_name,
                        pr_number,
                        [str(a) for a in assignees],
                    ),
                )
        except GitHubError as exc:
            _audit(bindings, "gh_request_review", args, error=str(exc))
            _raise_command(f"GitHub rejected review request: {exc.status} {exc.message}")
        _audit(bindings, "gh_request_review", args, result={"pr": pr_number})
        return f"updated review/assignees on #{pr_number}"

    return host_tool(
        name="gh_request_review",
        description=_tool_description(bindings, "gh_request_review"),
        parameters={
            "type": "object",
            "properties": {
                "reviewers": {"type": "array", "items": {"type": "string"}},
                "assignees": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- repro_record ----------
def _build_repro_record(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        title = args.get("title")
        command = args.get("command")
        output = args.get("output")
        exit_code = args.get("exit_code")
        if not isinstance(title, str) or not title.strip():
            _raise_command("repro_record requires a non-empty 'title'.")
        if not isinstance(command, str) or not command.strip():
            _raise_command("repro_record requires a non-empty 'command'.")
        if not isinstance(output, str):
            _raise_command("repro_record requires 'output' (may be empty string).")
        if not isinstance(exit_code, int):
            _raise_command("repro_record requires an integer 'exit_code'.")
        slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:48] or "repro"
        ts = int(time.time())
        target = bindings.workspace.repro_dir / f"{ts}-{slug}.md"
        write_as_slot(
            target,
            f"# {title}\n\n"
            f"- exit_code: {exit_code}\n"
            f"- command:\n\n```\n{command}\n```\n\n"
            f"## Output\n\n```\n{output}\n```\n",
            bindings.slot_uid,
            slot_group=_slot_group(bindings),
        )
        result: dict[str, Any] = {"path": str(target.relative_to(bindings.workspace.root))}
        if _advance_needs_info(bindings, "reproducing"):
            result["cleared_needs_info"] = True
        _audit(bindings, "repro_record", args, result=result)
        return "recorded"

    return host_tool(
        name="repro_record",
        description=_tool_description(bindings, "repro_record"),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "command": {"type": "string"},
                "output": {"type": "string"},
                "exit_code": {"type": "integer"},
                "reproduced": {
                    "type": "boolean",
                    "description": _param_description(bindings, "repro_record", "reproduced"),
                },
            },
            "required": ["title", "command", "output", "exit_code"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- mark_unable_to_reproduce ----------
def _add_needs_info_label(bindings: ToolBindings, label: str, result: dict[str, Any]) -> None:
    try:
        labels = _run_coro(
            bindings.loop,
            bindings.github.add_issue_labels(bindings.repo.full_name, _require_issue(bindings).number, [label]),
        )
        result["labels"] = list(labels)
    except GitHubError as exc:
        # Some repos have not created the optional status label yet. The
        # durable behavior is the non-terminal sqlite state plus the visible
        # info-request comment, so label setup must not block resumption.
        log.warning("needs-info label failed", extra={"issue": bindings.issue_key, "err": str(exc)})
        result["label_error"] = f"{exc.status} {exc.message}"
    except Exception as exc:  # noqa: BLE001 - best-effort optional label setup
        error = _optional_label_error(exc)
        log.warning("needs-info label failed", extra={"issue": bindings.issue_key, "err": error})
        result["label_error"] = error


def _build_mark_unable(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        diagnosis = args.get("diagnosis")
        needed = args.get("info_needed")
        if not isinstance(diagnosis, str) or not diagnosis.strip():
            _raise_command("mark_unable_to_reproduce requires a 'diagnosis'.")
        if not isinstance(needed, str) or not needed.strip():
            _raise_command("mark_unable_to_reproduce requires 'info_needed' explaining what to ask for.")
        body = persona.unable_to_reproduce_comment(
            diagnosis=diagnosis,
            info_needed=needed,
            profile=bindings.repo_profile,
        )
        try:
            comment = _run_coro(
                bindings.loop,
                bindings.github.post_comment(bindings.repo.full_name, _require_issue(bindings).number, body),
            )
        except GitHubError as exc:
            _audit(bindings, "mark_unable_to_reproduce", args, error=str(exc))
            _raise_command(f"GitHub rejected comment: {exc.status} {exc.message}")
        result: dict[str, Any] = {"comment_id": comment.id, "state": "needs_info"}
        needs_info_label = bindings.repo_profile.triage.needs_info_label
        if needs_info_label is not None:
            _add_needs_info_label(bindings, needs_info_label, result)
        bindings.db.set_issue_state(bindings.issue_key, "needs_info")
        _audit(bindings, "mark_unable_to_reproduce", args, result=result)
        return f"posted needs-info comment id={comment.id}"

    return host_tool(
        name="mark_unable_to_reproduce",
        description=_tool_description(bindings, "mark_unable_to_reproduce"),
        parameters={
            "type": "object",
            "properties": {
                "diagnosis": {"type": "string"},
                "info_needed": {"type": "string"},
            },
            "required": ["diagnosis", "info_needed"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- abort_task ----------
def _build_abort_task(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            _raise_command("abort_task requires a non-empty 'reason' string.")
        reason = reason.strip()
        # Audit FIRST so the diagnosis is durable even if anything below
        # races against the imminent omp teardown.
        _audit(bindings, "abort_task", args, result={"reason": reason})
        log.warning(
            "task_aborted",
            extra={"issue": bindings.issue_key, "reason": reason},
        )
        if bindings.release is not None:
            bindings.db.set_release_state(bindings.release.key, "failed", error=reason)
        else:
            bindings.db.set_issue_state(bindings.issue_key, "abandoned")
        if bindings.abort is not None:
            bindings.abort.signal(reason)
        return "aborted"

    return host_tool(
        name="abort_task",
        description=_tool_description(bindings, "abort_task"),
        parameters={
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- request_build_slot ----------
def _build_request_build_slot(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Move a light run to a regular slot, where the same session can build native code."""

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            _raise_command("request_build_slot requires a non-empty 'reason' string.")
        if not bindings.light or bindings.abort is None:
            _audit(bindings, "request_build_slot", args, result={"skipped": "regular_slot"})
            return "This run already has a regular slot: native builds work here."
        bindings.abort.build_slot_requested = True
        _audit(bindings, "request_build_slot", args, result={"moving": True})
        return "Granted. This turn ends now and the session continues in a regular slot, where native builds work."

    return host_tool(
        name="request_build_slot",
        description=_tool_description(bindings, "request_build_slot"),
        parameters={
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- run_code ----------
_RUN_CODE_TIMEOUT = 600.0
_RUN_CODE_MAX_TIMEOUT = 3600.0


def _open_code_copy(bindings: ToolBindings, settings: Settings, tenant: code_user.Lease) -> tuple[ToolBindings, str]:
    """Copy a contributor's checkout for its code user and run the repo's setup there.

    Returns the bindings that run commands in the copy, and what went wrong during setup.
    """
    refs = [bindings.repo.default_branch]
    with suppress(GitHubError):
        pr = _run_coro(
            bindings.loop,
            bindings.github.get_pull_request(bindings.repo.full_name, bindings.default_comment_number),
        )
        refs.append(pr.base_ref)
    uid = code_user.code_uid(tenant.slot_uid)
    with tenant.held():
        copy = code_user.open_copy(
            bindings.workspace,
            workspace_root=settings.workspace_root,
            slot_uid=tenant.slot_uid,
            refs=[f"refs/remotes/origin/{ref}" for ref in refs],
        )
        populate_artifact_caches(
            bindings.artifact_cache,
            copy,
            profile=bindings.repo_profile,
            slot_uid=uid,
            keyed_by=(bindings.workspace.repo_dir, tenant.slot_uid),
        )
    code = replace(bindings, workspace=copy, slot_uid=uid, code_lease=tenant)
    try:
        bootstrap_workspace(code)
    except code_user.LeaseExpired:
        raise
    except RuntimeError as exc:
        return code, f"setup of this copy failed, so dependencies may be missing: {exc}\n\n"
    return code, ""


def _build_run_code(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Run a shell command on a contributor's code, away from the agent and its credentials."""
    code: ToolBindings | None = None
    tenant = code_user.lease(bindings.slot_uid) if bindings.review_mode and bindings.slot_uid is not None else None
    # Every command ends with killing all of the code user's processes.
    one_at_a_time = threading.Lock()

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        nonlocal code

        def refuse(msg: str) -> NoReturn:
            _audit(bindings, "run_code", args, error=msg)
            _raise_command(msg)

        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            refuse("run_code requires a non-empty 'command' string.")
        if not bindings.review_mode:
            refuse("run_code only runs code of contributors' pull requests; use your own shell here.")
        settings = bindings.settings
        if settings is None or tenant is None or not _slot_permissions_active(tenant.slot_uid):
            refuse("run_code is unavailable: this deployment runs without slot isolation. Review by reading.")
        wanted = args.get("timeout_seconds")
        timeout = min(float(wanted), _RUN_CODE_MAX_TIMEOUT) if isinstance(wanted, (int, float)) else _RUN_CODE_TIMEOUT
        if timeout <= 0:
            refuse("run_code: 'timeout_seconds' must be positive.")

        with one_at_a_time:
            notice = ""
            if code is None:
                try:
                    code, notice = _open_code_copy(bindings, settings, tenant)
                except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                    refuse(f"run_code could not copy the checkout: {exc}")
            guard = build_guard_env(settings.toolchains_root) if bindings.light else None
            try:
                proc = _run_repo_command(code, ["bash", "-c", command], timeout=timeout, extra_env=guard)
                outcome, output = f"exit code {proc.returncode}", proc.stdout
            except subprocess.TimeoutExpired as exc:
                outcome, output = f"killed after {timeout:.0f}s", exc.output
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                refuse(f"run_code failed: {exc}")
        _audit(bindings, "run_code", args, result={"outcome": outcome})
        return f"{notice}{outcome}\n{_format_process_output(output, None)}"

    return host_tool(
        name="run_code",
        description=_tool_description(bindings, "run_code"),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": _param_description(bindings, "run_code", "command")},
                "timeout_seconds": {
                    "type": "number",
                    "description": _param_description(bindings, "run_code", "timeout_seconds"),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- read_file, search_files, list_files ----------
# How the agent reads a contributor's checkout. omp's own file tools open any
# path the slot user can, including omp's own environment and session. These
# read only the objects of the head commit, so there is no path to leave by.
_HEAD_GIT_TIMEOUT = 60.0
_HEAD_CHUNK = 64 * 1024
_HEAD_OUTPUT_LIMIT = 30_000
_HEAD_LINE_LIMIT = 2_000
_HEAD_NAME_LIMIT = 4_096
_SEARCH_LINE_LIMIT = 500
_SEARCH_MAX_MATCHES = 200
_LIST_MAX_NAMES = 1_000
# git calls a file binary when its first 8000 bytes hold a NUL.
_BINARY_PROBE = 8_000
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_NAME_SUFFIXES = {"040000": "/", "120000": " (symlink)", "160000": " (submodule)"}


def _head_git(bindings: ToolBindings, args: list[str], *, ok: tuple[int, ...] = (0,)) -> Iterator[bytes]:
    """Stream the output of a git command as the slot; closing the generator kills git.

    git runs inside `.git` and without an index, away from the pull request's
    `.gitattributes`: those could declare source files binary and so hide them
    from a search.
    """
    cmd = ["git", "--git-dir=.", "--bare", *args]
    repo_dir = bindings.workspace.repo_dir
    expired = threading.Event()
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_dir / ".git",
            # No such index exists, which git takes for an empty one. Some newer gits
            # read attributes from HEAD in a bare repository.
            env=git_env(repo_dir) | {"GIT_INDEX_FILE": "no-index", "GIT_ATTR_SOURCE": _EMPTY_TREE},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            **_slot_subprocess_kwargs(bindings.slot_uid, slot_group=_slot_group(bindings)),
        )
        assert proc.stdout is not None

        def expire() -> None:
            expired.set()
            proc.kill()

        timer = threading.Timer(_HEAD_GIT_TIMEOUT, expire)
        timer.daemon = True
        timer.start()
        try:
            while chunk := proc.stdout.read(_HEAD_CHUNK):
                yield chunk
            code = proc.wait()
        finally:
            timer.cancel()
            proc.kill()
            proc.stdout.close()
            proc.wait()
        if expired.is_set():
            raise subprocess.TimeoutExpired(cmd, _HEAD_GIT_TIMEOUT)
        if code not in ok:
            errors.seek(0)
            raise GitCommandError(cmd, code, "", errors.read(2_000).decode("utf-8", "replace"))


def _head_fields(chunks: Iterable[bytes], delimiters: tuple[bytes, ...], limit: int) -> Iterator[tuple[bytes, bool]]:
    """Split a stream into fields ended by each delimiter in turn.

    Yields at most `limit` bytes of each field and whether more was dropped, so
    one endless line cannot fill the memory.
    """
    kept = bytearray()
    size = 0
    turn = 0
    for chunk in chunks:
        at = 0
        while True:
            end = chunk.find(delimiters[turn], at)
            stop = len(chunk) if end < 0 else end
            kept += chunk[at : min(stop, at + limit - len(kept))]
            size += stop - at
            if end < 0:
                break
            yield bytes(kept), size > limit
            kept.clear()
            size = 0
            turn = (turn + 1) % len(delimiters)
            at = end + 1
    if size:
        yield bytes(kept), size > limit


def _head_path(value: Any) -> str:
    """Normalize a repository-relative path or glob; the repository root is ''."""
    if not isinstance(value, str):
        raise ValueError("the path must be a string.")
    _require_argv_text(value)
    if value.startswith("/"):
        raise ValueError("give a path relative to the repository root; only files of the pull request can be read.")
    parts = [part for part in value.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ValueError("'..' is not allowed; give a path relative to the repository root.")
    return "/".join(parts)


def _require_argv_text(value: str) -> None:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("the argument is not valid Unicode text.") from None
    if b"\0" in encoded:
        raise ValueError("the argument contains a NUL character.")


def _head_pathspec(value: Any) -> list[str]:
    """Arguments limiting git to a path or glob. git reads no magic after the prefix given here."""
    path = _head_path(value) if value is not None else ""
    return ["--", f":(glob){path}"] if path else ["--"]


def _shown_name(name: bytes) -> str:
    """A file name on one line; quoted when it holds a newline or other invisible characters."""
    text = name.decode("utf-8", "replace")
    return text if text.isprintable() else json.dumps(text)


def _shown_line(line: bytes, cut: bool) -> str:
    return line.decode("utf-8", "replace") + (" … [line cut]" if cut else "")


def _render_names(entries: Iterable[tuple[str, bytes]]) -> tuple[list[str], int]:
    """Lines for the (mode, name) pairs that fit in one answer, and how many there are in all."""
    lines: list[str] = []
    used = total = 0
    for mode, name in entries:
        total += 1
        if len(lines) < _LIST_MAX_NAMES and used < _HEAD_OUTPUT_LIMIT:
            line = _shown_name(name) + _NAME_SUFFIXES.get(mode, "")
            lines.append(line)
            used += len(line) + 1
    return lines, total


def _line_number(args: Mapping[str, Any], name: str) -> int | None:
    value = args.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"'{name}' must be a line number, starting at 1.")
    return value


def _read_head_file(bindings: ToolBindings, args: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    path = _head_path(args.get("path"))
    start = _line_number(args, "start_line") or 1
    end = _line_number(args, "end_line")
    if end is not None and end < start:
        raise ValueError("'end_line' is before 'start_line'.")

    mode, kind, oid, size = "040000", "tree", "HEAD", "-"
    if path:
        lookup = ["--literal-pathspecs", "ls-tree", "-z", "-l", "HEAD", "--", path]
        with closing(_head_git(bindings, lookup)) as chunks:
            entry = next(_head_fields(chunks, (b"\0",), _HEAD_NAME_LIMIT), None)
        if entry is None:
            raise ValueError(f"the pull request's head commit has no {path!r}.")
        mode, kind, oid, size = entry[0].partition(b"\t")[0].decode("ascii").split()
    name = _shown_name(path.encode("utf-8")) or "."

    if kind == "commit":
        return f"{name} is a submodule at commit {oid}; its files are not in this repository.", {"kind": "submodule"}
    if kind == "tree":
        with closing(_head_git(bindings, ["ls-tree", "-z", oid])) as chunks:
            entries = (field.partition(b"\t") for field, _ in _head_fields(chunks, (b"\0",), _HEAD_NAME_LIMIT))
            names, total = _render_names((meta[:6].decode("ascii"), entry_name) for meta, _, entry_name in entries)
        note = [] if len(names) == total else [f"[{total - len(names)} more; use list_files with a glob]"]
        return "\n".join([f"{name} is a directory with {total} entries:", *names, *note]), {"kind": "directory"}

    with closing(_head_git(bindings, ["cat-file", "blob", oid])) as chunks:
        first = next(chunks, b"")
        if mode == "120000":
            target = _shown_name(first[:_HEAD_NAME_LIMIT])
            return f"{name} is a symlink to {target} (not followed).", {"kind": "symlink"}
        if not first:
            return f"{name} is empty.", {"kind": "file", "lines": 0}
        if b"\0" in first[:_BINARY_PROBE]:
            return f"{name} is a binary file of {size} bytes.", {"kind": "binary"}
        lines: list[str] = []
        used = number = 0
        note = ""
        for number, (line, cut) in enumerate(_head_fields(chain((first,), chunks), (b"\n",), _HEAD_LINE_LIMIT), 1):
            if number < start:
                continue
            if end is not None and number > end:
                break
            if used >= _HEAD_OUTPUT_LIMIT:
                note = f"\n[output limit reached; read on with start_line={number}]"
                break
            lines.append(f"{number}:{_shown_line(line, cut)}")
            used += len(lines[-1]) + 1
    if not lines:
        raise ValueError(f"{name} has only {number} lines.")
    return f"{name} ({size} bytes)\n" + "\n".join(lines) + note, {"kind": "file", "lines": len(lines)}


def _search_head_files(bindings: ToolBindings, args: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("search_files requires a non-empty 'pattern'.")
    _require_argv_text(pattern)
    if "\n" in pattern:
        raise ValueError("'pattern' matches within one line and cannot contain a newline.")
    cmd = ["grep", "--perl-regexp", "--line-number", "--null", "-I", "--full-name", "--threads=2"]
    # The clone's config must not change the output format parsed below.
    cmd += ["--no-color", "--no-column", "--no-heading", "--no-break", "--no-textconv", "--no-recurse-submodules"]
    if args.get("ignore_case"):
        cmd.append("--ignore-case")
    cmd += ["-e", pattern, "HEAD", *_head_pathspec(args.get("path"))]

    lines: list[str] = []
    used = matches = 0
    note = ""
    current: bytes | None = None
    with closing(_head_git(bindings, cmd, ok=(0, 1))) as chunks:
        fields = _head_fields(chunks, (b"\0", b"\0", b"\n"), _HEAD_NAME_LIMIT)
        for (name, _), (number, _), (line, cut) in zip(fields, fields, fields, strict=False):
            if matches >= _SEARCH_MAX_MATCHES or used >= _HEAD_OUTPUT_LIMIT:
                note = f"\n[stopped after {matches} matches; narrow 'pattern' or 'path' to see the rest]"
                break
            if name != current:
                current = name
                lines.append(_shown_name(name.removeprefix(b"HEAD:")))
                used += len(lines[-1]) + 1
            cut = cut or len(line) > _SEARCH_LINE_LIMIT
            lines.append(f"{number.decode('ascii')}:{_shown_line(line[:_SEARCH_LINE_LIMIT], cut)}")
            used += len(lines[-1]) + 1
            matches += 1
    if not matches:
        return "No matches in the pull request's head commit.", {"matches": 0}
    return "\n".join(lines) + note, {"matches": matches}


def _list_head_files(bindings: ToolBindings, args: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    # `ls-tree` knows no globs; comparing with the empty tree lists every file and does.
    cmd = ["diff-tree", "-r", "-z", "--raw", "--no-renames", _EMPTY_TREE, "HEAD", *_head_pathspec(args.get("glob"))]
    with closing(_head_git(bindings, cmd)) as chunks:
        fields = _head_fields(chunks, (b"\0",), _HEAD_NAME_LIMIT)
        # Each name follows a field like `:000000 100644 <old id> <new id> A`.
        names, total = _render_names(
            (meta.split()[1].decode("ascii"), name) for (meta, _), (name, _) in zip(fields, fields, strict=False)
        )
    if not total:
        return "No files match in the pull request's head commit.", {"files": 0}
    note = [] if len(names) == total else [f"[{total - len(names)} more; narrow 'glob' to see them]"]
    return "\n".join([*names, *note]), {"files": total}


def _build_head_tools(bindings: ToolBindings) -> tuple[HostTool[Any, Any], ...]:
    def tool(
        name: str,
        run: Callable[[ToolBindings, Mapping[str, Any]], tuple[str, dict[str, Any]]],
        parameters: Mapping[str, str],
        required: list[str],
    ) -> HostTool[Any, Any]:
        def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
            try:
                text, summary = run(bindings, args)
            except subprocess.TimeoutExpired:
                error = f"{name} was stopped after {_HEAD_GIT_TIMEOUT:.0f}s; use a simpler pattern or a narrower path."
            except GitCommandError as exc:
                error = f"{name} failed: {exc.stderr.strip() or exc}"
            except (OSError, ValueError) as exc:
                error = f"{name}: {exc}"
            else:
                _audit(bindings, name, args, result=summary)
                return text
            _audit(bindings, name, args, error=error)
            _raise_command(error)

        return host_tool(
            name=name,
            description=_tool_description(bindings, name),
            parameters={
                "type": "object",
                "properties": {
                    key: {"type": kind, "description": _param_description(bindings, name, key)}
                    for key, kind in parameters.items()
                },
                "required": required,
                "additionalProperties": False,
            },
            execute=execute,
        )

    return (
        tool(
            "read_file",
            _read_head_file,
            {"path": "string", "start_line": "integer", "end_line": "integer"},
            ["path"],
        ),
        tool(
            "search_files",
            _search_head_files,
            {"pattern": "string", "path": "string", "ignore_case": "boolean"},
            ["pattern"],
        ),
        tool("list_files", _list_head_files, {"glob": "string"}, []),
    )


# ---------- fetch_issue_thread ----------
def _build_fetch_thread(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Read an issue/PR thread of the current repo: the originating issue, or
    `number` (e.g. a duplicate candidate) so triage compares bodies, not titles."""

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        number = args["number"] if isinstance(args.get("number"), int) else _require_issue(bindings).number
        try:
            issue = _run_coro(bindings.loop, bindings.github.get_issue(bindings.repo.full_name, number))
            comments = _run_coro(bindings.loop, bindings.github.list_comments(bindings.repo.full_name, number))
        except GitHubError as exc:
            _audit(bindings, "fetch_issue_thread", args, error=str(exc))
            _raise_command(f"GitHub fetch failed: {exc.status} {exc.message}")
        kind = "PR" if issue.is_pull_request else "issue"
        state = f"{issue.state}, {issue.state_reason}" if issue.state_reason else issue.state
        lines = [
            f"# {issue.repo}#{issue.number} ({kind}, {state})",
            f"title: {issue.title}",
            f"author: @{issue.author}",
            f"labels: {', '.join(issue.labels) if issue.labels else '(none)'}",
            "",
            "## Body",
            issue.body.strip() or "(empty)",
            "",
            f"## Comments ({len(comments)})",
        ]
        for c in comments:
            lines.extend(["", f"### @{c.author} at {c.created_at}", c.body.strip()])
        rendered = "\n".join(lines)
        _audit(bindings, "fetch_issue_thread", args, result={"comments": len(comments)})
        return rendered

    return host_tool(
        name="fetch_issue_thread",
        description=_tool_description(bindings, "fetch_issue_thread"),
        parameters={
            "type": "object",
            "properties": {
                "number": {
                    "type": "integer",
                    "description": _param_description(bindings, "fetch_issue_thread", "number"),
                },
            },
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- gh_search_issues ----------
_REPO_QUALIFIER_RE = re.compile(r"(?i)\brepo:")


def _render_search_matches(
    query: str, repo: str, rows: list[tuple[bool, int, str, str, str, tuple[str, ...], str]]
) -> str:
    """Render (is_pr, number, state_display, title, author, labels, updated) rows."""
    lines = [f"# {len(rows)} match(es) for {query!r} in {repo}"]
    for is_pr, number, state, title, author, labels, updated in rows:
        kind = "PR" if is_pr else "issue"
        label_sfx = f" [{', '.join(labels)}]" if labels else ""
        lines.append(f"- #{number} ({kind}, {state}) {title} — @{author}, updated {updated[:10]}{label_sfx}")
    return "\n".join(lines)


def _build_search_issues(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Issue/PR search scoped to the current repo, served from the local index.

    Exists so triage can find duplicates and already-merged fixes instead of
    classifying blind. Queries hit the webhook-fed SQLite FTS index (zero API
    cost); the GitHub search API is only used before the repo's first
    reconcile completes. The inbound issue is filtered out of results.
    """

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            msg = "gh_search_issues requires a non-empty 'query'."
            _audit(bindings, "gh_search_issues", args, error=msg)
            _raise_command(msg)
        query = query.strip()
        if _REPO_QUALIFIER_RE.search(query):
            msg = "gh_search_issues scopes to the current repo automatically; drop the 'repo:' qualifier."
            _audit(bindings, "gh_search_issues", args, error=msg)
            _raise_command(msg)
        limit_raw = args.get("limit")
        limit = max(1, min(int(limit_raw), 20)) if isinstance(limit_raw, int) else 10
        repo = bindings.repo.full_name

        rows: list[tuple[bool, int, str, str, str, tuple[str, ...], str]]
        if bindings.db.issue_index_watermark(repo) is not None:
            parsed = parse_search_query(query)
            entries = bindings.db.search_issue_index(
                repo,
                keywords=parsed.keywords,
                is_pr=parsed.is_pr,
                state=parsed.state,
                merged=parsed.merged,
                label=parsed.label,
                author=parsed.author,
                limit=limit + 1,  # headroom for the self-filter below
            )
            entries = [e for e in entries if e.is_pull_request or e.number != _require_issue(bindings).number][:limit]
            rows = [
                (e.is_pull_request, e.number, entry_state(e), e.title, e.author, e.labels, e.updated_at)
                for e in entries
            ]
            source = "local"
        else:
            # Index not backfilled yet — fall through to the GitHub search API.
            try:
                found = _run_coro(
                    bindings.loop,
                    bindings.github.search_issues(repo, query, limit=limit),
                )
            except GitHubError as exc:
                _audit(bindings, "gh_search_issues", args, error=str(exc))
                _raise_command(f"GitHub search failed: {exc.status} {exc.message}")
            found = [s for s in found if s.is_pull_request or s.number != _require_issue(bindings).number]
            rows = [
                (
                    s.is_pull_request,
                    s.number,
                    f"{s.state} ({s.state_reason})" if s.state_reason else s.state,
                    s.title,
                    s.author,
                    s.labels,
                    s.updated_at,
                )
                for s in found
            ]
            source = "remote"
        if not rows:
            _audit(bindings, "gh_search_issues", args, result={"matches": 0, "source": source})
            return f"No issues or PRs in {repo} match {query!r}."
        _audit(bindings, "gh_search_issues", args, result={"matches": len(rows), "source": source})
        return _render_search_matches(query, repo, rows)

    return host_tool(
        name="gh_search_issues",
        description=_tool_description(bindings, "gh_search_issues"),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_search_issues", "query"),
                },
                "limit": {
                    "type": "integer",
                    "description": _param_description(bindings, "gh_search_issues", "limit"),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- search_commits ----------
_COMMIT_SEARCH_TIMEOUT_SECONDS = 120.0


def _default_branch_rev(bindings: ToolBindings) -> str:
    """`origin/<default>` when the worktree has it, else `HEAD` (branched from the default)."""
    rev = f"origin/{bindings.repo.default_branch}"
    probe = _run_repo_command(bindings, ["git", "rev-parse", "--verify", "--quiet", rev], timeout=30.0)
    return rev if probe.returncode == 0 else "HEAD"


def _build_search_commits(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Local `git log` search over the default branch's history.

    Two modes: `message` greps commit subjects/bodies (case-insensitive
    regex), `patch` runs the pickaxe (`-S`) to find commits whose diff adds or
    removes the literal string — the sharp tool for "was this already fixed".
    The search interface (query in, ranked commits out) is deliberately opaque
    about its backend so a semantic index can replace git plumbing later.
    """

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            msg = "search_commits requires a non-empty 'query'."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        query = query.strip()
        mode = args.get("mode") or "message"
        if mode not in ("message", "patch"):
            msg = "search_commits 'mode' must be 'message' or 'patch'."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        limit_raw = args.get("limit")
        limit = max(1, min(int(limit_raw), 30)) if isinstance(limit_raw, int) else 10
        paths = [p for p in (args.get("paths") or ()) if isinstance(p, str) and p.strip()]

        rev = _default_branch_rev(bindings)
        cmd = ["git", "log", rev, "-n", str(limit), "--date=short", "--pretty=format:%h %ad %an — %s"]
        if mode == "message":
            cmd += [f"--grep={query}", "--regexp-ignore-case"]
        else:
            cmd += ["-S", query]
        if paths:
            cmd += ["--", *paths]
        try:
            proc = _run_repo_command(bindings, cmd, timeout=_COMMIT_SEARCH_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            msg = f"search_commits timed out after {_COMMIT_SEARCH_TIMEOUT_SECONDS:.0f}s; narrow with 'paths' or a shorter history window."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        if proc.returncode != 0:
            msg = f"git log failed: {(proc.stderr or proc.stdout).strip()[:500]}"
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        out = proc.stdout.strip()
        if not out:
            _audit(bindings, "search_commits", args, result={"matches": 0})
            return f"No commits on {rev} match {query!r} (mode={mode})."
        matches = out.splitlines()
        _audit(bindings, "search_commits", args, result={"matches": len(matches)})
        header = f"# {len(matches)} commit(s) on {rev} matching {query!r} (mode={mode})"
        return "\n".join([header, *matches])

    return host_tool(
        name="search_commits",
        description=_tool_description(bindings, "search_commits"),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": _param_description(bindings, "search_commits", "query"),
                },
                "mode": {
                    "type": "string",
                    "enum": ["message", "patch"],
                    "description": _param_description(bindings, "search_commits", "mode"),
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": _param_description(bindings, "search_commits", "paths"),
                },
                "limit": {
                    "type": "integer",
                    "description": _param_description(bindings, "search_commits", "limit"),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- search_notes ----------
def _build_search_notes(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Query durable per-repo notes by path overlap and/or FTS keywords."""

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        raw_paths = args.get("paths")
        if raw_paths is not None and not isinstance(raw_paths, list):
            msg = "search_notes 'paths' must be an array of strings."
            _audit(bindings, "search_notes", args, error=msg)
            _raise_command(msg)
        paths = [p.strip() for p in (raw_paths or ()) if isinstance(p, str) and p.strip()]
        raw_query = args.get("query")
        if raw_query is not None and not isinstance(raw_query, str):
            msg = "search_notes 'query' must be a string."
            _audit(bindings, "search_notes", args, error=msg)
            _raise_command(msg)
        query = (raw_query or "").strip()
        if not paths and not query:
            msg = "search_notes requires at least one of 'paths' or 'query'."
            _audit(bindings, "search_notes", args, error=msg)
            _raise_command(msg)
        limit_raw = args.get("limit")
        limit = max(1, min(int(limit_raw), 20)) if isinstance(limit_raw, int) and not isinstance(limit_raw, bool) else 8

        if not bindings.repo_profile.notes.enabled:
            _audit(bindings, "search_notes", args, result={"matches": 0, "note_ids": []})
            return "Repository notes are disabled for this repo."

        found: list[Any] = []
        seen: set[int] = set()
        if paths:
            for note in notes.relevant_notes_for_paths(bindings.db, bindings.repo.full_name, paths, limit=limit):
                if note.id not in seen:
                    seen.add(note.id)
                    found.append(note)
        if query and len(found) < limit:
            terms = [tok for tok in re.findall(r"[A-Za-z0-9_./-]{2,}", query) if tok]
            for note in bindings.db.search_repo_notes(
                bindings.repo.full_name, keywords=terms, status="active", limit=limit
            ):
                if note.id not in seen:
                    seen.add(note.id)
                    found.append(note)
                    if len(found) >= limit:
                        break

        note_ids = [note.id for note in found]
        bindings.consulted_note_ids.update(note_ids)
        bindings.db.increment_note_hits(note_ids)
        _audit(bindings, "search_notes", args, result={"matches": len(found), "note_ids": note_ids})
        if not found:
            return "No active repository notes match the requested paths/query."
        return notes.render_notes_markdown(
            found,
            header=f"# {len(found)} repository note(s) for `{bindings.repo.full_name}`",
        )

    return host_tool(
        name="search_notes",
        description=_tool_description(bindings, "search_notes"),
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": _param_description(bindings, "search_notes", "paths"),
                },
                "query": {
                    "type": "string",
                    "description": _param_description(bindings, "search_notes", "query"),
                },
                "limit": {
                    "type": "integer",
                    "description": _param_description(bindings, "search_notes", "limit"),
                },
            },
            "additionalProperties": False,
        },
        execute=execute,
    )


# ---------- gh_close_duplicate ----------
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _default_branch_commit(bindings: ToolBindings, ref: str) -> str | None:
    """Full SHA of `ref` when it names a commit on the default branch, else None."""
    if not _COMMIT_SHA_RE.fullmatch(ref):
        return None
    resolved = _run_repo_command(
        bindings, ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=30.0
    )
    if resolved.returncode != 0:
        return None
    sha = resolved.stdout.strip()
    on_default = _run_repo_command(
        bindings, ["git", "merge-base", "--is-ancestor", sha, _default_branch_rev(bindings)], timeout=30.0
    )
    return sha if on_default.returncode == 0 else None


def _build_close_duplicate(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Close the originating issue because another issue/PR tracks it or a commit already fixed it.

    Posts one comment headed `Duplicate of #N` (GitHub's duplicate-marking
    syntax, which links both threads) or `Fixed in <sha>`, labels it
    `duplicate`, then closes it with `state_reason` `duplicate` / `completed`.
    Refuses an issue whose live `state_reason` is `reopened`: a human reopen
    overrides a close, so the bot never re-closes what a maintainer reopened.
    """

    def refuse(args: Mapping[str, Any], message: str) -> NoReturn:
        _audit(bindings, "gh_close_duplicate", args, error=message)
        _raise_command(message)

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        if bindings.inbound_is_pr:
            refuse(args, "gh_close_duplicate closes issues only; this thread is a PR.")
        issue = _require_issue(bindings)
        row = bindings.db.get_issue(bindings.issue_key)
        if row is None or not row.classification:
            refuse(args, "Call classify_issue before gh_close_duplicate.")
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            refuse(args, "gh_close_duplicate requires a non-empty 'body'.")
        duplicate_of = args.get("duplicate_of")
        fixed_in = args.get("fixed_in")
        # Placeholder `0` / "" count as absent: some models fill every property.
        by_number = isinstance(duplicate_of, int) and duplicate_of > 0
        by_commit = isinstance(fixed_in, str) and bool(fixed_in.strip())
        if by_number == by_commit:
            refuse(args, "Pass exactly one of 'duplicate_of' (issue/PR number) or 'fixed_in' (commit SHA).")
        repo = bindings.repo.full_name

        if by_number:
            if duplicate_of == issue.number:
                refuse(args, f"'duplicate_of' must name another issue or PR, not #{duplicate_of} itself.")
            try:
                _run_coro(bindings.loop, bindings.github.get_issue(repo, duplicate_of))
            except GitHubError as exc:
                if exc.status == 404:
                    refuse(args, f"#{duplicate_of} is not an issue or PR in {repo}.")
                refuse(args, f"GitHub lookup of #{duplicate_of} failed: {exc.status} {exc.message}")
            header = f"Duplicate of #{duplicate_of}"
            reason = "duplicate"
        else:
            sha = _default_branch_commit(bindings, fixed_in.strip())
            if sha is None:
                refuse(
                    args,
                    f"{fixed_in!r} is not a commit on `{bindings.repo.default_branch}`; pass a SHA from search_commits.",
                )
            header = f"Fixed in {sha[:12]}"
            reason = "completed"

        try:
            live = _run_coro(bindings.loop, bindings.github.get_issue(repo, issue.number))
        except GitHubError as exc:
            refuse(args, f"GitHub fetch of #{issue.number} failed: {exc.status} {exc.message}")
        if live.state != "open":
            refuse(args, f"#{issue.number} is already closed.")
        if live.state_reason == "reopened":
            refuse(
                args,
                f"#{issue.number} was reopened after an earlier close, so it stays open. If it still "
                "duplicates another issue, say so in one gh_post_comment and leave the call to the maintainer.",
            )

        comment_body = persona.duplicate_close_comment(header=header, body=body.strip(), profile=bindings.repo_profile)
        try:
            comment = _run_coro(bindings.loop, bindings.github.post_comment(repo, issue.number, comment_body))
        except GitHubError as exc:
            refuse(args, f"GitHub rejected the comment: {exc.status} {exc.message}")
        try:
            duplicate_label = bindings.repo_profile.triage.duplicate_label
            if duplicate_label is not None and duplicate_label not in live.labels:
                _run_coro(bindings.loop, bindings.github.add_issue_labels(repo, issue.number, [duplicate_label]))
            _run_coro(bindings.loop, bindings.github.close_issue(repo, issue.number, reason=reason))
        except GitHubError as exc:
            refuse(
                args,
                f"Comment {comment.id} posted, but closing failed: {exc.status} {exc.message}. "
                "Do not call gh_close_duplicate again; the maintainer will close it.",
            )
        bindings.db.set_issue_classification(bindings.issue_key, "duplicate")
        _audit(bindings, "gh_close_duplicate", args, result={"comment_id": comment.id, "reason": reason})
        return f"#{issue.number} closed as {reason} ({header}); comment id={comment.id}. Nothing else to do."

    return host_tool(
        name="gh_close_duplicate",
        description=_tool_description(bindings, "gh_close_duplicate"),
        parameters={
            "type": "object",
            "properties": {
                "duplicate_of": {
                    "type": "integer",
                    "description": _param_description(bindings, "gh_close_duplicate", "duplicate_of"),
                },
                "fixed_in": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_close_duplicate", "fixed_in"),
                },
                "body": {
                    "type": "string",
                    "description": _param_description(bindings, "gh_close_duplicate", "body"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=execute,
    )


_CLOSING_ISSUE_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.IGNORECASE)


_DISMISS_RESOLUTIONS = ("already_fixed", "duplicate", "unreproducible", "not_actionable")


def _diagnostic_tokens(bindings: ToolBindings) -> tuple[str, ...] | None:
    """What public text of this run must not contain, or None when no diagnostic is involved.

    A follow-up on a pull request that an intake run opened resumes that run's
    session, so it still knows the diagnostic.
    """
    if bindings.intake is not None:
        return bindings.intake.forbidden_tokens
    number = bindings.workspace.issue_number
    item = bindings.db.get_intake_item_by_pr(bindings.repo.full_name, number) if isinstance(number, int) else None
    if item is None:
        return None
    base_url = (
        resolve_intake_runtime(bindings.settings, bindings.db, item.repo).base_url
        if bindings.settings is not None
        else None
    )
    return public_forbidden_tokens(item, base_url)


def _enforce_public_text(
    bindings: ToolBindings, tool_name: str, args: Mapping[str, Any], *texts: str, commits: bool = False
) -> None:
    """Refuse to publish `texts`, and with `commits` the bot's commit messages, that give a diagnostic away."""
    forbidden = _diagnostic_tokens(bindings)
    if forbidden is None:
        return
    findings = check_public_text_for_leaks("\n".join(texts), forbidden_tokens=forbidden)
    if commits:
        log_cmd = ["git", "log", f"origin/{bindings.repo.default_branch}..HEAD", "--format=%B"]
        # A maintainer's commits on the branch are not the bot's to reword.
        log_cmd += ["--fixed-strings", f"--author=<{bindings.author_email}>"]
        proc = _run_repo_command(bindings, log_cmd, timeout=15.0)
        if proc.returncode != 0:
            msg = f"refusing to publish: cannot read the branch's commit messages: {proc.stderr.strip()}"
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)
        findings += [
            f"commit message {f}" for f in check_public_text_for_leaks(proc.stdout, forbidden_tokens=forbidden)
        ]
    if findings:
        msg = (
            "refusing to publish: privacy/hygiene check failed ("
            + "; ".join(dict.fromkeys(findings))
            + "). Explain the defect from the code and your own reproduction, without personal data, internal "
            "identifiers, or mention of the diagnostic itself, then retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)


def _build_dismiss_diagnostic(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        if bindings.intake is None:
            msg = "dismiss_diagnostic is only available during crash/performance diagnostic tasks."
            _audit(bindings, "dismiss_diagnostic", args, error=msg)
            _raise_command(msg)
        resolution = args.get("resolution")
        reason = args.get("reason")
        if not isinstance(resolution, str) or resolution not in _DISMISS_RESOLUTIONS:
            _raise_command(f"dismiss_diagnostic 'resolution' must be one of {', '.join(_DISMISS_RESOLUTIONS)}.")
        if not isinstance(reason, str) or not reason.strip():
            _raise_command("dismiss_diagnostic requires a non-empty 'reason'.")
        cleaned_reason = reason.strip()[:512]
        bindings.intake.dismissed_resolution = resolution
        bindings.intake.dismissed_reason = cleaned_reason
        result = {"dismissed": True, "resolution": resolution, "reason": cleaned_reason}
        _audit(bindings, "dismiss_diagnostic", args, result=result)
        return f"dismissed diagnostic ({resolution}): {cleaned_reason}"

    return host_tool(
        name="dismiss_diagnostic",
        description=_tool_description(bindings, "dismiss_diagnostic"),
        parameters={
            "type": "object",
            "properties": {
                "resolution": {
                    "type": "string",
                    "enum": list(_DISMISS_RESOLUTIONS),
                    "description": _param_description(bindings, "dismiss_diagnostic", "resolution"),
                },
                "reason": {
                    "type": "string",
                    "description": _param_description(bindings, "dismiss_diagnostic", "reason"),
                },
            },
            "required": ["resolution", "reason"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _enforce_impl_authorization(
    bindings: ToolBindings,
    tool_name: str,
    args: Mapping[str, Any],
    *,
    action: str,
) -> None:
    """Refuse first publish on issue classes that require maintainer authorization."""
    if bindings.impl_authorized or bindings.intake is not None:
        return
    if bindings.db.has_authorized_impl_event(bindings.issue_key):
        return
    row = bindings.db.get_issue(bindings.issue_key)
    if row is not None:
        if row.pr_number is not None:
            return
        classification = row.classification
        if classification in bindings.repo_profile.triage.auto_pr_types:
            return
    else:
        classification = None
    classification_phrase = f"classified `{classification}`" if classification else "not classified"
    msg = (
        f"refusing to {action}: issue #{_require_issue(bindings).number} is {classification_phrase}; "
        "a repo OWNER or allowlisted maintainer must @-mention you with an explicit go-ahead "
        "before any branch/PR. Post your analysis with `gh_post_comment` and stop."
    )
    _audit(bindings, tool_name, args, error=msg)
    _raise_command(msg)


def _require_review_mode(bindings: ToolBindings, name: str, args: Mapping[str, Any]) -> None:
    if bindings.review_mode:
        return
    msg = f"{name} is only available during incoming PR review tasks."
    _audit(bindings, name, args, error=msg)
    _raise_command(msg)


def _format_pr_file(file: PullRequestFileInfo) -> str:
    return f"- `{file.path}` ({file.status}, +{file.additions}/-{file.deletions})"


def _build_fetch_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        _require_review_mode(bindings, "fetch_pr", args)
        pr_number = bindings.default_comment_number
        try:
            pr = _run_coro(bindings.loop, bindings.github.get_pull_request(bindings.repo.full_name, pr_number))
            files = _run_coro(bindings.loop, bindings.github.list_pr_files(bindings.repo.full_name, pr_number))
        except GitHubError as exc:
            _audit(bindings, "fetch_pr", args, error=str(exc))
            _raise_command(f"GitHub fetch failed: {exc.status} {exc.message}")
        linked = tuple(sorted({int(match.group(1)) for match in _CLOSING_ISSUE_RE.finditer(pr.body)}))
        lines = [
            f"# {pr.repo}#{pr.number} ({pr.state})",
            f"title: {pr.title or '(untitled)'}",
            f"author: @{pr.author}",
            f"head: {pr.head_repo or pr.repo}:{pr.head_ref}",
            f"base: {pr.base_ref}",
            f"url: {pr.html_url}",
            "",
            "## Body",
            pr.body.strip() or "(empty)",
            "",
            "## Linked issues",
            ", ".join(f"#{n}" for n in linked) if linked else "(none found in PR body)",
            "",
            f"## Changed files ({len(files)})",
        ]
        lines.extend(_format_pr_file(file) for file in files)
        rendered = "\n".join(lines)
        _audit(bindings, "fetch_pr", args, result={"files": len(files), "linked_issues": list(linked)})
        return rendered

    return host_tool(
        name="fetch_pr",
        description=_tool_description(bindings, "fetch_pr"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=execute,
    )


def _custom_dimension_properties(dimensions: Mapping[str, CustomLabelDimension]) -> dict[str, Any]:
    return {
        name: {
            "type": "string",
            "description": spec.description
            or f"Optional label starting with `{spec.prefix}`. Omit when not applicable.",
        }
        for name, spec in dimensions.items()
    }


def _custom_dimension_labels(args: Mapping[str, Any], dimensions: Mapping[str, CustomLabelDimension]) -> list[str]:
    labels: list[str] = []
    for name, spec in dimensions.items():
        value = args.get(name)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value.startswith(spec.prefix):
            continue
        if spec.parent_label:
            labels.append(spec.parent_label)
        labels.append(value)
    return labels


def _build_classify_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    pr_review = bindings.repo_profile.pr_review
    areas = bindings.repo_profile.effective_pr_review_areas()
    custom_dims = bindings.repo_profile.effective_pr_review_custom_dimensions()

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        _require_review_mode(bindings, "classify_pr", args)
        rank = args.get("rank")
        if pr_review.rank_labels and rank not in pr_review.rank_labels:
            msg = f"classify_pr 'rank' must be one of {pr_review.rank_labels}; got {rank!r}."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)
        pr_type = args.get("type")
        if pr_review.type_labels and pr_type not in pr_review.type_labels:
            msg = f"classify_pr 'type' must be one of {pr_review.type_labels}; got {pr_type!r}."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)
        rationale = args.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            msg = "classify_pr requires a one-sentence 'rationale'."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)

        labels: list[str] = []
        if pr_review.triaged_label is not None:
            labels.append(pr_review.triaged_label)
        if pr_review.rank_labels:
            labels.append(str(rank))
        else:
            rank = None
        if pr_review.type_labels:
            labels.append(str(pr_type))
        else:
            pr_type = None
        if areas:
            for area in args.get("area") or ():
                if isinstance(area, str) and area in areas:
                    labels.append(area)
        labels.extend(_custom_dimension_labels(args, custom_dims))
        if rank is not None:
            classification = str(rank)
        elif pr_type is not None:
            classification = str(pr_type)
        else:
            classification = "reviewed"
        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(bindings.repo.full_name, bindings.default_comment_number, labels),
            )
        except GitHubError as exc:
            _audit(bindings, "classify_pr", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")
        bindings.db.set_issue_classification(bindings.issue_key, classification)
        _audit(
            bindings,
            "classify_pr",
            args,
            result={"rank": rank, "type": pr_type, "labels": list(applied), "rationale": rationale},
        )
        return f"classified PR as {classification}; labels applied: {', '.join(applied)}."

    properties: dict[str, Any] = {}
    required: list[str] = []
    if pr_review.rank_labels:
        properties["rank"] = {
            "type": "string",
            "enum": list(pr_review.rank_labels),
            "description": _param_description(bindings, "classify_pr", "rank"),
        }
        required.append("rank")
    if pr_review.type_labels:
        properties["type"] = {
            "type": "string",
            "enum": list(pr_review.type_labels),
            "description": _param_description(bindings, "classify_pr", "type"),
        }
        required.append("type")
    if areas:
        properties["area"] = {
            "type": "array",
            "items": {"type": "string", "enum": list(areas)},
            "description": _param_description(bindings, "classify_pr", "area"),
        }
    properties.update(_custom_dimension_properties(custom_dims))
    properties["rationale"] = {
        "type": "string",
        "description": _param_description(bindings, "classify_pr", "rationale"),
    }
    required.append("rationale")
    return host_tool(
        name="classify_pr",
        description=_tool_description(bindings, "classify_pr"),
        parameters={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        execute=execute,
    )


def _review_comment_to_payload(comment: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": comment.path,
        "line": comment.line,
        "side": comment.side,
        "body": comment.body,
    }
    if comment.start_line is not None:
        payload["start_line"] = comment.start_line
    if comment.start_side is not None:
        payload["start_side"] = comment.start_side
    return payload


def _build_pr_review_comment(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        _require_review_mode(bindings, "pr_review_comment", args)
        path = args.get("path")
        line = args.get("line")
        body = args.get("body")
        if not isinstance(path, str) or not path.strip():
            msg = "pr_review_comment requires a non-empty 'path'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        if not isinstance(line, int) or line <= 0:
            msg = "pr_review_comment requires a positive integer 'line'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        if not isinstance(body, str) or not body.strip():
            msg = "pr_review_comment requires a non-empty 'body'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        side = str(args.get("side") or "RIGHT")
        if side not in ("RIGHT", "LEFT"):
            msg = "pr_review_comment 'side' must be RIGHT or LEFT."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        start_line = args.get("start_line")
        if start_line is not None and (not isinstance(start_line, int) or start_line <= 0):
            msg = "pr_review_comment 'start_line' must be a positive integer when provided."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        start_side_raw = args.get("start_side")
        start_side = str(start_side_raw) if start_side_raw is not None else None
        if start_side is not None and start_side not in ("RIGHT", "LEFT"):
            msg = "pr_review_comment 'start_side' must be RIGHT or LEFT when provided."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        staged = bindings.db.stage_review_comment(
            issue_key=bindings.issue_key,
            path=path.strip(),
            line=line,
            side=side,
            start_line=start_line,
            start_side=start_side,
            body=body.strip(),
        )
        count = len(bindings.db.list_staged_review_comments(bindings.issue_key))
        _audit(bindings, "pr_review_comment", args, result={"id": staged.id, "staged": count})
        return f"staged review comment #{staged.id}; staged_count={count}"

    return host_tool(
        name="pr_review_comment",
        description=_tool_description(bindings, "pr_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": _param_description(bindings, "pr_review_comment", "path"),
                },
                "line": {
                    "type": "integer",
                    "description": _param_description(bindings, "pr_review_comment", "line"),
                },
                "body": {
                    "type": "string",
                    "description": _param_description(bindings, "pr_review_comment", "body"),
                },
                "side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "default": "RIGHT",
                    "description": _param_description(bindings, "pr_review_comment", "side"),
                },
                "start_line": {
                    "type": "integer",
                    "description": _param_description(bindings, "pr_review_comment", "start_line"),
                },
                "start_side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "description": _param_description(bindings, "pr_review_comment", "start_side"),
                },
            },
            "required": ["path", "line", "body"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _diff_anchorable_lines(patch: str) -> tuple[frozenset[int], frozenset[int]]:
    """Map a unified-diff patch to (RIGHT, LEFT) anchorable line sets.

    RIGHT = new-file line numbers of added (+) lines and in-hunk context
    lines; LEFT = old-file line numbers of deleted (-) lines and in-hunk
    context lines. GitHub only anchors review comments on lines inside a
    hunk; a comment elsewhere 422s the whole review.
    """
    right: set[int] = set()
    left: set[int] = set()
    new_line: int | None = None
    old_line: int | None = None
    for raw in patch.splitlines():
        m = _DIFF_HUNK_RE.match(raw)
        if m:
            old_line = int(m.group(1))
            new_line = int(m.group(2))
            continue
        if raw.startswith("\\"):
            continue
        # `+++`/`---` are file headers only before the first hunk. Inside a
        # hunk a diff line's *content* may start with `++` (added) or `--`
        # (removed), and those lines must advance the counters.
        in_hunk = new_line is not None and old_line is not None
        if raw.startswith(("+++", "---")) and not in_hunk:
            continue
        if not in_hunk:
            continue
        if raw.startswith("+"):
            right.add(new_line)
            new_line += 1
        elif raw.startswith("-"):
            left.add(old_line)
            old_line += 1
        else:
            right.add(new_line)
            left.add(old_line)
            new_line += 1
            old_line += 1
    return frozenset(right), frozenset(left)


def _filter_anchorable_comments(staged: list[Any], files: list[PullRequestFileInfo]) -> tuple[list[Any], list[Any]]:
    """Partition staged comments into (anchorable, dropped) by diff hunk membership."""
    by_path = {f.path: f for f in files}
    cache: dict[str, tuple[frozenset[int], frozenset[int]]] = {}
    anchorable: list[Any] = []
    dropped: list[Any] = []
    for c in staged:
        entry = by_path.get(c.path)
        if entry is None:
            dropped.append(c)  # path not in the PR diff (stale/renamed path)
            continue
        if entry.path not in cache:
            cache[entry.path] = _diff_anchorable_lines(entry.patch)
        right, left = cache[entry.path]
        if not entry.patch:
            # Platform omitted the patch (binary file, no-op, API gap) —
            # fail open per handoff §3c; a genuine rejection is caught by
            # the 422/500 fallback after submit.
            anchorable.append(c)
            continue
        side = str(c.side or "RIGHT").upper()
        lines = right if side == "RIGHT" else left
        if c.start_line is not None:
            start_side = str(c.start_side or side).upper()
            if start_side != side or c.start_line > c.line:
                dropped.append(c)
                continue
            if c.start_line not in lines or c.line not in lines:
                dropped.append(c)
                continue
        elif c.line not in lines:
            dropped.append(c)
            continue
        anchorable.append(c)
    return anchorable, dropped


def _pr_head_moved(bindings: ToolBindings, reviewed_sha: str) -> bool:
    """True when the PR head is known to differ from the reviewed commit."""
    try:
        pr = _run_coro(
            bindings.loop,
            bindings.github.get_pull_request(repo=bindings.repo.full_name, number=bindings.default_comment_number),
        )
    except GitHubError:
        return False
    return bool(pr.head_sha) and pr.head_sha != reviewed_sha


def _build_submit_pr_review(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        _require_review_mode(bindings, "submit_pr_review", args)
        if not bindings.db.has_successful_tool_call(bindings.issue_key, "classify_pr"):
            msg = "submit_pr_review requires a prior successful classify_pr for this PR; call classify_pr first."
            _audit(bindings, "submit_pr_review", args, error=msg)
            _raise_command(msg)
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            msg = "submit_pr_review requires a non-empty 'body'."
            _audit(bindings, "submit_pr_review", args, error=msg)
            _raise_command(msg)
        staged = bindings.db.list_staged_review_comments(bindings.issue_key)
        comments = [_review_comment_to_payload(comment) for comment in staged]
        # Pin the review to the commit the agent reviewed: the worktree HEAD.
        # Without commit_id GitHub records the review against the PR head at
        # submit time, so a push mid-review moves the findings onto a commit
        # they don't describe. Forgejo also needs it to anchor inline comments.
        head = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"])
        commit_id = (head.stdout.strip() if head.returncode == 0 else "") or None
        body = body.strip()
        dropped: list[Any] = []
        # The PR files describe the current head's diff; once the head has moved
        # past the reviewed commit, they can't validate its anchors. Leave those
        # to the platform; the 422/500 fallback below catches a bad batch.
        if staged and not (commit_id is not None and _pr_head_moved(bindings, commit_id)):
            try:
                pr_files = _run_coro(
                    bindings.loop,
                    bindings.github.list_pr_files(
                        repo=bindings.repo.full_name,
                        pr_number=bindings.default_comment_number,
                    ),
                )
            except GitHubError as exc:
                # Fail open: patch fetch failed, submit unfiltered — the
                # 422/500 fallback below still catches a bad batch.
                _audit(
                    bindings,
                    "submit_pr_review",
                    args,
                    error=f"anchor validation skipped: {exc.status} {exc.message}",
                )
            else:
                # Dropped anchors ride on the terminal audit row: an early
                # error-free row would satisfy `has_successful_tool_call` and
                # mark the PR reviewed even if the POST below fails.
                filtered, dropped = _filter_anchorable_comments(staged, pr_files)
                if dropped:
                    body += "\n\n## Not anchored to diff"
                    for c in dropped:
                        body += f"\n- **`{c.path}:{c.line}`** — {c.body}"
                    comments = [_review_comment_to_payload(c) for c in filtered]
        dropped_anchors = [f"{c.path}:{c.line}" for c in dropped]
        try:
            review = _run_coro(
                bindings.loop,
                bindings.github.submit_pr_review(
                    repo=bindings.repo.full_name,
                    pr_number=bindings.default_comment_number,
                    body=body,
                    event="COMMENT",
                    comments=comments,
                    commit_id=commit_id,
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "submit_pr_review", args, error=str(exc))
            # 422 = validation rejection (e.g. Forgejo can't anchor inline
            # comments). 500 = Forgejo internal error on the reviews endpoint
            # (observed on certain PRs — the server crashes instead of returning
            # a proper 422). Both mean the batched review can't land as-is.
            # Degrade to visible issue comments (mirrors mira) so findings still
            # surface and the model doesn't retry and degrade its own output.
            # Without this fallback, a 500 propagates to the model as a raw
            # error, triggering a retry-and-simplify loop where the model
            # strips newlines from its review body on subsequent attempts.
            if exc.status not in (422, 500):
                _raise_command(f"GitHub rejected PR review: {exc.status} {exc.message}")

            def _note(comment: Any) -> str:
                return f"**`{comment.path}:{comment.line}`**\n\n{comment.body}"

            posted_inline = 0
            try:
                _run_coro(
                    bindings.loop,
                    bindings.github.post_comment(bindings.repo.full_name, bindings.default_comment_number, body),
                )
                for comment in staged:
                    _run_coro(
                        bindings.loop,
                        bindings.github.post_comment(
                            bindings.repo.full_name, bindings.default_comment_number, _note(comment)
                        ),
                    )
                    posted_inline += 1
            except GitHubError as fexc:
                _audit(bindings, "submit_pr_review", args, error=str(fexc))
                _raise_command(
                    f"Review rejected ({exc.status}) and fallback comment posting failed: {fexc.status} {fexc.message}"
                )

            cleared = bindings.db.clear_staged_review_comments(bindings.issue_key)
            _audit(
                bindings,
                "submit_pr_review",
                args,
                result={
                    "fallback": "issue_comments",
                    "summary": True,
                    "inline": posted_inline,
                    "dropped": dropped_anchors,
                    "cleared": cleared,
                },
            )
            return (
                f"review rejected ({exc.status}); posted summary + {posted_inline} inline comment(s) as issue comments"
            )
        cleared = bindings.db.clear_staged_review_comments(bindings.issue_key)
        _audit(
            bindings,
            "submit_pr_review",
            args,
            result={
                "review_id": review.id,
                "comments": len(comments),
                "dropped": dropped_anchors,
                "cleared": cleared,
                "event": "COMMENT",
            },
        )
        if dropped:
            return f"submitted PR review id={review.id}; comments={len(comments)}; dropped={len(dropped)} not anchored to diff"
        return f"submitted PR review id={review.id}; comments={len(comments)}"

    return host_tool(
        name="submit_pr_review",
        description=_tool_description(bindings, "submit_pr_review"),
        parameters={
            "type": "object",
            "properties": {
                "body": {
                    "type": "string",
                    "description": _param_description(bindings, "submit_pr_review", "body"),
                },
                "event": {
                    "type": "string",
                    "enum": ["COMMENT"],
                    "default": "COMMENT",
                    "description": _param_description(bindings, "submit_pr_review", "event"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _build_set_issue_labels(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Append labels to the originating issue (or PR)."""

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        if bindings.inbound_is_pr:
            _audit(bindings, "set_issue_labels", args, result={"skipped": "pr_thread"})
            return (
                "no-op: set_issue_labels is not applicable on PR threads — PR labels are "
                "not used for triage. Proceed with the requested change."
            )
        labels = args.get("labels")
        if not isinstance(labels, list) or not labels:
            _raise_command("set_issue_labels requires a non-empty 'labels' array.")
        cleaned = [str(lbl).strip() for lbl in labels if isinstance(lbl, str) and lbl.strip()]
        if not cleaned:
            _raise_command("set_issue_labels requires at least one non-empty label.")
        target_number = _require_issue(bindings).number
        if isinstance(args.get("number"), int):
            target_number = int(args["number"])
        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(bindings.repo.full_name, target_number, cleaned),
            )
        except GitHubError as exc:
            _audit(bindings, "set_issue_labels", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")
        _audit(bindings, "set_issue_labels", args, result={"labels": list(applied)})
        return f"labels now: {', '.join(applied)}"

    return host_tool(
        name="set_issue_labels",
        description=_tool_description(bindings, "set_issue_labels"),
        parameters={
            "type": "object",
            "properties": {
                "labels": {"type": "array", "items": {"type": "string"}},
                "number": {
                    "type": "integer",
                    "description": _param_description(bindings, "set_issue_labels", "number"),
                },
            },
            "required": ["labels"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def _build_classify_issue(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Triage step. Pick a primary type plus the optional label dimensions the repo
    profile configures, apply labels on GitHub, persist the primary type in sqlite,
    and signal which workflow branch the agent should follow."""
    triage = bindings.repo_profile.triage

    def execute(args: dict[str, Any], _ctx: HostToolContext[Any]) -> str:
        existing = bindings.db.get_issue(bindings.issue_key)
        if bindings.inbound_is_pr:
            note = (
                f"no-op: classify_issue is not applicable on PR threads. "
                f"Issue #{_require_issue(bindings).number} is already classified"
            )
            if existing is not None and existing.classification:
                note += f" as {existing.classification!r}"
            note += ". Proceed with the requested change (amend the branch and push, or post a comment)."
            _audit(bindings, "classify_issue", args, result={"skipped": "pr_thread"})
            return note
        if existing is not None and existing.classification:
            _audit(bindings, "classify_issue", args, result={"skipped": "already_classified"})
            return (
                f"no-op: issue #{_require_issue(bindings).number} is already classified as "
                f"{existing.classification!r}. Continue with that workflow; do not re-classify."
            )
        primary = args.get("primary")
        if primary not in triage.primary_types:
            msg = f"classify_issue 'primary' must be one of {triage.primary_types}; got {primary!r}."
            _audit(bindings, "classify_issue", args, error=msg)
            _raise_command(msg)
        rationale = args.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            msg = "classify_issue requires a one-sentence 'rationale'."
            _audit(bindings, "classify_issue", args, error=msg)
            _raise_command(msg)
        priority = args.get("priority")
        if triage.priority_labels and primary in triage.priority_required_types:
            if priority not in triage.priority_labels:
                msg = f"classify_issue requires 'priority' in {triage.priority_labels} when primary=={primary!r}."
                _audit(bindings, "classify_issue", args, error=msg)
                _raise_command(msg)
        else:
            # Other primaries: silently drop any priority the model included
            # rather than rejecting the call. Some models (notably gpt-5.5 over
            # OpenAI Completions) treat every property as required and loop
            # forever when a non-empty optional value triggers a hard error.
            priority = None
        branch_slug = args.get("branch_slug")
        if isinstance(branch_slug, str) and branch_slug.strip():
            try:
                branch_slug = validate_branch_slug(branch_slug)
            except ValueError as exc:
                msg = f"classify_issue rejected branch_slug: {exc}"
                _audit(bindings, "classify_issue", args, error=msg)
                _raise_command(msg)
        else:
            branch_slug = None

        labels: list[str] = [primary]
        if isinstance(priority, str):
            labels.append(priority)
        if triage.area_labels:
            for area in args.get("area") or ():
                # Unknown area tags are dropped silently — they aren't worth
                # rejecting the whole classification over.
                if isinstance(area, str) and area in triage.area_labels:
                    labels.append(area)
        labels.extend(_custom_dimension_labels(args, triage.custom_dimensions))
        platform = args.get("platform")
        if triage.platform_labels and isinstance(platform, str) and platform in triage.platform_labels:
            labels.append(platform)
        if triage.triaged_label is not None:
            labels.append(triage.triaged_label)

        renamed_to: str | None = None
        if branch_slug:
            try:
                renamed_to = rename_workspace_branch(
                    bindings.workspace,
                    branch_slug,
                    pr_number=existing.pr_number if existing is not None else None,
                    slot_uid=bindings.slot_uid,
                    branch_prefix=bindings.repo_profile.pr_template.branch_prefix,
                )
            except ValueError as exc:
                _audit(bindings, "classify_issue", args, error=str(exc))
                _raise_command(f"classify_issue rejected branch_slug: {exc}")
            except GitCommandError as exc:
                _audit(bindings, "classify_issue", args, error=str(exc))
                _raise_command(f"classify_issue could not rename branch: {exc}")
            if renamed_to != bindings.workspace.branch:
                # rename_workspace_branch already mutated workspace.branch on
                # success; this branch is purely defensive — kept so a future
                # refactor of that helper still surfaces the mismatch.
                _raise_command("classify_issue internal: branch rename inconsistent.")
            bindings.db.set_issue_branch(bindings.issue_key, renamed_to)

        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(
                    bindings.repo.full_name,
                    _require_issue(bindings).number,
                    labels,
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "classify_issue", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")

        bindings.db.set_issue_classification(bindings.issue_key, primary)
        _audit(
            bindings,
            "classify_issue",
            args,
            result={
                "primary": primary,
                "labels": list(applied),
                "rationale": rationale,
                "branch": renamed_to,
            },
        )
        # Echo back the workflow the agent should now follow. The persona prompt
        # already describes each branch; the tool result reminds it.
        next_step = persona.classify_next_step(str(primary), profile=bindings.repo_profile)
        suffix = f" Branch renamed to `{renamed_to}`." if renamed_to else ""
        return f"classified as {primary}; labels applied: {', '.join(applied)}.{suffix} Next: {next_step}."

    properties: dict[str, Any] = {
        "primary": {
            "type": "string",
            "enum": list(triage.primary_types),
            "description": _param_description(bindings, "classify_issue", "primary"),
        },
    }
    if triage.priority_labels:
        properties["priority"] = {
            "type": "string",
            "enum": list(triage.priority_labels),
            "description": _param_description(bindings, "classify_issue", "priority"),
        }
    if triage.area_labels:
        properties["area"] = {
            "type": "array",
            "items": {"type": "string", "enum": list(triage.area_labels)},
            "description": _param_description(bindings, "classify_issue", "area"),
        }
    if triage.platform_labels:
        properties["platform"] = {
            "type": "string",
            "enum": list(triage.platform_labels),
            "description": _param_description(bindings, "classify_issue", "platform"),
        }
    properties.update(_custom_dimension_properties(triage.custom_dimensions))
    properties["rationale"] = {
        "type": "string",
        "description": _param_description(bindings, "classify_issue", "rationale"),
    }
    properties["branch_slug"] = {
        "type": "string",
        "description": _param_description(bindings, "classify_issue", "branch_slug"),
    }
    return host_tool(
        name="classify_issue",
        description=_tool_description(bindings, "classify_issue"),
        parameters={
            "type": "object",
            "properties": properties,
            "required": ["primary", "rationale"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def build(bindings: ToolBindings) -> tuple[HostTool[Any, Any], ...]:
    """Return the full set of host tools bound to one task's context.

    The toolset is intentionally identical across task kinds so the LLM
    prompt cache stays warm across triage → follow-up → PR-conversation
    transitions. Only a run on a contributor's checkout gets more: the tools
    that replace omp's own for reading files. Triage tools (`classify_issue`, `set_issue_labels`) enforce
    their own scope at execution time — see the `inbound_is_pr` and
    already-classified guards inside `_build_classify_issue` /
    `_build_set_issue_labels`.
    """
    tools = (
        _build_classify_issue(bindings),
        _build_set_issue_labels(bindings),
        _build_fetch_pr(bindings),
        _build_classify_pr(bindings),
        _build_pr_review_comment(bindings),
        _build_submit_pr_review(bindings),
        _build_post_comment(bindings),
        _build_close_duplicate(bindings),
        _build_push_branch(bindings),
        _build_release_ci_status(bindings),
        _build_release_job_log(bindings),
        _build_release_retag(bindings),
        _build_open_pr(bindings),
        _build_request_review(bindings),
        _build_repro_record(bindings),
        _build_mark_unable(bindings),
        _build_dismiss_diagnostic(bindings),
        _build_abort_task(bindings),
        _build_request_build_slot(bindings),
        _build_run_code(bindings),
        _build_fetch_thread(bindings),
        _build_search_issues(bindings),
        _build_search_commits(bindings),
        _build_search_notes(bindings),
        *(_build_head_tools(bindings) if bindings.review_mode else ()),
    )
    return tuple(_track_entry(bindings, tool) for tool in tools)


def _track_entry(bindings: ToolBindings, tool: HostTool[Any, Any]) -> HostTool[Any, Any]:
    """Record each call id that reaches `execute()` in `bindings.entered_tool_calls`."""
    inner = tool.execute

    def execute(args: Any, ctx: HostToolContext[Any]) -> Any:
        bindings.entered_tool_calls.add(ctx.tool_call_id)
        return inner(args, ctx)

    return replace(tool, execute=execute)


__all__ = ["AbortController", "ReleaseToolContext", "IntakeToolContext", "ToolBindings", "build"]
