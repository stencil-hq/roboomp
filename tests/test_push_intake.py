"""Tests for pushed profile digests (RFC 002): the endpoint, queueing, lifecycle and prompt."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from robomp import persona, tasks
from robomp.config import Settings, load_settings, reset_settings_cache
from robomp.console import Console
from robomp.db import Database, IntakeItemRow
from robomp.git_ops import is_secret_env_key
from robomp.github_client import RepoInfo
from robomp.intake import IntakePoller, try_ack_intake_item
from robomp.push_intake import MAX_REPORT_BYTES, ProfileDigest, digest_prompt_fields, queue_digest
from robomp.redaction import Redactor
from robomp.repo_config import RepoProfile
from robomp.sandbox import LocalGitTransport, SandboxManager, Workspace
from robomp.server import create_app
from robomp.worker import TaskInputs, _build_prompt
from tests.test_intake import _init_bare_upstream

REPO = "octo/widget"
TOKEN = "push-token-0123456789abcdef0123456789abcdef"


def _digest(number: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "id": f"{number:032x}",
        "app": "widget",
        "build": "1.2.3 (abc1234)",
        "target": "macos-arm64",
        "since": 1_767_000_000,
        "until": 1_767_043_200,
        "report": f"# Report {number}\n\n| widget::grid::resize | 412 ms |\n",
    } | changes


@pytest.fixture
def cfg(env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    manifest = tmp_path / "robomp.toml"
    manifest.write_text(f'[repos."{REPO}"]\n', encoding="utf-8")
    monkeypatch.setenv("ROBOMP_CONFIG", str(manifest))
    monkeypatch.setenv("ROBOMP_REPO_ALLOWLIST", REPO)
    monkeypatch.setenv("ROBOMP_INTAKE_PUSH_TOKEN", TOKEN)
    reset_settings_cache()
    return load_settings()


@pytest.fixture
def client(cfg: Settings, db: Database) -> TestClient:
    app = create_app(cfg)
    app.state.bag = {"settings": cfg, "db": db, "console": Console(cfg, Redactor())}
    return TestClient(app)


def _push(client: TestClient, body: Any, *, token: str | None = TOKEN, path: str = f"/intake/{REPO}") -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.post(path, json=body, headers=headers)


def test_push_needs_the_repos_token(client: TestClient, db: Database) -> None:
    assert _push(client, _digest(), token=None).status_code == 401
    assert _push(client, _digest(), token=TOKEN[:-1]).status_code == 401
    # The token decides before the body does: a stranger learns nothing about the format.
    assert _push(client, {"nonsense": True}, token="x" * 40).status_code == 401
    assert _push(client, _digest(), path="/intake/octo/other").status_code == 404
    assert db.list_intake_items() == []
    assert _push(client, _digest()).json() == {"status": "queued"}


def test_push_is_off_without_a_token(client: TestClient, cfg: Settings) -> None:
    cfg._intake_tokens = {}
    assert _push(client, _digest()).status_code == 404


def test_push_token_is_a_secret_of_sane_length(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_secret_env_key("ROBOMP_INTAKE_PUSH_TOKEN")
    monkeypatch.setenv("ROBOMP_INTAKE_PUSH_TOKEN", "short")
    with pytest.raises(ValueError, match="at least 32 characters"):
        load_settings()


@pytest.mark.parametrize(
    "changes",
    [
        {"v": 2},
        {"id": "ABC"},
        {"report": ""},
        {"report": "é" * (MAX_REPORT_BYTES // 2 + 1)},
        {"since": 2, "until": 1},
        {"until": 1 << 60},
        {"since": "1767000000"},
    ],
)
def test_push_rejects_malformed_digests(client: TestClient, db: Database, changes: dict[str, Any]) -> None:
    response = _push(client, _digest(**changes))
    assert response.status_code == 422
    assert db.list_intake_items() == []


def test_push_stops_reading_an_oversized_body(client: TestClient) -> None:
    assert _push(client, _digest(report="x" * (5 * MAX_REPORT_BYTES))).status_code == 413


def test_push_accepts_fields_a_newer_sender_adds(client: TestClient) -> None:
    assert _push(client, _digest(windows=12)).status_code == 202


def test_only_the_newest_digest_waits(client: TestClient, db: Database) -> None:
    assert _push(client, _digest(1)).json() == {"status": "queued"}
    assert _push(client, _digest(1)).json() == {"status": "duplicate"}
    assert _push(client, _digest(2)).json() == {"status": "replaced"}
    [item] = db.list_intake_items()
    event = db.get_event(item.delivery_id)
    assert event is not None
    assert event.payload["diagnostic"]["report"].startswith("# Report 2")
    assert event.payload["intake_key"] == item.key

    # Once a run started on it, the next one waits behind it.
    db.set_intake_running(item.key)
    assert _push(client, _digest(3)).json() == {"status": "queued"}
    assert _push(client, _digest(2)).json() == {"status": "duplicate"}
    assert len(db.list_intake_items()) == 2


def test_digests_are_scrubbed(client: TestClient, db: Database) -> None:
    _push(client, _digest(report="| read (/Users/alice/secret/app.ts:3) | 9 ms |\n"))
    event = db.get_event(db.list_intake_items()[0].delivery_id)
    assert event is not None
    assert "alice" not in str(event.payload)


async def test_digests_never_talk_to_a_backend(cfg: Settings, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """With pull intake on as well, a digest must neither be renewed nor acknowledged there, nor use up its slots."""
    calls: list[str] = []

    def backend(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"items": []})

    db.upsert_intake_config(
        repo=REPO,
        enabled=True,
        base_url="https://intake.example.test/v1/widget",
        token="pull-token-0123456789abcdef",
        keep_existing_token=False,
        kinds=("crash",),
        poll_interval_seconds=300,
        heartbeat_interval_seconds=10,
        lease_seconds=60,
        max_inflight=1,
        draft_pr=False,
    )
    queue_digest(db, REPO, ProfileDigest.model_validate(_digest()))
    transport = httpx.MockTransport(backend)
    await IntakePoller(settings=cfg, db=db, transport=transport).tick()
    assert calls == ["/v1/widget/claim"]

    [item] = db.list_intake_items()
    pending = db.mark_intake_pending_ack(item.key, ack_status="dismissed", ack_resolution="not_actionable")
    assert pending is not None
    assert await try_ack_intake_item(settings=cfg, db=db, item=pending, transport=transport)
    assert calls == ["/v1/widget/claim"]
    assert db.list_intake_items()[0].state == "dismissed"


async def test_a_digest_run_gets_the_report_and_finishes_locally(
    cfg: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = _init_bare_upstream(tmp_path)

    class _GitHub:
        async def get_repo(self, name: str) -> RepoInfo:
            return RepoInfo(full_name=name, default_branch="main", clone_url=str(upstream), private=False)

    async def run(*, task_kind: str, inputs: TaskInputs) -> None:
        assert task_kind == "handle_intake" and inputs.intake is not None
        report = Path(inputs.intake.diagnostic["report_path"])
        assert report.read_text(encoding="utf-8").startswith("# Report 1")
        assert not report.is_relative_to(inputs.workspace.repo_dir)
        prompt = _build_prompt(
            "handle_intake", inputs, profile=RepoProfile(), comment=None, pr_number=None, review_payload=None
        )
        assert "| widget::grid::resize | 412 ms |" in prompt
        inputs.intake.pr_number = 7
        inputs.intake.pr_url = f"https://github.com/{REPO}/pull/7"
        inputs.intake.pr_title = "perf(grid): cached column widths"

    monkeypatch.setattr(tasks, "run_task", run)
    queue_digest(db, REPO, ProfileDigest.model_validate(_digest()))
    [item] = db.list_intake_items()
    event = db.get_event(item.delivery_id)
    assert event is not None
    transport = LocalGitTransport(token="")
    await tasks.handle_intake(
        settings=cfg,
        db=db,
        github=_GitHub(),  # type: ignore[arg-type]
        sandbox=SandboxManager(tmp_path / "workspaces", transport=transport),
        git_transport=transport,
        payload=event.payload,
        delivery_id=item.delivery_id,
    )
    [item] = db.list_intake_items()
    assert (item.state, item.pr_number, item.ack_note) == ("done", 7, "perf(grid): cached column widths")


@pytest.mark.parametrize("switched_off", ["pushed digests", "pulled items", "the whole repo"])
async def test_an_item_queued_before_intake_was_switched_off_is_handed_back(
    cfg: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switched_off: str
) -> None:
    async def run(**_kwargs: Any) -> None:
        raise AssertionError("must not start an agent")

    handed_back: list[tuple[str, str | None]] = []

    async def acknowledge(*, item: IntakeItemRow, **_kwargs: Any) -> bool:
        handed_back.append((item.key, item.ack_status))
        return True

    monkeypatch.setattr(tasks, "run_task", run)
    monkeypatch.setattr(tasks, "try_ack_intake_item", acknowledge)
    if switched_off == "pulled items":  # `[intake] enabled` defaults to false
        item = db.upsert_intake_item(
            key=f"{REPO}#intake:crash:1",
            repo=REPO,
            kind="crash",
            item_key="ab" * 16,
            claim_id="cd" * 16,
            lease_until=0,
            delivery_id="crash-1",
            workspace_id="diag-1",
        )
    else:
        queue_digest(db, REPO, ProfileDigest.model_validate(_digest()))
        [item] = db.list_intake_items()
        if switched_off == "pushed digests":
            cfg._intake_tokens = {}
        else:
            monkeypatch.setattr(Settings, "allows", lambda _self, _repo: False)
    transport = LocalGitTransport(token="")
    await tasks.handle_intake(
        settings=cfg,
        db=db,
        github=object(),  # type: ignore[arg-type]
        sandbox=SandboxManager(tmp_path / "workspaces", transport=transport),
        git_transport=transport,
        payload={"intake_key": item.key},
        delivery_id=item.delivery_id,
    )
    assert handed_back == [(item.key, "release")]


def test_prompt_lists_what_earlier_digests_led_to(cfg: Settings, db: Database) -> None:
    outcomes: list[dict[str, Any]] = [
        {
            "ack_status": "done",
            "ack_resolution": "pr_opened",
            "pr_number": 7,
            "pr_url": f"https://github.com/{REPO}/pull/7",
            "ack_note": "perf(grid): cached column widths",
        },
        {"ack_status": "dismissed", "ack_resolution": "not_actionable", "ack_note": "widget::idle only waits"},
    ]
    for number, outcome in enumerate(outcomes, start=1):
        assert queue_digest(db, REPO, ProfileDigest.model_validate(_digest(number))) == "queued"
        key = next(item.key for item in db.list_intake_items() if item.state == "queued")
        db.mark_intake_pending_ack(key, **outcome)
        db.mark_intake_acked(key, final_state="done" if outcome["ack_status"] == "done" else "dismissed")

    long_report = "# Report\n" + "".join(f"| widget::f{i} | {i} ms |\n" for i in range(4000))
    queue_digest(db, REPO, ProfileDigest.model_validate(_digest(9, report=long_report)))
    item = next(item for item in db.list_intake_items() if item.state == "queued")
    event = db.get_event(item.delivery_id)
    assert event is not None
    root = Path("/data/workspaces/octo__widget__diag-1")
    fields = digest_prompt_fields(
        db, REPO, event.payload["diagnostic"], report_path=str(root / "context" / "profile_digest.md")
    )
    prompt = persona.kickoff_digest(
        repo=RepoInfo(full_name=REPO, default_branch="main", clone_url="https://example.invalid/r.git", private=False),
        workspace=Workspace(
            root=root,
            repo_dir=root / "repo",
            session_dir=root / ".omp-session",
            context_dir=root / "context",
            artifacts_dir=root / "artifacts",
            branch="farm/1/optimize-perf",
            repo_full_name=REPO,
            issue_number="diag-1",
        ),
        diagnostic=fields,
        profile=RepoProfile(),
    )
    assert f"https://github.com/{REPO}/pull/7: perf(grid): cached column widths" in prompt
    assert "widget::idle only waits" in prompt
    assert "| widget::f1 | 1 ms |" in prompt
    # The rest is in the file, cut between lines.
    assert "| widget::f3999 |" not in prompt
    assert "ms |\n\n(cut here; the file has the rest)" in prompt
    assert item.item_key not in prompt
