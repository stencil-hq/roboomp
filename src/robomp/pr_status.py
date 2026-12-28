"""Best-effort commit statuses for incoming PR reviews."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from robomp.github_backend import GitHubBackend
from robomp.github_client import GitHubError

log = logging.getLogger(__name__)

PR_STATUS_CONTEXT = "robomp/pr-review"
_REVIEW_ACTIONS = ("opened", "reopened", "ready_for_review", "labeled")
_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")

Phase = Literal[
    "queued", "preparing", "reviewing", "publishing", "waiting_for_work_slot", "retrying", "success", "failure", "error"
]
PHASE_STATUS: dict[Phase, tuple[str, str]] = {
    "queued": ("pending", "Queued — waiting for RoboMP to pick up the review"),
    "preparing": ("pending", "Preparing an isolated workspace at the PR head"),
    "reviewing": ("pending", "Reviewing the changed code"),
    "publishing": ("pending", "Publishing review findings"),
    "waiting_for_work_slot": ("pending", "Waiting for a regular work slot to continue the review"),
    "retrying": ("pending", "Interrupted by a transient error — will retry"),
    "success": ("success", "Review complete — findings posted to the PR"),
    "failure": ("failure", "Review finished without submitting findings"),
    "error": ("error", "Review stopped on an unexpected error"),
}
_PHASE_RANK = {phase: rank for rank, phase in enumerate(PHASE_STATUS)}
_TERMINAL = frozenset({"success", "failure", "error"})


def commit_sha(value: object) -> str:
    return value.lower() if isinstance(value, str) and _SHA.fullmatch(value) else ""


def is_review_event(event_type: str, payload: Mapping[str, Any]) -> bool:
    return event_type == "pull_request" and payload.get("action") in _REVIEW_ACTIONS


def head_sha_from_payload(payload: Mapping[str, Any]) -> str:
    pr = payload.get("pull_request")
    head = pr.get("head") if isinstance(pr, Mapping) else None
    return commit_sha(head.get("sha")) if isinstance(head, Mapping) else ""


@dataclass(slots=True, eq=False)
class ReviewStatus:
    """A lease on one commit's context. Older leases cannot publish after replacement."""

    tracker: StatusTracker
    repo: str
    sha: str
    delivery_id: str
    active: bool
    phase: Phase | None = None

    def publish(self, phase: Phase, detail: str = "") -> None:
        self.tracker.publish(self, phase, detail)


@dataclass(slots=True)
class _Commit:
    owner: ReviewStatus
    # A slow forge must not create an unbounded backlog on a single commit.
    pending: deque[tuple[Phase, str]] = field(default_factory=lambda: deque(maxlen=16))
    sender: asyncio.Task[None] | None = None


class StatusTracker:
    """One app's status leases and senders. All state is confined to the app loop.

    A newly running attempt supersedes a queued or older running owner; a
    newly queued delivery never supersedes another pending owner. Ordered
    sends per commit prevent a slow nonterminal POST from arriving last.
    """

    def __init__(self, github: GitHubBackend, *, max_tracked: int = 512) -> None:
        self._github = github
        self._max_tracked = max_tracked
        self._commits: dict[tuple[str, str], _Commit] = {}
        self._closed = False

    def _open(self, repo: str, sha: str, delivery_id: str, *, active: bool, announce: bool) -> ReviewStatus | None:
        if not sha or self._closed:
            return None
        key = (repo.lower(), sha)
        entry = self._commits.get(key)
        if entry is not None and not active and (entry.owner.active or entry.owner.phase not in _TERMINAL):
            return None
        if entry is None and len(self._commits) >= self._max_tracked:
            victim = next(
                (
                    k
                    for k, v in self._commits.items()
                    if not v.owner.active and v.sender is None and v.owner.phase in _TERMINAL
                ),
                None,
            )
            if victim is not None:
                del self._commits[victim]
            elif not active:
                return None
        owner = ReviewStatus(self, repo, sha, delivery_id, active)
        needs_queued = entry is None or not active or entry.owner.phase in _TERMINAL
        if entry is None:
            self._commits[key] = _Commit(owner)
        else:
            entry.owner = owner
        if announce and needs_queued:
            owner.publish("queued")
        return owner

    def queued(self, repo: str, sha: str, delivery_id: str) -> bool:
        return self._open(repo, sha, delivery_id, active=False, announce=True) is not None

    def begin(self, repo: str, sha: str, delivery_id: str, *, announce: bool = True) -> ReviewStatus | None:
        return self._open(repo, sha, delivery_id, active=True, announce=announce)

    def cancel_queued(self, repo: str, sha: str, delivery_id: str, *, detail: str) -> None:
        entry = self._commits.get((repo.lower(), sha))
        if entry is None:
            # The durable owner can outlive this process or the in-memory cap.
            owner = self.begin(repo, sha, delivery_id, announce=False)
            if owner is not None:
                owner.active = False
        else:
            owner = entry.owner
        if owner is not None and not owner.active and owner.delivery_id == delivery_id:
            owner.publish("error", detail)

    def publish(self, owner: ReviewStatus, phase: Phase, detail: str) -> None:
        if self._closed or owner.phase in _TERMINAL or owner.phase == phase:
            return
        entry = self._commits.get((owner.repo.lower(), owner.sha))
        if entry is None or entry.owner is not owner:
            return
        if owner.phase is not None and _PHASE_RANK[phase] < _PHASE_RANK[owner.phase]:
            return
        owner.phase = phase
        entry.pending.append((phase, detail))
        if entry.sender is None:
            entry.sender = asyncio.create_task(self._send(owner.repo, owner.sha, entry), name="robomp-pr-status")

    async def _send(self, repo: str, sha: str, entry: _Commit) -> None:
        try:
            while entry.pending:
                phase, detail = entry.pending.popleft()
                state, description = PHASE_STATUS[phase]
                if detail:
                    description = f"{description} — {detail}"
                try:
                    await self._github.create_commit_status(
                        repo, sha, state=state, context=PR_STATUS_CONTEXT, description=description
                    )
                except GitHubError as exc:
                    log.warning(
                        "PR status rejected", extra={"repo": repo, "sha": sha, "phase": phase, "status": exc.status}
                    )
                except Exception as exc:
                    log.warning(
                        "PR status unavailable",
                        extra={"repo": repo, "sha": sha, "phase": phase, "error_type": type(exc).__name__},
                    )
        finally:
            entry.sender = None

    async def stop(self, *, timeout: float) -> None:
        """Let final statuses flush within the shutdown budget, then stop sends."""
        self._closed = True
        senders = [entry.sender for entry in self._commits.values() if entry.sender is not None]
        if senders:
            _, pending = await asyncio.wait(senders, timeout=timeout)
            for sender in pending:
                sender.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)


@dataclass(slots=True)
class ReviewAttempt:
    tracker: StatusTracker
    repo: str
    delivery_id: str
    status: ReviewStatus | None
    outcome: Phase = "failure"
    detail: str = ""

    def use_head(self, sha: str, *, submitted: bool) -> None:
        if self.status is not None and self.status.sha == sha:
            return
        if self.status is not None:
            self.status.publish("failure", "PR head changed before review")
            self.status.active = False
        self.status = self.tracker.begin(self.repo, sha, self.delivery_id, announce=not submitted)

    def finish(self, phase: Phase | None, detail: str = "") -> None:
        if self.status is not None:
            if phase is not None:
                self.status.publish(phase, detail)
            self.status.active = False
