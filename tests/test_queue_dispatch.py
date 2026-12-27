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


@pytest.mark.parametrize(
    ("platform", "reviewer"), [(None, True), ("forgejo", True), ("forgejo", False), ("github", True)]
)
async def test_recovered_native_review_respects_repository_forge(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch, platform: str | None, reviewer: bool
) -> None:
    settings.forge_platform = "forgejo"
    settings.reviewer_bots_raw = "reviewer" if reviewer else ""
    seen = []

    async def handle_review(**kwargs):
        payload = kwargs["payload"]
        seen.append((payload["comment"]["body"], payload["_robomp_speaker"]["role"]))

    monkeypatch.setattr(tasks, "handle_review", handle_review)
    assert db.record_event(
        delivery_id="review-before-upgrade",
        event_type="pull_request_approved",
        repo="octo/widget",
        issue_key="octo/widget#7",
        payload={
            "action": "reviewed",
            "repository": {"full_name": "octo/widget"},
            "pull_request": {"number": 7, "user": {"login": settings.bot_login}},
            "sender": {"login": "reviewer"},
            "review": {"content": "Please use the checked interface"},
        },
        platform=platform,
    )
    row = db.claim_next_event()
    assert row is not None
    db.mark_event_for_resume(row.delivery_id)
    assert db.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 0) == 1
    recovered = db.claim_next_event()
    assert recovered is not None
    if platform == "github":
        with pytest.raises(ValueError, match="does not match the configured repository forge"):
            await _make_pool(settings, db)._dispatch(recovered)
        assert seen == []
    else:
        await _make_pool(settings, db)._dispatch(recovered)
        assert seen == ([("Please use the checked interface", "reviewer")] if reviewer else [])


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
