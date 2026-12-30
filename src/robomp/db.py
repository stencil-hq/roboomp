"""SQLite-backed durable event queue + bot state."""

from __future__ import annotations

import heapq
import itertools
import json
import os
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from robomp.github_client import IssueIndexEntry
from robomp.redaction import Redactor

EventState = Literal["queued", "running", "done", "failed", "skipped"]
INACTIVE_EVENT_STATES: tuple[EventState, ...] = ("done", "failed", "skipped")

IssueState = Literal[
    "new",
    "reproducing",
    "fixing",
    "reviewing",
    "opened",
    "merged",
    "closed",
    "needs_info",
    "abandoned",
]

ReleaseState = Literal["awaiting_ci", "fixing", "green", "failed", "superseded"]

IntakeState = Literal["queued", "running", "pending_ack", "done", "dismissed", "released"]

EventPool = Literal["housekeeping", "light", "work"]

NoteKind = Literal["invariant", "sibling_checklist", "pitfall", "review_lesson"]
NoteStatus = Literal["active", "superseded", "stale", "graduated"]
RetroOriginKind = Literal[
    "true_regression",
    "incomplete_prior_fix",
    "roboomp_followup",
    "cross_layer_invariant",
    "mechanism_extension",
    "never_implemented",
    "inconclusive",
    "skipped_low_signal",
    "failed",
    "manual",
]


def event_pool(event_type: str, payload: Mapping[str, Any]) -> EventPool:
    """Pool a new event runs in.

    `housekeeping` never starts an agent, so it needs no slot: workspace cleanup
    on close and the protected-config check on a PR push. `light` is triage of
    an issue and review of a PR; it ends there or, when it needs a native build,
    moves to `work` (see `Database.move_to_work_pool`). `work` is everything else.
    """
    action = payload.get("action")
    if event_type == "issues" and action == "closed":
        return "housekeeping"
    if event_type == "issues" and action in ("opened", "reopened"):
        return "light"
    if event_type == "pull_request" and action in ("closed", "synchronize"):
        return "housekeeping"
    if event_type == "pull_request" and action in ("opened", "reopened", "ready_for_review", "labeled"):
        return "light"
    return "work"


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS events (
  delivery_id   TEXT PRIMARY KEY,
  event_type    TEXT NOT NULL,
  repo          TEXT,
  issue_key     TEXT,
  payload_json  TEXT NOT NULL,
  received_at   TEXT NOT NULL,
  state         TEXT NOT NULL
    CHECK (state IN ('queued','running','done','failed','skipped')),
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  started_at    TEXT,
  finished_at   TEXT,
  model         TEXT,
  crash_count   INTEGER NOT NULL DEFAULT 0,
  resume_on_start INTEGER NOT NULL DEFAULT 0,
  -- Skipped by an operator while queued, unlike events routing never queued.
  cancelled     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS events_state_received
  ON events(state, received_at);

-- Newest-first event listings (dashboard `recent_events`): without it SQLite
-- scans and sorts every row, payloads included.
CREATE INDEX IF NOT EXISTS events_received
  ON events(received_at);

CREATE TABLE IF NOT EXISTS issues (
  key            TEXT PRIMARY KEY,
  repo           TEXT NOT NULL,
  number         INTEGER NOT NULL,
  branch         TEXT,
  session_dir    TEXT,
  pr_number      INTEGER,
  state          TEXT NOT NULL,
  classification TEXT,         -- bug|enhancement|question|proposal|documentation|wontfix|invalid|duplicate
  updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS releases (
  key             TEXT PRIMARY KEY,
  repo            TEXT NOT NULL,
  tag             TEXT NOT NULL,
  version         TEXT NOT NULL,
  state           TEXT NOT NULL
    CHECK (state IN ('awaiting_ci','fixing','green','failed','superseded')),
  current_sha     TEXT NOT NULL,
  last_failed_sha TEXT,
  rounds          INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT,
  session_dir     TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS releases_repo ON releases(repo, updated_at);

CREATE TABLE IF NOT EXISTS tool_calls (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key     TEXT NOT NULL,
  tool          TEXT NOT NULL,
  args_json     TEXT NOT NULL,
  result_json   TEXT,
  error         TEXT,
  ts            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_issue ON tool_calls(issue_key, ts);

CREATE TABLE IF NOT EXISTS pr_review_comments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key   TEXT NOT NULL,
  path        TEXT NOT NULL,
  line        INTEGER NOT NULL,
  side        TEXT NOT NULL DEFAULT 'RIGHT',
  start_line  INTEGER,
  start_side  TEXT,
  body        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pr_review_comments_key
  ON pr_review_comments(issue_key);

CREATE TABLE IF NOT EXISTS submissions (
  delivery_id   TEXT PRIMARY KEY,
  login         TEXT NOT NULL,
  repo          TEXT,
  ts            TEXT NOT NULL,
  pull_request  TEXT           -- `<repo>#<n>` when the issue's author steered the bot's open PR
);
CREATE INDEX IF NOT EXISTS submissions_login_ts ON submissions(login, ts);

CREATE TABLE IF NOT EXISTS pending_closures (
  issue_key     TEXT PRIMARY KEY,
  repo          TEXT NOT NULL,
  number        INTEGER NOT NULL,
  comment_id    INTEGER NOT NULL,
  issue_author  TEXT NOT NULL,
  close_at      TEXT NOT NULL,
  state         TEXT NOT NULL CHECK (state IN ('pending','claimed','closed','cancelled')),
  cancel_reason TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_closures_state_close_at
  ON pending_closures(state, close_at);

-- Local mirror of every issue/PR in allowlisted repos, kept fresh by webhook
-- upserts plus the periodic `IssueIndexSync` reconciler. `gh_search_issues`
-- serves from here so triage lookups cost no GitHub API calls.
CREATE TABLE IF NOT EXISTS issue_index (
  repo         TEXT NOT NULL,
  number       INTEGER NOT NULL,
  is_pr        INTEGER NOT NULL DEFAULT 0,
  title        TEXT NOT NULL DEFAULT '',
  body         TEXT NOT NULL DEFAULT '',
  state        TEXT NOT NULL DEFAULT 'open',
  state_reason TEXT NOT NULL DEFAULT '',
  merged_at    TEXT NOT NULL DEFAULT '',
  author       TEXT NOT NULL DEFAULT '',
  labels_json  TEXT NOT NULL DEFAULT '[]',
  comments     INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL DEFAULT '',
  html_url     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (repo, number)
);
CREATE INDEX IF NOT EXISTS issue_index_repo_updated
  ON issue_index(repo, updated_at);

CREATE VIRTUAL TABLE IF NOT EXISTS issue_index_fts USING fts5(
  title, body, content='issue_index', content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS issue_index_ai AFTER INSERT ON issue_index BEGIN
  INSERT INTO issue_index_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS issue_index_ad AFTER DELETE ON issue_index BEGIN
  INSERT INTO issue_index_fts(issue_index_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS issue_index_au AFTER UPDATE ON issue_index BEGIN
  INSERT INTO issue_index_fts(issue_index_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
  INSERT INTO issue_index_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;

-- Per-repo reconcile watermark: the max `updated_at` the sync has fully
-- ingested. Absent row = repo never backfilled.
CREATE TABLE IF NOT EXISTS issue_index_sync (
  repo        TEXT PRIMARY KEY,
  last_synced TEXT NOT NULL,
  scanned_to  INTEGER,
  resent_to   TEXT
);

-- Durable per-repo institutional memory extracted from post-merge regression
-- blame analysis (and operator curation). Indexed by path and FTS5 so future
-- triage, PR reviews, and pre-push advisories recall only relevant notes.
CREATE TABLE IF NOT EXISTS repo_notes (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  repo             TEXT NOT NULL,
  kind             TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'active',
  title            TEXT NOT NULL,
  body             TEXT NOT NULL,
  paths_json       TEXT NOT NULL DEFAULT '[]',
  symbols_json     TEXT NOT NULL DEFAULT '[]',
  origin_kind      TEXT NOT NULL DEFAULT 'manual',
  fix_sha          TEXT,
  culprit_sha      TEXT,
  related_prs_json TEXT NOT NULL DEFAULT '[]',
  reinforcements   INTEGER NOT NULL DEFAULT 1,
  hits             INTEGER NOT NULL DEFAULT 0,
  superseded_by    INTEGER,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS repo_notes_repo_status
  ON repo_notes(repo COLLATE NOCASE, status, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS repo_notes_fts USING fts5(
  title, body, paths_json, symbols_json, content='repo_notes', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS repo_notes_ai AFTER INSERT ON repo_notes BEGIN
  INSERT INTO repo_notes_fts(rowid, title, body, paths_json, symbols_json)
    VALUES (new.id, new.title, new.body, new.paths_json, new.symbols_json);
END;
CREATE TRIGGER IF NOT EXISTS repo_notes_ad AFTER DELETE ON repo_notes BEGIN
  INSERT INTO repo_notes_fts(repo_notes_fts, rowid, title, body, paths_json, symbols_json)
    VALUES ('delete', old.id, old.title, old.body, old.paths_json, old.symbols_json);
END;
CREATE TRIGGER IF NOT EXISTS repo_notes_au AFTER UPDATE ON repo_notes BEGIN
  INSERT INTO repo_notes_fts(repo_notes_fts, rowid, title, body, paths_json, symbols_json)
    VALUES ('delete', old.id, old.title, old.body, old.paths_json, old.symbols_json);
  INSERT INTO repo_notes_fts(rowid, title, body, paths_json, symbols_json)
    VALUES (new.id, new.title, new.body, new.paths_json, new.symbols_json);
END;

-- Audit trail & deduplication of analyzed fix commits (including negative
-- verdicts so the scanner never re-analyzes the same commit twice).
CREATE TABLE IF NOT EXISTS retro_runs (
  repo             TEXT NOT NULL,
  fix_sha          TEXT NOT NULL,
  fix_subject      TEXT NOT NULL,
  culprit_sha      TEXT,
  culprit_subject  TEXT,
  culprit_author   TEXT,
  trigger_reason   TEXT NOT NULL,
  origin_kind      TEXT NOT NULL,
  recorded_note_id INTEGER,
  summary          TEXT,
  created_at       TEXT NOT NULL,
  PRIMARY KEY (repo, fix_sha)
);
CREATE INDEX IF NOT EXISTS retro_runs_repo_created
  ON retro_runs(repo COLLATE NOCASE, created_at DESC);

-- Per-repo default-branch tip watermark for the periodic retro scanner.
CREATE TABLE IF NOT EXISTS retro_sync (
  repo         TEXT PRIMARY KEY,
  last_sha     TEXT NOT NULL,
  last_scanned TEXT NOT NULL
);

-- Durable local lease + acknowledgement ledger for pull-based intake items.
CREATE TABLE IF NOT EXISTS intake_items (
  key             TEXT PRIMARY KEY,
  repo            TEXT NOT NULL,
  kind            TEXT NOT NULL,
  item_key        TEXT NOT NULL,
  claim_id        TEXT NOT NULL,
  lease_until     INTEGER NOT NULL,
  delivery_id     TEXT NOT NULL UNIQUE,
  workspace_id    TEXT NOT NULL,
  state           TEXT NOT NULL
    CHECK (state IN ('queued','running','pending_ack','done','dismissed','released')),
  ack_status      TEXT,
  ack_resolution  TEXT,
  pr_number       INTEGER,
  pr_url          TEXT,
  ack_note        TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE(repo, kind, item_key)
);
CREATE INDEX IF NOT EXISTS intake_items_state
  ON intake_items(state, updated_at);
CREATE INDEX IF NOT EXISTS intake_items_repo_state
  ON intake_items(repo COLLATE NOCASE, state);

-- Console-managed per-repo intake overrides (precedence over robomp.toml / env).
-- Stored in chmod-0600 sqlite readable only by the orchestrator; never exposed to agent slots.
CREATE TABLE IF NOT EXISTS intake_configs (
  repo                       TEXT PRIMARY KEY,
  enabled                    INTEGER NOT NULL DEFAULT 0,
  base_url                   TEXT,
  token                      TEXT,
  kinds_json                 TEXT NOT NULL DEFAULT '["crash","performance"]',
  poll_interval_seconds      REAL NOT NULL DEFAULT 300.0,
  heartbeat_interval_seconds REAL NOT NULL DEFAULT 300.0,
  lease_seconds              INTEGER NOT NULL DEFAULT 3600,
  max_inflight               INTEGER NOT NULL DEFAULT 1,
  draft_pr                   INTEGER NOT NULL DEFAULT 0,
  updated_at                 TEXT NOT NULL
);
"""


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_after(seconds: float) -> str:
    """UTC timestamp `seconds` in the future, same sortable format as `_utcnow`."""
    return (datetime.now(UTC) + timedelta(seconds=max(seconds, 0.0))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso_seconds_ago(seconds: float) -> str:
    """ISO-UTC timestamp for `seconds` ago, matching the format `_utcnow` writes."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(slots=True, frozen=True)
class EventRow:
    delivery_id: str
    event_type: str
    repo: str | None
    issue_key: str | None
    payload: dict[str, Any]
    received_at: str
    state: EventState
    attempts: int
    last_error: str | None
    cancelled: bool = False
    """An operator dropped it from the queue; other `skipped` events never got into it."""


@dataclass(slots=True, frozen=True)
class RunRecord:
    """One event as the console lists it: the row's own columns, a few payload
    fields SQLite extracted, and the state of the issue it belongs to."""

    rowid: int
    delivery_id: str
    event_type: str
    repo: str | None
    issue_key: str | None
    received_at: str
    state: EventState
    attempts: int
    started_at: str | None
    finished_at: str | None
    model: str | None
    cancelled: bool
    priority: int
    pool: EventPool
    error_head: str | None
    """The first `_ERROR_HEAD_CHARS` characters of `last_error`."""
    action: str | None
    title: str | None
    html_url: str | None
    author: str | None
    on_pull_request: bool
    """An `issue_comment` posted on a pull request (`issue.pull_request` present, as dispatch decides)."""
    release_message: str | None
    """`workflow_run.head_commit.message`: names the release tag of a release-CI run."""
    issue_state: str | None
    classification: str | None
    pr_number: int | None


@dataclass(slots=True, frozen=True)
class IndexItemRow:
    """One `issue_index` row as the console's repo item list shows it (no body)."""

    number: int
    is_pr: bool
    title: str
    author: str
    labels: tuple[str, ...]
    state: str
    state_reason: str
    html_url: str
    updated_at: str


@dataclass(slots=True, frozen=True)
class RepoStats:
    """Per-repo console figures from the local issue index and the event log."""

    open_issues: int
    open_prs: int
    handled: int
    """Open items robomp has an issue row or a non-skipped run for."""
    last_activity_at: str | None
    index_synced_at: str | None


@dataclass(slots=True, frozen=True)
class ToolCallRow:
    id: int
    tool: str
    args: Any
    result: Any
    error: str | None
    ts: str


_ERROR_HEAD_CHARS = 2000

# Payload fields the console shows, pulled in ONE `json_extract` call (one JSON
# parse) per output row. Order matters: `_run_record` unpacks by position.
_RUN_META_PATHS = (
    "$.action",
    "$.issue.title",
    "$.pull_request.title",
    "$.workflow_run.display_title",
    "$.issue.html_url",
    "$.pull_request.html_url",
    "$.workflow_run.html_url",
    "$.comment.user.login",
    "$.review.user.login",
    "$.sender.login",
    "$.issue.user.login",
    "$.pull_request.user.login",
    "$.workflow_run.head_commit.message",
)
_RUN_SELECT = f"""
    SELECT e.rowid AS rid, e.delivery_id, e.event_type, e.repo, e.issue_key, e.received_at, e.state,
           e.attempts, e.started_at, e.finished_at, e.model, e.cancelled, e.priority, e.pool,
           substr(e.last_error, 1, {_ERROR_HEAD_CHARS}) AS error_head,
           json_extract(e.payload_json, {", ".join(f"'{path}'" for path in _RUN_META_PATHS)}) AS meta,
           json_type(e.payload_json, '$.issue.pull_request') IS NOT NULL AS on_pr,
           i.state AS issue_state, i.classification, i.pr_number
    FROM events AS e LEFT JOIN issues AS i ON i.key = e.issue_key COLLATE NOCASE
"""


def _first_str(*values: Any) -> str | None:
    return next((value for value in values if isinstance(value, str) and value), None)


def _run_record(row: sqlite3.Row) -> RunRecord:
    meta = json.loads(row["meta"]) if row["meta"] else [None] * len(_RUN_META_PATHS)
    (
        action,
        issue_title,
        pr_title,
        run_title,
        issue_url,
        pr_url,
        run_url,
        comment_login,
        review_login,
        sender_login,
        issue_login,
        pr_login,
        release_message,
    ) = meta
    return RunRecord(
        rowid=int(row["rid"]),
        delivery_id=row["delivery_id"],
        event_type=row["event_type"],
        repo=row["repo"],
        issue_key=row["issue_key"],
        received_at=row["received_at"],
        state=row["state"],
        attempts=int(row["attempts"]),
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        model=row["model"],
        cancelled=bool(row["cancelled"]),
        priority=int(row["priority"]),
        pool=row["pool"],
        error_head=row["error_head"],
        action=_first_str(action),
        title=_first_str(issue_title, pr_title, run_title),
        html_url=_first_str(issue_url, pr_url, run_url),
        author=_first_str(comment_login, review_login, sender_login, issue_login, pr_login),
        on_pull_request=bool(row["on_pr"]),
        release_message=_first_str(release_message),
        issue_state=row["issue_state"],
        classification=row["classification"],
        pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
    )


@dataclass(slots=True, frozen=True)
class IssueRow:
    key: str
    repo: str
    number: int
    branch: str | None
    session_dir: str | None
    pr_number: int | None
    state: IssueState
    updated_at: str
    classification: str | None = None


@dataclass(slots=True, frozen=True)
class ReleaseRow:
    """Durable state for one release tag's CI repair loop."""

    key: str
    repo: str
    tag: str
    version: str
    state: ReleaseState
    current_sha: str
    last_failed_sha: str | None
    rounds: int
    last_error: str | None
    session_dir: str | None
    created_at: str
    updated_at: str


@dataclass(slots=True, frozen=True)
class RepoNoteRow:
    """One durable institutional-memory note scoped to a repository."""

    id: int
    repo: str
    kind: NoteKind
    status: NoteStatus
    title: str
    body: str
    paths: tuple[str, ...]
    symbols: tuple[str, ...]
    origin_kind: str
    fix_sha: str | None
    culprit_sha: str | None
    related_prs: tuple[int, ...]
    reinforcements: int
    hits: int
    superseded_by: int | None
    created_at: str
    updated_at: str


@dataclass(slots=True, frozen=True)
class RetroRunRow:
    """Audit row for one fix commit analyzed by the post-merge retro pipeline."""

    repo: str
    fix_sha: str
    fix_subject: str
    culprit_sha: str | None
    culprit_subject: str | None
    culprit_author: str | None
    trigger_reason: str
    origin_kind: str
    recorded_note_id: int | None
    summary: str | None
    created_at: str


@dataclass(slots=True, frozen=True)
class StagedReviewComment:
    id: int
    issue_key: str
    path: str
    line: int
    side: str
    body: str
    created_at: str
    start_line: int | None = None
    start_side: str | None = None


def _event_row_from_db_row(row: sqlite3.Row) -> EventRow:
    return EventRow(
        delivery_id=row["delivery_id"],
        event_type=row["event_type"],
        repo=row["repo"],
        issue_key=row["issue_key"],
        payload=json.loads(row["payload_json"]),
        received_at=row["received_at"],
        state=row["state"],
        attempts=int(row["attempts"]),
        last_error=row["last_error"],
    )


def _release_row_from_db_row(row: sqlite3.Row) -> ReleaseRow:
    return ReleaseRow(
        key=row["key"],
        repo=row["repo"],
        tag=row["tag"],
        version=row["version"],
        state=row["state"],
        current_sha=row["current_sha"],
        last_failed_sha=row["last_failed_sha"],
        rounds=int(row["rounds"]),
        last_error=row["last_error"],
        session_dir=row["session_dir"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


FINALIZED_STATES: frozenset[IssueState] = frozenset({"merged", "closed", "abandoned"})
"""Issue states with no live work; a follow-up needs a maintainer directive to restart."""


@dataclass(slots=True, frozen=True)
class SubmissionAdmission:
    accepted: bool
    duplicate: bool
    used: int
    pull_request_used: int = 0
    """The submitter's requests on the same pull request; at its cap when that caused the rejection."""


PendingClosureState = Literal["pending", "claimed", "closed", "cancelled"]


@dataclass(slots=True, frozen=True)
class IntakeItemRow:
    key: str
    repo: str
    kind: str
    item_key: str
    claim_id: str
    lease_until: int
    delivery_id: str
    workspace_id: str
    state: IntakeState
    ack_status: str | None
    ack_resolution: str | None
    pr_number: int | None
    pr_url: str | None
    ack_note: str | None
    created_at: str
    updated_at: str


def _intake_item_from_row(row: sqlite3.Row) -> IntakeItemRow:
    return IntakeItemRow(
        key=str(row["key"]),
        repo=str(row["repo"]),
        kind=str(row["kind"]),
        item_key=str(row["item_key"]),
        claim_id=str(row["claim_id"]),
        lease_until=int(row["lease_until"]),
        delivery_id=str(row["delivery_id"]),
        workspace_id=str(row["workspace_id"]),
        state=row["state"],
        ack_status=str(row["ack_status"]) if row["ack_status"] is not None else None,
        ack_resolution=str(row["ack_resolution"]) if row["ack_resolution"] is not None else None,
        pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
        pr_url=str(row["pr_url"]) if row["pr_url"] is not None else None,
        ack_note=str(row["ack_note"]) if row["ack_note"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


@dataclass(slots=True, frozen=True)
class IntakeConfigRow:
    """Console-saved per-repo intake configuration override."""

    repo: str
    enabled: bool
    base_url: str | None
    token: str | None
    kinds: tuple[str, ...]
    poll_interval_seconds: float
    heartbeat_interval_seconds: float
    lease_seconds: int
    max_inflight: int
    draft_pr: bool
    updated_at: str


def _intake_secrets(config: IntakeConfigRow) -> dict[str, str]:
    """The intake URL and token an operator entered in the console, named for a redaction marker."""
    secrets = {"intake URL": config.base_url, "intake token": config.token}
    return {name: value for name, value in secrets.items() if value}


def _intake_config_from_row(row: sqlite3.Row) -> IntakeConfigRow:
    try:
        parsed_kinds = json.loads(row["kinds_json"] or "[]")
    except json.JSONDecodeError:
        parsed_kinds = []
    kinds = tuple(str(k) for k in parsed_kinds if k in ("crash", "performance"))
    return IntakeConfigRow(
        repo=str(row["repo"]),
        enabled=bool(row["enabled"]),
        base_url=str(row["base_url"]) if row["base_url"] else None,
        token=str(row["token"]) if row["token"] else None,
        kinds=kinds or ("crash", "performance"),
        poll_interval_seconds=float(row["poll_interval_seconds"]),
        heartbeat_interval_seconds=float(row["heartbeat_interval_seconds"]),
        lease_seconds=int(row["lease_seconds"]),
        max_inflight=int(row["max_inflight"]),
        draft_pr=bool(row["draft_pr"]),
        updated_at=str(row["updated_at"]),
    )


@dataclass(slots=True, frozen=True)
class PendingClosureRow:
    issue_key: str
    repo: str
    number: int
    comment_id: int
    issue_author: str
    close_at: str
    state: PendingClosureState
    cancel_reason: str | None
    created_at: str
    updated_at: str


def _pending_closure_from_row(row: sqlite3.Row) -> PendingClosureRow:
    return PendingClosureRow(
        issue_key=row["issue_key"],
        repo=row["repo"],
        number=int(row["number"]),
        comment_id=int(row["comment_id"]),
        issue_author=row["issue_author"],
        close_at=row["close_at"],
        state=row["state"],
        cancel_reason=row["cancel_reason"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def issue_key(repo: str, number: int) -> str:
    return f"{repo}#{number}"


class Database:
    """Thread-safe sqlite wrapper. One connection per thread via locks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.redactor = Redactor()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
        with self._txn():
            self._migrate()
        self._restrict_file_permissions()

    def use_redactor(self, redactor: Redactor) -> None:
        """Redact stored errors and tool calls with `redactor`, and teach it the intake secrets kept here."""
        for config in self.list_intake_configs():
            redactor.add(_intake_secrets(config))
        self.redactor = redactor

    def _redacted(self, error: str | None) -> str | None:
        return None if error is None else self.redactor.text(error)

    def _restrict_file_permissions(self) -> None:
        """Keep the sqlite database private to the orchestrator UID (never readable by agent slots)."""
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.path}{suffix}")
            try:
                if target.exists():
                    os.chmod(target, 0o600)
            except OSError:
                pass

    def _migrate(self) -> None:
        # SQLite-friendly forward migrations. Each is idempotent.
        issue_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(issues)").fetchall()}
        if "classification" not in issue_cols:
            self._conn.execute("ALTER TABLE issues ADD COLUMN classification TEXT")
        sync_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(issue_index_sync)")}
        if "scanned_to" not in sync_cols:
            self._conn.execute("ALTER TABLE issue_index_sync ADD COLUMN scanned_to INTEGER")
        if "resent_to" not in sync_cols:
            self._conn.execute("ALTER TABLE issue_index_sync ADD COLUMN resent_to TEXT")
        submission_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(submissions)")}
        if "pull_request" not in submission_cols:
            self._conn.execute("ALTER TABLE submissions ADD COLUMN pull_request TEXT")
        event_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(events)").fetchall()}
        if "model" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN model TEXT")
        if "available_at" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN available_at TEXT")
        if "crash_count" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN crash_count INTEGER NOT NULL DEFAULT 0")
        if "resume_on_start" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN resume_on_start INTEGER NOT NULL DEFAULT 0")
            # Older versions could leave either kind of interruption running.
            # Give those deliveries one immediate resume to preserve upgrades.
            self._conn.execute("UPDATE events SET resume_on_start=1 WHERE state='running'")
        if "cancelled" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN cancelled INTEGER NOT NULL DEFAULT 0")
            # Until now only the reason told them apart.
            self._conn.execute(
                "UPDATE events SET cancelled=1 WHERE state='skipped' AND last_error='cancelled by operator'"
            )
        if "priority" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        if "pool" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN pool TEXT NOT NULL DEFAULT 'work'")
            pending = self._conn.execute(
                "SELECT delivery_id, event_type, payload_json FROM events WHERE state IN ('queued','running')"
            ).fetchall()
            self._conn.executemany(
                "UPDATE events SET pool=? WHERE delivery_id=?",
                [(event_pool(row[1], json.loads(row[2])), row[0]) for row in pending],
            )
        # Version 1 gave triage its own pool, version 2 made it the `light` pool
        # and added reviews. Versioned, because later starts must not send
        # events that already moved on to `work` back.
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 1:
            self._conn.execute(
                "UPDATE events SET pool='light' WHERE state IN ('queued','running') AND event_type='issues' "
                "AND json_extract(payload_json, '$.action') IN ('opened','reopened')"
            )
        if version < 2:
            self._conn.execute(
                "UPDATE events SET pool='light' WHERE state IN ('queued','running') AND (pool='triage' OR "
                "(event_type='pull_request' AND json_extract(payload_json, '$.action') "
                "IN ('opened','reopened','ready_for_review','labeled')))"
            )
            # Finished rows can be retried. Bounded by when version 1 shipped:
            # reading `pool` of every row would load every payload.
            self._conn.execute(
                "UPDATE events SET pool='light' WHERE state IN ('done','failed','skipped') "
                "AND finished_at >= '2026-12-24' AND pool='triage'"
            )
            self._conn.execute("PRAGMA user_version = 2")
        # Console indexes. Every console list/count must stay index-backed: the
        # events table holds hundreds of thousands of rows whose payloads spill
        # into overflow pages, so even reading a column stored after
        # `payload_json` for each row of a full scan costs gigabytes of I/O.
        # Issue keys and repos keep GitHub's `full_name` casing, so lookups by
        # them compare NOCASE (`events_issue_nocase` supersedes the old
        # case-sensitive (issue_key, state)).
        for statement in (
            "DROP INDEX IF EXISTS events_issue_state",
            "DROP INDEX IF EXISTS events_issue_state_received",
            "CREATE INDEX IF NOT EXISTS events_issue_nocase ON events(issue_key COLLATE NOCASE, state, received_at)",
            "CREATE INDEX IF NOT EXISTS issues_key_nocase ON issues(key COLLATE NOCASE)",
            "CREATE INDEX IF NOT EXISTS tool_calls_issue_nocase ON tool_calls(issue_key COLLATE NOCASE, tool)",
            "CREATE INDEX IF NOT EXISTS events_claim ON events(state, priority DESC, received_at)",
            "CREATE INDEX IF NOT EXISTS events_claim_pool ON events(pool, priority DESC, received_at) "
            "WHERE state = 'queued'",
            "CREATE INDEX IF NOT EXISTS events_state_finished ON events(state, finished_at)",
            "CREATE INDEX IF NOT EXISTS events_repo_state_received ON events(repo COLLATE NOCASE, state, received_at)",
            "CREATE INDEX IF NOT EXISTS issue_index_repo_state ON issue_index(repo, state, is_pr, updated_at)",
        ):
            self._conn.execute(statement)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # ---- events ----
    def record_event(
        self,
        *,
        delivery_id: str,
        event_type: str,
        repo: str | None,
        issue_key: str | None,
        payload: Mapping[str, Any],
        state: EventState = "queued",
        last_error: str | None = None,
    ) -> bool:
        """Insert a webhook event. Returns False if duplicate (by delivery id).

        `last_error` is the reason text surfaced on the dashboard for non-queued
        states (skipped, failed). Ignored when state == 'queued'.
        """
        now = _utcnow()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO events
                  (delivery_id, event_type, repo, issue_key, payload_json, received_at, state, last_error, pool)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    event_type,
                    repo,
                    issue_key,
                    json.dumps(payload, separators=(",", ":")),
                    now,
                    state,
                    self._redacted(last_error),
                    event_pool(event_type, payload),
                ),
            )
            return cur.rowcount > 0

    def claim_next_event(
        self,
        *,
        exclude_repos: Collection[str] = (),
        exclude_keys: Collection[str] = (),
        pool: EventPool | None = None,
    ) -> EventRow | None:
        """Atomically dequeue one unblocked queued event into running state.

        Events whose repo matches ``exclude_repos`` (case-insensitive) are
        skipped; events without a repo are never excluded. ``exclude_keys``
        skips events by issue key (case-insensitive), or by delivery id for
        events without one. ``pool`` restricts the claim to one pool;
        no event overtakes an older queued one of its own issue from another
        pool, so neither a close nor a comment runs before the triage it follows.
        """
        repos = sorted({r.lower() for r in exclude_repos})
        keys = sorted({k.lower() for k in exclude_keys})
        filters = ""
        if repos:
            filters += f" AND (queued.repo IS NULL OR lower(queued.repo) NOT IN ({','.join('?' * len(repos))}))"
        if keys:
            filters += (
                f" AND lower(coalesce(queued.issue_key, queued.delivery_id)) NOT IN ({','.join('?' * len(keys))})"
            )
        if pool is not None:
            filters += """
                  AND queued.pool = ?
                  AND NOT EXISTS (
                    SELECT 1
                    FROM events AS older
                    WHERE older.state = 'queued'
                      AND older.issue_key = queued.issue_key COLLATE NOCASE
                      AND older.received_at < queued.received_at
                      AND older.pool != queued.pool
                  )"""
        with self._txn() as conn:
            now = _utcnow()
            row = conn.execute(
                """
                SELECT queued.delivery_id, queued.event_type, queued.repo, queued.issue_key,
                       queued.payload_json, queued.received_at, queued.state, queued.attempts,
                       queued.last_error
                FROM events AS queued
                WHERE queued.state = 'queued'
                  AND (queued.available_at IS NULL OR queued.available_at <= ?)
                  {filters}
                  AND (
                    queued.issue_key IS NULL
                    OR NOT EXISTS (
                      SELECT 1
                      FROM events AS running
                      WHERE running.state = 'running'
                        AND running.issue_key = queued.issue_key COLLATE NOCASE
                    )
                  )
                ORDER BY queued.priority DESC, queued.received_at
                LIMIT 1
                """.replace("{filters}", filters),
                (now, *repos, *keys, *(() if pool is None else (pool,))),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE events SET state='running', attempts=attempts+1, resume_on_start=0, started_at=? "
                "WHERE delivery_id=?",
                (now, row["delivery_id"]),
            )
            return EventRow(
                delivery_id=row["delivery_id"],
                event_type=row["event_type"],
                repo=row["repo"],
                issue_key=row["issue_key"],
                payload=json.loads(row["payload_json"]),
                received_at=row["received_at"],
                state="running",
                attempts=int(row["attempts"]) + 1,
                last_error=row["last_error"],
            )

    def mark_event(self, delivery_id: str, state: EventState, *, error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE events SET state=?, last_error=?, finished_at=? WHERE delivery_id=?",
                (state, self._redacted(error), _utcnow(), delivery_id),
            )

    def set_event_model(self, delivery_id: str, model: str) -> None:
        """Persist the model the worker actually picked for this event.

        Called once per run, right after `pick_model()`, so the dashboard and
        post-mortems can attribute behavior to the exact model used.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE events SET model=? WHERE delivery_id=?",
                (model, delivery_id),
            )

    def event_model(self, delivery_id: str) -> str | None:
        """Model an earlier run of this event used, if any."""
        with self._lock:
            row = self._conn.execute("SELECT model FROM events WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return None if row is None else row["model"]

    def move_to_work_pool(self, delivery_id: str) -> None:
        """Requeue a running light event for a regular slot, with a fresh retry budget."""
        with self._lock:
            self._conn.execute(
                "UPDATE events SET state='queued', pool='work', attempts=0, available_at=NULL, last_error=NULL "
                "WHERE delivery_id=? AND state='running'",
                (delivery_id,),
            )

    def mark_event_for_resume(self, delivery_id: str) -> None:
        """Allow a deliberately interrupted running delivery to resume without backoff."""
        with self._lock:
            self._conn.execute(
                "UPDATE events SET resume_on_start=1 WHERE delivery_id=? AND state='running'",
                (delivery_id,),
            )

    def reset_stuck_running(self, *, max_retries: int, retry_delay_seconds: Callable[[int], float]) -> int:
        """Resolve running deliveries at boot, budgeting only abrupt orchestrator exits."""
        with self._txn() as conn:
            resumed = conn.execute(
                "UPDATE events SET state='queued', available_at=NULL, resume_on_start=0 "
                "WHERE state='running' AND resume_on_start=1"
            ).rowcount
            crashed = conn.execute("SELECT delivery_id, crash_count FROM events WHERE state='running'").fetchall()
            for row in crashed:
                crash_count = row["crash_count"] + 1
                error = f"Orchestrator exited while the event was running (crash {crash_count})"
                if crash_count <= max_retries:
                    state, available_at, finished_at = "queued", _utc_after(retry_delay_seconds(crash_count)), None
                    error += "; retry scheduled"
                else:
                    state, available_at, finished_at = "failed", None, _utcnow()
                    error += "; crash retry budget exhausted"
                conn.execute(
                    "UPDATE events SET state=?, crash_count=?, last_error=?, available_at=?, finished_at=? "
                    "WHERE delivery_id=?",
                    (state, crash_count, error, available_at, finished_at, row["delivery_id"]),
                )
            return resumed + len(crashed)

    def list_events(self, *, limit: int = 50) -> list[EventRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error
                FROM events
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            EventRow(
                delivery_id=row["delivery_id"],
                event_type=row["event_type"],
                repo=row["repo"],
                issue_key=row["issue_key"],
                payload=json.loads(row["payload_json"]),
                received_at=row["received_at"],
                state=row["state"],
                attempts=int(row["attempts"]),
                last_error=row["last_error"],
            )
            for row in rows
        ]

    def remove_event(self, delivery_id: str) -> None:
        """Hard-delete an event row. Used to clear stale state before a manual re-trigger."""
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE delivery_id=?", (delivery_id,))

    def replace_event_if_state_in(
        self,
        *,
        delivery_id: str,
        event_type: str,
        repo: str | None,
        issue_key: str | None,
        payload: Mapping[str, Any],
        state: EventState = "queued",
        allowed_existing_states: tuple[EventState, ...],
    ) -> bool:
        """Replace an existing event only when its current state is permitted."""
        now = _utcnow()
        with self._txn() as conn:
            row = conn.execute(
                "SELECT state FROM events WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is not None:
                if row["state"] not in allowed_existing_states:
                    return False
                conn.execute("DELETE FROM events WHERE delivery_id = ?", (delivery_id,))
            conn.execute(
                """
                INSERT INTO events
                  (delivery_id, event_type, repo, issue_key, payload_json, received_at, state, pool)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    event_type,
                    repo,
                    issue_key,
                    json.dumps(payload, separators=(",", ":")),
                    now,
                    state,
                    event_pool(event_type, payload),
                ),
            )
            return True

    def latest_event_for_issue(self, key: str, *, include_skipped: bool = False) -> EventRow | None:
        """Return the newest event for an issue.

        By default this ignores `skipped` rows. Those are usually webhook noise
        (`issues.labeled ignored`, bot/self comments) and must not hide the last
        real processing run when the dashboard retries a failed issue.
        """
        state_filter = "" if include_skipped else "AND state <> 'skipped'"
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error
                FROM events
                WHERE issue_key = ? COLLATE NOCASE
                  {state_filter}
                ORDER BY received_at DESC, rowid DESC
                LIMIT 1
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        return _event_row_from_db_row(row)

    def get_event(self, delivery_id: str) -> EventRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error, cancelled
                FROM events WHERE delivery_id = ?
                """,
                (delivery_id,),
            ).fetchone()
        if row is None:
            return None
        return EventRow(
            delivery_id=row["delivery_id"],
            event_type=row["event_type"],
            repo=row["repo"],
            issue_key=row["issue_key"],
            payload=json.loads(row["payload_json"]),
            received_at=row["received_at"],
            state=row["state"],
            attempts=int(row["attempts"]),
            last_error=row["last_error"],
            cancelled=bool(row["cancelled"]),
        )

    def has_authorized_impl_event(self, issue_key: str) -> bool:
        """Return whether a non-skipped event on this issue carried implementation authorization."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json
                FROM events
                WHERE issue_key = ? COLLATE NOCASE
                  AND state <> 'skipped'
                ORDER BY received_at DESC
                """,
                (issue_key,),
            ).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            directive = payload.get("_robomp_directive")
            if isinstance(directive, dict) and directive.get("authorizes_impl") is True:
                return True
        return False

    def requeue_event(self, delivery_id: str) -> bool:
        """Queue an event that ran, or that an operator cancelled, again; False for any other.

        Keeps `last_error`. The previous attempt's `started_at` / `finished_at`
        are cleared: a queued event has no attempt window until it is claimed
        again. Whether it may still run is `routing.retry_event`'s decision.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET state='queued', cancelled=0, available_at=NULL, started_at=NULL, finished_at=NULL "
                "WHERE delivery_id=? AND (state IN ('done','failed') OR (state='skipped' AND cancelled=1))",
                (delivery_id,),
            )
            return cur.rowcount > 0

    def schedule_retry(self, delivery_id: str, *, delay_seconds: float, error: str | None = None) -> bool:
        """Re-queue a delivery for a future retry with backoff.

        Flips state back to 'queued' but stamps `available_at` so
        `claim_next_event` skips the row until the backoff elapses. `attempts`
        is left untouched (it was already incremented at claim) so the retry
        budget keeps counting down; `last_error` retains the failure reason for
        the dashboard. Only transitions a 'running'/'failed' row; returns
        whether a row changed.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET state='queued', last_error=?, available_at=?, finished_at=NULL "
                "WHERE delivery_id=? AND state IN ('running','failed')",
                (self._redacted(error), _utc_after(delay_seconds), delivery_id),
            )
            return cur.rowcount > 0

    # ---- console ----
    # Every query below is index-backed: either an index-only walk, a
    # LIMIT-bounded walk, or a lookup by rowid. Lists run in two phases: pick
    # rowids from an index, then load (and `json_extract`) only those rows, so
    # no sorter ever drags payloads along.

    def _merged_positions(
        self, sql: str, param_sets: Iterable[tuple[Any, ...]], *, limit: int
    ) -> list[tuple[str, int]]:
        """Run `sql` (yielding `(sort_key, rowid)` newest first, `LIMIT ?` last) per param set; merge newest first.

        The lock is taken per statement, so webhook writes interleave.
        """
        streams = []
        for params in param_sets:
            with self._lock:
                rows = self._conn.execute(sql, (*params, limit)).fetchall()
            streams.append([(row[0], int(row[1])) for row in rows])
        return list(itertools.islice(heapq.merge(*streams, reverse=True), limit))

    def run_positions(
        self,
        *,
        states: Sequence[EventState],
        repo: str | None = None,
        issue_key: str | None = None,
        before: tuple[str, int] | None = None,
        limit: int,
    ) -> list[tuple[str, int]]:
        """`(received_at, rowid)` of matching events, newest first.

        One LIMIT-bounded index-only walk per state over `(state, received_at)`,
        `(repo, state, received_at)` or `(issue_key, state, received_at)`,
        merged here. `before` is an exclusive `(received_at, rowid)` bound.
        Repo and issue key compare case-insensitively.
        """
        if limit <= 0 or not states:
            return []
        clauses = ["state = ?"]
        params: list[Any] = []
        if repo is not None:
            clauses.append("repo = ? COLLATE NOCASE")
            params.append(repo)
        if issue_key is not None:
            clauses.append("issue_key = ? COLLATE NOCASE")
            params.append(issue_key)
        if before is not None:
            clauses.append("(received_at, rowid) < (?, ?)")
            params.extend(before)
        sql = (
            f"SELECT received_at, rowid FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY received_at DESC, rowid DESC LIMIT ?"
        )
        return self._merged_positions(sql, ((state, *params) for state in states), limit=limit)

    def run_heads(self, rowids: Sequence[int]) -> dict[int, tuple[str, str]]:
        """`rowid -> (delivery_id, event_type)`: columns stored before the payload, so cheap per row."""
        out: dict[int, tuple[str, str]] = {}
        for start in range(0, len(rowids), 500):
            batch = tuple(rowids[start : start + 500])
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT rowid, delivery_id, event_type FROM events WHERE rowid IN ({','.join('?' * len(batch))})",
                    batch,
                ).fetchall()
            out.update((int(row[0]), (row[1], row[2])) for row in rows)
        return out

    def delivery_prefix_rowids(self, prefix: str, *, limit: int) -> list[int]:
        """Rowids of events whose delivery id starts with `prefix` (a primary-key range walk)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT rowid FROM events WHERE delivery_id >= ? AND delivery_id < ? ORDER BY delivery_id LIMIT ?",
                (prefix, prefix + "\U0010ffff", limit),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def run_sort_keys(self, rowids: Sequence[int]) -> list[tuple[str, int, EventState, str | None]]:
        """`(received_at, rowid, state, repo)` of the given (few) events."""
        out: list[tuple[str, int, EventState, str | None]] = []
        for start in range(0, len(rowids), 500):
            batch = tuple(rowids[start : start + 500])
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT received_at, rowid, state, repo FROM events WHERE rowid IN ({','.join('?' * len(batch))})",
                    batch,
                ).fetchall()
            out.extend((row[0], int(row[1]), row[2], row[3]) for row in rows)
        return out

    def run_records(self, rowids: Sequence[int]) -> list[RunRecord]:
        """Load console rows by rowid, in the order given."""
        if not rowids:
            return []
        by_id: dict[int, RunRecord] = {}
        with self._lock:
            for start in range(0, len(rowids), 500):
                batch = rowids[start : start + 500]
                rows = self._conn.execute(
                    f"{_RUN_SELECT} WHERE e.rowid IN ({','.join('?' * len(batch))})", tuple(batch)
                ).fetchall()
                by_id.update((int(row["rid"]), _run_record(row)) for row in rows)
        return [by_id[rowid] for rowid in rowids if rowid in by_id]

    def run_record(self, delivery_id: str) -> RunRecord | None:
        with self._lock:
            row = self._conn.execute(f"{_RUN_SELECT} WHERE e.delivery_id = ?", (delivery_id,)).fetchone()
        return _run_record(row) if row is not None else None

    def run_state(self, delivery_id: str) -> tuple[EventState, str | None, str | None] | None:
        """`(state, started_at, finished_at)` of one event."""
        with self._lock:
            row = self._conn.execute(
                "SELECT state, started_at, finished_at FROM events WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
        return None if row is None else (row["state"], row["started_at"], row["finished_at"])

    def event_last_error(self, delivery_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT last_error FROM events WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return None if row is None else row["last_error"]

    def queued_claim_order(self) -> list[tuple[int, str | None]]:
        """`(rowid, repo)` of every queued event in claim order (priority, then age)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT rowid, repo FROM events WHERE state = 'queued' ORDER BY priority DESC, received_at, rowid"
            ).fetchall()
        return [(int(row[0]), row[1]) for row in rows]

    def console_counts(self, since: str) -> dict[str, int]:
        """Counts for the console's overview and sidebar.

        Queued and running events now; done / failed (by `finished_at`) and
        skipped (by `received_at`) since `since`; active repo notes.
        """
        with self._lock:
            active = dict(
                self._conn.execute(
                    "SELECT state, COUNT(*) FROM events WHERE state IN ('queued', 'running') GROUP BY state"
                ).fetchall()
            )
            finished = dict(
                self._conn.execute(
                    "SELECT state, COUNT(*) FROM events "
                    "WHERE state IN ('done', 'failed') AND finished_at >= ? GROUP BY state",
                    (since,),
                ).fetchall()
            )
            skipped = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE state = 'skipped' AND received_at >= ?", (since,)
            ).fetchone()[0]
            notes = self._conn.execute("SELECT COUNT(*) FROM repo_notes WHERE status = 'active'").fetchone()[0]
            intake_active = self._conn.execute(
                "SELECT COUNT(*) FROM intake_items WHERE state IN ('queued', 'running')"
            ).fetchone()[0]
        return {
            "queued": int(active.get("queued", 0)),
            "running": int(active.get("running", 0)),
            "done_24h": int(finished.get("done", 0)),
            "failed_24h": int(finished.get("failed", 0)),
            "skipped_24h": int(skipped),
            "notes": int(notes),
            "intake_active": int(intake_active),
        }

    def finished_by_hour(self, since: str) -> list[tuple[str, str, int]]:
        """`(hour prefix 'YYYY-MM-DDTHH', state, count)` of done / failed events finished since `since`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT substr(finished_at, 1, 13) AS hour, state, COUNT(*) FROM events "
                "WHERE state IN ('done', 'failed') AND finished_at >= ? GROUP BY hour, state",
                (since,),
            ).fetchall()
        return [(row[0], row[1], int(row[2])) for row in rows]

    def active_counts_by_repo(self) -> list[tuple[str | None, EventState, int]]:
        """`(repo, state, count)` of queued and running events."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT repo, state, COUNT(*) FROM events WHERE state IN ('queued', 'running') GROUP BY repo, state"
            ).fetchall()
        return [(row[0], row[1], int(row[2])) for row in rows]

    def lane_counts_by_repo(self) -> list[tuple[str | None, EventState, int]]:
        """Like `active_counts_by_repo`, but running events count only if they hold a lane slot."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT repo, state, COUNT(*) FROM events "
                "WHERE state IN ('queued', 'running') AND (state = 'queued' OR pool = 'work') GROUP BY repo, state"
            ).fetchall()
        return [(row[0], row[1], int(row[2])) for row in rows]

    def finished_counts_by_repo(self, since: str) -> list[tuple[str | None, EventState, int]]:
        """`(repo, state, count)` of done / failed events finished since `since`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT repo, state, COUNT(*) FROM events "
                "WHERE state IN ('done', 'failed') AND finished_at >= ? GROUP BY repo, state",
                (since,),
            ).fetchall()
        return [(row[0], row[1], int(row[2])) for row in rows]

    def repo_stats(self, repos: Sequence[str]) -> dict[str, RepoStats]:
        """Index and activity figures for several (lower-case) repos in a fixed number of statements.

        `last_activity_at` is one min/max index seek per repo and non-skipped
        state; issue and event keys compare case-insensitively.
        """
        keys = sorted({repo.lower() for repo in repos})
        if not keys:
            return {}
        marks = ",".join("?" * len(keys))
        seeks = " UNION ALL ".join(
            f"SELECT ? AS r, MAX(received_at) AS at FROM events WHERE repo = ? COLLATE NOCASE AND state = '{state}'"
            for _ in keys
            for state in ("queued", "running", "done", "failed")
        )
        seek_params = [value for repo in keys for _ in range(4) for value in (repo, repo)]
        with self._lock:
            open_rows = self._conn.execute(
                f"SELECT repo, is_pr, COUNT(*) FROM issue_index WHERE repo IN ({marks}) AND state = 'open' "
                "GROUP BY repo, is_pr",
                keys,
            ).fetchall()
        with self._lock:
            handled_rows = self._conn.execute(
                f"""
                SELECT x.repo, COUNT(*) FROM issue_index AS x
                WHERE x.repo IN ({marks}) AND x.state = 'open'
                  AND (
                    EXISTS (SELECT 1 FROM issues WHERE key = x.repo || '#' || x.number COLLATE NOCASE)
                    OR EXISTS (
                      SELECT 1 FROM events
                      WHERE issue_key = x.repo || '#' || x.number COLLATE NOCASE
                        AND state IN ('queued', 'running', 'done', 'failed')
                    )
                  )
                GROUP BY x.repo
                """,
                keys,
            ).fetchall()
        with self._lock:
            activity_rows = self._conn.execute(f"SELECT r, MAX(at) FROM ({seeks}) GROUP BY r", seek_params).fetchall()
        with self._lock:
            synced_rows = self._conn.execute(
                f"SELECT repo, last_synced FROM issue_index_sync WHERE repo IN ({marks})", keys
            ).fetchall()
        open_counts: dict[tuple[str, int], int] = {(row[0], int(row[1])): int(row[2]) for row in open_rows}
        handled = {row[0]: int(row[1]) for row in handled_rows}
        activity = {row[0]: row[1] for row in activity_rows}
        synced = {row[0]: row[1] for row in synced_rows}
        return {
            repo: RepoStats(
                open_issues=open_counts.get((repo, 0), 0),
                open_prs=open_counts.get((repo, 1), 0),
                handled=handled.get(repo, 0),
                last_activity_at=activity.get(repo),
                index_synced_at=synced.get(repo),
            )
            for repo in keys
        }

    def recent_failure_rowids(self, since: str, *, limit: int) -> list[int]:
        """Newest failed events finished since `since` whose issue is not merged / closed / abandoned."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.rowid FROM events AS e LEFT JOIN issues AS i ON i.key = e.issue_key COLLATE NOCASE
                WHERE e.state = 'failed' AND e.finished_at >= ?
                  AND (i.state IS NULL OR i.state NOT IN ('merged', 'closed', 'abandoned'))
                ORDER BY e.finished_at DESC
                LIMIT ?
                """,
                (since, limit),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def _latest_by_key(self, keys: Iterable[str], column: str) -> dict[str, Any]:
        """`lower(issue_key) -> column` of each key's newest non-skipped event (covering index seeks)."""
        unique = tuple(dict.fromkeys(key.lower() for key in keys if key))
        out: dict[str, Any] = {}
        for start in range(0, len(unique), 200):
            batch = unique[start : start + 200]
            with self._lock:
                rows = self._conn.execute(
                    f"""
                    SELECT lower(issue_key) AS k, {column}, MAX(received_at)
                    FROM events
                    WHERE issue_key COLLATE NOCASE IN ({",".join("?" * len(batch))})
                      AND state IN ('queued', 'running', 'done', 'failed')
                    GROUP BY k
                    """,
                    batch,
                ).fetchall()
            out.update((row[0], row[1]) for row in rows)
        return out

    def latest_run_rowids(self, keys: Iterable[str]) -> dict[str, int]:
        """`lower(issue_key) -> rowid` of each issue's newest non-skipped event."""
        return {key: int(rowid) for key, rowid in self._latest_by_key(keys, "rowid").items()}

    def latest_run_states(self, keys: Iterable[str]) -> dict[str, EventState]:
        """`lower(issue_key) -> state` of each issue's newest non-skipped event; never reads payloads."""
        return self._latest_by_key(keys, "state")

    def successful_tool_call_keys(self, keys: Iterable[str], tool: str) -> set[str]:
        """The (lower-case) issue keys with an error-free audited `tool` call."""
        unique = tuple(dict.fromkeys(key.lower() for key in keys if key))
        out: set[str] = set()
        for start in range(0, len(unique), 500):
            batch = unique[start : start + 500]
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT DISTINCT lower(issue_key) FROM tool_calls "
                    f"WHERE issue_key COLLATE NOCASE IN ({','.join('?' * len(batch))}) "
                    "AND tool = ? AND error IS NULL",
                    (*batch, tool),
                ).fetchall()
            out.update(row[0] for row in rows)
        return out

    def promote_queued_event(
        self, delivery_id: str, *, lane_repos: Collection[str] | None, other_lane_repos: Collection[str]
    ) -> int | None:
        """Raise a queued event's priority above every other queued event of its lane.

        The lane is `lane_repos` (lower-case); None means the shared pool:
        repo-less events and repos outside `other_lane_repos`. Returns the new
        priority, or None when the event is not queued.
        """
        if lane_repos is not None:
            members = sorted({repo.lower() for repo in lane_repos})
            lane_filter = f"lower(repo) IN ({','.join('?' * len(members))})" if members else "0"
            params: tuple[Any, ...] = tuple(members)
        else:
            others = sorted({repo.lower() for repo in other_lane_repos})
            excluded = f"lower(repo) NOT IN ({','.join('?' * len(others))})" if others else "1"
            lane_filter = f"(repo IS NULL OR {excluded})"
            params = tuple(others)
        with self._txn() as conn:
            row = conn.execute(
                "SELECT priority FROM events WHERE delivery_id = ? AND state = 'queued'", (delivery_id,)
            ).fetchone()
            if row is None:
                return None
            top = conn.execute(
                f"SELECT MAX(priority) FROM events WHERE state = 'queued' AND delivery_id <> ? AND {lane_filter}",
                (delivery_id, *params),
            ).fetchone()[0]
            priority = int(row["priority"]) if top is None else max(int(row["priority"]), int(top) + 1)
            conn.execute("UPDATE events SET priority = ? WHERE delivery_id = ?", (priority, delivery_id))
            return priority

    def cancel_queued_event(self, delivery_id: str, *, reason: str) -> bool:
        """Move a queued event to `skipped` with `reason`; False when it is no longer queued."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET state = 'skipped', cancelled = 1, last_error = ?, finished_at = ? "
                "WHERE delivery_id = ? AND state = 'queued'",
                (reason, _utcnow(), delivery_id),
            )
            return cur.rowcount > 0

    def tool_calls_between(self, issue_key: str, start: str, end: str, *, limit: int = 1000) -> list[ToolCallRow]:
        """Host-tool audit rows of an issue with `start <= ts <= end`, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, tool, args_json, result_json, error, ts FROM tool_calls
                WHERE issue_key = ? AND ts >= ? AND ts <= ?
                ORDER BY ts, id
                LIMIT ?
                """,
                (issue_key, start, end, limit),
            ).fetchall()
        return [
            ToolCallRow(
                id=int(row["id"]),
                tool=row["tool"],
                args=json.loads(row["args_json"]),
                result=json.loads(row["result_json"]) if row["result_json"] is not None else None,
                error=row["error"],
                ts=row["ts"],
            )
            for row in rows
        ]

    def index_item_positions(
        self,
        repo: str,
        *,
        open_only: bool,
        is_pr: bool | None,
        number: int | None = None,
        title_like: str | None = None,
        before: tuple[str, int] | None = None,
        limit: int,
    ) -> list[tuple[str, int]]:
        """`(updated_at, rowid)` of `issue_index` items of `repo`, newest-updated first."""
        clauses = ["repo = ?"]
        params: list[Any] = [repo]
        if open_only:
            clauses.append("state = 'open'")
        if number is not None:
            clauses.append("number = ?")
            params.append(number)
        if title_like is not None:
            clauses.append("title LIKE ? ESCAPE '\\'")
            escaped = title_like.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped}%")
        if before is not None:
            clauses.append("(updated_at, rowid) < (?, ?)")
            params.extend(before)
        order = "ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        if is_pr is None and not open_only:
            # Walks (repo, updated_at).
            sql = f"SELECT updated_at, rowid FROM issue_index WHERE {' AND '.join(clauses)} {order}"
            return self._merged_positions(sql, (tuple(params),), limit=limit)
        # Walks (repo, state, is_pr, updated_at) once per kind and merges, so
        # open issues + PRs never go through a sorter.
        sql = f"SELECT updated_at, rowid FROM issue_index WHERE {' AND '.join([*clauses, 'is_pr = ?'])} {order}"
        kinds = (0, 1) if is_pr is None else (int(is_pr),)
        return self._merged_positions(sql, ((*params, kind) for kind in kinds), limit=limit)

    def index_items(self, rowids: Sequence[int]) -> list[IndexItemRow]:
        """Load `issue_index` rows by rowid, in the order given."""
        if not rowids:
            return []
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT rowid, number, is_pr, title, author, labels_json, state, state_reason, html_url, updated_at
                FROM issue_index WHERE rowid IN ({",".join("?" * len(rowids))})
                """,
                tuple(rowids),
            ).fetchall()
        by_id = {
            int(row["rowid"]): IndexItemRow(
                number=int(row["number"]),
                is_pr=bool(row["is_pr"]),
                title=row["title"],
                author=row["author"],
                labels=tuple(str(label) for label in json.loads(row["labels_json"] or "[]")),
                state=row["state"],
                state_reason=row["state_reason"],
                html_url=row["html_url"],
                updated_at=row["updated_at"],
            )
            for row in rows
        }
        return [by_id[rowid] for rowid in rowids if rowid in by_id]

    def issues_by_keys(self, keys: Iterable[str]) -> dict[str, IssueRow]:
        """`issues` rows for the given keys, matched case-insensitively and keyed by the lower-case key."""
        unique = tuple(dict.fromkeys(k.lower() for k in keys if k))
        if not unique:
            return {}
        out: dict[str, IssueRow] = {}
        with self._lock:
            for start in range(0, len(unique), 500):
                batch = unique[start : start + 500]
                rows = self._conn.execute(
                    "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at "
                    f"FROM issues WHERE key COLLATE NOCASE IN ({','.join('?' * len(batch))})",
                    batch,
                ).fetchall()
                for r in rows:
                    out[r["key"].lower()] = IssueRow(
                        key=r["key"],
                        repo=r["repo"],
                        number=int(r["number"]),
                        branch=r["branch"],
                        session_dir=r["session_dir"],
                        pr_number=int(r["pr_number"]) if r["pr_number"] is not None else None,
                        state=r["state"],
                        updated_at=r["updated_at"],
                        classification=r["classification"],
                    )
        return out

    # ---- releases ----
    def upsert_release(
        self,
        *,
        repo: str,
        tag: str,
        version: str,
        current_sha: str,
        session_dir: str | None,
    ) -> ReleaseRow:
        """Create release state once and preserve later lifecycle transitions."""
        key = f"{repo}#{tag}"
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO releases
                  (key, repo, tag, version, state, current_sha, session_dir, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'awaiting_ci', ?, ?, ?, ?)
                """,
                (key, repo, tag, version, current_sha, session_dir, now, now),
            )
        row = self.get_release(key)
        assert row is not None
        return row

    def get_release(self, key: str) -> ReleaseRow | None:
        """Return state for one repository tag."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                WHERE key=?
                """,
                (key,),
            ).fetchone()
        return _release_row_from_db_row(row) if row is not None else None

    def get_active_release(self, repo: str) -> ReleaseRow | None:
        """Return the newest release still awaiting or repairing CI."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                WHERE repo=? AND state IN ('awaiting_ci','fixing')
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 1
                """,
                (repo,),
            ).fetchone()
        return _release_row_from_db_row(row) if row is not None else None

    def set_release_state(self, key: str, state: ReleaseState, *, error: str | None = None) -> None:
        """Transition a release and replace its surfaced error."""
        with self._lock:
            self._conn.execute(
                "UPDATE releases SET state=?, last_error=?, updated_at=? WHERE key=?",
                (state, error, _utcnow(), key),
            )

    def set_release_sha(self, key: str, sha: str) -> None:
        """Record the tag's current authoritative commit."""
        with self._lock:
            self._conn.execute(
                "UPDATE releases SET current_sha=?, updated_at=? WHERE key=?",
                (sha, _utcnow(), key),
            )

    def bump_release_round(self, key: str, *, failed_sha: str) -> ReleaseRow:
        """Start another fix round for a failing release commit."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE releases
                SET rounds=rounds+1, last_failed_sha=?, state='fixing', last_error=NULL, updated_at=?
                WHERE key=?
                """,
                (failed_sha, _utcnow(), key),
            )
        row = self.get_release(key)
        assert row is not None
        return row

    def list_releases(self, limit: int = 50, *, repo: str | None = None) -> list[ReleaseRow]:
        """List recently updated releases, optionally of one repo only (matched case-insensitively)."""
        where = "" if repo is None else "WHERE repo = ? COLLATE NOCASE"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                {where}
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,) if repo is None else (repo, limit),
            ).fetchall()
        return [_release_row_from_db_row(row) for row in rows]

    # ---- issues ----
    def upsert_issue(
        self,
        *,
        key: str,
        repo: str,
        number: int,
        state: IssueState,
        branch: str | None = None,
        session_dir: str | None = None,
        pr_number: int | None = None,
    ) -> IssueRow:
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issues (key, repo, number, branch, session_dir, pr_number, state, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  branch = COALESCE(excluded.branch, issues.branch),
                  session_dir = COALESCE(excluded.session_dir, issues.session_dir),
                  pr_number = COALESCE(excluded.pr_number, issues.pr_number),
                  state = excluded.state,
                  updated_at = excluded.updated_at
                """,
                (key, repo, number, branch, session_dir, pr_number, state, now),
            )
        got = self.get_issue(key)
        assert got is not None
        return got

    def reopen_issue(self, key: str) -> None:
        """Start a finalized issue over, forgetting the branch of its finished run."""
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET state='reproducing', branch=NULL, updated_at=? WHERE key=?",
                (_utcnow(), key),
            )

    def set_issue_state(self, key: str, state: IssueState) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET state=?, updated_at=? WHERE key=?",
                (state, _utcnow(), key),
            )

    def set_issue_pr(self, key: str, pr_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET pr_number=?, updated_at=? WHERE key=?",
                (pr_number, _utcnow(), key),
            )

    def set_issue_classification(self, key: str, classification: str | None) -> None:
        """Record the triage primary type; `None` clears it so the next triage starts fresh."""
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET classification=?, updated_at=? WHERE key=?",
                (classification, _utcnow(), key),
            )

    def set_issue_branch(self, key: str, branch: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET branch=?, updated_at=? WHERE key=?",
                (branch, _utcnow(), key),
            )

    def get_issue(self, key: str) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues WHERE key=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def find_issue_by_pr(self, repo: str, pr_number: int) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues WHERE repo=? AND pr_number=?",
                (repo, pr_number),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]),
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def find_issue_by_branch(self, repo: str, branch: str) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at
                FROM issues
                WHERE repo=? AND branch=?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (repo, branch),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def list_issues(self, limit: int = 100) -> list[IssueRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            IssueRow(
                key=r["key"],
                repo=r["repo"],
                number=int(r["number"]),
                branch=r["branch"],
                session_dir=r["session_dir"],
                pr_number=int(r["pr_number"]) if r["pr_number"] is not None else None,
                state=r["state"],
                updated_at=r["updated_at"],
                classification=r["classification"],
            )
            for r in rows
        ]

    # ---- tool_calls ----
    def log_tool_call(
        self,
        *,
        issue_key: str,
        tool: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tool_calls (issue_key, tool, args_json, result_json, error, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    issue_key,
                    tool,
                    json.dumps(self.redactor.value(args), separators=(",", ":")),
                    json.dumps(self.redactor.value(result), separators=(",", ":")) if result is not None else None,
                    self._redacted(error),
                    _utcnow(),
                ),
            )
            return int(cur.lastrowid or 0)

    def has_successful_tool_call(self, issue_key: str, tool: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1
                FROM tool_calls
                WHERE issue_key=? AND tool=? AND error IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (issue_key, tool),
            ).fetchone()
        return row is not None

    # ---- PR review comment staging ----
    def stage_review_comment(
        self,
        *,
        issue_key: str,
        path: str,
        line: int,
        body: str,
        side: str = "RIGHT",
        start_line: int | None = None,
        start_side: str | None = None,
    ) -> StagedReviewComment:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO pr_review_comments
                  (issue_key, path, line, side, start_line, start_side, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (issue_key, path, line, side, start_line, start_side, body, _utcnow()),
            )
            row = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE id=?
                """,
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return StagedReviewComment(
            id=int(row["id"]),
            issue_key=row["issue_key"],
            path=row["path"],
            line=int(row["line"]),
            side=row["side"],
            body=row["body"],
            created_at=row["created_at"],
            start_line=int(row["start_line"]) if row["start_line"] is not None else None,
            start_side=row["start_side"],
        )

    def list_staged_review_comments(self, issue_key: str) -> list[StagedReviewComment]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE issue_key=?
                ORDER BY id
                """,
                (issue_key,),
            ).fetchall()
        return [
            StagedReviewComment(
                id=int(row["id"]),
                issue_key=row["issue_key"],
                path=row["path"],
                line=int(row["line"]),
                side=row["side"],
                body=row["body"],
                created_at=row["created_at"],
                start_line=int(row["start_line"]) if row["start_line"] is not None else None,
                start_side=row["start_side"],
            )
            for row in rows
        ]

    def clear_staged_review_comments(self, issue_key: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM pr_review_comments WHERE issue_key=?", (issue_key,))
            return int(cur.rowcount or 0)

    # ---- submissions (per-user rate limiting) ----
    def admit_submission(
        self,
        *,
        delivery_id: str,
        login: str,
        repo: str | None,
        since: str,
        cap: int | None,
        pull_request: str | None = None,
        pull_request_cap: int | None = None,
    ) -> SubmissionAdmission:
        """Atomically check a submitter's rolling cap and record this delivery.

        `pull_request` also counts it against `pull_request_cap`, which never
        refills. A delivery either cap rejects is not recorded for the other.

        Duplicate delivery ids are accepted without inserting a second row, so a
        webhook retry remains idempotent even after the submitter reaches the cap.
        `used` is the matching submission count after acceptance, or the count
        that caused rejection when `accepted` is False.
        """
        normalized_login = login.lower()
        with self._txn() as conn:
            steered = conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND pull_request=?",
                (normalized_login, pull_request),
            ).fetchone()["n"]
            existing = conn.execute(
                "SELECT 1 FROM submissions WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if existing is not None:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                    (normalized_login, since),
                ).fetchone()
                return SubmissionAdmission(
                    accepted=True,
                    duplicate=True,
                    used=int(row["n"]) if row is not None else 0,
                    pull_request_used=steered,
                )

            row = conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                (normalized_login, since),
            ).fetchone()
            used = int(row["n"]) if row is not None else 0
            spent = pull_request is not None and pull_request_cap is not None and steered >= pull_request_cap
            if spent or (cap is not None and used >= cap):
                return SubmissionAdmission(accepted=False, duplicate=False, used=used, pull_request_used=steered)

            conn.execute(
                "INSERT INTO submissions (delivery_id, login, repo, ts, pull_request) VALUES (?, ?, ?, ?, ?)",
                (delivery_id, normalized_login, repo, _utcnow(), pull_request),
            )
            return SubmissionAdmission(
                accepted=True, duplicate=False, used=used + 1, pull_request_used=steered + (pull_request is not None)
            )

    def record_submission(
        self,
        *,
        delivery_id: str,
        login: str,
        repo: str | None,
    ) -> bool:
        """Idempotently log a queue-worthy submission by `login`.

        Returns False if the delivery_id was already recorded (webhook retry).
        """
        now = _utcnow()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO submissions (delivery_id, login, repo, ts) VALUES (?, ?, ?, ?)",
                (delivery_id, login.lower(), repo, now),
            )
            return cur.rowcount > 0

    def count_submissions_since(self, login: str, since: str) -> int:
        """Count submissions by `login` (case-insensitive) with ts >= `since`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                (login.lower(), since),
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    # ---- pending_closures ----
    def upsert_pending_closure(
        self,
        *,
        issue_key: str,
        repo: str,
        number: int,
        comment_id: int,
        issue_author: str,
        close_at: str,
    ) -> None:
        """Schedule (or reschedule) a question issue to auto-close.

        A follow-up bot answer on the same issue overwrites the prior schedule:
        we always watch the latest comment and can roll the close_at forward.
        Resets state to `pending` and clears any prior cancel_reason so a row
        previously closed/cancelled becomes a live schedule again.
        """
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_closures
                  (issue_key, repo, number, comment_id, issue_author, close_at,
                   state, cancel_reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?)
                ON CONFLICT(issue_key) DO UPDATE SET
                  repo = excluded.repo,
                  number = excluded.number,
                  comment_id = excluded.comment_id,
                  issue_author = excluded.issue_author,
                  close_at = excluded.close_at,
                  state = 'pending',
                  cancel_reason = NULL,
                  updated_at = excluded.updated_at
                """,
                (issue_key, repo, number, comment_id, issue_author.lower(), close_at, now, now),
            )

    def claim_due_closures(self, *, now: str, limit: int = 50) -> list[PendingClosureRow]:
        """Atomically flip due `pending` rows to `claimed` and return them.

        Atomic claim prevents two scheduler ticks (or a tick racing a
        cancellation) from acting on the same row twice. Caller is responsible
        for finalizing each claimed row via `finalize_closure` or returning
        it to `pending` via `requeue_claimed_closure` after a transient error.
        """
        with self._txn() as conn:
            rows = conn.execute(
                """
                UPDATE pending_closures
                SET state = 'claimed', updated_at = ?
                WHERE issue_key IN (
                  SELECT issue_key FROM pending_closures
                  WHERE state = 'pending' AND close_at <= ?
                  ORDER BY close_at
                  LIMIT ?
                )
                RETURNING issue_key, repo, number, comment_id, issue_author,
                          close_at, state, cancel_reason, created_at, updated_at
                """,
                (now, now, int(limit)),
            ).fetchall()
        return [_pending_closure_from_row(row) for row in rows]

    def finalize_closure(
        self,
        issue_key: str,
        *,
        state: PendingClosureState,
        reason: str | None,
    ) -> None:
        """Mark a claimed row terminal (`closed` / `cancelled`)."""
        if state not in ("closed", "cancelled"):
            raise ValueError(f"finalize_closure: invalid terminal state {state!r}")
        with self._lock:
            self._conn.execute(
                """
                UPDATE pending_closures
                SET state = ?, cancel_reason = ?, updated_at = ?
                WHERE issue_key = ?
                """,
                (state, reason, _utcnow(), issue_key),
            )

    def requeue_claimed_closure(self, issue_key: str) -> bool:
        """Return a `claimed` row to `pending` so the next tick retries it.

        Used by the scheduler when a transient GitHub error prevents the
        close from completing. Only flips `claimed -> pending`; rows in any
        other state are left untouched.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pending_closures
                SET state = 'pending', updated_at = ?
                WHERE issue_key = ? AND state = 'claimed'
                """,
                (_utcnow(), issue_key),
            )
            return cur.rowcount > 0

    def cancel_pending_closure(self, issue_key: str, *, reason: str) -> bool:
        """Cancel a scheduled close. No-op when state is not `pending`.

        A row already `claimed` is left for the scheduler tick that owns it
        to finalize — racing a cancel against a claim must not double-write
        the row's terminal state.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pending_closures
                SET state = 'cancelled', cancel_reason = ?, updated_at = ?
                WHERE issue_key = ? AND state = 'pending'
                """,
                (reason, _utcnow(), issue_key),
            )
            return cur.rowcount > 0

    def get_pending_closure(self, issue_key: str) -> PendingClosureRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT issue_key, repo, number, comment_id, issue_author,
                       close_at, state, cancel_reason, created_at, updated_at
                FROM pending_closures WHERE issue_key = ?
                """,
                (issue_key,),
            ).fetchone()
        return _pending_closure_from_row(row) if row is not None else None

    # ---- issue search index ----
    def issue_author(self, repo: str, number: int) -> str | None:
        """Login that opened an issue, from the local index; None if it is not indexed."""
        with self._lock:
            row = self._conn.execute(
                "SELECT author FROM issue_index WHERE repo=? COLLATE NOCASE AND number=?", (repo, number)
            ).fetchone()
        return row["author"] or None if row is not None else None

    def upsert_issue_index(self, entry: IssueIndexEntry) -> None:
        """Insert or refresh one issue/PR in the local search index."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issue_index
                  (repo, number, is_pr, title, body, state, state_reason, merged_at,
                   author, labels_json, comments, created_at, updated_at, html_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, number) DO UPDATE SET
                  is_pr = excluded.is_pr,
                  title = excluded.title,
                  body = excluded.body,
                  state = excluded.state,
                  state_reason = excluded.state_reason,
                  merged_at = excluded.merged_at,
                  author = excluded.author,
                  labels_json = excluded.labels_json,
                  comments = excluded.comments,
                  created_at = excluded.created_at,
                  updated_at = excluded.updated_at,
                  html_url = excluded.html_url
                """,
                (
                    entry.repo,
                    entry.number,
                    1 if entry.is_pull_request else 0,
                    entry.title,
                    entry.body,
                    entry.state,
                    entry.state_reason,
                    entry.merged_at,
                    entry.author,
                    json.dumps(list(entry.labels), separators=(",", ":")),
                    entry.comments,
                    entry.created_at,
                    entry.updated_at,
                    entry.html_url,
                ),
            )

    def search_issue_index(
        self,
        repo: str,
        *,
        keywords: Iterable[str] = (),
        is_pr: bool | None = None,
        state: str | None = None,
        merged: bool | None = None,
        label: str | None = None,
        author: str | None = None,
        limit: int = 10,
    ) -> list[IssueIndexEntry]:
        """Query the local index. Keywords go through FTS5 with OR semantics,
        bm25-ranked with title hits weighted 3x, so rows matching more and
        rarer terms come first and one absent synonym never empties the
        result; the remaining filters are exact. With no keywords, results
        order by `updated_at` descending.
        """
        conds = ["i.repo = ?"]
        params: list[Any] = [repo]
        if is_pr is not None:
            conds.append("i.is_pr = ?")
            params.append(1 if is_pr else 0)
        if state is not None:
            conds.append("i.state = ?")
            params.append(state)
        if merged is not None:
            conds.append("i.merged_at != ''" if merged else "i.merged_at = ''")
        if label is not None:
            conds.append("EXISTS (SELECT 1 FROM json_each(i.labels_json) WHERE json_each.value = ?)")
            params.append(label)
        if author is not None:
            conds.append("i.author = ?")
            params.append(author)
        terms = [t for t in keywords if t.strip()]
        limit = max(1, min(int(limit), 50))
        with self._lock:
            if terms:
                # Quote every term so reporter text can never inject FTS5 syntax.
                match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                sql = (
                    "SELECT i.* FROM issue_index_fts f JOIN issue_index i ON i.rowid = f.rowid "
                    f"WHERE issue_index_fts MATCH ? AND {' AND '.join(conds)} "
                    "ORDER BY bm25(issue_index_fts, 3.0, 1.0) LIMIT ?"
                )
                rows = self._conn.execute(sql, (match, *params, limit)).fetchall()
            else:
                sql = f"SELECT i.* FROM issue_index i WHERE {' AND '.join(conds)} ORDER BY i.updated_at DESC LIMIT ?"
                rows = self._conn.execute(sql, (*params, limit)).fetchall()
        return [_index_entry_from_row(row) for row in rows]

    def issue_index_watermark(self, repo: str) -> str | None:
        """Max `updated_at` fully ingested for `repo`; None = never backfilled."""
        with self._lock:
            row = self._conn.execute("SELECT last_synced FROM issue_index_sync WHERE repo = ?", (repo,)).fetchone()
        return str(row["last_synced"]) if row is not None else None

    def missed_numbers(self, repo: str, *, created_before: str) -> tuple[int | None, list[int]]:
        """`(highest number old enough to check, open ones since the last scan without an "opened" event)`.

        Nothing is missed on a repo's first scan. Record the first value with
        `set_scanned_number` once the numbers are dealt with.
        """
        with self._lock:
            upto = self._conn.execute(
                "SELECT MAX(number) FROM issue_index WHERE repo = ? AND created_at <= ?", (repo, created_before)
            ).fetchone()[0]
            row = self._conn.execute("SELECT scanned_to FROM issue_index_sync WHERE repo = ?", (repo,)).fetchone()
            if upto is None or row is None or row["scanned_to"] is None:
                return upto, []
            rows = self._conn.execute(
                """
                SELECT i.number FROM issue_index AS i
                WHERE i.repo = ? AND i.number > ? AND i.number <= ? AND i.state = 'open'
                  AND NOT EXISTS (
                    SELECT 1 FROM events AS e
                    WHERE e.issue_key = (i.repo || '#' || i.number) COLLATE NOCASE
                      AND e.event_type IN ('issues', 'pull_request')
                      AND json_extract(e.payload_json, '$.action') = 'opened'
                  )
                ORDER BY i.number
                """,
                (repo, row["scanned_to"], upto),
            ).fetchall()
        return max(upto, row["scanned_to"]), [int(r["number"]) for r in rows]

    def resent_to(self, repo: str) -> str | None:
        """Time up to which every failed webhook delivery of `repo` was dealt with, if ever checked."""
        with self._lock:
            row = self._conn.execute("SELECT resent_to FROM issue_index_sync WHERE repo = ?", (repo,)).fetchone()
        return None if row is None else row["resent_to"]

    def set_resent_to(self, repo: str, time: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE issue_index_sync SET resent_to = ? WHERE repo = ?", (time, repo))

    def set_scanned_number(self, repo: str, number: int) -> None:
        """Record that every number of `repo` up to `number` was checked for a missed delivery."""
        with self._lock:
            self._conn.execute("UPDATE issue_index_sync SET scanned_to = ? WHERE repo = ?", (number, repo))

    def set_issue_index_watermark(self, repo: str, last_synced: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issue_index_sync (repo, last_synced) VALUES (?, ?)
                ON CONFLICT(repo) DO UPDATE SET last_synced = excluded.last_synced
                """,
                (repo, last_synced),
            )

    def get_issue_index_entry(self, repo: str, number: int) -> IssueIndexEntry | None:
        """Fetch one indexed issue/PR by `(repo, number)`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM issue_index WHERE repo = ? COLLATE NOCASE AND number = ?",
                (repo, number),
            ).fetchone()
        return _index_entry_from_row(row) if row is not None else None

    def recent_unmerged_prs_by_author(
        self,
        repo: str,
        *,
        author: str,
        since: str,
        limit: int = 30,
    ) -> list[IssueIndexEntry]:
        """Closed-without-merge PRs by `author` updated at or after `since`."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM issue_index
                WHERE repo = ? COLLATE NOCASE
                  AND is_pr = 1
                  AND lower(author) = lower(?)
                  AND state = 'closed'
                  AND (merged_at = '' OR merged_at IS NULL)
                  AND updated_at >= ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (repo, author, since, limit),
            ).fetchall()
        return [_index_entry_from_row(row) for row in rows]

    def human_comments_for_issue(self, issue_key: str, *, bot_login: str, limit: int = 6) -> list[tuple[str, str]]:
        """Recent non-bot comment/review `(author, body)` pairs recorded in webhook `events`."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT event_type, payload_json FROM events
                WHERE issue_key = ? COLLATE NOCASE
                  AND event_type IN ('issue_comment', 'pull_request_review_comment', 'pull_request_review')
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (issue_key, limit * 2),
            ).fetchall()
        out: list[tuple[str, str]] = []
        bot_lower = bot_login.strip().lower()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except ValueError:
                continue
            obj = payload.get("comment") or payload.get("review") or {}
            if not isinstance(obj, Mapping):
                continue
            user = str((obj.get("user") or {}).get("login") or "").strip()
            body = str(obj.get("body") or "").strip()
            if not body or user.lower() == bot_lower or user.lower().endswith("[bot]"):
                continue
            out.append((user or "unknown", body))
            if len(out) >= limit:
                break
        return out

    # ---- repo notes & retro pipeline ----

    def create_repo_note(
        self,
        *,
        repo: str,
        kind: NoteKind,
        title: str,
        body: str,
        paths: Iterable[str] = (),
        symbols: Iterable[str] = (),
        origin_kind: str = "manual",
        fix_sha: str | None = None,
        culprit_sha: str | None = None,
        related_prs: Iterable[int] = (),
        status: NoteStatus = "active",
    ) -> RepoNoteRow:
        """Insert a new institutional-memory note and return the stored row."""
        now = _utcnow()
        norm_paths = _normalize_note_paths(paths)
        norm_symbols = _normalize_note_symbols(symbols)
        norm_prs = tuple(dict.fromkeys(int(n) for n in related_prs if isinstance(n, int) and n > 0))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO repo_notes
                  (repo, kind, status, title, body, paths_json, symbols_json,
                   origin_kind, fix_sha, culprit_sha, related_prs_json,
                   reinforcements, hits, superseded_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?, ?)
                """,
                (
                    repo,
                    kind,
                    status,
                    title.strip(),
                    body.strip(),
                    json.dumps(list(norm_paths), separators=(",", ":")),
                    json.dumps(list(norm_symbols), separators=(",", ":")),
                    origin_kind,
                    fix_sha,
                    culprit_sha,
                    json.dumps(list(norm_prs), separators=(",", ":")),
                    now,
                    now,
                ),
            )
            note_id = int(cur.lastrowid or 0)
            row = self._conn.execute("SELECT * FROM repo_notes WHERE id = ?", (note_id,)).fetchone()
        assert row is not None
        return _repo_note_from_row(row)

    def get_repo_note(self, note_id: int) -> RepoNoteRow | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM repo_notes WHERE id = ?", (note_id,)).fetchone()
        return _repo_note_from_row(row) if row is not None else None

    def update_repo_note(
        self,
        note_id: int,
        *,
        kind: NoteKind | None = None,
        status: NoteStatus | None = None,
        title: str | None = None,
        body: str | None = None,
        paths: Iterable[str] | None = None,
        symbols: Iterable[str] | None = None,
        fix_sha: str | None = None,
        culprit_sha: str | None = None,
        add_related_prs: Iterable[int] = (),
        increment_reinforcements: bool = False,
        superseded_by: int | None = None,
    ) -> RepoNoteRow | None:
        """Update selected fields on an existing note, optionally merging paths/symbols/PRs."""
        with self._txn():
            row = self._conn.execute("SELECT * FROM repo_notes WHERE id = ?", (note_id,)).fetchone()
            if row is None:
                return None
            existing = _repo_note_from_row(row)
            new_kind = kind or existing.kind
            new_status = status or existing.status
            new_title = title.strip() if title is not None else existing.title
            new_body = body.strip() if body is not None else existing.body
            new_paths = _normalize_note_paths(paths) if paths is not None else existing.paths
            new_symbols = _normalize_note_symbols(symbols) if symbols is not None else existing.symbols
            new_prs = tuple(
                dict.fromkeys(
                    [*existing.related_prs, *(int(n) for n in add_related_prs if isinstance(n, int) and n > 0)]
                )
            )
            new_reinforcements = existing.reinforcements + (1 if increment_reinforcements else 0)
            new_superseded_by = superseded_by if superseded_by is not None else existing.superseded_by
            now = _utcnow()
            self._conn.execute(
                """
                UPDATE repo_notes
                SET kind = ?, status = ?, title = ?, body = ?, paths_json = ?, symbols_json = ?,
                    fix_sha = ?, culprit_sha = ?, related_prs_json = ?,
                    reinforcements = ?, superseded_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_kind,
                    new_status,
                    new_title,
                    new_body,
                    json.dumps(list(new_paths), separators=(",", ":")),
                    json.dumps(list(new_symbols), separators=(",", ":")),
                    fix_sha if fix_sha is not None else existing.fix_sha,
                    culprit_sha if culprit_sha is not None else existing.culprit_sha,
                    json.dumps(list(new_prs), separators=(",", ":")),
                    new_reinforcements,
                    new_superseded_by,
                    now,
                    note_id,
                ),
            )
            updated = self._conn.execute("SELECT * FROM repo_notes WHERE id = ?", (note_id,)).fetchone()
        return _repo_note_from_row(updated) if updated is not None else None

    def set_repo_note_status(self, note_id: int, status: NoteStatus, *, superseded_by: int | None = None) -> bool:
        now = _utcnow()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE repo_notes SET status = ?, superseded_by = COALESCE(?, superseded_by), updated_at = ? WHERE id = ?",
                (status, superseded_by, now, note_id),
            )
            return cur.rowcount > 0

    def list_repo_notes(
        self,
        repo: str | None = None,
        *,
        status: NoteStatus | Literal["all"] = "active",
        limit: int = 100,
    ) -> list[RepoNoteRow]:
        conds: list[str] = []
        params: list[Any] = []
        if repo is not None:
            conds.append("repo = ? COLLATE NOCASE")
            params.append(repo)
        if status != "all":
            conds.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        sql = f"SELECT * FROM repo_notes {where} ORDER BY reinforcements DESC, updated_at DESC, id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (*params, limit)).fetchall()
        return [_repo_note_from_row(row) for row in rows]

    def notes_for_paths(
        self,
        repo: str,
        paths: Iterable[str],
        *,
        status: NoteStatus = "active",
        limit: int = 10,
    ) -> list[RepoNoteRow]:
        """Return notes in `repo` whose declared paths overlap `paths`, most specific first."""
        queries = _normalize_note_paths(paths)
        if not queries or limit <= 0:
            return []
        candidates = self.list_repo_notes(repo, status=status, limit=500)
        scored: list[tuple[float, int, str, int, RepoNoteRow]] = []
        for note in candidates:
            score = _path_match_score(note.paths, queries)
            if score > 0.0:
                scored.append((score, note.reinforcements, note.updated_at, note.id, note))
        scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
        return [item[4] for item in scored[:limit]]

    def search_repo_notes_scored(
        self,
        repo: str,
        *,
        keywords: Iterable[str] = (),
        status: NoteStatus = "active",
        limit: int = 10,
    ) -> list[tuple[RepoNoteRow, float]]:
        """Query `repo_notes_fts` and return `(row, bm25_score)` pairs (more negative = better)."""
        terms = [t.strip() for t in keywords if t and t.strip()]
        if not terms or limit <= 0:
            return []
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        sql = (
            "SELECT n.*, bm25(repo_notes_fts, 3.0, 1.0, 2.5, 2.5) AS rank "
            "FROM repo_notes_fts f JOIN repo_notes n ON n.id = f.rowid "
            "WHERE repo_notes_fts MATCH ? AND n.repo = ? COLLATE NOCASE AND n.status = ? "
            "ORDER BY rank ASC, n.reinforcements DESC, n.updated_at DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, (match, repo, status, limit)).fetchall()
        return [(_repo_note_from_row(row), float(row["rank"])) for row in rows]

    def search_repo_notes(
        self,
        repo: str,
        *,
        keywords: Iterable[str] = (),
        status: NoteStatus = "active",
        limit: int = 10,
    ) -> list[RepoNoteRow]:
        return [
            row for row, _score in self.search_repo_notes_scored(repo, keywords=keywords, status=status, limit=limit)
        ]

    def increment_note_hits(self, note_ids: Iterable[int]) -> None:
        ids = [int(i) for i in dict.fromkeys(note_ids) if isinstance(i, int) and i > 0]
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            self._conn.execute(f"UPDATE repo_notes SET hits = hits + 1 WHERE id IN ({placeholders})", ids)

    def enforce_note_caps(
        self,
        repo: str,
        *,
        max_per_file: int,
        max_per_dir: int,
    ) -> list[int]:
        """Supersede lowest-value active notes exceeding per-file or per-directory caps.

        Returns the list of note IDs marked `superseded`.
        """
        archived: list[int] = []
        now = _utcnow()
        with self._txn():
            rows = self._conn.execute(
                """
                SELECT * FROM repo_notes
                WHERE repo = ? COLLATE NOCASE AND status = 'active'
                ORDER BY reinforcements DESC, hits DESC, updated_at DESC, id DESC
                """,
                (repo,),
            ).fetchall()
            notes = [_repo_note_from_row(r) for r in rows]
            file_counts: dict[str, int] = {}
            dir_counts: dict[str, int] = {}
            for note in notes:
                if not note.paths:
                    continue
                files = [p for p in note.paths if not p.endswith("/")]
                dirs = list(dict.fromkeys(_note_dir_bucket(p) for p in note.paths))
                over_file = any(file_counts.get(f, 0) >= max_per_file for f in files)
                over_dir = any(dir_counts.get(d, 0) >= max_per_dir for d in dirs)
                if over_file or over_dir:
                    self._conn.execute(
                        "UPDATE repo_notes SET status = 'superseded', updated_at = ? WHERE id = ?",
                        (now, note.id),
                    )
                    archived.append(note.id)
                    continue
                for f in files:
                    file_counts[f] = file_counts.get(f, 0) + 1
                for d in dirs:
                    dir_counts[d] = dir_counts.get(d, 0) + 1
        return archived

    def record_retro_run(
        self,
        *,
        repo: str,
        fix_sha: str,
        fix_subject: str,
        culprit_sha: str | None,
        culprit_subject: str | None,
        culprit_author: str | None,
        trigger_reason: str,
        origin_kind: str,
        recorded_note_id: int | None = None,
        summary: str | None = None,
    ) -> None:
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO retro_runs
                  (repo, fix_sha, fix_subject, culprit_sha, culprit_subject, culprit_author,
                   trigger_reason, origin_kind, recorded_note_id, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, fix_sha) DO UPDATE SET
                  fix_subject = excluded.fix_subject,
                  culprit_sha = excluded.culprit_sha,
                  culprit_subject = excluded.culprit_subject,
                  culprit_author = excluded.culprit_author,
                  trigger_reason = excluded.trigger_reason,
                  origin_kind = excluded.origin_kind,
                  recorded_note_id = excluded.recorded_note_id,
                  summary = excluded.summary,
                  created_at = excluded.created_at
                """,
                (
                    repo,
                    fix_sha,
                    fix_subject,
                    culprit_sha,
                    culprit_subject,
                    culprit_author,
                    trigger_reason,
                    origin_kind,
                    recorded_note_id,
                    summary,
                    now,
                ),
            )

    def has_retro_run(self, repo: str, fix_sha: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM retro_runs WHERE repo = ? COLLATE NOCASE AND fix_sha = ? LIMIT 1",
                (repo, fix_sha),
            ).fetchone()
        return row is not None

    def list_retro_runs(self, repo: str | None = None, *, limit: int = 50) -> list[RetroRunRow]:
        with self._lock:
            if repo is not None:
                rows = self._conn.execute(
                    "SELECT * FROM retro_runs WHERE repo = ? COLLATE NOCASE ORDER BY created_at DESC LIMIT ?",
                    (repo, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM retro_runs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [_retro_run_from_row(row) for row in rows]

    def retro_watermark(self, repo: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_sha FROM retro_sync WHERE repo = ? COLLATE NOCASE",
                (repo,),
            ).fetchone()
        return str(row["last_sha"]) if row is not None else None

    def set_retro_watermark(self, repo: str, last_sha: str) -> None:
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO retro_sync (repo, last_sha, last_scanned) VALUES (?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET last_sha = excluded.last_sha, last_scanned = excluded.last_scanned
                """,
                (repo, last_sha, now),
            )

    def consulted_note_ids_for_issue(self, issue_key: str) -> set[int]:
        """Return note IDs already surfaced to the agent on `issue_key` via `search_notes` or pre-push advisory."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT result_json FROM tool_calls
                WHERE issue_key = ? COLLATE NOCASE
                  AND tool IN ('search_notes', 'gh_push_branch', 'gh_open_pr')
                  AND result_json IS NOT NULL
                """,
                (issue_key,),
            ).fetchall()
        ids: set[int] = set()
        for row in rows:
            try:
                data = json.loads(row["result_json"])
            except ValueError:
                continue
            if not isinstance(data, Mapping):
                continue
            for key in ("note_ids", "advised_note_ids"):
                raw = data.get(key)
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, int) and item > 0:
                            ids.add(item)
        return ids

    # ------------------------------------------------------------------
    # Intake items (pull-based crash & performance diagnostics)
    # ------------------------------------------------------------------

    def upsert_intake_item(
        self,
        *,
        key: str,
        repo: str,
        kind: str,
        item_key: str,
        claim_id: str,
        lease_until: int,
        delivery_id: str,
        workspace_id: str,
        state: IntakeState = "queued",
    ) -> IntakeItemRow:
        """Insert or refresh a locally claimed intake item."""
        now = _utcnow()
        with self._txn() as conn:
            conn.execute(
                """
                INSERT INTO intake_items (
                  key, repo, kind, item_key, claim_id, lease_until,
                  delivery_id, workspace_id, state,
                  ack_status, ack_resolution, pr_number, pr_url, ack_note,
                  created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(repo, kind, item_key) DO UPDATE SET
                  key = excluded.key,
                  claim_id = excluded.claim_id,
                  lease_until = excluded.lease_until,
                  delivery_id = excluded.delivery_id,
                  workspace_id = excluded.workspace_id,
                  state = excluded.state,
                  ack_status = NULL,
                  ack_resolution = NULL,
                  pr_number = NULL,
                  pr_url = NULL,
                  ack_note = NULL,
                  updated_at = excluded.updated_at
                """,
                (key, repo, kind, item_key, claim_id, int(lease_until), delivery_id, workspace_id, state, now, now),
            )
            row = conn.execute("SELECT * FROM intake_items WHERE key = ?", (key,)).fetchone()
        assert row is not None
        return _intake_item_from_row(row)

    def get_intake_item(self, key: str) -> IntakeItemRow | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM intake_items WHERE key = ?", (key,)).fetchone()
        return _intake_item_from_row(row) if row is not None else None

    def get_intake_item_by_delivery(self, delivery_id: str) -> IntakeItemRow | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM intake_items WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return _intake_item_from_row(row) if row is not None else None

    def has_intake_item(self, repo: str, kind: str, item_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM intake_items WHERE repo=? AND kind=? AND item_key=?", (repo, kind, item_key)
            ).fetchone()
        return row is not None

    def replace_queued_digest(self, repo: str, *, item_key: str, payload: Mapping[str, Any]) -> bool:
        """Put a newer profile digest into the one of `repo` that no run has started on; False when none waits."""
        with self._txn() as conn:
            row = conn.execute(
                """
                SELECT i.key, i.delivery_id FROM intake_items i JOIN events e ON e.delivery_id = i.delivery_id
                WHERE i.repo = ? AND i.kind = 'digest' AND i.state = 'queued' AND e.state = 'queued'
                """,
                (repo,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE intake_items SET item_key=?, updated_at=? WHERE key=?", (item_key, _utcnow(), row["key"])
            )
            conn.execute(
                "UPDATE events SET payload_json=? WHERE delivery_id=?",
                (json.dumps({**payload, "intake_key": row["key"]}, separators=(",", ":")), row["delivery_id"]),
            )
        return True

    def get_intake_item_by_pr(self, repo: str, pr_number: int) -> IntakeItemRow | None:
        """The intake item whose run opened `pr_number`, for follow-ups on that pull request."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM intake_items WHERE repo=? AND pr_number=?", (repo, pr_number)
            ).fetchone()
        return _intake_item_from_row(row) if row is not None else None

    def set_intake_running(self, key: str) -> None:
        now = _utcnow()
        with self._txn() as conn:
            conn.execute(
                "UPDATE intake_items SET state = 'running', updated_at = ? WHERE key = ? AND state IN ('queued','running')",
                (now, key),
            )

    def update_intake_lease(self, key: str, lease_until: int) -> None:
        now = _utcnow()
        with self._txn() as conn:
            conn.execute(
                "UPDATE intake_items SET lease_until = ?, updated_at = ? WHERE key = ?",
                (int(lease_until), now, key),
            )

    def mark_intake_pending_ack(
        self,
        key: str,
        *,
        ack_status: str,
        ack_resolution: str | None = None,
        pr_number: int | None = None,
        pr_url: str | None = None,
        ack_note: str | None = None,
    ) -> IntakeItemRow | None:
        """Persist the desired backend acknowledgement so retries survive transient network blips."""
        now = _utcnow()
        with self._txn() as conn:
            conn.execute(
                """
                UPDATE intake_items
                SET state = 'pending_ack',
                    ack_status = ?,
                    ack_resolution = ?,
                    pr_number = ?,
                    pr_url = ?,
                    ack_note = ?,
                    updated_at = ?
                WHERE key = ?
                """,
                (ack_status, ack_resolution, pr_number, pr_url, ack_note, now, key),
            )
            row = conn.execute("SELECT * FROM intake_items WHERE key = ?", (key,)).fetchone()
        return _intake_item_from_row(row) if row is not None else None

    def mark_intake_acked(self, key: str, *, final_state: IntakeState) -> None:
        now = _utcnow()
        with self._txn() as conn:
            conn.execute(
                "UPDATE intake_items SET state = ?, updated_at = ? WHERE key = ?",
                (final_state, now, key),
            )

    def list_active_intake_items(self, repo: str | None = None) -> list[IntakeItemRow]:
        with self._lock:
            if repo is None:
                rows = self._conn.execute(
                    "SELECT * FROM intake_items WHERE state IN ('queued','running') ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM intake_items
                    WHERE repo = ? COLLATE NOCASE AND state IN ('queued','running')
                    ORDER BY created_at ASC
                    """,
                    (repo,),
                ).fetchall()
        return [_intake_item_from_row(r) for r in rows]

    def list_pending_ack_intake_items(self, repo: str | None = None) -> list[IntakeItemRow]:
        with self._lock:
            if repo is None:
                rows = self._conn.execute(
                    "SELECT * FROM intake_items WHERE state = 'pending_ack' ORDER BY updated_at ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM intake_items
                    WHERE repo = ? COLLATE NOCASE AND state = 'pending_ack'
                    ORDER BY updated_at ASC
                    """,
                    (repo,),
                ).fetchall()
        return [_intake_item_from_row(r) for r in rows]

    def count_active_intake_items(self, repo: str) -> int:
        """Items of `repo` claimed from a backend and not finished; pushed digests hold no claim."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM intake_items
                WHERE repo = ? COLLATE NOCASE AND state IN ('queued','running') AND claim_id != ''
                """,
                (repo,),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def list_intake_items(
        self,
        *,
        limit: int = 200,
        repo: str | None = None,
        kind: str | None = None,
        state: str | None = None,
    ) -> list[IntakeItemRow]:
        """List recent intake rows, newest updated first."""
        clauses: list[str] = []
        params: list[Any] = []
        if repo:
            clauses.append("repo = ? COLLATE NOCASE")
            params.append(repo)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if state:
            if state == "active":
                clauses.append("state IN ('queued', 'running')")
            else:
                clauses.append("state = ?")
                params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM intake_items {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [_intake_item_from_row(r) for r in rows]

    def intake_summary_counts(self, repo: str | None = None) -> dict[str, int]:
        """Aggregate counts across intake states for the Intake console page."""
        where = "WHERE repo = ? COLLATE NOCASE" if repo else ""
        params: tuple[Any, ...] = (repo,) if repo else ()
        with self._lock:
            by_state = dict(
                self._conn.execute(
                    f"SELECT state, COUNT(*) FROM intake_items {where} GROUP BY state",
                    params,
                ).fetchall()
            )
            pr_where = (
                f"{where} AND pr_url IS NOT NULL AND pr_url != ''"
                if where
                else "WHERE pr_url IS NOT NULL AND pr_url != ''"
            )
            prs_opened = self._conn.execute(
                f"SELECT COUNT(*) FROM intake_items {pr_where}",
                params,
            ).fetchone()[0]
        queued = int(by_state.get("queued", 0))
        running = int(by_state.get("running", 0))
        return {
            "active": queued + running,
            "queued": queued,
            "running": running,
            "pending_ack": int(by_state.get("pending_ack", 0)),
            "done": int(by_state.get("done", 0)),
            "dismissed": int(by_state.get("dismissed", 0)),
            "released": int(by_state.get("released", 0)),
            "prs_opened": int(prs_opened),
        }

    # ------------------------------------------------------------------
    # Console-managed intake configuration overrides
    # ------------------------------------------------------------------

    def get_intake_config(self, repo: str) -> IntakeConfigRow | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM intake_configs WHERE repo = ? COLLATE NOCASE",
                (repo.lower(),),
            ).fetchone()
        return _intake_config_from_row(row) if row is not None else None

    def list_intake_configs(self) -> list[IntakeConfigRow]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM intake_configs ORDER BY repo ASC").fetchall()
        return [_intake_config_from_row(r) for r in rows]

    def upsert_intake_config(
        self,
        *,
        repo: str,
        enabled: bool,
        base_url: str | None,
        token: str | None,
        keep_existing_token: bool = False,
        kinds: tuple[str, ...],
        poll_interval_seconds: float,
        heartbeat_interval_seconds: float,
        lease_seconds: int,
        max_inflight: int,
        draft_pr: bool,
    ) -> IntakeConfigRow:
        """Persist a per-repo intake configuration override from the Setup console."""
        repo_norm = repo.lower()
        now = _utcnow()
        kinds_json = json.dumps(list(dict.fromkeys(k for k in kinds if k in ("crash", "performance"))))
        with self._txn() as conn:
            existing = conn.execute(
                "SELECT token FROM intake_configs WHERE repo = ?",
                (repo_norm,),
            ).fetchone()
            stored_token = (existing["token"] if existing is not None else None) if keep_existing_token else token
            conn.execute(
                """
                INSERT INTO intake_configs (
                  repo, enabled, base_url, token, kinds_json,
                  poll_interval_seconds, heartbeat_interval_seconds,
                  lease_seconds, max_inflight, draft_pr, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET
                  enabled = excluded.enabled,
                  base_url = excluded.base_url,
                  token = excluded.token,
                  kinds_json = excluded.kinds_json,
                  poll_interval_seconds = excluded.poll_interval_seconds,
                  heartbeat_interval_seconds = excluded.heartbeat_interval_seconds,
                  lease_seconds = excluded.lease_seconds,
                  max_inflight = excluded.max_inflight,
                  draft_pr = excluded.draft_pr,
                  updated_at = excluded.updated_at
                """,
                (
                    repo_norm,
                    1 if enabled else 0,
                    base_url,
                    stored_token,
                    kinds_json,
                    float(poll_interval_seconds),
                    float(heartbeat_interval_seconds),
                    int(lease_seconds),
                    int(max_inflight),
                    1 if draft_pr else 0,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM intake_configs WHERE repo = ?", (repo_norm,)).fetchone()
        self._restrict_file_permissions()
        assert row is not None
        config = _intake_config_from_row(row)
        self.redactor.add(_intake_secrets(config))
        return config

    def delete_intake_config(self, repo: str) -> bool:
        with self._txn() as conn:
            cur = conn.execute("DELETE FROM intake_configs WHERE repo = ? COLLATE NOCASE", (repo.lower(),))
            return cur.rowcount > 0


def _normalize_note_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    return cleaned


def _normalize_note_paths(paths: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = _normalize_note_path(str(raw))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


def _normalize_note_symbols(symbols: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        norm = str(raw).strip()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


def _note_dir_bucket(path: str) -> str:
    stripped = path.rstrip("/")
    if "/" not in stripped:
        return "."
    return stripped if path.endswith("/") else stripped.rsplit("/", 1)[0]


def _path_match_score(note_paths: tuple[str, ...], query_paths: tuple[str, ...]) -> float:
    """Return >0 specificity score when `note_paths` overlap `query_paths`, else 0.0."""
    best = 0.0
    matched = 0
    for np in note_paths:
        np_is_dir = np.endswith("/")
        np_clean = np.rstrip("/")
        for qp in query_paths:
            qp_is_dir = qp.endswith("/")
            qp_clean = qp.rstrip("/")
            score = 0.0
            if np_clean == qp_clean:
                score = 3.0 + min(len(np_clean), 500) / 1000.0
            elif np_is_dir and qp_clean.startswith(np_clean + "/"):
                score = 2.0 + min(len(np_clean), 500) / 1000.0
            elif not np_is_dir and qp_clean.startswith(np_clean + "/"):
                score = 2.0 + min(len(np_clean), 500) / 1000.0
            elif qp_is_dir and np_clean.startswith(qp_clean + "/"):
                score = 1.5 + min(len(qp_clean), 500) / 1000.0
            if score > 0.0:
                matched += 1
                if score > best:
                    best = score
    return best + (0.05 * min(matched - 1, 5) if matched > 1 else 0.0)


def _repo_note_from_row(row: sqlite3.Row) -> RepoNoteRow:
    try:
        paths = tuple(str(x) for x in json.loads(row["paths_json"]))
    except (ValueError, TypeError):
        paths = ()
    try:
        symbols = tuple(str(x) for x in json.loads(row["symbols_json"]))
    except (ValueError, TypeError):
        symbols = ()
    try:
        related_prs = tuple(int(x) for x in json.loads(row["related_prs_json"]))
    except (ValueError, TypeError):
        related_prs = ()
    return RepoNoteRow(
        id=int(row["id"]),
        repo=str(row["repo"]),
        kind=row["kind"],
        status=row["status"],
        title=str(row["title"]),
        body=str(row["body"]),
        paths=paths,
        symbols=symbols,
        origin_kind=str(row["origin_kind"]),
        fix_sha=str(row["fix_sha"]) if row["fix_sha"] else None,
        culprit_sha=str(row["culprit_sha"]) if row["culprit_sha"] else None,
        related_prs=related_prs,
        reinforcements=int(row["reinforcements"]),
        hits=int(row["hits"]),
        superseded_by=int(row["superseded_by"]) if row["superseded_by"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _retro_run_from_row(row: sqlite3.Row) -> RetroRunRow:
    return RetroRunRow(
        repo=str(row["repo"]),
        fix_sha=str(row["fix_sha"]),
        fix_subject=str(row["fix_subject"]),
        culprit_sha=str(row["culprit_sha"]) if row["culprit_sha"] else None,
        culprit_subject=str(row["culprit_subject"]) if row["culprit_subject"] else None,
        culprit_author=str(row["culprit_author"]) if row["culprit_author"] else None,
        trigger_reason=str(row["trigger_reason"]),
        origin_kind=str(row["origin_kind"]),
        recorded_note_id=int(row["recorded_note_id"]) if row["recorded_note_id"] is not None else None,
        summary=str(row["summary"]) if row["summary"] is not None else None,
        created_at=str(row["created_at"]),
    )


def _index_entry_from_row(row: sqlite3.Row) -> IssueIndexEntry:
    try:
        labels = tuple(str(x) for x in json.loads(row["labels_json"]))
    except (ValueError, TypeError):
        labels = ()
    return IssueIndexEntry(
        repo=str(row["repo"]),
        number=int(row["number"]),
        is_pull_request=bool(row["is_pr"]),
        title=str(row["title"]),
        body=str(row["body"]),
        state=str(row["state"]),
        state_reason=str(row["state_reason"]),
        merged_at=str(row["merged_at"]),
        author=str(row["author"]),
        labels=labels,
        comments=int(row["comments"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        html_url=str(row["html_url"]),
    )


_DB_SINGLETON: Database | None = None
_DB_LOCK = threading.Lock()


def get_database(path: Path) -> Database:
    global _DB_SINGLETON
    with _DB_LOCK:
        if _DB_SINGLETON is None or _DB_SINGLETON.path != path:
            if _DB_SINGLETON is not None:
                _DB_SINGLETON.close()
            _DB_SINGLETON = Database(path)
        return _DB_SINGLETON


def close_database() -> None:
    global _DB_SINGLETON
    with _DB_LOCK:
        if _DB_SINGLETON is not None:
            _DB_SINGLETON.close()
            _DB_SINGLETON = None
