"""Queue a repository's open issues and PRs that predate its webhook.

robomp acts only on webhook deliveries, so anything opened before the hook
existed is never seen. `sweep_backlog` (the `robomp backlog` command)
synthesizes the `opened` delivery each open item would have produced and routes
it exactly like a webhook (`github_events.route_with_policy`), so drafts, bot
authors and disabled PR review are skipped the same way. Items robomp already
handled are left alone, so a re-run only queues what is still untouched. The
long-running `serve` process dispatches the queued events; each gets the 👀 a
webhook delivery would.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from robomp import github_events
from robomp.config import Settings
from robomp.db import INACTIVE_EVENT_STATES, Database, issue_key
from robomp.github_backend import GitHubBackend
from robomp.github_client import IssueIndexEntry
from robomp.manual_triage import build_issues_opened_payload
from robomp.tasks import pickup_reaction_target, react_eyes

_PAGE = 100


@dataclass(slots=True, frozen=True)
class BacklogItem:
    """One open issue or PR and what the sweep did with it."""

    number: int
    kind: Literal["issue", "pr"]
    title: str
    queued: bool
    reason: str
    """The routed task when queued (or, on a dry run, would be); otherwise why it was skipped."""


async def sweep_backlog(
    *, settings: Settings, db: Database, github: GitHubBackend, repo: str, dry_run: bool = False
) -> list[BacklogItem]:
    """Queue every open issue and PR of `repo` that robomp has not handled, oldest first.

    `dry_run` reports the same decisions without writing events or reactions.

    Raises:
        GitHubError: listing or fetching the repository's issues and PRs failed.
    """
    entries: list[IssueIndexEntry] = []
    page = 1
    while True:
        batch = await github.list_issue_index_entries(repo, state="open", page=page, per_page=_PAGE)
        entries.extend(batch)
        if len(batch) < _PAGE:
            break
        page += 1

    def resolve(repo_full: str, pr_number: int) -> str | None:
        row = db.find_issue_by_pr(repo_full, pr_number)
        return row.key if row else None

    triaged_label = settings.for_repo(repo).triage.triaged_label
    items: list[BacklogItem] = []
    for entry in sorted(entries, key=lambda e: e.number):
        kind: Literal["issue", "pr"] = "pr" if entry.is_pull_request else "issue"
        skip = _already_handled(db, entry, issue_key(repo, entry.number), triaged_label=triaged_label)
        if skip is not None:
            items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason=skip))
            continue
        if entry.is_pull_request:
            event_type = "pull_request"
            payload = await _pull_request_opened_payload(github, repo, entry.number)
        else:
            event_type = "issues"
            payload = await build_issues_opened_payload(github, repo, entry.number)
        decision = github_events.route_with_policy(event_type, payload, settings, resolve_issue_from_pr=resolve)
        if not decision.should_queue:
            items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason=decision.reason))
            continue
        if not dry_run:
            queued = db.replace_event_if_state_in(
                delivery_id=f"backlog-{repo.replace('/', '__')}-{entry.number}",
                event_type=event_type,
                repo=decision.repo,
                issue_key=decision.issue_key,
                payload=payload,
                state="queued",
                allowed_existing_states=INACTIVE_EVENT_STATES,
            )
            if not queued:
                items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason="already queued"))
                continue
            target = pickup_reaction_target(decision, payload, db)
            if target is not None:
                await react_eyes(github, repo, *target)
        items.append(BacklogItem(entry.number, kind, entry.title, queued=True, reason=decision.task or ""))
    return items


def _already_handled(db: Database, entry: IssueIndexEntry, key: str, *, triaged_label: str | None) -> str | None:
    """Why robomp must leave this item alone, or None when it was never handled."""
    latest = db.latest_event_for_issue(key)
    if latest is not None and latest.state in ("queued", "running"):
        return "already queued"
    if entry.is_pull_request:
        # A review that never submitted is retried, like the `review_pr` handler does.
        return "already reviewed" if db.has_successful_tool_call(key, "submit_pr_review") else None
    if triaged_label is not None and triaged_label.lower() in (label.lower() for label in entry.labels):
        return "already triaged"
    return "already handled" if db.get_issue(key) is not None else None


async def _pull_request_opened_payload(github: GitHubBackend, repo: str, number: int) -> dict[str, Any]:
    """Synthesize the `pull_request.opened` delivery for a live PR."""
    pr = await github.get_pull_request(repo, number)
    info = await github.get_repo(repo)
    return {
        "action": "opened",
        "pull_request": {
            "number": pr.number,
            "state": pr.state,
            "draft": pr.draft,
            "title": pr.title,
            "body": pr.body,
            "html_url": pr.html_url,
            "user": {"login": pr.author},
            "head": {"ref": pr.head_ref, "sha": pr.head_sha, "repo": {"full_name": pr.head_repo}},
            "base": {"ref": pr.base_ref},
        },
        "repository": {
            "full_name": info.full_name,
            "default_branch": info.default_branch,
            "clone_url": info.clone_url,
            "private": info.private,
        },
    }
