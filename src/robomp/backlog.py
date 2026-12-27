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
import logging
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from robomp import github_events
from robomp.config import Settings
from robomp.db import INACTIVE_EVENT_STATES, Database, issue_key
from robomp.github_backend import GitHubBackend
from robomp.github_client import (
    GitHubError,
    HookDelivery,
    IssueIndexEntry,
    PullRequestInfo,
    RepoInfo,
    collect_pages,
)
from robomp.manual_triage import issues_opened_payload, repository_payload
from robomp.setup_wizard import webhook_url
from robomp.tasks import pickup_reaction_target, react_eyes

log = logging.getLogger(__name__)
# GitHub keeps the delivery log for three days.
_LOG_RETENTION = timedelta(days=3)
_RESEND_OVERLAP = timedelta(hours=1)
# The original delivery included.
_MAX_ATTEMPTS = 4
# How long a webhook delivery may lag behind the issue or PR it announces.
_MISSED_GRACE = timedelta(minutes=10)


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
    *,
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    repo: str,
    dry_run: bool = False,
    only: Collection[int] | None = None,
) -> list[BacklogItem]:
    """Queue every open issue and PR of `repo` that robomp has not handled, oldest first.

    `dry_run` reports the same decisions without writing events or reactions.
    `only` restricts the sweep to these numbers.

    Raises:
        GitHubError: listing or fetching the repository's issues and PRs failed.
    """
    # Synthesizing deliveries needs the repo once and, for PRs, draft/author/head:
    # listings instead of a fetch per item (big repos have thousands open).
    platform = settings.platform_for_repo(repo)
    page_size = 50 if platform == "forgejo" else 100
    entries, info, prs = await asyncio.gather(
        collect_pages(
            # The selected forge clamps its page size.
            lambda page: github.list_issue_index_entries(repo, state="open", page=page, per_page=page_size),
            per_page=page_size,
        ),
        github.get_repo(repo),
        github.list_open_pull_requests(repo),
    )
    if only is not None:
        entries = [entry for entry in entries if entry.number in only]
    open_prs = {pr.number: pr for pr in prs}

    def resolve(repo_full: str, pr_number: int) -> str | None:
        row = db.find_issue_by_pr(repo_full, pr_number)
        return row.key if row else None

    triaged_label = settings.for_repo(repo).triage.triaged_label
    handled = await asyncio.to_thread(_handled_reasons, db, repo, entries, triaged_label=triaged_label)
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
                platform=platform,
            )
            if not queued:
                items.append(BacklogItem(entry.number, kind, entry.title, queued=False, reason="already queued"))
                continue
            target = pickup_reaction_target(decision, payload, db)
            if target is not None:
                await react_eyes(github, repo, *target)
        items.append(BacklogItem(entry.number, kind, entry.title, queued=True, reason=decision.task or ""))
    return items


async def resend_failed(*, settings: Settings, db: Database, github: GitHubBackend, repo: str) -> None:
    """Have the forge resend webhook deliveries that failed and never got through.

    Covers what leaves no gap for `recover_missed`: comments, pushes, labels.
    Reads the delivery log back to an hour before the last check, so a resend
    that failed too is tried again. The original guid makes a resend of
    something that did arrive a duplicate, which is dropped. Without webhook
    access this only logs.
    """
    if settings.public_url is None or settings.platform_for_repo(repo) != "github":
        return
    url = webhook_url(settings.public_url)
    now = datetime.now(UTC)
    checked = await asyncio.to_thread(db.resent_to, repo)
    if checked is None:
        # Even without access: once it is granted, failures since now are resent.
        await asyncio.to_thread(db.set_resent_to, repo, now.isoformat())
    since = max((datetime.fromisoformat(checked) if checked else now) - _RESEND_OVERLAP, now - _LOG_RETENTION)
    attempts: dict[str, list[HookDelivery]] = {}
    try:
        cursor: str | None = None
        while True:
            page = await github.list_hook_deliveries(repo, url=url, cursor=cursor)
            recent = [d for d in page.items if datetime.fromisoformat(d.delivered_at) >= since]
            for delivery in recent:
                attempts.setdefault(delivery.guid, []).append(delivery)
            cursor = page.next_cursor
            if cursor is None or len(recent) < len(page.items):
                break
        # Newest first in the log; oldest first keeps an issue's events in order.
        failed = [
            tries[0]
            for tries in reversed(attempts.values())
            if len(tries) < _MAX_ATTEMPTS and not any(attempt.ok for attempt in tries)
        ]
        for delivery in failed:
            await github.redeliver_hook(repo, url=url, delivery_id=delivery.id)
    except GitHubError as exc:
        if exc.status in (403, 404, 501):
            log.info("no access to webhook deliveries", extra={"repo": repo, "status": exc.status})
        else:
            log.warning("resending webhook deliveries failed", extra={"repo": repo, "err": str(exc)})
        return
    if failed:
        log.warning("webhook deliveries resent", extra={"repo": repo, "events": Counter(d.event for d in failed)})
    await asyncio.to_thread(db.set_resent_to, repo, now.isoformat())


async def recover_missed(*, settings: Settings, db: Database, github: GitHubBackend, repo: str) -> None:
    """Queue open issues and PRs whose `opened` delivery never arrived.

    Runs after each index sync, which knows every number GitHub has handed out.
    Each number is checked once, when it is `_MISSED_GRACE` old; the first scan
    of a repo only records where to start, as older items belong to
    `sweep_backlog`. Missed comments, pushes and labels leave no gap and stay
    unnoticed.

    Raises:
        GitHubError: as `sweep_backlog`; the numbers are checked again next time.
    """
    cutoff = (datetime.now(UTC) - _MISSED_GRACE).strftime("%Y-%m-%dT%H:%M:%SZ")
    upto, missed = await asyncio.to_thread(db.missed_numbers, repo, created_before=cutoff)
    if missed:
        items = await sweep_backlog(settings=settings, db=db, github=github, repo=repo, only=missed)
        log.warning(
            "missed webhook deliveries",
            extra={
                "repo": repo,
                "queued": [item.number for item in items if item.queued],
                "skipped": {item.number: item.reason for item in items if not item.queued},
            },
        )
    if upto is not None:
        await asyncio.to_thread(db.set_scanned_number, repo, upto)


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
