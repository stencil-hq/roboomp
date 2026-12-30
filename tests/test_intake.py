"""Tests for pull-based intake config, client/poller, console setup/progress API, host tools, and prompts."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from robomp import console, host_tools, persona
from robomp.config import load_settings, reset_settings_cache
from robomp.db import Database
from robomp.git_ops import drop_secret_env, is_secret_env_key
from robomp.github_client import IssueInfo, PullRequestInfo, RepoInfo
from robomp.host_tools import IntakeToolContext, ToolBindings
from robomp.intake import (
    IntakeClient,
    IntakePoller,
    intake_staging_dir,
    resolve_intake_runtime,
    try_ack_intake_item,
)
from robomp.redaction import Redactor
from robomp.repo_config import IntakeConfig, RepoProfile
from robomp.sandbox import LocalGitTransport, SandboxManager, Workspace
from robomp.server import create_app
from robomp.worker import _build_extra_env


def _write_intake_manifest(tmp_path: Path, *, extra: str = "") -> Path:
    path = tmp_path / "robomp.toml"
    path.write_text(
        f"""
[repos."octo/widget".intake]
enabled = true
url_env = "ROBOMP_INTAKE_URL_WIDGET"
token_env = "ROBOMP_INTAKE_TOKEN_WIDGET"
kinds = ["crash", "performance"]
poll_interval_seconds = 60
heartbeat_interval_seconds = 60
lease_seconds = 600
max_inflight = 2
{extra}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return path


def _gz_trace() -> bytes:
    events = [
        {
            "name": "render_frame",
            "cat": "render",
            "ph": "X",
            "ts": 1_700_000_000_000,
            "dur": 28_000,
            "pid": 1,
            "tid": 1,
            "args": {"title": "secret-pane", "rows": 30},
        }
    ]
    return gzip.compress(json.dumps(events).encode("utf-8"))


def test_intake_config_and_secret_scrubbing(env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _write_intake_manifest(tmp_path)
    base_url = "https://intake.example.test/v1/widget"
    secret_token = "scoped-intake-bearer-token-0123456789abcdef"
    monkeypatch.setenv("ROBOMP_INTAKE_URL_WIDGET", base_url + "/")
    monkeypatch.setenv("ROBOMP_INTAKE_TOKEN_WIDGET", secret_token)
    reset_settings_cache()

    cfg = load_settings(manifest)
    assert cfg.any_intake_enabled() is True
    assert cfg.intake_base_url_for_repo("octo/widget") == base_url
    assert cfg.intake_token_for_repo("octo/widget") == secret_token
    assert is_secret_env_key("ROBOMP_INTAKE_URL_WIDGET")
    assert is_secret_env_key("ROBOMP_INTAKE_TOKEN_WIDGET")

    child_env = _build_extra_env(cfg)
    assert child_env["ROBOMP_INTAKE_URL_WIDGET"] == ""
    assert child_env["ROBOMP_INTAKE_TOKEN_WIDGET"] == ""

    drop_secret_env()
    assert "ROBOMP_INTAKE_URL_WIDGET" not in os.environ
    assert "ROBOMP_INTAKE_TOKEN_WIDGET" not in os.environ
    assert cfg.intake_base_url_for_repo("octo/widget") == base_url
    assert cfg.intake_token_for_repo("octo/widget") == secret_token


def test_intake_config_rejects_empty_kinds_when_enabled() -> None:
    with pytest.raises(ValueError, match="kinds"):
        IntakeConfig(enabled=True, kinds=())


@pytest.mark.asyncio
async def test_intake_poller_claim_stage_heartbeat_and_pending_ack_retry(
    env: None, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_intake_manifest(tmp_path)
    base_url = "https://intake.example.test/v1/widget"
    token = "scoped-intake-bearer-token-0123456789abcdef"
    monkeypatch.setenv("ROBOMP_INTAKE_URL_WIDGET", base_url)
    monkeypatch.setenv("ROBOMP_INTAKE_TOKEN_WIDGET", token)
    reset_settings_cache()
    cfg = load_settings(manifest)
    cfg.ensure_paths()

    perf_key = "ab" * 16
    claim_id = "cd" * 16
    requests_seen: list[tuple[str, str, str | None]] = []
    complete_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal complete_calls
        requests_seen.append((request.method, str(request.url), request.headers.get("Authorization")))
        assert request.headers.get("Authorization") == f"Bearer {token}"
        url = str(request.url)
        if url == f"{base_url}/claim":
            body = json.loads(request.content)
            assert body["limit"] == 2
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "kind": "performance",
                            "key": perf_key,
                            "claim_id": claim_id,
                            "lease_until": int(time.time()) + 60,
                            "version": "1.0.0",
                            "target": "macos-arm64",
                            "commit": "1234567890abcdef",
                            "channel": "stable",
                            "process": "widget",
                            "system": {"os": "macos", "gpu": "Apple M3", "hostname": "alice-host"},
                            "log": "slow frame at /Users/alice/app\n",
                            "performance": {"trace_ms": 15000, "trace_bytes": 512},
                        }
                    ]
                },
            )
        if url == f"{base_url}/items/performance/{perf_key}/trace.json.gz":
            return httpx.Response(200, content=_gz_trace(), headers={"Content-Type": "application/gzip"})
        if url == f"{base_url}/items/performance/{perf_key}/heartbeat":
            return httpx.Response(200, json={"lease_until": int(time.time()) + 600})
        if url == f"{base_url}/items/performance/{perf_key}/complete":
            complete_calls += 1
            if complete_calls == 1:
                return httpx.Response(503, json={"error": "unavailable"})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "not_found"})

    transport = httpx.MockTransport(handler)
    poller = IntakePoller(settings=cfg, db=db, transport=transport)

    queued = await poller.tick()
    assert queued == 1

    active = db.list_active_intake_items("octo/widget")
    assert len(active) == 1
    row = active[0]
    assert row.kind == "performance"
    assert row.item_key == perf_key
    assert row.claim_id == claim_id

    stage_dir = intake_staging_dir(cfg.workspace_root, row.workspace_id)
    trace_text = (stage_dir / "profile_trace.json").read_text(encoding="utf-8")
    log_text = (stage_dir / "diagnostic_log.txt").read_text(encoding="utf-8")
    assert "secret-pane" not in trace_text
    assert "alice" not in log_text
    assert (stage_dir / "profile_summary.md").is_file()

    events = db.list_events(limit=10)
    assert len(events) == 1
    assert events[0].event_type == "intake"
    payload_str = json.dumps(events[0].payload)
    assert perf_key not in payload_str
    assert claim_id not in payload_str
    assert base_url not in payload_str
    assert "alice" not in payload_str

    await poller.tick()
    assert any(path.endswith("/heartbeat") for _, path, _ in requests_seen)

    pending = db.mark_intake_pending_ack(
        row.key,
        ack_status="done",
        ack_resolution="pr_opened",
        pr_number=99,
        pr_url="https://github.com/octo/widget/pull/99",
    )
    assert pending is not None
    assert await try_ack_intake_item(settings=cfg, db=db, item=pending, transport=transport) is False
    still_pending = db.get_intake_item(row.key)
    assert still_pending is not None and still_pending.state == "pending_ack"

    await poller.tick()
    done_row = db.get_intake_item(row.key)
    assert done_row is not None and done_row.state == "done"
    assert complete_calls == 2


def _init_bare_upstream(tmp_path: Path) -> Path:
    bare = tmp_path / "upstream.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "seed"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "seed@example.invalid"], check=True)
    (seed / "app.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "app.txt"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)
    return bare


class _StubGitHub:
    def __init__(self) -> None:
        self.opened_prs: list[dict[str, Any]] = []

    async def open_pull_request(
        self,
        *,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
        maintainer_can_modify: bool = True,
    ) -> PullRequestInfo:
        self.opened_prs.append({"repo": repo, "head": head, "base": base, "title": title, "body": body, "draft": draft})
        return PullRequestInfo(
            repo=repo,
            number=77,
            title=title,
            body=body,
            state="open",
            html_url=f"https://github.com/{repo}/pull/77",
            head_ref=head,
            head_sha="0" * 40,
            head_repo=repo,
            base_ref=base,
            author="robomp-bot",
            draft=draft,
        )


def test_intake_host_tools_pr_guard_and_dismiss(env: None, db: Database, tmp_path: Path) -> None:
    bare = _init_bare_upstream(tmp_path)
    sandbox = SandboxManager(tmp_path / "workspaces", transport=LocalGitTransport(token=""))
    ws = sandbox.ensure_workspace(
        repo="octo/widget",
        number="diag-a1b2c3d4",
        title="fix-crash",
        clone_url=str(bare),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    (ws.repo_dir / "app.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "app.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "commit", "-m", "fix: guard zero width"], check=True, capture_output=True
    )

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        github = _StubGitHub()
        secret_key = "ef" * 32
        ictx = IntakeToolContext(
            key="octo/widget#intake:crash:a1b2c3d4",
            kind="crash",
            repo="octo/widget",
            workspace_id="diag-a1b2c3d4",
            forbidden_tokens=(secret_key, "intake.private.example"),
        )
        bindings = ToolBindings(
            db=db,
            github=github,  # type: ignore[arg-type]
            git_transport=LocalGitTransport(token=""),
            repo=RepoInfo(full_name="octo/widget", default_branch="main", clone_url=str(bare), private=False),
            issue=None,
            workspace=ws,
            loop=loop,
            author_name="robomp-bot",
            author_email="robomp-bot@example.invalid",
            intake=ictx,
            repo_profile=RepoProfile(),
        )
        tools = {tool.name: tool for tool in host_tools.build(bindings)}
        open_pr = tools["gh_open_pr"]
        dismiss = tools["dismiss_diagnostic"]

        class _Ctx:
            tool_call_id = "call-1"

        slug = {"branch_slug": "guard-zero-width"}
        for bad_body in (
            "## Repro\nFrom user report.\n## Cause\nx\n## Fix\ny\n## Verification\nz",
            f"## Repro\nKey {secret_key}\n## Cause\nx\n## Fix\ny\n## Verification\nz",
            "## Repro\nPath /Users/alice/app\n## Cause\nx\n## Fix\ny\n## Verification\nz",
        ):
            with pytest.raises(Exception, match="privacy/hygiene"):
                open_pr.execute({"title": "fix: guard zero width", "body": bad_body, **slug}, _Ctx())  # type: ignore[arg-type]

        clean_body = "## Repro\nRegression test.\n## Cause\nZero width.\n## Fix\nGuard.\n## Verification\nPassed."
        placeholder = ws.branch
        for bad_slug in ({}, {"branch_slug": "Guard Zero"}, {"branch_slug": f"guard-{secret_key}"}):
            with pytest.raises(Exception, match="branch_slug|privacy/hygiene"):
                open_pr.execute({"title": "fix: guard zero width", "body": clean_body, **bad_slug}, _Ctx())  # type: ignore[arg-type]
        assert ws.branch == placeholder

        res = open_pr.execute({"title": "fix: guard zero width", "body": clean_body, **slug}, _Ctx())  # type: ignore[arg-type]
        assert "#77" in res
        assert ictx.pr_number == 77
        assert ictx.pr_url == "https://github.com/octo/widget/pull/77"
        named = placeholder.rsplit("/", 1)[0] + "/guard-zero-width"
        assert ws.branch == named
        assert [pr["head"] for pr in github.opened_prs] == [named]
        pushed = subprocess.run(
            ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)", "refs/heads/farm"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        assert pushed == [f"refs/heads/{named}"]
        pr_issue = db.find_issue_by_pr("octo/widget", 77)
        assert pr_issue is not None
        assert pr_issue.branch == named
        # Once origin has the branch, another name would strand what was pushed.
        host_tools._name_intake_branch(bindings, slug, "another-name")
        assert ws.branch == named

        (ws.repo_dir / "app.txt").write_text("v3\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws.repo_dir), "add", "app.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(ws.repo_dir), "commit", "-m", "fix: per user report from alice@example.com"],
            check=True,
            capture_output=True,
        )
        with pytest.raises(Exception, match="commit message"):
            open_pr.execute({"title": "fix: clean title", "body": clean_body, **slug}, _Ctx())  # type: ignore[arg-type]

        # The agent may push before it opens the PR: its commits are checked there too.
        with pytest.raises(Exception, match="commit message"):
            tools["gh_push_branch"].execute({}, _Ctx())  # type: ignore[arg-type]

        promoted = sandbox.promote_workspace(repo="octo/widget", from_id="diag-a1b2c3d4", to_number=77)
        assert promoted is not None
        assert promoted == sandbox.workspace_root("octo/widget", 77)
        assert not sandbox.workspace_root("octo/widget", "diag-a1b2c3d4").exists()

        # A follow-up run on that PR has no intake context but resumes the same session.
        db.upsert_intake_item(
            key=ictx.key,
            repo="octo/widget",
            kind="crash",
            item_key=secret_key,
            claim_id="8b" * 16,
            lease_until=0,
            delivery_id="intake:crash:followup",
            workspace_id="diag-a1b2c3d4",
            state="running",
        )
        db.mark_intake_pending_ack(ictx.key, ack_status="done", ack_resolution="pr_opened", pr_number=77)
        repo_dir = promoted / "repo"
        pr = IssueInfo(
            repo="octo/widget",
            number=77,
            title="fix: guard zero width",
            body=clean_body,
            state="open",
            author="robomp-bot",
            labels=(),
            is_pull_request=True,
        )
        workspace = replace(ws, root=promoted, repo_dir=repo_dir, issue_number=77)
        followup = replace(bindings, intake=None, issue=pr, workspace=workspace)
        followup_tools = {tool.name: tool for tool in host_tools.build(followup)}
        for leak in ("The log ends after the window opens.", f"See {secret_key}."):
            with pytest.raises(Exception, match="privacy/hygiene"):
                followup_tools["gh_post_comment"].execute({"body": leak, "number": 77}, _Ctx())  # type: ignore[arg-type]
        with pytest.raises(Exception, match="commit message"):
            followup_tools["gh_push_branch"].execute({}, _Ctx())  # type: ignore[arg-type]
        # The same words from a maintainer are not the bot's to reword.
        author = ["--author", "Alice <alice@example.com>"]
        subprocess.run(
            ["git", "-C", str(repo_dir), "commit", "--amend", "--no-edit", *author], check=True, capture_output=True
        )
        host_tools._enforce_public_text(followup, "gh_push_branch", {}, commits=True)
        # Not being able to check is not a pass.
        broken = replace(followup, repo=replace(followup.repo, default_branch="no-such-branch"))
        with pytest.raises(Exception, match="cannot read"):
            host_tools._enforce_public_text(broken, "gh_push_branch", {}, commits=True)
        # Ordinary pull requests are none of this check's business.
        other = replace(followup, workspace=replace(followup.workspace, issue_number=78))
        host_tools._enforce_public_text(other, "gh_post_comment", {}, "The log ends after the user report.")

        dismiss_res = dismiss.execute(
            {"resolution": "already_fixed", "reason": "Fixed in commit abc1234 on main."},
            _Ctx(),  # type: ignore[arg-type]
        )
        assert "already_fixed" in dismiss_res
        assert ictx.dismissed_resolution == "already_fixed"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def test_intake_prompts_validate_and_stay_clean() -> None:
    profile = RepoProfile()
    assert persona.validate_prompts(profile) == []

    ws_root = Path("/data/workspaces/octo__widget__diag-12345678")
    ws = Workspace(
        root=ws_root,
        repo_dir=ws_root / "repo",
        session_dir=ws_root / ".omp-session",
        context_dir=ws_root / "context",
        artifacts_dir=ws_root / "artifacts",
        branch="farm/12345678/fix-crash",
        repo_full_name="octo/widget",
        issue_number="diag-12345678",
    )
    repo = RepoInfo(
        full_name="octo/widget",
        default_branch="main",
        clone_url="https://example.invalid/repo.git",
        private=False,
    )
    sys_prompt = persona.system_append_intake(repo=repo, workspace=ws, bot_login="robomp-bot", profile=profile)
    crash_prompt = persona.kickoff_crash(
        repo=repo,
        workspace=ws,
        diagnostic={
            "target": "macos-arm64",
            "version": "1.0.0",
            "commit": "abcdef123456",
            "process": "widget",
            "thread": "main",
            "location": "src/grid.rs:88:5",
            "system": "- `os`: macos",
            "message": "index out of bounds",
            "backtrace": "#00 widget::grid::resize (src/grid.rs:88:5)",
            "log_path": "",
        },
        profile=profile,
    )
    perf_prompt = persona.kickoff_performance(
        repo=repo,
        workspace=ws,
        diagnostic={
            "target": "macos-arm64",
            "version": "1.0.0",
            "commit": "abcdef123456",
            "process": "widget",
            "trace_ms": "15000",
            "system": "- `os`: macos",
            "profile_summary": "- Events: 42",
            "trace_path": str(ws.context_dir / "profile_trace.json"),
            "summary_path": str(ws.context_dir / "profile_summary.md"),
            "log_path": "",
        },
        profile=profile,
    )
    for rendered in (sys_prompt, crash_prompt, perf_prompt):
        lower = rendered.lower()
        for word in ("pii", "user report", "submitted", "submission", "telemetry", "beta tester", "stencil"):
            assert word not in lower


def test_console_run_kind_recognizes_intake_events() -> None:
    assert console.run_kind("intake", "crash", on_pull_request=False, protects_repo_config=False) == "crash"
    assert console.run_kind("intake", "performance", on_pull_request=False, protects_repo_config=False) == "performance"


@pytest.mark.asyncio
async def test_intake_probe_and_console_setup_and_progress_endpoints(
    env: None, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _backend(req: httpx.Request) -> httpx.Response:
        # Backends reject malformed keys before they look up the claim.
        if not re.fullmatch(r"/v1/widget/items/crash/[0-9a-f]{64}/heartbeat", req.url.path):
            return httpx.Response(400, json={"error": "invalid item"})
        if not re.fullmatch(r"[0-9a-f]{32}", json.loads(req.content)["claim_id"]):
            return httpx.Response(400, json={"error": "invalid claim_id"})
        return httpx.Response(409, json={"error": "claim_lost"})

    probe_ok_transport = httpx.MockTransport(_backend)
    ok_res = await IntakeClient(
        base_url="https://intake.example.test/v1/widget",
        token="valid-token-0123456789abcdef",
        transport=probe_ok_transport,
    ).probe()
    assert ok_res.ok is True
    assert ok_res.status == 409

    probe_bad_transport = httpx.MockTransport(lambda _req: httpx.Response(401, json={"error": "unauthorized"}))
    bad_res = await IntakeClient(
        base_url="https://intake.example.test/v1/widget",
        token="wrong-token-0123456789abcdef",
        transport=probe_bad_transport,
    ).probe()
    assert bad_res.ok is False
    assert bad_res.status == 401

    manifest = _write_intake_manifest(tmp_path)
    env_url = "https://env-intake.example.test/v1/widget"
    env_tok = "env-secret-token-0123456789abcdef"
    monkeypatch.setenv("ROBOMP_INTAKE_URL_WIDGET", env_url)
    monkeypatch.setenv("ROBOMP_INTAKE_TOKEN_WIDGET", env_tok)
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", "console-test-token")
    monkeypatch.setenv("ROBOMP_SQLITE_PATH", str(db.path))
    reset_settings_cache()
    cfg = load_settings(manifest)
    cfg.ensure_paths()

    from robomp.console import Console

    app = create_app(cfg)
    app.state.bag = {
        "settings": cfg,
        "db": db,
        "github": _StubGitHub(),
        "console": Console(cfg, Redactor()),
        "intake_poller": IntakePoller(settings=cfg, db=db),
    }
    client = TestClient(app)

    unlock = client.post("/api/session", json={"token": "console-test-token"})
    assert unlock.status_code == 200
    headers = {"X-Robomp-Console": "1"}

    resp = client.get("/api/setup/intake")
    assert resp.status_code == 200
    assert env_tok not in resp.text
    assert env_url not in resp.text
    row = resp.json()["repos"][0]
    assert row["repo"] == "octo/widget"
    assert row["url_source"] == "env"
    assert row["token_source"] == "env"
    assert row["base_url"] is None

    # The env token must not follow a URL typed into the console.
    other_url = "https://elsewhere.example.test/v1/widget"
    save_path = "/api/setup/intake/octo/widget"
    assert client.post(f"{save_path}/test", headers=headers, json={"base_url": other_url}).status_code == 400
    assert client.post(save_path, headers=headers, json={"enabled": True, "base_url": other_url}).status_code == 400
    assert db.get_intake_config("octo/widget") is None

    ui_url = "https://ui-intake.example.test/v2/widget"
    ui_tok = "ui-secret-token-fedcba9876543210"
    save = client.post(
        "/api/setup/intake/octo/widget",
        headers=headers,
        json={
            "enabled": True,
            "base_url": ui_url,
            "token": ui_tok,
            "kinds": ["crash"],
            "poll_interval_seconds": 120,
            "heartbeat_interval_seconds": 120,
            "lease_seconds": 900,
            "max_inflight": 3,
            "draft_pr": True,
        },
    )
    assert save.status_code == 200
    assert ui_tok not in save.text
    saved = save.json()["repo"]
    assert saved["config_source"] == "ui"
    assert saved["base_url"] == ui_url
    assert saved["token_source"] == "ui"
    assert saved["kinds"] == ["crash"]
    assert saved["draft_pr"] is True
    assert (os.stat(db.path).st_mode & 0o777) == 0o600

    save2 = client.post(
        "/api/setup/intake/octo/widget",
        headers=headers,
        json={
            "enabled": True,
            "base_url": ui_url,
            "kinds": ["crash", "performance"],
            "poll_interval_seconds": 180,
            "heartbeat_interval_seconds": 180,
            "lease_seconds": 900,
            "max_inflight": 2,
            "draft_pr": False,
        },
    )
    assert save2.status_code == 200
    rt = resolve_intake_runtime(cfg, db, "octo/widget")
    assert rt.token == ui_tok
    assert rt.base_url == ui_url
    assert rt.kinds == ("crash", "performance")

    # Nor may the stored one, and dropping it must not hand that URL the env token.
    assert client.post(save_path, headers=headers, json={"enabled": True, "base_url": other_url}).status_code == 400
    assert resolve_intake_runtime(cfg, db, "octo/widget").base_url == ui_url
    cleared = client.post(save_path, headers=headers, json={"enabled": True, "clear_token": True})
    assert cleared.status_code == 200
    assert cleared.json()["repo"]["token_source"] == "none"
    assert resolve_intake_runtime(cfg, db, "octo/widget").token is None

    secret_item_key = "9a" * 16
    secret_claim_id = "8b" * 16
    db.upsert_intake_item(
        key="octo/widget#intake:crash:1122334455",
        repo="octo/widget",
        kind="crash",
        item_key=secret_item_key,
        claim_id=secret_claim_id,
        lease_until=int(time.time()) + 600,
        delivery_id="intake:crash:testdeliv1",
        workspace_id="diag-1122334455",
        state="running",
    )
    db.record_event(
        delivery_id="intake:crash:testdeliv1",
        event_type="intake",
        repo="octo/widget",
        issue_key="octo/widget#intake:crash:1122334455",
        payload={
            "action": "crash",
            "intake_key": "octo/widget#intake:crash:1122334455",
            "diagnostic": {
                "kind": "crash",
                "target": "macos-arm64",
                "version": "1.2.3",
                "crash": {"location": "src/grid.rs:88:5", "message": "index out of bounds"},
            },
        },
    )

    intake_resp = client.get("/api/intake")
    assert intake_resp.status_code == 200
    assert secret_item_key not in intake_resp.text
    assert secret_claim_id not in intake_resp.text
    intake_json = intake_resp.json()
    assert intake_json["summary"]["active"] == 1
    assert intake_json["summary"]["running"] == 1
    assert len(intake_json["items"]) == 1
    assert intake_json["items"][0]["summary"] == "src/grid.rs:88:5"
    assert intake_json["items"][0]["target"] == "macos-arm64"

    reset = client.delete("/api/setup/intake/octo/widget", headers=headers)
    assert reset.status_code == 200
    assert reset.json()["repo"]["config_source"] == "config"
    assert reset.json()["repo"]["url_source"] == "env"
