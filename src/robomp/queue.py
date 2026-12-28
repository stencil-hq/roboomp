"""Async worker pool draining the durable sqlite event queue."""

from __future__ import annotations

import asyncio
import logging
import os
import traceback
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from robomp import tasks
from robomp.cancellation import clear_current_event, set_current_event
from robomp.config import Settings
from robomp.db import OPERATOR_CANCEL_REASON, Database, EventRow
from robomp.github_backend import GitHubBackend
from robomp.github_client import ReactionSubject
from robomp.pr_status import Phase, ReviewAttempt, StatusTracker, head_sha_from_payload, is_review_event
from robomp.provision import trim_slot_caches
from robomp.sandbox import GitTransport, SandboxManager, _reap_slot, _slot_permissions_active
from robomp.slot_pool import SlotPool
from robomp.worker import WorkSlotNeeded

if TYPE_CHECKING:
    from robomp.retro import RetroService

log = logging.getLogger(__name__)
_DISPATCH_TASK_NAME = "robomp-dispatch"
# Housekeeping is a few forge calls or a directory removal; this only bounds bursts.
_HOUSEKEEPING_CONCURRENCY = 4


class WorkerPool:
    """Long-lived dispatcher: drains queued events into per-task coroutines."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: GitTransport,
        slot_pool: SlotPool | None = None,
        retro: RetroService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.github = github
        self.sandbox = sandbox
        self.git_transport = git_transport
        self.retro: RetroService | None = retro
        self._review_status = StatusTracker(github)
        self._review_attempts: dict[str, ReviewAttempt] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._wakeup = asyncio.Event()
        self._stop = asyncio.Event()
        self._slot_pool: SlotPool | None
        self._semaphore: asyncio.Semaphore | None
        # Slots for triage and reviews, separate from the ones lanes share.
        self._light_slots: SlotPool | None = SlotPool(settings.light_slot_uids)
        if slot_pool is not None:
            self._slot_pool = slot_pool
            self._semaphore = None
        elif settings.slot_isolation == "enabled" or (settings.slot_isolation == "auto" and os.geteuid() == 0):
            self._slot_pool = SlotPool(settings.work_slot_uids)
            self._semaphore = None
        else:
            self._slot_pool = None
            self._light_slots = None
            self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._inflight: set[str] = set()
        self._inflight_lock = asyncio.Lock()
        # Per-lane in-flight counts (lane name -> count) and the lane each claimed event holds.
        self._lane_inflight: dict[str, int] = {}
        self._event_lane: dict[str, str] = {}
        # Deliveries running in the housekeeping pool: no agent, no slot, no lane.
        self._housekeeping: set[str] = set()
        # Deliveries running in the light pool: a light slot, no lane.
        self._light: set[str] = set()
        # Deliveries claimed for a regular slot.
        self._work: set[str] = set()
        # Cancellation: workers register a stop hook via the contextvar helpers
        # in this module; the API surface fires them on demand. Plain dict/set
        # are GIL-safe for single-key ops, which is all we do.
        self._cancel_hooks: dict[str, Callable[[], None]] = {}
        self._cancelled: set[str] = set()
        # Deliveries with an attempt in progress in this process, from the
        # claim until `_run_event` starts its cleanup. Cancellation only ever
        # targets one of these, so a request that loses the race with the
        # attempt's end cannot leave a marker that cancels a later retry.
        self._attempts: set[str] = set()
        # Track live tasks so stop() can drain them before interrupting any.
        self._inflight_tasks: dict[asyncio.Task[None], str] = {}
        self._shutting_down: bool = False
        # Deliveries whose `_run_event` we deliberately interrupted via
        # `stop()` (either by firing the registered cancel hook or by
        # cancelling the asyncio task itself). The exception path uses
        # this — NOT `_shutting_down` — to decide whether to suppress
        # `mark_event(..., 'failed')`. Without this distinction, an
        # unrelated dispatch failure during the drain window would be
        # silently masked and requeued as if nothing went wrong.
        self._shutdown_cancelled: set[str] = set()
        # Pending 👀 reactions from `acknowledge`; referenced until done so they aren't collected.
        self._acks: set[asyncio.Task[None]] = set()

    @property
    def light_slot_pool(self) -> SlotPool | None:
        """Shared non-root light slot pool reused by background toolless tasks (e.g. retro)."""
        return self._light_slots

    def wake(self) -> None:
        """Signal that new work is available."""
        self._wakeup.set()

    def acknowledge(self, repo: str, subject: ReactionSubject, subject_id: int) -> None:
        """React 👀 on an accepted delivery's issue, PR or comment now, without waiting for a slot.

        Called by the webhook receiver after queueing. Best-effort: a failed
        reaction is logged, and `stop()` cancels the ones still pending.
        """
        task = asyncio.create_task(tasks.react_eyes(self.github, repo, subject, subject_id), name="robomp-ack")
        self._acks.add(task)
        task.add_done_callback(self._acks.discard)

    def _reports_review_status(self, repo: str) -> bool:
        return self.settings.pr_review_status_for_repo(repo) and self.settings.allows(repo)

    def review_queued(self, delivery_id: str, repo: str, key: str, payload: Mapping[str, Any]) -> None:
        """Report an accepted review without waiting for a slot or the forge."""
        if not self._reports_review_status(repo):
            return
        stored = self.db.run_state(delivery_id)
        if stored is None or stored[0] != "queued":
            return
        sha = self.db.review_status_sha(delivery_id) or head_sha_from_payload(payload)
        if (
            sha
            and not self.db.has_pr_review_submission(key, sha)
            and not self.db.has_other_pending_review_status(delivery_id, repo, sha)
            and self._review_status.queued(repo, sha, delivery_id)
        ):
            self.db.claim_review_status(delivery_id, repo, sha)

    def review_queue_cancelled(self, delivery_id: str) -> None:
        """Resolve a queued status only if the cancelled delivery owns it."""
        target = self.db.cancelled_review_status(delivery_id)
        if target is None:
            return
        repo, sha, key = target
        if self._reports_review_status(repo) and (key is None or not self.db.has_pr_review_submission(key, sha)):
            self._review_status.cancel_queued(repo, sha, delivery_id, detail=OPERATOR_CANCEL_REASON)

    def _restore_review_statuses(self, interrupted: list[tuple[str, str, str, str | None]]) -> None:
        for delivery_id, repo, sha, issue_key in interrupted:
            if not self._reports_review_status(repo):
                continue
            stored = self.db.run_state(delivery_id)
            if stored is None:
                continue
            status = self._review_status.begin(repo, sha, delivery_id, announce=False)
            if status is not None:
                if issue_key is not None and self.db.has_pr_review_submission(issue_key, sha):
                    status.publish("success")
                elif stored[0] == "queued":
                    status.publish("retrying")
                else:
                    status.publish("error", "crash retry budget exhausted")
                status.active = False

    async def _reap_all_slots(self) -> None:
        pools = [pool for pool in (self._slot_pool, self._light_slots) if pool is not None]
        await asyncio.gather(*(pool.recycle_idle(self._clear_slot) for pool in pools))

    def _clear_slot(self, slot_uid: int) -> None:
        """End what the slot's last task could still do. Raises if a process survives, with its workspaces closed."""
        try:
            _reap_slot(slot_uid)
        finally:
            self.sandbox.close_workspaces(slot_uid)
        if self.settings.manifests is not None and _slot_permissions_active(slot_uid):
            trim_slot_caches(self.settings.manifests.all_shared_caches(), slot_uid)

    async def start(self) -> None:
        await self._reap_all_slots()
        if self.settings.reclaim_workspace_caches:
            # Crash leftovers: strip dependency caches from every workspace
            # before the dispatcher can touch any of them again.
            swept = await asyncio.to_thread(self.sandbox.reclaim_all_caches)
            if swept:
                log.info("workspace cache sweep", extra={"workspaces": swept})
        interrupted_reviews = self.db.interrupted_review_statuses()
        recovered = self.db.reset_stuck_running(
            max_retries=self.settings.event_max_retries,
            retry_delay_seconds=self.settings.retry_delay_seconds,
        )
        self._restore_review_statuses(interrupted_reviews)
        if recovered:
            log.info("resolved interrupted events on startup", extra={"count": recovered})
        # Single dispatcher loop is simpler than N workers; concurrency is gated by the slot pool.
        self._workers.append(asyncio.create_task(self._dispatch_loop(), name=_DISPATCH_TASK_NAME))
        # Periodic artifact-cache GC, if enabled. Sleep-first so a freshly
        # restarted orchestrator doesn't burn CPU on a cold cache.
        if self.sandbox.artifact_cache is not None and self.settings.artifact_cache_gc_interval_seconds > 0:
            self._workers.append(asyncio.create_task(self._artifact_cache_gc_loop(), name="robomp-artifact-gc"))

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None:
        """Halt the dispatcher, then drain (or kill) in-flight `_run_event` tasks.

        Deliberately interrupted deliveries are marked for immediate requeue
        on the next start. Their persisted omp sessions resume via `--continue`.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + drain_timeout + kill_timeout
        try:
            await self._stop_dispatch(drain_timeout=drain_timeout, kill_timeout=kill_timeout)
        finally:
            await self._review_status.stop(timeout=max(0, deadline - loop.time()))

    async def _stop_dispatch(self, *, drain_timeout: float, kill_timeout: float) -> None:
        self._shutting_down = True
        self._stop.set()
        self._wakeup.set()
        for ack in self._acks:
            ack.cancel()
        # 1. Let the dispatcher finish any in-progress claim. Cancelling it
        #    here could orphan a running row while the SQLite thread commits.
        for worker in self._workers:
            if worker.get_name() != _DISPATCH_TASK_NAME:
                worker.cancel()
        for worker in self._workers:
            with suppress(asyncio.CancelledError):
                await worker
        self._workers.clear()
        # 2. Give in-flight tasks a chance to drain.
        pending = list(self._inflight_tasks)
        if not pending:
            return
        log.info("draining in-flight tasks", extra={"count": len(pending), "timeout": drain_timeout})
        _, still_running = await asyncio.wait(pending, timeout=drain_timeout)
        if not still_running:
            return
        # 3. Time's up — for every still-running task: fire its cancel hook
        #    if one was registered (kills the omp subprocess); otherwise
        #    cancel the asyncio task itself so a worker stuck pre-hook
        #    (e.g. waiting on the slot pool or inside RpcClient.__enter__)
        #    cannot proceed to spawn a fresh subprocess after stop()
        #    returns. Record the interruption before firing either kind of
        #    cancellation so it survives even if shutdown does not finish.
        log.warning("shutdown timeout; interrupting in-flight tasks", extra={"count": len(still_running)})
        for task in still_running:
            if task.done():
                continue
            delivery_id = self._inflight_tasks.get(task)
            if delivery_id is None:
                # Task was already finalizing; nothing left to interrupt.
                task.cancel()
                continue
            self.db.mark_event_for_resume(delivery_id)
            self._shutdown_cancelled.add(delivery_id)
            hook = self._cancel_hooks.pop(delivery_id, None)
            if hook is not None:
                try:
                    await asyncio.to_thread(hook)
                except Exception:
                    log.exception("shutdown hook raised", extra={"delivery": delivery_id})
                continue
            # No hook armed yet — the worker hasn't reached the omp spawn
            # point. Cancel the asyncio task directly so its body cannot
            # run past stop().
            task.cancel()
        # 4. Brief wait for the exception path / cancellation to settle.
        with suppress(TimeoutError):
            await asyncio.wait(still_running, timeout=kill_timeout)

    async def _artifact_cache_gc_loop(self) -> None:
        """Periodic sweep over every per-repo cache directory.

        Each iteration sleeps the configured interval first, then runs the
        synchronous GC on a worker thread. Cancellation is the only exit;
        any per-sweep failure is logged and the loop continues.
        """
        cache = self.sandbox.artifact_cache
        if cache is None:  # pragma: no cover — checked by caller
            return
        interval = self.settings.artifact_cache_gc_interval_seconds
        log.info("artifact_cache gc loop online", extra={"interval": interval})
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                    return  # stop was set during the wait
                except TimeoutError:
                    pass
                try:
                    evicted = await asyncio.to_thread(cache.gc, self.settings.all_artifact_cache_specs())
                    if evicted:
                        log.info("artifact_cache gc swept", extra={"evicted": evicted})
                except Exception:
                    log.exception("artifact_cache gc raised")
        except asyncio.CancelledError:
            raise

    async def _dispatch_loop(self) -> None:
        log.info("dispatch loop online")
        try:
            while not self._stop.is_set():
                # Clear before claiming so a wake() racing the claim is not lost.
                self._wakeup.clear()
                row = await self._claim_next_unique()
                if self._stop.is_set():
                    if row is not None:
                        self.db.mark_event_for_resume(row.delivery_id)
                        await self._release(row)
                    break
                if row is None:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=10.0)
                    except TimeoutError:
                        pass
                    continue
                # Schedule the task; the slot pool caps concurrent execution.
                self._attempts.add(row.delivery_id)
                task = asyncio.create_task(self._run_event(row), name=f"robomp-event-{row.delivery_id[:8]}")
                self._inflight_tasks[task] = row.delivery_id
                task.add_done_callback(lambda t: self._inflight_tasks.pop(t, None))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatch loop crashed")

    async def _claim_next_unique(self) -> EventRow | None:
        """Claim the next event whose issue isn't already inflight.

        An issue stays in `_inflight` through post-run cleanup, after its row
        left `running`, so the claim query skips those keys itself: an event
        waiting on its own issue never holds up the ones queued behind it.
        """
        async with self._inflight_lock:
            busy = tuple(self._inflight)
            if len(self._housekeeping) < _HOUSEKEEPING_CONCURRENCY:
                row = await asyncio.to_thread(self.db.claim_next_event, exclude_keys=busy, pool="housekeeping")
                if row is not None:
                    self._inflight.add(row.issue_key or row.delivery_id)
                    self._housekeeping.add(row.delivery_id)
                    return row
            if len(self._light) < self.settings.light_concurrency:
                row = await asyncio.to_thread(self.db.claim_next_event, exclude_keys=busy, pool="light")
                if row is not None:
                    self._inflight.add(row.issue_key or row.delivery_id)
                    self._light.add(row.delivery_id)
                    return row
            # Without lane caps nothing else stops the pool from claiming the whole
            # queue and holding it as `running` in front of a few slots.
            if len(self._work) >= self.settings.max_concurrency:
                return None
            row = await asyncio.to_thread(
                self.db.claim_next_event, exclude_repos=self._full_lane_repos(), exclude_keys=busy, pool="work"
            )
            if row is None:
                return None
            self._inflight.add(row.issue_key or row.delivery_id)
            self._work.add(row.delivery_id)
            lane = self.settings.lane_for_repo(row.repo)
            if lane is not None:
                self._lane_inflight[lane.name] = self._lane_inflight.get(lane.name, 0) + 1
                self._event_lane[row.delivery_id] = lane.name
        return row

    def _full_lane_repos(self) -> frozenset[str]:
        """Repos of every lane whose in-flight count has reached its capacity."""
        repos: set[str] = set()
        for lane in self.settings.lanes():
            if lane.capacity is not None and self._lane_inflight.get(lane.name, 0) >= lane.capacity:
                repos.update(lane.repos)
        return frozenset(repos)

    async def _release(self, row: EventRow) -> None:
        key = row.issue_key or row.delivery_id
        async with self._inflight_lock:
            self._inflight.discard(key)
            self._housekeeping.discard(row.delivery_id)
            self._light.discard(row.delivery_id)
            self._work.discard(row.delivery_id)
            lane_name = self._event_lane.pop(row.delivery_id, None)
            if lane_name is not None:
                remaining = self._lane_inflight.get(lane_name, 0) - 1
                if remaining > 0:
                    self._lane_inflight[lane_name] = remaining
                else:
                    self._lane_inflight.pop(lane_name, None)
        # Freed issue/lane capacity may unblock queued events.
        self._wakeup.set()

    def _arm_cancel(self, delivery_id: str, hook: Callable[[], None]) -> None:
        """Worker-side: install the cancel hook.

        If cancellation was already requested before the worker reached this
        point, fire the hook immediately so we don't lose the signal.
        """
        if delivery_id in self._cancelled:
            try:
                hook()
            except Exception:
                log.exception("late cancel fire failed", extra={"delivery": delivery_id})
            return
        self._cancel_hooks[delivery_id] = hook

    def _disarm_cancel(self, delivery_id: str) -> None:
        """Worker-side: clear the cancel hook (the resource is gone)."""
        self._cancel_hooks.pop(delivery_id, None)

    async def cancel_event(self, delivery_id: str) -> bool:
        """Request cancellation of the delivery's attempt in progress; False when there is none.

        The request is recorded for the active attempt even before its worker
        arms a hook (a late-armed hook fires at once), and is dropped with the
        attempt, so it never reaches a later retry. The worker's exception path
        then marks the row `failed` with the cancellation marker.
        """
        if delivery_id not in self._attempts:
            return False
        self._cancelled.add(delivery_id)
        hook = self._cancel_hooks.pop(delivery_id, None)
        if hook is None:
            return True
        # `hook` typically kills a subprocess; run it off the loop so its wait()
        # doesn't stall the event loop for up to the omp shutdown grace period.
        try:
            await asyncio.to_thread(hook)
        except Exception:
            log.exception("cancel hook raised", extra={"delivery": delivery_id})
        return True

    async def _run_event(self, row: EventRow) -> None:
        self._attempts.add(row.delivery_id)
        token = set_current_event(self, row.delivery_id)
        slot_uid: int | None = None
        slot_acquired = False
        light = row.delivery_id in self._light
        slots = self._light_slots if light else self._slot_pool
        moved = False
        dispatched = False
        failure_phase: Phase | None = None
        try:
            if row.delivery_id in self._housekeeping:
                await self._dispatch_and_mark(row)
            elif slots is not None:
                slot_uid = await slots.acquire()
                slot_acquired = True
                await self._dispatch_and_mark(row, slot_uid=slot_uid)
            elif self._semaphore is not None and not light:
                async with self._semaphore:
                    await self._dispatch_and_mark(row)
            else:
                await self._dispatch_and_mark(row)
            dispatched = True
        except WorkSlotNeeded:
            if row.delivery_id not in self._shutdown_cancelled:
                if row.delivery_id in self._cancelled:
                    self.db.mark_event(row.delivery_id, "failed", error=OPERATOR_CANCEL_REASON)
                else:
                    self.db.move_to_work_pool(row.delivery_id)
                    moved = True
                    log.info("run moved to a work slot", extra={"delivery": row.delivery_id, "key": row.issue_key})
        except Exception as exc:
            if row.delivery_id in self._shutdown_cancelled:
                # stop() already marked this row for immediate resume. An
                # unrelated failure during the drain still takes the retry path.
                log.info(
                    "event interrupted by shutdown",
                    extra={"delivery": row.delivery_id, "key": row.issue_key},
                )
            elif row.delivery_id in self._cancelled:
                log.info("event cancelled", extra={"delivery": row.delivery_id})
                self.db.mark_event(row.delivery_id, "failed", error=OPERATOR_CANCEL_REASON)
            else:
                tb = traceback.format_exc(limit=20)
                err = f"{exc}\n{tb}"
                max_retries = self.settings.event_max_retries
                delay = self.settings.retry_delay_seconds(row.attempts)
                if 0 < row.attempts <= max_retries and self.db.schedule_retry(
                    row.delivery_id, delay_seconds=delay, error=err
                ):
                    failure_phase = "retrying"
                    log.warning(
                        "event retry scheduled",
                        extra={
                            "delivery": row.delivery_id,
                            "key": row.issue_key,
                            "attempt": row.attempts,
                            "max_retries": max_retries,
                            "retry_in_seconds": round(delay, 1),
                        },
                    )
                else:
                    log.exception("event handler failed", extra={"delivery": row.delivery_id})
                    self.db.mark_event(row.delivery_id, "failed", error=err)
                    failure_phase = "error"
        finally:
            did_cancel = row.delivery_id in self._cancelled
            interrupted = row.delivery_id in self._shutdown_cancelled
            attempt = self._review_attempts.pop(row.delivery_id, None)
            if attempt is not None:
                if attempt.outcome == "success":
                    attempt.finish("success", attempt.detail)
                elif interrupted:
                    attempt.finish(None)
                elif did_cancel:
                    attempt.finish("error", OPERATOR_CANCEL_REASON)
                elif moved:
                    attempt.finish("waiting_for_work_slot")
                elif failure_phase is not None:
                    attempt.finish(failure_phase)
                else:
                    attempt.finish(attempt.outcome if dispatched else None, attempt.detail)
            elif did_cancel and not interrupted:
                self.review_queue_cancelled(row.delivery_id)
            # Synchronously, before any await: from here on the attempt is over.
            self._attempts.discard(row.delivery_id)
            self._cancelled.discard(row.delivery_id)
            self._shutdown_cancelled.discard(row.delivery_id)
            self._cancel_hooks.pop(row.delivery_id, None)
            # A failed cleanup must not leak the issue key or its lane slot:
            # both live only in memory, so nothing else would ever free them.
            try:
                if slot_acquired and slots is not None:
                    await slots.recycle(slot_uid, self._clear_slot)
                # A moved run needs its installed dependencies again right away.
                if not moved:
                    await self._reclaim_event_caches(row)
            finally:
                await self._release(row)
                clear_current_event(token)

    async def _reclaim_event_caches(self, row: EventRow) -> None:
        """Drop the workspace's dependency caches now that its event is over.

        Runs before `_release` so the issue key is still in `_inflight`:
        nothing can re-enter `ensure_workspace` for this issue mid-reclaim.
        Skipped during shutdown (the row resumes right after restart and the
        startup sweep covers it). Best-effort: a reclaim failure never fails
        the event.
        """
        if not self.settings.reclaim_workspace_caches or self._shutting_down:
            return
        repo, sep, number = (row.issue_key or "").rpartition("#")
        if not sep or not repo or not number.isdigit():
            return
        try:
            reclaimed = await asyncio.to_thread(self.sandbox.reclaim_workspace_caches, repo=repo, number=int(number))
        except OSError as exc:
            log.warning("workspace cache reclaim failed", extra={"key": row.issue_key, "err": str(exc)})
            return
        if reclaimed:
            log.info("workspace caches reclaimed", extra={"key": row.issue_key})

    async def _dispatch_and_mark(self, row: EventRow, *, slot_uid: int | None = None) -> None:
        await self._dispatch(row, slot_uid=slot_uid)
        if row.delivery_id in self._shutdown_cancelled and row.delivery_id in self._review_attempts:
            return
        if row.delivery_id in self._cancelled:
            self.db.mark_event(row.delivery_id, "failed", error=OPERATOR_CANCEL_REASON)
        else:
            self.db.mark_event(row.delivery_id, "done")

    async def _dispatch(self, row: EventRow, *, slot_uid: int | None = None) -> None:
        event = row.event_type
        action = str(row.payload.get("action") or "")
        log.info(
            "dispatch",
            extra={
                "event": event,
                "action": action,
                "delivery": row.delivery_id,
                "key": row.issue_key,
                "attempts": row.attempts,
                "recovered": row.attempts >= 2,
            },
        )
        if event == "issues" and action in ("opened", "reopened"):
            await tasks.triage_issue(
                settings=self.settings,
                db=self.db,
                github=self.github,
                sandbox=self.sandbox,
                git_transport=self.git_transport,
                payload=row.payload,
                delivery_id=row.delivery_id,
                attempts=row.attempts,
                slot_uid=slot_uid,
                light=row.delivery_id in self._light,
            )
        elif event == "workflow_run" and action == "completed":
            await tasks.handle_release_ci(
                settings=self.settings,
                db=self.db,
                github=self.github,
                sandbox=self.sandbox,
                git_transport=self.git_transport,
                payload=row.payload,
                delivery_id=row.delivery_id,
                attempts=row.attempts,
                slot_uid=slot_uid,
            )
        elif event == "issue_comment" and action == "created":
            issue = row.payload.get("issue") or {}
            if "pull_request" in issue:
                await tasks.handle_pr_conversation(
                    settings=self.settings,
                    db=self.db,
                    github=self.github,
                    sandbox=self.sandbox,
                    git_transport=self.git_transport,
                    payload=row.payload,
                    delivery_id=row.delivery_id,
                    attempts=row.attempts,
                    slot_uid=slot_uid,
                )
            else:
                await tasks.handle_comment(
                    settings=self.settings,
                    db=self.db,
                    github=self.github,
                    sandbox=self.sandbox,
                    git_transport=self.git_transport,
                    payload=row.payload,
                    delivery_id=row.delivery_id,
                    attempts=row.attempts,
                    slot_uid=slot_uid,
                )
        elif event == "pull_request" and (
            action in ("opened", "reopened", "ready_for_review", "labeled")
            or (action == "synchronize" and self.settings.for_repo(row.repo or "").protects_repo_config)
        ):
            review_attempt = None
            if row.repo is not None and is_review_event(event, row.payload) and self._reports_review_status(row.repo):
                if row.delivery_id in self._cancelled:
                    return
                sha = self.db.review_status_sha(row.delivery_id) or head_sha_from_payload(row.payload)
                status = None
                if sha and (row.issue_key is None or not self.db.has_pr_review_submission(row.issue_key, sha)):
                    status = self._review_status.begin(row.repo, sha, row.delivery_id)
                    if status is not None:
                        self.db.claim_review_status(row.delivery_id, row.repo, sha)
                review_attempt = ReviewAttempt(self._review_status, row.repo, row.delivery_id, status)
                self._review_attempts[row.delivery_id] = review_attempt
            await tasks.review_pr(
                light=row.delivery_id in self._light,
                settings=self.settings,
                db=self.db,
                github=self.github,
                sandbox=self.sandbox,
                git_transport=self.git_transport,
                payload=row.payload,
                delivery_id=row.delivery_id,
                attempts=row.attempts,
                slot_uid=slot_uid,
                review_attempt=review_attempt,
            )
        elif event == "pull_request_review_comment" and action == "created":
            await tasks.handle_review(
                settings=self.settings,
                db=self.db,
                github=self.github,
                sandbox=self.sandbox,
                git_transport=self.git_transport,
                payload=row.payload,
                delivery_id=row.delivery_id,
                attempts=row.attempts,
                slot_uid=slot_uid,
            )
        elif event == "issues" and action == "closed":
            await tasks.cleanup_workspace(
                settings=self.settings,
                db=self.db,
                sandbox=self.sandbox,
                payload=row.payload,
                target_state="closed",
            )
        elif event == "pull_request" and action == "closed":
            pr = row.payload.get("pull_request") or {}
            merged = bool(pr.get("merged"))
            target_state = "merged" if merged else "closed"
            await tasks.cleanup_workspace(
                settings=self.settings,
                db=self.db,
                sandbox=self.sandbox,
                payload=row.payload,
                target_state=target_state,
            )
            if merged and self.retro is not None and row.repo:
                self.retro.schedule_merged_pr(row.repo, row.payload)
        else:
            log.info("no-op dispatch", extra={"event": event, "action": action})


__all__ = ["WorkerPool"]
