"""Console auth: session cookie, replay-token header, CSRF header, open console, legacy endpoints."""

from __future__ import annotations

from typing import Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from robomp.config import Settings
from robomp.console import SESSION_COOKIE
from robomp.db import close_database
from tests.console_support import AUTH, TOKEN, add_event, db_of, finish, make_app

READS = [
    "/api/config",
    "/api/overview",
    "/api/runs",
    "/api/runs/d1",
    "/api/runs/d1/trace",
    "/api/runs/d1/trace/stream",
    "/api/queue",
    "/api/repos",
    "/api/logs",
    "/api/logs/stream",
    "/api/setup",
    "/events",
    "/issues",
    "/releases",
]
MUTATIONS = [
    ("POST", "/api/runs/d1/retry", None),
    ("POST", "/api/runs/d1/cancel", None),
    ("POST", "/api/runs/d1/promote", None),
    ("POST", "/api/triage", {"issue": "octo/widget#1"}),
    ("POST", "/api/repos/octo/widget/backlog", {"dry_run": True}),
    ("POST", "/api/setup/check", {"online": False}),
    ("POST", "/api/setup/repos/octo/widget/labels", {"dry_run": True}),
    ("POST", "/api/setup/repos/octo/widget/webhook", None),
    ("POST", "/api/setup/invitations/accept", {"repo": "octo/widget"}),
    ("POST", "/replay?delivery_id=d1", None),
]


@pytest.mark.parametrize("path", READS)
def test_reads_streams_and_legacy_endpoints_need_auth(settings: Settings, path: str) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        missing = client.get(path)
        wrong = client.get(path, headers={"X-Robomp-Replay-Token": "nope"})
        forged = client.get(path, cookies={SESSION_COOKIE: "0" * 64})
    close_database()
    for resp in (missing, wrong, forged):
        assert resp.status_code == 401, (path, resp.text)
        assert resp.json() == {"detail": "unauthenticated"}


@pytest.mark.parametrize(("method", "path", "body"), MUTATIONS)
def test_mutations_reject_a_missing_or_wrong_token(settings: Settings, method: str, path: str, body) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        add_event(db_of(app), "d1")
        missing = client.request(method, path, json=body)
        wrong = client.request(method, path, json=body, headers={"X-Robomp-Replay-Token": "nope"})
        state = db_of(app).get_event("d1").state
    close_database()
    assert (missing.status_code, wrong.status_code) == (401, 401)
    assert state == "queued"


def test_session_cookie_is_issued_used_and_dies_with_the_token(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/session").json() == {"authenticated": False, "auth_enabled": True}
        rejected = client.post("/api/session", json={"token": "wrong"})
        login = client.post("/api/session", json={"token": TOKEN})
        cookie_header = login.headers["set-cookie"]
        session = client.get("/api/session").json()
        overview = client.get("/api/overview")
        legacy = client.get("/events")

        # Rotating the replay token ends every session.
        app.state.bag["settings"].replay_token = SecretStr("rotated-token")
        after_rotation = client.get("/api/overview")
        session_after = client.get("/api/session").json()

        app.state.bag["settings"].replay_token = SecretStr(TOKEN)
        logout = client.delete("/api/session")
        after_logout = client.get("/api/overview")
    close_database()

    assert rejected.status_code == 401
    assert login.json() == {"authenticated": True}
    assert TOKEN not in cookie_header
    attributes = {part.strip().split("=")[0].lower() for part in cookie_header.split(";")}
    assert {"httponly", "path", "max-age", "samesite"} <= attributes
    assert "samesite=strict" in cookie_header.lower()
    assert "secure" not in attributes  # plain http
    assert session == {"authenticated": True, "auth_enabled": True}
    assert overview.status_code == 200
    assert legacy.status_code == 200
    assert after_rotation.status_code == 401
    assert session_after["authenticated"] is False
    assert logout.json() == {"authenticated": False}
    assert after_logout.status_code == 401


def test_cookie_mutations_need_the_console_header(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        db = db_of(app)
        add_event(db, "d1")
        finish(db, "d1", "failed", error="boom")
        client.post("/api/session", json={"token": TOKEN})
        without = client.post("/api/runs/d1/retry")
        with_header = client.post("/api/runs/d1/retry", headers={"X-Robomp-Console": "1"})
    close_database()
    assert without.status_code == 403
    assert with_header.json() == {"delivery_id": "d1", "state": "queued"}


def test_the_token_header_still_authenticates(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        db = db_of(app)
        add_event(db, "d1")
        finish(db, "d1", "failed", error="boom")
        retried = client.post("/api/runs/d1/retry", headers=AUTH)  # no X-Robomp-Console needed
        events = client.get("/events", headers=AUTH)
    close_database()
    assert retried.status_code == 200
    assert events.status_code == 200


def test_console_is_open_behind_the_agent_firewall(settings: Settings) -> None:
    settings.agent_firewall = True
    app = make_app(settings, auth=False)
    with TestClient(app) as client:
        db = db_of(app)
        add_event(db, "d1")
        finish(db, "d1", "failed", error="boom")
        session = client.get("/api/session").json()
        overview = client.get("/api/overview")
        legacy = client.get("/events")
        cross_site = client.post("/api/runs/d1/retry")
        retried = client.post("/api/runs/d1/retry", headers={"X-Robomp-Console": "1"})
    close_database()
    assert session == {"authenticated": True, "auth_enabled": False}
    assert (overview.status_code, legacy.status_code) == (200, 200)
    assert cross_site.status_code == 403
    assert retried.json() == {"delivery_id": "d1", "state": "queued"}


def test_a_token_locks_the_console_behind_the_firewall_too(settings: Settings) -> None:
    settings.agent_firewall = True
    app = make_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/session").json() == {"authenticated": False, "auth_enabled": True}
        assert client.get("/api/overview").status_code == 401
        assert client.get("/api/overview", headers=AUTH).status_code == 200
    close_database()


@pytest.mark.parametrize(("firewall", "isolation"), [(False, "auto"), (True, "disabled")])
def test_console_admits_nobody_while_agents_can_reach_it(
    settings: Settings, firewall: bool, isolation: Literal["auto", "disabled"]
) -> None:
    """Without a firewall, or with agents running as robomp's user, a missing token must not open it."""
    settings.agent_firewall = firewall
    settings.slot_isolation = isolation
    app = make_app(settings, auth=False)
    with TestClient(app) as client:
        db = db_of(app)
        add_event(db, "d1")
        finish(db, "d1", "failed", error="boom")
        session = client.get("/api/session").json()
        login = client.post("/api/session", json={"token": "anything"})
        overview = client.get("/api/overview")
        legacy = client.get("/events")
        retried = client.post("/api/runs/d1/retry", headers={"X-Robomp-Console": "1"})
        note = client.post("/api/notes", headers={"X-Robomp-Console": "1"}, json={})
        patched = client.patch("/api/notes/36", headers={"X-Robomp-Console": "1"}, json={"body": "x"})
        empty_token = client.get("/api/overview", headers={"X-Robomp-Replay-Token": ""})
        state = db.get_event("d1").state
    close_database()
    assert session == {"authenticated": False, "auth_enabled": True}
    assert login.status_code == 409
    for response in (overview, legacy, retried, note, patched, empty_token):
        assert response.status_code == 401
    assert state == "failed"
