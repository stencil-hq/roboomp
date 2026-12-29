"""Pull-based intake client and background poller (RFC 001).

Polls operator-configured opaque base URLs (read from `intake.url_env`) with
scoped bearer tokens (read from `intake.token_env`) to claim crash diagnostics
and performance profiles, download & sanitize Chrome traces, renew leases while
work is queued/running, and durably acknowledge outcomes (`done`, `dismissed`,
or `release`) back to the backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from robomp.config import Settings
from robomp.db import Database, IntakeItemRow
from robomp.repo_config import IntakeKind
from robomp.sandbox import redact_credentials
from robomp.trace_summary import (
    filter_system,
    sanitize_and_summarize_trace,
    scrub_text,
)

log = logging.getLogger(__name__)

_HTTP_TIMEOUT = 30.0
_TRACE_DOWNLOAD_TIMEOUT = 120.0
_MAX_TRACE_DOWNLOAD_BYTES = 48 << 20
_DEFAULT_POLL_TICK_CAP = 30.0


# Reserved by RFC 001 for reachability probes: well-formed, never assigned to an item.
_PROBE_CRASH_KEY = "0" * 64


class IntakeClientError(RuntimeError):
    """Non-2xx or transport error talking to an intake endpoint."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = redact_credentials(message)
        super().__init__(f"intake HTTP {status}: {self.message}")


@dataclass(slots=True, frozen=True)
class ResolvedIntakeRuntime:
    """Effective runtime intake configuration for a repository (UI override > config/env)."""

    repo: str
    enabled: bool
    base_url: str | None
    token: str | None
    url_source: Literal["ui", "env", "none"]
    token_source: Literal["ui", "env", "none"]
    config_source: Literal["ui", "config"]
    url_env: str
    token_env: str
    kinds: tuple[IntakeKind, ...]
    poll_interval_seconds: float
    heartbeat_interval_seconds: float
    lease_seconds: int
    max_inflight: int
    draft_pr: bool
    task_timeout_seconds: float | None
    models: tuple[str, ...]
    updated_at: str | None = None


@dataclass(slots=True, frozen=True)
class IntakeProbeResult:
    """Outcome of a non-mutating intake connectivity and bearer auth probe."""

    ok: bool
    status: int | None
    detail: str


@dataclass(slots=True, frozen=True)
class RepoPollStatus:
    """In-memory runtime status tracked per repo by IntakePoller."""

    last_poll_at: str | None = None
    last_error: str | None = None
    last_claimed: int = 0


def normalize_intake_url(raw: str | None) -> str | None:
    """Validate and normalize an operator-supplied intake base URL (http/https only, no trailing slash)."""
    if raw is None:
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be a valid http:// or https:// URL")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not contain embedded credentials; use the bearer token field")
    return cleaned


def resolve_intake_runtime(settings: Settings, db: Database, repo: str) -> ResolvedIntakeRuntime:
    """Resolve effective intake settings for `repo`: console DB override wins over `robomp.toml` + env."""
    cfg = settings.for_repo(repo).intake
    env_url = settings.intake_base_url_for_repo(repo)
    env_token = settings.intake_token_for_repo(repo)
    row = db.get_intake_config(repo)

    if row is None:
        return ResolvedIntakeRuntime(
            repo=repo,
            enabled=cfg.enabled,
            base_url=env_url,
            token=env_token,
            url_source="env" if env_url else "none",
            token_source="env" if env_token else "none",
            config_source="config",
            url_env=cfg.url_env,
            token_env=cfg.token_env,
            kinds=cfg.kinds,
            poll_interval_seconds=cfg.poll_interval_seconds,
            heartbeat_interval_seconds=cfg.heartbeat_interval_seconds,
            lease_seconds=cfg.lease_seconds,
            max_inflight=cfg.max_inflight,
            draft_pr=cfg.draft_pr,
            task_timeout_seconds=cfg.task_timeout_seconds,
            models=cfg.models,
            updated_at=None,
        )

    base_url = row.base_url or env_url
    url_source: Literal["ui", "env", "none"] = "ui" if row.base_url else ("env" if env_url else "none")
    # The env token belongs to the env URL: a URL typed into the console never receives it.
    if base_url != env_url:
        env_token = None
    token = row.token or env_token
    token_source: Literal["ui", "env", "none"] = "ui" if row.token else ("env" if env_token else "none")
    kinds = tuple(k for k in row.kinds if k in ("crash", "performance")) or ("crash", "performance")
    return ResolvedIntakeRuntime(
        repo=repo,
        enabled=row.enabled,
        base_url=base_url,
        token=token,
        url_source=url_source,
        token_source=token_source,
        config_source="ui",
        url_env=cfg.url_env,
        token_env=cfg.token_env,
        kinds=kinds,  # type: ignore[arg-type]
        poll_interval_seconds=row.poll_interval_seconds,
        heartbeat_interval_seconds=row.heartbeat_interval_seconds,
        lease_seconds=row.lease_seconds,
        max_inflight=row.max_inflight,
        draft_pr=row.draft_pr,
        task_timeout_seconds=cfg.task_timeout_seconds,
        models=cfg.models,
        updated_at=row.updated_at,
    )


@dataclass(slots=True, frozen=True)
class ClaimedIntakeItem:
    """One claimed, scrubbed diagnostic item returned by `POST {base_url}/claim`."""

    kind: str
    item_key: str
    claim_id: str
    lease_until: int
    version: str
    target: str
    commit: str
    channel: str
    process: str
    system: dict[str, str]
    log: str
    crash: dict[str, Any] | None = None
    performance: dict[str, Any] | None = None


def intake_host(base_url: str | None) -> str | None:
    """Hostname portion of `base_url` (used as a dynamic forbidden PR leak token)."""
    if not base_url:
        return None
    parsed = urlparse(base_url)
    return parsed.hostname


def public_forbidden_tokens(item: IntakeItemRow, base_url: str | None) -> tuple[str, ...]:
    """Strings that public text about `item` must not contain: its backend identifiers and the backend's host."""
    return tuple(token for token in (item.item_key, item.claim_id, intake_host(base_url)) if token)


def intake_staging_dir(workspace_root: Path, workspace_id: str) -> Path:
    """Orchestrator-only staging directory holding sanitized trace/log files before slot copy."""
    return workspace_root / "_intake" / workspace_id


def cleanup_intake_staging(workspace_root: Path, workspace_id: str) -> None:
    """Remove any leftover staging directory for `workspace_id`."""
    path = intake_staging_dir(workspace_root, workspace_id)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _sanitize_claimed_item(raw: Mapping[str, Any]) -> ClaimedIntakeItem | None:
    """Validate and defense-in-depth scrub one item from `POST {base_url}/claim`."""
    kind = str(raw.get("kind") or "").strip()
    if kind not in ("crash", "performance"):
        return None
    item_key = str(raw.get("key") or "").strip()
    claim_id = str(raw.get("claim_id") or "").strip()
    if not item_key or not claim_id:
        return None
    try:
        lease_until = int(raw.get("lease_until") or 0)
    except (TypeError, ValueError):
        lease_until = 0

    version = scrub_text(str(raw.get("version") or "")).strip()[:64]
    target = scrub_text(str(raw.get("target") or "")).strip()[:64]
    commit = scrub_text(str(raw.get("commit") or "")).strip()[:64]
    channel = scrub_text(str(raw.get("channel") or "")).strip()[:64]
    process = scrub_text(str(raw.get("process") or "")).strip()[:64]
    system = filter_system(raw.get("system") if isinstance(raw.get("system"), Mapping) else None)
    log_text = scrub_text(str(raw.get("log") or ""))

    crash_data: dict[str, Any] | None = None
    perf_data: dict[str, Any] | None = None
    if kind == "crash":
        raw_crash = raw.get("crash")
        if not isinstance(raw_crash, Mapping):
            return None
        sym = raw_crash.get("symbolication")
        clean_sym: dict[str, Any] = {}
        if isinstance(sym, Mapping):
            clean_sym["state"] = str(sym.get("state") or "none")
            clean_sym["debug_file"] = scrub_text(str(sym.get("debug_file") or ""))
            raw_sym_frames = sym.get("frames")
            if isinstance(raw_sym_frames, list):
                cleaned_frames: list[Any] = []
                for frame in raw_sym_frames[:64]:
                    if isinstance(frame, list):
                        cleaned_frames.append(
                            [
                                {
                                    "function": scrub_text(str(s.get("function") or "")),
                                    "file": scrub_text(str(s.get("file") or "")),
                                    "line": s.get("line"),
                                    "column": s.get("column"),
                                    "kind": str(s.get("kind") or ""),
                                    "crate": scrub_text(str(s.get("crate") or "")),
                                }
                                for s in frame
                                if isinstance(s, Mapping)
                            ]
                        )
                    else:
                        cleaned_frames.append(None)
                clean_sym["frames"] = cleaned_frames
            raw_analysis = sym.get("analysis")
            if isinstance(raw_analysis, Mapping):
                clean_analysis: dict[str, Any] = {
                    "summary": scrub_text(str(raw_analysis.get("summary") or "")),
                    "in_image": raw_analysis.get("in_image", 0),
                    "resolved": raw_analysis.get("resolved", 0),
                    "crates": [scrub_text(str(c)) for c in (raw_analysis.get("crates") or []) if isinstance(c, str)],
                }
                culprit = raw_analysis.get("culprit")
                if isinstance(culprit, Mapping):
                    clean_analysis["culprit"] = {
                        "function": scrub_text(str(culprit.get("function") or "")),
                        "file": scrub_text(str(culprit.get("file") or "")),
                        "line": culprit.get("line"),
                        "column": culprit.get("column"),
                        "kind": str(culprit.get("kind") or ""),
                        "crate": scrub_text(str(culprit.get("crate") or "")),
                    }
                clean_sym["analysis"] = clean_analysis
        crash_data = {
            "thread": scrub_text(str(raw_crash.get("thread") or ""))[:128],
            "message": scrub_text(str(raw_crash.get("message") or ""))[:4096],
            "location": scrub_text(str(raw_crash.get("location") or ""))[:512],
            "frames": [str(f) for f in (raw_crash.get("frames") or [])[:64] if isinstance(f, str)],
            "symbolication": clean_sym,
        }
    else:
        raw_perf = raw.get("performance")
        if not isinstance(raw_perf, Mapping):
            return None
        try:
            trace_ms = int(raw_perf.get("trace_ms") or 0)
            trace_bytes = int(raw_perf.get("trace_bytes") or 0)
        except (TypeError, ValueError):
            trace_ms, trace_bytes = 0, 0
        perf_data = {"trace_ms": max(0, trace_ms), "trace_bytes": max(0, trace_bytes)}

    return ClaimedIntakeItem(
        kind=kind,
        item_key=item_key,
        claim_id=claim_id,
        lease_until=lease_until,
        version=version,
        target=target,
        commit=commit,
        channel=channel,
        process=process,
        system=system,
        log=log_text,
        crash=crash_data,
        performance=perf_data,
    )


class IntakeClient:
    """Async HTTP client implementing RFC 001 against an opaque `{base_url}`."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }

    def _client(self, *, timeout: float = _HTTP_TIMEOUT) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=self._transport,
        )

    async def claim(
        self,
        *,
        kinds: Sequence[str],
        limit: int,
        lease_seconds: int,
    ) -> list[ClaimedIntakeItem]:
        """Lease up to `limit` ready items from `POST {base_url}/claim`."""
        payload = {
            "kinds": list(kinds),
            "limit": int(limit),
            "lease_seconds": int(lease_seconds),
        }
        async with self._client() as client:
            resp = await client.post(f"{self.base_url}/claim", json=payload, headers=self._headers())
        if resp.status_code != 200:
            raise IntakeClientError(resp.status_code, resp.text[:400])
        data = resp.json()
        raw_items = data.get("items") if isinstance(data, Mapping) else None
        if not isinstance(raw_items, list):
            return []
        out: list[ClaimedIntakeItem] = []
        for entry in raw_items:
            if isinstance(entry, Mapping):
                item = _sanitize_claimed_item(entry)
                if item is not None:
                    out.append(item)
        return out

    async def download_trace(self, item_key: str) -> bytes:
        """Download sanitized gzipped Chrome trace from `GET {base_url}/items/performance/{key}/trace.json.gz`."""
        url = f"{self.base_url}/items/performance/{item_key}/trace.json.gz"
        async with self._client(timeout=_TRACE_DOWNLOAD_TIMEOUT) as client:
            async with client.stream("GET", url, headers={"Authorization": f"Bearer {self._token}"}) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")[:400]
                    raise IntakeClientError(resp.status_code, body)
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > _MAX_TRACE_DOWNLOAD_BYTES:
                        raise IntakeClientError(413, "trace attachment exceeds download cap")
                    chunks.append(chunk)
                return b"".join(chunks)

    async def heartbeat(self, *, kind: str, item_key: str, claim_id: str, lease_seconds: int) -> int:
        """Renew an active lease via `POST {base_url}/items/{kind}/{key}/heartbeat`."""
        url = f"{self.base_url}/items/{kind}/{item_key}/heartbeat"
        payload = {"claim_id": claim_id, "lease_seconds": int(lease_seconds)}
        async with self._client() as client:
            resp = await client.post(url, json=payload, headers=self._headers())
        if resp.status_code != 200:
            raise IntakeClientError(resp.status_code, resp.text[:400])
        data = resp.json()
        return int(data.get("lease_until") or 0) if isinstance(data, Mapping) else 0

    async def complete(
        self,
        *,
        kind: str,
        item_key: str,
        claim_id: str,
        status: str,
        resolution: str,
        pr_url: str = "",
        note: str = "",
    ) -> None:
        """Mark an item `done` or `dismissed` via `POST {base_url}/items/{kind}/{key}/complete`."""
        url = f"{self.base_url}/items/{kind}/{item_key}/complete"
        payload = {
            "claim_id": claim_id,
            "status": status,
            "resolution": resolution,
            "pr_url": pr_url,
            "note": note,
        }
        async with self._client() as client:
            resp = await client.post(url, json=payload, headers=self._headers())
        if resp.status_code != 200:
            raise IntakeClientError(resp.status_code, resp.text[:400])

    async def release(
        self,
        *,
        kind: str,
        item_key: str,
        claim_id: str,
        retry_after_seconds: int = 300,
        note: str = "",
    ) -> None:
        """Return a claimed item to pending with backoff via `POST {base_url}/items/{kind}/{key}/release`."""
        url = f"{self.base_url}/items/{kind}/{item_key}/release"
        payload = {
            "claim_id": claim_id,
            "retry_after_seconds": int(retry_after_seconds),
            "note": note,
        }
        async with self._client() as client:
            resp = await client.post(url, json=payload, headers=self._headers())
        if resp.status_code != 200:
            raise IntakeClientError(resp.status_code, resp.text[:400])

    async def probe(self) -> IntakeProbeResult:
        """Non-mutating auth and reachability check via a heartbeat for the reserved all-zero crash key.

        No item has that key, so a backend that accepts the token answers 409
        `claim_lost` without claiming or changing anything.
        """
        url = f"{self.base_url}/items/crash/{_PROBE_CRASH_KEY}/heartbeat"
        payload = {"claim_id": "0" * 32, "lease_seconds": 60}
        try:
            async with self._client(timeout=15.0) as client:
                resp = await client.post(url, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            return IntakeProbeResult(ok=False, status=None, detail=f"connection failed: {redact_credentials(str(exc))}")
        if resp.status_code == 409:
            return IntakeProbeResult(ok=True, status=409, detail="Connected and authenticated (no items claimed).")
        if resp.status_code == 200:
            return IntakeProbeResult(ok=True, status=200, detail="Connected and authenticated.")
        if resp.status_code == 401:
            return IntakeProbeResult(
                ok=False, status=401, detail="Unauthorized: bearer token was rejected by this endpoint."
            )
        if resp.status_code == 404:
            return IntakeProbeResult(
                ok=False,
                status=404,
                detail="Endpoint returned 404: check the base URL or enable intake for this scope on the backend.",
            )
        if resp.status_code == 429:
            return IntakeProbeResult(ok=False, status=429, detail="Rate limited (429) by the intake backend.")
        if resp.status_code == 503:
            return IntakeProbeResult(ok=False, status=503, detail="Backend store temporarily unavailable (503).")
        return IntakeProbeResult(
            ok=False, status=resp.status_code, detail=f"Unexpected HTTP {resp.status_code} from intake endpoint."
        )


def _client_for_repo(
    settings: Settings,
    db: Database,
    repo: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> IntakeClient | None:
    runtime = resolve_intake_runtime(settings, db, repo)
    if not runtime.base_url or not runtime.token:
        return None
    return IntakeClient(base_url=runtime.base_url, token=runtime.token, transport=transport)


async def try_ack_intake_item(
    *,
    settings: Settings,
    db: Database,
    item: IntakeItemRow,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Attempt to deliver one `pending_ack` intake item to its intake endpoint.

    Returns True when the item reached a terminal local state (`done`, `dismissed`,
    or `released`); False when it remains `pending_ack` for later retry.
    """
    ack_status = item.ack_status or "dismissed"
    if not item.claim_id:
        # Pushed to robomp (RFC 002): no backend waits for the outcome.
        db.mark_intake_acked(
            item.key,
            final_state="done" if ack_status == "done" else ("released" if ack_status == "release" else "dismissed"),
        )
        return True
    client = _client_for_repo(settings, db, item.repo, transport=transport)
    if client is None:
        return False
    try:
        if ack_status == "release":
            await client.release(
                kind=item.kind,
                item_key=item.item_key,
                claim_id=item.claim_id,
                retry_after_seconds=300,
                note=item.ack_note or "",
            )
            db.mark_intake_acked(item.key, final_state="released")
            return True
        await client.complete(
            kind=item.kind,
            item_key=item.item_key,
            claim_id=item.claim_id,
            status=ack_status,
            resolution=item.ack_resolution or "not_actionable",
            pr_url=item.pr_url or "",
            note=item.ack_note or "",
        )
        final_state = "done" if ack_status == "done" else "dismissed"
        db.mark_intake_acked(item.key, final_state=final_state)
        return True
    except IntakeClientError as exc:
        if exc.status in (404, 409):
            # Item vanished or claim moved on; stop retrying forever.
            log.warning(
                "intake ack terminal rejection",
                extra={"repo": item.repo, "kind": item.kind, "status": exc.status},
            )
            final_state = "done" if ack_status == "done" else ("released" if ack_status == "release" else "dismissed")
            db.mark_intake_acked(item.key, final_state=final_state)
            return True
        log.warning(
            "intake ack failed; will retry",
            extra={"repo": item.repo, "kind": item.kind, "status": exc.status},
        )
        return False
    except httpx.HTTPError as exc:
        log.warning(
            "intake ack transport error; will retry",
            extra={"repo": item.repo, "kind": item.kind, "err": redact_credentials(str(exc))},
        )
        return False


def _write_private_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(content)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


class IntakePoller:
    """Periodic pull loop claiming, heartbeating, and acknowledging intake items."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._transport = transport
        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._last_poll: dict[str, float] = {}
        self._last_heartbeat: dict[str, float] = {}
        self._repo_status: dict[str, RepoPollStatus] = {}
        self._warned_missing_env: set[str] = set()

    @property
    def enabled(self) -> bool:
        return any(
            resolve_intake_runtime(self._settings, self._db, repo).enabled for repo in self._settings.repo_allowlist
        )

    def repo_status(self, repo: str) -> RepoPollStatus:
        """Latest in-memory poll timestamp and error status for `repo`."""
        return self._repo_status.get(repo.lower(), RepoPollStatus())

    def wake(self, repo: str | None = None) -> None:
        """Wake the background poller immediately (e.g. after Setup saves a config)."""
        if repo:
            self._last_poll.pop(repo.lower(), None)
            self._last_poll.pop(repo, None)
            self._warned_missing_env.discard(repo)
        else:
            self._last_poll.clear()
            self._warned_missing_env.clear()
        if self._wake_event is not None:
            self._wake_event.set()

    async def poll_now(self, repo: str | None = None) -> int:
        """Force an immediate poll pass (optionally restricted to one repo)."""
        self.wake(repo)
        return await self.tick(only_repo=repo)

    async def start(self) -> None:
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="intake-poller")
        log.info("intake poller started", extra={"enabled": self.enabled})

    async def stop(self) -> None:
        if self._task is None:
            return
        assert self._stop_event is not None
        self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        finally:
            self._task = None
            self._stop_event = None
            self._wake_event = None

    async def _run(self) -> None:
        assert self._stop_event is not None
        assert self._wake_event is not None
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("intake poller tick failed")
            wait_s = self._next_tick_seconds()
            stop_task = asyncio.create_task(self._stop_event.wait())
            wake_task = asyncio.create_task(self._wake_event.wait())
            try:
                _, pending = await asyncio.wait(
                    {stop_task, wake_task},
                    timeout=wait_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
            except asyncio.CancelledError:
                stop_task.cancel()
                wake_task.cancel()
                raise

    def _next_tick_seconds(self) -> float:
        intervals: list[float] = [_DEFAULT_POLL_TICK_CAP]
        for repo in self._settings.repo_allowlist:
            cfg = resolve_intake_runtime(self._settings, self._db, repo)
            if cfg.enabled:
                intervals.append(min(cfg.poll_interval_seconds, cfg.heartbeat_interval_seconds))
        return max(1.0, min(intervals))

    async def tick(self, *, only_repo: str | None = None) -> int:
        """Run one pass: flush pending acks, renew active leases, and claim new work.

        Returns the number of newly queued intake events.
        """
        async with self._poll_lock:
            await self._flush_pending_acks()
            await self._heartbeat_active_items()
            return await self._poll_enabled_repos(only_repo=only_repo)

    async def _flush_pending_acks(self) -> None:
        for item in self._db.list_pending_ack_intake_items():
            await try_ack_intake_item(
                settings=self._settings,
                db=self._db,
                item=item,
                transport=self._transport,
            )

    async def _heartbeat_active_items(self) -> None:
        now = time.monotonic()
        now_unix = int(time.time())
        for item in self._db.list_active_intake_items():
            if not item.claim_id:
                continue
            cfg = resolve_intake_runtime(self._settings, self._db, item.repo)
            last = self._last_heartbeat.get(item.key, 0.0)
            remaining = item.lease_until - now_unix
            if remaining > cfg.lease_seconds // 2 and (now - last) < cfg.heartbeat_interval_seconds:
                continue
            client = _client_for_repo(self._settings, self._db, item.repo, transport=self._transport)
            if client is None:
                continue
            try:
                new_lease = await client.heartbeat(
                    kind=item.kind,
                    item_key=item.item_key,
                    claim_id=item.claim_id,
                    lease_seconds=cfg.lease_seconds,
                )
                self._db.update_intake_lease(item.key, new_lease)
                self._last_heartbeat[item.key] = now
            except IntakeClientError as exc:
                log.warning(
                    "intake heartbeat failed",
                    extra={"repo": item.repo, "kind": item.kind, "status": exc.status},
                )
            except httpx.HTTPError as exc:
                log.warning(
                    "intake heartbeat transport error",
                    extra={"repo": item.repo, "kind": item.kind, "err": redact_credentials(str(exc))},
                )

    async def _poll_enabled_repos(self, *, only_repo: str | None = None) -> int:
        queued = 0
        now = time.monotonic()
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        target = only_repo.lower() if only_repo else None
        for repo in sorted(self._settings.repo_allowlist):
            if target is not None and repo.lower() != target:
                continue
            cfg = resolve_intake_runtime(self._settings, self._db, repo)
            if not cfg.enabled:
                continue
            last = self._last_poll.get(repo.lower(), 0.0)
            if target is None and last > 0.0 and (now - last) < cfg.poll_interval_seconds:
                continue
            active = self._db.count_active_intake_items(repo)
            capacity = max(0, cfg.max_inflight - active)
            if capacity <= 0:
                continue
            client = _client_for_repo(self._settings, self._db, repo, transport=self._transport)
            if client is None:
                if repo not in self._warned_missing_env:
                    self._warned_missing_env.add(repo)
                    log.warning(
                        "intake enabled for repo but url/token are unset",
                        extra={"repo": repo, "url_env": cfg.url_env, "token_env": cfg.token_env},
                    )
                self._repo_status[repo.lower()] = RepoPollStatus(
                    last_poll_at=now_iso,
                    last_error="Missing intake base URL or bearer token",
                    last_claimed=0,
                )
                continue
            self._last_poll[repo.lower()] = now
            try:
                items = await client.claim(
                    kinds=cfg.kinds,
                    limit=capacity,
                    lease_seconds=cfg.lease_seconds,
                )
            except (IntakeClientError, httpx.HTTPError) as exc:
                err = redact_credentials(str(exc))
                log.warning(
                    "intake claim failed",
                    extra={"repo": repo, "err": err},
                )
                self._repo_status[repo.lower()] = RepoPollStatus(
                    last_poll_at=now_iso,
                    last_error=err[:240],
                    last_claimed=0,
                )
                continue
            repo_queued = 0
            for item in items:
                if await self._enqueue_claimed(repo, item, client):
                    repo_queued += 1
                    queued += 1
            self._repo_status[repo.lower()] = RepoPollStatus(
                last_poll_at=now_iso,
                last_error=None,
                last_claimed=repo_queued,
            )
        return queued

    async def _enqueue_claimed(
        self,
        repo: str,
        item: ClaimedIntakeItem,
        client: IntakeClient,
    ) -> bool:
        """Stage sanitized artifacts and record a durable local event for `item`."""
        # Opaque workspace suffix derived from a hash so raw server item keys
        # never appear in workspace directories, branches, prompts, or PRs.
        opaque = hashlib.sha256(f"{repo}:{item.kind}:{item.item_key}".encode()).hexdigest()[:10]
        workspace_id = f"diag-{opaque}"
        intake_key = f"{repo}#intake:{item.kind}:{opaque}"
        delivery_id = f"intake:{item.kind}:{uuid.uuid4().hex[:16]}"
        stage_dir = intake_staging_dir(self._settings.workspace_root, workspace_id)

        profile_summary = ""
        has_trace = False
        if item.kind == "performance":
            try:
                gz_bytes = await client.download_trace(item.item_key)
                sanitized_bytes, profile_summary = await asyncio.to_thread(sanitize_and_summarize_trace, gz_bytes)
                await asyncio.to_thread(_write_private_file, stage_dir / "profile_trace.json", sanitized_bytes)
                await asyncio.to_thread(
                    _write_private_file, stage_dir / "profile_summary.md", profile_summary.encode("utf-8")
                )
                has_trace = True
            except Exception as exc:
                log.warning(
                    "intake trace download/sanitize failed; dismissing item",
                    extra={"repo": repo, "kind": item.kind, "err": redact_credentials(str(exc))},
                )
                cleanup_intake_staging(self._settings.workspace_root, workspace_id)
                try:
                    if isinstance(exc, IntakeClientError) and exc.status in (404, 422):
                        await client.complete(
                            kind=item.kind,
                            item_key=item.item_key,
                            claim_id=item.claim_id,
                            status="dismissed",
                            resolution="not_actionable",
                            note="trace unavailable or invalid",
                        )
                    else:
                        await client.release(
                            kind=item.kind,
                            item_key=item.item_key,
                            claim_id=item.claim_id,
                            retry_after_seconds=300,
                            note="trace fetch error",
                        )
                except (IntakeClientError, httpx.HTTPError):
                    pass
                return False

        has_log = bool(item.log.strip())
        if has_log:
            await asyncio.to_thread(_write_private_file, stage_dir / "diagnostic_log.txt", item.log.encode("utf-8"))

        # Event payload intentionally omits item_key, claim_id, and base_url.
        event_payload: dict[str, Any] = {
            "action": item.kind,
            "intake_key": intake_key,
            "diagnostic": {
                "kind": item.kind,
                "version": item.version,
                "target": item.target,
                "commit": item.commit,
                "channel": item.channel,
                "process": item.process,
                "system": item.system,
                "crash": item.crash,
                "performance": item.performance,
                "profile_summary": profile_summary,
                "has_trace": has_trace,
                "has_log": has_log,
            },
        }
        self._db.upsert_intake_item(
            key=intake_key,
            repo=repo,
            kind=item.kind,
            item_key=item.item_key,
            claim_id=item.claim_id,
            lease_until=item.lease_until,
            delivery_id=delivery_id,
            workspace_id=workspace_id,
            state="queued",
        )
        self._db.record_event(
            delivery_id=delivery_id,
            event_type="intake",
            repo=repo,
            issue_key=intake_key,
            payload=event_payload,
        )
        log.info(
            "intake item queued",
            extra={"repo": repo, "kind": item.kind, "delivery": delivery_id, "key": intake_key},
        )
        return True


__all__ = [
    "ClaimedIntakeItem",
    "RepoPollStatus",
    "ResolvedIntakeRuntime",
    "IntakeClient",
    "IntakeClientError",
    "IntakePoller",
    "IntakeProbeResult",
    "cleanup_intake_staging",
    "intake_host",
    "normalize_intake_url",
    "resolve_intake_runtime",
    "intake_staging_dir",
    "try_ack_intake_item",
]
