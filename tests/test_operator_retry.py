"""Operator retries (console, `/replay`, `robomp replay`): they pass the rules a new delivery would."""

from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from robomp import cli
from robomp.config import Settings
from robomp.db import EventState, close_database
from tests.console_support import REPO, add_event, database, db_of, finish, open_or_locked

ENDPOINTS = ["/api/runs/{}/retry", "/replay?delivery_id={}"]
RELEASE_CI = {
    "action": "completed",
    "workflow_run": {
        "name": "CI",
        "conclusion": "failure",
        "head_branch": "main",
        "head_commit": {"message": "chore: bump version to 1.2.3"},
    },
    "repository": {"full_name": REPO, "default_branch": "main"},
}


def _comment(login: str, association: str = "NONE") -> dict[str, Any]:
    return {
        "action": "created",
        "issue": {"number": 7, "user": {"login": "alice"}},
        "comment": {"id": 1, "body": "do it", "user": {"login": login}, "author_association": association},
        "repository": {"full_name": REPO},
    }


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_skipped_event_stays_skipped_and_a_cancelled_one_can_return(
    settings: Settings, endpoint: str, is_open: bool
) -> None:
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        add_event(
            db,
            "refused",
            event_type="workflow_run",
            payload=RELEASE_CI,
            state="skipped",
            last_error="release sentinel disabled",
        )
        # Even though the rule that skipped it is gone.
        settings.release_sentinel_enabled = True
        refused = client.post(endpoint.format("refused"))
        add_event(db, "cancelled", number=2)
        assert client.post("/api/runs/cancelled/cancel").json()["state"] == "skipped"
        offered = {
            run["delivery_id"]: run["retryable"] for run in client.get("/api/runs?include_skipped=true").json()["runs"]
        }
        returned = client.post(endpoint.format("cancelled"))
        states = [db.get_event(delivery).state for delivery in ("refused", "cancelled")]
        unknown = client.post(endpoint.format("nope"))
    close_database()

    assert refused.status_code == 409
    assert "release sentinel disabled" in refused.json()["detail"]
    assert offered == {"refused": False, "cancelled": True}
    assert returned.status_code == 200
    assert states == ["skipped", "queued"]
    assert unknown.status_code == 404


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_run_whose_feature_was_switched_off_cannot_be_retried(
    settings: Settings, endpoint: str, is_open: bool
) -> None:
    settings.release_sentinel_enabled = True
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        for delivery in ("before", "after"):
            add_event(db, delivery, event_type="workflow_run", payload=RELEASE_CI)
            finish(db, delivery, "failed", error="boom")
        allowed = client.post(endpoint.format("before"))
        settings.release_sentinel_enabled = False
        refused = client.post(endpoint.format("after"))
        state = db.get_event("after").state
    close_database()
    assert allowed.status_code == 200
    assert refused.status_code == 409
    assert "release sentinel disabled" in refused.json()["detail"]
    assert state == "failed"


@pytest.mark.parametrize("is_open", [False, True], ids=["token", "open"])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("ended", ["done", "failed"])
def test_a_finished_issue_run_can_be_retried(
    settings: Settings, endpoint: str, is_open: bool, ended: EventState
) -> None:
    app, headers = open_or_locked(settings, is_open=is_open)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        add_event(db, "d1")
        finish(db, "d1", ended)
        retried = client.post(endpoint.format("d1"))
        state = db.get_event("d1").state
    close_database()
    assert retried.status_code == 200
    assert state == "queued"


def test_a_strangers_comment_cannot_be_retried_once_the_pull_request_is_open(settings: Settings) -> None:
    app, headers = open_or_locked(settings, is_open=False)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        for delivery, login, association in (("stranger", "mallory", "NONE"), ("maintainer", "carol", "MEMBER")):
            add_event(db, delivery, number=7, event_type="issue_comment", payload=_comment(login, association))
            finish(db, delivery, "failed", error="boom")
        db.upsert_issue(key=f"{REPO}#7", repo=REPO, number=7, state="opened", pr_number=12)
        stranger = client.post("/api/runs/stranger/retry")
        maintainer = client.post("/api/runs/maintainer/retry")
    close_database()
    assert stranger.status_code == 409
    assert "@mallory is neither a maintainer" in stranger.json()["detail"]
    assert maintainer.status_code == 200


def test_the_submitters_rate_limit_does_not_bind_the_operator(settings: Settings) -> None:
    settings.rate_limit_default = 0
    app, headers = open_or_locked(settings, is_open=False)
    with TestClient(app, headers=headers) as client:
        add_event(db_of(app), "d1")
        finish(db_of(app), "d1", "failed", error="boom")
        assert client.post("/api/runs/d1/retry").status_code == 200
    close_database()


def test_events_robomp_creates_itself_need_no_webhook_rule(settings: Settings) -> None:
    app, headers = open_or_locked(settings, is_open=False)
    with TestClient(app, headers=headers) as client:
        db = db_of(app)
        add_event(db, "own", event_type="intake", payload={"action": "crash"})
        active = client.post("/api/runs/own/retry")
        finish(db, "own", "failed", error="boom")
        retried = client.post("/api/runs/own/retry")
    close_database()
    assert active.status_code == 409
    assert retried.status_code == 200


def test_cli_replay_refuses_what_the_console_refuses(settings: Settings) -> None:
    db = database(settings)
    add_event(db, "refused", state="skipped", last_error="bot/self comment")
    add_event(db, "switched-off", number=2, event_type="workflow_run", payload=RELEASE_CI, state="done")
    for number, delivery in enumerate(("done", "cancelled"), start=3):
        add_event(db, delivery, number=number)
    finish(db, "done")
    assert db.cancel_queued_event("cancelled", reason="cancelled by operator")
    runner = CliRunner()
    for delivery, reason in (
        ("refused", "bot/self comment"),
        ("switched-off", "release sentinel disabled"),
        ("nope", "unknown delivery"),
    ):
        result = runner.invoke(cli.main, ["replay", delivery])
        assert result.exit_code == 2, result.output
        assert reason in result.output
    assert [db.get_event(delivery).state for delivery in ("refused", "switched-off")] == ["skipped", "done"]
    for delivery in ("done", "cancelled"):
        # Nothing serves the queue here, so waiting for the accepted ones times out.
        assert runner.invoke(cli.main, ["replay", delivery, "--wait-timeout", "0.1"]).exit_code == 1
        assert db.get_event(delivery).state == "queued"
