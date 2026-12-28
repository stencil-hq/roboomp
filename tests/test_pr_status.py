"""PR status contracts through webhook intake, the durable queue and forge APIs."""

from __future__ import annotations

import asyncio
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from robomp import server, tasks
from robomp.config import Settings, load_settings, reset_settings_cache
from robomp.db import Database
from robomp.github_client import GitHubClient, GitHubError
from robomp.pr_status import PHASE_STATUS, StatusTracker
from robomp.proxy.server import create_proxy_app
from robomp.proxy_client import GitHubProxyClient
from robomp.queue import WorkerPool
from robomp.sandbox import LocalGitTransport
from robomp.worker import WorkSlotNeeded

_REPO = "octo/widget"
_KEY = f"{_REPO}#7"
_OLD = "a" * 40
_HEAD = "b" * 40


class _Forge:
    def __init__(self) -> None:
        self.posts: asyncio.Queue[tuple[str, str, str]] = asyncio.Queue()
        self.head = _HEAD
        self.reject_status = ""
        self.raise_status = ""
        self.repo_failure: Exception | None = None
        self.queued_status_gate: asyncio.Event | None = None

    async def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "POST" and "/statuses/" in path:
            payload = json.loads(req.content)
            assert payload["context"] == "robomp/pr-review"
            await self.posts.put((path.rsplit("/", 1)[1], payload["state"], payload["description"]))
            if self.queued_status_gate is not None and payload["description"].startswith("Queued"):
                await self.queued_status_gate.wait()
            if payload["description"].startswith(self.reject_status) and self.reject_status:
                return httpx.Response(403, json={"message": "commit statuses are read-only"})
            if payload["description"].startswith(self.raise_status) and self.raise_status:
                raise OSError("test transport error")
            return httpx.Response(201, json={})
        if req.method == "POST" and path.endswith("/issues/7/reactions"):
            return httpx.Response(201, json={})
        if req.method == "GET" and path == f"/repos/{_REPO}":
            if self.repo_failure is not None:
                failure = self.repo_failure
                self.repo_failure = None
                raise failure
            return httpx.Response(200, json=_repo_payload())
        if req.method == "GET" and path.endswith("/issues/7"):
            return httpx.Response(200, json={"number": 7, "title": "Fix a typo", "pull_request": {}})
        if req.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json=_pr_payload(self.head))
        raise AssertionError(f"unexpected forge request: {req.method} {path}")

    async def expect(self, *phases: str, sha: str = _HEAD) -> None:
        async with asyncio.timeout(2):
            for phase in phases:
                state, description = PHASE_STATUS[phase]
                seen_sha, seen_state, seen_description = await self.posts.get()
                assert (seen_sha, seen_state) == (sha, state)
                assert seen_description.startswith(description)


def _repo_payload() -> dict:
    return {
        "full_name": _REPO,
        "default_branch": "main",
        "clone_url": f"https://forge.example/{_REPO}.git",
    }


def _pr_payload(sha: str) -> dict:
    return {
        "number": 7,
        "html_url": f"https://forge.example/{_REPO}/pull/7",
        "user": {"login": "contributor"},
        "head": {"ref": "fix-typo", "sha": sha},
        "base": {"ref": "main"},
    }


def _pr_webhook(sha: str = _HEAD) -> dict:
    return {"action": "opened", "repository": _repo_payload(), "pull_request": _pr_payload(sha)}


async def _deliver(
    client: httpx.AsyncClient,
    cfg: Settings,
    delivery: str,
    sha: str = _HEAD,
    *,
    payload: dict | None = None,
    signed: bool = True,
) -> httpx.Response:
    body = json.dumps(payload if payload is not None else _pr_webhook(sha)).encode()
    headers = {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": delivery}
    if signed:
        sig = hmac.digest(cfg.github_webhook_secret.get_secret_value().encode(), body, "sha256").hex()
        headers["X-Hub-Signature-256"] = f"sha256={sig}"
    return await client.post("/webhook/github", headers=headers, content=body)


class _Sandbox:
    artifact_cache = None

    def __init__(self, root: Path) -> None:
        self.root = root
        self.checkouts: list[str] = []

    def ensure_workspace(self, *, pr_head_sha: str, **_options: object) -> SimpleNamespace:
        self.checkouts.append(pr_head_sha)
        return SimpleNamespace(branch="review/pr-7", session_dir=self.root / "session")


class _PausedDispatch(WorkerPool):
    async def start(self) -> None:
        pass


@asynccontextmanager
async def _app(
    settings: Settings, forge: _Forge, monkeypatch: pytest.MonkeyPatch, *, paused: bool = False
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, _Sandbox]]:
    settings.slot_isolation = "disabled"
    settings.reclaim_workspace_caches = False
    settings.rate_limit_default = 100
    github = GitHubClient("test", transport=httpx.MockTransport(forge.handle))
    git = LocalGitTransport(token=None)
    sandbox = _Sandbox(settings.workspace_root)

    def pool_factory(cfg, db, _github, _sandbox, _git):
        pool = _PausedDispatch if paused else WorkerPool
        return pool(settings=cfg, db=db, github=github, sandbox=sandbox, git_transport=git)

    monkeypatch.setattr(server, "_build_github_and_transport", lambda _cfg: (github, git))
    app = server.create_app(settings, pool_factory=pool_factory)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://app.invalid",
            headers={"X-Robomp-Console": "1"},
        ) as client,
    ):
        yield app, client, sandbox


async def _submitted(*, inputs, pr, **_kwargs) -> None:
    inputs.review_status.publish("publishing")
    inputs.db.log_tool_call(issue_key=_KEY, tool="submit_pr_review", args={}, result={"commit_id": pr.head_sha})


async def test_stale_webhook_reviews_current_commit_and_status_errors_are_best_effort(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    forge.reject_status = "Preparing"
    forge.raise_status = "Publishing"
    monkeypatch.setattr(tasks, "run_task", _submitted)
    async with _app(settings, forge, monkeypatch) as (app, client, sandbox):
        db: Database = app.state.bag["db"]
        db.log_tool_call(issue_key=_KEY, tool="submit_pr_review", args={}, result={"commit_id": _OLD})
        reply = await _deliver(client, settings, "delivery", _OLD)
        assert (reply.status_code, reply.json()["state"]) == (202, "queued")
        await forge.expect("queued", "preparing", "reviewing", "publishing", "success")
        assert sandbox.checkouts == [_HEAD]
        assert db.run_state("delivery")[0] == "done"
        assert db.review_status_sha("delivery") == _HEAD
        assert (await _deliver(client, settings, "delivery", _OLD)).status_code == 202
    assert forge.posts.empty()


async def test_unadmitted_deliveries_cannot_post_review_statuses(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    draft = _pr_webhook()
    draft["pull_request"]["draft"] = True
    outside = _pr_webhook()
    outside["repository"]["full_name"] = "octo/other"
    async with _app(settings, forge, monkeypatch, paused=True) as (_app_state, client, _sandbox):
        assert (await _deliver(client, settings, "unsigned", signed=False)).status_code == 401
        for delivery, payload in [("draft", draft), ("outside", outside)]:
            reply = await _deliver(client, settings, delivery, payload=payload)
            assert (reply.status_code, reply.json()["state"]) == (202, "skipped")
    assert forge.posts.empty()


async def test_blocked_queued_status_does_not_delay_webhook_or_review(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    gate = forge.queued_status_gate = asyncio.Event()
    reviewed = asyncio.Event()

    async def review(**kwargs) -> None:
        await _submitted(**kwargs)
        reviewed.set()

    monkeypatch.setattr(tasks, "run_task", review)
    async with _app(settings, forge, monkeypatch) as (app, client, _sandbox):
        try:
            async with asyncio.timeout(2):
                assert (await _deliver(client, settings, "blocked-status")).status_code == 202
                await forge.expect("queued")
                await reviewed.wait()
            assert app.state.bag["db"].run_state("blocked-status")[0] == "done"
            assert forge.posts.empty()
        finally:
            gate.set()
        await forge.expect("preparing", "reviewing", "publishing", "success")


async def test_review_status_disabled_leaves_normal_reviews_unchanged(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = False
    forge = _Forge()
    reviewed: list[str] = []

    async def review(*, pr, **_kwargs) -> None:
        reviewed.append(pr.head_sha)

    monkeypatch.setattr(tasks, "run_task", review)
    async with _app(settings, forge, monkeypatch, paused=True) as (app, client, sandbox):
        assert (await _deliver(client, settings, "off")).status_code == 202
        pool: WorkerPool = app.state.bag["pool"]
        row = await pool._claim_next_unique()
        assert row is not None
        await pool._run_event(row)
        assert app.state.bag["db"].run_state("off")[0] == "done"
        assert reviewed == sandbox.checkouts == [_HEAD]
    assert forge.posts.empty()


async def test_scheduled_retry_reopens_phase_ladder_on_same_commit(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    settings.event_max_retries = 1
    settings.event_retry_delays_raw = "0"
    forge = _Forge()
    forge.repo_failure = OSError("transient fetch transport")
    monkeypatch.setattr(tasks, "run_task", _submitted)
    async with _app(settings, forge, monkeypatch) as (app, client, sandbox):
        assert (await _deliver(client, settings, "retry")).status_code == 202
        await forge.expect("queued", "retrying", "preparing", "reviewing", "publishing", "success")
        assert sandbox.checkouts == [_HEAD]
        row = app.state.bag["db"].get_event("retry")
        assert (row.state, row.attempts) == ("done", 2)


@pytest.mark.parametrize("cancel_after_restart", [False, True])
async def test_light_review_handoff_keeps_status_pending_and_owned(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, cancel_after_restart: bool
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    runs: list[tuple[bool, str | None]] = []

    async def needs_work_slot(*, inputs, pr, **_kwargs) -> None:
        runs.append((inputs.light, inputs.keep_model))
        if inputs.light:
            inputs.db.set_event_model(inputs.delivery_id, "saved-model")
            raise WorkSlotNeeded
        await _submitted(inputs=inputs, pr=pr)

    monkeypatch.setattr(tasks, "run_task", needs_work_slot)
    async with _app(settings, forge, monkeypatch, paused=True) as (app, client, _sandbox):
        assert (await _deliver(client, settings, "handoff", _OLD)).status_code == 202
        pool: WorkerPool = app.state.bag["pool"]
        row = await pool._claim_next_unique()
        assert row is not None
        await pool._run_event(row)
        await forge.expect("queued", "failure", sha=_OLD)
        await forge.expect("queued", "preparing", "reviewing", "waiting_for_work_slot")
        db: Database = app.state.bag["db"]
        moved = db.get_event("handoff")
        assert moved is not None and (moved.state, moved.attempts) == ("queued", 0)

        if not cancel_after_restart:
            work = await pool._claim_next_unique()
            assert work is not None and (work.delivery_id, work.attempts) == ("handoff", 1)
            await pool._run_event(work)
            await forge.expect("preparing", "reviewing", "publishing", "success")
            assert db.run_state("handoff")[0] == "done"
            assert runs == [(True, None), (False, "saved-model")]

    if cancel_after_restart:
        async with _app(settings, forge, monkeypatch, paused=True) as (_app_state, client, _sandbox):
            assert (await _deliver(client, settings, "other-delivery")).status_code == 202
            assert (await client.post("/api/runs/other-delivery/cancel")).json()["state"] == "skipped"
            assert (await client.post("/api/runs/handoff/cancel")).json()["state"] == "skipped"
            await forge.expect("error")
        assert runs == [(True, None)]
    assert forge.posts.empty()


async def test_old_or_failed_audit_does_not_report_review_success(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()

    async def rejected_submission(*, inputs, **_kwargs) -> None:
        inputs.review_status.publish("publishing")
        inputs.db.log_tool_call(issue_key=_KEY, tool="submit_pr_review", args={}, error="review rejected")

    monkeypatch.setattr(tasks, "run_task", rejected_submission)
    async with _app(settings, forge, monkeypatch) as (app, client, _sandbox):
        app.state.bag["db"].log_tool_call(issue_key=_KEY, tool="submit_pr_review", args={}, result={"review_id": 1})
        assert (await _deliver(client, settings, "no-findings")).status_code == 202
        await forge.expect("queued", "preparing", "reviewing", "publishing", "failure")


async def test_console_queue_owner_cancel_retry_and_promote(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    settings.replay_token = SecretStr("test-console-token")
    forge = _Forge()
    monkeypatch.setattr(tasks, "run_task", _submitted)
    async with _app(settings, forge, monkeypatch, paused=True) as (app, client, _sandbox):
        assert (await _deliver(client, settings, "first")).status_code == 202
        await forge.expect("queued")
        assert (await client.post("/api/runs/first/cancel")).status_code == 401
        assert (await client.post("/api/runs/first/retry")).status_code == 401
        assert (await client.post("/replay?delivery_id=first")).status_code == 401
        client.headers["X-Robomp-Replay-Token"] = settings.replay_token.get_secret_value()
        assert (await _deliver(client, settings, "follow-on")).status_code == 202
        assert (await client.post("/api/runs/follow-on/cancel")).json()["state"] == "skipped"
        assert (await client.post("/api/runs/follow-on/retry")).json()["state"] == "queued"
        assert (await client.post("/api/runs/follow-on/promote")).json()["priority"] > 0
        assert (await client.post("/api/runs/first/cancel")).json()["state"] == "skipped"
        await forge.expect("error")
        assert (await client.post("/replay?delivery_id=first")).json()["state"] == "queued"
        await forge.expect("queued")
        pool: WorkerPool = app.state.bag["pool"]
        row = await pool._claim_next_unique()
        assert row is not None and row.delivery_id == "follow-on"
        await pool._run_event(row)
        await forge.expect("preparing", "reviewing", "publishing", "success")


async def test_queued_cancellation_after_restart_uses_durable_status_owner(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    async with _app(settings, forge, monkeypatch, paused=True) as (_app_state, client, _sandbox):
        assert (await _deliver(client, settings, "durable-owner")).status_code == 202
        assert (await _deliver(client, settings, "other-queued")).status_code == 202
        await forge.expect("queued")
    async with _app(settings, forge, monkeypatch, paused=True) as (_app_state, client, _sandbox):
        assert (await client.post("/api/runs/other-queued/cancel")).json()["state"] == "skipped"
        assert (await client.post("/api/runs/durable-owner/cancel")).json()["state"] == "skipped"
        await forge.expect("error")
    assert forge.posts.empty()


async def test_running_cancellation_is_terminal_without_retry(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    forge = _Forge()
    stopped = asyncio.Event()

    async def blocked_review(**_kwargs) -> None:
        await stopped.wait()
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(tasks, "run_task", blocked_review)
    async with _app(settings, forge, monkeypatch) as (app, client, _sandbox):
        assert (await _deliver(client, settings, "running")).status_code == 202
        await forge.expect("queued", "preparing", "reviewing")
        try:
            assert (await client.post("/api/runs/running/cancel")).json()["state"] == "running"
        finally:
            stopped.set()
        await forge.expect("error")
        row = app.state.bag["db"].get_event("running")
        assert (row.state, row.attempts, row.last_error) == ("failed", 1, "cancelled by operator")


async def test_resume_preserves_status_target_from_before_shutdown(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    settings.shutdown_drain_timeout_seconds = 0
    forge = _Forge()

    async def blocked_review(**_kwargs) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(tasks, "run_task", blocked_review)
    async with _app(settings, forge, monkeypatch) as (app, client, _sandbox):
        assert (await _deliver(client, settings, "resume", _OLD)).status_code == 202
        await forge.expect("queued", "failure", sha=_OLD)
        await forge.expect("queued", "preparing", "reviewing")
        db = app.state.bag["db"]
    assert db.run_state("resume")[0] == "running"
    assert forge.posts.empty()
    monkeypatch.setattr(tasks, "run_task", _submitted)
    async with _app(settings, forge, monkeypatch):
        await forge.expect("retrying", "preparing", "reviewing", "publishing", "success")
        assert db.run_state("resume")[0] == "done"


async def test_crash_budget_exhaustion_resolves_the_persisted_head(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.pr_review_status_enabled = True
    settings.event_max_retries = 0
    forge = _Forge()
    async with _app(settings, forge, monkeypatch, paused=True) as (app, _client, _sandbox):
        db = app.state.bag["db"]
        assert db.record_event(
            delivery_id="crashed",
            event_type="pull_request",
            repo=_REPO,
            issue_key=_KEY,
            payload=_pr_webhook(_OLD),
            state="running",
        )
        db.claim_review_status("crashed", _REPO, _HEAD)
    async with _app(settings, forge, monkeypatch):
        await forge.expect("error")
        assert db.run_state("crashed")[0] == "failed"
    assert forge.posts.empty()


async def test_tracker_serializes_posts_and_rejects_stale_owners_at_capacity() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    landed: list[tuple[str, str]] = []

    async def forge(req: httpx.Request) -> httpx.Response:
        desc = json.loads(req.content)["description"]
        if desc.startswith("Publishing"):
            entered.set()
            await release.wait()
        landed.append((req.url.path.rsplit("/", 1)[1], desc))
        return httpx.Response(201, json={})

    tracker = StatusTracker(GitHubClient("test", transport=httpx.MockTransport(forge)), max_tracked=1)
    first = tracker.begin(_REPO, _HEAD, "first")
    assert first is not None
    first.publish("preparing")
    first.publish("publishing")
    async with asyncio.timeout(2):
        await entered.wait()
    assert not tracker.queued(_REPO, _OLD, "overflow")
    assert not tracker.queued(_REPO, _HEAD, "waiting")
    tracker.cancel_queued(_REPO, _HEAD, "waiting", detail="cancelled by operator")
    later = tracker.begin(_REPO.upper(), _HEAD, "later")
    assert later is not None
    later.publish("reviewing")
    first.publish("error", "stale worker")
    later.publish("success")
    later.publish("preparing")
    release.set()
    await tracker.stop(timeout=2)
    assert landed == [
        (_HEAD, PHASE_STATUS[p][1]) for p in ("queued", "preparing", "publishing", "reviewing", "success")
    ]


@pytest.mark.parametrize("platform", ["github", "forgejo"])
async def test_signed_proxy_routes_status_to_configured_forge(proxy_env: dict[str, str], platform: str) -> None:
    key = SecretStr("test-status-hmac")
    cfg = load_settings().model_copy(update={"gh_proxy_hmac_key": key, "forge_platform": platform})
    origin = "https://forge.example/api/v1" if platform == "forgejo" else "https://api.github.com"
    requests: list[httpx.Request] = []

    def forge(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(201, json={})

    app = create_proxy_app(cfg)
    app.state.github = GitHubClient("test", base_url=origin, platform=platform, transport=httpx.MockTransport(forge))
    proxy = GitHubProxyClient(
        base_url="http://proxy.invalid",
        hmac_key=key.get_secret_value(),
        transport=httpx.ASGITransport(app=app),
    )
    await proxy.create_commit_status(_REPO, _HEAD, state="success", context="robomp/pr-review", description="x" * 150)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid") as unsigned:
        reply = await unsigned.post(
            "/gh/v1/commit_status",
            json={"repo": _REPO, "sha": _HEAD, "state": "success", "context": "robomp/pr-review"},
        )
    assert reply.status_code == 401
    with pytest.raises(GitHubError) as outside:
        await proxy.create_commit_status("octo/other", _HEAD, state="success", context="robomp/pr-review")
    assert outside.value.status == 403
    with pytest.raises(GitHubError) as bad_state:
        await proxy.create_commit_status(_REPO, _HEAD, state="cancelled", context="robomp/pr-review")
    assert bad_state.value.status == 400
    with pytest.raises(GitHubError) as bad_ref:
        await proxy.create_commit_status(_REPO, "../issues", state="success", context="robomp/pr-review")
    assert bad_ref.value.status == 400
    assert len(requests) == 1
    assert str(requests[0].url) == f"{origin}/repos/{_REPO}/statuses/{_HEAD}"
    assert json.loads(requests[0].content) == {
        "state": "success",
        "context": "robomp/pr-review",
        "description": "x" * 140,
    }


def test_manifest_opt_in_and_explicit_environment_override(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("ROBOMP_PR_REVIEW_STATUS_ENABLED", raising=False)
    reset_settings_cache()
    assert not settings.pr_review_status_for_repo(_REPO)
    manifest = tmp_path / "status.toml"
    manifest.write_text(f'[repos."{_REPO}".pr_review]\nstatus_enabled = true\n', encoding="utf-8")
    assert load_settings(manifest).pr_review_status_for_repo(_REPO)
    monkeypatch.setenv("ROBOMP_PR_REVIEW_STATUS_ENABLED", "false")
    reset_settings_cache()
    assert not load_settings(manifest).pr_review_status_for_repo(_REPO)
    monkeypatch.setenv("ROBOMP_PR_REVIEW_STATUS_ENABLED", "true")
    reset_settings_cache()
    assert load_settings().pr_review_status_for_repo(_REPO)
