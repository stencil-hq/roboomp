"""End-to-end coverage for the FastAPI surface (dashboard + JSON APIs)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from robomp import github_events
from robomp.artifact_cache import ArtifactCache
from robomp.config import Settings, load_settings, reset_settings_cache
from robomp.db import Database, close_database, get_database, issue_key
from robomp.github_client import GitHubClient
from robomp.manual_triage import InvalidIssueRef, ManualTriageTimeout, await_terminal_state, parse_issue_ref
from robomp.queue import WorkerPool
from robomp.repo_config import ArtifactCacheSpec
from robomp.sandbox import LocalGitTransport
from robomp.server import _build_github_and_transport, create_app
from tests.paused_pool import PausedPoolFactory


def _create_app(settings: Settings | None = None) -> FastAPI:
    return create_app(settings, pool_factory=PausedPoolFactory())


def test_create_app_runs_injected_pool_lifecycle(settings: Settings) -> None:
    factory = PausedPoolFactory()
    app = create_app(settings, pool_factory=factory)

    with TestClient(app):
        assert len(factory.pools) == 1
        pool = factory.pools[0]
        assert pool.started is True
        assert pool.stopped is False

    close_database()
    assert pool.stopped is True


def test_create_app_runs_the_default_worker_pool(settings: Settings) -> None:
    # Every other app test injects a paused pool; this one keeps create_app's
    # default factory, so the real WorkerPool starts and stops in the app's
    # lifespan. No event is seeded, so the pool's dispatch loop has nothing to
    # claim and cannot race the test.
    app = create_app(settings)

    with TestClient(app) as client:
        pool = app.state.bag["pool"]
        assert isinstance(pool, WorkerPool)
        dispatch = [task for task in pool._workers if task.get_name() == "robomp-dispatch"]
        assert len(dispatch) == 1, "the lifespan did not start the pool"
        assert not dispatch[0].done()
        assert client.get("/readyz").json() == {"status": "ready"}

    close_database()
    assert pool._stop.is_set(), "the lifespan did not stop the pool"
    assert pool._workers == []
    assert dispatch[0].done()


def test_create_app_skips_artifact_cache_without_specs(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Settings, "all_artifact_cache_specs", lambda self: ())
    app = _create_app(settings)

    with TestClient(app):
        assert app.state.bag["artifact_cache"] is None
        assert app.state.bag["sandbox"].artifact_cache is None

    close_database()


def test_create_app_builds_artifact_cache_and_survives_bad_seed(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    seeded = ArtifactCacheSpec(
        name="natives", key_paths=("crates",), output_dir="out", seed_dir=seed_dir, required_files=("out.bin",)
    )
    missing = ArtifactCacheSpec(
        name="other", key_paths=("src",), output_dir="dist", seed_dir=tmp_path / "absent", required_files=("out.bin",)
    )
    monkeypatch.setattr(Settings, "all_artifact_cache_specs", lambda self: (seeded, missing))
    settings.artifact_cache_root = tmp_path / "artifact-cache"
    seed_calls: list[tuple[str, Path]] = []

    def broken_seed(self: ArtifactCache, spec: ArtifactCacheSpec, seed: Path, *, target: str | None = None) -> None:
        del self, target
        seed_calls.append((spec.name, seed))
        raise OSError("malformed seed")

    monkeypatch.setattr(ArtifactCache, "import_image_seed", broken_seed)
    app = _create_app(settings)

    with TestClient(app):
        cache = app.state.bag["artifact_cache"]
        assert isinstance(cache, ArtifactCache)
        assert app.state.bag["sandbox"].artifact_cache is cache

    close_database()
    assert seed_calls == [("natives", seed_dir)]


def test_build_github_and_transport_direct_mode(
    proxy_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ROBOMP_GITHUB_MODE", "direct")
    monkeypatch.setenv("ROBOMP_FORGE_API_URL", "https://git.corp.internal/api/v1")
    monkeypatch.setenv("ROBOMP_FORGE_PLATFORM", "forgejo")
    cfg = Settings()  # type: ignore[call-arg]

    with caplog.at_level("WARNING", logger="robomp.server"):
        github, transport = _build_github_and_transport(cfg)

    assert isinstance(github, GitHubClient)
    assert isinstance(transport, LocalGitTransport)
    assert github.base_url == "https://git.corp.internal/api/v1"
    assert any("direct-PAT mode" in record.getMessage() for record in caplog.records)


def test_build_github_and_transport_proxy_mode_refuses_pat(settings: Settings) -> None:
    cfg = settings.model_copy(
        update={"github_mode": "proxy", "github_token": SecretStr("ghp_leaked_into_orchestrator")}
    )
    with pytest.raises(SystemExit, match="GITHUB_TOKEN"):
        _build_github_and_transport(cfg)


def test_index_serves_dashboard_html(settings: Settings) -> None:
    app = _create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    # Stable anchors only. The Vite bundle hashes its asset filenames on every
    # build, but the structural skeleton (title, mount node, config script)
    # has to stay intact for the SPA to bootstrap.
    assert "<title>roboomp</title>" in resp.text
    assert 'id="app"' in resp.text
    assert 'id="robomp-config"' in resp.text
    # The sentinel must have been substituted — neither the literal sentinel
    # nor an empty script body is acceptable.
    assert "__ROBOMP_CONFIG__" not in resp.text


def test_index_never_embeds_the_replay_token(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", "secret-token-7")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    app = _create_app(cfg)
    try:
        with TestClient(app) as client:
            resp = client.get("/")
        assert resp.status_code == 200
        # Agents on the host can fetch the page: the token must never be in it.
        assert "secret-token-7" not in resp.text
    finally:
        close_database()


def test_releases_endpoint_returns_recent_release_state(settings: Settings) -> None:
    settings.replay_token = SecretStr("legacy-token")
    app = _create_app(settings)
    with TestClient(app, headers={"X-Robomp-Replay-Token": "legacy-token"}) as client:
        db = get_database(settings.sqlite_path)
        row = db.upsert_release(
            repo="octo/widget",
            tag="v2.0.0",
            version="2.0.0",
            current_sha="b" * 40,
            session_dir="/tmp/release-v2",
        )
        db.set_release_state(row.key, "failed", error="CI green but GitHub Release missing/draft")
        updated_row = db.get_release(row.key)
        assert updated_row is not None
        resp = client.get("/releases?limit=1")
    close_database()

    assert resp.status_code == 200
    assert resp.json() == {
        "releases": [
            {
                "key": "octo/widget#v2.0.0",
                "repo": "octo/widget",
                "tag": "v2.0.0",
                "version": "2.0.0",
                "state": "failed",
                "current_sha": "b" * 40,
                "last_failed_sha": None,
                "rounds": 0,
                "last_error": "CI green but GitHub Release missing/draft",
                "session_dir": "/tmp/release-v2",
                "created_at": updated_row.created_at,
                "updated_at": updated_row.updated_at,
            }
        ]
    }


# ---------- manual_triage helpers ----------


def test_parse_issue_ref_accepts_owner_repo_hash_number() -> None:
    assert parse_issue_ref("octo/widget#42") == ("octo/widget", 42)
    assert parse_issue_ref("  octo/widget#42  ") == ("octo/widget", 42)


def test_parse_issue_ref_accepts_github_issue_urls() -> None:
    cases = (
        "https://github.com/can1357/oh-my-pi/issues/1348",
        "http://github.com/can1357/oh-my-pi/issues/1348",
        "github.com/can1357/oh-my-pi/issues/1348",
        "https://www.github.com/can1357/oh-my-pi/issues/1348",
        "https://github.com/can1357/oh-my-pi/issues/1348/",
        "https://github.com/can1357/oh-my-pi/issues/1348?foo=bar",
        "https://github.com/can1357/oh-my-pi/issues/1348#issuecomment-99",
        "  https://github.com/can1357/oh-my-pi/issues/1348  ",
    )
    for case in cases:
        assert parse_issue_ref(case) == ("can1357/oh-my-pi", 1348), case


def test_parse_issue_ref_rejects_garbage() -> None:
    for bad in (
        "widget#1",
        "octo/widget",
        "octo/widget#abc",
        "octo widget#1",
        "",
        "https://github.com/octo/widget/pull/1",
        "https://github.com/octo/widget/issues/",
        "https://gitlab.com/octo/widget/issues/1",
    ):
        with pytest.raises(InvalidIssueRef):
            parse_issue_ref(bad)


@pytest.mark.asyncio
async def test_await_terminal_state_times_out_with_current_state(db: Database) -> None:
    db.record_event(
        delivery_id="d-wait",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 42),
        payload={"action": "opened"},
    )

    with pytest.raises(ManualTriageTimeout) as excinfo:
        await await_terminal_state(db, "d-wait", poll_interval=0.001, timeout=0.001)

    assert excinfo.value.delivery_id == "d-wait"
    assert excinfo.value.state == "queued"


# -------- /webhook/github rate-limiting --------------------------------


def _signed_headers(secret: str, body: bytes, *, event: str, delivery: str) -> dict[str, str]:
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": f"sha256={sig}",
        "Content-Type": "application/json",
    }


def _post_issue_opened(
    client: TestClient,
    *,
    delivery: str,
    user: str,
    number: int,
    association: str = "NONE",
    secret: str = "test-webhook-secret",
):
    payload = {
        "action": "opened",
        "issue": {
            "number": number,
            "user": {"login": user},
            "author_association": association,
        },
        "repository": {"full_name": "octo/widget"},
    }
    body = json.dumps(payload).encode()
    return client.post(
        "/webhook/github",
        content=body,
        headers=_signed_headers(secret, body, event="issues", delivery=delivery),
    )


def test_webhook_routes_with_per_repo_profile_from_robomp_toml(
    env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "robomp.toml"
    config_path.write_text(
        """
[profiles.release-bot.release]
enabled = true
commit_prefix = "release: "

[profiles.release-bot.pr_review]
enabled = false
skip_bots = ["renovate[bot]"]

[repos."octo/widget"]
profile = "release-bot"

[repos."octo/plain"]
""",
        encoding="utf-8",
    )
    cfg = load_settings(config_path)
    cfg.ensure_paths()

    captured: dict[str, dict[str, object]] = {}
    real_route = github_events.route

    def spy(event_type: str, payload: dict[str, object], **kwargs: object) -> github_events.RouteDecision:
        captured[str(payload["repository"]["full_name"])] = kwargs  # type: ignore[index]
        return real_route(event_type, payload, **kwargs)

    monkeypatch.setattr(github_events, "route", spy)
    app = _create_app(cfg)
    with TestClient(app) as client:
        for n, repo in enumerate(("octo/widget", "octo/plain"), start=1):
            body = json.dumps(
                {
                    "action": "opened",
                    "issue": {"number": n, "user": {"login": "alice"}, "author_association": "NONE"},
                    "repository": {"full_name": repo},
                }
            ).encode()
            resp = client.post(
                "/webhook/github",
                content=body,
                headers=_signed_headers("test-webhook-secret", body, event="issues", delivery=f"d-profile-{n}"),
            )
            assert resp.status_code == 202, resp.text

    widget = captured["octo/widget"]
    assert widget["release_sentinel_enabled"] is True
    assert widget["release_commit_prefix"] == "release: "
    assert widget["pr_review_enabled"] is False
    assert widget["pr_review_skip_bots"] == frozenset({"renovate"})
    plain = captured["octo/plain"]
    assert plain["release_sentinel_enabled"] is False
    assert plain["pr_review_enabled"] is True


def _post_pr_issue_comment(
    client: TestClient,
    *,
    delivery: str,
    user: str,
    pr_number: int,
    association: str = "NONE",
    secret: str = "test-webhook-secret",
):
    payload = {
        "action": "created",
        "comment": {
            "user": {"login": user},
            "author_association": association,
            "body": "follow-up",
        },
        "issue": {
            "number": pr_number,
            "pull_request": {"url": f"https://api.github.com/repos/octo/widget/pulls/{pr_number}"},
        },
        "repository": {"full_name": "octo/widget"},
    }
    body = json.dumps(payload).encode()
    return client.post(
        "/webhook/github",
        content=body,
        headers=_signed_headers(secret, body, event="issue_comment", delivery=delivery),
    )


@pytest.fixture
def rate_limited_settings(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> Settings:
    monkeypatch.setenv("ROBOMP_RATE_LIMIT_DEFAULT", "2")
    monkeypatch.setenv("ROBOMP_RATE_LIMIT_CONTRIBUTOR", "4")
    monkeypatch.setenv("ROBOMP_RATE_LIMIT_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("ROBOMP_RATE_LIMIT_UNLIMITED", "can1357")
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    return cfg


def test_webhook_rate_limits_unknown_submitter_at_default_cap(rate_limited_settings: Settings) -> None:
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        # Default cap is 2 → first two queued, third throttled.
        states = []
        for i in range(3):
            resp = _post_issue_opened(
                client,
                delivery=f"d-{i}",
                user="stranger",
                number=100 + i,
                association="NONE",
            )
            assert resp.status_code == 202
            states.append(resp.json()["state"])
    close_database()
    assert states == ["queued", "queued", "skipped"]


def test_webhook_incoming_pr_comment_without_directive_skips_without_counting_budget(
    rate_limited_settings: Settings,
) -> None:
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        skipped = _post_pr_issue_comment(
            client,
            delivery="pr-unmapped",
            user="stranger",
            pr_number=900,
            association="NONE",
        )
        assert skipped.status_code == 202
        assert skipped.json()["state"] == "skipped"

        states = []
        for i in range(3):
            resp = _post_issue_opened(
                client,
                delivery=f"real-{i}",
                user="stranger",
                number=100 + i,
                association="NONE",
            )
            assert resp.status_code == 202
            states.append(resp.json()["state"])

        db = get_database(rate_limited_settings.sqlite_path)
        unmapped = db.get_event("pr-unmapped")
    close_database()

    assert unmapped is not None
    assert unmapped.issue_key == "octo/widget#900"
    assert "incoming PR comments ignored" in (unmapped.last_error or "")
    assert states == ["queued", "queued", "skipped"]


def test_webhook_delivery_populates_issue_index(settings: Settings) -> None:
    """Every issue-carrying delivery upserts the local search index — including
    ones the router skips (here: a conversation comment on an incoming PR)."""
    app = _create_app(settings)
    with TestClient(app) as client:
        payload = {
            "action": "opened",
            "issue": {
                "number": 501,
                "title": "grep misses colon filenames",
                "body": "read tool peels the selector suffix",
                "state": "open",
                "user": {"login": "alice"},
                "author_association": "NONE",
            },
            "repository": {"full_name": "octo/widget"},
        }
        body = json.dumps(payload).encode()
        resp = client.post(
            "/webhook/github",
            content=body,
            headers=_signed_headers("test-webhook-secret", body, event="issues", delivery="idx-1"),
        )
        assert resp.status_code == 202

        skipped = _post_pr_issue_comment(client, delivery="idx-2", user="stranger", pr_number=502)
        assert skipped.json()["state"] == "skipped"

        db = get_database(settings.sqlite_path)
        by_body = db.search_issue_index("octo/widget", keywords=("selector", "suffix"))
        pr_row = db.search_issue_index("octo/widget", is_pr=True)
    close_database()
    assert [e.number for e in by_body] == [501]
    assert [e.number for e in pr_row] == [502]


def test_webhook_acknowledges_accepted_deliveries_on_arrival(settings: Settings) -> None:
    app = _create_app(settings)

    def post(delivery: str, event: str, payload: dict[str, object]) -> None:
        body = json.dumps({**payload, "repository": {"full_name": "octo/widget"}}).encode()
        resp = client.post(
            "/webhook/github",
            content=body,
            headers=_signed_headers("test-webhook-secret", body, event=event, delivery=delivery),
        )
        assert resp.status_code == 202, resp.text

    opened = {"action": "opened", "issue": {"number": 7, "user": {"login": "alice"}, "author_association": "NONE"}}
    with TestClient(app) as client:
        post("ack-1", "issues", opened)
        post("ack-1", "issues", opened)  # GitHub redelivery: already queued
        post(
            "ack-2",
            "issue_comment",
            {
                "action": "created",
                "issue": {"number": 8, "user": {"login": "bob"}},
                "comment": {"id": 801, "body": "me too", "user": {"login": "bob"}, "author_association": "NONE"},
            },
        )
        acks = app.state.bag["pool"].acks
    close_database()

    # The comment lands on an issue robomp never triaged, so its handler drops it: no 👀.
    assert acks == [("octo/widget", "issue", 7)]


def test_webhook_contributor_gets_higher_cap(rate_limited_settings: Settings) -> None:
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        # Default cap (2) would block at i=2; CONTRIBUTOR cap (4) allows it.
        for i in range(4):
            resp = _post_issue_opened(
                client,
                delivery=f"c-{i}",
                user="bob",
                number=200 + i,
                association="CONTRIBUTOR",
            )
            assert resp.status_code == 202
            assert resp.json()["state"] == "queued", i
        resp = _post_issue_opened(
            client,
            delivery="c-x",
            user="bob",
            number=299,
            association="CONTRIBUTOR",
        )
        assert resp.json()["state"] == "skipped"
    close_database()


def test_webhook_owner_association_bypasses_limit(rate_limited_settings: Settings) -> None:
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        for i in range(5):  # well over default cap
            resp = _post_issue_opened(
                client,
                delivery=f"o-{i}",
                user="acme-staff",
                number=300 + i,
                association="OWNER",
            )
            assert resp.json()["state"] == "queued", i
    close_database()


def test_webhook_unlimited_allowlist_bypasses_limit(rate_limited_settings: Settings) -> None:
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        # NONE association would normally cap at 2, but `can1357` is whitelisted.
        for i in range(5):
            resp = _post_issue_opened(
                client,
                delivery=f"u-{i}",
                user="can1357",
                number=400 + i,
                association="NONE",
            )
            assert resp.json()["state"] == "queued", i
    close_database()


def test_webhook_rate_limit_per_user_is_independent(rate_limited_settings: Settings) -> None:
    """One user's cap doesn't drain another user's budget."""
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        # alice exhausts default cap.
        for i in range(2):
            assert (
                _post_issue_opened(
                    client,
                    delivery=f"a-{i}",
                    user="alice",
                    number=500 + i,
                    association="NONE",
                ).json()["state"]
                == "queued"
            )
        # alice's next attempt is skipped.
        assert (
            _post_issue_opened(
                client,
                delivery="a-x",
                user="alice",
                number=599,
                association="NONE",
            ).json()["state"]
            == "skipped"
        )
        # bob is untouched.
        for i in range(2):
            assert (
                _post_issue_opened(
                    client,
                    delivery=f"b-{i}",
                    user="bob",
                    number=600 + i,
                    association="NONE",
                ).json()["state"]
                == "queued"
            )
    close_database()


def test_webhook_rate_limited_event_records_reason(rate_limited_settings: Settings) -> None:
    """Throttled events must surface a useful reason on the dashboard feed."""
    app = _create_app(rate_limited_settings)
    with TestClient(app) as client:
        for i in range(3):
            _post_issue_opened(
                client,
                delivery=f"r-{i}",
                user="charlie",
                number=700 + i,
                association="NONE",
            )
        db = get_database(rate_limited_settings.sqlite_path)
        skipped = db.get_event("r-2")
    close_database()
    assert skipped is not None
    assert skipped.state == "skipped"
    assert skipped.last_error is not None
    assert "rate limit" in skipped.last_error
    assert "@charlie" in skipped.last_error


# -------- maintainer directives ----------------------------------------


def _post_issue_comment(
    client: TestClient,
    *,
    delivery: str,
    user: str,
    number: int,
    body: str,
    association: str = "NONE",
    secret: str = "test-webhook-secret",
):
    payload = {
        "action": "created",
        "comment": {
            "user": {"login": user},
            "author_association": association,
            "body": body,
        },
        "issue": {"number": number},
        "repository": {"full_name": "octo/widget"},
    }
    raw = json.dumps(payload).encode()
    return client.post(
        "/webhook/github",
        content=raw,
        headers=_signed_headers(secret, raw, event="issue_comment", delivery=delivery),
    )


def test_webhook_directive_on_unknown_issue_is_queued_with_metadata(env) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    app = _create_app(cfg)
    with TestClient(app) as client:
        resp = _post_issue_comment(
            client,
            delivery="dir-1",
            user="can1357",
            number=77,
            body="@robomp-bot please refactor X",
            association="OWNER",
        )
        assert resp.status_code == 202
        assert resp.json()["state"] == "queued"
        row = get_database(cfg.sqlite_path).get_event("dir-1")
    close_database()
    assert row is not None
    assert row.state == "queued"
    directive = row.payload.get("_robomp_directive")
    assert directive == {"body": "please refactor X", "author": "can1357", "pragmas": [], "authorizes_impl": True}


def test_webhook_directive_authorizes_deployed_app_login_without_author_association(
    monkeypatch: pytest.MonkeyPatch, env
) -> None:
    monkeypatch.setenv("ROBOMP_BOT_LOGIN", "@roboomp[bot]")
    monkeypatch.setenv("ROBOMP_REPO_ALLOWLIST", "can1357/widget")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    app = _create_app(cfg)
    payload = {
        "action": "created",
        "comment": {
            "user": {"login": "can1357"},
            "body": "@roboomp go ahead",
        },
        "issue": {"number": 3196},
        "repository": {
            "full_name": "can1357/widget",
            "owner": {"login": "can1357", "type": "User"},
        },
    }
    raw = json.dumps(payload).encode()
    with TestClient(app) as client:
        resp = client.post(
            "/webhook/github",
            content=raw,
            headers=_signed_headers("test-webhook-secret", raw, event="issue_comment", delivery="dir-app-login"),
        )
        assert resp.status_code == 202
        assert resp.json()["state"] == "queued"
        row = get_database(cfg.sqlite_path).get_event("dir-app-login")
    close_database()
    assert row is not None
    directive = row.payload.get("_robomp_directive")
    assert directive == {"body": "go ahead", "author": "can1357", "pragmas": [], "authorizes_impl": True}


def test_webhook_maintainer_bypasses_rate_limit(
    rate_limited_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Login in ROBOMP_MAINTAINER_LOGINS is always unlimited, even with NONE association."""
    monkeypatch.setenv("ROBOMP_MAINTAINER_LOGINS", "can1357")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()

    app = _create_app(cfg)
    with TestClient(app) as client:
        states = []
        # cap=2 from rate_limited_settings — 3rd would normally be skipped.
        for i in range(4):
            resp = _post_issue_comment(
                client,
                delivery=f"m-{i}",
                user="can1357",
                number=300 + i,
                body=("@robomp-bot do X" if i == 3 else "comment"),
                association="NONE",
            )
            assert resp.status_code == 202
            states.append(resp.json()["state"])
        directive_event = get_database(cfg.sqlite_path).get_event("m-3")
    close_database()
    assert states == ["queued"] * 4, states
    assert directive_event is not None
    assert directive_event.payload.get("_robomp_directive") == {
        "body": "do X",
        "author": "can1357",
        "pragmas": [],
        "authorizes_impl": True,
    }


@pytest.mark.parametrize(
    ("configured", "reviewer", "directive_author"),
    [("@Review-Gate[BoT]", "Review-Gate[bot]", "review-gate[bot]"), ("@Review-Gate", "review-gate", "review-gate")],
)
def test_webhook_reviewer_cap_follows_effective_repo_policy(
    configured: str,
    reviewer: str,
    directive_author: str,
    env: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROBOMP_RATE_LIMIT_DEFAULT", "1")
    reset_settings_cache()
    config_path = tmp_path / "robomp.toml"
    config_path.write_text(
        f"""
[bot]
reviewer_bots = ["@Default-Gate[bot]", "@Profile-Probe", "@Disabled-Probe"]

[profiles.reviewed]
reviewer_bots = ["{configured}"]

[repos."example/reviewed"]
profile = "reviewed"

[repos."example/no-reviewer"]
reviewer_bots = []

[repos."example/inherited"]
""",
        encoding="utf-8",
    )
    cfg = load_settings(config_path)
    cfg.ensure_paths()

    with TestClient(_create_app(cfg)) as client:
        for repo, login, directive, accepted in (
            ("example/reviewed", reviewer, directive_author, 3),
            ("example/inherited", "Default-Gate[bot]", "default-gate[bot]", 3),
            ("example/reviewed", "profile-probe", None, 1),
            ("example/no-reviewer", "disabled-probe", None, 1),
        ):
            for i in range(3):
                delivery = f"{repo}:{login}:{i}"
                payload = {
                    "action": "created",
                    "issue": {
                        "number": 12,
                        **({"pull_request": {}, "user": {"login": cfg.bot_login}} if directive else {}),
                    },
                    "comment": {"id": 100 + i, "user": {"login": login}, "body": f"Finding {i}"},
                    "repository": {"full_name": repo},
                }
                raw = json.dumps(payload).encode()
                response = client.post(
                    "/webhook/github",
                    content=raw,
                    headers=_signed_headers("test-webhook-secret", raw, event="issue_comment", delivery=delivery),
                )
                assert response.status_code == 202
                event = get_database(cfg.sqlite_path).get_event(delivery)
                assert event is not None
                if i < accepted:
                    assert event.state == "queued"
                    if directive:
                        assert event.payload["_robomp_directive"]["author"] == directive
                        assert event.payload["_robomp_speaker"]["role"] == "reviewer"
                    else:
                        assert "_robomp_directive" not in event.payload
                else:
                    assert response.json()["reason"] == "rate_limited"
                    assert event.last_error.startswith("rate limit:")

        # A human login with the same stem as an explicitly suffixed app is
        # still a stranger on the bot's PR.
        raw = json.dumps(
            {
                "action": "created",
                "issue": {"number": 12, "pull_request": {}, "user": {"login": cfg.bot_login}},
                "comment": {"id": 200, "user": {"login": "default-gate"}, "body": "Make this change"},
                "repository": {"full_name": "example/inherited"},
            }
        ).encode()
        response = client.post(
            "/webhook/github",
            content=raw,
            headers=_signed_headers("test-webhook-secret", raw, event="issue_comment", delivery="untrusted"),
        )
        assert response.json()["state"] == "skipped"
        assert "neither a maintainer nor the author" in get_database(cfg.sqlite_path).get_event("untrusted").last_error


# -------- handler-level: bootstrap + reopen ----------------------------


class _RecordingSandbox:
    """Stand-in for SandboxManager: records calls, hands back a fake Workspace."""

    artifact_cache = None

    def __init__(self, tmp_root: Path) -> None:
        self.tmp_root = tmp_root
        self.ensure_calls: list[dict] = []
        self.remove_calls: list[tuple[str, int]] = []

    def ensure_workspace(
        self,
        *,
        repo: str,
        number: int,
        title: str,
        clone_url: str,
        default_branch: str,
        existing_branch=None,
        pr_head: int | None = None,
        pr_head_ref: str | None = None,
        pr_head_sha: str | None = None,
        pr_head_same_repo: bool = False,
        recorded_branch: str | None = None,
        author_name: str = "",
        author_email: str = "",
        slot_uid: int | None = None,
    ):
        self.ensure_calls.append(
            {
                "repo": repo,
                "number": number,
                "title": title,
                "default_branch": default_branch,
                "existing_branch": existing_branch,
                "pr_head": pr_head,
                "pr_head_ref": pr_head_ref,
                "pr_head_sha": pr_head_sha,
                "pr_head_same_repo": pr_head_same_repo,
                "slot_uid": slot_uid,
            }
        )
        # Mimic Workspace shape — only the attributes ensure_workspace's
        # downstream callers touch.
        from dataclasses import dataclass

        @dataclass(slots=True, frozen=True)
        class _W:
            branch: str
            session_dir: Path
            context_dir: Path
            repo_dir: Path

        wid = f"{repo.replace('/', '__')}__{number}"
        return _W(
            branch=existing_branch or (f"review/pr-{pr_head}" if pr_head is not None else f"farm/auto/{wid}"),
            session_dir=self.tmp_root / wid / "session",
            context_dir=self.tmp_root / wid / "context",
            repo_dir=self.tmp_root / wid / "repo",
        )

    def remove_workspace(self, *, repo: str, number: int) -> None:
        self.remove_calls.append((repo, number))


@pytest.fixture
def stub_run_task(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Capture run_task invocations instead of spinning up RpcClient."""
    captured: list[dict] = []

    async def _stub(**kwargs):
        captured.append(kwargs)
        return None

    from robomp import tasks as tasks_module

    monkeypatch.setattr(tasks_module, "run_task", _stub)
    return captured


async def test_handle_pr_conversation_unmapped_bot_pr_uses_pr_branch(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    from robomp import tasks
    from robomp.github_client import CommentInfo, IssueInfo, PullRequestInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    pr_issue = IssueInfo(
        repo="octo/widget",
        number=900,
        title="Fix flaky parser",
        body="PR body",
        state="open",
        author=settings.bot_login,
        labels=(),
        is_pull_request=True,
    )
    pr_info = PullRequestInfo(
        repo="octo/widget",
        number=900,
        html_url="https://github.com/octo/widget/pull/900",
        head_ref="farm/abc12345/fix-flaky-parser",
        base_ref="main",
        state="open",
        author=settings.bot_login,
        head_repo="octo/widget",
    )

    async def _get_pull_request(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return pr_info

    async def _get_repo(self, repo_full: str):
        assert repo_full == "octo/widget"
        return repo

    async def _get_issue(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return pr_issue

    async def _list_comments(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return [
            CommentInfo(id=77, author="reviewer", body="prior PR context", created_at="2026-05-14T00:00:00Z"),
            CommentInfo(
                id=10,
                author="reviewer",
                body=f"@{settings.bot_login} /thinking high\nPlease fix the updated report.",
                created_at="2026-05-15T00:00:00Z",
            ),
        ]

    async def _list_review_comments(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return []

    async def _list_pr_reviews(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return []

    monkeypatch.setattr(GitHubClient, "get_pull_request", _get_pull_request)
    monkeypatch.setattr(GitHubClient, "get_repo", _get_repo)
    monkeypatch.setattr(GitHubClient, "get_issue", _get_issue)
    monkeypatch.setattr(GitHubClient, "list_comments", _list_comments)
    monkeypatch.setattr(GitHubClient, "list_review_comments", _list_review_comments)
    monkeypatch.setattr(GitHubClient, "list_pr_reviews", _list_pr_reviews)

    payload = {
        "action": "created",
        "issue": {"number": 900, "pull_request": {"url": "https://api.github.com/repos/octo/widget/pulls/900"}},
        "comment": {
            "user": {"login": "reviewer"},
            "body": "please fix",
            "id": 10,
            "created_at": "2026-05-15T00:00:00Z",
        },
        "repository": {"full_name": "octo/widget"},
    }
    await tasks.handle_pr_conversation(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-pr-direct",
    )

    assert len(stub_run_task) == 1
    call = stub_run_task[0]
    assert call["task_kind"] == "handle_comment"
    assert call["pr_number"] == 900
    assert call["inputs"].issue.is_pull_request is True
    assert call["comment"].body.endswith("Please fix the updated report.")
    assert call["directive"] is None
    assert [(m.kind, m.author, m.body) for m in call["thread"]] == [
        ("pr_body", settings.bot_login, "PR body"),
        ("comment", "reviewer", "prior PR context"),
    ]
    assert sandbox.ensure_calls[0]["number"] == 900
    assert sandbox.ensure_calls[0]["existing_branch"] == "farm/abc12345/fix-flaky-parser"
    row = db.get_issue("octo/widget#900")
    assert row is not None
    assert row.pr_number == 900
    assert row.branch == "farm/abc12345/fix-flaky-parser"
    close_database()


async def test_handle_pr_conversation_repairs_missing_pr_mapping_from_branch(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    from robomp import tasks
    from robomp.github_client import CommentInfo, IssueInfo, PullRequestInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    branch = "farm/abc12345/fix-flaky-parser"
    db.upsert_issue(key="octo/widget#42", repo="octo/widget", number=42, state="opened", branch=branch)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=42,
        title="Parser is flaky",
        body="issue body",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )
    pr_issue = IssueInfo(
        repo="octo/widget",
        number=900,
        title="Fix flaky parser",
        body="PR body",
        state="open",
        author=settings.bot_login,
        labels=(),
        is_pull_request=True,
    )
    pr_info = PullRequestInfo(
        repo="octo/widget",
        number=900,
        html_url="https://github.com/octo/widget/pull/900",
        head_ref=branch,
        base_ref="main",
        state="open",
        author=settings.bot_login,
        head_repo="octo/widget",
    )

    async def _get_pull_request(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return pr_info

    async def _get_repo(self, repo_full: str):
        assert repo_full == "octo/widget"
        return repo

    async def _get_issue(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        if number == 42:
            return issue
        if number == 900:
            return pr_issue
        raise AssertionError(number)

    async def _list_comments(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return [CommentInfo(id=78, author="can1357", body="prior PR context", created_at="2026-05-14T00:00:00Z")]

    async def _list_review_comments(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return []

    async def _list_pr_reviews(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return []

    monkeypatch.setattr(GitHubClient, "get_pull_request", _get_pull_request)
    monkeypatch.setattr(GitHubClient, "get_repo", _get_repo)
    monkeypatch.setattr(GitHubClient, "get_issue", _get_issue)
    monkeypatch.setattr(GitHubClient, "list_comments", _list_comments)
    monkeypatch.setattr(GitHubClient, "list_review_comments", _list_review_comments)
    monkeypatch.setattr(GitHubClient, "list_pr_reviews", _list_pr_reviews)

    payload = {
        "action": "created",
        "issue": {"number": 900, "pull_request": {"url": "https://api.github.com/repos/octo/widget/pulls/900"}},
        "comment": {"user": {"login": "can1357"}, "body": "please fix", "id": 11, "created_at": "2026-05-15T00:00:00Z"},
        "repository": {"full_name": "octo/widget"},
    }
    await tasks.handle_pr_conversation(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-pr-repair",
    )

    assert len(stub_run_task) == 1
    call = stub_run_task[0]
    assert call["inputs"].issue.number == 42
    assert call["pr_number"] == 900
    assert [(m.kind, m.author, m.body) for m in call["thread"]] == [
        ("pr_body", settings.bot_login, "PR body"),
        ("comment", "can1357", "prior PR context"),
    ]
    assert sandbox.ensure_calls[0]["number"] == 42
    assert sandbox.ensure_calls[0]["existing_branch"] == branch
    row = db.get_issue("octo/widget#42")
    assert row is not None
    assert row.pr_number == 900
    close_database()


async def test_handle_pr_conversation_skips_review_workspace_rows(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    from robomp import tasks
    from robomp.github_client import GitHubClient, PullRequestInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    db.upsert_issue(
        key="octo/widget#900",
        repo="octo/widget",
        number=900,
        state="reviewing",
        branch="review/pr-900",
        pr_number=900,
    )

    async def _get_pull_request(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return PullRequestInfo(
            repo="octo/widget",
            number=900,
            html_url="https://github.com/octo/widget/pull/900",
            head_ref="contrib/fix",
            base_ref="main",
            state="open",
            author="alice",
            head_repo="alice/widget",
        )

    monkeypatch.setattr(GitHubClient, "get_pull_request", _get_pull_request)

    payload = {
        "action": "created",
        "issue": {
            "number": 900,
            "user": {"login": "alice"},
            "pull_request": {"url": "https://api.github.com/repos/octo/widget/pulls/900"},
        },
        "comment": {"user": {"login": "can1357"}, "body": "@robomp-bot please re-review", "id": 12},
        "repository": {"full_name": "octo/widget"},
        "_robomp_directive": {"body": "please re-review", "author": "can1357"},
    }
    await tasks.handle_pr_conversation(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-pr-review-row",
    )

    assert stub_run_task == []
    assert sandbox.ensure_calls == []
    close_database()


@pytest.mark.parametrize("head_repo", ["octo/widget", "alice/widget"])
async def test_review_pr_retries_when_ranked_but_not_submitted(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch, head_repo: str
) -> None:
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, PullRequestInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=900,
        title="Fix parser",
        body="body",
        state="open",
        author="alice",
        labels=("triaged", "review:p1"),
        is_pull_request=True,
    )
    pr = PullRequestInfo(
        repo="octo/widget",
        number=900,
        html_url="https://github.com/octo/widget/pull/900",
        head_ref="alice/fix-parser",
        base_ref="main",
        state="open",
        author="alice",
        head_repo=head_repo,
        head_sha="abc123",
    )

    async def _get_repo(self, repo_full: str):
        assert repo_full == "octo/widget"
        return repo

    async def _get_issue(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return issue

    async def _get_pull_request(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return pr

    monkeypatch.setattr(GitHubClient, "get_repo", _get_repo)
    monkeypatch.setattr(GitHubClient, "get_issue", _get_issue)
    monkeypatch.setattr(GitHubClient, "get_pull_request", _get_pull_request)

    await tasks.review_pr(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"pull_request": {"number": 900}, "repository": {"full_name": "octo/widget"}},
        delivery_id="d-review-retry",
    )

    assert len(stub_run_task) == 1
    assert stub_run_task[0]["task_kind"] == "review_pr"
    assert sandbox.ensure_calls[0]["pr_head"] == 900
    assert sandbox.ensure_calls[0]["pr_head_ref"] == "alice/fix-parser"
    assert sandbox.ensure_calls[0]["pr_head_sha"] == "abc123"
    assert sandbox.ensure_calls[0]["pr_head_same_repo"] is (head_repo == "octo/widget")
    close_database()


async def test_review_pr_skips_after_submitted_review(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, PullRequestInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    key = issue_key("octo/widget", 900)
    db.log_tool_call(issue_key=key, tool="submit_pr_review", args={"body": "done"}, result={"review_id": 12})
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=900,
        title="Fix parser",
        body="body",
        state="open",
        author="alice",
        labels=("triaged", "review:p1"),
        is_pull_request=True,
    )
    pr = PullRequestInfo(
        repo="octo/widget",
        number=900,
        html_url="https://github.com/octo/widget/pull/900",
        head_ref="alice/fix-parser",
        base_ref="main",
        state="open",
        author="alice",
        head_repo="alice/widget",
    )

    async def _get_repo(self, repo_full: str):
        assert repo_full == "octo/widget"
        return repo

    async def _get_issue(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return issue

    async def _get_pull_request(self, repo_full: str, number: int):
        assert repo_full == "octo/widget"
        assert number == 900
        return pr

    monkeypatch.setattr(GitHubClient, "get_repo", _get_repo)
    monkeypatch.setattr(GitHubClient, "get_issue", _get_issue)
    monkeypatch.setattr(GitHubClient, "get_pull_request", _get_pull_request)

    await tasks.review_pr(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"pull_request": {"number": 900}, "repository": {"full_name": "octo/widget"}},
        delivery_id="d-review-skip",
    )

    assert stub_run_task == []
    assert sandbox.ensure_calls == []
    close_database()


async def test_handle_comment_directive_bootstraps_untriaged_issue(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """Directive on an unknown issue → DB row created, triage_issue task with directive."""
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=88,
        title="boom",
        body="details",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)

    payload = {
        "action": "created",
        "issue": {"number": 88, "user": {"login": "alice"}, "title": "boom"},
        "comment": {"user": {"login": "can1357"}, "body": "do it", "id": 1, "created_at": "2026-05-14T20:00:00Z"},
        "repository": {"full_name": "octo/widget"},
        "_robomp_directive": {"body": "please refactor X", "author": "can1357"},
    }
    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-delivery-1",
    )
    assert len(stub_run_task) == 1
    call = stub_run_task[0]
    assert call["task_kind"] == "triage_issue"
    assert call["directive"] is not None
    assert call["directive"].body == "please refactor X"
    assert call["directive"].author == "can1357"
    row = db.get_issue("octo/widget#88")
    assert row is not None
    assert row.state == "reproducing"
    assert sandbox.ensure_calls, "ensure_workspace must be called"
    assert sandbox.remove_calls == [], "no removal on bootstrap"
    close_database()


async def test_handle_comment_directive_reopens_finalized_issue(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """Directive on a closed issue → workspace torn down, state reset, no auto-reply."""
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    db.upsert_issue(
        key="octo/widget#88", repo="octo/widget", number=88, state="closed", branch="farm/old/branch", pr_number=99
    )

    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=88,
        title="boom",
        body="details",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)

    post_comment_calls: list = []

    async def _no_post_comment(*args, **kwargs):
        post_comment_calls.append((args, kwargs))
        return None

    monkeypatch.setattr(GitHubClient, "post_comment", _no_post_comment)

    payload = {
        "action": "created",
        "issue": {"number": 88, "user": {"login": "alice"}, "title": "boom"},
        "comment": {"user": {"login": "can1357"}, "body": "redo", "id": 2, "created_at": "2026-05-14T21:00:00Z"},
        "repository": {"full_name": "octo/widget"},
        "_robomp_directive": {"body": "redo the fix", "author": "can1357"},
    }
    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-delivery-2",
    )
    assert len(stub_run_task) == 1
    call = stub_run_task[0]
    assert call["task_kind"] == "handle_comment"
    assert call["directive"].body == "redo the fix"
    assert sandbox.remove_calls == [("octo/widget", 88)]
    assert sandbox.ensure_calls
    # Reopen branches afresh (no existing_branch passed).
    assert sandbox.ensure_calls[0]["existing_branch"] is None
    assert post_comment_calls == [], "no 'this is closed' comment on reopen"
    row = db.get_issue("octo/widget#88")
    assert row is not None and row.state == "reproducing"
    close_database()


async def test_handle_comment_finalized_without_directive_still_replies(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """Non-maintainer on a closed issue → original behavior preserved."""
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    db.upsert_issue(
        key="octo/widget#88", repo="octo/widget", number=88, state="closed", branch="farm/old/branch", pr_number=99
    )

    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=88,
        title="boom",
        body="details",
        state="closed",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)

    post_comment_calls: list = []

    async def _capture_post(self, *args, **kwargs):
        post_comment_calls.append((args, kwargs))
        return None

    monkeypatch.setattr(GitHubClient, "post_comment", _capture_post)

    payload = {
        "action": "created",
        "issue": {"number": 88, "user": {"login": "stranger"}, "title": "boom"},
        "comment": {
            "user": {"login": "stranger"},
            "body": "still broken",
            "id": 3,
            "created_at": "2026-05-14T22:00:00Z",
        },
        "repository": {"full_name": "octo/widget"},
    }
    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-delivery-3",
    )
    assert stub_run_task == [], "must not invoke run_task on plain finalized comment"
    assert post_comment_calls, "should post the finalized-issue reply"
    assert sandbox.remove_calls == []
    close_database()


async def test_handle_comment_resumes_needs_info_without_preemptive_cleanup(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """A needs-info reply resumes first; host tools clear state only after actionable work."""
    from robomp import tasks
    from robomp.github_client import GitHubClient, IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    db.upsert_issue(
        key="octo/widget#88",
        repo="octo/widget",
        number=88,
        state="needs_info",
        branch="farm/old/branch",
    )

    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=88,
        title="boom",
        body="details",
        state="open",
        author="alice",
        labels=("needs-info",),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)

    post_comment_calls: list = []
    removed_labels: list[tuple[str, int, str]] = []

    async def _capture_post(self, *args, **kwargs):
        post_comment_calls.append((args, kwargs))
        return None

    async def _capture_remove_label(self, repo: str, number: int, label: str) -> None:
        removed_labels.append((repo, number, label))

    monkeypatch.setattr(GitHubClient, "post_comment", _capture_post)
    monkeypatch.setattr(GitHubClient, "remove_issue_label", _capture_remove_label)

    payload = {
        "action": "created",
        "issue": {"number": 88, "user": {"login": "alice"}, "title": "boom"},
        "comment": {
            "user": {"login": "alice"},
            "body": "I am on Bun 1.3.14 and here is the trace",
            "id": 4,
            "created_at": "2026-05-14T23:00:00Z",
        },
        "repository": {"full_name": "octo/widget"},
    }
    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-delivery-needs-info",
    )
    assert len(stub_run_task) == 1
    call = stub_run_task[0]
    assert call["task_kind"] == "handle_comment"
    assert call["comment"].body == "I am on Bun 1.3.14 and here is the trace"
    assert sandbox.ensure_calls[0]["existing_branch"] == "farm/old/branch"
    assert removed_labels == []
    assert post_comment_calls == [], "needs-info replies must not get the finalized-issue notice"
    row = db.get_issue("octo/widget#88")
    assert row is not None and row.state == "needs_info"
    close_database()


async def test_directive_handler_attaches_thread_from_github(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """When a directive lands, the handler must hydrate the thread before run_task."""
    from robomp import tasks
    from robomp.github_client import (
        CommentInfo,
        GitHubClient,
        IssueInfo,
        RepoInfo,
    )

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)

    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=88,
        title="boom",
        body="the body",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)

    # Stub GitHubClient endpoints used by _fetch_thread.
    async def _get_issue(self, _repo, _number):
        return issue

    async def _list_comments(self, _repo, _number):
        return [
            CommentInfo(id=1, author="alice", body="me too", created_at="2026-05-01T10:00:00Z"),
            CommentInfo(id=2, author="bob", body="confirmed", created_at="2026-05-02T10:00:00Z"),
        ]

    monkeypatch.setattr(GitHubClient, "get_issue", _get_issue)
    monkeypatch.setattr(GitHubClient, "list_comments", _list_comments)

    payload = {
        "action": "created",
        "issue": {"number": 88, "user": {"login": "alice"}, "title": "boom"},
        "comment": {
            "user": {"login": "can1357"},
            "body": "@roboomp do X",
            "id": 10,
            "created_at": "2026-05-03T20:00:00Z",
        },
        "repository": {"full_name": "octo/widget"},
        "_robomp_directive": {"body": "do X", "author": "can1357"},
    }
    # Pre-seed an issue row so we exercise the "existing, non-finalized" path
    # (otherwise we'd hit the bootstrap branch which is covered elsewhere).
    db.upsert_issue(key="octo/widget#88", repo="octo/widget", number=88, state="reproducing", branch="farm/x/y")

    await tasks.handle_comment(
        settings=settings,
        db=db,
        github=GitHubClient("t"),
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,
        payload=payload,
        delivery_id="test-delivery-4",
    )

    assert len(stub_run_task) == 1
    directive = stub_run_task[0]["directive"]
    assert directive is not None
    assert directive.body == "do X"
    # Thread must include the body + both comments, in chronological order.
    kinds_authors = [(m.kind, m.author) for m in directive.thread]
    assert ("issue_body", "alice") in kinds_authors
    assert ("comment", "alice") in kinds_authors
    assert ("comment", "bob") in kinds_authors
    close_database()


# ---------- triage_issue: closing-PR skip ----------


class _StubGithubForTriage:
    """Minimal `GitHubBackend` shim for triage_issue tests."""

    def __init__(self, closing_prs: tuple[int, ...] | Exception = ()) -> None:
        self._closing_prs = closing_prs
        self.calls: list[tuple[str, int]] = []

    async def list_closing_pull_requests(self, repo: str, number: int) -> tuple[int, ...]:
        self.calls.append((repo, number))
        if isinstance(self._closing_prs, Exception):
            raise self._closing_prs
        return self._closing_prs


async def test_triage_issue_skips_when_a_closing_pr_already_exists(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """An OPEN PR linked via Closes/Fixes/Resolves means another author is on it.
    The bot MUST NOT triage, label, or build a workspace — leave it alone."""
    from robomp import tasks
    from robomp.github_client import IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=1069,
        title="x",
        body="y",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    github = _StubGithubForTriage(closing_prs=(1070,))

    await tasks.triage_issue(
        settings=settings,
        db=db,
        github=github,  # type: ignore[arg-type]
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,  # type: ignore[arg-type]
        payload={"action": "opened", "issue": {"number": 1069}, "repository": {"full_name": "octo/widget"}},
        delivery_id="t-skip-1",
    )

    assert github.calls == [("octo/widget", 1069)]
    assert stub_run_task == [], "must not invoke run_task when a closing PR exists"
    assert sandbox.ensure_calls == [], "must not create a workspace when skipping"
    assert db.get_issue("octo/widget#1069") is None, "must not persist an issue row when skipping"
    close_database()


async def test_triage_issue_proceeds_when_no_closing_pr(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    from robomp import tasks
    from robomp.github_client import IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=42,
        title="x",
        body="y",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    github = _StubGithubForTriage(closing_prs=())

    await tasks.triage_issue(
        settings=settings,
        db=db,
        github=github,  # type: ignore[arg-type]
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,  # type: ignore[arg-type]
        payload={"action": "opened", "issue": {"number": 42}, "repository": {"full_name": "octo/widget"}},
        delivery_id="t-skip-2",
    )

    assert github.calls == [("octo/widget", 42)]
    assert len(stub_run_task) == 1
    assert sandbox.ensure_calls, "workspace must be created when no closing PR"
    row = db.get_issue("octo/widget#42")
    assert row is not None and row.state == "reproducing"
    close_database()


async def test_triage_issue_fails_open_when_timeline_fetch_errors(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """A transient timeline fetch failure MUST NOT block legitimate triage."""
    from robomp import tasks
    from robomp.github_client import GitHubError, IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=99,
        title="x",
        body="y",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    github = _StubGithubForTriage(closing_prs=GitHubError(503, "upstream timeout"))

    await tasks.triage_issue(
        settings=settings,
        db=db,
        github=github,  # type: ignore[arg-type]
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,  # type: ignore[arg-type]
        payload={"action": "opened", "issue": {"number": 99}, "repository": {"full_name": "octo/widget"}},
        delivery_id="t-skip-3",
    )

    assert len(stub_run_task) == 1, "transient timeline error must fail open"
    assert sandbox.ensure_calls
    close_database()


async def test_triage_issue_does_not_recheck_when_issue_row_exists(
    settings: Settings, tmp_path: Path, stub_run_task, monkeypatch
) -> None:
    """A second triage of the same issue (e.g. retry/replay) MUST NOT re-query the
    timeline — the bot is already committed and the row guards re-entry."""
    from robomp import tasks
    from robomp.github_client import IssueInfo, RepoInfo

    sandbox = _RecordingSandbox(tmp_path)
    db = get_database(settings.sqlite_path)
    # Pre-seed the issue row as if a prior triage created it.
    db.upsert_issue(key="octo/widget#7", repo="octo/widget", number=7, state="reproducing")

    repo = RepoInfo(
        full_name="octo/widget", default_branch="main", clone_url="https://github.com/octo/widget.git", private=False
    )
    issue = IssueInfo(
        repo="octo/widget",
        number=7,
        title="x",
        body="y",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )

    async def _resolve(_gh, _payload):
        return repo, issue

    monkeypatch.setattr(tasks, "_resolve_repo_and_issue", _resolve)
    github = _StubGithubForTriage(closing_prs=(1070,))  # would skip if called

    await tasks.triage_issue(
        settings=settings,
        db=db,
        github=github,  # type: ignore[arg-type]
        git_transport=LocalGitTransport(token=None),
        sandbox=sandbox,  # type: ignore[arg-type]
        payload={"action": "opened", "issue": {"number": 7}, "repository": {"full_name": "octo/widget"}},
        delivery_id="t-skip-4",
    )

    assert github.calls == [], "MUST NOT query timeline on a repeat-triage"
    assert len(stub_run_task) == 1
    close_database()


# -------- /webhook/github cancellation hooks --------------------------------


def _post_issue_comment_simple(
    client: TestClient,
    *,
    delivery: str,
    issue_number: int,
    user: str = "alice",
    secret: str = "test-webhook-secret",
):
    return _post_issue_comment(
        client,
        delivery=delivery,
        user=user,
        number=issue_number,
        body="follow-up",
        secret=secret,
    )


def _post_issues_closed(
    client: TestClient,
    *,
    delivery: str,
    issue_number: int,
    secret: str = "test-webhook-secret",
):
    payload = {
        "action": "closed",
        "issue": {"number": issue_number, "user": {"login": "alice"}},
        "repository": {"full_name": "octo/widget"},
    }
    body = json.dumps(payload).encode()
    return client.post(
        "/webhook/github",
        content=body,
        headers=_signed_headers(secret, body, event="issues", delivery=delivery),
    )


def _seed_pending_closure(db, *, key: str, number: int) -> None:
    db.upsert_pending_closure(
        issue_key=key,
        repo="octo/widget",
        number=number,
        comment_id=42,
        issue_author="alice",
        close_at="2999-01-01T00:00:00.000000Z",
    )


def test_webhook_issue_comment_cancels_pending_closure(settings: Settings) -> None:
    db = get_database(settings.sqlite_path)
    key = issue_key("octo/widget", 7)
    _seed_pending_closure(db, key=key, number=7)
    app = _create_app(settings)
    with TestClient(app) as client:
        resp = _post_issue_comment_simple(client, delivery="d-cancel-comment", issue_number=7)
    assert resp.status_code == 202
    row = db.get_pending_closure(key)
    assert row is not None
    assert row.state == "cancelled"
    assert row.cancel_reason == "user_replied"
    close_database()


def test_webhook_issues_closed_cancels_pending_closure(settings: Settings) -> None:
    db = get_database(settings.sqlite_path)
    key = issue_key("octo/widget", 8)
    _seed_pending_closure(db, key=key, number=8)
    app = _create_app(settings)
    with TestClient(app) as client:
        resp = _post_issues_closed(client, delivery="d-cancel-closed", issue_number=8)
    assert resp.status_code == 202
    row = db.get_pending_closure(key)
    assert row is not None
    assert row.state == "cancelled"
    assert row.cancel_reason == "externally_closed"
    close_database()


def test_webhook_pr_conversation_does_not_cancel_pending_closure(settings: Settings) -> None:
    """A comment on a PR (issue payload with `pull_request`) routes to
    `handle_pr_conversation`, which is unrelated to the question auto-close
    schedule on the originating issue."""
    db = get_database(settings.sqlite_path)
    key = issue_key("octo/widget", 9)
    _seed_pending_closure(db, key=key, number=9)
    app = _create_app(settings)
    with TestClient(app) as client:
        # Use the existing PR-issue-comment helper (number 9 here is the PR).
        resp = _post_pr_issue_comment(
            client,
            delivery="d-pr-noop",
            user="alice",
            pr_number=9,
        )
    assert resp.status_code == 202
    row = db.get_pending_closure(key)
    # Row may have been touched only if the PR maps back to issue 9; safest
    # assertion: the row stays `pending` because routing went down a path
    # other than `handle_comment`.
    assert row is not None
    assert row.state == "pending"
    close_database()
