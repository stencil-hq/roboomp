from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from robomp.config import load_proxy_settings, load_settings
from robomp.console import _webhook_check
from robomp.db import close_database, get_database
from robomp.github_client import GitHubClient, GitHubError
from robomp.manual_triage import InvalidIssueRef, parse_issue_ref
from robomp.proxy.server import create_proxy_app
from robomp.proxy_client import GitHubProxyClient
from robomp.proxy_hmac import HEADER_SIGNATURE, HEADER_TIMESTAMP, sign
from robomp.server import create_app
from tests.paused_pool import PausedPoolFactory


@pytest.fixture
def manifest(env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "robomp.toml"
    path.write_text(
        '[repos."demo/review"]\n[repos."demo/review".pr_review]\nenabled = false\n'
        '[repos."demo/review".release]\nenabled = true\ncommit_prefix = "ship: "\n'
        '[repos."octo/widget"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ROBOMP_FORGEJO_REPOS", "Demo/Review")
    monkeypatch.setenv("ROBOMP_API_BASE", "https://forge.example/git/api/v1")
    monkeypatch.setenv("ROBOMP_GIT_HOST", "forge.example/git")
    return path


def _post_hook(
    client: TestClient, kind: str, delivery: str, event: str, payload: dict[str, Any], *, valid: bool = True
) -> httpx.Response:
    body = json.dumps(payload).encode()
    digest = hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest() if valid else "0" * 64
    signature = {"X-Hub-Signature-256": f"sha256={digest}"} if kind == "GitHub" else {f"X-{kind}-Signature": digest}
    return client.post(
        "/webhook/github",
        content=body,
        headers={f"X-{kind}-Event": event, f"X-{kind}-Delivery": delivery, **signature},
    )


@pytest.mark.parametrize("native", ["Forgejo", "Gitea"])
def test_mixed_signed_ingress_dedup_and_replay(manifest: Path, native: str) -> None:
    settings = load_settings(manifest)
    forge_repo = {"full_name": "demo/review", "html_url": "https://forge.example/git/demo/review"}
    github_repo = {"full_name": "octo/widget", "html_url": "https://github.com/octo/widget"}
    issue = {"number": 12, "title": "Synthetic report", "user": {"login": "reader"}, "pull_request": None}
    body = {"action": "opened", "issue": issue, "repository": forge_repo}
    with TestClient(
        create_app(
            settings.model_copy(update={"replay_token": SecretStr("test-replay-token")}),
            pool_factory=PausedPoolFactory(),
        ),
        headers={"X-Robomp-Replay-Token": "test-replay-token"},
    ) as client:
        assert _post_hook(client, native, "native", "issues", body, valid=False).status_code == 401
        minimal = {**body, "repository": {"full_name": "demo/review"}}
        assert _post_hook(client, native, "native", "issues", minimal).json()["state"] == "queued"
        assert _post_hook(client, "GitHub", "native", "issues", body).json()["state"] == "queued"
        assert (
            _post_hook(client, "GitHub", "github", "issues", {**body, "repository": github_repo}).json()["state"]
            == "queued"
        )
        foreign = {**forge_repo, "html_url": "https://github.com/demo/review"}
        assert _post_hook(client, "GitHub", "wrong", "issues", {**body, "repository": foreign}).status_code == 403
        assert (
            _post_hook(client, native, "wrong-native", "issues", {**body, "repository": github_repo}).status_code == 403
        )
        pr = {"number": 13, "state": "open", "user": {"login": "reader"}}
        assert (
            _post_hook(
                client, native, "pr", "pull_request", {"action": "opened", "repository": forge_repo, "pull_request": pr}
            ).json()["state"]
            == "skipped"
        )
        storage = get_database(settings.sqlite_path)
        assert sorted((row.delivery_id, row.platform) for row in storage.list_events()) == [
            ("github", "github"),
            ("native", "forgejo"),
            ("pr", "forgejo"),
        ]
        claimed = storage.claim_next_event(pool="light")
        assert claimed is not None and claimed.delivery_id == "native" and claimed.platform == "forgejo"
        storage.mark_event_for_resume("native")
    close_database()

    with TestClient(
        create_app(
            settings.model_copy(update={"replay_token": SecretStr("test-replay-token")}),
            pool_factory=PausedPoolFactory(),
        ),
        headers={"X-Robomp-Replay-Token": "test-replay-token"},
    ) as client:
        storage = get_database(settings.sqlite_path)
        assert storage.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 0) == 1
        recovered = storage.claim_next_event()
        assert recovered is not None and recovered.delivery_id == "native" and recovered.platform == "forgejo"
        storage.mark_event("native", "failed", error="synthetic retry")
        assert client.post("/replay", params={"delivery_id": "native"}).status_code == 200
        replayed = storage.get_event("native")
        assert replayed is not None and replayed.platform == "forgejo" and replayed.state == "queued"
        results = storage.search_issue_index("demo/review", keywords=("synthetic",))
        assert [entry.number for entry in results if not entry.is_pull_request] == [12]


@pytest.mark.parametrize("native", ["Forgejo", "Gitea"])
def test_mixed_dual_envelope_prefers_github_delivery_id_and_hub_signature(manifest: Path, native: str) -> None:
    settings = load_settings(manifest)
    payload = {
        "action": "opened",
        "issue": {"number": 41, "user": {"login": "reader"}},
        "repository": {"full_name": "demo/review", "html_url": "https://forge.example/git/demo/review"},
    }
    body = json.dumps(payload).encode()
    digest = hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "github-id",
        f"X-{native}-Delivery": "different-native-id",
        f"X-{native}-Event": "ping",
        f"X-{native}-Event-Type": "pull_request_comment",
    }
    with TestClient(create_app(settings, pool_factory=PausedPoolFactory())) as client:
        rejected = client.post(
            "/webhook/github",
            content=body,
            headers={
                **headers,
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
                f"X-{native}-Signature": digest,
            },
        )
        assert rejected.status_code == 401
        unmatched_native = client.post(
            "/webhook/github", content=body, headers={**headers, f"X-{native}-Signature": digest}
        )
        assert unmatched_native.status_code == 401
        accepted_headers = {**headers, "X-Hub-Signature-256": f"sha256={digest}", f"X-{native}-Signature": "0" * 64}
        for _ in range(2):
            response = client.post("/webhook/github", content=body, headers=accepted_headers)
            assert response.status_code == 202
            assert response.json() == {"delivery": "github-id", "state": "queued"}
        wrong_body = json.dumps(
            {**payload, "repository": {"full_name": "demo/review", "html_url": "https://github.com/demo/review"}}
        ).encode()
        wrong_digest = hmac.new(b"test-webhook-secret", wrong_body, hashlib.sha256).hexdigest()
        wrong = client.post(
            "/webhook/github", content=wrong_body, headers={**headers, "X-Hub-Signature-256": f"sha256={wrong_digest}"}
        )
        assert wrong.status_code == 403
        events = get_database(settings.sqlite_path).list_events()
        assert [(event.delivery_id, event.platform, event.event_type) for event in events] == [
            ("github-id", "forgejo", "issues"),
        ]


def test_forgejo_actions_delivery_preserves_release_policy(manifest: Path) -> None:
    settings = load_settings(manifest)
    repository = {
        "full_name": "demo/review",
        "html_url": "https://forge.example/git/demo/review",
        "default_branch": "main",
    }
    run = {
        "id": 22,
        "status": "failure",
        "workflow_id": "publish.yml",
        "prettyref": "refs/heads/main",
        "commit_sha": "a" * 40,
        "repository": repository,
        "event_payload": json.dumps({"head_commit": {"message": "ship: 1.2.3"}}),
    }
    with TestClient(create_app(settings, pool_factory=PausedPoolFactory())) as client:
        raw = json.dumps({"action": "failure", "run": run}).encode()
        digest = hmac.new(b"test-webhook-secret", raw, hashlib.sha256).hexdigest()
        result = client.post(
            "/webhook/github",
            content=raw,
            headers={
                "X-Forgejo-Delivery": "native-action",
                "X-Gitea-Delivery": "native-action",
                "X-GitHub-Delivery": "native-action",
                "X-Hub-Signature-256": f"sha256={digest}",
                "X-Forgejo-Event": "action_run",
                "X-GitHub-Event": "action_run",
                "X-Forgejo-Event-Type": "action_run_failure",
            },
        )
        assert result.json()["state"] == "queued"
        row = get_database(settings.sqlite_path).get_event("native-action")
        assert row is not None and row.platform == "forgejo" and row.issue_key == "demo/review#release"
        verdict = row.payload["workflow_run"]
        assert (verdict["name"], verdict["head_sha"], verdict["conclusion"]) == ("publish.yml", "a" * 40, "failure")
        run["event_payload"] = json.dumps({"head_commit": {"message": "documentation only"}})
        result = _post_hook(
            client, "Forgejo", "non-release-action", "action_run_failure", {"action": "failure", "run": run}
        )
        assert result.json()["state"] == "skipped"


def test_standalone_forgejo_review_and_legacy_platform_row(env: dict[str, str], tmp_path: Path) -> None:
    manifest_path = tmp_path / "standalone.toml"
    manifest_path.write_text(
        '[github]\nplatform = "forgejo"\napi_url = "https://forge.example/api/v1"\n'
        'web_url = "https://forge.example"\n[repos."octo/widget"]\nmaintainers = ["owner"]\n',
        encoding="utf-8",
    )
    settings = load_settings(manifest_path)
    settings.replay_token = SecretStr("test-replay-token")
    # Simulate the deployed schema, which already had a non-null platform column.
    with sqlite3.connect(settings.sqlite_path) as sql:
        sql.executescript("""
        CREATE TABLE events (delivery_id TEXT PRIMARY KEY, event_type TEXT, repo TEXT, issue_key TEXT,
            payload_json TEXT, received_at TEXT, state TEXT, attempts INTEGER DEFAULT 0, last_error TEXT,
            started_at TEXT, finished_at TEXT, platform TEXT NOT NULL DEFAULT 'github');
        INSERT INTO events (delivery_id, event_type, repo, issue_key, payload_json, received_at, state, platform)
        VALUES ('legacy-review', 'pull_request_comment', 'octo/widget', 'octo/widget#3', '{}', '2026-01-01', 'failed', 'forgejo');
        """)
    repo = {"full_name": "octo/widget"}
    pr = {"number": 3, "user": {"login": "robomp-bot"}}
    with TestClient(
        create_app(
            settings.model_copy(update={"replay_token": SecretStr("test-replay-token")}),
            pool_factory=PausedPoolFactory(),
        ),
        headers={"X-Robomp-Replay-Token": "test-replay-token"},
    ) as client:
        payload = {
            "action": "reviewed",
            "repository": repo,
            "pull_request": pr,
            "sender": {"login": "owner"},
            "review": {"id": 31, "content": "@robomp-bot update the tests"},
        }
        assert _post_hook(client, "Forgejo", "native-verdict", "pull_request_rejected", payload).status_code == 202
        storage = get_database(settings.sqlite_path)
        row = storage.get_event("native-verdict")
        assert row is not None and row.platform == "forgejo" and row.state == "queued"
        assert row.event_type == "pull_request_review_comment" and row.payload["comment"]["id"] == 31
        assert row.payload["_robomp_directive"]["body"] == "update the tests"
        edited = {
            "action": "edited",
            "repository": repo,
            "pull_request": pr,
            "comment": {"id": 47, "body": "Also check the boundary case", "user": {"login": "owner"}},
        }
        response = _post_hook(client, "Gitea", "native-review-edit", "pull_request_comment", edited)
        assert response.json()["state"] == "queued"
        edit_row = storage.get_event("native-review-edit")
        assert edit_row is not None and edit_row.event_type == "pull_request_review_comment"
        assert edit_row.payload["comment"]["body"] == "Also check the boundary case"
        inline_only = {
            "action": "reviewed",
            "repository": repo,
            "pull_request": pr,
            "sender": {"login": "reader"},
            "review": {"type": "pull_request_review_comment", "content": ""},
        }
        assert (
            _post_hook(client, "Forgejo", "untrusted-review", "pull_request_comment", inline_only).json()["state"]
            == "skipped"
        )
        inline_only["sender"] = {"login": "owner"}
        response = _post_hook(client, "Forgejo", "inline-only", "pull_request_comment", inline_only)
        assert response.json()["state"] == "queued"
        inline_row = storage.get_event("inline-only")
        assert inline_row is not None and inline_row.event_type == "pull_request_review_comment"
        assert inline_row.payload["comment"]["id"] is None and inline_row.payload["comment"]["user"]["login"] == "owner"
        assert inline_row.payload["_robomp_speaker"]["role"] == "maintainer"
        assert client.post("/replay", params={"delivery_id": "legacy-review"}).status_code == 200
        legacy = storage.claim_next_event()
        assert legacy is not None and legacy.delivery_id == "legacy-review" and legacy.platform == "forgejo"
        plain = {
            "action": "created",
            "repository": repo,
            "pull_request": pr,
            "is_pull": True,
            "issue": {"number": 3, "pull_request": None, "user": pr["user"]},
            "comment": {"id": 32, "body": "@robomp-bot also check docs", "user": {"login": "owner"}},
        }
        assert _post_hook(client, "Gitea", "conversation", "pull_request_comment", plain).json()["state"] == "queued"
        row = storage.get_event("conversation")
        assert row is not None and row.event_type == "issue_comment" and row.payload["issue"]["pull_request"]
        plain.pop("pull_request")
        plain["comment"] = {"id": 33, "body": "Check another case", "user": {"login": "owner"}}
        response = _post_hook(client, "Forgejo", "conversation-issue-only", "issue_comment", plain)
        assert response.json()["state"] == "queued"
        row = storage.get_event("conversation-issue-only")
        assert row is not None and row.event_type == "issue_comment"
        assert row.payload["issue"]["pull_request"] is not None


async def test_mixed_proxy_selects_allowed_repo_rest_and_git(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(manifest)
    assert parse_issue_ref("https://forge.example/git/demo/review/issues/1", settings=settings) == ("demo/review", 1)
    with pytest.raises(InvalidIssueRef):
        parse_issue_ref("https://github.com/demo/review/issues/1", settings=settings)
    monkeypatch.setenv("GITHUB_TOKEN", "github-pat-test")
    monkeypatch.setenv("FORGEJO_TOKEN", "forgejo-pat-test")
    with pytest.raises(ValidationError, match="FORGEJO_TOKEN belongs to gh-proxy") as exc:
        load_settings(manifest)
    assert "forgejo-pat-test" not in str(exc.value)
    cfg = load_proxy_settings(manifest)
    cfg.ensure_paths()
    app = create_proxy_app(cfg)
    calls: list[tuple[str, str, str]] = []
    clones: list[dict[str, Any]] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.host, req.url.path, req.headers["Authorization"]))
        if req.url.path.endswith("/user"):
            return httpx.Response(200, json={"login": "forge-bot" if req.url.host == "forge.example" else "hub-bot"})
        if req.url.path.endswith("/issues/comments/71"):
            return httpx.Response(200, json={"id": 71, "body": "Latest discussion", "user": {"login": "reader"}})
        if req.url.path.endswith("/reviews/8"):
            return httpx.Response(200, json={"id": 8, "user": {"login": "reviewer"}, "comments_count": 1})
        if req.url.path.endswith("/reviews/8/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 82,
                        "body": "Fix the boundary",
                        "path": "src/demo.py",
                        "position": 9,
                        "user": {"login": "reviewer"},
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unrouted path"})

    def clone(_target: Path, **kwargs: Any) -> None:
        clones.append(kwargs)

    pushes: list[tuple[Path, dict[str, Any]]] = []
    origins = ["https://forge.example/git/demo/review.git"]
    monkeypatch.setattr("robomp.proxy.server.git_clone", clone)
    monkeypatch.setattr("robomp.proxy.server._read_remote_urls", lambda _pool, *, push: origins if push else [])
    monkeypatch.setattr("robomp.proxy.server.push_staged", lambda pool, *_, **kw: pushes.append((pool, kw)))
    transport = httpx.ASGITransport(app=app)
    key = cfg.gh_proxy_hmac_key.get_secret_value()
    client = GitHubProxyClient(base_url="http://proxy.invalid", hmac_key=key, transport=transport)
    async with app.router.lifespan_context(app):
        mock = httpx.MockTransport(upstream)
        app.state.github._transport = mock
        app.state.forgejo._transport = mock
        assert await client.get_authenticated_login("octo/widget") == "hub-bot"
        assert await client.get_authenticated_login("DEMO/review") == "forge-bot"
        with pytest.raises(GitHubError) as wrong:
            await client.get_authenticated_login("unknown/project")
        assert wrong.value.status == 403
        comment = await client.get_issue_comment("demo/review", 71)
        assert (comment.id, comment.body, comment.author) == (71, "Latest discussion", "reader")
        item = await client.get_review_feedback("demo/review", 4, review_id=8, author="reviewer", body="")
        assert item is not None and (item.body, item.path, item.line) == ("Fix the boundary", "src/demo.py", 9)
        target = "/gh/v1/git/clone"
        async with httpx.AsyncClient(transport=transport, base_url="http://proxy.invalid") as raw:
            for repo, url, want in (
                ("demo/review", "https://github.com/demo/review.git", 400),
                ("octo/widget", "https://forge.example/git/octo/widget.git", 400),
                ("demo/review", "https://forge.example/git/demo/review.git", 200),
                ("octo/widget", "https://github.com/octo/widget.git", 200),
            ):
                body = json.dumps(
                    {"repo": repo, "clone_url": url, "default_branch": "main", "platform": "github"}
                ).encode()
                ts, sig = sign(method="POST", path=target, body=body, key=key.encode())
                response = await raw.post(target, content=body, headers={HEADER_TIMESTAMP: ts, HEADER_SIGNATURE: sig})
                assert response.status_code == want, response.text
                assert "pat-test" not in response.text
            for branch, urls, want in (
                ("main", origins[:], 403),
                ("farm/fix", ["https://github.com/demo/review.git"], 400),
                ("farm/fix", ["https://forge.example/git/other/repo.git"], 400),
                ("farm/fix", ["https://forge.example/git/demo/review.git"], 200),
            ):
                origins[:] = urls
                target = "/gh/v1/git/push"
                data = json.dumps({"repo": "demo/review", "branch": branch, "head": "b" * 40, "lease": ""}).encode()
                ts, sig = sign(method="POST", path=target, body=data, key=key.encode())
                response = await raw.post(target, content=data, headers={HEADER_TIMESTAMP: ts, HEADER_SIGNATURE: sig})
                assert response.status_code == want, response.text
    assert calls == [
        ("api.github.com", "/user", "Bearer github-pat-test"),
        ("forge.example", "/git/api/v1/user", "token forgejo-pat-test"),
        ("forge.example", "/git/api/v1/repos/demo/review/issues/comments/71", "token forgejo-pat-test"),
        ("forge.example", "/git/api/v1/repos/demo/review/pulls/4/reviews/8", "token forgejo-pat-test"),
        ("forge.example", "/git/api/v1/repos/demo/review/pulls/4/reviews/8/comments", "token forgejo-pat-test"),
    ]
    assert [(c["auth_url"], c["token"], c["git_auth_username"]) for c in clones] == [
        ("https://forge.example/git/demo/review.git", "forgejo-pat-test", "git"),
        ("https://github.com/octo/widget.git", "github-pat-test", None),
    ]
    assert pushes == [
        (
            cfg.workspace_root.absolute() / "_pool" / "demo__review",
            {
                "remote_url": "https://forge.example/git/demo/review.git",
                "auth_url": "https://forge.example/git/demo/review.git",
                "token": "forgejo-pat-test",
                "git_auth_username": "git",
            },
        )
    ]


async def test_forgejo_webhook_create_and_console_accept_native_events_array() -> None:
    url = "https://bot.example/webhook/github"
    expanded = [
        "issues",
        "issue_comment",
        "pull_request",
        "pull_request_comment",
        "pull_request_sync",
        "pull_request_review_approved",
        "pull_request_review_rejected",
        "pull_request_review_comment",
        "action_run_failure",
        "action_run_success",
    ]
    listed: list[dict[str, Any]] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/v1/repos/demo/review/hooks"
        if req.method == "GET":
            return httpx.Response(200, json=listed)
        assert req.method == "POST"
        body = json.loads(req.content)
        assert body["type"] == "gitea" and body["config"] == {
            "url": url,
            "content_type": "json",
            "secret": "test-secret",
        }
        # Forgejo accepts the review group and *_only filters on write, but
        # EventsArray reports the expanded hook types when read back.
        assert set(body["events"]) == {
            "issues_only",
            "issue_comment",
            "pull_request_only",
            "pull_request_comment",
            "pull_request_sync",
            "pull_request_review",
            "action_run_failure",
            "action_run_success",
        }
        hook = {"id": 37, "events": expanded.copy(), "active": True, "config": {"url": url}}
        listed.append(hook)
        return httpx.Response(201, json=hook)

    api = GitHubClient(
        "test",
        base_url="https://forge.example/api/v1",
        platform="forgejo",
        webhook_secret="test-secret",
        transport=httpx.MockTransport(upstream),
    )
    await api.ensure_webhook("demo/review", url=url)
    checked = await _webhook_check(api, "demo/review", url, can_admin=True, platform="forgejo")
    assert checked["status"] == "ok"
    listed[0]["events"].remove("pull_request_review_rejected")
    checked = await _webhook_check(api, "demo/review", url, can_admin=True, platform="forgejo")
    assert checked["status"] == "fail"
    assert checked["detail"] == "missing events: pull_request_review_rejected"


@pytest.mark.parametrize(("variant", "count", "last_page"), [("paged", 58, 2), ("bulk", 58, 1), ("bulk", 50, 2)])
async def test_forgejo_thread_preserves_all_comments_in_page_and_review_order(
    variant: str, count: int, last_page: int
) -> None:
    paths: dict[str, list[int]] = {}
    review_path = "/pulls/7/reviews"
    comments_path = "/issues/7/comments"

    def upstream(req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api/v1/repos/demo/review")
        size = int(req.url.params.get("limit", "30"))
        page = int(req.url.params.get("page", "1"))
        paths.setdefault(path, []).append(page)
        if path == review_path:
            return httpx.Response(200, json=[{"id": 4, "comments_count": count}, {"id": 3, "comments_count": 1}])
        if path == f"{review_path}/3/comments":
            return httpx.Response(200, json=[{"id": 501, "position": 1, "path": "other.py", "body": "Second review"}])
        assert path in {comments_path, f"{review_path}/4/comments"}
        if variant == "bulk":
            start, end = 1, count
        else:
            # An overlap can occur when a comment arrives during paging.
            start, end = max(1, (page - 1) * size), min(page * size, count)
        items = [{"id": n, "body": f"Comment {n}", "path": "demo.py", "position": n} for n in range(start, end + 1)]
        return httpx.Response(200, json=items)

    api = GitHubClient(
        "test", base_url="https://forge.example/api/v1", platform="forgejo", transport=httpx.MockTransport(upstream)
    )
    comments = await api.list_comments("demo/review", 7)
    review_comments = await api.list_review_comments("demo/review", 7)
    assert [item.id for item in comments] == list(range(1, count + 1))
    assert [(item.id, item.line) for item in review_comments] == [(i, i) for i in range(1, count + 1)] + [(501, 1)]
    assert paths[comments_path] == list(range(1, last_page + 1))
    assert paths[f"{review_path}/4/comments"] == paths[comments_path]


async def test_forgejo_search_paginates_and_review_walk_keeps_inline_comments() -> None:
    requests: list[tuple[str, str]] = []

    def upstream(req: httpx.Request) -> httpx.Response:
        page = req.url.params.get("page", "")
        requests.append((req.url.path, page))
        if req.url.path.endswith("/issues"):
            assert req.url.params["limit"] == "50"
            assert req.url.params["q"] == "resize"
            assert req.url.params["type"] == "issues"
            if page == "1":
                return httpx.Response(
                    200, json=[{"number": n, "title": "resize", "pull_request": None} for n in range(1, 51)]
                )
            return httpx.Response(
                200, json=[{"number": 51, "title": "resize", "body": "crashes", "pull_request": None}]
            )
        if req.url.path.endswith("/reviews"):
            return httpx.Response(
                200,
                json=[
                    {"id": 10, "user": {"login": "reviewer"}, "body": "Other review", "comments_count": 0},
                    {"id": 9, "user": {"login": "reviewer"}, "comments_count": 1},
                ],
            )
        if req.url.path.endswith("/reviews/9/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 93,
                        "user": {"login": "reviewer"},
                        "body": "Please fix",
                        "path": "demo.py",
                        "original_position": 3,
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unrouted path"})

    api = GitHubClient(
        "test", base_url="https://forge.example/api/v1", platform="forgejo", transport=httpx.MockTransport(upstream)
    )
    found = await api.search_issues("demo/review", "resize crashes is:issue")
    assert [(item.number, item.is_pull_request) for item in found] == [(51, False)]
    feedback = await api.get_review_feedback("demo/review", 4, review_id=None, author="reviewer", body="")
    assert feedback is not None and (feedback.id, feedback.path, feedback.line) == (93, "demo.py", 3)
    inline = await api.list_review_comments("demo/review", 4)
    assert inline == [feedback]
    assert await api.get_review_feedback("demo/review", 4, review_id=9, author="reviewer", body="") == feedback
    assert requests[0][1] == "1" and requests[1][1] == "2"


async def test_forgejo_labels_and_actions_use_native_api_shapes() -> None:
    labels = {"bug": 17}

    def upstream(req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api/v1/repos/demo/review")
        if path == "/labels":
            if req.method == "GET":
                return httpx.Response(200, json=[{"name": name, "id": id_} for name, id_ in labels.items()])
            label = json.loads(req.content)["name"]
            labels[label] = 23
            return httpx.Response(201, json={"name": label, "id": 23})
        if path == "/issues/7/labels":
            if req.method == "POST":
                picked = json.loads(req.content)["labels"]
            else:
                picked = labels
            return httpx.Response(200, json=[{"name": name, "id": labels[name]} for name in picked])
        if path == "/issues/7/labels/23" and req.method == "DELETE":
            del labels["urgent"]
            return httpx.Response(204)
        if path == "/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {"id": 22, "commit_sha": "commit", "status": "failure", "workflow_id": "publish.yml"},
                        {"id": 23, "commit_sha": "other", "status": "success", "workflow_id": "elsewhere.yml"},
                    ]
                },
            )
        if path == "/actions/runs/22/jobs":
            return httpx.Response(200, json=[{"id": 37, "name": "publish", "run_id": 22, "status": "failure"}])
        return httpx.Response(404, json={"message": "unrouted path"})

    api = GitHubClient(
        "test", base_url="https://forge.example/api/v1", platform="forgejo", transport=httpx.MockTransport(upstream)
    )
    assert await api.add_issue_labels("demo/review", 7, ["bug", "urgent"]) == ("bug", "urgent")
    await api.remove_issue_label("demo/review", 7, "urgent")
    assert labels == {"bug": 17}
    runs = await api.list_workflow_runs("demo/review", head_sha="commit")
    assert [(run.id, run.status, run.conclusion) for run in runs] == [(22, "completed", "failure")]
    jobs = await api.list_workflow_jobs("demo/review", 22)
    assert [(job.id, job.status, job.conclusion) for job in jobs] == [(37, "completed", "failure")]
