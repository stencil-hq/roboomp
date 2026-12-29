"""Console read API: config, overview, runs, run detail, queue, repos, items, releases, SPA fallback."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from robomp.config import Settings
from robomp.console import error_summary, run_kind
from robomp.db import close_database, issue_key
from tests.console_support import (
    AUTH,
    REPO,
    add_event,
    db_of,
    finish,
    index_entry,
    make_app,
    token_settings,
)


@pytest.mark.parametrize(
    ("event_type", "action", "on_pr", "protected", "kind"),
    [
        ("issues", "opened", False, False, "triage"),
        ("issues", "reopened", False, False, "triage"),
        ("issues", "closed", False, False, "cleanup"),
        ("issues", "labeled", False, False, "other"),
        ("issue_comment", "created", False, False, "comment"),
        ("issue_comment", "created", True, False, "pr_comment"),
        ("pull_request", "opened", False, False, "review"),
        ("pull_request", "ready_for_review", False, False, "review"),
        ("pull_request", "labeled", False, False, "review"),
        ("pull_request", "synchronize", False, True, "refusal"),
        ("pull_request", "synchronize", False, False, "other"),
        ("pull_request", "closed", False, False, "cleanup"),
        ("pull_request_review_comment", "created", False, False, "review_followup"),
        ("workflow_run", "completed", False, False, "release_ci"),
        ("push", None, False, False, "other"),
    ],
)
def test_run_kind_maps_events(event_type: str, action: str | None, on_pr: bool, protected: bool, kind: str) -> None:
    assert run_kind(event_type, action, on_pull_request=on_pr, protects_repo_config=protected) == kind


def test_error_summary_picks_the_message_over_traceback_noise() -> None:
    assert error_summary("boom happened\nTraceback (most recent call last):\n  File x") == "boom happened"
    traceback_only = '\nTraceback (most recent call last):\n  File "x.py", line 1\n    raise\nValueError: bad'
    assert error_summary(traceback_only) == "ValueError: bad"
    assert error_summary("x" * 500) == "x" * 200
    assert error_summary(None) is None


def test_config_describes_instance_and_lanes(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        add_event(db_of(app), "q1")
        body = client.get("/api/config").json()
    close_database()
    assert body["instance"]["bot_login"] == "robomp-bot"
    assert body["instance"]["github_mode"] == "proxy"
    assert body["repos"] == [REPO]
    (lane,) = body["lanes"]
    assert lane["repos"] == [REPO]
    assert lane["capacity"] == settings.max_concurrency
    assert (lane["queued"], lane["running"]) == (1, 0)


def test_overview_counts_runs_failures_and_throughput(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        add_event(db, "d-done", number=1)
        finish(db, "d-done")
        add_event(db, "d-failed", number=2, title="flaky")
        finish(db, "d-failed", "failed", error="RuntimeError: boom\nTraceback (most recent call last):\n  ...")
        add_event(db, "d-failed-closed", number=3)
        finish(db, "d-failed-closed", "failed", error="old")
        db.upsert_issue(key=issue_key(REPO, 3), repo=REPO, number=3, state="closed")
        add_event(db, "d-running", number=4, title="in flight")
        assert db.claim_next_event().delivery_id == "d-running"
        add_event(db, "d-queued", number=5)
        add_event(db, "d-skipped", number=6, action="labeled", state="skipped")
        db.upsert_issue_index(index_entry(1))
        db.upsert_issue_index(index_entry(7, is_pr=True))
        db.upsert_issue_index(index_entry(8, state="closed"))
        db.create_repo_note(repo=REPO, kind="pitfall", title="kept", body="b")
        db.create_repo_note(repo=REPO, kind="pitfall", title="retired", body="b", status="stale")
        body = client.get("/api/overview").json()
    close_database()

    assert body["counts"] == {
        "queued": 1,
        "running": 1,
        "done_24h": 1,
        "failed_24h": 2,
        "skipped_24h": 1,
        "notes": 1,
        "intake_active": 0,
    }
    (running,) = body["running"]
    assert running["delivery_id"] == "d-running"
    assert running["title"] == "in flight"
    assert running["kind"] == "triage"
    assert running["number"] == 4
    assert running["author"] == "alice"
    assert running["html_url"] == f"https://github.com/{REPO}/issues/4"
    assert running["lane"] == body["lanes"][0]["name"]
    assert running["duration_seconds"] is not None
    # The failure on a closed issue is not actionable any more.
    assert [run["delivery_id"] for run in body["recent_failures"]] == ["d-failed"]
    assert body["recent_failures"][0]["error_summary"] == "RuntimeError: boom"
    assert len(body["throughput"]) == 24
    assert sum(bucket["done"] for bucket in body["throughput"]) == 1
    assert body["throughput"][-1]["failed"] == 2
    (repo,) = body["repos"]
    assert (repo["open_issues"], repo["open_prs"], repo["handled"]) == (1, 1, 1)
    assert (repo["queued"], repo["running"], repo["done_24h"], repo["failed_24h"]) == (1, 1, 1, 2)
    assert body["lanes"][0]["running"] == 0  # a triage run takes no lane slot
    assert repo["last_activity_at"] is not None


def _ids(body: dict) -> list[str]:
    return [run["delivery_id"] for run in body["runs"]]


def test_runs_pages_newest_first_and_filters(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        for n in range(1, 5):
            add_event(db, f"run-{n}", number=n, title=f"widget crash {n}")
            finish(db, f"run-{n}")
        add_event(db, "noise", number=1, action="labeled", state="skipped")
        add_event(
            db,
            "comment-1",
            number=9,
            event_type="issue_comment",
            payload={
                "action": "created",
                "issue": {"number": 9, "title": "question", "pull_request": {"url": "u"}},
                "comment": {"user": {"login": "bob"}},
            },
        )

        first = client.get("/api/runs?limit=2").json()
        second = client.get(f"/api/runs?limit=2&cursor={first['next_cursor']}").json()
        third = client.get(f"/api/runs?limit=2&cursor={second['next_cursor']}").json()
        with_skipped = client.get("/api/runs?include_skipped=true&limit=50").json()
        queued_only = client.get("/api/runs?state=queued").json()
        pr_comments = client.get("/api/runs?kind=pr_comment").json()
        by_issue = client.get(f"/api/runs?q={REPO}%231&include_skipped=true").json()
        by_delivery = client.get("/api/runs?q=run-3").json()
        by_title = client.get("/api/runs?q=CRASH%202").json()
        bad_state = client.get("/api/runs?state=exploded")
        bad_kind = client.get("/api/runs?kind=nope")
        bad_cursor = client.get("/api/runs?cursor=garbage")
    close_database()

    assert _ids(first) == ["comment-1", "run-4"]
    assert _ids(second) == ["run-3", "run-2"]
    assert _ids(third) == ["run-1"] and third["next_cursor"] is None
    assert "noise" in _ids(with_skipped)
    assert _ids(queued_only) == ["comment-1"]
    assert _ids(pr_comments) == ["comment-1"]
    assert pr_comments["runs"][0]["author"] == "bob"
    assert _ids(by_issue) == ["noise", "run-1"]
    assert _ids(by_delivery) == ["run-3"]
    assert _ids(by_title) == ["run-2"]
    assert bad_state.status_code == 400
    assert bad_kind.status_code == 400
    assert bad_cursor.status_code == 400


def test_run_detail_carries_payload_issue_related_and_tools(settings: Settings, tmp_path) -> None:
    app = make_app(settings)
    session_dir = settings.workspace_root / "octo__widget__1" / ".omp-session"
    session_dir.mkdir(parents=True)
    key = issue_key(REPO, 1)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        db.upsert_issue(key=key, repo=REPO, number=1, state="fixing", branch="farm/x", session_dir=str(session_dir))
        db.set_issue_classification(key, "bug")
        add_event(db, "first", number=1)
        finish(db, "first", "failed", error="ValueError: nope\nTraceback ...")
        add_event(db, "second", number=1, event_type="issue_comment", action="created")
        assert db.claim_next_event().delivery_id == "second"
        db.log_tool_call(issue_key=key, tool="gh_post_comment", args={"body": "hi"}, result={"ok": True})
        db.mark_event("second", "done")
        time.sleep(0.01)
        db.log_tool_call(issue_key=key, tool="after_the_run", args={})
        detail = client.get("/api/runs/second").json()
        failed = client.get("/api/runs/first").json()
        tools = client.get("/api/runs/second/tools").json()
        missing = client.get("/api/runs/unknown")
    close_database()

    assert detail["run"]["kind"] == "comment"
    assert detail["run"]["classification"] == "bug"
    assert detail["run"]["issue_state"] == "fixing"
    assert detail["payload"]["action"] == "created"
    assert detail["issue"]["branch"] == "farm/x"
    assert detail["issue"]["session_dir_present"] is True
    assert [run["delivery_id"] for run in detail["related"]] == ["first"]
    assert detail["trace_available"] is False  # no session files yet
    assert failed["last_error"].startswith("ValueError: nope")
    assert failed["run"]["error_summary"] == "ValueError: nope"
    assert [call["tool"] for call in tools["calls"]] == ["gh_post_comment"]
    assert tools["calls"][0]["args"] == {"body": "hi"}
    assert tools["calls"][0]["result"] == {"ok": True}
    assert missing.status_code == 404


def test_repo_endpoints_summarize_and_list_items(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        db.upsert_issue_index(index_entry(1, updated_at="2026-01-01T00:00:00Z"))
        db.upsert_issue_index(index_entry(2, is_pr=True, updated_at="2026-01-03T00:00:00Z"))
        db.upsert_issue_index(index_entry(3, state="closed", updated_at="2026-01-05T00:00:00Z"))
        db.upsert_issue(key=issue_key(REPO, 1), repo=REPO, number=1, state="opened", pr_number=2)
        add_event(db, "triage-1", number=1)
        finish(db, "triage-1")
        db.upsert_release(repo=REPO, tag="v1.0.0", version="1.0.0", current_sha="a" * 40, session_dir=None)

        repos = client.get("/api/repos").json()
        detail = client.get(f"/api/repos/{REPO}").json()
        open_items = client.get(f"/api/repos/{REPO}/items").json()
        page_one = client.get(f"/api/repos/{REPO}/items?state=all&limit=2").json()
        page_two = client.get(f"/api/repos/{REPO}/items?state=all&limit=2&cursor={page_one['next_cursor']}").json()
        prs = client.get(f"/api/repos/{REPO}/items?kind=pr").json()
        by_number = client.get(f"/api/repos/{REPO}/items?q=%231").json()
        by_title = client.get(f"/api/repos/{REPO}/items?state=all&q=issue 3").json()
        releases = client.get(f"/api/repos/{REPO}/releases").json()
        unknown = client.get("/api/repos/evil/repo")
        bad_state = client.get(f"/api/repos/{REPO}/items?state=weird")
    close_database()

    assert [r["repo"] for r in repos["repos"]] == [REPO]
    assert detail["summary"]["open_issues"] == 1
    assert detail["summary"]["handled"] == 1
    assert "triage" in detail["profile"]
    assert [item["number"] for item in open_items["items"]] == [2, 1]
    issue_one = open_items["items"][1]
    assert issue_one["robomp"] == {"state": "opened", "classification": None, "pr_number": 2, "branch": None}
    assert issue_one["latest_run"]["delivery_id"] == "triage-1"
    assert issue_one["labels"] == ["bug"]
    assert open_items["items"][0]["is_pr"] is True and open_items["items"][0]["latest_run"] is None
    assert [item["number"] for item in page_one["items"]] == [3, 2]
    assert [item["number"] for item in page_two["items"]] == [1]
    assert [item["number"] for item in prs["items"]] == [2]
    assert [item["number"] for item in by_number["items"]] == [1]
    assert [item["number"] for item in by_title["items"]] == [3]
    assert [release["tag"] for release in releases["releases"]] == ["v1.0.0"]
    assert unknown.status_code == 404
    assert bad_state.status_code == 400


@pytest.mark.parametrize(
    "path", ["/", "/queue", "/runs", "/runs/abc-123", "/notes", "/logs", "/repos", f"/repos/{REPO}", "/setup"]
)
def test_spa_fallback_serves_the_console_for_client_routes(settings: Settings, path: str) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        page = client.get(path)
    close_database()
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert 'id="robomp-config"' in page.text
    assert "__ROBOMP_CONFIG__" not in page.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/does-not-exist",
        "/assets/missing-abc.js",
        "/webhook/github",
        "/runs/a/b",
        f"/repos/{REPO}/extra",
        "/favicon.ico",
        "/index.html",
        "/static/app.js",
        "/.env",
    ],
)
def test_spa_fallback_404s_everything_else(settings: Settings, path: str) -> None:
    app = make_app(settings)
    with TestClient(app) as client:
        resp = client.get(path)
    close_database()
    assert resp.status_code in (404, 405), path
    assert "robomp-config" not in resp.text


def test_unknown_targets_and_bad_parameters_are_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    app = make_app(token_settings(monkeypatch))
    with TestClient(app, headers=AUTH) as client:
        tools = client.get("/api/runs/missing/tools")
        trace = client.get("/api/runs/missing/trace")
        stream = client.get("/api/runs/missing/trace/stream")
        log_stream = client.get("/api/logs/stream?cursor=not-a-cursor")
        log_level = client.get("/api/logs/stream?level=shouty")
        releases = client.get("/api/repos/evil/repo/releases")
        items_kind = client.get(f"/api/repos/{REPO}/items?kind=commit")
        labels = client.post("/api/setup/repos/evil/repo/labels", json={"dry_run": True}, headers=AUTH)
        triage_body = client.post("/api/triage", json={}, headers=AUTH)
    close_database()

    for resp in (tools, trace, stream, releases, labels):
        assert resp.status_code == 404, resp.url
    for resp in (log_stream, log_level, items_kind):
        assert resp.status_code == 400, resp.url
    assert triage_body.status_code == 422


def test_kind_filter_bounds_the_scan_by_inspected_rows(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        add_event(
            db,
            "followup",
            number=1,
            event_type="pull_request_review_comment",
            payload={"action": "created", "comment": {"user": {"login": "bob"}}},
        )
        for n in range(1100):  # newer noise: a full scan window of non-matching candidates
            add_event(db, f"noise-{n:04d}", number=2, action="labeled", state="skipped")
        first = client.get("/api/runs?include_skipped=true&kind=review_followup").json()
        second = client.get(f"/api/runs?include_skipped=true&kind=review_followup&cursor={first['next_cursor']}").json()
    close_database()

    assert first["runs"] == [] and first["next_cursor"] is not None
    assert _ids(second) == ["followup"]


def test_delivery_prefix_search_pages_chronologically(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        for n, delivery in enumerate(("manual-c", "manual-b", "manual-a"), start=1):  # id order != time order
            add_event(db, delivery, number=n)
        add_event(db, "other", number=9)
        first = client.get("/api/runs?q=manual-&limit=2").json()
        second = client.get(f"/api/runs?q=manual-&limit=2&cursor={first['next_cursor']}").json()
    close_database()

    assert _ids(first) == ["manual-a", "manual-b"]
    assert _ids(second) == ["manual-c"] and second["next_cursor"] is None


def test_mixed_case_repo_names_keep_their_state(settings: Settings) -> None:
    app = make_app(settings)
    cased = "Octo/Widget"
    with TestClient(app, headers=AUTH) as client:
        db = db_of(app)
        db.upsert_issue_index(index_entry(7))
        db.upsert_issue(key=f"{cased}#7", repo=cased, number=7, state="fixing")
        add_event(db, "cased", number=7, repo=cased)
        finish(db, "cased")
        db.upsert_release(repo=cased, tag="v1.0.0", version="1.0.0", current_sha="a" * 40, session_dir=None)
        items = client.get(f"/api/repos/{REPO}/items").json()
        repo = client.get(f"/api/repos/{REPO}").json()
        releases = client.get(f"/api/repos/{REPO}/releases").json()
        runs = client.get(f"/api/runs?repo={REPO}").json()
    close_database()

    (item,) = items["items"]
    assert item["robomp"]["state"] == "fixing"
    assert item["latest_run"]["delivery_id"] == "cased"
    assert repo["summary"]["handled"] == 1
    assert repo["summary"]["last_activity_at"] is not None
    assert [r["tag"] for r in releases["releases"]] == ["v1.0.0"]
    assert _ids(runs) == ["cased"]


def test_pr_comment_kind_follows_the_pull_request_marker(settings: Settings) -> None:
    app = make_app(settings)
    with TestClient(app, headers=AUTH) as client:
        add_event(
            db_of(app),
            "empty-marker",
            event_type="issue_comment",
            payload={"action": "created", "issue": {"number": 1, "pull_request": {}}},
        )
        body = client.get("/api/runs?kind=pr_comment").json()
    close_database()
    assert _ids(body) == ["empty-marker"]
    assert body["runs"][0]["kind"] == "pr_comment"


def test_the_shared_lane_never_reuses_a_manifest_lane_name(env, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from robomp.config import load_settings

    paths = []
    for name, repo in (("default", "octo/a"), ("shared", "octo/b")):
        path = tmp_path / name / "robomp.toml"
        path.parent.mkdir()
        path.write_text(f'name = "{name}"\n\n[repos."{repo}"]\n', encoding="utf-8")
        paths.append(path)
    cfg = load_settings(*paths)  # plus octo/widget from ROBOMP_REPO_ALLOWLIST, owned by neither
    cfg.ensure_paths()
    app = make_app(cfg)
    with TestClient(app, headers=AUTH) as client:
        lanes = client.get("/api/config").json()["lanes"]
    close_database()
    names = [lane["name"] for lane in lanes]
    assert len(set(names)) == len(names) == 3
    assert next(lane for lane in lanes if lane["manifest"] is None)["repos"] == [REPO]
