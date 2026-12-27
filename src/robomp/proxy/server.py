"""gh-proxy FastAPI app: HMAC-gated GitHub REST + git proxy.

Robomp calls every endpoint with HMAC headers (see `robomp.proxy_hmac`).
Authenticated requests dispatch to the configured forge client or to
`robomp.git_ops` for git transport. Forge tokens stay in this process.

Endpoint payloads are deliberately typed (no generic GitHub passthrough):
each one names exactly one operation robomp performs.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import logging
import re
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from robomp import __version__
from robomp.config import Settings
from robomp.git_ops import (
    CLONE_TIMEOUT_SECONDS,
    GitCommandError,
    StagedPush,
    pool_run_kwargs,
    push_release_staged,
    push_staged,
    validate_fetch_ref,
)
from robomp.git_ops import (
    clone as git_clone,
)
from robomp.git_ops import (
    fetch_pr_head as git_fetch_pr_head,
)
from robomp.git_ops import (
    fetch_prune as git_fetch_prune,
)
from robomp.git_ops import (
    fetch_ref as git_fetch_ref,
)
from robomp.github_client import IMAGE_EXTENSIONS, REACTION_CONTENTS, REACTION_SUBJECTS, GitHubClient, GitHubError
from robomp.proxy_hmac import HEADER_SIGNATURE, HEADER_TIMESTAMP, verify
from robomp.sandbox import pool_path
from robomp.setup_wizard import webhook_url

log = logging.getLogger(__name__)


def _serialize(obj: Any) -> Any:
    """Best-effort serializer for dataclasses + tuples → JSON-safe payload."""
    if hasattr(obj, "__dataclass_fields__"):
        data = asdict(obj)
        return {k: _serialize(v) for k, v in data.items()}
    if isinstance(obj, tuple):
        return [_serialize(v) for v in obj]
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    return obj


def _gh_error_response(exc: GitHubError) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "kind": "github",
                "status": exc.status,
                "message": exc.message,
                "retry_after": exc.retry_after,
            }
        },
        status_code=exc.status,
    )


def _git_error_response(
    exc: GitCommandError,
    *,
    client_error: bool = False,
) -> JSONResponse:
    payload: dict[str, Any] = {
        "error": {
            "kind": "git",
            "returncode": exc.returncode,
            "cmd": exc.cmd,
            "stdout": exc.stdout,
            "stderr": exc.stderr,
        }
    }
    return JSONResponse(payload, status_code=400 if client_error else 502)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise HTTPException(400, f"missing/invalid '{field}'")
    return value


def _require_int(value: Any, field: str) -> int:
    if not isinstance(value, int):
        raise HTTPException(400, f"missing/invalid '{field}'")
    return value


def _require_fetch_ref(value: Any) -> str:
    """Validate the base-branch ref for `/gh/v1/git/fetch_ref`.

    The orchestrator only ever fetches a branch — a bare name (`main`,
    `farm/x/y`, `alice/fix-parser`) or `refs/heads/<name>`. Reject anything
    `git_ops._branch_refspec` would otherwise pass verbatim into the fetch
    refspec: `:` (refspec injection — write arbitrary refs in the shared
    pool), a leading `-` (argv option injection), and (via the charset) `*`
    `+` `~` `^` `@` `?` `[` `\\`, whitespace, and control bytes; plus the
    git-invalid `..` / `//` / leading-or-trailing `/` / trailing `.`|`.lock`
    forms. Normal slashy branch names still pass.
    """
    ref = _require_str(value, "ref")
    try:
        return validate_fetch_ref(ref)
    except ValueError as exc:
        raise HTTPException(400, "invalid ref") from exc


def _require_branch(value: Any) -> str:
    branch = _require_fetch_ref(value)
    return branch.removeprefix("refs/heads/")


UPLOAD_IMAGE_MAX_BODY_BYTES = 32 * 1024 * 1024
"""Body cap for `/gh/v1/upload_image` only; base64 inflates images by 4/3."""


def _require_image_name(value: Any) -> str:
    name = _require_str(value, "name")
    if "\\" in name or PurePosixPath(name).name != name or name in (".", ".."):
        raise HTTPException(400, "invalid 'name': must be a file basename")
    if PurePosixPath(name).suffix.lower() not in IMAGE_EXTENSIONS:
        raise HTTPException(400, f"invalid 'name': extension must be one of {', '.join(sorted(IMAGE_EXTENSIONS))}")
    return name


def _require_base64(value: Any, field: str) -> bytes:
    encoded = _require_str(value, field)
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(400, f"invalid '{field}': not strict base64") from exc


_RELEASE_TAG_RE = re.compile(r"v[0-9][A-Za-z0-9._-]*")


def _require_release_tag(value: Any) -> str:
    tag = _require_str(value, "tag")
    if not _RELEASE_TAG_RE.fullmatch(tag):
        raise HTTPException(400, "invalid tag")
    return tag


_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _require_commit(value: Any, field: str) -> str:
    commit = _require_str(value, field)
    if not _COMMIT_RE.fullmatch(commit):
        raise HTTPException(400, f"invalid '{field}': not a full commit id")
    return commit


def _optional_str_list(value: Any, field: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(400, f"invalid '{field}': must be array of strings")
    return list(value)


def _require_review_comments(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(400, "missing/invalid 'comments'")
    comments: list[dict[str, Any]] = []
    for idx, item in enumerate(value):
        if not isinstance(item, dict):
            raise HTTPException(400, f"comments[{idx}] must be an object")
        path = _require_str(item.get("path"), f"comments[{idx}].path")
        line = _require_int(item.get("line"), f"comments[{idx}].line")
        body = _require_str(item.get("body"), f"comments[{idx}].body")
        side = str(item.get("side") or "RIGHT")
        if side not in ("RIGHT", "LEFT"):
            raise HTTPException(400, f"comments[{idx}].side must be RIGHT or LEFT")
        comment: dict[str, Any] = {"path": path, "line": line, "side": side, "body": body}
        start_line = item.get("start_line")
        if start_line is not None:
            comment["start_line"] = _require_int(start_line, f"comments[{idx}].start_line")
        start_side = item.get("start_side")
        if start_side is not None:
            start_side_str = _require_str(start_side, f"comments[{idx}].start_side")
            if start_side_str not in ("RIGHT", "LEFT"):
                raise HTTPException(400, f"comments[{idx}].start_side must be RIGHT or LEFT")
            comment["start_side"] = start_side_str
        comments.append(comment)
    return comments


def _pool_dir(cfg: Settings, repo: str) -> Path:
    _validate_repo_name(repo)
    return pool_path(Path(cfg.workspace_root), repo)


def _require_bot_branch(cfg: Settings, repo: str, branch: str) -> None:
    """Refuse a push outside `repo`'s bot branches, so a stolen HMAC key cannot reach `main`."""
    prefix = cfg.for_repo(repo).pr_template.branch_prefix
    if not branch.startswith(f"{prefix}/"):
        log.warning("gh-proxy: refusing push outside the bot's branches", extra={"repo": repo, "branch": branch})
        raise HTTPException(403, f"branch must start with '{prefix}/'")


def _require_releases_enabled(cfg: Settings, repo: str) -> None:
    """Refuse a release push, the one way to move a default branch, unless the manifest turned releases on."""
    if not cfg.for_repo(repo).release.enabled:
        log.warning("gh-proxy: refusing release push; releases are off", extra={"repo": repo})
        raise HTTPException(403, "releases are not enabled for this repo")


def _public_webhook_url(cfg: Settings) -> str | None:
    """`<ROBOMP_PUBLIC_URL>/webhook/github`: the only webhook this proxy reports or writes."""
    if cfg.public_url is None:
        return None
    try:
        return webhook_url(cfg.public_url)
    except ValueError:
        return None


def _configured_webhook_url(cfg: Settings) -> str | None:
    """The one webhook URL this proxy may write, when it can also sign hooks (GITHUB_WEBHOOK_SECRET)."""
    if not cfg.github_webhook_secret.get_secret_value():
        return None
    return _public_webhook_url(cfg)


def _enforce_repo_allowlist(cfg: Settings, repo: str) -> None:
    """Reject `repo` with 403 when a non-empty `repo_allowlist` excludes it."""
    allowlist = cfg.repo_allowlist
    if allowlist and repo.strip().lower() not in allowlist:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"repository not in allowlist: {repo}")


def _resolve_token(cfg: Settings) -> str:
    if cfg.github_token is None:
        # Will already have been caught at startup, but stay defensive.
        raise HTTPException(500, "gh-proxy: GITHUB_TOKEN not configured")
    return cfg.github_token.get_secret_value()


def _resolve_hmac_key(cfg: Settings) -> bytes:
    if cfg.gh_proxy_hmac_key is None:
        raise HTTPException(500, "gh-proxy: ROBOMP_GH_PROXY_HMAC_KEY not configured")
    return cfg.gh_proxy_hmac_key.get_secret_value().encode("utf-8")


_ORIGIN_READ_TIMEOUT_SECONDS = 5.0


_REMOTE_HELPER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")
_FORBIDDEN_URL_BYTES_RE = re.compile(r"[\x00-\x1f\x7f]|%(?:00|0a|0d)", re.IGNORECASE)
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9._-]+$")


@dataclass(slots=True, frozen=True)
class _RemoteAuth:
    url: str
    token: str | None
    auth_url: str | None
    auth_username: str | None = None


def _validate_repo_name(repo: str) -> None:
    if not _REPO_RE.fullmatch(repo) or "/.." in repo or "../" in repo:
        raise HTTPException(400, f"invalid repo {repo!r}")


@dataclass(slots=True, frozen=True)
class _ForgeOrigin:
    """Parsed `forge_web_url`: the only https/http origin git may authenticate to."""

    web_url: str
    scheme: str
    hostname: str
    port: int | None
    base_path: str


@functools.lru_cache(maxsize=8)
def _forge_origin(forge_web_url: str) -> _ForgeOrigin:
    """Parse and validate the configured forge web URL; raises `ValueError` if unusable."""
    parsed = urlparse(forge_web_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"forge_web_url must be http(s): {forge_web_url!r}")
    if not parsed.hostname:
        raise ValueError(f"forge_web_url has no host: {forge_web_url!r}")
    if parsed.username or parsed.password:
        raise ValueError("forge_web_url must not contain embedded credentials")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("forge_web_url must not contain params, query, or fragment")
    port = parsed.port
    if _FORBIDDEN_URL_BYTES_RE.search(forge_web_url):
        raise ValueError("forge_web_url contains forbidden control bytes")
    return _ForgeOrigin(
        web_url=forge_web_url.rstrip("/"),
        scheme=scheme,
        hostname=parsed.hostname.lower(),
        port=port,
        base_path=parsed.path.strip("/"),
    )


def _forge_url_for_repo(repo: str, forge_web_url: str = "https://github.com") -> str:
    _validate_repo_name(repo)
    return f"{_forge_origin(forge_web_url).web_url}/{repo}.git"


def _read_remote_urls(pool_dir: Path, *, push: bool = False) -> list[str]:
    """Read every configured fetch URL or push URL for the pool's `origin` without contacting it."""
    selector = ["--push", "--all"] if push else ["--all"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(pool_dir), "remote", "get-url", *selector, "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_ORIGIN_READ_TIMEOUT_SECONDS,
            **pool_run_kwargs(pool_dir),
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "timeout reading origin url") from exc
    if proc.returncode != 0:
        # `git remote get-url` writes nothing useful to stdout on failure; do
        # NOT echo stderr to the client (may leak local paths). The proxy log
        # already captured the failure.
        log.warning("gh-proxy: failed to read origin url", extra={"pool_dir": str(pool_dir)})
        raise HTTPException(400, "could not read the pool's origin url")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _read_single_remote_url(pool_dir: Path, expected_repo: str, *, push: bool) -> str:
    urls = list(dict.fromkeys(_read_remote_urls(pool_dir, push=push)))
    if len(urls) != 1:
        kind = "push" if push else "fetch"
        log.warning(
            "gh-proxy: refusing git op — origin has ambiguous remote urls",
            extra={"expected_repo": expected_repo, "kind": kind, "count": len(urls)},
        )
        raise HTTPException(400, f"origin must have exactly one {kind} url")
    return urls[0]


def _normalized_forge_url(url: str, expected_repo: str, forge_web_url: str = "https://github.com") -> str:
    _validate_repo_name(expected_repo)
    forge = _forge_origin(forge_web_url)
    canonical = _forge_url_for_repo(expected_repo, forge_web_url)
    parsed = urlparse(url)
    if (parsed.scheme or "").lower() != forge.scheme:
        raise HTTPException(400, f"remote url must be {forge.web_url}/{expected_repo}[.git]")
    if parsed.username or parsed.password:
        raise HTTPException(400, "remote url must not contain embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(400, "remote url has invalid port") from exc
    if port != forge.port:
        raise HTTPException(400, f"remote url port must match {forge.web_url}")
    if (parsed.hostname or "").lower() != forge.hostname:
        raise HTTPException(400, f"remote url host must be {forge.hostname} for repo {expected_repo!r}")
    if parsed.params or parsed.query or parsed.fragment:
        raise HTTPException(400, "remote url must not contain params, query, or fragment")
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    expected_path = f"{forge.base_path}/{expected_repo}" if forge.base_path else expected_repo
    if path.lower() != expected_path.lower():
        raise HTTPException(400, f"remote url does not match repo {expected_repo!r}")
    return canonical


def _remote_auth_for_url(
    url: str,
    expected_repo: str,
    token: str,
    forge_web_url: str = "https://github.com",
) -> _RemoteAuth:
    raw = url.strip()
    if not raw or raw != url:
        raise HTTPException(400, "remote url must not be empty or padded")
    if _FORBIDDEN_URL_BYTES_RE.search(raw):
        raise HTTPException(400, "remote url contains forbidden control bytes")
    if raw.startswith("-"):
        raise HTTPException(400, "remote url must not start with '-'")
    if _REMOTE_HELPER_RE.match(raw):
        raise HTTPException(400, "git remote helper transports are disabled")
    scheme = (urlparse(raw).scheme or "").lower()
    if scheme in ("http", "https"):
        normalized = _normalized_forge_url(raw, expected_repo, forge_web_url)
        return _RemoteAuth(url=normalized, token=token, auth_url=normalized)
    return _RemoteAuth(url=raw, token=None, auth_url=None)


def create_proxy_app(settings: Settings) -> FastAPI:
    """Build the gh-proxy FastAPI app bound to `settings`."""

    # Fail fast on an unusable forge URL rather than on the first git op.
    settings.validate_mixed_forge()
    _forge_origin(settings.forge_web_url)
    forgejo_token = settings.forgejo_token
    if settings.forgejo_repos:
        if forgejo_token is None or not forgejo_token.get_secret_value():
            raise ValueError("ROBOMP_FORGEJO_REPOS requires FORGEJO_TOKEN on gh-proxy")
        assert settings.forgejo_web_url is not None
        _forge_origin(settings.forgejo_web_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        secret = settings.github_webhook_secret.get_secret_value() or None
        app.state.github = GitHubClient(
            _resolve_token(settings),
            base_url=settings.forge_api_url,
            platform=settings.forge_platform,
            webhook_secret=secret,
        )
        if settings.forgejo_repos:
            assert forgejo_token is not None and settings.forgejo_api_url is not None
            app.state.forgejo = GitHubClient(
                forgejo_token.get_secret_value(),
                base_url=settings.forgejo_api_url,
                platform="forgejo",
                webhook_secret=secret,
            )
        app.state.hooks = (
            GitHubClient(
                settings.webhook_token.get_secret_value(),
                base_url=settings.forge_api_url,
                platform=settings.forge_platform,
            )
            if settings.webhook_token is not None
            else None
        )
        app.state.settings = settings
        yield

    app = FastAPI(title="roboomp-gh-proxy", version=__version__, lifespan=lifespan, openapi_url=None)

    def _github_for_repo(request: Request, repo: str) -> GitHubClient:
        _validate_repo_name(repo)
        _enforce_repo_allowlist(settings, repo)
        if settings.platform_for_repo(repo) != settings.forge_platform:
            return request.app.state.forgejo
        return request.app.state.github

    def _git_remote_auth(url: str, repo: str) -> _RemoteAuth:
        platform = settings.platform_for_repo(repo)
        token = (
            forgejo_token.get_secret_value()
            if forgejo_token is not None and platform != settings.forge_platform
            else _resolve_token(settings)
        )
        remote = _remote_auth_for_url(url, repo, token, settings.web_url_for_repo(repo))
        if settings.forgejo_repos and remote.auth_url is None:
            raise HTTPException(400, "remote URL must match the configured forge in a mixed deployment")
        return _RemoteAuth(remote.url, remote.token, remote.auth_url, "git" if platform == "forgejo" else None)

    def _origin_remote_auth(pool_dir: Path, repo: str, *, push: bool = False) -> _RemoteAuth:
        url = _read_single_remote_url(pool_dir, repo, push=push)
        try:
            return _git_remote_auth(url, repo)
        except HTTPException:
            log.warning("gh-proxy: refusing git op: origin URL is not permitted", extra={"repo": repo, "push": push})
            raise

    def _request_target(request: Request) -> str:
        """Canonical signing target: `path` plus raw query string if any.

        Binding the query into the HMAC stops an attacker from replaying a
        signed `/gh/v1/issue?repo=octo/widget&number=1` against
        `?repo=octo/widget&number=2`.
        """
        query = request.url.query
        return f"{request.url.path}?{query}" if query else request.url.path

    async def _read_body_capped(request: Request, max_bytes: int) -> bytes:
        """Read the request body with a hard byte cap.

        Checks `Content-Length` first (cheap reject before any read), then
        streams chunks via `request.stream()` with a running counter so a
        client that lies about (or omits) the header still can't get more
        than `max_bytes` into memory. We deliberately do NOT call
        `request.body()` first — that would buffer the full payload before
        auth checks ever run.
        """
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                declared = int(cl)
            except ValueError as exc:
                raise HTTPException(400, "invalid content-length") from exc
            if declared > max_bytes:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "request body too large")
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "request body too large")
            chunks.append(chunk)
        body = b"".join(chunks)
        # Starlette's `request.body()` / `request.json()` re-read from
        # `request._body`. We consumed the stream above, so seed the cache
        # to keep downstream JSON parsing working without a second read.
        request._body = body  # type: ignore[attr-defined]
        return body

    async def _authenticate(request: Request, *, max_body_bytes: int | None = None) -> bytes:
        body = await _read_body_capped(
            request, settings.gh_proxy_max_body_bytes if max_body_bytes is None else max_body_bytes
        )
        ts = request.headers.get(HEADER_TIMESTAMP)
        sig = request.headers.get(HEADER_SIGNATURE)
        target = _request_target(request)
        result = verify(
            method=request.method,
            path=target,
            body=body,
            timestamp=ts,
            signature=sig,
            key=_resolve_hmac_key(settings),
        )
        if not result.ok:
            log.warning(
                "gh-proxy auth rejected",
                extra={"reason": result.reason, "path": request.url.path},
            )
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unauthenticated")
        query_repo = request.query_params.get("repo")
        if query_repo is not None:
            _enforce_repo_allowlist(settings, query_repo)
        return body

    # ---- meta ----
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ---- reads ----
    @app.get("/gh/v1/authenticated_login")
    async def authenticated_login(request: Request, repo: str | None = None) -> dict[str, str]:
        await _authenticate(request)
        github = request.app.state.github if repo is None else _github_for_repo(request, repo)
        try:
            login = await github.get_authenticated_login()
        except GitHubError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        return {"login": login}

    @app.get("/gh/v1/repo")
    async def get_repo(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            info = await github.get_repo(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/repo_prompt_fragments")
    async def get_repo_prompt_fragments(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            fragments = await github.get_repo_prompt_fragments(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(fragments)

    @app.get("/gh/v1/repo_build_config")
    async def get_repo_build_config(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            text = await github.get_repo_build_config(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"text": text})

    @app.get("/gh/v1/workflow_runs")
    async def list_workflow_runs(request: Request, repo: str, head_sha: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_workflow_runs(repo, head_sha=head_sha)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/workflow_jobs")
    async def list_workflow_jobs(request: Request, repo: str, run_id: int) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_workflow_jobs(repo, run_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/job_log_tail")
    async def get_job_log_tail(request: Request, repo: str, job_id: int, tail: int = 200) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            text = await github.get_job_log_tail(repo, job_id, tail_lines=max(1, min(tail, 1000)))
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"text": text})

    @app.get("/gh/v1/tag_ref")
    async def get_tag_ref(request: Request, repo: str, tag: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            sha = await github.get_tag_sha(repo, tag)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"sha": sha})

    @app.get("/gh/v1/release_by_tag")
    async def get_release_by_tag(request: Request, repo: str, tag: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            release = await github.get_release_by_tag(repo, tag)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(release))

    @app.get("/gh/v1/issue")
    async def get_issue(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            info = await github.get_issue(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/closing_prs")
    async def list_closing_prs(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            prs = await github.list_closing_pull_requests(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"pr_numbers": list(prs)})

    @app.get("/gh/v1/pull_request")
    async def get_pull_request(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            info = await github.get_pull_request(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/open_pull_requests")
    async def list_open_pull_requests(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            prs = await github.list_open_pull_requests(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(pr) for pr in prs]})

    @app.get("/gh/v1/pr_files")
    async def list_pr_files(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_pr_files(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/search_issues")
    async def search_issues(request: Request, repo: str, q: str, limit: int = 10) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            items = await github.search_issues(repo, q, limit=limit)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(s) for s in items]})

    @app.get("/gh/v1/issue_index_entries")
    async def list_issue_index_entries(
        request: Request,
        repo: str,
        state: str = "all",
        since: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> JSONResponse:
        await _authenticate(request)
        if state not in ("open", "closed", "all"):
            raise HTTPException(400, "invalid 'state'")
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_issue_index_entries(repo, state=state, since=since, page=page, per_page=per_page)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(s) for s in items]})

    @app.get("/gh/v1/comments")
    async def list_comments(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_comments(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(c) for c in items]})

    @app.get("/gh/v1/review_comments")
    async def list_review_comments(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_review_comments(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(c) for c in items]})

    @app.get("/gh/v1/pr_reviews")
    async def list_pr_reviews(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_pr_reviews(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(r) for r in items]})

    # ---- setup reads (console checks) ----
    @app.get("/gh/v1/repo_access")
    async def get_repo_access(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            info = await github.get_repo_access(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/hooks")
    async def list_hooks(request: Request, repo: str) -> JSONResponse:
        """robomp's own webhook on `repo`: hooks delivering to the proxy's configured URL only.

        Other hooks (their URLs can embed credentials) never leave the proxy,
        and an unconfigured proxy returns none. `HookInfo` never carries the secret.
        """
        await _authenticate(request)
        _validate_repo_name(repo)
        configured = _public_webhook_url(settings)
        if configured is None:
            return JSONResponse({"items": []})
        github = _github_for_repo(request, repo)
        try:
            hooks = await github.list_hooks(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(hook) for hook in hooks if hook.url == configured]})

    def _delivery_client(request: Request, repo: str, url: str) -> GitHubClient:
        """Use the dedicated credential only for the default forge's own robomp webhook."""
        if settings.platform_for_repo(repo) != "github":
            raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, "Forgejo webhook redelivery is not supported")
        client: GitHubClient | None = request.app.state.hooks
        if client is None:
            raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, "gh-proxy has no ROBOMP_WEBHOOK_TOKEN")
        configured = _public_webhook_url(settings)
        if configured is None or url != configured:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"webhook url must be {configured}")
        return client

    @app.get("/gh/v1/hook_deliveries")
    async def list_hook_deliveries(request: Request, repo: str, url: str, cursor: str | None = None) -> JSONResponse:
        """A page of the delivery log of the proxy's configured webhook."""
        await _authenticate(request)
        _validate_repo_name(repo)
        _enforce_repo_allowlist(settings, repo)
        try:
            page = await _delivery_client(request, repo, url).list_hook_deliveries(repo, url=url, cursor=cursor)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in page.items], "next_cursor": page.next_cursor})

    @app.get("/gh/v1/repo_invitations")
    async def list_repo_invitations(request: Request) -> JSONResponse:
        await _authenticate(request)
        github: GitHubClient = request.app.state.github
        try:
            invitations = await github.list_repo_invitations()
        except GitHubError as exc:
            return _gh_error_response(exc)
        allowlist = settings.repo_allowlist
        visible = [
            inv
            for inv in invitations
            if (not allowlist or inv.repo.lower() in allowlist)
            and settings.platform_for_repo(inv.repo) == settings.forge_platform
        ]
        return JSONResponse({"items": [_serialize(inv) for inv in visible]})

    # ---- writes ----
    async def _json_body(request: Request, *, max_body_bytes: int | None = None) -> dict[str, Any]:
        await _authenticate(request, max_body_bytes=max_body_bytes)
        try:
            data = await request.json()
        except Exception as exc:
            raise HTTPException(400, f"invalid json: {exc}") from exc
        if not isinstance(data, dict):
            raise HTTPException(400, "json body must be an object")
        body_repo = data.get("repo")
        if isinstance(body_repo, str):
            _enforce_repo_allowlist(settings, body_repo)
        return data

    @app.get("/gh/v1/issue_comment")
    async def get_issue_comment(request: Request, repo: str, comment_id: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            item = await github.get_issue_comment(repo, comment_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(item))

    @app.post("/gh/v1/review_feedback")
    async def get_review_feedback(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        review_id = data.get("review_id")
        if review_id is not None:
            review_id = _require_int(review_id, "review_id")
        comment_id = data.get("comment_id")
        if comment_id is not None:
            comment_id = _require_int(comment_id, "comment_id")
        author = _require_str(data.get("author"), "author")
        body = data.get("body")
        if not isinstance(body, str):
            raise HTTPException(400, "missing/invalid 'body'")
        github = _github_for_repo(request, repo)
        try:
            item = await github.get_review_feedback(
                repo, pr_number, review_id=review_id, author=author, body=body, comment_id=comment_id
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(item))

    @app.post("/gh/v1/ensure_webhook")
    async def ensure_webhook(request: Request) -> JSONResponse:
        """Create / repair robomp's webhook, only ever pointing at the proxy's own configured URL."""
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        _validate_repo_name(repo)
        url = _require_str(data.get("url"), "url")
        configured = _configured_webhook_url(settings)
        if configured is None:
            raise HTTPException(
                status.HTTP_501_NOT_IMPLEMENTED,
                "gh-proxy has no webhook target: set ROBOMP_PUBLIC_URL and GITHUB_WEBHOOK_SECRET on gh-proxy",
            )
        if url != configured:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"webhook url must be {configured}")
        github = _github_for_repo(request, repo)
        try:
            hook = await github.ensure_webhook(repo, url=configured)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(hook))

    @app.post("/gh/v1/redeliver_hook")
    async def redeliver_hook(request: Request) -> JSONResponse:
        """Resend one delivery of the proxy's configured webhook."""
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        _validate_repo_name(repo)
        url = _require_str(data.get("url"), "url")
        delivery_id = data.get("delivery_id")
        if not isinstance(delivery_id, int):
            raise HTTPException(400, "delivery_id must be an integer")
        try:
            await _delivery_client(request, repo, url).redeliver_hook(repo, url=url, delivery_id=delivery_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"resent": delivery_id})

    @app.post("/gh/v1/accept_invitation")
    async def accept_invitation(request: Request) -> JSONResponse:
        # `_json_body` already rejects repos outside the allowlist.
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        _validate_repo_name(repo)
        github = _github_for_repo(request, repo)
        try:
            accepted = await github.accept_invitation_for_repo(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"accepted": accepted})

    @app.post("/gh/v1/list_repo_labels")
    async def list_repo_labels(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        github = _github_for_repo(request, repo)
        try:
            items = await github.list_repo_labels(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(i) for i in items]})

    @app.post("/gh/v1/ensure_repo_label")
    async def ensure_repo_label(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        name = _require_str(data.get("name"), "name")
        color = _require_str(data.get("color"), "color")
        description = data.get("description") or ""
        if not isinstance(description, str):
            raise HTTPException(400, "description must be a string")
        github = _github_for_repo(request, repo)
        try:
            result = await github.ensure_repo_label(repo, name=name, color=color, description=description)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"result": result})

    @app.post("/gh/v1/post_comment")
    async def post_comment(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        body = _require_str(data.get("body"), "body")
        github = _github_for_repo(request, repo)
        try:
            info = await github.post_comment(repo, number, body)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.post("/gh/v1/upload_image")
    async def upload_image(request: Request) -> JSONResponse:
        data = await _json_body(request, max_body_bytes=UPLOAD_IMAGE_MAX_BODY_BYTES)
        repo = _require_str(data.get("repo"), "repo")
        _validate_repo_name(repo)
        name = _require_image_name(data.get("name"))
        content = _require_base64(data.get("content_b64"), "content_b64")
        github = _github_for_repo(request, repo)
        try:
            url = await github.upload_image(repo, name=name, content=content)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"url": url})

    @app.post("/gh/v1/open_pull_request")
    async def open_pull_request(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        head = _require_str(data.get("head"), "head")
        base = _require_str(data.get("base"), "base")
        title = _require_str(data.get("title"), "title")
        body = _require_str(data.get("body"), "body")
        draft = bool(data.get("draft", False))
        mcm = bool(data.get("maintainer_can_modify", True))
        github = _github_for_repo(request, repo)
        try:
            pr = await github.open_pull_request(
                repo=repo,
                head=head,
                base=base,
                title=title,
                body=body,
                draft=draft,
                maintainer_can_modify=mcm,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(pr))

    @app.post("/gh/v1/request_reviewers")
    async def request_reviewers(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        reviewers = _optional_str_list(data.get("reviewers"), "reviewers")
        team_reviewers = _optional_str_list(data.get("team_reviewers"), "team_reviewers")
        github = _github_for_repo(request, repo)
        try:
            await github.request_reviewers(
                repo=repo,
                pr_number=pr_number,
                reviewers=reviewers,
                team_reviewers=team_reviewers,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/add_issue_labels")
    async def add_issue_labels(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        labels = _optional_str_list(data.get("labels"), "labels") or []
        github = _github_for_repo(request, repo)
        try:
            applied = await github.add_issue_labels(repo, number, labels)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"labels": list(applied)})

    @app.post("/gh/v1/remove_issue_label")
    async def remove_issue_label(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        label = _require_str(data.get("label"), "label")
        github = _github_for_repo(request, repo)
        try:
            await github.remove_issue_label(repo, number, label)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/submit_pr_review")
    async def submit_pr_review(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        body = _require_str(data.get("body"), "body")
        event = str(data.get("event") or "COMMENT")
        comments = _require_review_comments(data.get("comments"))
        commit_id_raw = data.get("commit_id")
        commit_id = commit_id_raw if isinstance(commit_id_raw, str) and commit_id_raw else None
        github = _github_for_repo(request, repo)
        try:
            review = await github.submit_pr_review(
                repo=repo,
                pr_number=pr_number,
                body=body,
                event=event,
                comments=comments,
                commit_id=commit_id,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(review))

    @app.post("/gh/v1/add_assignees")
    async def add_assignees(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        assignees = _optional_str_list(data.get("assignees"), "assignees") or []
        github = _github_for_repo(request, repo)
        try:
            await github.add_assignees(repo, number, assignees)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.get("/gh/v1/comment_reactions")
    async def list_comment_reactions(request: Request, repo: str, comment_id: int) -> JSONResponse:
        await _authenticate(request)
        github = _github_for_repo(request, repo)
        try:
            reactions = await github.list_comment_reactions(repo, comment_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(r) for r in reactions]})

    @app.post("/gh/v1/add_reaction")
    async def add_reaction(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        subject = data.get("subject")
        if subject not in REACTION_SUBJECTS:
            raise HTTPException(400, "missing/invalid 'subject'")
        subject_id = _require_int(data.get("subject_id"), "subject_id")
        content = data.get("content")
        if content not in REACTION_CONTENTS:
            raise HTTPException(400, "missing/invalid 'content'")
        github = _github_for_repo(request, repo)
        try:
            await github.add_reaction(repo, subject=subject, subject_id=subject_id, content=content)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/close_issue")
    async def close_issue(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        reason_raw = data.get("reason")
        reason = reason_raw if isinstance(reason_raw, str) and reason_raw else "completed"
        github = _github_for_repo(request, repo)
        try:
            await github.close_issue(repo, number, reason=reason)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    # ---- git transport ----
    #
    # The underlying `robomp.git_ops` primitives are blocking `subprocess.run`
    # calls. Running them directly from an `async def` handler pins the
    # event loop until the subprocess returns; a hung git would freeze the
    # whole proxy. We bridge with `asyncio.to_thread` (work on a threadpool
    # worker) wrapped in `asyncio.wait_for` (hard wall-clock cap, returns
    # 504 on timeout). The subprocess itself can outlive the timeout — a
    # proper subprocess.kill plumbing would have to live inside
    # `git_ops._run_git`; flagged for follow-up.

    async def _run_git_op(fn, *args, timeout=settings.gh_proxy_git_timeout_seconds, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=timeout)
        except TimeoutError as exc:
            log.warning(
                "gh-proxy: git op exceeded timeout",
                extra={"op": fn.__name__, "timeout": timeout},
            )
            raise HTTPException(504, f"git {fn.__name__} timed out") from exc

    @app.post("/gh/v1/git/clone")
    async def git_clone_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        clone_url = _require_str(data.get("clone_url"), "clone_url")
        default_branch = _require_str(data.get("default_branch"), "default_branch")
        target = _pool_dir(settings, repo)
        try:
            remote = _git_remote_auth(clone_url, repo)
        except HTTPException:
            log.warning("gh-proxy: refusing clone: clone URL is not permitted", extra={"repo": repo})
            raise
        try:
            await _run_git_op(
                git_clone,
                target,
                # Git's own limit has to end first, or a retry meets a clone that is still running.
                timeout=CLONE_TIMEOUT_SECONDS + 15,
                clone_url=remote.url,
                default_branch=default_branch,
                token=remote.token,
                auth_url=remote.auth_url,
                git_auth_username=remote.auth_username,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch")
    async def git_fetch_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo)
        try:
            await _run_git_op(
                git_fetch_prune,
                target,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                git_auth_username=remote.auth_username,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch_ref")
    async def git_fetch_ref_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        ref = _require_fetch_ref(data.get("ref"))
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo)
        # fetch_ref is intentionally best-effort; never surfaces a 5xx.
        await _run_git_op(
            git_fetch_ref,
            target,
            ref,
            token=remote.token,
            remote_url=remote.url,
            auth_url=remote.auth_url,
            git_auth_username=remote.auth_username,
        )
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch_pr_head")
    async def git_fetch_pr_head_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        if pr_number <= 0:
            raise HTTPException(400, "invalid 'pr_number'")
        # head_ref is only validated by the same-repo branch fallback:
        # the primary refs/pull/<n>/head fetch does not consume it.
        head_ref = _require_str(data["head_ref"], "head_ref") if data.get("head_ref") is not None else None
        head_sha = _require_str(data["head_sha"], "head_sha") if data.get("head_sha") is not None else None
        same_repo = data.get("same_repo", False)
        if not isinstance(same_repo, bool):
            raise HTTPException(400, "invalid 'same_repo'")
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo)
        try:
            await _run_git_op(
                git_fetch_pr_head,
                target,
                pr_number,
                head_ref=head_ref,
                head_sha=head_sha,
                same_repo=same_repo,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                git_auth_username=remote.auth_username,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        except ValueError as exc:
            # Deferred ref validation in the fallback path.
            raise HTTPException(400, "invalid ref") from exc
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/push")
    async def git_push_endpoint(request: Request) -> JSONResponse:
        """Push a commit the clone pool already holds. Nothing here opens an agent's checkout."""
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        branch = _require_branch(data.get("branch"))
        head = _require_commit(data.get("head"), "head")
        lease = data.get("lease")
        staged = StagedPush(head=head, lease="" if lease == "" else _require_commit(lease, "lease"))
        pool_dir = _pool_dir(settings, repo)
        _require_bot_branch(settings, repo, branch)
        remote = await asyncio.to_thread(_origin_remote_auth, pool_dir, repo, push=True)
        try:
            await _run_git_op(
                push_staged,
                pool_dir,
                branch,
                staged,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                git_auth_username=remote.auth_username,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"head": head, "branch": branch})

    @app.post("/gh/v1/git/push_release")
    async def git_push_release_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        repo = _require_str(data.get("repo"), "repo")
        _validate_repo_name(repo)
        branch = _require_branch(data.get("branch"))
        tag = _require_release_tag(data.get("tag"))
        head = _require_commit(data.get("head"), "head")
        _require_releases_enabled(settings, repo)
        pool_dir = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, pool_dir, repo, push=True)
        try:
            await _run_git_op(
                push_release_staged,
                pool_dir,
                branch,
                tag,
                StagedPush(head=head, lease=""),
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                git_auth_username=remote.auth_username,
            )
        except GitCommandError as exc:
            return _git_error_response(exc, client_error=True)
        return JSONResponse({"head": head, "branch": branch, "tag": tag})

    return app


__all__ = ["create_proxy_app"]
