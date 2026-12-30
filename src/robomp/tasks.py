"""Task entry points dispatched off the durable event queue."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

import httpx

from robomp import persona
from robomp.config import Settings
from robomp.db import FINALIZED_STATES, Database, IssueRow, IssueState, issue_key
from robomp.git_ops import rev_parse_head
from robomp.github_backend import GitHubBackend
from robomp.github_client import (
    REPO_CONFIG_DIRECTORY,
    CommentInfo,
    GitHubError,
    IssueInfo,
    PullRequestInfo,
    ReactionSubject,
    RepoInfo,
    parse_issue_payload,
)
from robomp.github_events import RouteDecision
from robomp.intake import (
    cleanup_intake_staging,
    intake_staging_dir,
    public_forbidden_tokens,
    resolve_intake_runtime,
    try_ack_intake_item,
)
from robomp.push_intake import DIGEST_KIND, digest_prompt_fields
from robomp.repo_build import resolve_repo_build
from robomp.sandbox import GitTransport, SandboxManager, Workspace, _slot_subprocess_kwargs, write_as_slot
from robomp.steering import Speaker
from robomp.trace_summary import crash_location, format_crash_backtrace, format_system_specs, scrub_text
from robomp.worker import (
    DirectiveInfo,
    IntakeTaskContext,
    ReleaseTaskContext,
    TaskInputs,
    ThreadMessage,
    run_task,
)

log = logging.getLogger(__name__)

_T = TypeVar("_T")


async def _run_workspace_op(func: Callable[..., _T], /, **kwargs: object) -> _T:
    """Offload a blocking sandbox workspace op to a worker thread, uncancellably.

    Workspace setup/teardown (git clone/fetch, worktree add/remove, chown) is
    blocking, so it runs off the event loop via a thread. Unlike a bare
    ``await asyncio.to_thread(...)``, cancelling the awaiting coroutine here does
    NOT detach the still-running thread: the thread holds the per-repo lock and
    owns the slot mid-setup, and ``_run_event``'s ``finally`` reaps/releases that
    slot on cancellation. If the await detached, the reaped slot could be reused
    while the thread is still touching it. So on cancellation we drain the thread
    to completion before propagating, gating the caller's ``finally`` behind the
    thread. The inner subprocesses are timeout-bounded, so completion is assured.
    """
    inner = asyncio.ensure_future(asyncio.to_thread(func, **kwargs))
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        # A repeated cancel can interrupt even a shielded await, so loop until
        # the thread is actually done; swallow the inner's own outcome and
        # re-raise the cancellation the caller expects.
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if not inner.cancelled() and inner.exception() is not None:
            log.warning(
                "workspace op %s raised during caller cancellation",
                getattr(func, "__name__", func),
                exc_info=inner.exception(),
            )
        raise


async def _prepare_workspace(
    prepare: Callable[..., Workspace], *, settings: Settings, github: GitHubBackend, repo: str, **kwargs: object
) -> Workspace:
    profile = settings.for_repo(repo)
    if not profile.uses_repo_build:
        return await _run_workspace_op(prepare, repo=repo, **kwargs)
    profile = await resolve_repo_build(github, repo, profile)
    return await _run_workspace_op(prepare, repo=repo, profile=profile, **kwargs)


def _comment_from_payload(payload: Mapping[str, Any]) -> CommentInfo:
    c = payload.get("comment") or {}
    user = c.get("user") or {}
    return CommentInfo(
        id=int(c.get("id") or 0),
        author=str(user.get("login") or ""),
        body=str(c.get("body") or ""),
        created_at=str(c.get("created_at") or ""),
    )


def _speaker_from_payload(payload: Mapping[str, Any]) -> Speaker:
    """Who the webhook receiver found to have written this follow-up; the least trusted if it did not say."""
    return Speaker(**(payload.get("_robomp_speaker") or {}))


def pickup_reaction_target(
    decision: RouteDecision, payload: Mapping[str, Any], db: Database
) -> tuple[ReactionSubject, int] | None:
    """Where a newly queued webhook gets its 👀: the issue, PR or comment its handler will act on.

    The webhook receiver reacts on arrival, before a slot frees, so this
    predicts the handlers' silent drops from local state: a comment on an
    issue robomp never triaged (unless it carries a directive), a follow-up on
    a closed duplicate, a PR whose review is already submitted, and a comment
    on a PR under contributor review. Handlers that answer with a canned
    reply still count. Lifecycle and release events get none.
    """
    repo = decision.repo
    if repo is None or decision.issue_key is None:
        return None
    has_directive = decision.directive and bool((decision.directive_body or "").strip())
    if decision.task == "triage_issue":
        number = (payload.get("issue") or {}).get("number")
        return ("issue", number) if isinstance(number, int) else None
    if decision.task == "review_pr":
        number = (payload.get("pull_request") or {}).get("number")
        if not isinstance(number, int) or db.has_successful_tool_call(issue_key(repo, number), "submit_pr_review"):
            return None
        return "issue", number
    if decision.task == "handle_comment":
        row = db.get_issue(decision.issue_key)
        if not has_directive and (row is None or (row.state in FINALIZED_STATES and row.classification == "duplicate")):
            return None
    elif decision.task == "handle_pr_conversation":
        number = (payload.get("issue") or {}).get("number")
        row = db.find_issue_by_pr(repo, number) if isinstance(number, int) else None
        if row is not None and row.state == "reviewing":
            return None
    elif decision.task != "handle_review":
        return None
    comment_id = (payload.get("comment") or {}).get("id")
    if not isinstance(comment_id, int):
        return None
    return ("review_comment" if decision.task == "handle_review" else "issue_comment"), comment_id


async def react_eyes(github: GitHubBackend, repo: str, subject: ReactionSubject, subject_id: int) -> None:
    """Best-effort 👀 on a queued delivery's target (see `pickup_reaction_target`); failures are only logged."""
    try:
        await github.add_reaction(repo, subject=subject, subject_id=subject_id, content="eyes")
    except (GitHubError, httpx.HTTPError) as exc:
        log.warning(
            "pickup reaction failed", extra={"repo": repo, "subject": subject, "id": subject_id, "err": str(exc)}
        )


def _directive_from_payload(payload: Mapping[str, Any]) -> DirectiveInfo | None:
    """Extract the maintainer directive the webhook handler stashed, if any."""
    raw = payload.get("_robomp_directive")
    if not isinstance(raw, Mapping):
        return None
    body = raw.get("body")
    author = raw.get("author")
    if not isinstance(body, str) or not body.strip():
        return None
    if not isinstance(author, str) or not author.strip():
        return None
    pragmas: list[tuple[str, str]] = []
    raw_pragmas = raw.get("pragmas")
    if isinstance(raw_pragmas, list):
        for entry in raw_pragmas:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                k, v = entry
                if isinstance(k, str) and isinstance(v, str):
                    pragmas.append((k, v))
    return DirectiveInfo(
        body=body,
        author=author,
        pragmas=tuple(pragmas),
        authorizes_impl=bool(raw.get("authorizes_impl")),
    )


async def _fetch_thread(
    github: GitHubBackend,
    repo: str,
    number: int,
    *,
    is_pr: bool,
) -> tuple[ThreadMessage, ...]:
    """Pull the full conversation thread (body + comments + reviews) for `number`.

    Best-effort: any sub-fetch that fails is logged + dropped so a stale
    review-comments endpoint doesn't block the directive from running.
    """
    messages: list[ThreadMessage] = []

    # 1. The issue / PR body itself. Use get_issue (issues endpoint also
    #    returns PRs in GitHub's data model).
    try:
        item = await github.get_issue(repo, number)
        if item.body and item.body.strip():
            messages.append(
                ThreadMessage(
                    kind="pr_body" if is_pr else "issue_body",
                    author=item.author or "",
                    body=item.body,
                    created_at="",  # not exposed by IssueInfo
                )
            )
    except GitHubError as exc:
        log.warning("thread body fetch failed", extra={"repo": repo, "n": number, "err": str(exc)})

    # 2. Conversation comments (issue OR PR conversation).
    try:
        for c in await github.list_comments(repo, number):
            messages.append(
                ThreadMessage(
                    kind="comment",
                    author=c.author,
                    body=c.body,
                    created_at=c.created_at,
                )
            )
    except GitHubError as exc:
        log.warning("thread comments fetch failed", extra={"err": str(exc)})

    if is_pr:
        # 3. Inline review comments (attached to a path:line).
        try:
            for r in await github.list_review_comments(repo, number):
                messages.append(
                    ThreadMessage(
                        kind="review_comment",
                        author=r.author,
                        body=r.body,
                        created_at=r.created_at,
                        path=r.path,
                        line=r.line,
                    )
                )
        except GitHubError as exc:
            log.warning("thread review-comments fetch failed", extra={"err": str(exc)})
        # 4. Top-level reviews (summaries).
        try:
            for rv in await github.list_pr_reviews(repo, number):
                messages.append(
                    ThreadMessage(
                        kind="review",
                        author=rv.author,
                        body=rv.body,
                        created_at=rv.submitted_at,
                        state=rv.state,
                    )
                )
        except GitHubError as exc:
            log.warning("thread reviews fetch failed", extra={"err": str(exc)})

    # ISO 8601 strings sort chronologically. Body has no timestamp so it
    # sorts first (empty string < any "2026-…" string).
    messages.sort(key=lambda m: m.created_at or "")
    return tuple(messages)


async def _attach_thread(
    github: GitHubBackend,
    directive: DirectiveInfo | None,
    repo: str,
    number: int,
    *,
    is_pr: bool,
) -> DirectiveInfo | None:
    """Hydrate a directive with the live conversation thread (or no-op if None)."""
    if directive is None:
        return None
    thread = await _fetch_thread(github, repo, number, is_pr=is_pr)
    return DirectiveInfo(
        body=directive.body,
        author=directive.author,
        thread=thread,
        pragmas=directive.pragmas,
        authorizes_impl=directive.authorizes_impl,
    )


async def _resolve_repo_and_issue(
    github: GitHubBackend,
    payload: Mapping[str, Any],
) -> tuple[RepoInfo, IssueInfo]:
    repo, issue = parse_issue_payload(payload)
    if not issue.body:
        # Webhook payloads sometimes omit body; refetch to be safe.
        try:
            issue = await github.get_issue(repo.full_name, issue.number)
        except GitHubError as exc:
            log.warning("issue refetch failed", extra={"err": str(exc)})
    return repo, issue


async def _resolve_issue_row_for_pr(
    *,
    db: Database,
    github: GitHubBackend,
    repo_full: str,
    pr_number: int,
) -> tuple[IssueRow | None, PullRequestInfo | None]:
    """Find the originating issue row for a PR, repairing stale mappings when possible."""
    issue_row = db.find_issue_by_pr(repo_full, pr_number)
    pr_info: PullRequestInfo | None = None
    if issue_row is None or issue_row.branch is None:
        try:
            pr_info = await github.get_pull_request(repo_full, pr_number)
        except GitHubError as exc:
            log.warning("PR metadata fetch failed", extra={"repo": repo_full, "pr": pr_number, "err": str(exc)})
            return issue_row, None

    if issue_row is None and pr_info is not None and pr_info.head_ref:
        issue_row = db.find_issue_by_branch(repo_full, pr_info.head_ref)
        if issue_row is not None:
            db.set_issue_pr(issue_row.key, pr_number)
            issue_row = db.get_issue(issue_row.key) or issue_row
    elif issue_row is not None and issue_row.branch is None and pr_info is not None and pr_info.head_ref:
        db.set_issue_branch(issue_row.key, pr_info.head_ref)
        issue_row = db.get_issue(issue_row.key) or issue_row
    return issue_row, pr_info


def _can_handle_pr_directly(*, settings: Settings, repo_full: str, pr: PullRequestInfo) -> bool:
    """Only bot-owned same-repo PR branches are safe to amend directly."""
    if not pr.head_ref:
        log.info("skip: PR has no head ref", extra={"repo": repo_full, "pr": pr.number})
        return False
    if pr.author.lower() != settings.bot_login.lower():
        log.info(
            "skip: unmapped PR not authored by bot",
            extra={"repo": repo_full, "pr": pr.number, "author": pr.author},
        )
        return False
    if pr.head_repo.lower() != repo_full.lower():
        log.info(
            "skip: unmapped PR head is not this repo",
            extra={"repo": repo_full, "pr": pr.number, "head_repo": pr.head_repo},
        )
        return False
    return True


_BLOCKING_RELEASE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
_FAILED_RELEASE_JOB_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


async def _release_failure_dossier(
    github: GitHubBackend,
    repo: str,
    *,
    head_sha: str,
) -> tuple[str, tuple[str, ...]]:
    """Collect bounded failing-job diagnostics for one release commit."""
    runs = await github.list_workflow_runs(repo, head_sha=head_sha)
    sections: list[str] = []
    overflow: list[str] = []
    run_urls: list[str] = []
    included = 0
    for run in runs:
        if run.conclusion not in _BLOCKING_RELEASE_CONCLUSIONS:
            continue
        if run.html_url:
            run_urls.append(run.html_url)
        jobs = await github.list_workflow_jobs(repo, run.id)
        for job in jobs:
            if job.conclusion in _FAILED_RELEASE_JOB_CONCLUSIONS:
                continue
            if included >= 5:
                overflow.append(f"- {run.name} / {job.name} (job {job.id}) — {job.html_url}")
                continue
            included += 1
            log_tail = await github.get_job_log_tail(repo, job.id, tail_lines=120)
            failed_steps = ", ".join(job.failed_steps) if job.failed_steps else "(not reported)"
            sections.append(
                f"## {run.name} / {job.name} ({job.conclusion or job.status}) — {job.html_url}\n"
                f"Failed steps: {failed_steps}\n\n"
                f"````text\n{log_tail}\n````"
            )
    if overflow:
        sections.append("## Additional failing jobs\n" + "\n".join(overflow))
    if not sections:
        sections.append("No failing jobs were reported by the Actions jobs API.")
    return "\n\n".join(sections), tuple(dict.fromkeys(run_urls))


def release_tag(settings: Settings, payload: Mapping[str, Any]) -> str | None:
    """The tag a release-commit `workflow_run` delivery is about (`<tag_prefix><version>`), or None.

    Release state, its session and its host-tool audit rows are keyed
    `<repo>#<tag>`; the console resolves a delivery's release through this too.
    """
    run = payload.get("workflow_run")
    repository = payload.get("repository")
    if not isinstance(run, Mapping) or not isinstance(repository, Mapping):
        return None
    repo_full = str(repository.get("full_name") or "")
    head_commit = run.get("head_commit")
    message = str(head_commit.get("message") or "") if isinstance(head_commit, Mapping) else ""
    if not repo_full:
        return None
    release_cfg = settings.for_repo(repo_full).release
    if not message.startswith(release_cfg.commit_prefix):
        return None
    remainder = message.removeprefix(release_cfg.commit_prefix).strip()
    version_token = remainder.split(maxsplit=1)[0] if remainder else ""
    version = version_token.removeprefix(release_cfg.tag_prefix)
    return f"{release_cfg.tag_prefix}{version}" if version else None


async def handle_release_ci(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
) -> None:
    """Advance one release tag from a completed GitHub Actions verdict."""
    run = payload.get("workflow_run")
    repository = payload.get("repository")
    if not isinstance(run, Mapping) or not isinstance(repository, Mapping):
        log.info("skip: incomplete release workflow payload")
        return
    repo_full = str(repository.get("full_name") or "")
    default_branch = str(repository.get("default_branch") or "")
    head_sha = str(run.get("head_sha") or "")
    run_name = str(run.get("name") or "")
    run_url = str(run.get("html_url") or "")
    conclusion = str(run.get("conclusion") or "")
    if not repo_full or not default_branch or not head_sha:
        log.info("skip: unparseable release workflow", extra={"repo": repo_full, "sha": head_sha})
        return
    release_cfg = settings.for_repo(repo_full).release
    tag = release_tag(settings, payload)
    if tag is None:
        log.info("skip: unparseable release workflow", extra={"repo": repo_full, "sha": head_sha})
        return
    version = tag.removeprefix(release_cfg.tag_prefix)

    remote_tag_sha = await github.get_tag_sha(repo_full, tag)
    if remote_tag_sha is None:
        log.info("skip: release tag absent", extra={"repo": repo_full, "tag": tag})
        return
    if head_sha != remote_tag_sha:
        log.info(
            "skip: stale release workflow",
            extra={"repo": repo_full, "tag": tag, "event_sha": head_sha, "tag_sha": remote_tag_sha},
        )
        return

    key = f"{repo_full}#{tag}"
    active = db.get_active_release(repo_full)
    row = db.get_release(key)
    if row is None:
        session_dir = sandbox.workspace_root(repo_full, "release") / f".omp-session-{tag}"
        row = db.upsert_release(
            repo=repo_full,
            tag=tag,
            version=version,
            current_sha=head_sha,
            session_dir=str(session_dir),
        )
    if active is not None and active.key != key:
        db.set_release_state(active.key, "superseded")
    if row.state in {"green", "failed", "superseded"}:
        log.info("skip: release already terminal", extra={"key": key, "state": row.state})
        return
    if row.current_sha != head_sha:
        db.set_release_sha(key, head_sha)
        row = db.get_release(key) or row

    if conclusion == "success":
        runs = await github.list_workflow_runs(repo_full, head_sha=head_sha)
        if any(other.status != "completed" for other in runs):
            log.info("release waiting on workflow runs", extra={"key": key})
            return
        if any(other.conclusion in _BLOCKING_RELEASE_CONCLUSIONS for other in runs):
            log.info("release waiting on failed workflow event", extra={"key": key})
            return
        release = await github.get_release_by_tag(repo_full, tag)
        if release is None or release.draft:
            db.set_release_state(key, "failed", error="CI green but GitHub Release missing/draft")
            return
        db.set_release_state(key, "green")
        return

    if conclusion in {"failure", "timed_out", "startup_failure"}:
        if not (row.state == "fixing" and row.last_failed_sha == head_sha):
            if row.rounds >= release_cfg.max_rounds:
                db.set_release_state(
                    key,
                    "failed",
                    error=f"round cap {release_cfg.max_rounds} reached; last: {run_name} {run_url}",
                )
                return
            row = db.bump_release_round(key, failed_sha=head_sha)

        clone_url = str(repository.get("clone_url") or "")
        if clone_url:
            repo_info = RepoInfo(
                full_name=repo_full,
                default_branch=default_branch,
                clone_url=clone_url,
                private=bool(repository.get("private")),
            )
        else:
            repo_info = await github.get_repo(repo_full)
        workspace = await _prepare_workspace(
            sandbox.ensure_release_workspace,
            settings=settings,
            github=github,
            repo=repo_full,
            clone_url=repo_info.clone_url,
            default_branch=default_branch,
            tag=tag,
            author_name=settings.resolved_author_name,
            author_email=settings.git_author_email,
            slot_uid=slot_uid,
        )
        workspace_head = await asyncio.to_thread(
            rev_parse_head,
            workspace.repo_dir,
            safe_directory=workspace.repo_dir,
            **_slot_subprocess_kwargs(slot_uid, slot_group=settings.slot_group),
        )
        if workspace_head != head_sha:
            db.set_release_state(key, "failed", error="main moved past release sha; human intervention")
            return

        failures_text, run_urls = await _release_failure_dossier(github, repo_full, head_sha=head_sha)
        release_context = ReleaseTaskContext(
            tag=tag,
            version=version,
            round=row.rounds,
            max_rounds=release_cfg.max_rounds,
            head_sha=head_sha,
            default_branch=default_branch,
            failures_text=failures_text,
            run_urls=run_urls,
        )
        inputs = TaskInputs(
            settings=settings,
            db=db,
            github=github,
            git_transport=git_transport,
            repo=repo_info,
            issue=None,
            release=release_context,
            workspace=workspace,
            delivery_id=delivery_id,
            attempts=attempts,
            slot_uid=slot_uid,
            artifact_cache=sandbox.artifact_cache,
        )
        await run_task(task_kind="handle_release_ci", inputs=inputs)
        updated = db.get_release(key)
        if updated is not None and updated.state == "fixing":
            db.set_release_state(key, "failed", error="agent ended round without retagging")
        return

    if conclusion == "action_required":
        db.set_release_state(key, "failed", error="run needs manual approval")
        return
    log.info("release conclusion ignored", extra={"key": key, "conclusion": conclusion})


async def triage_issue(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
    light: bool = False,
) -> None:
    """Triage an issue and act on the verdict.

    `light` runs in a light slot and raises `WorkSlotNeeded` once the run
    needs a regular one: its verdict leads to a PR, or it has to build.
    """
    repo, issue = await _resolve_repo_and_issue(github, payload)
    if issue.is_pull_request:
        log.info("skip: triage on PR-like issue", extra={"repo": repo.full_name, "n": issue.number})
        return
    key = issue_key(repo.full_name, issue.number)
    existing = db.get_issue(key)
    if existing is None:
        # First-time triage: bail if a PR (human or another bot) already
        # claims to close this issue via Closes/Fixes/Resolves syntax or
        # the Development panel. We never replay closing-PR detection on
        # a follow-up because by then the bot has already committed
        # resources (workspace, omp session) to this issue.
        try:
            closing_prs = await github.list_closing_pull_requests(repo.full_name, issue.number)
        except GitHubError as exc:
            # Fail-open: a transient timeline fetch failure shouldn't
            # block legitimate triage. Worst case we do redundant work.
            log.warning(
                "closing-PR check failed; proceeding with triage",
                extra={"key": key, "err": str(exc)},
            )
            closing_prs = ()
        if closing_prs:
            log.info(
                "skip: issue already covered by an open PR",
                extra={"key": key, "prs": list(closing_prs)},
            )
            return
    elif existing.state in FINALIZED_STATES:
        # Reopen of a finalized issue (issues.reopened): the prior branch is
        # stale (merged/deleted), so tear the workspace down and branch afresh
        # from default — the same teardown the maintainer directive-reopen uses.
        log.info("reopen re-triage", extra={"key": key, "from_state": existing.state})
        await _run_workspace_op(sandbox.remove_workspace, repo=repo.full_name, number=issue.number)
        db.reopen_issue(key)
        if existing.classification:
            # A reopen overrides the earlier verdict (e.g. a maintainer undoing a
            # duplicate close): drop it so `classify_issue` triages from scratch
            # instead of replaying the old workflow.
            db.set_issue_classification(key, None)
            try:
                await github.remove_issue_label(repo.full_name, issue.number, existing.classification)
            except GitHubError as exc:
                log.warning("stale primary label removal failed", extra={"key": key, "err": str(exc)})
    recorded_branch = existing.branch if existing is not None and existing.state not in FINALIZED_STATES else None
    db.upsert_issue(key=key, repo=repo.full_name, number=issue.number, state="reproducing")
    clone_url = repo.clone_url
    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        recorded_branch=recorded_branch,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=issue.number,
        title=issue.title,
        clone_url=clone_url,
        default_branch=repo.default_branch,
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    db.upsert_issue(
        key=key,
        repo=repo.full_name,
        number=issue.number,
        state="reproducing",
        branch=workspace.branch,
        session_dir=str(workspace.session_dir),
    )
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        issue=issue,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        light=light,
        # A retry picks again, in case the model itself was the problem.
        keep_model=db.event_model(delivery_id) if attempts <= 1 else None,
    )
    await run_task(task_kind="triage_issue", inputs=inputs)


async def _reject_repo_config_changes(github: GitHubBackend, repo: str, pr_number: int) -> bool:
    """Refuse before checkout; failures to check the diff must not start an agent."""
    directory_prefix = f"{REPO_CONFIG_DIRECTORY}/"

    def is_protected(path: str) -> bool:
        return path == REPO_CONFIG_DIRECTORY or path.startswith(directory_prefix)

    files = await github.list_pr_files(repo, pr_number)
    for file in files:
        if is_protected(file.path) or (file.status == "renamed" and is_protected(file.previous_path)):
            log.info("skip: PR changes Robomp policy", extra={"repo": repo, "pr": pr_number})
            await github.add_reaction(repo, subject="issue", subject_id=pr_number, content="-1")
            return True

    # GitHub truncates the PR files API at 3,000 files.
    if len(files) >= 3000:
        raise RuntimeError(f"cannot check prompt changes in {repo}#{pr_number}: PR file list may be truncated")
    return False


async def review_pr(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
    light: bool = False,
) -> None:
    """Review an incoming PR; `light` as in `triage_issue`."""
    pr_node = payload.get("pull_request") or {}
    pr_number = int(pr_node.get("number") or 0)
    repo_payload = payload.get("repository") or {}
    repo_full = str(repo_payload.get("full_name") or "")
    if pr_number <= 0 or not repo_full:
        log.info("skip: review_pr missing repo/number")
        return
    profile = settings.for_repo(repo_full)
    if profile.protects_repo_config and await _reject_repo_config_changes(github, repo_full, pr_number):
        return
    if not profile.pr_review.enabled or payload.get("action") == "synchronize":
        return
    try:
        repo = await github.get_repo(repo_full)
        issue = await github.get_issue(repo_full, pr_number)
        pr = await github.get_pull_request(repo_full, pr_number)
    except GitHubError as exc:
        log.warning("review_pr fetch failed", extra={"repo": repo_full, "pr": pr_number, "err": str(exc)})
        return

    labels = {label.lower() for label in issue.labels}
    key = issue_key(repo.full_name, pr_number)
    review_labeled = "triaged" in labels or any(label.startswith("review:") for label in labels)
    if db.has_successful_tool_call(key, "submit_pr_review"):
        log.info("skip: PR review already submitted", extra={"repo": repo_full, "pr": pr_number})
        return
    if review_labeled:
        log.info(
            "review labels present without submitted review; retrying",
            extra={"repo": repo_full, "pr": pr_number, "labels": sorted(labels)},
        )

    db.upsert_issue(key=key, repo=repo.full_name, number=pr_number, state="reviewing", pr_number=pr_number)
    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=pr_number,
        title=issue.title,
        clone_url=repo.clone_url,
        default_branch=repo.default_branch,
        pr_head=pr_number,
        pr_head_ref=pr.head_ref or None,
        pr_head_sha=pr.head_sha or None,
        pr_head_same_repo=(pr.head_repo == repo.full_name),
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    db.upsert_issue(
        key=key,
        repo=repo.full_name,
        number=pr_number,
        state="reviewing",
        branch=workspace.branch,
        session_dir=str(workspace.session_dir),
        pr_number=pr_number,
    )
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        issue=issue,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        light=light,
        keep_model=db.event_model(delivery_id) if attempts <= 1 else None,
    )
    await run_task(task_kind="review_pr", inputs=inputs, pr_number=pr_number, pr=pr)
    return


async def handle_comment(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
) -> None:
    repo, issue = await _resolve_repo_and_issue(github, payload)
    key = issue_key(repo.full_name, issue.number)
    existing = db.get_issue(key)
    directive = _directive_from_payload(payload)
    comment = _comment_from_payload(payload)
    clone_url = repo.clone_url

    if existing is None:
        if directive is None:
            log.info("skip: comment on unknown issue", extra={"key": key})
            return
        # Maintainer summon on an untriaged issue: bootstrap a row + workspace,
        # then route through triage-with-directive so the agent classifies
        # first and executes the directive in the same RPC turn.
        log.info("directive bootstrap", extra={"key": key, "author": directive.author})
        db.upsert_issue(key=key, repo=repo.full_name, number=issue.number, state="reproducing")
        workspace = await _prepare_workspace(
            sandbox.ensure_workspace,
            settings=settings,
            github=github,
            repo=repo.full_name,
            number=issue.number,
            title=issue.title,
            clone_url=clone_url,
            default_branch=repo.default_branch,
            author_name=settings.resolved_author_name,
            author_email=settings.git_author_email,
            slot_uid=slot_uid,
        )
        db.upsert_issue(
            key=key,
            repo=repo.full_name,
            number=issue.number,
            state="reproducing",
            branch=workspace.branch,
            session_dir=str(workspace.session_dir),
        )
        inputs = TaskInputs(
            settings=settings,
            db=db,
            github=github,
            git_transport=git_transport,
            repo=repo,
            issue=issue,
            workspace=workspace,
            delivery_id=delivery_id,
            attempts=attempts,
            slot_uid=slot_uid,
            artifact_cache=sandbox.artifact_cache,
        )
        directive = await _attach_thread(github, directive, repo.full_name, issue.number, is_pr=False)
        await run_task(task_kind="triage_issue", inputs=inputs, directive=directive)
        return

    if existing.state in FINALIZED_STATES:
        if directive is None:
            log.info("skip: comment on finalized issue", extra={"key": key, "state": existing.state})
            if existing.classification == "duplicate":
                # The close comment asked for what differs so a maintainer can
                # reopen; the canned "reopen" reply would contradict it, since a
                # reporter cannot reopen an issue someone else closed.
                return
            try:
                await github.post_comment(
                    repo.full_name,
                    issue.number,
                    persona.finalized_issue_comment(profile=settings.for_repo(repo.full_name)),
                )
            except GitHubError as exc:
                log.warning("ack comment failed", extra={"err": str(exc)})
            return
        # Maintainer reopen: tear down stale workspace, reset state, branch
        # afresh from default. The old branch may have been merged/deleted.
        log.info("directive reopen", extra={"key": key, "from_state": existing.state, "author": directive.author})
        await _run_workspace_op(sandbox.remove_workspace, repo=repo.full_name, number=issue.number)
        db.reopen_issue(key)
        workspace = await _prepare_workspace(
            sandbox.ensure_workspace,
            settings=settings,
            github=github,
            repo=repo.full_name,
            number=issue.number,
            title=issue.title,
            clone_url=clone_url,
            default_branch=repo.default_branch,
            author_name=settings.resolved_author_name,
            author_email=settings.git_author_email,
            slot_uid=slot_uid,
        )
        db.upsert_issue(
            key=key,
            repo=repo.full_name,
            number=issue.number,
            state="reproducing",
            branch=workspace.branch,
            session_dir=str(workspace.session_dir),
        )
        inputs = TaskInputs(
            settings=settings,
            db=db,
            github=github,
            git_transport=git_transport,
            repo=repo,
            issue=issue,
            workspace=workspace,
            delivery_id=delivery_id,
            attempts=attempts,
            slot_uid=slot_uid,
            artifact_cache=sandbox.artifact_cache,
        )
        directive = await _attach_thread(github, directive, repo.full_name, issue.number, is_pr=False)
        await run_task(task_kind="handle_comment", inputs=inputs, comment=comment, directive=directive)
        return

    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=issue.number,
        title=issue.title,
        clone_url=clone_url,
        default_branch=repo.default_branch,
        existing_branch=existing.branch,
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        issue=issue,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        speaker=_speaker_from_payload(payload),
    )
    directive = await _attach_thread(github, directive, repo.full_name, issue.number, is_pr=False)
    await run_task(task_kind="handle_comment", inputs=inputs, comment=comment, directive=directive)


async def handle_review(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
) -> None:
    pr = payload.get("pull_request") or {}
    pr_number = int(pr.get("number") or 0)
    if pr_number <= 0:
        log.info("skip: review without PR number")
        return
    repo_payload = payload.get("repository") or {}
    repo_full = str(repo_payload.get("full_name") or "")
    if not repo_full:
        log.info("skip: review without repo")
        return
    if settings.for_repo(repo_full).protects_repo_config and await _reject_repo_config_changes(
        github, repo_full, pr_number
    ):
        return
    issue_row, pr_info = await _resolve_issue_row_for_pr(
        db=db,
        github=github,
        repo_full=repo_full,
        pr_number=pr_number,
    )
    if issue_row is None:
        if pr_info is None or not _can_handle_pr_directly(settings=settings, repo_full=repo_full, pr=pr_info):
            return
        issue_number = pr_number
        existing_branch = pr_info.head_ref
    else:
        if issue_row.branch is None:
            log.info("skip: review PR missing branch mapping", extra={"repo": repo_full, "pr": pr_number})
            return
        issue_number = issue_row.number
        existing_branch = issue_row.branch
    try:
        repo = await github.get_repo(repo_full)
        issue = await github.get_issue(repo_full, issue_number)
    except GitHubError as exc:
        log.warning("review fetch failed", extra={"err": str(exc)})
        return
    clone_url = repo.clone_url
    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=issue.number,
        title=issue.title,
        clone_url=clone_url,
        default_branch=repo.default_branch,
        existing_branch=existing_branch,
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    if issue_row is None:
        db.upsert_issue(
            key=issue_key(repo_full, pr_number),
            repo=repo_full,
            number=pr_number,
            state="opened",
            branch=workspace.branch,
            session_dir=str(workspace.session_dir),
            pr_number=pr_number,
        )
    comment = payload.get("comment") or {}
    user = comment.get("user") or {}
    review_payload = {
        "author": str(user.get("login") or ""),
        "body": str(comment.get("body") or ""),
        "path": str(comment.get("path") or ""),
        "line": comment.get("line"),
        "start_line": comment.get("start_line"),
        "original_line": comment.get("original_line"),
    }
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        issue=issue,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        speaker=_speaker_from_payload(payload),
    )
    await run_task(
        task_kind="handle_review",
        inputs=inputs,
        pr_number=pr_number,
        review_payload=review_payload,
    )


async def handle_pr_conversation(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
) -> None:
    """Handle a regular (non-review) comment on a bot-authored PR.

    The `issue_comment.created` payload's `issue.number` IS the PR number on
    these events; we resolve back to the originating issue via the DB and
    drive `handle_comment` so the agent works on the same session/branch.
    """
    repo_payload = payload.get("repository") or {}
    repo_full = str(repo_payload.get("full_name") or "")
    issue_payload = payload.get("issue") or {}
    pr_number = issue_payload.get("number")
    if not repo_full or not isinstance(pr_number, int):
        log.info("skip: pr-conversation missing repo/number")
        return
    if settings.for_repo(repo_full).protects_repo_config and await _reject_repo_config_changes(
        github, repo_full, pr_number
    ):
        return
    issue_row, pr_info = await _resolve_issue_row_for_pr(
        db=db,
        github=github,
        repo_full=repo_full,
        pr_number=pr_number,
    )
    if issue_row is None:
        if pr_info is None or not _can_handle_pr_directly(settings=settings, repo_full=repo_full, pr=pr_info):
            return
    directive = _directive_from_payload(payload)
    if issue_row is not None and issue_row.state == "reviewing":
        log.info("skip: incoming PR conversation unsupported", extra={"key": issue_row.key, "pr": pr_number})
        return
    if issue_row is not None and issue_row.state in FINALIZED_STATES:
        if directive is None:
            log.info("skip: pr-conversation on finalized issue", extra={"key": issue_row.key, "state": issue_row.state})
            # Still acknowledge so the reporter knows the bot saw it.
            try:
                await github.post_comment(
                    repo_full,
                    pr_number,
                    persona.finalized_pr_comment(profile=settings.for_repo(repo_full)),
                )
            except GitHubError as exc:
                log.warning("ack comment failed", extra={"err": str(exc)})
            return
        # Maintainer reopen on a finalized PR: tear down stale workspace and
        # branch afresh on the originating issue. The agent will open a new
        # PR if code changes ship.
        log.info(
            "directive reopen (pr)",
            extra={"key": issue_row.key, "from_state": issue_row.state, "author": directive.author},
        )
        await _run_workspace_op(sandbox.remove_workspace, repo=issue_row.repo, number=issue_row.number)
        db.reopen_issue(issue_row.key)
        issue_row = db.get_issue(issue_row.key) or issue_row
    # Bare @mention with no request body — the route stashes an empty
    # _robomp_directive; _directive_from_payload rejects it but the key
    # being present tells us a mention happened. Reply cheaply without omp.
    if directive is None and payload.get("_robomp_directive") is not None:
        comment = _comment_from_payload(payload)
        log.info(
            "bare mention, prompting for request", extra={"repo": repo_full, "pr": pr_number, "author": comment.author}
        )
        try:
            await github.post_comment(
                repo_full, pr_number, persona.bare_mention_reply(profile=settings.for_repo(repo_full))
            )
        except GitHubError as exc:
            log.warning("bare mention reply failed", extra={"err": str(exc)})
        return
    issue_number = issue_row.number if issue_row is not None else pr_number
    try:
        repo = await github.get_repo(repo_full)
        issue = await github.get_issue(repo_full, issue_number)
    except GitHubError as exc:
        log.warning("pr-conversation fetch failed", extra={"err": str(exc)})
        return
    clone_url = repo.clone_url
    if issue_row is None:
        assert pr_info is not None
        existing_branch = pr_info.head_ref
    else:
        # On a reopen the prior branch is stale (merged/deleted), so branch from
        # default; otherwise reuse the existing branch.
        existing_branch = (
            None if directive and issue_row.state == "reproducing" and issue_row.branch is None else issue_row.branch
        )
        if existing_branch is None and not (directive and issue_row.state == "reproducing"):
            log.info("skip: pr-conversation PR missing branch mapping", extra={"repo": repo_full, "pr": pr_number})
            return
    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=issue.number,
        title=issue.title,
        clone_url=clone_url,
        default_branch=repo.default_branch,
        existing_branch=existing_branch,
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    if issue_row is None:
        db.upsert_issue(
            key=issue_key(repo_full, pr_number),
            repo=repo_full,
            number=pr_number,
            state="opened",
            branch=workspace.branch,
            session_dir=str(workspace.session_dir),
            pr_number=pr_number,
        )
    elif directive is not None and (issue_row.branch is None or issue_row.branch != workspace.branch):
        db.upsert_issue(
            key=issue_row.key,
            repo=issue_row.repo,
            number=issue_row.number,
            state="reproducing",
            branch=workspace.branch,
            session_dir=str(workspace.session_dir),
        )
    comment = _comment_from_payload(payload)
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        issue=issue,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        speaker=_speaker_from_payload(payload),
    )
    thread: tuple[ThreadMessage, ...] = ()
    if directive is None:
        thread = await _fetch_thread(github, repo_full, pr_number, is_pr=True)
    else:
        directive = await _attach_thread(github, directive, repo_full, pr_number, is_pr=True)
    await run_task(
        task_kind="handle_comment",
        inputs=inputs,
        comment=comment,
        pr_number=pr_number,
        directive=directive,
        thread=thread,
    )


async def cleanup_workspace(
    *,
    settings: Settings,
    db: Database,
    sandbox: SandboxManager,
    payload: Mapping[str, Any],
    target_state: IssueState,
) -> None:
    """Tear down the workspace for a finished issue/PR."""
    repo_payload = payload.get("repository") or {}
    repo_full = str(repo_payload.get("full_name") or "")
    if not repo_full:
        return
    issue_payload = payload.get("issue") or payload.get("pull_request") or {}
    number = issue_payload.get("number")
    if not isinstance(number, int):
        return
    # If this is a PR close, map to the originating issue.
    issue_row: IssueRow | None
    if "pull_request" in payload:
        issue_row = db.find_issue_by_pr(repo_full, number)
    else:
        issue_row = db.get_issue(issue_key(repo_full, number))
    if issue_row is None:
        return
    await _run_workspace_op(sandbox.remove_workspace, repo=issue_row.repo, number=issue_row.number)
    db.set_issue_state(issue_row.key, target_state)
    log.info("cleanup", extra={"key": issue_row.key, "state": target_state})


def _copy_staged_intake_files(
    *,
    settings: Settings,
    workspace: Workspace,
    workspace_id: str,
    slot_uid: int | None,
) -> dict[str, str]:
    """Copy staged sanitized diagnostic artifacts into `workspace.context_dir` owned by `slot_uid`."""
    stage_dir = intake_staging_dir(settings.workspace_root, workspace_id)
    copied: dict[str, str] = {}
    for key, filename in (
        ("trace_path", "profile_trace.json"),
        ("summary_path", "profile_summary.md"),
        ("log_path", "diagnostic_log.txt"),
    ):
        src = stage_dir / filename
        dst = workspace.context_dir / filename
        if src.is_file():
            content = src.read_text(encoding="utf-8", errors="replace")
            write_as_slot(dst, content, slot_uid, slot_group=settings.slot_group)
            copied[key] = str(dst)
        elif dst.is_file():
            # Resumed attempt: staging was already moved into context_dir.
            copied[key] = str(dst)
    cleanup_intake_staging(settings.workspace_root, workspace_id)
    return copied


async def handle_intake(
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
    payload: Mapping[str, Any],
    delivery_id: str,
    attempts: int = 0,
    slot_uid: int | None = None,
) -> None:
    """Investigate a crash, performance profile or profile digest and open a PR or dismiss it."""
    intake_key = str(payload.get("intake_key") or "")
    item_row = db.get_intake_item(intake_key) or db.get_intake_item_by_delivery(delivery_id)
    if item_row is None:
        log.warning("skip: intake item missing from local db", extra={"delivery": delivery_id, "key": intake_key})
        return
    if item_row.state in ("done", "dismissed", "pending_ack", "released"):
        log.info("skip: intake item already finished", extra={"key": item_row.key, "state": item_row.state})
        return

    repo_full = item_row.repo
    runtime_cfg = resolve_intake_runtime(settings, db, repo_full)
    # Pushed digests have a switch of their own: the token applications push them with.
    switched_on = (
        settings.intake_push_token_for_repo(repo_full) is not None
        if item_row.kind == DIGEST_KIND
        else runtime_cfg.enabled
    )
    if not switched_on or not settings.allows(repo_full):
        log.info("skip: intake switched off", extra={"repo": repo_full, "key": item_row.key})
        # An earlier attempt may have left a workspace.
        await _run_workspace_op(sandbox.remove_workspace, repo=repo_full, number=item_row.workspace_id)
        cleanup_intake_staging(settings.workspace_root, item_row.workspace_id)
        pending = db.mark_intake_pending_ack(
            item_row.key,
            ack_status="release",
            ack_note="intake was switched off",
        )
        if pending is not None:
            await try_ack_intake_item(settings=settings, db=db, item=pending)
        return

    db.set_intake_running(item_row.key)
    diagnostic_raw = payload.get("diagnostic")
    if not isinstance(diagnostic_raw, Mapping):
        diagnostic_raw = {}

    repo = await github.get_repo(repo_full)
    branch_title = "fix-crash" if item_row.kind == "crash" else "optimize-perf"
    workspace = await _prepare_workspace(
        sandbox.ensure_workspace,
        settings=settings,
        github=github,
        repo=repo.full_name,
        number=item_row.workspace_id,
        title=branch_title,
        clone_url=repo.clone_url,
        default_branch=repo.default_branch,
        author_name=settings.resolved_author_name,
        author_email=settings.git_author_email,
        slot_uid=slot_uid,
    )
    context_paths = await asyncio.to_thread(
        _copy_staged_intake_files,
        settings=settings,
        workspace=workspace,
        workspace_id=item_row.workspace_id,
        slot_uid=slot_uid,
    )

    crash_obj = diagnostic_raw.get("crash") if isinstance(diagnostic_raw.get("crash"), Mapping) else {}
    perf_obj = diagnostic_raw.get("performance") if isinstance(diagnostic_raw.get("performance"), Mapping) else {}
    prompt_diagnostic: dict[str, Any] = {
        "target": scrub_text(str(diagnostic_raw.get("target") or "unknown")),
        "version": scrub_text(str(diagnostic_raw.get("version") or "unknown")),
        "commit": scrub_text(str(diagnostic_raw.get("commit") or "unknown")),
        "process": scrub_text(str(diagnostic_raw.get("process") or "app")),
        "system": format_system_specs(
            diagnostic_raw.get("system") if isinstance(diagnostic_raw.get("system"), Mapping) else None
        ),
        "log_path": context_paths.get("log_path", ""),
    }
    if item_row.kind == "crash":
        prompt_diagnostic.update(
            {
                "thread": scrub_text(str(crash_obj.get("thread") or "")),
                "location": crash_location(crash_obj),
                "message": scrub_text(str(crash_obj.get("message") or "(no panic message)")),
                "backtrace": format_crash_backtrace(crash_obj),
            }
        )
    elif item_row.kind == DIGEST_KIND:
        report_path = workspace.context_dir / "profile_digest.md"
        report = str(diagnostic_raw.get("report") or "")
        await asyncio.to_thread(write_as_slot, report_path, report, slot_uid, slot_group=settings.slot_group)
        prompt_diagnostic = digest_prompt_fields(db, repo_full, diagnostic_raw, report_path=str(report_path))
    else:
        prompt_diagnostic.update(
            {
                "trace_ms": str(perf_obj.get("trace_ms") or 0),
                "profile_summary": str(diagnostic_raw.get("profile_summary") or "(no summary)"),
                "trace_path": context_paths.get("trace_path", ""),
                "summary_path": context_paths.get("summary_path", ""),
            }
        )

    intake_ctx = IntakeTaskContext(
        key=item_row.key,
        kind=item_row.kind,
        workspace_id=item_row.workspace_id,
        diagnostic=prompt_diagnostic,
        draft_pr=runtime_cfg.draft_pr,
        forbidden_tokens=public_forbidden_tokens(item_row, runtime_cfg.base_url),
    )
    inputs = TaskInputs(
        settings=settings,
        db=db,
        github=github,
        git_transport=git_transport,
        repo=repo,
        workspace=workspace,
        delivery_id=delivery_id,
        attempts=attempts,
        slot_uid=slot_uid,
        artifact_cache=sandbox.artifact_cache,
        intake=intake_ctx,
    )

    try:
        await run_task(task_kind="handle_intake", inputs=inputs)
    except Exception:
        # Leave workspace/state alone if interrupted for shutdown retry; if this
        # was the final failure, release the server lease so it can retry or retire.
        if attempts >= settings.event_max_retries:
            await _run_workspace_op(sandbox.remove_workspace, repo=repo.full_name, number=item_row.workspace_id)
            pending = db.mark_intake_pending_ack(
                item_row.key,
                ack_status="release",
                ack_note="worker run failed",
            )
            if pending is not None:
                await try_ack_intake_item(settings=settings, db=db, item=pending)
        raise

    if intake_ctx.pr_number is not None:
        # Promote the diagnostic workspace to the opened PR's workspace so follow-up
        # review comments resume the same session and PR merge/close cleans it up.
        promoted = await _run_workspace_op(
            sandbox.promote_workspace,
            repo=repo.full_name,
            from_id=item_row.workspace_id,
            to_number=intake_ctx.pr_number,
        )
        if promoted is not None:
            db.upsert_issue(
                key=issue_key(repo.full_name, intake_ctx.pr_number),
                repo=repo.full_name,
                number=intake_ctx.pr_number,
                state="opened",
                branch=workspace.branch,
                session_dir=str(promoted / ".omp-session"),
                pr_number=intake_ctx.pr_number,
            )
        pending = db.mark_intake_pending_ack(
            item_row.key,
            ack_status="done",
            ack_resolution="pr_opened",
            pr_number=intake_ctx.pr_number,
            pr_url=intake_ctx.pr_url,
            ack_note=intake_ctx.pr_title,
        )
    elif intake_ctx.dismissed_resolution is not None:
        await _run_workspace_op(sandbox.remove_workspace, repo=repo.full_name, number=item_row.workspace_id)
        pending = db.mark_intake_pending_ack(
            item_row.key,
            ack_status="dismissed",
            ack_resolution=intake_ctx.dismissed_resolution,
            ack_note=intake_ctx.dismissed_reason,
        )
    else:
        await _run_workspace_op(sandbox.remove_workspace, repo=repo.full_name, number=item_row.workspace_id)
        pending = db.mark_intake_pending_ack(
            item_row.key,
            ack_status="release",
            ack_note="task ended without PR or dismissal",
        )

    if pending is not None:
        await try_ack_intake_item(settings=settings, db=db, item=pending)


__all__ = [
    "cleanup_workspace",
    "handle_comment",
    "handle_pr_conversation",
    "handle_release_ci",
    "handle_review",
    "handle_intake",
    "review_pr",
    "triage_issue",
]
