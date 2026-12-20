"""Console mutations: retry, cancel, promote, triage and backlog sweeps."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from robomp.db import close_database, issue_key
from robomp.github_client import GitHubError
from tests.console_support import (
    AUTH,
    REPO,
    FakeForge,
    add_event,
    db_of,
    finish,
    index_entry,
    make_app,
    pool_of,
    token_settings,
)


def test_retry_requeues_inactive_runs_only(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        add_event(db, "failed", number=1)
        finish(db, "failed", "failed", error="boom")
        add_event(db, "queued", number=2)
        retried = client.post("/api/runs/failed/retry", headers=AUTH)
        active = client.post("/api/runs/queued/retry", headers=AUTH)
        unknown = client.post("/api/runs/nope/retry", headers=AUTH)
        state = db.get_event("failed").state
    close_database()

    assert retried.json() == {"delivery_id": "failed", "state": "queued"}
    assert state == "queued"
    assert active.status_code == 409
    assert unknown.status_code == 404


def test_cancel_skips_queued_and_signals_running(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        add_event(db, "done", number=3)
        finish(db, "done")
        add_event(db, "running", number=1)
        assert db.claim_next_event().delivery_id == "running"
        add_event(db, "stale", number=4)
        assert db.claim_next_event().delivery_id == "stale"  # running row, but its attempt already ended
        add_event(db, "queued", number=2)
        pool_of(app).active.add("running")
        queued = client.post("/api/runs/queued/cancel", headers=AUTH)
        running = client.post("/api/runs/running/cancel", headers=AUTH)
        terminal = client.post("/api/runs/done/cancel", headers=AUTH)
        ended = client.post("/api/runs/stale/cancel", headers=AUTH)
        cancelled_row = db.get_event("queued")
        signalled = pool_of(app).cancelled
    close_database()

    assert queued.json() == {"delivery_id": "queued", "state": "skipped"}
    assert cancelled_row.state == "skipped"
    assert cancelled_row.last_error == "cancelled by operator"
    assert running.json() == {"delivery_id": "running", "state": "running"}
    assert signalled == ["running"]
    assert terminal.status_code == 409
    assert ended.status_code == 409


def test_promote_moves_a_queued_run_to_the_front_of_its_lane(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        add_event(db, "older", number=1)
        add_event(db, "middle", number=2)
        add_event(db, "newer", number=3)
        before = [run["delivery_id"] for run in client.get("/api/queue").json()["lanes"][0]["queued"]]
        promoted = client.post("/api/runs/newer/promote", headers=AUTH)
        after = client.get("/api/queue").json()["lanes"][0]
        claimed = db.claim_next_event()
        not_queued = client.post("/api/runs/newer/promote", headers=AUTH)
    close_database()

    assert before == ["older", "middle", "newer"]
    assert promoted.status_code == 200
    assert promoted.json()["priority"] > 0
    assert [run["delivery_id"] for run in after["queued"]] == ["newer", "older", "middle"]
    assert after["queued"][0]["priority"] == promoted.json()["priority"]
    assert after["lane"]["queued"] == 3
    assert claimed.delivery_id == "newer"
    assert not_queued.status_code == 409


def test_triage_queues_a_fetched_issue(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    forge = FakeForge()
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        resp = client.post("/api/triage", json={"issue": f"https://github.com/{REPO}/issues/7"}, headers=AUTH)
        row = db_of(app).get_event(resp.json()["delivery_id"])
        again = client.post("/api/triage", json={"issue": f"{REPO}#7"}, headers=AUTH)
        outside = client.post("/api/triage", json={"issue": "evil/repo#1"}, headers=AUTH)
        garbage = client.post("/api/triage", json={"issue": "not an issue"}, headers=AUTH)
        forge.pr_issues.add(8)
        pull = client.post("/api/triage", json={"issue": f"{REPO}#8"}, headers=AUTH)
        forge.issue_error = GitHubError(404, "Not Found")
        failing = client.post("/api/triage", json={"issue": f"{REPO}#9"}, headers=AUTH)
    close_database()

    assert resp.status_code == 202
    assert resp.json()["state"] == "queued"
    assert row is not None and row.state == "queued" and row.issue_key == issue_key(REPO, 7)
    assert again.status_code == 409  # the manual delivery is still queued
    assert outside.status_code == 403
    assert garbage.status_code == 400
    assert pull.status_code == 400
    assert failing.status_code == 502


def test_backlog_dry_run_previews_and_real_run_queues(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    forge = FakeForge(entries=[index_entry(1), index_entry(2), index_entry(3)])
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        app.state.bag["github"] = forge
        db.upsert_issue(key=issue_key(REPO, 2), repo=REPO, number=2, state="fixing")
        dry = client.post(f"/api/repos/{REPO}/backlog", json={"dry_run": True}, headers=AUTH).json()
        queued_after_dry = db.console_counts("1970-01-01T00:00:00Z")["queued"]
        real = client.post(f"/api/repos/{REPO}/backlog", json={"dry_run": False}, headers=AUTH).json()
        queued_after_real = db.console_counts("1970-01-01T00:00:00Z")["queued"]
        rerun = client.post(f"/api/repos/{REPO}/backlog", json={"dry_run": True}, headers=AUTH).json()
        unknown = client.post("/api/repos/evil/repo/backlog", json={"dry_run": True}, headers=AUTH)
        invalid = client.post(f"/api/repos/{REPO}/backlog", json={}, headers=AUTH)
    close_database()

    assert [(item["number"], item["queued"]) for item in dry["items"]] == [(1, True), (2, False), (3, True)]
    assert dry["items"][1]["reason"] == "already handled"
    assert (dry["queued"], dry["skipped"]) == (2, 1)
    assert queued_after_dry == 0
    assert forge.reactions == [("issue", 1), ("issue", 3)]  # 👀 only on the real run
    assert (real["queued"], real["skipped"]) == (2, 1)
    assert queued_after_real == 2
    assert rerun["queued"] == 0
    assert unknown.status_code == 404
    assert invalid.status_code == 422
