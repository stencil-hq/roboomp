"""FastAPI app: GitHub webhook receiver, operator console API and the console SPA."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from typing import Any, Protocol

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from robomp import __version__, console, github_events, issue_index, steering
from robomp.artifact_cache import ArtifactCache
from robomp.autoclose import AutocloseScheduler
from robomp.backlog import recover_missed, resend_failed
from robomp.config import Settings, get_settings
from robomp.dashboard import render_index, static_dir
from robomp.db import (
    INACTIVE_EVENT_STATES,
    Database,
    ReleaseRow,
    RepoNoteRow,
    get_database,
    iso_seconds_ago,
)
from robomp.github_backend import GitHubBackend
from robomp.github_client import GitHubClient, ReactionSubject
from robomp.issue_index import IssueIndexSync
from robomp.proxy_client import GitHubProxyClient, ProxyGitTransport
from robomp.queue import WorkerPool
from robomp.retro import RetroScheduler, RetroService
from robomp.sandbox import GitTransport, LocalGitTransport, SandboxManager
from robomp.tasks import pickup_reaction_target

log = logging.getLogger(__name__)


class _AppPool(Protocol):
    async def start(self) -> None: ...

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None: ...

    def wake(self) -> None: ...

    def acknowledge(self, repo: str, subject: ReactionSubject, subject_id: int) -> None: ...

    async def cancel_event(self, delivery_id: str) -> bool: ...


class _PoolFactory(Protocol):
    def __call__(
        self,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: GitTransport,
    ) -> _AppPool: ...


def _note_payload(row: RepoNoteRow) -> dict[str, Any]:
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


def _release_payload(row: ReleaseRow) -> dict[str, Any]:
    return {
        "key": row.key,
        "repo": row.repo,
        "tag": row.tag,
        "version": row.version,
        "state": row.state,
        "current_sha": row.current_sha,
        "last_failed_sha": row.last_failed_sha,
        "rounds": row.rounds,
        "last_error": row.last_error,
        "session_dir": row.session_dir,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _repo_full_name(payload: Mapping[str, Any]) -> str | None:
    repo = payload.get("repository")
    if isinstance(repo, Mapping):
        full_name = repo.get("full_name")
        if isinstance(full_name, str) and full_name:
            return full_name
    return None


def _delivery_headers(headers: Mapping[str, str]) -> tuple[str, str, str | None, bool, bool]:
    """Resolve delivery aliases without letting them select upstream credentials."""
    github_delivery = headers.get("x-github-delivery")
    github_event = headers.get("x-github-event")
    aliases = ("gitea", "forgejo")
    delivery_id = github_delivery or next(
        (value for alias in aliases if (value := headers.get(f"x-{alias}-delivery"))), None
    )
    if not delivery_id:
        raise HTTPException(422, "missing webhook delivery header")
    native = tuple(alias for alias in aliases if headers.get(f"x-{alias}-delivery") == delivery_id)

    # The more specific Event-Type applies only to the selected delivery.
    event = next((value for alias in native if (value := headers.get(f"x-{alias}-event-type"))), None)
    event = (
        event or github_event or next((value for alias in native if (value := headers.get(f"x-{alias}-event"))), None)
    )
    if not event:
        raise HTTPException(422, "missing webhook event header")
    signature = headers.get("x-hub-signature-256")
    if signature is None and native:
        digest = next((value for alias in native if (value := headers.get(f"x-{alias}-signature"))), "")
        signature = f"sha256={digest.lower()}" if re.fullmatch(r"[0-9a-fA-F]{64}", digest) else None
    return event, delivery_id, signature, bool(native), bool(github_delivery and github_event)


def _forge_delivery_matches(
    cfg: Settings, repo: str, payload: Mapping[str, Any], *, native: bool, github_envelope: bool
) -> bool:
    platform = cfg.platform_for_repo(repo)
    if native and not github_envelope and platform != "forgejo":
        return False
    if not cfg.forgejo_repos:
        return True
    # Header aliases are not signed. In mixed mode the body must also identify
    # the configured origin, so a same-name repo on another forge cannot route here.
    repository = payload["repository"]
    root = cfg.web_url_for_repo(repo)
    for field, suffix in (("html_url", ""), ("clone_url", ".git")):
        url = repository.get(field)
        if isinstance(url, str):
            if url.rstrip("/").lower() != f"{root}/{repo}{suffix}".lower():
                return False
            return True
    # Native hooks authenticate the minimal payloads sent by older servers.
    # A GitHub-compatible envelope without native headers needs a signed
    # origin to distinguish a Forgejo delivery from a real GitHub delivery.
    return native or platform == "github"


def _build_github_and_transport(cfg: Settings) -> tuple[GitHubBackend, GitTransport]:
    """Build the forge backend + git transport for the resolved GitHub mode.

    - `proxy`: the PAT lives only in the gh-proxy container; the orchestrator
      MUST NOT hold it and talks to the proxy over HMAC.
    - `direct`: the orchestrator holds the PAT and calls the forge itself.
    """
    if cfg.resolved_github_mode == "proxy":
        if cfg.github_token is not None or cfg.forgejo_token is not None:
            raise SystemExit(
                "roboomp orchestrator refuses to start in gh-proxy mode with GITHUB_TOKEN set in env or FORGEJO_TOKEN set. "
                "The PATs must live only in the gh-proxy container."
            )
        if cfg.gh_proxy_url is None or cfg.gh_proxy_hmac_key is None:
            raise SystemExit(
                "roboomp orchestrator in gh-proxy mode requires ROBOMP_GH_PROXY_URL and "
                "ROBOMP_GH_PROXY_HMAC_KEY (run gh-proxy in a sibling container)."
            )
        key = cfg.gh_proxy_hmac_key.get_secret_value().encode("utf-8")
        return (
            GitHubProxyClient(base_url=cfg.gh_proxy_url, hmac_key=key),
            ProxyGitTransport(base_url=cfg.gh_proxy_url, hmac_key=key),
        )
    if cfg.github_token is None:
        raise SystemExit("roboomp orchestrator in direct mode requires GITHUB_TOKEN.")
    if cfg.gh_proxy_url is not None:
        raise SystemExit(
            "roboomp orchestrator in direct mode refuses ROBOMP_GH_PROXY_URL; "
            "set ROBOMP_GITHUB_MODE=proxy and drop GITHUB_TOKEN to use gh-proxy."
        )
    log.warning(
        "direct-PAT mode active: the orchestrator holds GITHUB_TOKEN alongside agent sandboxes; "
        "run gh-proxy (ROBOMP_GITHUB_MODE=proxy) for untrusted public repos",
        extra={"forge_api_url": cfg.forge_api_url, "forge_platform": cfg.forge_platform},
    )
    token = cfg.github_token.get_secret_value()
    return (
        GitHubClient(
            token,
            base_url=cfg.forge_api_url,
            platform=cfg.forge_platform,
            webhook_secret=cfg.github_webhook_secret.get_secret_value() or None,
        ),
        LocalGitTransport(token, web_url=cfg.forge_web_url, platform=cfg.forge_platform),
    )


def _build_worker_pool(
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: GitTransport,
) -> WorkerPool:
    return WorkerPool(
        settings=settings,
        db=db,
        github=github,
        sandbox=sandbox,
        git_transport=git_transport,
    )


def _build_state(settings: Settings, pool_factory: _PoolFactory) -> dict[str, Any]:
    db = get_database(settings.sqlite_path)
    github, git_transport = _build_github_and_transport(settings)
    cache_specs = settings.all_artifact_cache_specs()
    artifact_cache: ArtifactCache | None = ArtifactCache(settings.artifact_cache_root) if cache_specs else None
    if artifact_cache is not None:
        for spec in cache_specs:
            if spec.seed_dir is None or not spec.seed_dir.is_dir():
                continue
            try:
                artifact_cache.import_image_seed(spec, spec.seed_dir)
            except Exception:
                log.warning(
                    "artifact cache seed import failed",
                    exc_info=True,
                    extra={"spec": spec.name, "seed_dir": str(spec.seed_dir)},
                )
    sandbox = SandboxManager(
        settings.workspace_root,
        transport=git_transport,
        artifact_cache=artifact_cache,
        profile_resolver=settings.for_repo,
        slot_group=settings.slot_group,
    )
    # A crash leaves the workspaces of the tasks it interrupted open.
    sandbox.close_workspaces()
    pool = pool_factory(settings, db, github, sandbox, git_transport)
    retro = RetroService(
        settings=settings,
        db=db,
        github=github,
        sandbox=sandbox,
        slot_pool=getattr(pool, "light_slot_pool", None),
    )
    if hasattr(pool, "retro"):
        pool.retro = retro
    retro_scheduler = RetroScheduler(settings=settings, service=retro)
    autoclose = AutocloseScheduler(settings=settings, db=db, github=github)

    async def catch_up(repo: str) -> None:
        await resend_failed(settings=settings, db=db, github=github, repo=repo)
        await recover_missed(settings=settings, db=db, github=github, repo=repo)

    index_sync = IssueIndexSync(settings=settings, db=db, github=github, on_synced=catch_up)
    return {
        "settings": settings,
        "db": db,
        "github": github,
        "git_transport": git_transport,
        "sandbox": sandbox,
        "artifact_cache": artifact_cache,
        "pool": pool,
        "console": console.Console(settings),
        "autoclose": autoclose,
        "issue_index_sync": index_sync,
        "retro": retro,
        "retro_scheduler": retro_scheduler,
    }


def create_app(settings: Settings | None = None, *, pool_factory: _PoolFactory = _build_worker_pool) -> FastAPI:
    """Build the FastAPI app, optionally using an injected worker-pool factory."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or get_settings()
        cfg.ensure_paths()
        app.state.bag = _build_state(cfg, pool_factory)
        app.state.bag["started_at"] = time.time()
        pool: _AppPool = app.state.bag["pool"]
        await pool.start()
        autoclose: AutocloseScheduler = app.state.bag["autoclose"]
        await autoclose.start()
        index_sync: IssueIndexSync = app.state.bag["issue_index_sync"]
        await index_sync.start()
        retro_scheduler: RetroScheduler = app.state.bag["retro_scheduler"]
        await retro_scheduler.start()
        try:
            yield
        finally:
            await retro_scheduler.stop()
            await index_sync.stop()
            await autoclose.stop()
            await pool.stop(
                drain_timeout=cfg.shutdown_drain_timeout_seconds,
                kill_timeout=cfg.shutdown_kill_timeout_seconds,
            )

    app = FastAPI(title="roboomp", version=__version__, lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> dict[str, str]:
        pool = request.app.state.bag.get("pool")
        if pool is None:
            raise HTTPException(503, "not initialized")
        return {"status": "ready"}

    @app.post("/webhook/github")
    async def webhook(request: Request) -> JSONResponse:
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        event, delivery_id, signature, native, github_envelope = _delivery_headers(request.headers)
        body = await request.body()
        secret = cfg.github_webhook_secret.get_secret_value()
        if not secret or not github_events.verify_signature(secret, body, signature):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "webhook body must be a JSON object")
        payload.pop("_robomp_directive", None)
        payload.pop("_robomp_speaker", None)

        db: Database = bag["db"]
        source = github_events.delivery_repository(event, payload)
        repo_full = _repo_full_name(source) or ""
        platform = cfg.platform_for_repo(repo_full) if repo_full else ("forgejo" if native else cfg.forge_platform)
        if cfg.allows(repo_full) and not _forge_delivery_matches(
            cfg, repo_full, source, native=native, github_envelope=github_envelope
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "webhook origin does not match the configured forge")
        if platform == "forgejo":
            event, payload = github_events.normalize_forgejo_delivery(event, payload)
        previous_state = db.get_event_state(delivery_id)
        if previous_state is not None:
            state = "skipped" if previous_state == "skipped" else "queued"
            return JSONResponse({"delivery": delivery_id, "state": state}, status_code=202)
        # Keep the local search index fresh from every delivery that carries an
        # issue/PR object — including ones the router will skip.
        if event in ("issues", "issue_comment") or event.startswith("pull_request"):
            if cfg.allows(repo_full):
                try:
                    issue_index.ingest_webhook_payload(db, repo_full, event, payload)
                except Exception:
                    log.exception("issue index webhook ingest failed", extra={"repo": repo_full})

        def _resolve(repo_full: str, pr_number: int) -> str | None:
            row = db.find_issue_by_pr(repo_full, pr_number)
            return row.key if row else None

        decision = github_events.route_with_policy(event, payload, cfg, resolve_issue_from_pr=_resolve)

        # Auto-close cancellation hooks. A pending question-issue closure is
        # cancelled synchronously the moment any human signal arrives:
        # follow-up comment in the issue thread, or the issue being closed
        # externally. The DAO is a no-op when no row exists or it's already
        # past `pending`, so this is safe to fire on every routed event.
        if decision.issue_key:
            cancel_reason: str | None = None
            if (
                event == "issue_comment"
                and str(payload.get("action") or "") == "created"
                and decision.task == "handle_comment"
            ):
                cancel_reason = "user_replied"
            elif event == "issues" and str(payload.get("action") or "") == "closed":
                cancel_reason = "externally_closed"
            if cancel_reason is not None:
                cancelled = db.cancel_pending_closure(decision.issue_key, reason=cancel_reason)
                if cancelled:
                    log.info(
                        "autoclose cancelled",
                        extra={
                            "issue_key": decision.issue_key,
                            "reason": cancel_reason,
                            "event": event,
                        },
                    )

        # Persist directive metadata on the stored payload so the durable
        # queue (and any replay) carries the maintainer signal forward.
        if decision.directive:
            payload = dict(payload)
            payload["_robomp_directive"] = {
                "body": decision.directive_body,
                "author": decision.directive_author,
                "pragmas": [list(item) for item in decision.directive_pragmas],
                "authorizes_impl": decision.directive_authorizes_impl,
            }

        followup = steering.follow_up(decision, payload, db, cfg)
        if followup is not None and followup.refused:
            reason = f"@{decision.submitter} is neither a maintainer nor the author of the issue behind this PR"
            decision = replace(decision, decision="skip", reason=reason)

        if not decision.should_queue:
            log.info("skip", extra={"event": event, "reason": decision.reason})
            db.record_event(
                delivery_id=delivery_id,
                event_type=event,
                repo=decision.repo,
                issue_key=decision.issue_key,
                payload=payload,
                state="skipped",
                platform=platform,
                last_error=decision.reason,
            )
            return JSONResponse({"delivery": delivery_id, "state": "skipped"}, status_code=202)

        # Per-user rate limiting. Lifecycle events (cleanup) carry no submitter
        # and are not gated. For everything user-driven, atomically record the
        # accepted delivery while checking the rolling window against the tier cap.
        submitter = decision.submitter
        if submitter:
            unlimited = cfg.rate_limit_unlimited | cfg.maintainer_logins
            if platform == "forgejo":
                # Native hooks can omit the association that exempts maintainers on GitHub.
                unlimited |= cfg.maintainers_for_repo(repo_full)
            cap = github_events.rate_limit_cap(
                submitter,
                decision.association,
                unlimited=unlimited,
                default=cfg.rate_limit_default,
                contributor=cfg.rate_limit_contributor,
            )
            since = iso_seconds_ago(cfg.rate_limit_window_seconds)
            steered: str | None = None
            requests: int | None = None
            if followup is not None and followup.role == "author" and followup.pull_request is not None:
                steered = f"{decision.repo}#{followup.pull_request}"
                if submitter.lower() not in cfg.rate_limit_unlimited:
                    requests = cfg.rate_limit_pr_requests
            admission = db.admit_submission(
                delivery_id=delivery_id,
                login=submitter,
                repo=decision.repo,
                since=since,
                cap=cap,
                pull_request=steered,
                pull_request_cap=requests,
            )
            if followup is not None:
                speaker = steering.Speaker(followup.role, request=admission.pull_request_used, cap=requests)
                payload = {**payload, "_robomp_speaker": asdict(speaker)}
            if not admission.accepted:
                window = int(cfg.rate_limit_window_seconds)
                reason = (
                    f"rate limit: @{submitter} has used all {requests} requests on {steered}"
                    if requests is not None and admission.pull_request_used >= requests
                    else f"rate limit: @{submitter} has used {admission.used}/{cap} submissions in the last {window}s"
                )
                log.info(
                    "rate_limited",
                    extra={
                        "event": event,
                        "delivery": delivery_id,
                        "login": submitter,
                        "association": decision.association,
                        "used": admission.used,
                        "cap": cap,
                    },
                )
                db.record_event(
                    delivery_id=delivery_id,
                    event_type=event,
                    repo=decision.repo,
                    issue_key=decision.issue_key,
                    payload=payload,
                    state="skipped",
                    platform=platform,
                    last_error=reason,
                )
                return JSONResponse(
                    {"delivery": delivery_id, "state": "skipped", "reason": "rate_limited"},
                    status_code=202,
                )

        inserted = db.record_event(
            delivery_id=delivery_id,
            event_type=event,
            repo=decision.repo,
            issue_key=decision.issue_key,
            payload=payload,
            state="queued",
            platform=platform,
        )
        if inserted:
            pool: _AppPool = bag["pool"]
            pool.wake()
            target = pickup_reaction_target(decision, payload, db)
            if (
                target is not None
                and decision.repo is not None
                and (platform != "forgejo" or target[0] != "review_comment")
            ):
                pool.acknowledge(decision.repo, *target)
            log.info("queued", extra={"event": event, "delivery": delivery_id, "key": decision.issue_key})
        else:
            log.info("duplicate", extra={"event": event, "delivery": delivery_id})
        return JSONResponse({"delivery": delivery_id, "state": "queued"}, status_code=202)

    # The legacy endpoints expose the same data and actions as the console API, so they share its auth.
    @app.post("/replay", dependencies=[Depends(console.require_console)])
    async def replay(request: Request, delivery_id: str = "") -> JSONResponse:
        bag = request.app.state.bag
        db: Database = bag["db"]
        row = db.get_event(delivery_id)
        if row is None:
            raise HTTPException(404, "unknown delivery")
        if not db.requeue_event(delivery_id, from_states=INACTIVE_EVENT_STATES):
            raise HTTPException(409, f"delivery {delivery_id} is {row.state}; only inactive events can be replayed")
        bag["pool"].wake()
        return JSONResponse({"delivery": delivery_id, "state": "queued"})

    @app.get("/events", dependencies=[Depends(console.require_console)])
    async def events(request: Request, limit: int = 50) -> dict[str, Any]:
        cfg: Settings = request.app.state.bag["settings"]
        rows = request.app.state.bag["db"].list_events(limit=limit)
        return {
            "events": [
                {
                    "delivery_id": r.delivery_id,
                    "event_type": r.event_type,
                    "platform": r.platform or cfg.platform_for_repo(r.repo or ""),
                    "repo": r.repo,
                    "issue_key": r.issue_key,
                    "state": r.state,
                    "attempts": r.attempts,
                    "received_at": r.received_at,
                    "last_error": r.last_error,
                }
                for r in rows
            ]
        }

    @app.get("/issues", dependencies=[Depends(console.require_console)])
    async def issues(request: Request, limit: int = 100) -> dict[str, Any]:
        rows = request.app.state.bag["db"].list_issues(limit=limit)
        return {
            "issues": [
                {
                    "key": r.key,
                    "repo": r.repo,
                    "number": r.number,
                    "branch": r.branch,
                    "pr_number": r.pr_number,
                    "state": r.state,
                    "classification": r.classification,
                    "updated_at": r.updated_at,
                }
                for r in rows
            ]
        }

    @app.get("/releases", dependencies=[Depends(console.require_console)])
    async def releases(request: Request, limit: int = 50) -> dict[str, Any]:
        capped = max(1, min(int(limit), 500))
        rows = request.app.state.bag["db"].list_releases(limit=capped)
        return {"releases": [_release_payload(row) for row in rows]}

    @app.get("/notes", dependencies=[Depends(console.require_console)])
    async def notes_endpoint(
        request: Request,
        repo: str | None = None,
        status: str = "active",
        limit: int = 100,
    ) -> dict[str, Any]:
        capped = max(1, min(int(limit), 500))
        effective_status: Any = status if status in ("active", "superseded", "stale", "graduated", "all") else "active"
        rows = request.app.state.bag["db"].list_repo_notes(repo, status=effective_status, limit=capped)
        return {"notes": [_note_payload(row) for row in rows]}

    app.include_router(console.session_router)
    app.include_router(console.router)

    # The console bundle: Vite emits hashed JS/CSS/fonts under `assets/`.
    # `index.html` is rendered per request (to inject the instance config) by
    # the SPA fallback below.
    assets_dir = static_dir() / "assets"
    assets_dir.mkdir(exist_ok=True)
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(request: Request, path: str) -> HTMLResponse:
        """Serve the console page for its client routes (`/`, `/runs/<id>`, …) so deep links work; 404 otherwise.

        The page carries no secret: the console authenticates through
        `/api/session`, because anything on this host (agents included) can fetch it.
        """
        if _SPA_ROUTES.fullmatch(path) is None:
            raise HTTPException(404, "not found")
        cfg: Settings = request.app.state.bag["settings"]
        return HTMLResponse(
            render_index(
                auth_enabled=cfg.replay_token is not None,
                brand_name=cfg.brand_name,
                forge_web_url=cfg.forge_web_url,
                release_sentinel_enabled=cfg.any_release_sentinel_enabled(),
            ),
            headers={"Cache-Control": "no-cache"},
        )

    return app


# The console's client routes (path without the leading slash).
_SPA_ROUTES = re.compile(r"|queue|runs|runs/[^/]+|logs|repos|repos/[^/]+/[^/]+|setup")


__all__ = ["create_app"]
