"""Manually enqueue an issue as if a webhook arrived.

Shared by the `robomp triage` CLI and the console's POST /api/triage.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from robomp.db import INACTIVE_EVENT_STATES, Database, EventRow, issue_key
from robomp.github_backend import GitHubBackend
from robomp.github_client import IssueIndexEntry, IssueInfo, RepoInfo

if TYPE_CHECKING:
    from robomp.config import Settings

_ISSUE_REF = re.compile(r"^(?P<owner>[^/\s]+)/(?P<repo>[^#\s]+)#(?P<number>\d+)$")
_ISSUE_PATH = r"(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/issues/(?P<number>\d+)(?:[/?#].*)?$"
_ISSUE_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/" + _ISSUE_PATH)


def _forge_issue_url(web_url: str) -> re.Pattern[str] | None:
    """Issue-URL pattern for a configured forge web root, or None if unparsable."""
    raw = web_url.strip()
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    port = f"(?::{parsed.port})?" if parsed.port else ""
    prefix = parsed.path.strip("/")
    prefix_re = re.escape(prefix) + "/" if prefix else ""
    return re.compile(
        r"^(?:https?://)?(?:www\.)?" + re.escape(host) + port + "/" + prefix_re + _ISSUE_PATH, re.IGNORECASE
    )


class InvalidIssueRef(ValueError):
    """Raised when the user-supplied issue reference can't be parsed."""


class ManualTriageError(ValueError):
    """Raised when a live GitHub issue cannot be manually triaged."""


class ManualTriageConflict(RuntimeError):
    """Raised when a stable manual delivery id is already active."""

    def __init__(self, delivery_id: str, state: str) -> None:
        self.delivery_id = delivery_id
        self.state = state
        super().__init__(f"{delivery_id} is already {state}")


class ManualTriageTimeout(TimeoutError):
    """Raised when a manual CLI waiter stops before terminal state."""

    def __init__(self, delivery_id: str, state: str, timeout_seconds: float) -> None:
        self.delivery_id = delivery_id
        self.state = state
        self.timeout_seconds = timeout_seconds
        super().__init__(f"{delivery_id} did not reach a terminal state within {timeout_seconds:g}s (state={state})")


def parse_issue_ref(
    ref: str, *, web_url: str = "https://github.com", settings: Settings | None = None
) -> tuple[str, int]:
    """Parse `owner/repo#NN` or an issue URL on the repo's configured forge."""
    cleaned = ref.strip()
    match = _ISSUE_REF.match(cleaned)
    if match is None and settings is not None and settings.forgejo_repos:
        for root in (settings.forge_web_url, settings.forgejo_web_url):
            pattern = _forge_issue_url(root) if root else None
            candidate = pattern.match(cleaned) if pattern is not None else None
            if candidate is not None:
                repo = f"{candidate.group('owner')}/{candidate.group('repo')}"
                if settings.web_url_for_repo(repo) == root:
                    match = candidate
                    break
    elif match is None:
        if settings is None:
            match = _ISSUE_URL.match(cleaned)
        forge = _forge_issue_url(settings.forge_web_url if settings is not None else web_url)
        if match is None and forge is not None:
            match = forge.match(cleaned)
    if match is None:
        base = (settings.forge_web_url if settings is not None else web_url).strip().rstrip("/")
        raise InvalidIssueRef(f"expected owner/repo#NN or an issue URL on the configured forge ({base}), got {ref!r}")
    return f"{match.group('owner')}/{match.group('repo')}", int(match.group("number"))


def manual_delivery_id(repo_full: str, number: int) -> str:
    """Stable delivery id for manually-triggered triage. Re-runs reuse it."""
    return f"manual-{repo_full.replace('/', '__')}-{number}"


def repository_payload(repo: RepoInfo) -> dict[str, Any]:
    """The `repository` object of a synthesized delivery."""
    return {
        "full_name": repo.full_name,
        "default_branch": repo.default_branch,
        "clone_url": repo.clone_url,
        "private": repo.private,
    }


def issues_opened_payload(issue: IssueInfo | IssueIndexEntry, repo: RepoInfo) -> dict[str, Any]:
    """The `issues.opened` delivery GitHub would have sent for `issue`."""
    return {
        "action": "opened",
        "issue": {
            "number": issue.number,
            "title": issue.title,
            "body": issue.body,
            "state": issue.state,
            "user": {"login": issue.author},
            "labels": [{"name": lbl} for lbl in issue.labels],
        },
        "repository": repository_payload(repo),
    }


async def build_issues_opened_payload(github: GitHubBackend, repo_full: str, number: int) -> dict[str, Any]:
    """Fetch the issue + repo metadata and synthesize an `issues.opened` payload."""
    issue = await github.get_issue(repo_full, number)
    if issue.is_pull_request:
        raise ManualTriageError(f"{repo_full}#{number} is a pull request, not an issue")
    return issues_opened_payload(issue, await github.get_repo(repo_full))


async def enqueue_manual_triage(
    *, db: Database, github: GitHubBackend, repo_full: str, number: int, platform: str | None = None
) -> str:
    """Fetch the issue from GitHub and queue it for the worker pool.

    Returns the delivery_id. A row may already exist from a previous manual
    triage; inactive rows are replaced so the fresh payload (and reset attempt
    counter) wins. Active rows are left intact.
    """
    delivery = manual_delivery_id(repo_full, number)
    existing = db.get_event(delivery)
    if existing is not None and existing.state in ("queued", "running"):
        raise ManualTriageConflict(delivery, existing.state)

    payload = await build_issues_opened_payload(github, repo_full, number)
    replaced = db.replace_event_if_state_in(
        delivery_id=delivery,
        event_type="issues",
        repo=repo_full,
        issue_key=issue_key(repo_full, number),
        payload=payload,
        state="queued",
        allowed_existing_states=INACTIVE_EVENT_STATES,
        platform=platform,
    )
    if not replaced:
        current = db.get_event(delivery)
        state = current.state if current is not None else "active"
        raise ManualTriageConflict(delivery, state)
    return delivery


_TERMINAL_STATES: tuple[str, ...] = ("done", "failed", "skipped")


async def await_terminal_state(
    db: Database,
    delivery_id: str,
    *,
    poll_interval: float = 2.0,
    timeout: float | None = None,
) -> EventRow | None:
    """Block until the event row reaches a terminal state, vanishes, or times out.

    Pure DB polling — the caller MUST NOT spawn its own ``WorkerPool``; the
    long-lived ``serve`` process is the only owner of the dispatcher loop.
    Returns the final row, or ``None`` if the row was deleted while waiting.
    Raises ``ManualTriageTimeout`` if ``timeout`` elapses first.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        row = db.get_event(delivery_id)
        if row is None:
            return None
        if row.state in _TERMINAL_STATES:
            return row

        sleep_for = poll_interval
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                assert timeout is not None
                raise ManualTriageTimeout(delivery_id, row.state, timeout)
            sleep_for = min(poll_interval, remaining)
        await asyncio.sleep(sleep_for)


__all__ = [
    "InvalidIssueRef",
    "ManualTriageError",
    "ManualTriageConflict",
    "ManualTriageTimeout",
    "await_terminal_state",
    "build_issues_opened_payload",
    "enqueue_manual_triage",
    "manual_delivery_id",
    "parse_issue_ref",
]
