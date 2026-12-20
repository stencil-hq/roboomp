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

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from robomp import github_events
from robomp.config import Settings
from robomp.db import INACTIVE_EVENT_STATES, Database, issue_key
from robomp.github_backend import GitHubBackend
from robomp.github_client import IssueIndexEntry, PullRequestInfo, RepoInfo
from robomp.manual_triage import issues_opened_payload, repository_payload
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
    handled = await asyncio.to_thread(_handled_reasons, db, repo, entries, triaged_label=triaged_label)
    # Synthesizing deliveries needs the repo once and, for PRs, draft/author/head:
    # one paged listing instead of a fetch per item (big repos have thousands open).
    info = await github.get_repo(repo)
    untouched_prs = any(entry.is_pull_request and entry.number not in handled for entry in entries)
    open_prs = {pr.number: pr for pr in await github.list_open_pull_requests(repo)} if untouched_prs else {}
    items: list[BacklogItem] = []
    for entry in sorted(entries, key=lambda e: e.number):
        kind: Literal["issue", "pr"] = "pr" if entry.is_pull_request else "issue"
        skip = handled.get(entry.number)
        if skip is not None:
            items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason=skip))
            continue
        if entry.is_pull_request:
            pr = open_prs.get(entry.number)
            if pr is None:  # closed between the two listings
                items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason="PR not open"))
                continue
            event_type = "pull_request"
            payload = _pull_request_opened_payload(pr, info)
        else:
            event_type = "issues"
            payload = issues_opened_payload(entry, info)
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


def _handled_reasons(
    db: Database, repo: str, entries: Sequence[IssueIndexEntry], *, triaged_label: str | None
) -> dict[int, str]:
    """`number -> why robomp must leave it alone` for the items it already handled.

    A few batched, metadata-only queries (no payloads) for the whole list;
    callers run this in a worker thread.
    """
    keys = {entry.number: issue_key(repo, entry.number).lower() for entry in entries}
    latest = db.latest_run_states(keys.values())
    reviewed = db.successful_tool_call_keys(
        (keys[entry.number] for entry in entries if entry.is_pull_request), "submit_pr_review"
    )
    known = db.issues_by_keys(keys.values())
    triaged = triaged_label.lower() if triaged_label is not None else None
    reasons: dict[int, str] = {}
    for entry in entries:
        key = keys[entry.number]
        if latest.get(key) in ("queued", "running"):
            reasons[entry.number] = "already queued"
        elif entry.is_pull_request:
            # A review that never submitted is retried, like the `review_pr` handler does.
            if key in reviewed:
                reasons[entry.number] = "already reviewed"
        elif triaged is not None and triaged in (label.lower() for label in entry.labels):
            reasons[entry.number] = "already triaged"
        elif key in known:
            reasons[entry.number] = "already handled"
    return reasons


def _pull_request_opened_payload(pr: PullRequestInfo, info: RepoInfo) -> dict[str, Any]:
    """The `pull_request.opened` delivery GitHub would have sent for `pr`."""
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
        "repository": repository_payload(info),
    }
