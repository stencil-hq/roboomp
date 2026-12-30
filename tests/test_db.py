from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from robomp.config import Settings
from robomp.db import Database, EventState, iso_seconds_ago, issue_key
from robomp.redaction import Redactor


def test_record_event_dedupes_by_delivery(db: Database) -> None:
    payload = {"action": "opened", "issue": {"number": 1}}
    assert db.record_event(
        delivery_id="abc",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload=payload,
    )
    assert not db.record_event(
        delivery_id="abc",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload=payload,
    )


def test_claim_next_event_singleton_under_contention(db: Database) -> None:
    for i in range(5):
        db.record_event(
            delivery_id=f"d-{i}",
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", i),
            payload={"i": i},
        )

    winners: list[str] = []
    lock = threading.Lock()

    def claim() -> None:
        row = db.claim_next_event()
        if row is not None:
            with lock:
                winners.append(row.delivery_id)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for _ in range(5):
            futures = [pool.submit(claim) for _ in range(8)]
            for f in futures:
                f.result()

    # Each delivery id should appear exactly once.
    assert sorted(winners) == [f"d-{i}" for i in range(5)]
    assert all(db.get_event(f"d-{i}").state == "running" for i in range(5))


def test_claim_next_event_leaves_same_issue_queued_while_running(db: Database) -> None:
    key = issue_key("octo/widget", 4)
    db.record_event(
        delivery_id="running",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "created"},
        state="running",
    )
    db.record_event(
        delivery_id="queued",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "created"},
    )

    assert db.claim_next_event() is None
    assert db.get_event("queued").state == "queued"

    db.mark_event("running", "done")
    claimed = db.claim_next_event()
    assert claimed is not None
    assert claimed.delivery_id == "queued"
    assert db.get_event("queued").state == "running"


def test_claim_next_event_skips_blocked_issue_without_stalling_others(db: Database) -> None:
    blocked = issue_key("octo/widget", 4)
    ready = issue_key("octo/widget", 5)
    db.record_event(
        delivery_id="running",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=blocked,
        payload={"action": "created"},
        state="running",
    )
    db.record_event(
        delivery_id="blocked",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=blocked,
        payload={"action": "created"},
    )
    db.record_event(
        delivery_id="ready",
        event_type="issues",
        repo="octo/widget",
        issue_key=ready,
        payload={"action": "opened"},
    )

    claimed = db.claim_next_event()
    assert claimed is not None
    assert claimed.delivery_id == "ready"
    assert db.get_event("blocked").state == "queued"


@pytest.mark.parametrize(
    ("state", "requeued"), [("done", True), ("failed", True), ("running", False), ("queued", False), ("skipped", False)]
)
def test_requeue_event_takes_only_events_that_ran(db: Database, state: EventState, requeued: bool) -> None:
    db.record_event(delivery_id="d1", event_type="issues", repo=None, issue_key=None, payload={}, state=state)
    assert db.requeue_event("d1") is requeued
    assert db.get_event("d1").state == ("queued" if requeued else state)


def test_requeue_event_takes_an_event_dropped_from_the_queue(db: Database) -> None:
    db.record_event(delivery_id="d1", event_type="issues", repo=None, issue_key=None, payload={})
    assert db.cancel_queued_event("d1", reason="not now")
    assert db.get_event("d1").cancelled
    assert db.requeue_event("d1")
    requeued = db.get_event("d1")
    assert (requeued.state, requeued.cancelled) == ("queued", False)


def test_migration_tells_cancelled_events_from_refused_ones(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with closing(Database(path)) as db:
        for delivery, reason in (("cancelled", "cancelled by operator"), ("refused", "release sentinel disabled")):
            db.record_event(
                delivery_id=delivery,
                event_type="workflow_run",
                repo=None,
                issue_key=None,
                payload={},
                state="skipped",
                last_error=reason,
            )
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("ALTER TABLE events DROP COLUMN cancelled")
        raw.commit()

    with closing(Database(path)) as migrated:
        assert migrated.requeue_event("cancelled")
        assert not migrated.requeue_event("refused")


def test_latest_issue_events_ignore_skipped_noise(db: Database) -> None:
    fixed = issue_key("octo/widget", 1)
    still_failed = issue_key("octo/widget", 2)
    db.record_event(
        delivery_id="fixed-failed",
        event_type="issues",
        repo="octo/widget",
        issue_key=fixed,
        payload={"action": "opened"},
        state="failed",
    )
    db.record_event(
        delivery_id="fixed-done",
        event_type="issues",
        repo="octo/widget",
        issue_key=fixed,
        payload={"action": "opened"},
        state="done",
    )
    db.record_event(
        delivery_id="failed-run",
        event_type="issues",
        repo="octo/widget",
        issue_key=still_failed,
        payload={"action": "opened"},
        state="failed",
    )
    db.record_event(
        delivery_id="label-noise",
        event_type="issues",
        repo="octo/widget",
        issue_key=still_failed,
        payload={"action": "labeled"},
        state="skipped",
        last_error="issues.labeled ignored",
    )

    latest_failed = db.latest_event_for_issue(still_failed)
    latest_raw = db.latest_event_for_issue(still_failed, include_skipped=True)
    assert latest_failed is not None
    assert latest_raw is not None
    assert latest_failed.delivery_id == "failed-run"
    assert latest_raw.delivery_id == "label-noise"


def test_abrupt_recovery_backs_off_and_exhausts_only_the_crash_budget(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr("robomp.db.datetime", Clock)
    monkeypatch.setattr("robomp.config.random.random", lambda: 0.5)
    settings.event_max_retries = 2
    settings.event_retry_delays_raw = "30,60"

    def recover() -> int:
        with closing(Database(db.path)) as restarted:
            return restarted.reset_stuck_running(
                max_retries=settings.event_max_retries, retry_delay_seconds=settings.retry_delay_seconds
            )

    db.record_event(
        delivery_id="d1",
        event_type="issues",
        repo="octo/widget",
        issue_key="octo/widget#1",
        payload={},
    )
    # Collision claims also increment attempts without running a handler.
    for _ in range(3):
        assert db.claim_next_event() is not None
        assert db.schedule_retry("d1", delay_seconds=0)
    row = db.claim_next_event()
    assert row is not None and row.attempts == 4
    # Capture `started_at` set by the claim so we can prove the recovery flip preserves it.
    with db._lock:  # noqa: SLF001
        before = db._conn.execute(  # noqa: SLF001
            "SELECT started_at FROM events WHERE delivery_id=?", ("d1",)
        ).fetchone()
    assert before is not None
    assert before["started_at"] is not None
    assert recover() == 1
    stored = db.get_event("d1")
    assert stored is not None and stored.state == "queued"
    assert "Orchestrator exited" in (stored.last_error or "")
    assert "crash 1" in (stored.last_error or "")
    with db._lock:  # noqa: SLF001
        after = db._conn.execute(  # noqa: SLF001
            "SELECT started_at FROM events WHERE delivery_id=?", ("d1",)
        ).fetchone()
    assert after is not None
    assert after["started_at"] == before["started_at"]

    # Restarting while the delivery is queued neither clears nor extends its backoff.
    for delay in (30, 60):
        assert recover() == 0
        now += timedelta(seconds=delay - 1)
        assert db.claim_next_event() is None
        now += timedelta(seconds=1)
        assert db.claim_next_event() is not None
        assert recover() == 1

    stored = db.get_event("d1")
    assert stored is not None and stored.state == "failed"
    assert "crash 3" in (stored.last_error or "")
    assert "budget exhausted" in (stored.last_error or "")
    assert db.claim_next_event() is None


def test_migration_moves_the_queued_backlog_into_its_pools(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(
            """
            CREATE TABLE events (
              delivery_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, repo TEXT, issue_key TEXT,
              payload_json TEXT NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, started_at TEXT, finished_at TEXT
            );
            INSERT INTO events (delivery_id, event_type, payload_json, received_at, state)
            VALUES ('triage', 'issues', '{"action":"opened"}', '2026-01-01', 'queued'),
                   ('push', 'pull_request', '{"action":"synchronize"}', '2026-01-02', 'queued'),
                   ('review', 'pull_request', '{"action":"opened"}', '2026-01-03', 'queued');
            """
        )

    with closing(Database(path)) as migrated:
        push = migrated.claim_next_event(pool="housekeeping")
        assert push is not None and push.delivery_id == "push"
        assert migrated.claim_next_event(pool="housekeeping") is None
        opened = migrated.claim_next_event(pool="light")
        assert opened is not None and opened.delivery_id == "triage"
        migrated.move_to_work_pool("triage")
        review = migrated.claim_next_event(pool="light")
        assert review is not None and review.delivery_id == "review"

    with closing(Database(path)) as reopened:
        assert reopened.claim_next_event(pool="light") is None
        moved = reopened.claim_next_event(pool="work")
        assert moved is not None and moved.delivery_id == "triage"


def test_migration_renames_the_triage_pool_without_recalling_moved_runs(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    with closing(Database(path)) as db:
        for delivery in ("waiting", "moved", "failed"):
            db.record_event(
                delivery_id=delivery, event_type="issues", repo=None, issue_key=None, payload={"action": "opened"}
            )
        db.mark_event("failed", "failed")
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("UPDATE events SET pool = CASE delivery_id WHEN 'moved' THEN 'work' ELSE 'triage' END")
        raw.execute("PRAGMA user_version = 1")
        raw.commit()

    with closing(Database(path)) as db:
        db.schedule_retry("failed", delay_seconds=0)
        light = [db.claim_next_event(pool="light") for _ in range(3)]
        assert {row.delivery_id for row in light if row is not None} == {"waiting", "failed"}
        moved = db.claim_next_event(pool="work")
        assert moved is not None and moved.delivery_id == "moved"


def test_migration_resumes_legacy_running_delivery_once_and_preserves_other_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(
            """
            CREATE TABLE events (
              delivery_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, repo TEXT, issue_key TEXT,
              payload_json TEXT NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, started_at TEXT,
              finished_at TEXT, model TEXT, available_at TEXT
            );
            INSERT INTO events (delivery_id, event_type, payload_json, received_at, state, attempts, last_error)
            VALUES ('queued', 'issues', '{}', '2026-01-01', 'queued', 4, 'earlier failure'),
                   ('done', 'issues', '{}', '2026-01-02', 'done', 2, NULL),
                   ('interrupted', 'issues', '{}', '2026-01-03', 'running', 7, NULL);
            """
        )

    with closing(Database(path)) as migrated:
        assert migrated.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 30) == 1
        queued = migrated.claim_next_event()
        assert queued is not None and queued.delivery_id == "queued" and queued.attempts == 5
        assert queued.last_error == "earlier failure"
        migrated.mark_event(queued.delivery_id, "done")
        done = migrated.get_event("done")
        assert done is not None and done.state == "done" and done.attempts == 2
        resumed = migrated.claim_next_event()
        assert resumed is not None and resumed.delivery_id == "interrupted" and resumed.attempts == 8
        assert resumed.last_error is None

    # After the resumed claim, another abrupt exit is subject to the new budget.
    with closing(Database(path)) as restarted:
        assert restarted.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 30) == 1
        interrupted = restarted.get_event("interrupted")
        assert interrupted is not None and interrupted.state == "failed" and interrupted.attempts == 8
        assert "crash 1" in (interrupted.last_error or "")
        assert "budget exhausted" in (interrupted.last_error or "")


def test_upsert_issue_round_trip(db: Database) -> None:
    key = issue_key("octo/widget", 7)
    row = db.upsert_issue(
        key=key,
        repo="octo/widget",
        number=7,
        state="new",
    )
    assert row.state == "new"
    row = db.upsert_issue(
        key=key,
        repo="octo/widget",
        number=7,
        state="opened",
        branch="farm/abcd1234/some-issue",
        session_dir="/tmp/s",
        pr_number=42,
    )
    assert row.state == "opened"
    assert row.branch == "farm/abcd1234/some-issue"
    assert row.pr_number == 42
    fetched = db.get_issue(key)
    assert fetched and fetched.pr_number == 42

    found = db.find_issue_by_pr("octo/widget", 42)
    assert found and found.key == key
    by_branch = db.find_issue_by_branch("octo/widget", "farm/abcd1234/some-issue")
    assert by_branch and by_branch.key == key


def test_log_tool_call(db: Database) -> None:
    db.upsert_issue(key="octo/widget#1", repo="octo/widget", number=1, state="new")
    row_id = db.log_tool_call(
        issue_key="octo/widget#1",
        tool="gh_post_comment",
        args={"body": "hi"},
        result={"comment_id": 9},
    )
    assert row_id > 0


def test_stored_errors_and_tool_calls_hold_no_secrets(db: Database) -> None:
    secret = "hook-secret-0123"
    db.use_redactor(Redactor({"GITHUB_WEBHOOK_SECRET": secret}))
    marker = "<redacted:GITHUB_WEBHOOK_SECRET>"

    db.record_event(
        delivery_id="skipped",
        event_type="issues",
        repo=None,
        issue_key=None,
        payload={},
        state="skipped",
        last_error=f"skip {secret}",
    )
    for delivery in ("failed", "retried"):
        db.record_event(delivery_id=delivery, event_type="issues", repo=None, issue_key=None, payload={})
        assert db.claim_next_event() is not None
    db.mark_event("failed", "failed", error=f"boom {secret}")
    db.schedule_retry("retried", delay_seconds=0, error=f"again {secret}")
    release = db.track_release(repo="o/r", tag="v1", version="1", sha="a")
    db.set_release_state(release.key, "failed", sha="a", error=f"CI said {secret}")
    db.log_tool_call(
        issue_key="o/r#1",
        tool="gh_post_comment",
        args={"body": [secret, 5], secret: None, "path": Path(f"/tmp/{secret}")},
        result={"nested": {"output": f"x{secret}y", "ok": True}},
        error=f"failed: {secret}",
    )

    assert db.get_event("skipped").last_error == f"skip {marker}"
    assert db.get_event("failed").last_error == f"boom {marker}"
    assert db.get_event("retried").last_error == f"again {marker}"
    assert db.list_releases()[0].last_error == f"CI said {marker}"
    [call] = db.tool_calls_between("o/r#1", "0", "9")
    assert call.args == {"body": [marker, 5], marker: None, "path": f"/tmp/{marker}"}
    assert call.result == {"nested": {"output": f"x{marker}y", "ok": True}}
    assert call.error == f"failed: {marker}"


def test_intake_secrets_entered_in_the_console_are_redacted_at_once_and_after_a_restart(db: Database) -> None:
    def save(token: str) -> None:
        db.upsert_intake_config(
            repo="octo/widget",
            enabled=True,
            base_url="https://intake.example.test/v1/widget",
            token=token,
            kinds=("crash",),
            poll_interval_seconds=60,
            heartbeat_interval_seconds=60,
            lease_seconds=600,
            max_inflight=1,
            draft_pr=False,
        )

    redactor = Redactor()
    db.use_redactor(redactor)
    save("first-intake-token")
    save("second-intake-token")
    text = "POST https://intake.example.test/v1/widget/claim first-intake-token second-intake-token"
    # What a replaced token was shown in is still there, so it stays secret.
    assert redactor.text(text) == "POST <redacted:intake URL>/claim <redacted:intake token> <redacted:intake token>"

    with closing(Database(db.path)) as restarted:
        fresh = Redactor()
        restarted.use_redactor(fresh)
        assert fresh.text("second-intake-token") == "<redacted:intake token>"


def test_pr_review_comment_staging_round_trip(db: Database) -> None:
    first = db.stage_review_comment(
        issue_key="octo/widget#9",
        path="src/app.py",
        line=12,
        side="RIGHT",
        start_line=10,
        start_side="RIGHT",
        body="blocking finding",
    )
    db.stage_review_comment(
        issue_key="octo/widget#9",
        path="src/other.py",
        line=3,
        body="nit",
    )
    db.stage_review_comment(issue_key="octo/widget#10", path="x.py", line=1, body="other")

    rows = db.list_staged_review_comments("octo/widget#9")
    assert [row.id for row in rows] == [first.id, first.id + 1]
    assert rows[0].path == "src/app.py"
    assert rows[0].start_line == 10
    assert rows[0].start_side == "RIGHT"
    assert rows[1].side == "RIGHT"

    assert db.clear_staged_review_comments("octo/widget#9") == 2
    assert db.list_staged_review_comments("octo/widget#9") == []
    assert len(db.list_staged_review_comments("octo/widget#10")) == 1


def test_classification_roundtrip(db: Database) -> None:
    key = issue_key("octo/widget", 7)
    db.upsert_issue(key=key, repo="octo/widget", number=7, state="new")
    row = db.get_issue(key)
    assert row is not None and row.classification is None
    db.set_issue_classification(key, "question")
    row = db.get_issue(key)
    assert row is not None and row.classification == "question"
    # Round-trip via list_issues too.
    items = db.list_issues()
    assert any(r.key == key and r.classification == "question" for r in items)


def test_migration_adds_classification_to_existing_db(tmp_path: Path) -> None:
    """Open a DB without the classification column and verify the migration."""
    import sqlite3

    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE events (delivery_id TEXT PRIMARY KEY, event_type TEXT, payload_json TEXT,
          received_at TEXT, state TEXT CHECK(state IN ('queued','running','done','failed','skipped')),
          attempts INTEGER DEFAULT 0, last_error TEXT, repo TEXT, issue_key TEXT,
          started_at TEXT, finished_at TEXT);
        CREATE TABLE issues (key TEXT PRIMARY KEY, repo TEXT, number INTEGER, branch TEXT,
          session_dir TEXT, pr_number INTEGER, state TEXT, updated_at TEXT);
        CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, issue_key TEXT,
          tool TEXT, args_json TEXT, result_json TEXT, error TEXT, ts TEXT);
        INSERT INTO issues VALUES ('octo/widget#1', 'octo/widget', 1, 'farm/x', '/tmp/s', NULL,
          'reproducing', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()
    # Opening through our Database class should auto-migrate.
    database = Database(path)
    row = database.get_issue("octo/widget#1")
    assert row is not None
    assert row.classification is None  # column exists, default NULL
    database.set_issue_classification("octo/widget#1", "bug")
    assert database.get_issue("octo/widget#1").classification == "bug"
    database.close()


def test_set_event_model_persists_on_running_event(db: Database) -> None:
    """`set_event_model` writes the picked model so the dashboard can attribute behavior."""
    db.record_event(
        delivery_id="d-model",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 42),
        payload={"action": "opened"},
    )
    row = db.claim_next_event()
    assert row is not None and row.delivery_id == "d-model"
    db.set_event_model("d-model", "claude-sonnet-4-5")
    assert db.run_record("d-model").model == "claude-sonnet-4-5"
    # Setting a different model later (e.g. retry) overwrites in place.
    db.set_event_model("d-model", "claude-opus-4-5")
    assert db.run_record("d-model").model == "claude-opus-4-5"


def test_record_submission_dedupes_by_delivery(db: Database) -> None:
    assert db.record_submission(delivery_id="d-1", login="Alice", repo="octo/widget")
    # Retry of the same delivery id is a no-op (idempotent webhook delivery).
    assert not db.record_submission(delivery_id="d-1", login="alice", repo="octo/widget")


def test_admit_submission_dedupes_by_delivery_before_rate_limit(db: Database) -> None:
    since = iso_seconds_ago(60)
    first = db.admit_submission(
        delivery_id="d-1",
        login="Alice",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert first.accepted
    assert not first.duplicate
    assert first.used == 1

    duplicate = db.admit_submission(
        delivery_id="d-1",
        login="alice",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert duplicate.accepted
    assert duplicate.duplicate
    assert duplicate.used == 1

    rejected = db.admit_submission(
        delivery_id="d-2",
        login="ALICE",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert not rejected.accepted
    assert not rejected.duplicate
    assert rejected.used == 1
    assert db.count_submissions_since("alice", since) == 1


def test_admit_submission_enforces_cap_atomically_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "admission.sqlite"
    # Pre-warm: open + migrate the schema once so the two racing threads below
    # collide only on `admit_submission` (which is what the test is exercising),
    # not on `Database.__init__`. `executescript(SCHEMA)` flips journal_mode to
    # WAL, which needs a brief exclusive lock — without pre-warming, one
    # thread can lose that race and never reach `barrier.wait()`, deadlocking
    # its peer at the barrier (no timeout) and hanging `future.result()`.
    Database(path).close()
    barrier = threading.Barrier(2, timeout=10)

    def admit(delivery_id: str) -> bool:
        database = Database(path)
        try:
            barrier.wait()
            return database.admit_submission(
                delivery_id=delivery_id,
                login="alice",
                repo="octo/widget",
                since=iso_seconds_ago(60),
                cap=1,
            ).accepted
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(admit, f"d-{i}") for i in range(2)]
        accepted = [future.result(timeout=15) for future in futures]

    verifier = Database(path)
    try:
        assert sorted(accepted) == [False, True]
        assert verifier.count_submissions_since("alice", iso_seconds_ago(60)) == 1
    finally:
        verifier.close()


def test_count_submissions_since_is_case_insensitive(db: Database) -> None:
    db.record_submission(delivery_id="d-1", login="Alice", repo="octo/widget")
    db.record_submission(delivery_id="d-2", login="ALICE", repo="octo/widget")
    db.record_submission(delivery_id="d-3", login="bob", repo="octo/widget")
    # Window covering the whole test run.
    since = iso_seconds_ago(60)
    assert db.count_submissions_since("alice", since) == 2
    assert db.count_submissions_since("ALICE", since) == 2
    assert db.count_submissions_since("bob", since) == 1
    assert db.count_submissions_since("nobody", since) == 0


def test_count_submissions_since_respects_window(db: Database) -> None:
    db.record_submission(delivery_id="d-1", login="alice", repo="octo/widget")
    # Future cutoff means the just-inserted row is *before* the window.
    future = iso_seconds_ago(-60)
    assert db.count_submissions_since("alice", future) == 0


# -------- pending_closures ---------------------------------------------


_KEY = issue_key("octo/widget", 42)


def _seed_pending(db: Database, *, close_at: str = "2026-05-15T00:00:00.000000Z") -> None:
    db.upsert_pending_closure(
        issue_key=_KEY,
        repo="octo/widget",
        number=42,
        comment_id=999,
        issue_author="Alice",
        close_at=close_at,
    )


def test_upsert_pending_closure_lowercases_author_and_starts_pending(db: Database) -> None:
    _seed_pending(db)
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "pending"
    assert row.cancel_reason is None
    assert row.issue_author == "alice"  # author stored lower-cased for cheap eq
    assert row.comment_id == 999


def test_upsert_pending_closure_overwrites_prior_schedule(db: Database) -> None:
    _seed_pending(db)
    db.finalize_closure(_KEY, state="cancelled", reason="user_replied")
    # A follow-up bot answer should reset the row to pending and update fields.
    db.upsert_pending_closure(
        issue_key=_KEY,
        repo="octo/widget",
        number=42,
        comment_id=1234,
        issue_author="alice",
        close_at="2030-01-01T00:00:00.000000Z",
    )
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "pending"
    assert row.cancel_reason is None
    assert row.comment_id == 1234
    assert row.close_at == "2030-01-01T00:00:00.000000Z"


def test_claim_due_closures_only_returns_due_pending(db: Database) -> None:
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")  # past
    db.upsert_pending_closure(
        issue_key=issue_key("octo/widget", 7),
        repo="octo/widget",
        number=7,
        comment_id=10,
        issue_author="bob",
        close_at="2999-01-01T00:00:00.000000Z",  # future
    )
    claimed = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert [r.issue_key for r in claimed] == [_KEY]
    assert all(r.state == "claimed" for r in claimed)
    # And re-claiming returns nothing because the first one is no longer pending.
    again = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert again == []


def test_claim_due_closures_atomic_under_contention(db: Database) -> None:
    """Two concurrent claims see disjoint rows."""
    for n in range(5):
        db.upsert_pending_closure(
            issue_key=issue_key("octo/widget", n),
            repo="octo/widget",
            number=n,
            comment_id=100 + n,
            issue_author="alice",
            close_at="2000-01-01T00:00:00.000000Z",
        )
    seen: list[str] = []
    lock = threading.Lock()

    def claim_some() -> None:
        rows = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z", limit=2)
        with lock:
            seen.extend(r.issue_key for r in rows)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(4):
            list(pool.map(lambda _: claim_some(), range(4)))
    # Each row must appear at most once across all claims.
    assert sorted(seen) == sorted({issue_key("octo/widget", n) for n in range(5)})


def test_cancel_pending_closure_only_fires_when_pending(db: Database) -> None:
    _seed_pending(db)
    assert db.cancel_pending_closure(_KEY, reason="user_replied")
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "cancelled"
    assert row.cancel_reason == "user_replied"
    # A second cancel against an already-cancelled row is a no-op.
    assert not db.cancel_pending_closure(_KEY, reason="user_replied")


def test_cancel_pending_closure_skips_claimed_rows(db: Database) -> None:
    """A `claimed` row must be left for the scheduler tick that owns it."""
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")
    claimed = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert claimed and claimed[0].state == "claimed"
    assert not db.cancel_pending_closure(_KEY, reason="user_replied")
    row = db.get_pending_closure(_KEY)
    assert row is not None and row.state == "claimed"


def test_finalize_closure_rejects_non_terminal_state(db: Database) -> None:
    _seed_pending(db)
    import pytest

    with pytest.raises(ValueError):
        db.finalize_closure(_KEY, state="pending", reason=None)  # type: ignore[arg-type]


def test_requeue_claimed_closure_only_flips_claimed(db: Database) -> None:
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")
    db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert db.requeue_claimed_closure(_KEY)
    row = db.get_pending_closure(_KEY)
    assert row is not None and row.state == "pending"
    # Now in pending state, requeue is a no-op.
    assert not db.requeue_claimed_closure(_KEY)


def _release_states(db: Database) -> dict[str, str]:
    return {row.tag: row.state for row in db.list_releases()}


def test_newer_release_supersedes_unfinished_older_ones(db: Database) -> None:
    for day, tag, state in ((1, "v1", "green"), (2, "v2", "failed"), (3, "v3", "awaiting_ci")):
        row = db.track_release(
            repo="octo/widget", tag=tag, version=tag, sha=tag, started_at=f"2026-01-0{day}T00:00:00Z"
        )
        db.set_release_state(row.key, state, sha=tag)
    other = db.track_release(repo="octo/other", tag="v1", version="1", sha="x", started_at="2026-01-01T00:00:00Z")

    current = db.track_release(repo="octo/widget", tag="v4", version="4", sha="v4", started_at="2026-01-04T00:00:00Z")
    assert current.state == "awaiting_ci"
    states = {row.key: row.state for row in db.list_releases()}
    assert states == {
        "octo/widget#v1": "green",
        "octo/widget#v2": "superseded",
        "octo/widget#v3": "superseded",
        "octo/widget#v4": "awaiting_ci",
        other.key: "awaiting_ci",
    }

    # A release robomp has not seen yet can still be the older one.
    late = db.track_release(repo="octo/widget", tag="v0", version="0", sha="v0", started_at="2025-01-01T00:00:00Z")
    assert late.state == "superseded"
    assert {row.key: row.state for row in db.list_releases()} == states | {late.key: "superseded"}


_OLD_RELEASES = """
CREATE TABLE releases (
  key TEXT PRIMARY KEY, repo TEXT NOT NULL, tag TEXT NOT NULL, version TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('awaiting_ci','fixing',{states}'green','failed','superseded')),
  current_sha TEXT NOT NULL, last_failed_sha TEXT, rounds INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, session_dir TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL{columns}
);
CREATE INDEX releases_repo ON releases(repo, updated_at);
"""


@pytest.mark.parametrize("approval", [False, True])
def test_migration_keeps_releases_an_agent_used_to_repair(tmp_path: Path, approval: bool) -> None:
    path = tmp_path / "old.db"
    columns = (
        ", proposed_sha TEXT, approval_delivery_id TEXT, proposal_summary TEXT, proposal_commits TEXT, "
        "proposal_diff_cut INTEGER NOT NULL DEFAULT 0, proposal_diff TEXT"
    )
    rows = [("v1", "green", None), ("v2", "failed", "boom"), ("v3", "superseded", None), ("v4", "fixing", None)]
    if approval:
        rows.append(("v5", "awaiting_approval", None))
    with closing(sqlite3.connect(path)) as old:
        old.executescript(
            _OLD_RELEASES.format(states="'awaiting_approval'," if approval else "", columns=columns if approval else "")
        )
        old.executemany(
            "INSERT INTO releases (key, repo, tag, version, state, current_sha, last_failed_sha, rounds, last_error, "
            "session_dir, created_at, updated_at) VALUES (?, 'octo/widget', ?, ?, ?, ?, 'x', 2, ?, '/s', ?, ?)",
            [
                (f"octo/widget#{tag}", tag, tag[1:], state, f"sha-{tag}", error, f"2026-01-0{tag[1:]}", "2026-02-01")
                for tag, state, error in rows
            ],
        )
        old.commit()

    # Twice: a migrated database must open unchanged.
    for _ in range(2):
        with closing(Database(path)) as db:
            expected = {"v1": "green", "v2": "failed", "v3": "superseded", "v4": "awaiting_ci"}
            assert _release_states(db) == expected | ({"v5": "awaiting_ci"} if approval else {})
            failed = next(row for row in db.list_releases() if row.tag == "v2")
            assert (failed.current_sha, failed.last_error, failed.created_at) == ("sha-v2", "boom", "2026-01-02")


def test_claim_next_event_excludes_repos_case_insensitively(db: Database) -> None:
    for delivery, repo in (("full-1", "Tern/App"), ("open-1", "octo/widget"), ("full-2", "tern/app")):
        db.record_event(delivery_id=delivery, event_type="issues", repo=repo, issue_key=None, payload={})
    db.record_event(delivery_id="no-repo", event_type="ping", repo=None, issue_key=None, payload={})

    first = db.claim_next_event(exclude_repos=["TERN/app"])
    second = db.claim_next_event(exclude_repos=["TERN/app"])
    assert first is not None and first.delivery_id == "open-1"
    assert second is not None and second.delivery_id == "no-repo"
    assert db.claim_next_event(exclude_repos=["TERN/app"]) is None
    assert db.get_event("full-1").state == "queued"

    oldest = db.claim_next_event()
    assert oldest is not None and oldest.delivery_id == "full-1"


def test_housekeeping_overtakes_other_issues_but_not_its_own(db: Database) -> None:
    for delivery, event_type, action, number in (
        ("triage-1", "issues", "opened", 1),
        ("close-1", "issues", "closed", 1),
        ("triage-2", "issues", "opened", 2),
        ("push-3", "pull_request", "synchronize", 3),
    ):
        db.record_event(
            delivery_id=delivery,
            event_type=event_type,
            repo="octo/widget",
            issue_key=issue_key("octo/widget", number),
            payload={"action": action},
        )

    first = db.claim_next_event(pool="housekeeping")
    assert first is not None and first.delivery_id == "push-3"
    assert db.claim_next_event(pool="housekeeping") is None  # close-1 waits for triage-1

    triage = db.claim_next_event(pool="light")
    assert triage is not None and triage.delivery_id == "triage-1"
    db.mark_event("triage-1", "done")
    close = db.claim_next_event(pool="housekeeping")
    assert close is not None and close.delivery_id == "close-1"


def test_release_verdicts_need_no_slot(db: Database) -> None:
    db.record_event(
        delivery_id="verdict",
        event_type="workflow_run",
        repo="octo/widget",
        issue_key="octo/widget#release",
        payload={"action": "completed"},
    )
    assert db.claim_next_event(pool="work") is None
    verdict = db.claim_next_event(pool="housekeeping")
    assert verdict is not None and verdict.delivery_id == "verdict"


def test_claim_next_event_excludes_keys_without_touching_them(db: Database) -> None:
    for delivery, key in (("busy", "Octo/Widget#1"), ("keyless", None), ("ready", "octo/widget#2")):
        db.record_event(delivery_id=delivery, event_type="issues", repo="octo/widget", issue_key=key, payload={})

    busy_keys = ["octo/widget#1", "keyless"]
    claimed = db.claim_next_event(exclude_keys=busy_keys, exclude_repos=["octo/other"])
    assert claimed is not None and claimed.delivery_id == "ready"
    assert db.claim_next_event(exclude_keys=busy_keys) is None

    unblocked = db.claim_next_event()
    assert unblocked is not None and (unblocked.delivery_id, unblocked.attempts) == ("busy", 1)
