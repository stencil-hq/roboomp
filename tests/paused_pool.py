"""A worker pool that never dispatches, for the tests that build the app with create_app."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from robomp.config import Settings
from robomp.db import Database
from robomp.github_backend import GitHubBackend
from robomp.proxy_client import ProxyGitTransport
from robomp.sandbox import SandboxManager


class PausedPool:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        # `(repo, subject, subject_id)` per `acknowledge` call: the 👀 reactions the pool was asked for.
        self.acks: list[tuple[str, str, int]] = []
        # Deliveries with an attempt "in progress" (tests add to it), and those `cancel_event` cancelled.
        self.active: set[str] = set()
        self.cancelled: list[str] = []

    async def start(self) -> None:
        self.started = True

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None:
        self.stopped = True

    def wake(self) -> None:
        pass

    def acknowledge(self, repo: str, subject: str, subject_id: int) -> None:
        self.acks.append((repo, subject, subject_id))

    def review_queued(self, delivery_id: str, repo: str, key: str, payload: Mapping[str, Any]) -> None:
        pass

    def review_queue_cancelled(self, delivery_id: str) -> None:
        pass

    async def cancel_event(self, delivery_id: str) -> bool:
        if delivery_id not in self.active:
            return False
        self.cancelled.append(delivery_id)
        return True


class PausedPoolFactory:
    def __init__(self) -> None:
        self.pools: list[PausedPool] = []

    def __call__(
        self,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: ProxyGitTransport,
    ) -> PausedPool:
        pool = PausedPool()
        self.pools.append(pool)
        return pool
