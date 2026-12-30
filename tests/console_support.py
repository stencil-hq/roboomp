"""Shared setup for the console API tests (`tests/test_console_*.py`)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from robomp.config import Settings, reset_settings_cache
from robomp.db import Database, EventState, get_database, issue_key
from robomp.github_client import (
    GitHubClient,
    GitHubError,
    HookInfo,
    IssueIndexEntry,
    IssueInfo,
    PullRequestInfo,
    RepoAccess,
    RepoInfo,
    RepoInvitation,
    RepoLabelInfo,
)
from robomp.server import create_app
from tests.paused_pool import PausedPool, PausedPoolFactory

TOKEN = "console-token"
AUTH = {"X-Robomp-Replay-Token": TOKEN}
REPO = "octo/widget"


def token_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    """Settings with the replay token (console actions) enabled plus any extra env."""
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", TOKEN)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    return cfg


def make_app(settings: Settings, *, auth: bool = True) -> FastAPI:
    """The app with a paused pool; `auth` configures the replay token `AUTH` carries (if none is set)."""
    if auth and settings.replay_token is None:
        settings.replay_token = SecretStr(TOKEN)
    return create_app(settings, pool_factory=PausedPoolFactory())


def open_or_locked(settings: Settings, *, is_open: bool) -> tuple[FastAPI, dict[str, str]]:
    """The app and the headers a script sends: with the console open to everyone, or locked by the token."""
    settings.agent_firewall = is_open
    return make_app(settings, auth=not is_open), {"X-Robomp-Console": "1"} if is_open else AUTH


def pool_of(app: FastAPI) -> PausedPool:
    return app.state.bag["pool"]


def db_of(app: FastAPI) -> Database:
    return app.state.bag["db"]


def install_forge(
    app: FastAPI, handler: Callable[[httpx.Request], httpx.Response], *, webhook_secret: str | None = None
) -> None:
    """Swap the app's forge backend for a direct client answering from `handler`."""
    app.state.bag["github"] = GitHubClient(
        "token", transport=httpx.MockTransport(handler), webhook_secret=webhook_secret
    )


def add_event(
    db: Database,
    delivery_id: str,
    *,
    number: int = 1,
    event_type: str = "issues",
    action: str = "opened",
    state: EventState = "queued",
    repo: str = REPO,
    title: str | None = None,
    payload: dict[str, Any] | None = None,
    last_error: str | None = None,
) -> None:
    body: dict[str, Any] = payload or {
        "action": action,
        "issue": {
            "number": number,
            "title": title or f"issue {number}",
            "html_url": f"https://github.com/{repo}/issues/{number}",
            "user": {"login": "alice"},
        },
        "repository": {"full_name": repo},
    }
    db.record_event(
        delivery_id=delivery_id,
        event_type=event_type,
        repo=repo,
        issue_key=issue_key(repo, number),
        payload=body,
        state=state,
        last_error=last_error,
    )


def finish(db: Database, delivery_id: str, state: EventState = "done", error: str | None = None) -> None:
    """Claim `delivery_id` (it must be the next claimable event) and mark it finished."""
    claimed = db.claim_next_event()
    assert claimed is not None and claimed.delivery_id == delivery_id, claimed
    db.mark_event(delivery_id, state, error=error)


def index_entry(number: int, *, is_pr: bool = False, state: str = "open", updated_at: str = "") -> IssueIndexEntry:
    return IssueIndexEntry(
        repo=REPO,
        number=number,
        is_pull_request=is_pr,
        title=f"{'pr' if is_pr else 'issue'} {number}",
        body="",
        state=state,
        state_reason="",
        merged_at="",
        author="alice",
        labels=("bug",),
        comments=0,
        created_at="2026-01-01T00:00:00Z",
        updated_at=updated_at or f"2026-01-{number:02d}T00:00:00Z",
        html_url=f"https://github.com/{REPO}/issues/{number}",
    )


def database(settings: Settings) -> Database:
    return get_database(settings.sqlite_path)


@dataclass
class FakeForge:
    """In-memory forge backend for the console endpoints; records every write."""

    entries: list[IssueIndexEntry] = field(default_factory=list)
    labels: list[RepoLabelInfo] = field(default_factory=list)
    hooks: list[HookInfo] = field(default_factory=list)
    invitations: list[RepoInvitation] = field(default_factory=list)
    access: RepoAccess | None = None
    issue_error: GitHubError | None = None
    pr_issues: set[int] = field(default_factory=set)
    ensured_labels: list[str] = field(default_factory=list)
    ensured_hooks: list[str] = field(default_factory=list)
    accepted: list[int] = field(default_factory=list)
    reactions: list[tuple[str, int]] = field(default_factory=list)
    issue_fetches: list[int] = field(default_factory=list)

    async def get_authenticated_login(self) -> str:
        return "robomp-bot"

    async def get_repo(self, repo: str) -> RepoInfo:
        return RepoInfo(full_name=repo, default_branch="main", clone_url=f"https://x/{repo}.git", private=False)

    async def get_issue(self, repo: str, number: int) -> IssueInfo:
        self.issue_fetches.append(number)
        if self.issue_error is not None:
            raise self.issue_error
        title = next((e.title for e in self.entries if e.number == number), f"issue {number}")
        return IssueInfo(repo, number, title, "body", "open", "alice", (), is_pull_request=number in self.pr_issues)

    async def list_issue_index_entries(
        self, repo: str, *, state: str = "all", since: str | None = None, page: int = 1, per_page: int = 100
    ) -> list[IssueIndexEntry]:
        return self.entries[(page - 1) * per_page : page * per_page]

    async def list_open_pull_requests(self, repo: str) -> list[PullRequestInfo]:
        return [
            PullRequestInfo(
                repo, e.number, e.html_url, f"topic-{e.number}", "main", "open", author=e.author, head_repo=repo
            )
            for e in self.entries
            if e.is_pull_request and e.state == "open"
        ]

    async def add_reaction(self, repo: str, *, subject: str, subject_id: int, content: str) -> None:
        self.reactions.append((subject, subject_id))

    async def list_repo_labels(self, repo: str) -> list[RepoLabelInfo]:
        return list(self.labels)

    async def ensure_repo_label(self, repo: str, *, name: str, color: str, description: str = "") -> str:
        self.ensured_labels.append(name)
        return "created"

    async def get_repo_access(self, repo: str) -> RepoAccess:
        if self.access is None:
            raise GitHubError(404, "Not Found")
        return self.access

    async def list_hooks(self, repo: str) -> list[HookInfo]:
        return list(self.hooks)

    async def list_repo_invitations(self) -> list[RepoInvitation]:
        return list(self.invitations)

    async def ensure_webhook(self, repo: str, *, url: str) -> HookInfo:
        self.ensured_hooks.append(url)
        return HookInfo(id=7, url=url, events=("issues",), active=True)

    async def accept_invitation_for_repo(self, repo: str) -> bool:
        match = next((inv for inv in self.invitations if inv.repo == repo), None)
        if match is None:
            return False
        self.accepted.append(match.id)
        return True
