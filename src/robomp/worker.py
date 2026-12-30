"""Per-task RpcClient driver.

The orchestrator calls `run_task(...)` from within an asyncio loop. The
function spins up `RpcClient` on a worker thread, drives the kickoff/follow-up
prompt, and returns when the agent emits `agent_end`.

Host tools call back into the orchestrator's GitHub client and DB. Because the
RpcClient runs in its own subprocess and the host-tool callbacks are dispatched
on the RpcClient's stdout-reader thread, the callbacks block until coroutines
scheduled onto the parent loop complete (`asyncio.run_coroutine_threadsafe`).
"""

from __future__ import annotations

import asyncio
import grp
import json
import logging
import os
import random
import shutil
import stat
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omp_rpc import (
    HostToolCompletedEvent,
    MessageUpdateEvent,
    RpcClient,
    RpcError,
    RpcProcessExitError,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)

from robomp import agent_launch, blame, host_tools, notes, persona, pragmas
from robomp.artifact_cache import ArtifactCache
from robomp.artifact_cache import compute_key as artifact_compute_key
from robomp.cancellation import register_cancel_hook, unregister_cancel_hook
from robomp.config import Settings
from robomp.db import Database, issue_key
from robomp.gateway_relay import agent_access
from robomp.git_ops import DirtyState, inspect_dirty_state, secret_env_keys
from robomp.github_backend import GitHubBackend
from robomp.github_client import CommentInfo, IssueInfo, PullRequestInfo, RepoInfo
from robomp.host_tools import (
    AbortController,
    IntakeToolContext,
    ReleaseToolContext,
    ToolBindings,
    _git_identity_env,
)
from robomp.issue_index import duplicate_candidates
from robomp.push_intake import DIGEST_KIND
from robomp.repo_config import RepoProfile
from robomp.sandbox import (
    GitTransport,
    Workspace,
    _prepare_slot_runtime_env,
    _resolve_cache_gid,
    _safe_directory_env,
    build_guard_env,
    is_pr_head_branch,
)
from robomp.steering import Speaker

log = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class ReleaseTaskContext:
    """Release verdict and failure context supplied to an agent round."""

    tag: str
    version: str
    round: int
    max_rounds: int
    head_sha: str
    default_branch: str
    failures_text: str
    run_urls: tuple[str, ...]


@dataclass(slots=True)
class IntakeTaskContext:
    """Sanitized diagnostic context supplied to a crash or performance profile task."""

    key: str
    kind: str
    workspace_id: str
    diagnostic: dict[str, Any]
    draft_pr: bool = False
    forbidden_tokens: tuple[str, ...] = ()
    pr_number: int | None = None
    pr_url: str | None = None
    pr_title: str | None = None
    dismissed_resolution: str | None = None
    dismissed_reason: str | None = None


class WorkSlotNeeded(Exception):
    """A light run needs a regular slot: it has to build, or its verdict leads to a PR.

    Its session is on disk: rerunning the event in a regular slot continues it.
    """


@dataclass(slots=True)
class TaskInputs:
    """Common context shared by every task type."""

    settings: Settings
    db: Database
    github: GitHubBackend
    git_transport: GitTransport
    repo: RepoInfo
    workspace: Workspace
    delivery_id: str
    attempts: int = 0
    slot_uid: int | None = None
    artifact_cache: ArtifactCache | None = None
    issue: IssueInfo | None = None
    release: ReleaseTaskContext | None = None
    intake: IntakeTaskContext | None = None
    light: bool = False
    """Runs in a light slot: native builds are blocked, and needing one raises `WorkSlotNeeded`."""
    keep_model: str | None = None
    """Model to continue with, so a moved session is not resumed by a different one."""
    speaker: Speaker = Speaker()
    """Who wrote the follow-up being handled."""


@dataclass(slots=True, frozen=True)
class ThreadMessage:
    """One entry in the conversation a directive carries to the agent."""

    kind: str  # issue_body | pr_body | comment | review_comment | review
    author: str
    body: str
    created_at: str
    path: str | None = None  # review_comment only
    line: int | None = None  # review_comment only
    state: str | None = None  # review only (APPROVED / CHANGES_REQUESTED / COMMENTED)


@dataclass(slots=True, frozen=True)
class DirectiveInfo:
    """A maintainer's `@bot` mention captured as an authoritative instruction.

    `thread` is the full conversation context (issue/PR body + every prior
    comment + every review) up to the moment the directive fired.
    """

    body: str
    author: str
    thread: tuple[ThreadMessage, ...] = ()
    pragmas: tuple[tuple[str, str], ...] = ()
    authorizes_impl: bool = False


def _resolve_pragma_overrides(
    directive: DirectiveInfo | None,
    settings: Settings,
    *,
    model_pool: tuple[str, ...] | None = None,
) -> tuple[str | None, pragmas.ThinkingLevel | None]:
    """Return `(model_override, thinking_override)` for the current directive.

    `None` for either means "no override, use the settings default". Model
    aliases resolve against `model_pool` (the repo's pool; defaults to the
    global `settings.model_pool`). Aliases that don't match anything in the
    pool / level set are dropped (caller logs the discard at the callsite that
    has access to issue_key).
    """
    if directive is None or not directive.pragmas:
        return None, None
    model_value = pragmas.pragma_value(directive.pragmas, "model")
    thinking_value = pragmas.pragma_value(directive.pragmas, "thinking")
    pool = settings.model_pool if model_pool is None else model_pool
    model_override = pragmas.resolve_model_alias(model_value, pool) if model_value else None
    thinking_override = pragmas.resolve_thinking_level(thinking_value) if thinking_value else None
    return model_override, thinking_override


_AGENT_HOME = Path("/srv/agent-home")
_AGENT_HOME_STAGE = Path("/srv/agent-home-stage")


def _resolve_agent_home(settings: Settings) -> Path | None:
    """Return the agent HOME to run omp under, or None to inherit ours.

    An explicit `agent_home_dir` wins; otherwise the container image's
    `/srv/agent-home` is used when present. Bare-metal installs without it
    keep the operator's own HOME (and `~/.omp`).
    """
    if settings.agent_home_dir is not None:
        return settings.agent_home_dir
    return _AGENT_HOME if _AGENT_HOME.is_dir() else None


def _stage_agent_home(agent_home: Path) -> None:
    """Copy late-appearing staged agent config into the runtime HOME."""
    if not _AGENT_HOME_STAGE.exists():
        return

    for rel in (Path(".agent"), Path(".omp/agent")):
        src = _AGENT_HOME_STAGE / rel
        if not src.exists():
            continue

        dst = agent_home / rel
        try:
            if os.path.lexists(dst):
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, dirs_exist_ok=True)
        except OSError as exc:
            log.warning("Failed to stage agent home path %s: %s", rel, exc)

    chown_to_root = os.geteuid() == 0
    for root, dirs, files in os.walk(agent_home):
        root_path = Path(root)
        if root_path == agent_home / ".omp":
            # ~/.omp/run is slot-writable daemon presence state, not template
            # config; keep it out of the read-only normalization below.
            dirs[:] = [d for d in dirs if d != "run"]
        try:
            # `robomp provision` decides who may enter the HOME itself.
            if root_path != agent_home:
                root_path.chmod(0o755)
                if chown_to_root:
                    os.chown(root_path, 0, 0)
        except OSError as exc:
            log.warning("Failed to normalize agent home directory %s: %s", root_path, exc)

        for name in dirs:
            path = root_path / name
            try:
                path.chmod(0o755)
                if chown_to_root:
                    os.chown(path, 0, 0)
            except OSError as exc:
                log.warning("Failed to normalize agent home directory %s: %s", path, exc)

        for name in files:
            path = root_path / name
            try:
                path.chmod(0o644)
                if chown_to_root:
                    os.chown(path, 0, 0)
            except OSError as exc:
                log.warning("Failed to normalize agent home file %s: %s", path, exc)


def _ensure_agent_run_dir(agent_home: Path, slot_group: str) -> None:
    """Keep ``~/.omp/run`` writable by every sandbox slot.

    omp registers daemon project presence under ``~/.omp/run`` at startup,
    nesting per-project dirs (``daemons/<hash>/clients``) that any slot user
    must be able to create or enter regardless of which slot made them first.
    The tree stays group ``slot_group``, setgid, group-writable; slot
    subprocesses spawn with umask 0002 so their entries inherit group write.
    Slots can swap any name in it for a symlink, so ownership and mode are set
    on descriptors opened without following one.
    """
    if os.geteuid() != 0:
        return
    run_dir = agent_home / ".omp" / "run"
    try:
        gid = grp.getgrnam(slot_group).gr_gid
    except KeyError:
        return
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        for _root, _dirs, files, dir_fd in os.fwalk(run_dir):
            os.fchown(dir_fd, -1, gid)
            os.fchmod(dir_fd, 0o2770)
            for name in files:
                if not stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                try:
                    os.fchown(fd, -1, gid)
                    os.fchmod(fd, 0o660)
                finally:
                    os.close(fd)
    except OSError as exc:
        log.warning("Failed to prepare agent run dir %s: %s", run_dir, exc)


def _build_extra_env(settings: Settings) -> dict[str, str]:
    """Build the env overlay passed to the omp subprocess.

    `omp_rpc` merges this dict on top of `os.environ`, so overlaying empty
    strings for the sensitive keys is what actually masks them in the
    child — `del` on the parent's env would not help us here.
    """
    agent_home = _resolve_agent_home(settings)
    if agent_home is not None and agent_home.is_dir():
        _stage_agent_home(agent_home)
        _ensure_agent_run_dir(agent_home, settings.slot_group)
    else:
        agent_home = None
    env = dict.fromkeys(secret_env_keys(), "")
    # Usage attribution: the pi-native gateway transport forwards this label
    # (x-omp-app) so broker-side per-client burn tracking shows `robomp`
    # instead of an anonymous gateway client.
    env["OMP_APP_NAME"] = "robomp"
    if agent_home is not None:
        env["HOME"] = str(agent_home)
    return env


_TERMINAL_TRIAGE_TOOLS: frozenset[str] = frozenset({"gh_open_pr", "mark_unable_to_reproduce", "abort_task"})
_TERMINAL_REVIEW_TOOLS: frozenset[str] = frozenset({"submit_pr_review", "abort_task"})
_TERMINAL_RELEASE_TOOLS: frozenset[str] = frozenset({"release_retag", "abort_task"})
_TERMINAL_INTAKE_TOOLS: frozenset[str] = frozenset({"gh_open_pr", "dismiss_diagnostic", "abort_task"})


def _task_timeout(settings: Settings, repo_profile: RepoProfile, task_kind: str) -> float:
    """Return the turn timeout for a task kind."""
    if task_kind == "handle_release_ci":
        return repo_profile.release.task_timeout_seconds
    if task_kind == "handle_intake" and repo_profile.intake.task_timeout_seconds is not None:
        return repo_profile.intake.task_timeout_seconds
    return settings.task_timeout_seconds


# All a run on a contributor's checkout gets of omp's own tools. omp's file
# tools open any path or URL, so host tools read the pull request instead, and
# commands go through `run_code`.
_UNTRUSTED_TOOLS = ("todo",)


def _verdict_opens_pr(inputs: TaskInputs, bindings: ToolBindings) -> bool:
    """Whether the issue is classified as a type the agent implements."""
    row = inputs.db.get_issue(bindings.issue_key)
    return row is not None and row.classification in bindings.repo_profile.triage.auto_pr_types


def _needs_completion_reminder(
    *,
    task_kind: str,
    inputs: TaskInputs,
    bindings: ToolBindings,
    tools_called: set[str],
) -> bool:
    """True iff a task turn ended before reaching its terminal tool."""
    if bindings.abort is not None and (bindings.abort.triggered or bindings.abort.handover):
        return False
    if task_kind == "review_pr":
        return not (tools_called & _TERMINAL_REVIEW_TOOLS)
    if task_kind == "handle_release_ci":
        return not (tools_called & _TERMINAL_RELEASE_TOOLS)
    if task_kind == "handle_intake":
        return not (tools_called & _TERMINAL_INTAKE_TOOLS)
    if task_kind != "triage_issue":
        return False
    return _verdict_opens_pr(inputs, bindings) and not (tools_called & _TERMINAL_TRIAGE_TOOLS)


def _probe_workspace_dirty(workspace: Workspace, slot_uid: int | None) -> DirtyState:
    """Return the workspace's dirty state, swallowing inspection errors.

    `inspect_dirty_state` already swallows individual git failures, but the
    function itself can still raise if e.g. the workspace was wiped between
    `_drive_turn` and the post-turn check. The reminder loop treats any
    exception as "clean enough" so a corrupted workspace doesn't pin the
    agent in a reminder loop.
    """
    try:
        return inspect_dirty_state(
            workspace.repo_dir,
            slot_uid=slot_uid,
            safe_directory=workspace.repo_dir,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort post-turn probe
        log.debug("workspace dirty probe failed", extra={"error": str(exc)})
        return DirtyState(uncommitted=0, unpushed=0, summary="")


def _drive_turn(
    client: RpcClient,
    initial_prompt: str,
    *,
    task_kind: str,
    inputs: TaskInputs,
    bindings: ToolBindings,
    tools_called: set[str],
) -> Any:
    """Run the initial prompt and, if the agent stopped early, send reminders.

    Returns the final `Turn` (last `prompt_and_wait` result), or `None` when
    the agent intentionally pulled the plug via `abort_task`.
    """
    settings = inputs.settings
    max_reminders = settings.task_completion_max_reminders

    def _run(prompt: str) -> Any:
        try:
            return client.prompt_and_wait(prompt, timeout=_task_timeout(settings, bindings.repo_profile, task_kind))
        except (RpcError, RpcProcessExitError):
            # Did the agent intentionally pull the plug via `abort_task`?
            # If so, swallow — the abort path is a clean exit, not a
            # failure that should surface in the dashboard or trigger
            # a comment to the reporter. Anything else propagates.
            if bindings.abort is not None and bindings.abort.triggered:
                log.info(
                    "rpc_aborted_by_tool",
                    extra={"issue": bindings.issue_key, "task": task_kind, "reason": bindings.abort.reason},
                )
                return None
            raise

    turn = _run(initial_prompt)
    if turn is None:
        return None

    reminders_used = 0
    while reminders_used < max_reminders:
        needs_completion = _needs_completion_reminder(
            task_kind=task_kind, inputs=inputs, bindings=bindings, tools_called=tools_called
        )
        if not needs_completion:
            if task_kind == "review_pr":
                break
            dirty = _probe_workspace_dirty(inputs.workspace, inputs.slot_uid)
            if not dirty.is_dirty:
                break
        reminders_used += 1
        if needs_completion:
            log.warning(
                "rpc_completion_reminder",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "attempt": reminders_used,
                    "max": max_reminders,
                },
            )
            if task_kind == "handle_release_ci":
                assert inputs.release is not None
                reminder = persona.followup_release(
                    repo=inputs.repo,
                    release=inputs.release,
                    workspace=inputs.workspace,
                    profile=bindings.repo_profile,
                )
            elif task_kind == "review_pr":
                assert inputs.issue is not None
                reminder = persona.review_completion_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                    profile=bindings.repo_profile,
                )
            else:
                assert inputs.issue is not None
                reminder = persona.completion_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                    profile=bindings.repo_profile,
                )
        else:
            assert dirty is not None
            log.warning(
                "rpc_dirty_state_reminder",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "attempt": reminders_used,
                    "max": max_reminders,
                    "uncommitted": dirty.uncommitted,
                    "unpushed": dirty.unpushed,
                },
            )
            if task_kind == "handle_release_ci":
                assert inputs.release is not None
                reminder = persona.followup_release(
                    repo=inputs.repo,
                    release=inputs.release,
                    workspace=inputs.workspace,
                    profile=bindings.repo_profile,
                )
            else:
                assert inputs.issue is not None
                reminder = persona.dirty_state_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                    dirty=dirty,
                    profile=bindings.repo_profile,
                )
        next_turn = _run(reminder)
        if next_turn is None:
            return None
        turn = next_turn

    if reminders_used and _needs_completion_reminder(
        task_kind=task_kind, inputs=inputs, bindings=bindings, tools_called=tools_called
    ):
        log.warning(
            "rpc_completion_unfinished",
            extra={
                "issue": bindings.issue_key,
                "task": task_kind,
                "reminders": reminders_used,
                "tools_called": sorted(tools_called),
            },
        )
    if reminders_used and task_kind != "review_pr":
        final_dirty = _probe_workspace_dirty(inputs.workspace, inputs.slot_uid)
        if final_dirty.is_dirty:
            log.warning(
                "rpc_dirty_state_unfinished",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "reminders": reminders_used,
                    "uncommitted": final_dirty.uncommitted,
                    "unpushed": final_dirty.unpushed,
                },
            )
    return turn


def _has_prior_session(session_dir: Path) -> bool:
    """Return True iff `session_dir` already contains an omp JSONL transcript.

    pi's `coding-agent` writes one `*.jsonl` per session into `--session-dir`.
    The presence of any such file is the signal that `--continue` will pick
    up the most recent transcript (`SessionManager.continueRecent`) rather
    than starting fresh.
    """
    try:
        return any(session_dir.glob("*.jsonl"))
    except OSError:
        return False


def _build_prompt(
    task_kind: str,
    inputs: TaskInputs,
    *,
    profile: RepoProfile,
    comment: CommentInfo | None,
    pr_number: int | None,
    review_payload: dict[str, Any] | None,
    pr: PullRequestInfo | None = None,
    directive: DirectiveInfo | None = None,
    thread: tuple[ThreadMessage, ...] = (),
    resuming: bool = False,
    repo_notes: str = "",
) -> str:
    if task_kind == "handle_release_ci":
        assert inputs.release is not None
        renderer = persona.followup_release if resuming else persona.kickoff_release
        return renderer(repo=inputs.repo, release=inputs.release, workspace=inputs.workspace, profile=profile)
    if task_kind == "handle_intake":
        assert inputs.intake is not None
        kickoffs = {"performance": persona.kickoff_performance, DIGEST_KIND: persona.kickoff_digest}
        return kickoffs.get(inputs.intake.kind, persona.kickoff_crash)(
            repo=inputs.repo,
            workspace=inputs.workspace,
            diagnostic=inputs.intake.diagnostic,
            repo_notes=repo_notes,
            profile=profile,
        )
    if resuming and not inputs.light and inputs.keep_model is not None:
        assert inputs.issue is not None
        return persona.resume_moved(repo=inputs.repo, issue=inputs.issue, workspace=inputs.workspace, profile=profile)
    if task_kind == "triage_issue":
        assert inputs.issue is not None
        if resuming:
            return persona.resume_triage(
                repo=inputs.repo, issue=inputs.issue, workspace=inputs.workspace, profile=profile
            )
        if directive is not None:
            return persona.kickoff_directive(
                repo=inputs.repo,
                issue=inputs.issue,
                workspace=inputs.workspace,
                directive=directive,
                profile=profile,
            )
        return persona.kickoff(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            candidates=duplicate_candidates(inputs.db, inputs.issue),
            repo_notes=repo_notes,
            profile=profile,
        )
    if task_kind == "review_pr":
        assert inputs.issue is not None
        assert pr is not None
        return persona.kickoff_pr_review(
            repo=inputs.repo,
            pr=pr,
            workspace=inputs.workspace,
            repo_notes=repo_notes,
            profile=profile,
        )
    if task_kind == "handle_comment":
        assert inputs.issue is not None
        assert comment is not None
        issue_row = inputs.db.get_issue(issue_key(inputs.repo.full_name, inputs.issue.number))
        if issue_row is None:
            pr_status = "no PR opened yet"
        elif issue_row.pr_number is None:
            pr_status = "no PR opened yet"
        elif issue_row.state == "merged":
            pr_status = f"PR #{issue_row.pr_number} was merged"
        elif issue_row.state in ("closed", "abandoned"):
            pr_status = f"PR #{issue_row.pr_number} was closed without merge"
        else:
            pr_status = f"PR #{issue_row.pr_number} is open"
        if directive is not None:
            return persona.directive(
                repo=inputs.repo,
                issue=inputs.issue,
                workspace=inputs.workspace,
                comment=comment,
                directive=directive,
                pr_status=pr_status,
                pr_number=pr_number,
                profile=profile,
            )
        return persona.followup_comment(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            comment=comment,
            pr_status=pr_status,
            pr_number=pr_number,
            thread=thread,
            speaker=inputs.speaker,
            maintainers=inputs.settings.maintainers_for_repo(inputs.repo.full_name),
            profile=profile,
        )
    if task_kind == "handle_review":
        assert review_payload is not None
        path = str(review_payload.get("path") or "")
        start = review_payload.get("start_line") or review_payload.get("line")
        end = review_payload.get("line") or review_payload.get("original_line")
        if isinstance(start, int) and isinstance(end, int) and start != end:
            line_range = f":L{start}-L{end}"
        elif isinstance(end, int):
            line_range = f":L{end}"
        else:
            line_range = ""
        body = str(review_payload.get("body") or "")
        author = str(review_payload.get("author") or "")
        return persona.followup_review(
            repo=inputs.repo,
            workspace=inputs.workspace,
            pr_number=int(pr_number or 0),
            comment_author=author,
            comment_body=body,
            comment_path=path,
            comment_line_range=line_range,
            speaker=inputs.speaker,
            profile=profile,
        )
    raise ValueError(f"unknown task kind: {task_kind!r}")


_AUDIT_ARGS_MAX_CHARS = 4000


def _audit_args(args: Any) -> dict[str, Any]:
    """Shape captured tool-start arguments for a `tool_calls` row, truncating large payloads."""
    if args is None:
        return {}
    encoded = json.dumps(args, separators=(",", ":"), default=str)
    if len(encoded) > _AUDIT_ARGS_MAX_CHARS:
        return {"truncated": encoded[:_AUDIT_ARGS_MAX_CHARS]}
    return args if isinstance(args, dict) else {"value": args}


def _tool_result_text(result: Any) -> str:
    """Join the text blocks of a tool result; empty when it carries none."""
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block["text"])
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    )


def _run_rpc_blocking(
    inputs: TaskInputs,
    *,
    task_kind: str,
    prompt: str,
    loop: asyncio.AbstractEventLoop,
    bindings: ToolBindings,
    directive: DirectiveInfo | None = None,
) -> str | None:
    """Run a full RPC turn synchronously. Returns final assistant text (or None)."""
    settings = inputs.settings
    untrusted = _is_pr_head_checkout(task_kind, inputs.workspace)
    # Checked before anything of the contributor's runs. Launching the probed
    # path keeps a slot-writable toolchain directory from supplying another omp.
    omp_command = (
        agent_launch.require_untrusted_project_support(settings.omp_command) if untrusted else settings.omp_command
    )

    tools_called: set[str] = set()
    custom_tools = host_tools.build(bindings)
    host_tool_names = {tool.name for tool in custom_tools}
    # Arguments of in-flight calls, keyed by tool call id; each entry is dropped
    # on the call's end event.
    pending_tool_args: dict[str, Any] = {}

    def _on_tool_start(event: ToolExecutionStartEvent) -> None:
        pending_tool_args[event.tool_call_id] = event.args

    def _on_tool_end(event: ToolExecutionEndEvent) -> None:
        tool_name = event.tool_name
        args = pending_tool_args.pop(event.tool_call_id, None)
        entered = event.tool_call_id in bindings.entered_tool_calls
        bindings.entered_tool_calls.discard(event.tool_call_id)
        if event.is_error and not entered and tool_name in host_tool_names:
            # Rejected before `execute()` (schema validation, argument
            # decoding): the tool never audited itself, so record the
            # rejection here. Failures inside `execute()` audit themselves.
            bindings.db.log_tool_call(
                issue_key=bindings.issue_key,
                tool=tool_name,
                # Before the cut, which could leave half a secret nobody recognizes.
                args=_audit_args(bindings.db.redactor.value(args)),
                error=_tool_result_text(event.result) or "rejected before execute",
            )
        # `tool_name` is transport-normalized by omp_rpc for top-level calls and
        # tool commands run inside a `bash` call, but an eval-bridged host tool
        # only surfaces as the enclosing `eval`; terminal-action detection
        # therefore relies on `_on_host_tool_completed`. A failed execution
        # (`is_error`) does not count — a rejected submit must still trigger
        # the reminder.
        ok = event.result is not None and not event.is_error
        if ok:
            tools_called.add(tool_name)
        log.info(
            "tool_end",
            extra={
                "issue": bindings.issue_key,
                "tool": tool_name,
                "ok": ok,
            },
        )

    def _on_host_tool_completed(event: HostToolCompletedEvent) -> None:
        # Fires for every dispatch path (top-level, a tool command run inside a
        # `bash` call, eval bridge) once the host tool's `execute()` returned,
        # so a terminal action reached from inside `eval` still ends the task
        # (#13583).
        tools_called.add(event.tool_name)
        log.info(
            "host_tool_completed",
            extra={"issue": bindings.issue_key, "tool": event.tool_name},
        )

    def _on_msg(event: MessageUpdateEvent) -> None:
        ev = event.assistant_message_event
        if isinstance(ev, dict) and ev.get("type") == "text_delta":
            log.debug("delta", extra={"issue": bindings.issue_key, "delta": str(ev.get("delta", ""))[:200]})

    # Fresh worktrees lack installed dependencies; run the repo's configured
    # bootstrap (idempotently) so the agent can build and run tests. It also
    # decides which caches the environment below points at. In a contributor's
    # checkout it would run their code as the agent; `run_code` does it instead.
    if not untrusted:
        host_tools.bootstrap_workspace(bindings)
    repo_profile = bindings.repo_profile
    rpc_env = _build_extra_env(settings)
    rpc_env.update(
        _prepare_slot_runtime_env(
            inputs.workspace,
            inputs.slot_uid,
            workspace_config=repo_profile.workspace,
            toolchains=repo_profile.toolchains,
            toolchains_root=settings.toolchains_root,
        )
    )
    if inputs.light:
        rpc_env.update(build_guard_env(settings.toolchains_root))
    rpc_env.update(_safe_directory_env(bindings.workspace.repo_dir))
    rpc_env.update(_git_identity_env(inputs.settings.resolved_author_name, inputs.settings.git_author_email))
    # Artifact caches that opt into `build_on_miss` are built (and captured)
    # now, so the agent starts with warm outputs; failures are logged only.
    # A PR-head checkout builds contributor code, so it never writes the cache.
    # Light runs mostly read code; the build waits until one needs a regular slot.
    if not inputs.light and not untrusted:
        host_tools.build_missing_artifact_caches(bindings, artifact_cache=inputs.artifact_cache)
    resuming = _has_prior_session(bindings.workspace.session_dir)
    # The worktree can hold a fork's PR, whose `.omp/extensions` would run
    # inside the agent process and could issue host tool calls itself.
    extra_args: tuple[str, ...] = ("--no-extensions", *(("--continue",) if resuming else ()))
    launch_dir = bindings.workspace.repo_dir
    session_dir = bindings.workspace.session_dir
    if untrusted:
        # Nor may the PR configure omp through MCP servers, settings, system
        # prompts, rules, skills or context files.
        launch_dir = agent_launch.trusted_launch_dir(settings)
        session_dir = session_dir.absolute()
        extra_args += (f"--cwd={bindings.workspace.repo_dir.absolute()}", agent_launch.UNTRUSTED_PROJECT_FLAG)
    log.info(
        "rpc_resume",
        extra={
            "issue": bindings.issue_key,
            "task": task_kind,
            "resuming": resuming,
            "session_dir": str(bindings.workspace.session_dir),
            "attempts": inputs.attempts,
        },
    )
    repo_full = inputs.repo.full_name
    model_override, thinking_override = _resolve_pragma_overrides(
        directive, settings, model_pool=settings.model_pool_for_repo(repo_full)
    )
    is_release = task_kind == "handle_release_ci"
    is_intake = task_kind == "handle_intake"
    release_models = repo_profile.release.models
    intake_models = repo_profile.intake.models
    if is_release:
        model_pool = release_models or settings.release_model_pool
        picked_model = random.choice(release_models) if release_models else settings.pick_release_model()
    elif is_intake and intake_models:
        model_pool = intake_models
        picked_model = random.choice(intake_models)
    else:
        model_pool = settings.model_pool_for_repo(repo_full)
        kept = inputs.keep_model
        picked_model = kept if kept in model_pool else settings.pick_model_for_repo(repo_full)
    chosen_model = model_override or picked_model
    chosen_thinking = thinking_override or settings.thinking_for_repo(repo_full)
    chosen_provider = settings.provider_for_repo(repo_full)
    log.info(
        "rpc_model_pick",
        extra={
            "issue": bindings.issue_key,
            "model": chosen_model,
            "pool": list(model_pool),
            "thinking": chosen_thinking,
            "provider": chosen_provider,
            "pragma_model": model_override,
            "pragma_thinking": thinking_override,
        },
    )
    inputs.db.set_event_model(inputs.delivery_id, chosen_model)
    if is_release:
        assert inputs.release is not None
        append_system_prompt = persona.system_append_release(
            repo=inputs.repo,
            release=inputs.release,
            workspace=inputs.workspace,
            release_commit_prefix=repo_profile.release.commit_prefix,
            profile=repo_profile,
        )
    elif is_intake:
        append_system_prompt = persona.system_append_intake(
            repo=inputs.repo,
            workspace=inputs.workspace,
            bot_login=inputs.settings.bot_login,
            profile=repo_profile,
        )
    elif task_kind == "review_pr":
        assert inputs.issue is not None
        append_system_prompt = persona.system_append_pr_review(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            bot_login=inputs.settings.bot_login,
            profile=repo_profile,
        )
    else:
        assert inputs.issue is not None
        append_system_prompt = persona.system_append(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            bot_login=inputs.settings.bot_login,
            profile=repo_profile,
        )

    with (
        agent_access(settings) as gateway_vars,
        RpcClient(
            executable=omp_command,
            cwd=launch_dir,
            session_dir=session_dir,
            env=rpc_env | gateway_vars,
            no_session=False,
            no_title=True,
            model=chosen_model,
            provider=chosen_provider,
            thinking=chosen_thinking if chosen_thinking != "off" else None,
            append_system_prompt=append_system_prompt,
            tools=_UNTRUSTED_TOOLS if untrusted else None,
            custom_tools=custom_tools,
            request_timeout=settings.request_timeout_seconds,
            startup_timeout=60.0,
            max_event_history=settings.max_event_history,
            extra_args=extra_args,
            user=inputs.slot_uid,
            group=inputs.slot_uid if inputs.slot_uid is not None else None,
            extra_groups=(
                [settings.slot_group, *(() if untrusted else (_resolve_cache_gid(settings.slot_group),))]
                if inputs.slot_uid is not None
                else None
            ),
        ) as client,
    ):
        # Arm cancellation: from this point the API can kill the omp subprocess
        # out from under us, which makes `prompt_and_wait` raise an `RpcError`
        # we'll let propagate. The `with` exit calls `client.stop()` again, but
        # it's idempotent.
        #
        # NOTE: omp_rpc.RpcClient.stop() has a bug where it sets `_stopping=True`
        # before the stdout reader loop notices the closed pipe, so the reader's
        # `if not self._stopping` guard skips `_mark_closed()` entirely.
        # `_wait_for_agent_end` then blocks on `_event_condition` until the hard
        # timeout because `_closed_error` is never set. We work around it here
        # by calling `_mark_closed()` ourselves after stop returns — this is
        # idempotent (it no-ops when `_closed_error` is already set).
        def _cancel_hook() -> None:
            try:
                client.stop()
            finally:
                # Private API, but the only way to unblock `_wait_for_agent_end`
                # without waiting for the request timeout. Idempotent.
                client._mark_closed(  # noqa: SLF001
                    RpcProcessExitError("cancelled by operator")
                )

        if bindings.abort is not None:
            bindings.abort.stop = _cancel_hook
        register_cancel_hook(_cancel_hook)

        def _on_turn_end(_event: object) -> None:
            # A turn ends once its tool results are recorded, so the session
            # stops at a point `--continue` picks up without losing anything.
            abort = bindings.abort
            if abort is None or abort.triggered or abort.handover:
                return
            if not abort.build_slot_requested and not (
                task_kind == "triage_issue" and _verdict_opens_pr(inputs, bindings)
            ):
                return
            abort.handover = True
            # Stopping joins the reader thread this listener runs on.
            threading.Thread(target=abort.signal, args=("moving to a regular slot",), daemon=True).start()

        try:
            client.install_headless_ui()
            client.on_tool_execution_start(_on_tool_start)
            client.on_tool_execution_end(_on_tool_end)
            client.on_host_tool_completed(_on_host_tool_completed)
            client.on_message_update(_on_msg)
            if inputs.light:
                client.on_turn_end(_on_turn_end)

            phases = persona.seed_phases(task_kind, profile=repo_profile)
            if phases:
                try:
                    if task_kind in ("triage_issue", "review_pr", "handle_intake") and not resuming:
                        # Fresh kickoff tasks seed the full plan.
                        client.set_todos(phases)
                    elif task_kind in ("triage_issue", "review_pr", "handle_intake"):
                        # Resumed kickoff tasks keep prior todo state from the
                        # JSONL transcript; re-seeding would clobber progress.
                        log.info(
                            "set_todos skipped (resume)",
                            extra={"issue": bindings.issue_key, "task": task_kind},
                        )
                    else:
                        # Follow-up: keep prior phases (e.g. Reproduce / Fix / PR)
                        # so the agent still sees the context, but append the
                        # follow-up phase at the end.
                        client.set_todos([*client.get_todos(), *phases])
                except RpcError as exc:
                    log.warning("set_todos failed", extra={"err": str(exc)})

            log.info(
                "rpc_start",
                extra={"issue": bindings.issue_key, "task": task_kind, "branch": bindings.workspace.branch},
            )
            hard_timeout_seconds = (
                _task_timeout(settings, repo_profile, task_kind) + settings.task_timeout_hard_grace_seconds
            )
            hard_timeout_fired = threading.Event()

            def _hard_stop() -> None:
                hard_timeout_fired.set()
                log.warning(
                    "rpc_hard_timeout",
                    extra={"issue": bindings.issue_key, "task": task_kind, "timeout": hard_timeout_seconds},
                )
                try:
                    _cancel_hook()
                except Exception:
                    log.exception(
                        "rpc hard timeout stop failed", extra={"issue": bindings.issue_key, "task": task_kind}
                    )

            hard_timer = threading.Timer(hard_timeout_seconds, _hard_stop)
            hard_timer.daemon = True
            hard_timer.start()
            try:
                turn = _drive_turn(
                    client,
                    prompt,
                    task_kind=task_kind,
                    inputs=inputs,
                    bindings=bindings,
                    tools_called=tools_called,
                )
                if turn is None:
                    return None
            finally:
                hard_timer.cancel()
            if hard_timeout_fired.is_set():
                raise TimeoutError("omp task exceeded hard timeout")
            if turn is not None and turn.assistant_message is not None:
                stop_reason = turn.assistant_message.get("stopReason")
                if stop_reason == "error":
                    error_msg = turn.assistant_message.get("errorMessage") or "model returned error"
                    raise RuntimeError(f"omp agent error (stopReason=error): {error_msg}")
            log.info(
                "rpc_done",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "messages": len(turn.messages),
                    "events": len(turn.events),
                },
            )
            return turn.assistant_text
        finally:
            unregister_cancel_hook()


async def run_task(
    *,
    task_kind: str,
    inputs: TaskInputs,
    comment: CommentInfo | None = None,
    pr_number: int | None = None,
    review_payload: dict[str, Any] | None = None,
    pr: PullRequestInfo | None = None,
    directive: DirectiveInfo | None = None,
    thread: tuple[ThreadMessage, ...] = (),
) -> str | None:
    """Async wrapper that runs the synchronous RPC driver on a worker thread."""
    review_mode = _is_pr_head_checkout(task_kind, inputs.workspace)
    repo_profile = _task_profile(inputs)
    if repo_profile.load_repo_prompt_fragments:
        fragments = await inputs.github.get_repo_prompt_fragments(inputs.repo.full_name)
        if fragments:
            repo_profile = repo_profile.model_copy(
                update={"prompt_fragments": {**fragments, **repo_profile.prompt_fragments}}
            )
    loop = asyncio.get_running_loop()
    release_binding: ReleaseToolContext | None = None
    if inputs.release is not None:
        release_key = f"{inputs.repo.full_name}#{inputs.release.tag}"
        release_row = inputs.db.get_release(release_key)
        if release_row is None:
            raise RuntimeError(f"release state missing for {release_key}")
        release_binding = ReleaseToolContext(
            repo=inputs.repo.full_name,
            tag=inputs.release.tag,
            version=inputs.release.version,
            key=release_key,
            expected_sha=release_row.current_sha,
            default_branch=inputs.release.default_branch,
        )
    intake_binding: IntakeToolContext | None = None
    if inputs.intake is not None:
        intake_binding = IntakeToolContext(
            key=inputs.intake.key,
            kind=inputs.intake.kind,
            repo=inputs.repo.full_name,
            workspace_id=inputs.intake.workspace_id,
            draft_pr=inputs.intake.draft_pr,
            forbidden_tokens=inputs.intake.forbidden_tokens,
        )
    bindings = ToolBindings(
        db=inputs.db,
        github=inputs.github,
        git_transport=inputs.git_transport,
        repo=inputs.repo,
        issue=inputs.issue,
        workspace=inputs.workspace,
        loop=loop,
        settings=inputs.settings,
        author_name=inputs.settings.resolved_author_name,
        author_email=inputs.settings.git_author_email,
        inbound_thread_number=pr_number,
        inbound_is_pr=pr_number is not None,
        review_mode=review_mode,
        impl_authorized=bool(directive is not None and directive.authorizes_impl),
        slot_uid=inputs.slot_uid,
        light=inputs.light,
        abort=AbortController(),
        release=release_binding,
        intake=intake_binding,
        repo_profile=repo_profile,
        artifact_cache=inputs.artifact_cache,
    )
    # Seed consulted note IDs from prior tool calls on this issue (for `--continue` resumes).
    bindings.consulted_note_ids.update(inputs.db.consulted_note_ids_for_issue(bindings.issue_key))
    # Interrupted between the verdict and the move: nothing is left to triage.
    if inputs.light and task_kind == "triage_issue" and _verdict_opens_pr(inputs, bindings):
        raise WorkSlotNeeded
    resuming = _has_prior_session(inputs.workspace.session_dir)
    repo_notes_md = _select_kickoff_notes(
        task_kind=task_kind,
        inputs=inputs,
        bindings=bindings,
        pr=pr,
        resuming=resuming,
    )
    prompt = _build_prompt(
        task_kind,
        inputs,
        profile=repo_profile,
        comment=comment,
        pr_number=pr_number,
        review_payload=review_payload,
        pr=pr,
        directive=directive,
        thread=thread,
        resuming=resuming,
        repo_notes=repo_notes_md,
    )
    try:
        result = await asyncio.to_thread(
            _run_rpc_blocking,
            inputs,
            task_kind=task_kind,
            prompt=prompt,
            loop=loop,
            bindings=bindings,
            directive=directive,
        )
    except BaseException:
        # Failed/aborted task: NEVER capture, the artifacts may be inconsistent
        # with the source state and would poison the cache.
        raise
    else:
        if bindings.abort is not None and bindings.abort.handover:
            raise WorkSlotNeeded
        if inputs.intake is not None and intake_binding is not None:
            inputs.intake.pr_number = intake_binding.pr_number
            inputs.intake.pr_url = intake_binding.pr_url
            inputs.intake.pr_title = intake_binding.pr_title
            inputs.intake.dismissed_resolution = intake_binding.dismissed_resolution
            inputs.intake.dismissed_reason = intake_binding.dismissed_reason
        # Outputs built from a contributor's PR head never enter the shared cache.
        if not review_mode:
            await asyncio.to_thread(_capture_artifact_caches, inputs)
        return result


def _select_kickoff_notes(
    *,
    task_kind: str,
    inputs: TaskInputs,
    bindings: ToolBindings,
    pr: PullRequestInfo | None,
    resuming: bool,
) -> str:
    """Resolve Turn-0 repository notes for `triage_issue` and `review_pr`, tracking hits."""
    notes_cfg = bindings.repo_profile.notes
    if not notes_cfg.enabled or notes_cfg.max_injected_notes <= 0 or resuming:
        return ""
    matched: list[Any] = []
    if task_kind == "review_pr" and pr is not None:
        repo_dir = Path(inputs.workspace.repo_dir)
        touched = blame.changed_files_between(
            repo_dir, f"origin/{pr.base_ref}", "HEAD", triple_dot=True, slot_uid=inputs.slot_uid
        )
        if not touched and pr.base_ref != inputs.repo.default_branch:
            touched = blame.changed_files_between(
                repo_dir, f"origin/{inputs.repo.default_branch}", "HEAD", triple_dot=True, slot_uid=inputs.slot_uid
            )
        if touched:
            matched = notes.relevant_notes_for_paths(
                inputs.db,
                inputs.repo.full_name,
                touched,
                limit=notes_cfg.max_injected_notes,
            )
    elif task_kind == "triage_issue" and inputs.issue is not None:
        matched = notes.relevant_notes_for_issue(
            inputs.db,
            inputs.issue,
            limit=notes_cfg.max_injected_notes,
        )
    if not matched:
        return ""
    note_ids = [note.id for note in matched]
    bindings.consulted_note_ids.update(note_ids)
    inputs.db.increment_note_hits(note_ids)
    return notes.render_notes_markdown(matched)


def _is_pr_head_checkout(task_kind: str, workspace: Workspace) -> bool:
    """Whether the worktree holds a contributor's PR head (review mode).

    Code there is untrusted: tools still run it, but nothing built from it may
    be written to the shared artifact cache, where default-branch workspaces
    would reuse it.
    """
    return task_kind == "review_pr" or is_pr_head_branch(workspace.branch)


def _task_profile(inputs: TaskInputs) -> RepoProfile:
    return inputs.workspace.profile or inputs.settings.for_repo(inputs.repo.full_name)


def _capture_artifact_caches(inputs: TaskInputs) -> None:
    """Best-effort: store the workspace's fresh build outputs under their keys.
    Runs after a successful task on a worker thread, once per configured
    artifact cache. ANY failure is logged and swallowed — cache errors NEVER
    fail a task.
    """
    cache = inputs.artifact_cache
    if cache is None:
        return
    profile = _task_profile(inputs)
    if not profile.artifact_caches:
        return
    workspace = inputs.workspace
    expected_uid = (
        inputs.slot_uid
        if inputs.slot_uid is not None and os.geteuid() == 0 and sys.platform == "linux"
        else os.geteuid()
    )
    for spec in profile.artifact_caches:
        src_dir = workspace.repo_dir / spec.output_dir
        if not src_dir.exists():
            continue
        try:
            key = artifact_compute_key(workspace.repo_dir, spec, slot_uid=inputs.slot_uid)
        except Exception as exc:
            log.debug(
                "artifact_cache capture key compute failed",
                extra={"workspace": workspace.workspace_key, "cache": spec.name, "err": str(exc)},
            )
            continue
        try:
            stored = cache.capture(
                spec,
                workspace.repo_full_name,
                key,
                src_dir,
                source_workspace=workspace.workspace_key,
                expected_uid=expected_uid,
            )
        except Exception as exc:
            log.warning(
                "artifact_cache capture failed",
                extra={"workspace": workspace.workspace_key, "cache": spec.name, "key": key, "err": str(exc)},
            )
            continue
        log.info(
            "artifact_cache",
            extra={
                "action": "stored" if stored is not None else "skip",
                "cache": spec.name,
                "workspace": workspace.workspace_key,
                "repo": workspace.repo_full_name,
                "key": key,
                "cache_dir": str(stored) if stored else None,
            },
        )


__all__ = [
    "DirectiveInfo",
    "ReleaseTaskContext",
    "TaskInputs",
    "IntakeTaskContext",
    "ThreadMessage",
    "run_task",
]
