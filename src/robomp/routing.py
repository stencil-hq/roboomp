"""Whether robomp acts on a delivery: one decision for new webhooks and for an operator's retries.

A retry takes the stored payload through the rules in force now, so an event
that robomp refused, or that would be refused today, cannot get in that way.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from robomp import github_events, steering
from robomp.config import Settings
from robomp.db import Database
from robomp.github_events import RouteDecision

# Events robomp creates itself. No webhook rule knows them; their handlers check whether they still apply.
_OWN_EVENTS = frozenset({"intake"})


class UnknownDelivery(LookupError):
    """No event has this delivery id."""


class RetryRefused(RuntimeError):
    """The event may not run again; the message says why."""


def route_event(
    event_type: str, payload: Mapping[str, Any], *, settings: Settings, db: Database
) -> tuple[RouteDecision, steering.FollowUp | None]:
    """Decide what to do with a delivery, and for a comment whose word it is.

    The rate limit is left to the caller, as only new deliveries count.
    """

    def resolve_issue(repo: str, pr_number: int) -> str | None:
        row = db.find_issue_by_pr(repo, pr_number)
        return row.key if row else None

    decision = github_events.route_with_policy(event_type, payload, settings, resolve_issue_from_pr=resolve_issue)
    follow_up = steering.follow_up(decision, payload, db, settings)
    if follow_up is not None and follow_up.refused:
        reason = f"@{decision.submitter} is neither a maintainer nor the author of the issue behind this PR"
        decision = replace(decision, decision="skip", reason=reason)
    return decision, follow_up


def retry_event(delivery_id: str, *, settings: Settings, db: Database) -> None:
    """Queue a finished event again for an operator, unless robomp would not act on it today.

    Raises:
        UnknownDelivery: there is no such event.
        RetryRefused: it is still active, was skipped by routing, or would be now.
    """
    event = db.get_event(delivery_id)
    if event is None:
        raise UnknownDelivery(f"unknown delivery {delivery_id}")
    if event.state in ("queued", "running"):
        raise RetryRefused(f"delivery {delivery_id} is {event.state}; only finished runs can be retried")
    if event.state == "skipped" and not event.cancelled:
        raise RetryRefused(f"delivery {delivery_id} was skipped and never ran: {event.last_error}")
    if event.event_type not in _OWN_EVENTS:
        decision, _ = route_event(event.event_type, event.payload, settings=settings, db=db)
        if not decision.should_queue:
            raise RetryRefused(f"delivery {delivery_id} would be skipped now: {decision.reason}")
    if not db.requeue_event(delivery_id):
        raise RetryRefused(f"delivery {delivery_id} just changed state; look at it again")


__all__ = ["RetryRefused", "UnknownDelivery", "retry_event", "route_event"]
