"""Operator console JSON + SSE API (`/api/*`), consumed by the web app in `web/`.

The server module mounts `router`; every handler reaches the app's injected
dependencies through `request.app.state.bag` (`settings`, `db`, `github`,
`pool`, `console`). SQLite and file reads run in worker threads so a slow
query or a large session file never stalls the event loop.

Auth. Without `ROBOMP_REPLAY_TOKEN` the console admits everyone who can connect,
provided the entrypoint's firewall keeps agents from connecting
(`Settings.console_open`), and nobody otherwise. With it, every route
except `GET /api/session` needs either the `X-Robomp-Replay-Token` header (CLI,
curl) or the `robomp_console` session cookie that `POST /api/session` issues
for the token. The cookie is an HMAC of a fixed label keyed by the token, so
rotating the token ends every session. Either way, a mutation without the
token header needs `X-Robomp-Console: 1` (cross-site requests cannot set it
without a CORS preflight robomp never grants). The token is never embedded in
the page: agents on the same host can fetch `/`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from robomp.backlog import sweep_backlog
from robomp.config import Settings
from robomp.db import INACTIVE_EVENT_STATES, Database, EventState, RunRecord
from robomp.doctor import CheckResult, run_doctor
from robomp.github_backend import GitHubBackend
from robomp.github_client import WEBHOOK_EVENTS, GitHubError, RepoInvitation
from robomp.intake import (
    IntakeClient,
    IntakePoller,
    ResolvedIntakeRuntime,
    normalize_intake_url,
    resolve_intake_runtime,
)
from robomp.labels_sync import sync_repo_labels
from robomp.log_reader import LogFilter, LogTail, parse_cursor, parse_level, read_page
from robomp.manual_triage import (
    InvalidIssueRef,
    ManualTriageConflict,
    ManualTriageError,
    enqueue_manual_triage,
    parse_issue_ref,
)
from robomp.redaction import Redactor
from robomp.repo_config import RepoProfile
from robomp.routing import RetryRefused, UnknownDelivery, retry_event
from robomp.setup_wizard import webhook_url
from robomp.tasks import release_tag
from robomp.trace import (
    SessionFile,
    TracePosition,
    TraceWindow,
    UnknownCursor,
    parse_entry_id,
    parse_iso,
    read_entry,
    read_trace,
    run_window,
    safe_session_dir,
    session_files,
)
from robomp.trace_summary import crash_location

log = logging.getLogger(__name__)

SESSION_COOKIE = "robomp_console"
_LOCKED = (
    "the console is locked because agents can connect to it: give the container "
    "`cap_add: [NET_ADMIN]` or set ROBOMP_REPLAY_TOKEN, then restart roboomp"
)
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600
_SESSION_LABEL = b"robomp-console-session-v1"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def session_cookie_value(token: str) -> str:
    """The stateless session cookie for a replay token: hex HMAC-SHA256(token, fixed label)."""
    return hmac.new(token.encode("utf-8"), _SESSION_LABEL, hashlib.sha256).hexdigest()


def require_console(request: Request) -> None:
    """Admit anyone while `Settings.console_open`, else the replay token header or the session cookie.

    Mutations not carrying the token header also need `X-Robomp-Console: 1` (CSRF guard).
    """
    settings: Settings = request.app.state.bag["settings"]
    if not settings.console_open:
        if settings.replay_token is None:
            raise HTTPException(401, _LOCKED)
        token = settings.replay_token.get_secret_value()
        header = request.headers.get("X-Robomp-Replay-Token")
        if header is not None and _equal(header, token):
            return
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie is None or not _equal(cookie, session_cookie_value(token)):
            raise HTTPException(401, "unauthenticated")
    if request.method not in _SAFE_METHODS and request.headers.get("X-Robomp-Console") != "1":
        raise HTTPException(403, "requests that change state need X-Robomp-Console: 1")


# Session routes authenticate themselves; everything on `router` goes through `require_console`.
session_router = APIRouter(prefix="/api")
router = APIRouter(prefix="/api", dependencies=[Depends(require_console)])

RUN_STATES: tuple[EventState, ...] = ("queued", "running", "done", "failed", "skipped")
_ACTIVE_STATES: tuple[EventState, ...] = ("queued", "running")
_RUN_LIST_STATES: tuple[EventState, ...] = ("queued", "running", "done", "failed")
_TERMINAL_ISSUE_STATES = frozenset({"merged", "closed", "abandoned"})
_CANCEL_REASON = "cancelled by operator"

# Kind and title filters need payload fields, so they run over a window of
# rows scanned per page; the page cursor continues the scan.
RUN_SCAN_WINDOW = 1000
# A delivery-id prefix matching at most this many runs is paged as an exact,
# chronologically ordered set; broader prefixes filter the scan instead.
DELIVERY_PREFIX_CAP = 500
QUEUE_LIST_CAP = 200
RELATED_LIMIT = 50
RECENT_FAILURES = 10
SSE_POLL_SECONDS = 1.0
LOG_STREAM_BATCH_BYTES = 1 << 20
# Forge failures a console action reports as 502: API errors and transport
# failures (forge or gh-proxy unreachable, timeouts).
_FORGE_ERRORS = (GitHubError, httpx.HTTPError, OSError)
SSE_HEARTBEAT_SECONDS = 15.0
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_ISSUE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+$")
_DELIVERY_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,}$")
_ITEM_NUMBER_RE = re.compile(r"^#?(\d+)$")

KINDS = (
    "triage",
    "comment",
    "pr_comment",
    "review",
    "review_followup",
    "refusal",
    "release_ci",
    "crash",
    "performance",
    "digest",
    "cleanup",
    "other",
)
# Event types each kind can come from: a cheap pre-filter before payloads are read.
_KIND_EVENT_TYPES: dict[str, frozenset[str]] = {
    "triage": frozenset({"issues"}),
    "comment": frozenset({"issue_comment"}),
    "pr_comment": frozenset({"issue_comment"}),
    "review": frozenset({"pull_request"}),
    "review_followup": frozenset({"pull_request_review_comment"}),
    "refusal": frozenset({"pull_request"}),
    "release_ci": frozenset({"workflow_run"}),
    "crash": frozenset({"intake"}),
    "performance": frozenset({"intake"}),
    "digest": frozenset({"intake"}),
    "cleanup": frozenset({"issues", "pull_request"}),
}


def run_kind(event_type: str, action: str | None, *, on_pull_request: bool, protects_repo_config: bool) -> str:
    """What a run does, from its webhook event: the console's `kind` label."""
    if event_type == "issues":
        if action in ("opened", "reopened"):
            return "triage"
        return "cleanup" if action == "closed" else "other"
    if event_type == "issue_comment":
        return "pr_comment" if on_pull_request else "comment"
    if event_type == "pull_request":
        if action in ("opened", "reopened", "ready_for_review", "labeled"):
            return "review"
        if action == "synchronize":
            return "refusal" if protects_repo_config else "other"
        return "cleanup" if action == "closed" else "other"
    if event_type == "pull_request_review_comment":
        return "review_followup"
    if event_type == "workflow_run":
        return "release_ci"
    if event_type == "intake":
        return action if action in ("crash", "performance", "digest") else "other"
    return "other"


def error_summary(error: str | None) -> str | None:
    """First meaningful line of a stored error (the exception message, not traceback noise), ≤200 chars."""
    if not error:
        return None
    lines = [line.rstrip() for line in error.splitlines() if line.strip()]
    meaningful = [
        line for line in lines if not line.startswith((" ", "\t")) and line != "Traceback (most recent call last):"
    ]
    picked = meaningful[0] if meaningful else (lines[0] if lines else "")
    return picked.strip()[:200] or None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# lanes + per-app helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LaneDef:
    name: str
    capacity: int
    repos: tuple[str, ...]
    """Lower-case served repos."""
    manifest: str | None
    owned: bool
    """A manifest lane (False: the shared pool of repos no manifest owns)."""


def _unique_name(taken: set[str]) -> str:
    """`default`, else `shared`, else `shared-2`, `shared-3`, … : never one of `taken`."""
    for name in ("default", "shared"):
        if name not in taken:
            return name
    suffix = 2
    while f"shared-{suffix}" in taken:
        suffix += 1
    return f"shared-{suffix}"


class Console:
    """Settings-derived lookups the handlers share (lanes, profiles); built once per app."""

    def __init__(self, settings: Settings, redactor: Redactor) -> None:
        self.settings = settings
        self.redactor = redactor
        self.repos: tuple[str, ...] = tuple(sorted(settings.repo_allowlist))
        lanes: list[LaneDef] = []
        manifests = settings.manifests
        paths = [m.source_path for m in manifests.manifests] if manifests is not None else []
        owned: set[str] = set()
        for index, lane in enumerate(settings.lanes()):
            path = paths[index] if index < len(paths) else None
            repos = tuple(sorted(repo for repo in lane.repos if repo in settings.repo_allowlist))
            owned.update(lane.repos)
            lanes.append(
                LaneDef(
                    name=lane.name,
                    capacity=lane.capacity if lane.capacity is not None else settings.max_concurrency,
                    repos=repos,
                    manifest=str(path) if path is not None else None,
                    owned=True,
                )
            )
        unowned = tuple(repo for repo in self.repos if repo not in owned)
        self.owned_repos = frozenset(owned)
        self.shared: LaneDef | None = None
        if unowned or not lanes:
            self.shared = LaneDef(
                _unique_name({lane.name for lane in lanes}), settings.max_concurrency, unowned, None, owned=False
            )
            lanes.append(self.shared)
        self.lanes: tuple[LaneDef, ...] = tuple(lanes)
        self._by_repo = {repo: lane for lane in lanes if lane.owned for repo in lane.repos}
        self._profiles: dict[str, RepoProfile] = {}

    def lane_for(self, repo: str | None) -> LaneDef | None:
        """The lane serving `repo`: its manifest's, else the shared pool; None for unserved repos."""
        if repo is None:
            return None
        key = repo.lower()
        lane = self._by_repo.get(key)
        if lane is None and key in self.settings.repo_allowlist:
            lane = self.shared
        return lane

    def served(self, repo: str) -> str | None:
        """The canonical (lower-case) name of a served repo, else None."""
        key = repo.strip().lower()
        return key if key in self.settings.repo_allowlist else None

    def profile(self, repo: str) -> RepoProfile:
        key = repo.lower()
        if key not in self._profiles:
            self._profiles[key] = self.settings.for_repo(key)
        return self._profiles[key]

    def _protects(self, repo: str | None) -> bool:
        if repo is None:
            return False
        try:
            return self.profile(repo).protects_repo_config
        except Exception:
            return False

    def kind(self, record: RunRecord) -> str:
        return run_kind(
            record.event_type,
            record.action,
            on_pull_request=record.on_pull_request,
            protects_repo_config=record.event_type == "pull_request"
            and record.action == "synchronize"
            and self._protects(record.repo),
        )

    def summary(self, record: RunRecord, now: datetime) -> dict[str, Any]:
        number = None
        if record.issue_key:
            tail = record.issue_key.rpartition("#")[2]
            number = int(tail) if tail.isdigit() else None
        started = parse_iso(record.started_at)
        finished = parse_iso(record.finished_at)
        duration: float | None = None
        if started is not None:
            if record.state == "running":
                duration = max(0.0, (now - started).total_seconds())
            elif record.state in INACTIVE_EVENT_STATES and finished is not None:
                duration = max(0.0, (finished - started).total_seconds())
        lane = self.lane_for(record.repo)
        return {
            "delivery_id": record.delivery_id,
            "repo": record.repo,
            "issue_key": record.issue_key,
            "number": number,
            "title": record.title,
            "html_url": record.html_url,
            "kind": self.kind(record),
            "event_type": record.event_type,
            "action": record.action,
            "state": record.state,
            "retryable": record.state in ("done", "failed") or record.cancelled,
            "attempts": record.attempts,
            "model": record.model,
            "lane": lane.name if lane is not None else None,
            "received_at": record.received_at,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "duration_seconds": duration,
            "error_summary": error_summary(record.error_head),
            "issue_state": record.issue_state,
            "classification": record.classification,
            "pr_number": record.pr_number,
            "priority": record.priority,
            "author": record.author,
        }

    def summaries(self, records: Iterable[RunRecord]) -> list[dict[str, Any]]:
        now = _now()
        return [self.summary(record, now) for record in records]

    def lane_infos(self, active: Sequence[tuple[str | None, str, int]]) -> list[dict[str, Any]]:
        counts: dict[str, dict[str, int]] = {lane.name: {"running": 0, "queued": 0} for lane in self.lanes}
        for repo, state, count in active:
            lane = self.lane_for(repo)
            if lane is not None and state in ("running", "queued"):
                counts[lane.name][state] += count
        return [self.lane_info(lane, **counts[lane.name]) for lane in self.lanes]

    @staticmethod
    def lane_info(lane: LaneDef, *, running: int, queued: int) -> dict[str, Any]:
        return {
            "name": lane.name,
            "capacity": lane.capacity,
            "repos": list(lane.repos),
            "running": running,
            "queued": queued,
            "manifest": lane.manifest,
        }


# ---------------------------------------------------------------------------
# request plumbing
# ---------------------------------------------------------------------------


def _bag(request: Request) -> dict[str, Any]:
    return request.app.state.bag


class SessionBody(BaseModel):
    token: str


@session_router.get("/session")
async def api_session(request: Request) -> dict[str, bool]:
    """Whether this browser may use the console, and whether that takes a session."""
    settings: Settings = _bag(request)["settings"]
    if settings.replay_token is None:
        return {"authenticated": settings.console_open, "auth_enabled": not settings.console_open}
    cookie = request.cookies.get(SESSION_COOKIE)
    expected = session_cookie_value(settings.replay_token.get_secret_value())
    return {"authenticated": cookie is not None and _equal(cookie, expected), "auth_enabled": True}


@session_router.post("/session")
async def api_session_login(request: Request, body: SessionBody, response: Response) -> dict[str, bool]:
    """Exchange the replay token for the HttpOnly session cookie; 409 when no token is configured."""
    settings: Settings = _bag(request)["settings"]
    if settings.replay_token is None:
        raise HTTPException(409, "the console is open, no token is set" if settings.console_open else _LOCKED)
    token = settings.replay_token.get_secret_value()
    if not _equal(body.token, token):
        raise HTTPException(401, "invalid token")
    response.set_cookie(
        SESSION_COOKIE,
        session_cookie_value(token),
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return {"authenticated": True}


@session_router.delete("/session")
async def api_session_logout(request: Request, response: Response) -> dict[str, bool]:
    response.delete_cookie(
        SESSION_COOKIE, path="/", httponly=True, samesite="strict", secure=request.url.scheme == "https"
    )
    return {"authenticated": False}


def _encode_position(position: tuple[str, int]) -> str:
    return f"{position[0]}~{position[1]}"


def _decode_position(cursor: str | None) -> tuple[str, int] | None:
    if not cursor:
        return None
    value, sep, rowid = cursor.rpartition("~")
    if not sep or not value or not rowid.isdigit():
        raise HTTPException(400, f"invalid cursor {cursor!r}")
    return value, int(rowid)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _repo_or_404(console: Console, owner: str, name: str) -> str:
    repo = console.served(f"{owner}/{name}")
    if repo is None:
        raise HTTPException(404, f"{owner}/{name} is not served by this instance")
    return repo


_SSE_FIELD_JUNK = re.compile(r"[\r\n\x00]")


def _sse(event: str, data: Any, *, event_id: str | None = None) -> bytes:
    """One SSE frame. CR, LF and NUL are stripped from `event` / `id`: they come from agent-writable files
    and could otherwise inject frames. `data` is JSON, which never contains a raw newline."""
    head = f"id: {_SSE_FIELD_JUNK.sub('', event_id)}\n" if event_id is not None else ""
    return (
        f"{head}event: {_SSE_FIELD_JUNK.sub('', event)}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
    )


@dataclass(frozen=True, slots=True)
class _Poll:
    frames: bytes
    done: bool = False
    """The stream is over (sent after `frames`)."""
    more: bool = False
    """More is already waiting: poll again at once instead of sleeping."""


async def _stream(request: Request, poll: Callable[[], Awaitable[_Poll]]) -> AsyncIterator[bytes]:
    """Drive an SSE body from bounded `poll()` batches (each built off the event loop).

    Checks for a disconnect before every batch, polls again at once while a
    batch reports `more`, else every `SSE_POLL_SECONDS`, and sends a comment
    heartbeat when idle for `SSE_HEARTBEAT_SECONDS`.
    """
    # Flush headers at once (buffering proxies hold them until the first body
    # chunk) and set the client's reconnect delay.
    yield b"retry: 3000\n: open\n\n"
    last_sent = time.monotonic()
    while True:
        if await request.is_disconnected():
            return
        batch = await poll()
        if batch.frames:
            yield batch.frames
            last_sent = time.monotonic()
        if batch.done:
            return
        if batch.more:
            continue
        if time.monotonic() - last_sent >= SSE_HEARTBEAT_SECONDS:
            yield b": heartbeat\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(SSE_POLL_SECONDS)


def _stream_response(body: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(body, media_type="text/event-stream", headers=_SSE_HEADERS)


# ---------------------------------------------------------------------------
# config / overview
# ---------------------------------------------------------------------------


def _version(request: Request) -> str:
    try:
        return metadata.version("roboomp")
    except metadata.PackageNotFoundError:
        return request.app.version


@router.get("/config")
async def api_config(request: Request) -> dict[str, Any]:
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    console: Console = bag["console"]
    db: Database = bag["db"]
    active = await asyncio.to_thread(db.lane_counts_by_repo)
    started = datetime.fromtimestamp(float(bag.get("started_at") or time.time()), UTC)
    return {
        "instance": {
            "brand_name": cfg.brand_name,
            "bot_login": cfg.bot_login,
            "version": _version(request),
            "started_at": _iso(started),
            "forge_web_url": cfg.forge_web_url.rstrip("/"),
            "github_mode": "proxy" if cfg.resolved_github_mode == "proxy" else "pat",
        },
        "lanes": console.lane_infos(active),
        "repos": list(console.repos),
    }


def _repo_summaries(
    db: Database, console: Console, repos: Sequence[str], since: str, active: Sequence[tuple[str | None, str, int]]
) -> list[dict[str, Any]]:
    finished = db.finished_counts_by_repo(since)
    per_repo: dict[str, dict[str, int]] = {}
    for repo, state, count in (*active, *finished):
        if repo is None:
            continue
        bucket = per_repo.setdefault(repo.lower(), {})
        bucket[state] = bucket.get(state, 0) + count
    stats = db.repo_stats(repos)
    out = []
    for repo in repos:
        figures = stats[repo.lower()]
        counts = per_repo.get(repo.lower(), {})
        lane = console.lane_for(repo)
        try:
            profile = console.profile(repo)
            pr_review, release = profile.pr_review.enabled, profile.release.enabled
        except Exception:
            pr_review = release = False
        out.append(
            {
                "repo": repo,
                "lane": lane.name if lane is not None else None,
                "manifest": lane.manifest if lane is not None else None,
                "open_issues": figures.open_issues,
                "open_prs": figures.open_prs,
                "handled": figures.handled,
                "queued": counts.get("queued", 0),
                "running": counts.get("running", 0),
                "done_24h": counts.get("done", 0),
                "failed_24h": counts.get("failed", 0),
                "last_activity_at": figures.last_activity_at,
                "pr_review_enabled": pr_review,
                "release_enabled": release,
                "index_synced_at": figures.index_synced_at,
            }
        )
    return out


@router.get("/overview")
async def api_overview(request: Request) -> dict[str, Any]:
    bag = _bag(request)
    db: Database = bag["db"]
    console: Console = bag["console"]

    def collect() -> dict[str, Any]:
        now = _now()
        since = _iso(now - timedelta(hours=24))
        first_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        hours = [first_hour + timedelta(hours=i) for i in range(24)]
        by_hour: dict[str, dict[str, int]] = {}
        for prefix, state, count in db.finished_by_hour(_iso(first_hour)):
            by_hour.setdefault(prefix, {})[state] = count
        active = db.active_counts_by_repo()
        running = db.run_records([rowid for _, rowid in db.run_positions(states=("running",), limit=200)])
        failures = db.run_records(db.recent_failure_rowids(since, limit=RECENT_FAILURES))
        return {
            "now": _iso(now),
            "counts": db.console_counts(since),
            "lanes": console.lane_infos(db.lane_counts_by_repo()),
            "running": console.summaries(running),
            "recent_failures": console.summaries(failures),
            "throughput": [
                {
                    "hour": hour.strftime("%Y-%m-%dT%H:00:00Z"),
                    "done": by_hour.get(hour.strftime("%Y-%m-%dT%H"), {}).get("done", 0),
                    "failed": by_hour.get(hour.strftime("%Y-%m-%dT%H"), {}).get("failed", 0),
                }
                for hour in hours
            ],
            "repos": _repo_summaries(db, console, console.repos, since, active),
        }

    return await asyncio.to_thread(collect)


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------


def _parse_states(raw: str | None, include_skipped: bool) -> tuple[EventState, ...]:
    if not raw:
        return RUN_STATES if include_skipped else _RUN_LIST_STATES
    states = tuple(dict.fromkeys(piece.strip() for piece in raw.split(",") if piece.strip()))
    unknown = [state for state in states if state not in RUN_STATES]
    if unknown:
        raise HTTPException(400, f"unknown state(s) {', '.join(unknown)}; expected {', '.join(RUN_STATES)}")
    return states  # type: ignore[return-value]


@router.get("/runs")
async def api_runs(
    request: Request,
    repo: str | None = None,
    state: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    include_skipped: bool = False,
    cursor: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Newest-first runs. `q` is a delivery-id prefix, an `owner/repo#N` issue, or a title substring.

    Kind, title and broad delivery-prefix filters cannot be answered from an
    index, so a page inspects at most `RUN_SCAN_WINDOW` candidate rows (in
    index order, payloads read only for rows that pass the cheap checks);
    `next_cursor` continues after the last inspected row even when the page
    came back short.
    """
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]
    states = _parse_states(state, include_skipped)
    if kind is not None and kind not in KINDS:
        raise HTTPException(400, f"unknown kind {kind!r}; expected one of {', '.join(KINDS)}")
    limit = _clamp(limit, 1, 200)
    before = _decode_position(cursor)
    query = (q or "").strip()
    repo_filter = repo.strip() if repo else None

    event_types = _KIND_EVENT_TYPES.get(kind) if kind is not None else None

    def matches(record: RunRecord, title_q: str | None) -> bool:
        if kind is not None and console.kind(record) != kind:
            return False
        return title_q is None or title_q in (record.title or "").casefold()

    def page(
        records: Iterable[tuple[tuple[str, int], RunRecord | None]], title_q: str | None, needed: int
    ) -> tuple[list[RunRecord], tuple[str, int] | None, bool]:
        """Consume candidates in order until `needed` match: (matches, last inspected position, all inspected?)."""
        results: list[RunRecord] = []
        last: tuple[str, int] | None = None
        for position, record in records:
            last = position
            if record is not None and matches(record, title_q):
                results.append(record)
                if len(results) >= needed:
                    return results, last, False
        return results, last, True

    def by_prefix(rowids: Sequence[int]) -> dict[str, Any]:
        """A complete (small) set of delivery-prefix matches, filtered and ordered before paging."""
        keyed = sorted(
            (
                (received_at, rowid)
                for received_at, rowid, state_, repo_ in db.run_sort_keys(rowids)
                if state_ in states
                and (repo_filter is None or (repo_ or "").lower() == repo_filter.lower())
                and (before is None or (received_at, rowid) < before)
            ),
            reverse=True,
        )
        results: list[RunRecord] = []
        for start in range(0, len(keyed), limit):
            chunk = keyed[start : start + limit]
            records = {r.rowid: r for r in db.run_records([rowid for _, rowid in chunk])}
            found, last, complete = page(((pos, records.get(pos[1])) for pos in chunk), None, limit - len(results))
            results.extend(found)
            if len(results) >= limit:
                more = not complete or start + limit < len(keyed)
                return {"runs": console.summaries(results), "next_cursor": _encode_position(last) if more else None}
        return {"runs": console.summaries(results), "next_cursor": None}

    def scan(issue_key: str | None, title_q: str | None, prefix: str | None) -> dict[str, Any]:
        cheap_filter = event_types is not None or prefix is not None
        batch = max(limit, 200) if cheap_filter or kind is not None or title_q is not None else limit
        results: list[RunRecord] = []
        position = before
        scanned = 0
        while len(results) < limit and scanned < RUN_SCAN_WINDOW:
            positions = db.run_positions(
                states=states, repo=repo_filter, issue_key=issue_key, before=position, limit=batch
            )
            keep = [rowid for _, rowid in positions]
            if cheap_filter:
                heads = db.run_heads(keep)
                keep = [
                    rowid
                    for rowid in keep
                    if rowid in heads
                    and (event_types is None or heads[rowid][1] in event_types)
                    and (prefix is None or heads[rowid][0].startswith(prefix))
                ]
            records = {r.rowid: r for r in db.run_records(keep)}
            found, last, complete = page(
                ((pos, records.get(pos[1])) for pos in positions), title_q, limit - len(results)
            )
            results.extend(found)
            scanned += len(positions)
            position = last or position
            if complete and len(positions) < batch:
                return {"runs": console.summaries(results), "next_cursor": None}
        return {
            "runs": console.summaries(results),
            "next_cursor": _encode_position(position) if position is not None else None,
        }

    def collect() -> dict[str, Any]:
        if not query:
            return scan(None, None, None)
        if _ISSUE_KEY_RE.match(query):
            return scan(query, None, None)
        if _DELIVERY_PREFIX_RE.match(query):
            rowids = db.delivery_prefix_rowids(query, limit=DELIVERY_PREFIX_CAP + 1)
            if len(rowids) > DELIVERY_PREFIX_CAP:
                return scan(None, None, query)
            if rowids:
                return by_prefix(rowids)
        return scan(None, query.casefold(), None)

    return await asyncio.to_thread(collect)


@dataclass(frozen=True, slots=True)
class _RunSources:
    """Where a run's host-tool audit rows and omp session live."""

    audit_key: str | None
    """`tool_calls.issue_key`: the issue key, or `<repo>#<tag>` for release-CI runs."""
    session_dir: str | None
    """As stored; vetted by `files()` before anything is read."""

    def files(self, console: Console) -> list[SessionFile]:
        if self.session_dir is None:
            return []
        directory = safe_session_dir(Path(self.session_dir), console.settings.workspace_root)
        if directory is None:
            return []
        # Agents can name these files, and the name is part of every entry id, which must stay as it is.
        return [file for file in session_files([directory]) if console.redactor.text(file.name) == file.name]


def _run_sources(db: Database, console: Console, record: RunRecord) -> _RunSources:
    if record.event_type == "workflow_run" and record.repo:
        payload = {
            "workflow_run": {"head_commit": {"message": record.release_message or ""}},
            "repository": {"full_name": record.repo},
        }
        try:
            tag = release_tag(console.settings, payload)
        except Exception:
            tag = None
        if tag is None:
            return _RunSources(None, None)
        key = f"{record.repo}#{tag}"
        release = db.get_release(key)
        return _RunSources(key, release.session_dir if release is not None else None)
    if record.issue_key is None:
        return _RunSources(None, None)
    issue = db.issues_by_keys([record.issue_key]).get(record.issue_key.lower())
    return _RunSources(record.issue_key, issue.session_dir if issue is not None else None)


def _record_or_404(db: Database, delivery_id: str) -> RunRecord:
    record = db.run_record(delivery_id)
    if record is None:
        raise HTTPException(404, f"unknown delivery {delivery_id}")
    return record


@router.get("/runs/{delivery_id}")
async def api_run(request: Request, delivery_id: str) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]

    def collect() -> dict[str, Any]:
        record = _record_or_404(db, delivery_id)
        event = db.get_event(delivery_id)
        issue_payload: dict[str, Any] | None = None
        related: list[RunRecord] = []
        if record.issue_key is not None:
            issue = db.issues_by_keys([record.issue_key]).get(record.issue_key.lower())
            if issue is not None:
                issue_payload = {
                    "key": issue.key,
                    "state": issue.state,
                    "classification": issue.classification,
                    "branch": issue.branch,
                    "pr_number": issue.pr_number,
                    "session_dir_present": bool(issue.session_dir)
                    and safe_session_dir(Path(issue.session_dir), console.settings.workspace_root) is not None,
                    "updated_at": issue.updated_at,
                }
            positions = db.run_positions(states=_RUN_LIST_STATES, issue_key=record.issue_key, limit=RELATED_LIMIT + 1)
            related = [r for r in db.run_records([rowid for _, rowid in positions]) if r.rowid != record.rowid]
        files = _run_sources(db, console, record).files(console) if record.started_at else []
        return {
            "run": console.summary(record, _now()),
            "last_error": db.event_last_error(delivery_id),
            "payload": event.payload if event is not None else {},
            "issue": issue_payload,
            "related": console.summaries(related[:RELATED_LIMIT]),
            "trace_available": bool(files),
        }

    return await asyncio.to_thread(collect)


def _run_window(record: RunRecord) -> TraceWindow | None:
    """The run's current attempt window; None while queued (a requeued run has no attempt yet)."""
    if record.state == "queued":
        return None
    return run_window(record.started_at, record.finished_at, terminal=record.state in INACTIVE_EVENT_STATES)


@router.get("/runs/{delivery_id}/tools")
async def api_run_tools(request: Request, delivery_id: str) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]

    def collect() -> dict[str, Any]:
        record = _record_or_404(db, delivery_id)
        window = _run_window(record)
        audit_key = _run_sources(db, console, record).audit_key
        if window is None or audit_key is None:
            return {"calls": []}
        start = _iso(datetime.fromtimestamp(window.start, UTC))
        end = _iso(datetime.fromtimestamp(window.end, UTC)) if window.end is not None else _iso(_now())
        rows = db.tool_calls_between(audit_key, start, end)
        return {
            "calls": [
                {
                    "id": row.id,
                    "tool": row.tool,
                    "args": row.args,
                    "result": row.result,
                    "error": row.error,
                    "ts": row.ts,
                }
                for row in rows
            ]
        }

    return await asyncio.to_thread(collect)


def _trace_cursor(cursor: str | None) -> TracePosition | None:
    if not cursor:
        return None
    position = parse_entry_id(cursor)
    if position is None:
        raise HTTPException(400, f"invalid trace cursor {cursor!r}")
    return position


def _read_run_trace(
    db: Database,
    console: Console,
    record: RunRecord,
    *,
    after: TracePosition | None,
    limit: int,
    tail: bool = False,
) -> list[dict[str, Any]]:
    window = _run_window(record)
    if window is None:
        return []
    files = _run_sources(db, console, record).files(console)
    try:
        return read_trace(files, window, console.redactor, after=after, limit=limit, tail=tail)
    except UnknownCursor as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/runs/{delivery_id}/trace")
async def api_run_trace(
    request: Request,
    delivery_id: str,
    cursor: str | None = None,
    limit: int = 200,
    tail: int | None = Query(None, ge=1, le=200),
) -> dict[str, Any]:
    """Trace entries oldest first, strictly after `cursor`. `tail=N` returns the last N instead.

    `next_cursor` is the id of the last entry returned (the incoming cursor
    when nothing new arrived), so polling with it yields only newer entries.
    """
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]
    after = _trace_cursor(cursor)
    limit = _clamp(limit, 1, 1000)

    def collect() -> dict[str, Any]:
        record = _record_or_404(db, delivery_id)
        if tail is not None:
            entries = _read_run_trace(db, console, record, after=after, limit=tail, tail=True)
        else:
            entries = _read_run_trace(db, console, record, after=after, limit=limit)
        next_cursor = entries[-1]["id"] if entries else cursor or None
        return {"entries": entries, "next_cursor": next_cursor, "live": record.state in _ACTIVE_STATES}

    return await asyncio.to_thread(collect)


TRACE_STREAM_BATCH = 200


@router.get("/runs/{delivery_id}/trace/stream")
async def api_run_trace_stream(
    request: Request,
    delivery_id: str,
    cursor: str | None = None,
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """SSE: replay the trace after `cursor` in bounded batches, tail it while the run is active, then `end`.

    `end` is sent only once the run is terminal and a batch came back short,
    so the terminal window has been read to its end.
    """
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]
    after = _trace_cursor(last_event_id or cursor)
    record = await asyncio.to_thread(_record_or_404, db, delivery_id)
    # Rejects an unknown cursor with 400 before the stream starts.
    await asyncio.to_thread(_read_run_trace, db, console, record, after=after, limit=1)
    state: dict[str, Any] = {"after": after, "run_state": None}

    def poll_sync() -> _Poll:
        record = db.run_record(delivery_id)
        if record is None:
            return _Poll(_sse("end", {}), done=True)
        # The state is read BEFORE the entries: a terminal state seen here
        # guarantees the reads below include everything the attempt wrote.
        try:
            entries = _read_run_trace(db, console, record, after=state["after"], limit=TRACE_STREAM_BATCH)
        except HTTPException:
            entries, state["after"] = [], None  # the cursor's file vanished: restart the window
        frames = b"".join(_sse("entry", entry, event_id=entry["id"]) for entry in entries)
        if entries:
            state["after"] = parse_entry_id(entries[-1]["id"])
        if len(entries) >= TRACE_STREAM_BATCH:
            return _Poll(frames, more=True)
        if record.state != state["run_state"]:
            state["run_state"] = record.state
            frames += _sse("state", {"state": record.state})
        if record.state in INACTIVE_EVENT_STATES:
            return _Poll(frames + _sse("end", {"state": record.state}), done=True)
        return _Poll(frames)

    async def poll() -> _Poll:
        return await asyncio.to_thread(poll_sync)

    return _stream_response(_stream(request, poll))


@router.get("/runs/{delivery_id}/trace/{entry_id}")
async def api_run_trace_entry(request: Request, delivery_id: str, entry_id: str) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]

    def collect() -> dict[str, Any] | None:
        record = _record_or_404(db, delivery_id)
        window = _run_window(record)
        if window is None:
            return None
        return read_entry(_run_sources(db, console, record).files(console), window, entry_id, console.redactor)

    entry = await asyncio.to_thread(collect)
    if entry is None:
        raise HTTPException(404, f"no trace entry {entry_id} in this run")
    return entry


# ---------------------------------------------------------------------------
# run actions
# ---------------------------------------------------------------------------


@router.post("/runs/{delivery_id}/retry")
async def api_run_retry(request: Request, delivery_id: str) -> dict[str, Any]:
    bag = _bag(request)
    try:
        await asyncio.to_thread(retry_event, delivery_id, settings=bag["settings"], db=bag["db"])
    except UnknownDelivery as exc:
        raise HTTPException(404, str(exc)) from exc
    except RetryRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    bag["pool"].wake()
    log.info("console retry", extra={"delivery": delivery_id})
    return {"delivery_id": delivery_id, "state": "queued"}


@router.post("/runs/{delivery_id}/cancel")
async def api_run_cancel(request: Request, delivery_id: str) -> dict[str, Any]:
    """Queued → skipped; running → cooperative cancel through the pool (the run then fails as cancelled)."""
    bag = _bag(request)
    db: Database = bag["db"]
    event = await asyncio.to_thread(db.run_state, delivery_id)
    if event is None:
        raise HTTPException(404, f"unknown delivery {delivery_id}")
    if event[0] == "queued":
        if await asyncio.to_thread(db.cancel_queued_event, delivery_id, reason=_CANCEL_REASON):
            log.info("console cancel", extra={"delivery": delivery_id, "state": "queued"})
            return {"delivery_id": delivery_id, "state": "skipped"}
        event = await asyncio.to_thread(db.run_state, delivery_id)  # claimed meanwhile
        assert event is not None
    if event[0] != "running":
        raise HTTPException(409, f"delivery {delivery_id} is {event[0]}; only queued or running runs can be cancelled")
    # Only the attempt in progress is cancelled; one that ended meanwhile is
    # left alone, so the request can never carry over to a later retry.
    if not await bag["pool"].cancel_event(delivery_id):
        current = await asyncio.to_thread(db.run_state, delivery_id)
        now = current[0] if current is not None else "gone"
        raise HTTPException(409, f"delivery {delivery_id} has no attempt in progress (now {now})")
    log.info("console cancel", extra={"delivery": delivery_id, "state": "running"})
    return {"delivery_id": delivery_id, "state": "running"}


@router.post("/runs/{delivery_id}/promote")
async def api_run_promote(request: Request, delivery_id: str) -> dict[str, Any]:
    """Move a queued run ahead of everything queued in its lane."""
    bag = _bag(request)
    db: Database = bag["db"]
    console: Console = bag["console"]
    event = await asyncio.to_thread(db.get_event, delivery_id)
    if event is None:
        raise HTTPException(404, f"unknown delivery {delivery_id}")
    lane = console.lane_for(event.repo)
    lane_repos = lane.repos if lane is not None and lane.owned else None
    priority = await asyncio.to_thread(
        db.promote_queued_event, delivery_id, lane_repos=lane_repos, other_lane_repos=console.owned_repos
    )
    if priority is None:
        raise HTTPException(409, f"delivery {delivery_id} is not queued")
    log.info("console promote", extra={"delivery": delivery_id, "priority": priority})
    return {"delivery_id": delivery_id, "priority": priority}


class TriageBody(BaseModel):
    issue: str


@router.post("/triage", status_code=202)
async def api_triage(request: Request, body: TriageBody) -> dict[str, Any]:
    """Fetch an issue (`owner/repo#N` or its URL) from the forge and queue it as if just opened."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    try:
        repo_full, number = parse_issue_ref(body.issue, web_url=cfg.forge_web_url)
    except InvalidIssueRef as exc:
        raise HTTPException(400, str(exc)) from exc
    if not cfg.allows(repo_full):
        raise HTTPException(403, f"{repo_full} is not served by this instance")
    try:
        delivery = await enqueue_manual_triage(db=bag["db"], github=bag["github"], repo_full=repo_full, number=number)
    except ManualTriageConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ManualTriageError as exc:
        raise HTTPException(400, str(exc)) from exc
    except _FORGE_ERRORS as exc:
        raise HTTPException(502, f"forge error: {_describe(exc)}") from exc
    bag["pool"].wake()
    log.info("console triage", extra={"delivery": delivery, "issue": f"{repo_full}#{number}"})
    return {"delivery_id": delivery, "state": "queued"}


# ---------------------------------------------------------------------------
# queue
# ---------------------------------------------------------------------------


@router.get("/queue")
async def api_queue(request: Request) -> dict[str, Any]:
    """Per lane: running runs and the queued list in claim order (first `QUEUE_LIST_CAP`); plus light slot use.

    A lane's `running` list has every run of its repos; its count only those holding a lane slot.
    """
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]

    def collect() -> dict[str, Any]:
        groups: dict[str | None, dict[str, list[int]]] = {
            lane.name: {"running": [], "queued": []} for lane in console.lanes
        }
        queued_total: dict[str | None, int] = {}
        for rowid, repo in db.queued_claim_order():
            lane = console.lane_for(repo)
            name = lane.name if lane is not None else None
            groups.setdefault(name, {"running": [], "queued": []})
            queued_total[name] = queued_total.get(name, 0) + 1
            if len(groups[name]["queued"]) < QUEUE_LIST_CAP:
                groups[name]["queued"].append(rowid)
        running_records = db.run_records([rowid for _, rowid in db.run_positions(states=("running",), limit=1000)])
        running_by_lane: dict[str | None, list[RunRecord]] = {}
        for record in running_records:
            lane = console.lane_for(record.repo)
            name = lane.name if lane is not None else None
            groups.setdefault(name, {"running": [], "queued": []})
            running_by_lane.setdefault(name, []).append(record)
        queued_records = {r.rowid: r for r in db.run_records([i for g in groups.values() for i in g["queued"]])}
        lane_defs = {lane.name: lane for lane in console.lanes}
        out = []
        for name, group in groups.items():
            lane = lane_defs.get(name) if name is not None else None
            if lane is None:
                lane = LaneDef("unassigned", console.settings.max_concurrency, (), None, owned=False)
            running = running_by_lane.get(name, [])
            queued = [queued_records[i] for i in group["queued"] if i in queued_records]
            out.append(
                {
                    "lane": Console.lane_info(
                        lane,
                        running=sum(record.pool == "work" for record in running),
                        queued=queued_total.get(name, 0),
                    ),
                    "running": console.summaries(running),
                    "queued": console.summaries(queued),
                }
            )
        light = {
            "running": sum(record.pool == "light" for record in running_records),
            "capacity": console.settings.light_concurrency,
        }
        return {"lanes": out, "light": light}

    return await asyncio.to_thread(collect)


# ---------------------------------------------------------------------------
# repos
# ---------------------------------------------------------------------------


@router.get("/repos")
async def api_repos(request: Request) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]

    def collect() -> dict[str, Any]:
        since = _iso(_now() - timedelta(hours=24))
        return {"repos": _repo_summaries(db, console, console.repos, since, db.active_counts_by_repo())}

    return await asyncio.to_thread(collect)


def _profile_json(profile: RepoProfile) -> dict[str, Any]:
    """The resolved profile as JSON; `workspace.env` values and home-file contents are withheld."""
    data = profile.model_dump(mode="json")
    workspace = data.get("workspace") or {}
    if isinstance(workspace.get("env"), dict):
        workspace["env"] = dict.fromkeys(workspace["env"], "<redacted>")
    if isinstance(workspace.get("home_files"), dict):
        workspace["home_files"] = {path: f"<{len(text)} chars>" for path, text in workspace["home_files"].items()}
    return data


@router.get("/repos/{owner}/{name}")
async def api_repo(request: Request, owner: str, name: str) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]
    repo = _repo_or_404(console, owner, name)

    def collect() -> dict[str, Any]:
        since = _iso(_now() - timedelta(hours=24))
        summary = _repo_summaries(db, console, (repo,), since, db.active_counts_by_repo())[0]
        lane = console.lane_for(repo)
        return {
            "summary": summary,
            "profile": _profile_json(console.profile(repo)),
            "manifest_path": lane.manifest if lane is not None else None,
        }

    return await asyncio.to_thread(collect)


@router.get("/repos/{owner}/{name}/items")
async def api_repo_items(
    request: Request,
    owner: str,
    name: str,
    state: str = "open",
    kind: str = "all",
    q: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Open (or all) issues + PRs from the local index, joined with robomp's state and latest run."""
    db: Database = _bag(request)["db"]
    console: Console = _bag(request)["console"]
    repo = _repo_or_404(console, owner, name)
    if state not in ("open", "all"):
        raise HTTPException(400, "state must be open or all")
    if kind not in ("issue", "pr", "all"):
        raise HTTPException(400, "kind must be issue, pr or all")
    limit = _clamp(limit, 1, 200)
    before = _decode_position(cursor)
    query = (q or "").strip()
    number_match = _ITEM_NUMBER_RE.match(query)

    def collect() -> dict[str, Any]:
        positions = db.index_item_positions(
            repo,
            open_only=state == "open",
            is_pr=None if kind == "all" else kind == "pr",
            number=int(number_match.group(1)) if number_match else None,
            title_like=query if query and not number_match else None,
            before=before,
            limit=limit,
        )
        items = db.index_items([rowid for _, rowid in positions])
        keys = [f"{repo}#{item.number}" for item in items]
        issues = db.issues_by_keys(keys)
        latest_ids = db.latest_run_rowids(keys)
        latest = {r.rowid: r for r in db.run_records(list(latest_ids.values()))}
        now = _now()
        out = []
        for item, key in zip(items, keys, strict=True):
            issue = issues.get(key.lower())
            run_id = latest_ids.get(key.lower())
            out.append(
                {
                    "number": item.number,
                    "is_pr": item.is_pr,
                    "title": item.title,
                    "author": item.author,
                    "labels": list(item.labels),
                    "state": item.state,
                    "state_reason": item.state_reason,
                    "html_url": item.html_url,
                    "updated_at": item.updated_at,
                    "robomp": None
                    if issue is None
                    else {
                        "state": issue.state,
                        "classification": issue.classification,
                        "pr_number": issue.pr_number,
                        "branch": issue.branch,
                    },
                    "latest_run": console.summary(latest[run_id], now)
                    if run_id is not None and run_id in latest
                    else None,
                }
            )
        next_cursor = _encode_position(positions[-1]) if len(positions) == limit else None
        return {"items": out, "next_cursor": next_cursor}

    return await asyncio.to_thread(collect)


@router.get("/repos/{owner}/{name}/releases")
async def api_repo_releases(request: Request, owner: str, name: str) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    repo = _repo_or_404(_bag(request)["console"], owner, name)
    rows = await asyncio.to_thread(db.list_releases, 100, repo=repo)
    return {
        "releases": [
            {
                "key": row.key,
                "tag": row.tag,
                "version": row.version,
                "state": row.state,
                "current_sha": row.current_sha,
                "rounds": row.rounds,
                "last_error": row.last_error,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
            for row in rows
        ]
    }


class DryRunBody(BaseModel):
    dry_run: bool


@router.post("/repos/{owner}/{name}/backlog")
async def api_repo_backlog(request: Request, owner: str, name: str, body: DryRunBody) -> dict[str, Any]:
    """Queue (or, `dry_run`, preview) the repo's open items that predate its webhook."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    repo = _repo_or_404(bag["console"], owner, name)
    try:
        items = await sweep_backlog(settings=cfg, db=bag["db"], github=bag["github"], repo=repo, dry_run=body.dry_run)
    except _FORGE_ERRORS as exc:
        raise HTTPException(502, f"forge error: {_describe(exc)}") from exc
    queued = sum(item.queued for item in items)
    if queued and not body.dry_run:
        bag["pool"].wake()
    return {
        "items": [
            {"number": i.number, "kind": i.kind, "title": i.title, "queued": i.queued, "reason": i.reason}
            for i in items
        ],
        "queued": queued,
        "skipped": len(items) - queued,
    }


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------


def _log_filter(
    level: str | None, logger: str | None, repo: str | None, delivery: str | None, q: str | None
) -> LogFilter:
    try:
        min_level = parse_level(level) if level else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return LogFilter(
        min_level=min_level,
        logger=logger or None,
        repo=repo or None,
        delivery=delivery or None,
        q=q or None,
    )


@router.get("/logs")
async def api_logs(
    request: Request,
    level: str | None = None,
    logger: str | None = None,
    repo: str | None = None,
    delivery: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Matching log entries before `cursor` (default: the newest), newest last; `next_cursor` pages older."""
    cfg: Settings = _bag(request)["settings"]
    filt = _log_filter(level, logger, repo, delivery, q)
    if cursor is not None:
        try:
            parse_cursor(cursor)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    console: Console = _bag(request)["console"]
    entries, next_cursor = await asyncio.to_thread(
        read_page, cfg.log_dir, filt, console.redactor, cursor=cursor, limit=_clamp(limit, 1, 1000)
    )
    return {"entries": entries, "next_cursor": next_cursor}


@router.get("/logs/stream")
async def api_logs_stream(
    request: Request,
    level: str | None = None,
    logger: str | None = None,
    repo: str | None = None,
    delivery: str | None = None,
    q: str | None = None,
    cursor: str | None = None,
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """SSE `log` events for lines appended after `cursor` (default: now); follows rotation and truncation."""
    cfg: Settings = _bag(request)["settings"]
    filt = _log_filter(level, logger, repo, delivery, q)
    resume = last_event_id or cursor
    if resume is not None:
        try:
            parse_cursor(resume)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    console: Console = _bag(request)["console"]
    tail = await asyncio.to_thread(LogTail, cfg.log_dir, filt, console.redactor, cursor=resume)

    def poll_sync() -> _Poll:
        entries, more = tail.poll(LOG_STREAM_BATCH_BYTES)
        return _Poll(b"".join(_sse("log", entry, event_id=entry["id"]) for entry in entries), more=more)

    async def poll() -> _Poll:
        return await asyncio.to_thread(poll_sync)

    return _stream_response(_stream(request, poll))


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

_REPO_CHECK_PREFIXES = ("repo", "toolchains", "forge", "build")


def _check_title(check_id: str) -> str:
    prefix, _, rest = check_id.partition(":")
    titles = {
        "repos": "Repositories configured",
        "repo": "Profile and prompts",
        "toolchains": "Gate, bootstrap and cache commands",
        "build": "Repository build recipes",
        "omp": "omp CLI",
    }
    if prefix == "lane":
        return f"Lane {rest}"
    if prefix == "gateway":
        return {"": "Model gateway", "token": "Gateway token", "models_file": "Gateway models file"}.get(
            rest, f"Gateway {rest}"
        )
    if prefix == "forge":
        return "Forge authentication" if rest == "auth" else "Repository on the forge"
    return titles.get(prefix, check_id)


def _check_fix(check_id: str, status: str) -> str | None:
    if status == "ok":
        return None
    prefix, _, rest = check_id.partition(":")
    fixes = {
        "repos": 'Add a [repos."owner/name"] table to robomp.toml (or set ROBOMP_REPO_ALLOWLIST).',
        "repo": "Fix the repo's prompts_dirs / prompt fragments in robomp.toml, then run `robomp config check`.",
        "toolchains": "Declare the missing tools under [toolchains] in robomp.toml and run `robomp provision`.",
        "build": "Fix .omp/robo/build.toml on the repo's default branch (see `robomp doctor --online`).",
        "omp": "Install omp on PATH or set ROBOMP_OMP_COMMAND to its location.",
        "lane": "Give the manifest at least one enabled [repos.*] table.",
        "gateway": "Fix [gateway] in robomp.toml (token_env must be exported; models_file must exist).",
    }
    if prefix == "forge":
        if rest == "auth":
            return "Check GITHUB_TOKEN (on gh-proxy in proxy mode) and that ROBOMP_BOT_LOGIN names its account."
        return "Invite the bot account to the repository (Write access) and accept the invitation."
    return fixes.get(prefix)


def _describe(exc: Exception) -> str:
    if isinstance(exc, GitHubError):
        return f"{exc.status} {exc.message}"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _check(
    check_id: str,
    title: str,
    status: str,
    detail: str,
    *,
    fix: str | None = None,
    action: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": check_id, "title": title, "status": status, "detail": detail}
    if fix is not None:
        out["fix"] = fix
    if action is not None:
        out["action"] = action
    return out


def _from_doctor(result: CheckResult) -> dict[str, Any]:
    status = {"ok": "ok", "warn": "warn", "error": "fail"}[result.status]
    action = "run_online_checks" if result.name == "forge" and status != "ok" else None
    return _check(
        result.name,
        _check_title(result.name),
        status,
        result.detail,
        fix=_check_fix(result.name, status),
        action=action,
    )


def _repo_of_check(check_id: str, repos: frozenset[str]) -> str | None:
    prefix, _, rest = check_id.partition(":")
    return rest if prefix in _REPO_CHECK_PREFIXES and rest.lower() in repos else None


async def _online_repo_checks(
    *,
    cfg: Settings,
    db: Database,
    github: GitHubBackend,
    console: Console,
    repo: str,
    invitations: list[RepoInvitation] | Exception,
    hook_url: str | None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    pending = not isinstance(invitations, Exception) and any(
        inv.repo.casefold() == repo.casefold() for inv in invitations
    )

    # access
    can_admin = False
    try:
        access = await github.get_repo_access(repo)
    except Exception as exc:  # forge errors and transport failures (proxy or forge unreachable)
        checks.append(
            _check(
                "access",
                "Bot access",
                "fail",
                f"repository lookup failed: {_describe(exc)}",
                fix="Invite the bot account as a collaborator with Write access, then accept the invitation.",
                action="accept_invitation" if pending else None,
            )
        )
    else:
        can_admin = access.can_admin
        if not access.can_push:
            checks.append(
                _check(
                    "access",
                    "Bot access",
                    "fail",
                    "the bot cannot push to this repository",
                    fix="Give the bot account Write access (Settings → Collaborators).",
                    action="accept_invitation" if pending else None,
                )
            )
        elif not access.can_admin:
            checks.append(
                _check(
                    "access",
                    "Bot access",
                    "warn",
                    "push ok; no admin, so roboomp cannot inspect or repair the webhook",
                    fix="Grant the bot Admin on the repository, or manage the webhook by hand.",
                )
            )
        else:
            checks.append(_check("access", "Bot access", "ok", "push and admin"))

    # webhook
    checks.append(await _webhook_check(github, repo, hook_url, can_admin=can_admin))

    # labels
    try:
        rows = await sync_repo_labels(github, repo, console.profile(repo), dry_run=True)
    except Exception as exc:
        checks.append(_check("labels", "Labels", "fail", f"could not read labels: {exc}"))
    else:
        missing = sum(row["action"] == "would_create" for row in rows)
        recolor = sum(row["action"] == "would_update" for row in rows)
        if missing or recolor:
            checks.append(
                _check(
                    "labels",
                    "Labels",
                    "warn",
                    f"{missing} missing, {recolor} to recolor (of {len(rows)})",
                    fix=f"Sync labels, or run `robomp labels sync {repo}`.",
                    action="sync_labels",
                )
            )
        else:
            checks.append(_check("labels", "Labels", "ok", f"all {len(rows)} taxonomy labels present"))

    # invitation
    if isinstance(invitations, Exception):
        checks.append(_check("invitation", "Pending invitation", "skip", f"could not list invitations: {invitations}"))
    elif pending:
        checks.append(
            _check(
                "invitation",
                "Pending invitation",
                "warn",
                "the bot has a pending collaborator invitation to this repository",
                fix="Accept the invitation.",
                action="accept_invitation",
            )
        )
    else:
        checks.append(_check("invitation", "Pending invitation", "ok", "none pending"))

    # backlog
    try:
        items = await sweep_backlog(settings=cfg, db=db, github=github, repo=repo, dry_run=True)
    except Exception as exc:
        checks.append(_check("backlog", "Backlog", "skip", f"could not list open items: {exc}"))
    else:
        untouched = sum(item.queued for item in items)
        if untouched:
            checks.append(
                _check(
                    "backlog",
                    "Backlog",
                    "warn",
                    f"{untouched} open item(s) roboomp has never handled",
                    fix=f"Sweep the backlog, or run `robomp backlog {repo}`.",
                    action="sweep_backlog",
                )
            )
        else:
            checks.append(_check("backlog", "Backlog", "ok", f"all {len(items)} open item(s) handled or skipped"))
    return checks


async def _webhook_check(github: GitHubBackend, repo: str, hook_url: str | None, *, can_admin: bool) -> dict[str, Any]:
    title = "Webhook"
    if hook_url is None:
        return _check(
            "webhook",
            title,
            "skip",
            "ROBOMP_PUBLIC_URL is not set, so roboomp does not know its webhook URL",
            fix="Set ROBOMP_PUBLIC_URL=https://<public host> on roboomp (and on gh-proxy in proxy mode).",
        )
    try:
        hooks = await github.list_hooks(repo)
    except Exception as exc:  # forge errors and transport failures
        return _check(
            "webhook",
            title,
            "warn",
            f"cannot list webhooks ({_describe(exc)})" + ("" if can_admin else "; the bot needs admin"),
            fix=f"Check the repository's webhooks by hand: one JSON hook to {hook_url}.",
        )
    hook = next((h for h in hooks if h.url == hook_url), None)
    fix = (
        f"Ensure the webhook, or create a JSON webhook to {hook_url} with secret GITHUB_WEBHOOK_SECRET "
        f"and events: {', '.join(WEBHOOK_EVENTS)}."
    )
    if hook is None:
        return _check("webhook", title, "fail", f"no webhook delivers to {hook_url}", fix=fix, action="ensure_webhook")
    missing = [] if "*" in hook.events else [event for event in WEBHOOK_EVENTS if event not in hook.events]
    if missing or not hook.active:
        problems = ([] if hook.active else ["inactive"]) + (
            [f"missing events: {', '.join(missing)}"] if missing else []
        )
        return _check("webhook", title, "fail", "; ".join(problems), fix=fix, action="ensure_webhook")
    last = hook.last_response
    if last is not None and last.code is not None and not 200 <= last.code < 300:
        return _check(
            "webhook",
            title,
            "warn",
            f"last delivery failed: {last.code} {last.message or last.status}".rstrip(),
            fix="Check that the forge can reach ROBOMP_PUBLIC_URL and the secret matches GITHUB_WEBHOOK_SECRET.",
        )
    delivered = f"; last delivery {last.code}" if last is not None and last.code is not None else ""
    return _check("webhook", title, "ok", f"active, all events{delivered}")


async def _setup_payload(bag: dict[str, Any], *, online: bool) -> dict[str, Any]:
    cfg: Settings = bag["settings"]
    console: Console = bag["console"]
    db: Database = bag["db"]
    github: GitHubBackend = bag["github"]
    report = await run_doctor(cfg, online=online, github=github)
    declared = frozenset(console.repos)
    if cfg.manifests is not None:
        declared |= cfg.manifests.all_declared_repos()
    checks: list[dict[str, Any]] = []
    per_repo: dict[str, list[dict[str, Any]]] = {repo: [] for repo in sorted(declared)}
    problems: list[dict[str, Any]] = []
    for result in report.checks:
        repo = _repo_of_check(result.name, declared)
        check = _from_doctor(result)
        if repo is not None:
            per_repo.setdefault(repo.lower(), []).append(check)
        else:
            checks.append(check)
        if result.status != "ok" and result.name.partition(":")[0] in ("repos", "repo", "lane", "gateway"):
            problems.append(
                {
                    "severity": "error" if result.status == "error" else "warning",
                    "message": f"{result.name}: {result.detail}",
                    "repo": repo,
                }
            )
    hook_url: str | None = None
    if cfg.public_url is None:
        problems.append(
            {"severity": "warning", "message": "ROBOMP_PUBLIC_URL is not set: webhook checks are skipped", "repo": None}
        )
    else:
        try:
            hook_url = webhook_url(cfg.public_url)
        except ValueError as exc:
            problems.append({"severity": "error", "message": f"ROBOMP_PUBLIC_URL: {exc}", "repo": None})
    if online:
        invitations: list[RepoInvitation] | Exception
        try:
            invitations = await github.list_repo_invitations()
        except Exception as exc:
            invitations = exc
        results = await asyncio.gather(
            *(
                _online_repo_checks(
                    cfg=cfg,
                    db=db,
                    github=github,
                    console=console,
                    repo=repo,
                    invitations=invitations,
                    hook_url=hook_url,
                )
                for repo in console.repos
            )
        )
        for repo, repo_checks in zip(console.repos, results, strict=True):
            per_repo.setdefault(repo, []).extend(repo_checks)
    active = await asyncio.to_thread(db.lane_counts_by_repo)
    return {
        "config": {
            "files": [str(path) for path in cfg.config_files],
            "github_mode": "proxy" if cfg.resolved_github_mode == "proxy" else "pat",
            "forge_web_url": cfg.forge_web_url.rstrip("/"),
            "lanes": console.lane_infos(active),
            "problems": problems,
        },
        "checks": checks,
        "repos": [{"repo": repo, "checks": repo_checks} for repo, repo_checks in per_repo.items()],
    }


@router.get("/setup")
async def api_setup(request: Request) -> dict[str, Any]:
    """Offline checklist: config problems, doctor checks, per-repo profile checks."""
    return await _setup_payload(_bag(request), online=False)


class SetupCheckBody(BaseModel):
    online: bool = True


@router.post("/setup/check")
async def api_setup_check(request: Request, body: SetupCheckBody) -> dict[str, Any]:
    """The setup checklist; `online` adds forge/gateway probes and per-repo access, webhook, labels, invitation, backlog."""
    bag = _bag(request)
    return await _setup_payload(bag, online=body.online)


_LABEL_ACTIONS = {
    "would_create": "create",
    "created": "create",
    "would_update": "recolor",
    "updated": "recolor",
    "unchanged": "ok",
}


@router.post("/setup/repos/{owner}/{name}/labels")
async def api_setup_labels(request: Request, owner: str, name: str, body: DryRunBody) -> dict[str, Any]:
    """Create / recolor the repo's taxonomy labels (`dry_run`: the diff only)."""
    bag = _bag(request)
    console: Console = bag["console"]
    repo = _repo_or_404(console, owner, name)
    try:
        rows = await sync_repo_labels(bag["github"], repo, console.profile(repo), dry_run=body.dry_run)
    except _FORGE_ERRORS as exc:
        raise HTTPException(502, f"forge error: {_describe(exc)}") from exc
    return {
        "labels": [
            {"name": row["name"], "color": row["color"], "action": _LABEL_ACTIONS[row["action"]]} for row in rows
        ]
    }


@router.post("/setup/repos/{owner}/{name}/webhook")
async def api_setup_webhook(request: Request, owner: str, name: str) -> JSONResponse:
    """Create / repair robomp's webhook, pointed at `<ROBOMP_PUBLIC_URL>/webhook/github` only."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    repo = _repo_or_404(bag["console"], owner, name)
    if cfg.public_url is None:
        raise HTTPException(501, "ROBOMP_PUBLIC_URL is not set; roboomp does not know its webhook URL")
    try:
        url = webhook_url(cfg.public_url)
    except ValueError as exc:
        raise HTTPException(501, f"ROBOMP_PUBLIC_URL: {exc}") from exc
    github: GitHubBackend = bag["github"]
    try:
        hook = await github.ensure_webhook(repo, url=url)
    except _FORGE_ERRORS as exc:
        if isinstance(exc, GitHubError) and exc.status == 501:
            raise HTTPException(501, exc.message) from exc
        raise HTTPException(502, f"forge error: {_describe(exc)}") from exc
    log.info("console ensured webhook", extra={"repo": repo, "hook_id": hook.id})
    return JSONResponse({"hook": {"id": hook.id, "url": hook.url, "events": list(hook.events), "active": hook.active}})


class InvitationBody(BaseModel):
    repo: str


@router.post("/setup/invitations/accept")
async def api_setup_accept_invitation(request: Request, body: InvitationBody) -> dict[str, Any]:
    bag = _bag(request)
    repo = bag["console"].served(body.repo)
    if repo is None:
        raise HTTPException(403, f"{body.repo} is not served by this instance")
    github: GitHubBackend = bag["github"]
    try:
        accepted = await github.accept_invitation_for_repo(repo)
    except _FORGE_ERRORS as exc:
        raise HTTPException(502, f"forge error: {_describe(exc)}") from exc
    log.info("console invitation", extra={"repo": repo, "accepted": accepted})
    return {"accepted": accepted}


_VALID_NOTE_KINDS = frozenset({"invariant", "sibling_checklist", "pitfall", "review_lesson"})
_VALID_NOTE_STATUSES = frozenset({"active", "superseded", "stale", "graduated"})


def _serialize_note(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "repo": row.repo,
        "kind": row.kind,
        "status": row.status,
        "title": row.title,
        "body": row.body,
        "paths": list(row.paths),
        "symbols": list(row.symbols),
        "origin_kind": row.origin_kind,
        "fix_sha": row.fix_sha,
        "culprit_sha": row.culprit_sha,
        "related_prs": list(row.related_prs),
        "reinforcements": row.reinforcements,
        "hits": row.hits,
        "superseded_by": row.superseded_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _serialize_retro_run(row: Any) -> dict[str, Any]:
    return {
        "repo": row.repo,
        "fix_sha": row.fix_sha,
        "fix_subject": row.fix_subject,
        "culprit_sha": row.culprit_sha,
        "culprit_subject": row.culprit_subject,
        "culprit_author": row.culprit_author,
        "trigger_reason": row.trigger_reason,
        "origin_kind": row.origin_kind,
        "recorded_note_id": row.recorded_note_id,
        "summary": row.summary,
        "created_at": row.created_at,
    }


class CreateNoteBody(BaseModel):
    repo: str
    kind: str = "invariant"
    title: str
    body: str
    paths: list[str] = []
    symbols: list[str] = []


class UpdateNoteBody(BaseModel):
    kind: str | None = None
    status: str | None = None
    title: str | None = None
    body: str | None = None
    paths: list[str] | None = None
    symbols: list[str] | None = None


@router.get("/notes")
async def api_notes_list(
    request: Request,
    repo: str | None = Query(None),
    status: str = Query("active"),
    path: str | None = Query(None),
    q: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    """List or search institutional-memory notes."""
    db: Database = _bag(request)["db"]
    if status != "all" and status not in _VALID_NOTE_STATUSES:
        raise HTTPException(400, f"invalid status {status!r}")
    if path and repo:
        effective = "active" if status == "all" else status
        rows = await asyncio.to_thread(db.notes_for_paths, repo, [path], status=effective, limit=limit)
    elif q and repo:
        terms = [tok for tok in re.findall(r"[A-Za-z0-9_./-]{2,}", q) if tok]
        effective = "active" if status == "all" else status
        rows = await asyncio.to_thread(db.search_repo_notes, repo, keywords=terms, status=effective, limit=limit)
    else:
        rows = await asyncio.to_thread(db.list_repo_notes, repo, status=status, limit=limit)  # type: ignore[arg-type]
    return {"notes": [_serialize_note(row) for row in rows]}


@router.get("/notes/runs")
async def api_notes_runs(
    request: Request,
    repo: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    """Inspect recent post-merge regression blame retro runs (including negative verdicts)."""
    db: Database = _bag(request)["db"]
    rows = await asyncio.to_thread(db.list_retro_runs, repo, limit=limit)
    return {"runs": [_serialize_retro_run(row) for row in rows]}


@router.get("/notes/{note_id}")
async def api_notes_get(request: Request, note_id: int) -> dict[str, Any]:
    db: Database = _bag(request)["db"]
    row = await asyncio.to_thread(db.get_repo_note, note_id)
    if row is None:
        raise HTTPException(404, f"note {note_id} not found")
    return {"note": _serialize_note(row)}


@router.post("/notes", status_code=201)
async def api_notes_create(request: Request, body: CreateNoteBody) -> dict[str, Any]:
    if body.kind not in _VALID_NOTE_KINDS:
        raise HTTPException(400, f"invalid kind {body.kind!r}")
    if not body.title.strip() or not body.body.strip():
        raise HTTPException(400, "title and body must be non-empty")
    db: Database = _bag(request)["db"]
    row = await asyncio.to_thread(
        db.create_repo_note,
        repo=body.repo.strip(),
        kind=body.kind,  # type: ignore[arg-type]
        title=body.title,
        body=body.body,
        paths=body.paths,
        symbols=body.symbols,
        origin_kind="manual",
    )
    return {"note": _serialize_note(row)}


@router.patch("/notes/{note_id}")
async def api_notes_update(request: Request, note_id: int, body: UpdateNoteBody) -> dict[str, Any]:
    if body.kind is not None and body.kind not in _VALID_NOTE_KINDS:
        raise HTTPException(400, f"invalid kind {body.kind!r}")
    if body.status is not None and body.status not in _VALID_NOTE_STATUSES:
        raise HTTPException(400, f"invalid status {body.status!r}")
    db: Database = _bag(request)["db"]
    row = await asyncio.to_thread(
        db.update_repo_note,
        note_id,
        kind=body.kind,  # type: ignore[arg-type]
        status=body.status,  # type: ignore[arg-type]
        title=body.title,
        body=body.body,
        paths=body.paths,
        symbols=body.symbols,
    )
    if row is None:
        raise HTTPException(404, f"note {note_id} not found")
    return {"note": _serialize_note(row)}


@router.delete("/notes/{note_id}")
async def api_notes_archive(request: Request, note_id: int) -> dict[str, Any]:
    """Mark a note stale (soft archive; preserves audit references)."""
    db: Database = _bag(request)["db"]
    updated = await asyncio.to_thread(db.set_repo_note_status, note_id, "stale")
    if not updated:
        raise HTTPException(404, f"note {note_id} not found")
    return {"id": note_id, "status": "stale"}


# ---------------------------------------------------------------------------
# Intake configuration (Setup) + progress (Intake page)
# ---------------------------------------------------------------------------


def _serialize_intake_config(cfg: Settings, runtime: ResolvedIntakeRuntime) -> dict[str, Any]:
    """Public console shape for a repo's intake config.

    Never echoes bearer tokens, and only echoes `base_url` when it was entered in
    the console UI (env-injected URLs remain opaque to the browser).
    """
    return {
        "repo": runtime.repo,
        "enabled": runtime.enabled,
        "config_source": runtime.config_source,
        "url_source": runtime.url_source,
        "token_source": runtime.token_source,
        "url_env": runtime.url_env,
        "token_env": runtime.token_env,
        "url_configured": bool(runtime.base_url),
        "token_configured": bool(runtime.token),
        "base_url": runtime.base_url if runtime.url_source == "ui" else None,
        "kinds": list(runtime.kinds),
        "poll_interval_seconds": runtime.poll_interval_seconds,
        "heartbeat_interval_seconds": runtime.heartbeat_interval_seconds,
        "lease_seconds": runtime.lease_seconds,
        "max_inflight": runtime.max_inflight,
        "draft_pr": runtime.draft_pr,
        "updated_at": runtime.updated_at,
        "push_enabled": cfg.intake_push_token_for_repo(runtime.repo) is not None,
        "push_token_env": cfg.for_repo(runtime.repo).intake.push_token_env,
    }


def _diagnostic_display_summary(kind: str, payload: Mapping[str, Any]) -> dict[str, str | None]:
    """Extract display metadata from an intake event payload."""
    diag = payload.get("diagnostic") if isinstance(payload.get("diagnostic"), Mapping) else {}
    target = str(diag.get("target") or "").strip() or None
    version = str(diag.get("version") or "").strip() or None
    summary: str | None = None
    if kind == "crash":
        crash = diag.get("crash") if isinstance(diag.get("crash"), Mapping) else {}
        sym = crash.get("symbolication") if isinstance(crash.get("symbolication"), Mapping) else {}
        analysis = sym.get("analysis") if isinstance(sym.get("analysis"), Mapping) else {}
        culprit = analysis.get("culprit") if isinstance(analysis.get("culprit"), Mapping) else {}
        fn = str(culprit.get("function") or "").strip()
        loc = crash_location(crash)
        if loc.startswith("/"):
            loc = loc.rsplit("/", 1)[-1]
        msg = str(crash.get("message") or "").strip()
        if fn and loc:
            summary = f"{fn} ({loc})"
        elif fn:
            summary = fn
        elif loc:
            summary = loc
        elif msg:
            summary = msg.splitlines()[0]
    elif kind == "digest":
        summary = f"{str(diag.get('app') or 'app')} profile digest"
    else:
        perf = diag.get("performance") if isinstance(diag.get("performance"), Mapping) else {}
        trace_ms = int(perf.get("trace_ms") or 0)
        trace_bytes = int(perf.get("trace_bytes") or 0)
        parts: list[str] = []
        if trace_ms > 0:
            parts.append(f"{trace_ms / 1000:.1f}s trace" if trace_ms >= 1000 else f"{trace_ms}ms trace")
        if trace_bytes > 0:
            parts.append(f"{trace_bytes / 1024:.0f} KB" if trace_bytes >= 1024 else f"{trace_bytes} B")
        if parts:
            summary = " · ".join(parts)
    if summary and len(summary) > 140:
        summary = summary[:139] + "…"
    return {"target": target, "version": version, "summary": summary}


class IntakeConfigBody(BaseModel):
    enabled: bool = False
    base_url: str | None = None
    clear_url: bool = False
    token: str | None = None
    clear_token: bool = False
    kinds: list[str] = ["crash", "performance"]
    poll_interval_seconds: float = 300.0
    heartbeat_interval_seconds: float = 300.0
    lease_seconds: int = 3600
    max_inflight: int = 1
    draft_pr: bool = False


# A configured token goes only to the URL it was configured with. Otherwise anyone
# who can open the console could have it sent to a server of their own.
_TOKEN_FOR_NEW_URL = "a different base URL needs its bearer token entered again"


class IntakeProbeBody(BaseModel):
    base_url: str | None = None
    token: str | None = None


class IntakePollBody(BaseModel):
    repo: str | None = None


@router.get("/setup/intake")
async def api_setup_intake_list(request: Request) -> dict[str, Any]:
    """Resolved per-repo intake configuration for the Setup UI (secrets never returned)."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    db: Database = bag["db"]
    console: Console = bag["console"]

    def collect() -> list[dict[str, Any]]:
        return [_serialize_intake_config(cfg, resolve_intake_runtime(cfg, db, repo)) for repo in console.repos]

    return {"repos": await asyncio.to_thread(collect)}


@router.post("/setup/intake/{owner}/{name}")
async def api_setup_intake_save(
    request: Request,
    owner: str,
    name: str,
    body: IntakeConfigBody,
) -> dict[str, Any]:
    """Save a console-managed per-repo intake configuration and wake the poller immediately."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    db: Database = bag["db"]
    console: Console = bag["console"]
    repo = _repo_or_404(console, owner, name)

    kinds = tuple(dict.fromkeys(k for k in body.kinds if k in ("crash", "performance")))
    if body.enabled and not kinds:
        raise HTTPException(400, "select at least one intake kind (crash or performance) when enabled")
    if not (5.0 <= body.poll_interval_seconds <= 86400.0):
        raise HTTPException(400, "poll_interval_seconds must be between 5 and 86400")
    if not (10.0 <= body.heartbeat_interval_seconds <= 3600.0):
        raise HTTPException(400, "heartbeat_interval_seconds must be between 10 and 3600")
    if not (60 <= body.lease_seconds <= 7200):
        raise HTTPException(400, "lease_seconds must be between 60 and 7200")
    if not (1 <= body.max_inflight <= 16):
        raise HTTPException(400, "max_inflight must be between 1 and 16")

    existing = await asyncio.to_thread(db.get_intake_config, repo)
    current = await asyncio.to_thread(resolve_intake_runtime, cfg, db, repo)
    if body.clear_url:
        normalized_url: str | None = None
    elif body.base_url is not None:
        try:
            normalized_url = normalize_intake_url(body.base_url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        normalized_url = existing.base_url if existing is not None else None

    keep_existing_token = False
    token_value: str | None = None
    if body.clear_token:
        token_value = None
    elif body.token is not None and body.token.strip():
        token_value = body.token.strip()
        if len(token_value) < 16:
            raise HTTPException(400, "bearer token must be at least 16 characters")
    else:
        keep_existing_token = True
    if normalized_url not in (None, current.base_url) and token_value is None and current.token:
        raise HTTPException(400, _TOKEN_FOR_NEW_URL)

    await asyncio.to_thread(
        db.upsert_intake_config,
        repo=repo,
        enabled=body.enabled,
        base_url=normalized_url,
        token=token_value,
        keep_existing_token=keep_existing_token,
        kinds=kinds or ("crash", "performance"),
        poll_interval_seconds=body.poll_interval_seconds,
        heartbeat_interval_seconds=body.heartbeat_interval_seconds,
        lease_seconds=body.lease_seconds,
        max_inflight=body.max_inflight,
        draft_pr=body.draft_pr,
    )
    poller: IntakePoller | None = bag.get("intake_poller")
    if poller is not None:
        poller.wake(repo)
    runtime = await asyncio.to_thread(resolve_intake_runtime, cfg, db, repo)
    log.info("console updated intake config", extra={"repo": repo, "enabled": runtime.enabled})
    return {"repo": _serialize_intake_config(cfg, runtime)}


@router.delete("/setup/intake/{owner}/{name}")
async def api_setup_intake_reset(request: Request, owner: str, name: str) -> dict[str, Any]:
    """Delete console override for `repo` so `robomp.toml` and env vars take precedence again."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    db: Database = bag["db"]
    console: Console = bag["console"]
    repo = _repo_or_404(console, owner, name)

    await asyncio.to_thread(db.delete_intake_config, repo)
    poller: IntakePoller | None = bag.get("intake_poller")
    if poller is not None:
        poller.wake(repo)
    runtime = await asyncio.to_thread(resolve_intake_runtime, cfg, db, repo)
    log.info("console reset intake config", extra={"repo": repo})
    return {"repo": _serialize_intake_config(cfg, runtime)}


@router.post("/setup/intake/{owner}/{name}/test")
async def api_setup_intake_test(
    request: Request,
    owner: str,
    name: str,
    body: IntakeProbeBody,
) -> dict[str, Any]:
    """Run a non-mutating reachability & bearer auth probe against the repo's intake endpoint."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    db: Database = bag["db"]
    console: Console = bag["console"]
    repo = _repo_or_404(console, owner, name)

    runtime = await asyncio.to_thread(resolve_intake_runtime, cfg, db, repo)
    if body.base_url is not None and body.base_url.strip():
        try:
            probe_url = normalize_intake_url(body.base_url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        probe_url = runtime.base_url
    probe_token = body.token.strip() if (body.token and body.token.strip()) else None

    if not probe_url:
        raise HTTPException(400, "no intake base URL configured (enter one or set the env var)")
    if probe_token is None:
        if probe_url != runtime.base_url and runtime.token:
            raise HTTPException(400, _TOKEN_FOR_NEW_URL)
        probe_token = runtime.token
    if not probe_token:
        raise HTTPException(400, "no bearer token configured (enter one or set the env var)")

    client = IntakeClient(base_url=probe_url, token=probe_token)
    result = await client.probe()
    return {"ok": result.ok, "status": result.status, "detail": result.detail}


@router.get("/intake")
async def api_intake_list(
    request: Request,
    repo: str | None = None,
    kind: str | None = None,
    state: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Observe pull-based intake progress, per-repo poller status, and outcomes."""
    bag = _bag(request)
    cfg: Settings = bag["settings"]
    db: Database = bag["db"]
    console: Console = bag["console"]
    poller: IntakePoller | None = bag.get("intake_poller")

    repo_filter = console.served(repo) if repo else None
    if repo and repo_filter is None:
        raise HTTPException(404, f"{repo} is not served by this instance")
    if kind and kind not in ("crash", "performance", "digest"):
        raise HTTPException(400, f"invalid kind {kind!r}")
    if state and state not in ("active", "queued", "running", "pending_ack", "done", "dismissed", "released"):
        raise HTTPException(400, f"invalid state {state!r}")

    def collect() -> dict[str, Any]:
        summary = db.intake_summary_counts(repo=repo_filter)
        rows = db.list_intake_items(limit=limit, repo=repo_filter, kind=kind, state=state)
        items_out: list[dict[str, Any]] = []
        for row in rows:
            event = db.get_event(row.delivery_id)
            diag_meta = (
                _diagnostic_display_summary(row.kind, event.payload)
                if event is not None
                else {"target": None, "version": None, "summary": None}
            )
            items_out.append(
                {
                    "key": row.key,
                    "repo": row.repo,
                    "kind": row.kind,
                    "delivery_id": row.delivery_id,
                    "state": row.state,
                    "lease_until": row.lease_until,
                    "pr_number": row.pr_number,
                    "pr_url": row.pr_url,
                    "ack_resolution": row.ack_resolution,
                    "ack_note": row.ack_note,
                    "target": diag_meta["target"],
                    "version": diag_meta["version"],
                    "summary": diag_meta["summary"],
                    "event_state": event.state if event is not None else None,
                    "last_error": error_summary(event.last_error) if event is not None else None,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
            )
        repos_out: list[dict[str, Any]] = []
        for served_repo in console.repos:
            rt = resolve_intake_runtime(cfg, db, served_repo)
            status = poller.repo_status(served_repo) if poller is not None else None
            repos_out.append(
                {
                    "repo": served_repo,
                    "enabled": rt.enabled,
                    "config_source": rt.config_source,
                    "url_configured": bool(rt.base_url),
                    "token_configured": bool(rt.token),
                    "kinds": list(rt.kinds),
                    "max_inflight": rt.max_inflight,
                    "active": db.count_active_intake_items(served_repo),
                    "poll_interval_seconds": rt.poll_interval_seconds,
                    "last_poll_at": status.last_poll_at if status is not None else None,
                    "last_error": status.last_error if status is not None else None,
                    "last_claimed": status.last_claimed if status is not None else 0,
                }
            )
        return {"summary": summary, "repos": repos_out, "items": items_out}

    return await asyncio.to_thread(collect)


@router.post("/intake/poll")
async def api_intake_poll(request: Request, body: IntakePollBody) -> dict[str, Any]:
    """Trigger an immediate pull pass across all enabled repos or one specified repo."""
    bag = _bag(request)
    console: Console = bag["console"]
    poller: IntakePoller | None = bag.get("intake_poller")
    if poller is None:
        raise HTTPException(503, "intake poller is not initialized")
    target: str | None = None
    if body.repo:
        target = console.served(body.repo)
        if target is None:
            raise HTTPException(404, f"{body.repo} is not served by this instance")
    queued = await poller.poll_now(repo=target)
    return {"queued": queued}


__all__ = ["Console", "error_summary", "require_console", "router", "run_kind", "session_router"]
