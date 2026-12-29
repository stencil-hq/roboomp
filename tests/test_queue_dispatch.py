"""Dispatch action -> task mapping in WorkerPool._dispatch."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from robomp import tasks
from robomp.config import Settings, load_settings
from robomp.db import Database, EventRow
from robomp.github_client import GitHubClient, GitHubError
from robomp.queue import WorkerPool
from robomp.slot_pool import SlotPool
from robomp.worker import WorkSlotNeeded


class _StubGitHub:
    """Sentinel; dispatch tests stub out the task body."""


class _StubSandbox:
    artifact_cache = None

    def reclaim_workspace_caches(self, *, repo: str, number: int | str) -> bool:
        del repo, number
        return False

    def close_workspaces(self, slot_uid: int | None = None) -> None:
        del slot_uid

    def reclaim_all_caches(self) -> int:
        return 0


class _StubGitTransport:
    pass


def _make_pool(settings: Settings, db: Database) -> WorkerPool:
    return WorkerPool(
        settings=settings,
        db=db,
        github=_StubGitHub(),  # type: ignore[arg-type]
        sandbox=_StubSandbox(),  # type: ignore[arg-type]
        git_transport=_StubGitTransport(),  # type: ignore[arg-type]
        slot_pool=SlotPool(),
    )


def _make_default_pool(settings: Settings, db: Database) -> WorkerPool:
    return WorkerPool(
        settings=settings,
        db=db,
        github=_StubGitHub(),  # type: ignore[arg-type]
        sandbox=_StubSandbox(),  # type: ignore[arg-type]
        git_transport=_StubGitTransport(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("status", [201, 403])
async def test_acknowledge_reacts_eyes_without_failing_on_errors(settings: Settings, db: Database, status: int) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"message": "Resource not accessible by integration"})

    pool = WorkerPool(
        settings=settings,
        db=db,
        github=GitHubClient("tok", transport=httpx.MockTransport(handler)),
        sandbox=_StubSandbox(),  # type: ignore[arg-type]
        git_transport=_StubGitTransport(),  # type: ignore[arg-type]
        slot_pool=SlotPool(),
    )

    pool.acknowledge("octo/widget", "issue_comment", 801)
    await asyncio.gather(*pool._acks)

    assert [(r.method, r.url.path, json.loads(r.content)) for r in requests] == [
        ("POST", "/repos/octo/widget/issues/comments/801/reactions", {"content": "eyes"})
    ]


def test_disabled_slot_isolation_uses_semaphore_even_as_root(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.queue.os.geteuid", lambda: 0)
    settings.slot_isolation = "disabled"
    settings.max_concurrency = 3

    pool = _make_default_pool(settings, db)

    assert pool._slot_pool is None
    assert pool._semaphore is not None


def test_enabled_slot_isolation_builds_pool_from_uid_base(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.queue.os.geteuid", lambda: 501)
    settings.slot_isolation = "enabled"
    settings.slot_uid_base = 3100
    settings.max_concurrency = 2

    pool = _make_default_pool(settings, db)

    assert pool._semaphore is None
    assert pool._slot_pool is not None
    assert pool._slot_pool.slot_uids == (3100, 3101)


def _pr_row(action: str, *, delivery: str = "pr1") -> EventRow:
    return EventRow(
        delivery_id=delivery,
        event_type="pull_request",
        repo="octo/widget",
        issue_key="octo/widget#7",
        payload={"action": action, "pull_request": {"number": 7}},
        received_at="2026-01-01T00:00:00Z",
        state="running",
        attempts=1,
        last_error=None,
    )


def _issue_row(action: str, *, delivery: str = "is1") -> EventRow:
    return EventRow(
        delivery_id=delivery,
        event_type="issues",
        repo="octo/widget",
        issue_key="octo/widget#4",
        payload={"action": action, "issue": {"number": 4}},
        received_at="2026-01-01T00:00:00Z",
        state="running",
        attempts=1,
        last_error=None,
    )


@pytest.mark.parametrize("action", ["opened", "reopened"])
@pytest.mark.asyncio
async def test_dispatch_routes_issue_triage_actions_to_triage_issue(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Every issue action `route` can queue for triage MUST reach `tasks.triage_issue`."""
    seen: list[str] = []

    async def fake_triage_issue(*, payload, **_kwargs) -> None:
        seen.append(str(payload.get("action")))

    monkeypatch.setattr(tasks, "triage_issue", fake_triage_issue)

    await _make_pool(settings, db)._dispatch(_issue_row(action))  # noqa: SLF001

    assert seen == [action]


@pytest.mark.parametrize("action", ["opened", "reopened", "ready_for_review"])
@pytest.mark.asyncio
async def test_dispatch_routes_pr_review_actions_to_review_pr(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Every PR action `route` can queue for review MUST reach `tasks.review_pr`."""
    seen: list[str] = []

    async def fake_review_pr(*, payload, **_kwargs) -> None:
        seen.append(str(payload.get("action")))

    monkeypatch.setattr(tasks, "review_pr", fake_review_pr)

    await _make_pool(settings, db)._dispatch(_pr_row(action))  # noqa: SLF001

    assert seen == [action]


@pytest.mark.asyncio
async def test_dispatch_pr_synchronize_is_noop(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actions `route` never queues for review must NOT spawn a review task."""
    called = False

    async def fake_review_pr(**_kwargs) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(tasks, "review_pr", fake_review_pr)

    await _make_pool(settings, db)._dispatch(_pr_row("synchronize"))  # noqa: SLF001

    assert called is False


@pytest.mark.parametrize(
    ("event_type", "action", "file", "reject"),
    [
        ("pull_request", "opened", {"filename": ".omp/robo/build.toml", "status": "modified"}, True),
        (
            "pull_request",
            "synchronize",
            {"filename": "notes.md", "status": "renamed", "previous_filename": ".omp/robo/release_notes.md"},
            True,
        ),
        ("pull_request", "synchronize", {"filename": ".omp/robot.md", "status": "added"}, False),
        ("issue_comment", "created", {"filename": ".omp/robo/subdir/notes.md", "status": "added"}, True),
        ("pull_request_review_comment", "created", {"filename": ".omp/robo", "status": "removed"}, True),
        ("pull_request", "opened", None, False),
    ],
)
async def test_dispatch_refuses_repo_policy_changes_before_checkout(
    tmp_path: Path,
    env: dict[str, str],
    db: Database,
    event_type: str,
    action: str,
    file: dict[str, str] | None,
    reject: bool,
) -> None:
    manifest = tmp_path / "robomp.toml"
    manifest.write_text('[[repos."octo/widget".gates]]\nname = "test"\nrecipe = "test"\n', encoding="utf-8")
    settings = load_settings(manifest)
    reactions: list[str] = []

    def forge(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/repos/octo/widget/pulls/7/files"
            if file is None:
                return httpx.Response(403, json={"message": "Forbidden"})
            return httpx.Response(200, json=[file])
        assert request.method == "POST"
        assert request.url.path == "/repos/octo/widget/issues/7/reactions"
        reactions.append(json.loads(request.content)["content"])
        return httpx.Response(201, json={})

    pool = WorkerPool(
        settings=settings,
        db=db,
        github=GitHubClient("test-token", transport=httpx.MockTransport(forge)),
        sandbox=_StubSandbox(),  # type: ignore[arg-type]
        git_transport=_StubGitTransport(),  # type: ignore[arg-type]
        slot_pool=SlotPool(),
    )
    row = _pr_row(action)
    row = replace(
        row,
        event_type=event_type,
        payload={
            **row.payload,
            "repository": {"full_name": "octo/widget"},
            "issue": {"number": 7, "pull_request": {}},
        },
    )
    if file is None:
        with pytest.raises(GitHubError, match="Forbidden"):
            await pool._dispatch(row)  # noqa: SLF001
    else:
        await pool._dispatch(row)  # noqa: SLF001
    assert reactions == (["-1"] if reject else [])
    assert db.get_issue("octo/widget#7") is None


@pytest.mark.asyncio
async def test_dispatch_routes_completed_workflow_to_release_handler(
    settings: Settings,
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int]] = []

    async def fake_handle_release_ci(*, payload, attempts, **_kwargs) -> None:
        seen.append((str(payload.get("action")), attempts))

    monkeypatch.setattr(tasks, "handle_release_ci", fake_handle_release_ci, raising=False)
    row = EventRow(
        delivery_id="release-1",
        event_type="workflow_run",
        repo="octo/widget",
        issue_key="octo/widget#release",
        payload={"action": "completed", "workflow_run": {"id": 10}},
        received_at="2026-01-01T00:00:00Z",
        state="running",
        attempts=2,
        last_error=None,
    )

    await _make_pool(settings, db)._dispatch(row)  # noqa: SLF001

    assert seen == [("completed", 2)]


def _lanes_setup(settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch) -> WorkerPool:
    from robomp.repo_config import Lane

    tern = Lane(name="tern", capacity=1, repos=frozenset({"stencil-hq/tern"}))
    omp = Lane(name="omp", capacity=None, repos=frozenset({"can1357/oh-my-pi"}))
    by_repo = {r: lane for lane in (tern, omp) for r in lane.repos}
    monkeypatch.setattr(Settings, "lanes", lambda self: (tern, omp))
    monkeypatch.setattr(Settings, "lane_for_repo", lambda self, repo: by_repo.get((repo or "").lower()))
    for delivery, repo in (
        ("tern-1", "stencil-hq/tern"),
        ("tern-2", "Stencil-HQ/Tern"),
        ("omp-1", "can1357/oh-my-pi"),
        ("omp-2", "can1357/oh-my-pi"),
        ("free", "octo/widget"),
        ("ping", None),
    ):
        db.record_event(delivery_id=delivery, event_type="issues", repo=repo, issue_key=None, payload={})
    return _make_default_pool(settings, db)


async def _drain_claims(pool: WorkerPool) -> list[EventRow]:
    rows: list[EventRow] = []
    while (row := await pool._claim_next_unique()) is not None:
        rows.append(row)
    return rows


@pytest.mark.asyncio
async def test_full_lane_stays_queued_while_other_lanes_dispatch(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _lanes_setup(settings, db, monkeypatch)

    claimed = await _drain_claims(pool)

    assert {r.delivery_id for r in claimed} == {"tern-1", "omp-1", "omp-2", "free", "ping"}
    assert db.get_event("tern-2").state == "queued"

    await pool._release(next(r for r in claimed if r.delivery_id == "tern-1"))
    assert pool._wakeup.is_set()
    waiting = await pool._claim_next_unique()
    assert waiting is not None and waiting.delivery_id == "tern-2"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_failed_or_cancelled_event_frees_lane_capacity(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    pool = _lanes_setup(settings, db, monkeypatch)
    claimed = await _drain_claims(pool)
    tern_row = next(r for r in claimed if r.delivery_id == "tern-1")

    async def _boom(row: EventRow, *, slot_uid: int | None = None) -> None:
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(pool, "_dispatch_and_mark", _boom)
    if cancelled:
        pool._cancelled.add(tern_row.delivery_id)
    await pool._run_event(tern_row)

    nxt = await pool._claim_next_unique()
    assert nxt is not None and nxt.delivery_id == "tern-2"


@pytest.mark.asyncio
async def test_failed_slot_cleanup_frees_issue_and_lane(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _lanes_setup(settings, db, monkeypatch)
    pool._slot_pool = SlotPool([2001])
    tern = "stencil-hq/tern"
    for delivery in ("cleanup", "run"):
        db.record_event(delivery_id=delivery, event_type="pull_request", repo=tern, issue_key=f"{tern}#1", payload={})
        db.promote_queued_event(delivery, lane_repos=[tern], other_lane_repos=[])

    async def _done(row: EventRow, *, slot_uid: int | None = None) -> None:
        db.mark_event(row.delivery_id, "done")

    def _emfile(slot_uid: int | None) -> None:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(pool, "_dispatch_and_mark", _done)
    monkeypatch.setattr("robomp.queue._reap_slot", _emfile)
    monkeypatch.setattr("robomp.slot_pool._RECYCLE_RETRY_SECONDS", 0.01)
    first = await pool._claim_next_unique()
    assert first is not None and first.delivery_id == "run"
    await pool._run_event(first)

    follow_up = await pool._claim_next_unique()
    assert follow_up is not None and follow_up.delivery_id == "cleanup"
    # The slot itself is withheld until its cleanup works.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pool._slot_pool.acquire(), timeout=0.1)
    monkeypatch.setattr("robomp.queue._reap_slot", lambda _uid: None)
    assert await asyncio.wait_for(pool._slot_pool.acquire(), timeout=1) == 2001


@pytest.mark.asyncio
async def test_housekeeping_runs_while_every_slot_and_lane_is_full(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _lanes_setup(settings, db, monkeypatch)
    pool._slot_pool = SlotPool([2001])
    await pool._slot_pool.acquire()
    await _drain_claims(pool)  # the tern lane is now full
    db.record_event(
        delivery_id="push",
        event_type="pull_request",
        repo="stencil-hq/tern",
        issue_key="stencil-hq/tern#9",
        payload={"action": "synchronize"},
    )

    row = await pool._claim_next_unique()
    assert row is not None and row.delivery_id == "push"
    await asyncio.wait_for(pool._run_event(row), timeout=2)

    assert db.get_event("push").state == "done"
    assert pool._housekeeping == set()


def _open_issue(db: Database, number: int, *, repo: str = "stencil-hq/tern") -> str:
    delivery = f"open-{number}"
    db.record_event(
        delivery_id=delivery,
        event_type="issues",
        repo=repo,
        issue_key=f"{repo}#{number}",
        payload={"action": "opened"},
    )
    return delivery


@pytest.mark.asyncio
async def test_triage_runs_beside_a_full_lane_and_moves_to_it_for_a_pr(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.light_concurrency = 1
    pool = _lanes_setup(settings, db, monkeypatch)
    pool._slot_pool = SlotPool([2001])
    pool._light_slots = SlotPool([2002])
    monkeypatch.setattr("robomp.queue._reap_slot", lambda _uid: None)
    first, second = _open_issue(db, 1), _open_issue(db, 2)
    tern_1 = next(r for r in await _drain_claims(pool) if r.delivery_id == "tern-1")
    assert pool._light == {first}
    assert db.get_event(second).state == "queued"

    runs: list[tuple[int | None, bool]] = []

    async def _triage_issue(*, delivery_id: str, slot_uid: int | None, light: bool, **_kwargs: object) -> None:
        runs.append((slot_uid, light))
        if light:
            raise WorkSlotNeeded

    monkeypatch.setattr(tasks, "triage_issue", _triage_issue)
    await pool._run_event(
        replace(tern_1, delivery_id=first, issue_key="stencil-hq/tern#1", payload={"action": "opened"})
    )

    # The lane is still full, so only the next triage can start.
    assert [r.delivery_id for r in await _drain_claims(pool)] == [second]
    assert (db.get_event(first).state, db.get_event(first).attempts) == ("queued", 0)

    db.mark_event("tern-2", "done")
    await pool._release(tern_1)
    moved = await pool._claim_next_unique()
    assert moved is not None and moved.delivery_id == first
    await pool._run_event(moved)

    assert runs == [(2002, True), (2001, False)]
    assert db.get_event(first).state == "done"


@pytest.mark.asyncio
async def test_cancelled_triage_is_not_moved(settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _make_pool(settings, db)
    delivery = _open_issue(db, 1)
    row = await pool._claim_next_unique()
    assert row is not None

    async def _cancelled_at_verdict(**_kwargs: object) -> None:
        pool._cancelled.add(delivery)
        raise WorkSlotNeeded

    monkeypatch.setattr(tasks, "triage_issue", _cancelled_at_verdict)
    await pool._run_event(row)

    assert db.get_event(delivery).state == "failed"


@pytest.mark.asyncio
async def test_comment_waits_for_the_triage_it_follows(settings: Settings, db: Database) -> None:
    settings.light_concurrency = 1
    pool = _make_pool(settings, db)
    _open_issue(db, 1)
    waiting = _open_issue(db, 2)
    db.record_event(
        delivery_id="comment",
        event_type="issue_comment",
        repo="stencil-hq/tern",
        issue_key="stencil-hq/tern#2",
        payload={"action": "created"},
    )

    assert [r.delivery_id for r in await _drain_claims(pool)] == ["open-1"]
    assert {db.get_event(d).state for d in (waiting, "comment")} == {"queued"}


@pytest.mark.asyncio
async def test_uncapped_lane_claims_no_more_than_the_slots(settings: Settings, db: Database) -> None:
    settings.max_concurrency = 2
    pool = _make_pool(settings, db)
    for n in range(4):
        db.record_event(delivery_id=f"c{n}", event_type="issue_comment", repo="octo/widget", issue_key=None, payload={})

    claimed = await _drain_claims(pool)
    assert len(claimed) == 2
    await pool._release(claimed[0])

    assert len(await _drain_claims(pool)) == 1


@pytest.mark.asyncio
async def test_event_waiting_on_its_issue_does_not_stall_the_queue(settings: Settings, db: Database) -> None:
    pool = _make_pool(settings, db)
    for delivery, number in (("waiting", 1), ("behind", 2)):
        db.record_event(
            delivery_id=delivery,
            event_type="issues",
            repo="octo/widget",
            issue_key=f"octo/widget#{number}",
            payload={},
        )
    pool._inflight.add("octo/widget#1")

    claimed = await pool._claim_next_unique()

    assert claimed is not None and claimed.delivery_id == "behind"
    assert db.get_event("waiting").attempts == 0


def _queue_review(
    db: Database,
    delivery: str,
    *,
    pr_number: int = 12,
    key: str = "octo/widget#7",
    inline: bool = False,
    login: str = "Verifier[bot]",
    authorizes_impl: bool = False,
    repo: str = "octo/widget",
) -> None:
    pr = {"number": pr_number}
    subject = {"pull_request": pr} if inline else {"issue": {**pr, "pull_request": {}}}
    db.record_event(
        delivery_id=delivery,
        event_type="pull_request_review_comment" if inline else "issue_comment",
        repo=repo,
        issue_key=key,
        payload={
            "action": "created",
            **subject,
            "comment": {"user": {"login": login}, "body": delivery},
            "_robomp_directive": {"author": login, "body": delivery, "authorizes_impl": authorizes_impl},
        },
    )


async def test_review_claim_batches_equal_timestamps_without_absorbing_other_work(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.db._utcnow", lambda: "2026-01-01T00:00:00.000000Z")
    cfg = settings.model_copy(update={"reviewer_bots_raw": "@Verifier[bot]"})
    _queue_review(db, "z-old")
    _queue_review(db, "maintainer", login="owner", authorizes_impl=True)
    db.record_event(
        delivery_id="issue-event", event_type="issues", repo="octo/widget", issue_key="octo/widget#7", payload={}
    )
    db.record_event(
        delivery_id="native-verdict",
        event_type="pull_request_review",
        repo="octo/widget",
        issue_key="octo/widget#7",
        payload={"action": "submitted", "pull_request": {"number": 12}, "review": {"state": "CHANGES_REQUESTED"}},
    )
    _queue_review(db, "other-pr-same-origin", pr_number=91)
    _queue_review(db, "a-latest", inline=True, repo="OcTo/WiDgEt")
    _queue_review(db, "other-pr-other-origin", pr_number=13, key="octo/widget#13")

    second = Database(db.path)
    try:
        pool = _make_pool(cfg, db)
        competing = _make_pool(cfg, second)
        claims = await asyncio.gather(pool._claim_next_unique(), competing._claim_next_unique())
        assert {row.delivery_id for row in claims} == {"a-latest", "other-pr-other-origin"}
        assert db.get_event("z-old").state == "skipped"
        assert db.get_event("z-old").attempts == 0
        assert [finding.delivery_id for finding in second.list_coalesced_review_events("a-latest")] == ["z-old"]
        assert second.list_coalesced_review_events("other-pr-other-origin") == []
        for delivery in ("maintainer", "issue-event", "native-verdict", "other-pr-same-origin"):
            assert db.get_event(delivery).state == "queued"
        assert await pool._claim_next_unique() is None

        db.mark_event("a-latest", "done")
        for active_pool, row in zip((pool, competing), claims, strict=True):
            await active_pool._release(row)
        for delivery in ("maintainer", "issue-event", "native-verdict", "other-pr-same-origin"):
            row = await pool._claim_next_unique()
            assert row.delivery_id == delivery
            assert db.list_coalesced_review_events(delivery) == []
            db.mark_event(delivery, "done")
            await pool._release(row)
    finally:
        second.close()


async def test_review_batch_cannot_cross_a_housekeeping_event_on_the_same_pr(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.db._utcnow", lambda: "2026-01-01T00:00:00.000000Z")
    cfg = settings.model_copy(update={"reviewer_bots_raw": "verifier"})
    pool = _make_pool(cfg, db)
    _queue_review(db, "before-push")
    db.record_event(
        delivery_id="push",
        event_type="pull_request",
        repo="octo/widget",
        issue_key="octo/widget#7",
        payload={"action": "synchronize", "pull_request": {"number": 12}},
    )
    _queue_review(db, "after-push", inline=True)

    for delivery in ("before-push", "push", "after-push"):
        row = await pool._claim_next_unique()
        assert row is not None and row.delivery_id == delivery
        assert db.list_coalesced_review_events(delivery) == []
        db.mark_event(delivery, "done")
        await pool._release(row)


async def test_promoted_review_keeps_its_context_and_findings_on_retry(settings: Settings, db: Database) -> None:
    cfg = settings.model_copy(update={"reviewer_bots_raw": "verifier"})
    pool = _make_pool(cfg, db)
    _queue_review(db, "separate-retry")
    first_attempt = await pool._claim_next_unique()
    assert first_attempt.delivery_id == "separate-retry"
    assert db.schedule_retry("separate-retry", delay_seconds=0, error="temporary failure")
    await pool._release(first_attempt)

    _queue_review(db, "promoted")
    _queue_review(db, "later", inline=True)
    db.promote_queued_event("promoted", lane_repos=None, other_lane_repos=())
    promoted = await pool._claim_next_unique()
    assert (promoted.delivery_id, promoted.event_type) == ("promoted", "issue_comment")
    assert [row.delivery_id for row in db.list_coalesced_review_events("promoted")] == ["later"]
    assert db.get_event("separate-retry").last_error == "temporary failure"

    _queue_review(db, "arrived-during-run", inline=True)
    assert await pool._claim_next_unique() is None
    assert db.schedule_retry("promoted", delay_seconds=0, error="temporary failure")
    await pool._release(promoted)
    retried = await pool._claim_next_unique()
    assert (retried.delivery_id, retried.attempts) == ("promoted", 2)
    assert [row.delivery_id for row in db.list_coalesced_review_events("promoted")] == ["later"]
    assert db.get_event("arrived-during-run").state == "queued"
    db.mark_event("promoted", "done")
    await pool._release(retried)
    separately_retried = await pool._claim_next_unique()
    assert (separately_retried.delivery_id, separately_retried.attempts) == ("separate-retry", 2)
    db.mark_event("separate-retry", "done")
    await pool._release(separately_retried)
    late = await pool._claim_next_unique()
    assert (late.delivery_id, late.attempts) == ("arrived-during-run", 1)
    assert db.list_coalesced_review_events(late.delivery_id) == []


async def test_promoting_only_queued_review_keeps_it_when_sibling_arrives(settings: Settings, db: Database) -> None:
    cfg = settings.model_copy(update={"reviewer_bots_raw": "verifier"})
    pool = _make_pool(cfg, db)
    _queue_review(db, "operator-choice")
    db.promote_queued_event("operator-choice", lane_repos=None, other_lane_repos=())
    _queue_review(db, "arrived-after-promotion", inline=True)

    survivor = await pool._claim_next_unique()
    assert survivor.delivery_id == "operator-choice"
    assert [row.delivery_id for row in db.list_coalesced_review_events("operator-choice")] == [
        "arrived-after-promotion"
    ]


@pytest.mark.parametrize("inline_survivor", [False, True])
@pytest.mark.parametrize("has_live_trigger", [False, True])
async def test_coalesced_task_renders_stored_and_live_findings_once(
    inline_survivor: bool,
    has_live_trigger: bool,
    settings: Settings,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from robomp import worker
    from robomp.sandbox import LocalGitTransport, Workspace

    cfg = settings.model_copy(
        update={"reviewer_bots_raw": "verifier", "slot_isolation": "disabled", "reclaim_workspace_caches": False}
    )
    workspace = Workspace(tmp_path, tmp_path, tmp_path, tmp_path, tmp_path, "farm/synthetic", "octo/widget", 7)
    db.upsert_issue(
        key="octo/widget#7", repo="octo/widget", number=7, state="opened", branch=workspace.branch, pr_number=12
    )
    triggers: list[dict] = []
    for idx, inline, body in (
        (1, True, "Stale inline webhook text"),
        (1, False, "Conversation finding persisted during incomplete hydration"),
        (2, inline_survivor, "Duplicate trigger delivery"),
        (2, inline_survivor, "Surviving review request"),
    ):
        comment = {
            "id": idx,
            "user": {"login": "verifier[bot]"},
            "body": body,
            **({"path": "src/example.py", "start_line": 8, "line": 10} if inline else {}),
        }
        db.record_event(
            delivery_id=body,
            event_type="pull_request_review_comment" if inline else "issue_comment",
            repo="octo/widget",
            issue_key="octo/widget#7",
            payload={
                "action": "created",
                "repository": {"full_name": "octo/widget"},
                **({"pull_request": {"number": 12}} if inline else {"issue": {"number": 12, "pull_request": {}}}),
                "comment": comment,
                "_robomp_directive": {"body": body, "author": "verifier", "pragmas": [["thinking", "low"]]},
                "_robomp_speaker": {"role": "reviewer"},
            },
        )
        if body == "Surviving review request":
            if has_live_trigger:
                live_body = "Canonical trigger finding"
                if not inline_survivor:
                    live_body = "/thinking high\n" + live_body
                triggers.append({**comment, "body": live_body, "path": "src/current.py", "start_line": 27, "line": 31})
            else:
                triggers.append({**comment, "body": " "})

    def api(request: httpx.Request) -> httpx.Response:
        match request.url.path.removeprefix("/repos/octo/widget"):
            case "":
                return httpx.Response(
                    200,
                    json={
                        "full_name": "octo/widget",
                        "default_branch": "main",
                        "clone_url": "https://forge.example/octo/widget.git",
                    },
                )
            case "/issues/7" | "/issues/12":
                number = int(request.url.path.rsplit("/", 1)[1])
                return httpx.Response(200, json={"number": number, "title": "Synthetic issue", "body": "Prior context"})
            case "/issues/12/comments":
                if inline_survivor:
                    raise httpx.ReadError("Conversation temporarily unavailable", request=request)
                return httpx.Response(200, json=triggers)
            case "/pulls/12/comments":
                comments = [{"id": 1, "user": {"login": "verifier[bot]"}, "body": "Canonical inline finding"}]
                return httpx.Response(200, json=comments + (triggers if inline_survivor else []))
            case "/pulls/12/reviews":
                return httpx.Response(
                    200, json=[{"id": 2, "body": "Native review context", "state": "CHANGES_REQUESTED"}]
                )
        raise AssertionError(f"Unexpected local HTTP request: {request.url.path}")

    captured: list[tuple[str, str, worker.DirectiveInfo | None, bool]] = []

    def capture_rpc(_inputs, *, task_kind, prompt, directive, bindings, **_kwargs):
        captured.append((task_kind, prompt, directive, bindings.impl_authorized))

    monkeypatch.setattr(worker, "_run_rpc_blocking", capture_rpc)
    pool = WorkerPool(
        settings=cfg,
        db=db,
        github=GitHubClient("test", base_url="https://forge.example", transport=httpx.MockTransport(api)),
        sandbox=SimpleNamespace(artifact_cache=None, ensure_workspace=lambda **_: workspace),
        git_transport=LocalGitTransport(token=None),
    )
    row = await pool._claim_next_unique()
    assert row.delivery_id == "Surviving review request"
    await pool._run_event(row)
    assert db.get_event(row.delivery_id).state == "done"
    assert await pool._claim_next_unique() is None
    [(kind, prompt, directive, impl_authorized)] = captured
    assert kind == ("handle_review" if inline_survivor else "handle_comment")
    trigger, absent = "Canonical trigger finding", "Surviving review request"
    if not has_live_trigger:
        trigger, absent = absent, trigger
    assert prompt.count(trigger) == 1
    assert absent not in prompt
    assert "Duplicate trigger delivery" not in prompt
    assert not impl_authorized
    if inline_survivor:
        assert "@verifier[bot] (reviewer bot)" in prompt
        assert ("`src/current.py`:L27-L31" in prompt) == has_live_trigger
        assert ":L8-L31" not in prompt
    else:
        assert directive is not None and directive.author == "verifier"
        assert directive.pragmas == (("thinking", "high" if has_live_trigger else "low"),)
        assert "/thinking high" not in prompt
    assert prompt.count("Canonical inline finding") == 1
    assert prompt.count("Conversation finding persisted during incomplete hydration") == 1
    assert "`src/example.py`:L8-L10" in prompt
    assert "Prior context" in prompt
    assert "Native review context" in prompt and "review (CHANGES_REQUESTED)" in prompt
    assert "Stale inline webhook text" not in prompt
