"""Console setup checklist: offline doctor checks, online per-repo checks and the setup actions."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from robomp.db import close_database
from robomp.github_client import WEBHOOK_EVENTS, HookInfo, HookResponse, RepoAccess, RepoInvitation, RepoLabelInfo
from robomp.labels_sync import collect_profile_labels
from tests.console_support import AUTH, REPO, FakeForge, index_entry, make_app, token_settings

PUBLIC = "https://robomp.example"
HOOK_URL = f"{PUBLIC}/webhook/github"


def _checks(repo_block: dict) -> dict[str, dict]:
    return {check["id"]: check for check in repo_block["checks"]}


def test_offline_setup_reports_config_doctor_checks_and_problems(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMP_OMP_COMMAND", "definitely-not-omp")
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        body = client.get("/api/setup").json()
    close_database()

    assert body["config"]["github_mode"] == "proxy"
    assert [lane["repos"] for lane in body["config"]["lanes"]] == [[REPO]]
    messages = [problem["message"] for problem in body["config"]["problems"]]
    assert any("ROBOMP_PUBLIC_URL" in message for message in messages)
    omp = next(check for check in body["checks"] if check["id"] == "omp")
    assert omp["status"] == "fail" and omp["fix"]
    (repo,) = body["repos"]
    assert repo["repo"] == REPO
    assert _checks(repo)[f"repo:{REPO}"]["status"] == "ok"


def test_online_checks_cover_access_webhook_labels_invitation_and_backlog(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMP_OMP_COMMAND", "definitely-not-omp")
    app = make_app(token_settings(monkeypatch, ROBOMP_PUBLIC_URL=PUBLIC))
    forge = FakeForge(
        entries=[index_entry(1)],
        access=RepoAccess(full_name=REPO, default_branch="main", private=False, can_push=True, can_admin=True),
        hooks=[HookInfo(id=1, url=HOOK_URL, events=("issues",), active=True, last_response=HookResponse(200, "", ""))],
        invitations=[RepoInvitation(id=5, repo=REPO)],
    )
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        body = client.post("/api/setup/check", json={"online": True}, headers=AUTH).json()
    close_database()

    assert any(check["id"] == "forge:auth" and check["status"] == "ok" for check in body["checks"])
    checks = _checks(body["repos"][0])
    assert checks["access"]["status"] == "ok"
    assert checks["webhook"]["status"] == "fail" and checks["webhook"]["action"] == "ensure_webhook"
    assert "missing events" in checks["webhook"]["detail"]
    assert checks["labels"]["status"] == "warn" and checks["labels"]["action"] == "sync_labels"
    assert checks["invitation"]["action"] == "accept_invitation"
    assert checks["backlog"]["status"] == "warn" and "1 open item" in checks["backlog"]["detail"]
    assert forge.ensured_labels == [] and forge.ensured_hooks == []  # checks never write


def test_webhook_check_flags_failed_deliveries(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMP_OMP_COMMAND", "definitely-not-omp")
    app = make_app(token_settings(monkeypatch, ROBOMP_PUBLIC_URL=PUBLIC))
    forge = FakeForge(
        access=RepoAccess(full_name=REPO, default_branch="main", private=False, can_push=True, can_admin=True),
        hooks=[HookInfo(1, HOOK_URL, WEBHOOK_EVENTS, True, HookResponse(502, "active", "Bad Gateway"))],
    )
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        body = client.post("/api/setup/check", json={"online": True}, headers=AUTH).json()
    close_database()

    webhook = _checks(body["repos"][0])["webhook"]
    assert webhook["status"] == "warn"
    assert "502" in webhook["detail"]


def test_labels_endpoint_diffs_then_syncs(env, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = token_settings(monkeypatch)
    specs = collect_profile_labels(settings.for_repo(REPO))
    same, recolored = specs[0], specs[1]
    forge = FakeForge(
        labels=[
            RepoLabelInfo(same.name, same.color, same.description),
            RepoLabelInfo(recolored.name, "000000", recolored.description),
        ]
    )
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        diff = client.post(f"/api/setup/repos/{REPO}/labels", json={"dry_run": True}, headers=AUTH).json()
        written_during_dry_run = list(forge.ensured_labels)
        synced = client.post(f"/api/setup/repos/{REPO}/labels", json={"dry_run": False}, headers=AUTH).json()
    close_database()

    actions = {label["name"]: label["action"] for label in diff["labels"]}
    assert actions[same.name] == "ok"
    assert actions[recolored.name] == "recolor"
    assert {actions[spec.name] for spec in specs[2:]} == {"create"}
    assert written_during_dry_run == []
    assert forge.ensured_labels == [spec.name for spec in specs]
    assert {label["action"] for label in synced["labels"]} == {"create"}


def test_webhook_endpoint_needs_the_public_url(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = FakeForge()
        unconfigured = client.post(f"/api/setup/repos/{REPO}/webhook", headers=AUTH)
    close_database()
    assert unconfigured.status_code == 501

    app = make_app(token_settings(monkeypatch, ROBOMP_PUBLIC_URL=PUBLIC))
    forge = FakeForge()
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        ensured = client.post(f"/api/setup/repos/{REPO}/webhook", headers=AUTH)
        unknown = client.post("/api/setup/repos/evil/repo/webhook", headers=AUTH)
    close_database()
    assert ensured.json() == {"hook": {"id": 7, "url": HOOK_URL, "events": ["issues"], "active": True}}
    assert forge.ensured_hooks == [HOOK_URL]
    assert unknown.status_code == 404


def test_accept_invitation_only_for_served_repos(env, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    forge = FakeForge(invitations=[RepoInvitation(id=5, repo=REPO), RepoInvitation(id=6, repo="evil/repo")])
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = forge
        accepted = client.post("/api/setup/invitations/accept", json={"repo": REPO}, headers=AUTH)
        refused = client.post("/api/setup/invitations/accept", json={"repo": "evil/repo"}, headers=AUTH)
    close_database()

    assert accepted.json() == {"accepted": True}
    assert refused.status_code == 403
    assert forge.accepted == [5]


def test_online_checks_survive_an_unreachable_forge(env, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class Unreachable(FakeForge):
        async def get_repo_access(self, repo: str) -> RepoAccess:
            raise httpx.ConnectError("connection refused")

        async def list_hooks(self, repo: str) -> list[HookInfo]:
            raise httpx.ReadTimeout("timed out")

        async def list_repo_invitations(self) -> list[RepoInvitation]:
            raise httpx.ConnectError("connection refused")

        async def list_issue_index_entries(self, repo: str, **kwargs):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setenv("ROBOMP_OMP_COMMAND", "definitely-not-omp")
    app = make_app(token_settings(monkeypatch, ROBOMP_PUBLIC_URL=PUBLIC))
    with TestClient(app, headers=AUTH) as client:
        app.state.bag["github"] = Unreachable()
        resp = client.post("/api/setup/check", json={"online": True})
        backlog = client.post(f"/api/repos/{REPO}/backlog", json={"dry_run": True})
    close_database()

    assert resp.status_code == 200
    checks = _checks(resp.json()["repos"][0])
    assert checks["access"]["status"] == "fail" and "ConnectError" in checks["access"]["detail"]
    assert checks["webhook"]["status"] == "warn"
    assert checks["invitation"]["status"] == "skip"
    assert checks["labels"]["status"] == "warn"  # the fake still serves labels
    assert backlog.status_code == 502 and "ConnectError" in backlog.json()["detail"]
