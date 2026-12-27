import asyncio
import logging
import threading
from types import SimpleNamespace

import httpx
import pytest

from robomp import tasks
from robomp.db import Database, issue_key
from robomp.github_client import GitHubClient, IssueInfo, RepoInfo
from robomp.github_events import RouteDecision


def _seed(db: Database, state: str, *, classification: str | None = None, pr_number: int | None = None) -> None:
    db.upsert_issue(key=issue_key("octo/widget", 7), repo="octo/widget", number=7, state=state, pr_number=pr_number)
    if classification:
        db.set_issue_classification(issue_key("octo/widget", 7), classification)


_COMMENT = {"issue": {"number": 7}, "comment": {"id": 801}}
_PR_COMMENT = {"issue": {"number": 12}, "comment": {"id": 801}}


@pytest.mark.parametrize(
    ("task", "payload", "directive", "seed", "expected"),
    [
        ("triage_issue", {"issue": {"number": 7}}, None, None, ("issue", 7)),
        ("review_pr", {"pull_request": {"number": 12}}, None, None, ("issue", 12)),
        ("review_pr", {"pull_request": {"number": 12}}, None, "reviewed", None),
        # Comment on an issue robomp never triaged: dropped unless it is a directive.
        ("handle_comment", _COMMENT, None, None, None),
        ("handle_comment", _COMMENT, "", None, None),  # bare @mention
        ("handle_comment", _COMMENT, "fix it", None, ("issue_comment", 801)),
        ("handle_comment", _COMMENT, None, "fixing", ("issue_comment", 801)),
        # Closed issues get a canned reply, except duplicates, whose close comment already asked.
        ("handle_comment", _COMMENT, None, "closed", ("issue_comment", 801)),
        ("handle_comment", _COMMENT, None, "closed-duplicate", None),
        ("handle_comment", _COMMENT, "reopen", "closed-duplicate", ("issue_comment", 801)),
        ("handle_pr_conversation", _PR_COMMENT, None, "opened", ("issue_comment", 801)),
        ("handle_pr_conversation", _PR_COMMENT, None, "reviewing", None),
        ("handle_review", {"pull_request": {"number": 12}, "comment": {"id": 99}}, None, None, ("review_comment", 99)),
        ("cleanup_workspace", {"issue": {"number": 7}}, None, None, None),
    ],
)
def test_pickup_reaction_target_follows_the_handler_that_will_act(
    db: Database,
    task: str,
    payload: dict[str, object],
    directive: str | None,
    seed: str | None,
    expected: tuple[str, int] | None,
) -> None:
    if seed == "reviewed":
        db.log_tool_call(issue_key="octo/widget#12", tool="submit_pr_review", args={})
    elif seed == "closed-duplicate":
        _seed(db, "closed", classification="duplicate")
    elif seed is not None:
        _seed(db, seed, pr_number=12)
    decision = RouteDecision(
        "queue",
        task,
        "octo/widget",
        issue_key("octo/widget", 7),
        "test",
        directive=directive is not None,
        directive_body=directive,
        directive_author="can1357" if directive is not None else None,
    )

    assert tasks.pickup_reaction_target(decision, payload, db) == expected


async def test_minimal_native_issue_uses_live_repository_metadata() -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/repos/octo/widget"
        return httpx.Response(
            200,
            json={
                "full_name": "octo/widget",
                "default_branch": "develop",
                "clone_url": "https://forge.example/octo/widget.git",
            },
        )

    client = GitHubClient(
        "test", base_url="https://forge.example/api/v1", platform="forgejo", transport=httpx.MockTransport(upstream)
    )
    repo, issue = await tasks._resolve_repo_and_issue(
        client, {"repository": {"full_name": "octo/widget"}, "issue": {"number": 7, "body": "Reproduction supplied"}}
    )
    assert (repo.clone_url, repo.default_branch, issue.number) == (
        "https://forge.example/octo/widget.git",
        "develop",
        7,
    )


async def test_forgejo_review_task_receives_canonical_inline_feedback(db, settings, monkeypatch, tmp_path):
    settings.forge_platform = "forgejo"
    db.upsert_issue(key="octo/widget#7", repo="octo/widget", number=7, state="opened", pr_number=12, branch="fix/issue")
    review = {"id": 13, "user": {"login": "reviewer"}, "comments_count": 1}

    def upstream(req):
        endpoint = req.url.path.removeprefix("/api/v1/repos/octo/widget")
        responses = {
            "": {
                "full_name": "octo/widget",
                "default_branch": "main",
                "clone_url": "https://forge.example/octo/widget.git",
            },
            "/issues/7": {"number": 7, "title": "Report", "state": "open"},
            "/issues/12": {"number": 12, "title": "Fix", "body": "Proposed change", "state": "open"},
            "/issues/12/comments": [{"id": 8, "body": "Earlier discussion"}],
            "/pulls/12/reviews": [review],
            "/pulls/12/reviews/13/comments": [{"id": 16, "path": "src/item.py", "position": 5, "body": "Handle EOF"}],
        }
        assert endpoint in responses, endpoint
        return httpx.Response(200, json=responses[endpoint])

    github = GitHubClient(
        "test", base_url="https://forge.example/api/v1", platform="forgejo", transport=httpx.MockTransport(upstream)
    )
    captured = {}

    async def run_task(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(tasks, "run_task", run_task)
    sandbox = SimpleNamespace(
        artifact_cache=None, ensure_workspace=lambda **_: SimpleNamespace(branch="fix/issue", session_dir=tmp_path)
    )
    await tasks.handle_review(
        settings=settings,
        db=db,
        github=github,
        sandbox=sandbox,
        git_transport=SimpleNamespace(),
        payload={
            "repository": {"full_name": "octo/widget"},
            "pull_request": {"number": 12},
            "review": {"type": "pull_request_review_comment"},
            "comment": {"user": {"login": "reviewer"}},
        },
        delivery_id="review-empty-native-text",
    )
    feedback = captured["review_payload"]
    assert (feedback["body"], feedback["path"], feedback["line"]) == ("Handle EOF", "src/item.py", 5)
    assert {message.body for message in captured["thread"]} == {"Proposed change", "Earlier discussion", "Handle EOF"}


async def test_triage_issue_keeps_event_loop_live_while_workspace_setup_blocks(db, settings, monkeypatch, tmp_path):
    async def _resolve_repo_and_issue(_github, _payload):
        repo = RepoInfo(
            full_name="octo/widget",
            default_branch="main",
            clone_url="https://x/octo/widget.git",
            private=False,
        )
        issue = IssueInfo(
            repo="octo/widget",
            number=1,
            title="bug",
            body="b",
            state="open",
            author="alice",
            labels=(),
            is_pull_request=False,
        )
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve_repo_and_issue)

    async def _no_closing(*a, **k):
        return ()

    github = SimpleNamespace(list_closing_pull_requests=_no_closing)

    entered = threading.Event()
    release = threading.Event()
    captured: dict[str, object] = {}

    def _blocking_ensure(**_kwargs):
        entered.set()
        # True ONLY if a concurrent coroutine set `release` while we blocked here.
        # Blocks a WORKER THREAD (via to_thread) in the fixed code; blocks the
        # LOOP itself in the broken code.
        captured["release_seen_in_time"] = release.wait(1.0)
        return SimpleNamespace(branch="farm/x/y", session_dir=str(tmp_path / "sess"))

    sandbox = SimpleNamespace(artifact_cache=None, ensure_workspace=_blocking_ensure)

    async def _noop_run_task(**_kwargs):
        return None

    monkeypatch.setattr(tasks, "run_task", _noop_run_task)

    async def _releaser():
        # Waits (off-loop) until ensure_workspace has actually started, then
        # releases it. This coroutine can ONLY make progress if the event loop
        # is live while ensure_workspace is blocking.
        await asyncio.to_thread(entered.wait, 1.0)
        assert entered.is_set(), "ensure_workspace never started"
        release.set()

    triage_task = asyncio.create_task(
        tasks.triage_issue(
            settings=settings,
            db=db,
            github=github,
            sandbox=sandbox,
            git_transport=SimpleNamespace(),
            payload={},
            delivery_id="d1",
        )
    )
    releaser_task = asyncio.create_task(_releaser())

    await asyncio.wait_for(triage_task, timeout=3.0)
    await asyncio.wait_for(releaser_task, timeout=1.0)

    assert captured.get("release_seen_in_time") is True, (
        "event loop was frozen during ensure_workspace: the concurrent releaser "
        "could not run, so release.wait timed out (this is the pre-fix hang)"
    )


async def test_run_workspace_op_drains_thread_before_propagating_cancel():
    started = threading.Event()
    proceed = threading.Event()
    finished = threading.Event()

    def slow_op(**_kwargs):
        started.set()
        # Block on the worker thread until the test releases us.
        assert proceed.wait(2.0), "proceed was never set — test bug"
        finished.set()
        return "done"

    task = asyncio.create_task(tasks._run_workspace_op(slow_op))
    # Wait (off-loop) until the worker thread is actually running.
    await asyncio.to_thread(started.wait, 1.0)
    assert started.is_set()

    async def pump(turns: int = 20) -> None:
        # Deterministically advance the loop without a wall-clock sleep: each
        # sleep(0) drains the ready queue, so a DETACHING (pre-fix) helper would
        # resolve `task` within these turns. A draining helper keeps it pending
        # while the worker thread is still blocked on `proceed`.
        for _ in range(turns):
            await asyncio.sleep(0)

    # Cancel the AWAITING coroutine while the thread is mid-flight, then a SECOND
    # time while it is still blocked. The repeated cancel must land on the drain
    # loop's re-`await` and be swallowed by its `continue` branch, NOT abandon
    # the thread. The whole sequence runs under try/finally so any failed assert
    # still releases the worker and cannot leak a blocked thread into later tests.
    try:
        task.cancel()
        await pump()
        assert not task.done(), "helper propagated the first cancel before the thread completed (thread abandoned)"
        task.cancel()
        await pump()
        # The thread is still blocked on `proceed`, so it has not finished and
        # the task has not resolved despite two cancels.
        assert not finished.is_set(), "thread finished before we released it — impossible unless abandoned"
        assert not task.done(), "helper abandoned the thread after a repeated cancel"
    finally:
        proceed.set()

    # The helper must now let the thread finish, THEN raise CancelledError.
    with pytest.raises(asyncio.CancelledError):
        await task
    # Deterministic in the fixed helper: the thread completed before the cancel propagated.
    assert finished.is_set(), "thread did not complete before cancellation propagated"


async def test_run_workspace_op_logs_worker_exception_on_concurrent_cancel(caplog):
    started = threading.Event()
    proceed = threading.Event()
    boom = RuntimeError("git exploded")

    def failing_op(**_kwargs):
        started.set()
        assert proceed.wait(2.0), "proceed was never set — test bug"
        raise boom

    task = asyncio.create_task(tasks._run_workspace_op(failing_op))
    await asyncio.to_thread(started.wait, 1.0)
    assert started.is_set()

    # Cancel the caller while the worker is still blocked (mid-flight), so the
    # helper enters its cancel-drain loop and is awaiting the shielded inner.
    task.cancel()
    await asyncio.sleep(0.05)

    with caplog.at_level(logging.WARNING, logger="robomp.tasks"):
        # Release the worker so inner completes WITH an exception while the
        # helper is draining -> the drain's `await shield(inner)` re-raises boom,
        # breaks the loop, and the guarded log.warning must fire.
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "worker exception during cancel was not logged"
    assert any(r.exc_info and r.exc_info[1] is boom for r in warnings), (
        "the worker's exception was not attached to the warning"
    )


async def test_triage_issue_reopen_tears_down_finalized_workspace(db, settings, monkeypatch, tmp_path):
    """Re-triage of a finalized (reopened) issue must clear the stale workspace first.

    The prior branch was merged/deleted when the issue finalized, so a reopen has
    to branch afresh — mirroring the maintainer directive-reopen teardown. That
    still holds when the first attempt fails and the event is retried.
    """

    async def _resolve_repo_and_issue(_github, _payload):
        repo = RepoInfo(
            full_name="octo/widget",
            default_branch="main",
            clone_url="https://x/octo/widget.git",
            private=False,
        )
        issue = IssueInfo(
            repo="octo/widget",
            number=1,
            title="bug",
            body="b",
            state="open",
            author="alice",
            labels=(),
            is_pull_request=False,
        )
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve_repo_and_issue)

    # The bot previously finalized this issue: a stale row + workspace exist.
    db.upsert_issue(key="octo/widget#1", repo="octo/widget", number=1, state="closed", branch="farm/x/merged")

    calls: list[str] = []
    branches: list[str | None] = []

    def _remove(**_kwargs):
        calls.append("remove")

    def _ensure(**kwargs):
        calls.append("ensure")
        branches.append(kwargs["recorded_branch"])
        if len(branches) == 1:
            raise OSError("no space left on device")
        return SimpleNamespace(branch="farm/x/y", session_dir=str(tmp_path / "sess"))

    async def _fail_closing(*_a, **_k):
        raise AssertionError("closing-PR guard must not run when a DB row already exists")

    github = SimpleNamespace(list_closing_pull_requests=_fail_closing)
    sandbox = SimpleNamespace(artifact_cache=None, ensure_workspace=_ensure, remove_workspace=_remove)

    async def _noop_run_task(**_kwargs):
        return None

    monkeypatch.setattr(tasks, "run_task", _noop_run_task)

    async def _triage():
        await tasks.triage_issue(
            settings=settings,
            db=db,
            github=github,
            sandbox=sandbox,
            git_transport=SimpleNamespace(),
            payload={},
            delivery_id="d1",
        )

    with pytest.raises(OSError, match="no space left"):
        await _triage()
    await _triage()

    # Teardown must precede re-provisioning, and the row resets to a live state.
    assert calls == ["remove", "ensure", "ensure"]
    assert branches == [None, None]
    row = db.get_issue("octo/widget#1")
    assert row is not None
    assert row.state == "reproducing"


def _repo_and_issue(_github, _payload):
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://x/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=1,
        title="crash",
        body="b",
        state="open",
        author="alice",
        labels=("duplicate", "triaged"),
        is_pull_request=False,
    )
    return repo, issue


async def test_triage_issue_reopen_drops_prior_verdict(db, settings, monkeypatch, tmp_path):
    """A maintainer reopening a bot-closed duplicate must get a fresh triage, not
    the old `duplicate` workflow (which would close it again)."""

    async def _resolve(github, payload):
        return _repo_and_issue(github, payload)

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    db.upsert_issue(key="octo/widget#1", repo="octo/widget", number=1, state="closed")
    db.set_issue_classification("octo/widget#1", "duplicate")
    removed: list[tuple[int, str]] = []

    async def _remove_label(_repo, number, label):
        removed.append((number, label))

    github = SimpleNamespace(remove_issue_label=_remove_label)
    sandbox = SimpleNamespace(
        artifact_cache=None,
        ensure_workspace=lambda **_k: SimpleNamespace(branch="farm/x/y", session_dir=str(tmp_path / "sess")),
        remove_workspace=lambda **_k: None,
    )

    async def _noop_run_task(**_kwargs):
        return None

    monkeypatch.setattr(tasks, "run_task", _noop_run_task)

    await tasks.triage_issue(
        settings=settings,
        db=db,
        github=github,
        sandbox=sandbox,
        git_transport=SimpleNamespace(),
        payload={},
        delivery_id="d1",
    )

    row = db.get_issue("octo/widget#1")
    assert row is not None
    assert row.classification is None
    assert removed == [(1, "duplicate")]


async def test_comment_on_closed_duplicate_gets_no_reopen_reply(db, settings, monkeypatch):
    """The close comment asks reporters to reply with what differs; the canned
    "reopen" answer would contradict it, since reporters cannot reopen."""

    async def _resolve(github, payload):
        return _repo_and_issue(github, payload)

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    db.upsert_issue(key="octo/widget#1", repo="octo/widget", number=1, state="closed")
    db.set_issue_classification("octo/widget#1", "duplicate")
    posted: list[str] = []

    async def _post(_repo, _number, body):
        posted.append(body)

    payload = {"comment": {"id": 5, "body": "not the same: mine happens on Windows", "user": {"login": "alice"}}}
    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=SimpleNamespace(post_comment=_post),
        sandbox=SimpleNamespace(),
        git_transport=SimpleNamespace(),
        payload=payload,
        delivery_id="d2",
    )

    assert posted == []
