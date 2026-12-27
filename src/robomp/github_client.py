"""Minimal typed GitHub REST client (PAT auth, httpx)."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal, TypeVar, get_args
from urllib.parse import quote

import httpx

from robomp.search_query import parse_search_query

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"

WEBHOOK_EVENTS: tuple[str, ...] = (
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "workflow_run",
)
"""The events robomp consumes; `ensure_webhook` subscribes exactly these."""

_FORGEJO_REVIEW_EVENTS = (
    "pull_request_review_approved",
    "pull_request_review_rejected",
    "pull_request_review_comment",
)
_FORGEJO_WEBHOOK_EVENT_OPTIONS = (
    "issues_only",
    "issue_comment",
    "pull_request_only",
    "pull_request_comment",
    "pull_request_review",
    "pull_request_sync",
    "action_run_success",
    "action_run_failure",
)
# The API expands the `*_only` and review options in its response.
_FORGEJO_WEBHOOK_EVENTS = (
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_comment",
    *_FORGEJO_REVIEW_EVENTS,
    "pull_request_sync",
    "action_run_success",
    "action_run_failure",
)


def webhook_events_for_platform(platform: str, *, for_request: bool = False) -> tuple[str, ...]:
    if platform != "forgejo":
        return WEBHOOK_EVENTS
    return _FORGEJO_WEBHOOK_EVENT_OPTIONS if for_request else _FORGEJO_WEBHOOK_EVENTS


REPO_CONFIG_DIRECTORY = ".omp/robo"
"""Repository path reserved for default-branch Robomp policy."""

REPO_BUILD_FILENAME = "build.toml"
"""Repository-owned recipe and artifact definitions under `REPO_CONFIG_DIRECTORY`."""

IMAGE_EXTENSIONS: Mapping[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
"""Image file extension (lowercase) → content type `upload_image` publishes it as."""


_T = TypeVar("_T")


async def collect_pages(
    fetch: Callable[[int], Awaitable[Sequence[_T]]], *, per_page: int, concurrency: int = 4
) -> list[_T]:
    """Every item of a page-numbered listing, in order.

    Page 1 comes alone (most listings are one page); after a full page the rest
    are fetched `concurrency` at a time and stitched in order. The listing ends
    at the first short page; pages fetched past it are discarded.
    """
    items = list(await fetch(1))
    if len(items) < per_page:
        return items
    first = 2
    while True:
        for page in await asyncio.gather(*(fetch(n) for n in range(first, first + concurrency))):
            items.extend(page)
            if len(page) < per_page:
                return items
        first += concurrency


class GitHubError(RuntimeError):
    """Raised on non-2xx responses from GitHub."""

    def __init__(self, status: int, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(f"GitHub {status}: {message}")
        self.status = status
        self.message = message
        self.retry_after = retry_after


@dataclass(slots=True, frozen=True)
class IssueInfo:
    repo: str
    number: int
    title: str
    body: str
    state: str
    author: str
    labels: tuple[str, ...]
    is_pull_request: bool
    # GitHub's `state_reason`: `completed` / `not_planned` / `duplicate` when
    # closed, `reopened` once anyone reopened it, "" otherwise.
    state_reason: str = ""


@dataclass(slots=True, frozen=True)
class RepoLabelInfo:
    name: str
    color: str
    description: str


@dataclass(slots=True, frozen=True)
class CommentInfo:
    id: int
    author: str
    body: str
    created_at: str


@dataclass(slots=True, frozen=True)
class RepoInfo:
    full_name: str
    default_branch: str
    clone_url: str
    private: bool


@dataclass(slots=True, frozen=True)
class UserInfo:
    """The account a token authenticates as (`GET /user`)."""

    login: str
    id: int
    name: str

    @property
    def noreply_email(self) -> str:
        """GitHub's private commit address, attributed to this account."""
        return f"{self.id}+{self.login}@users.noreply.github.com"


@dataclass(slots=True, frozen=True)
class RepoAccess:
    """What the authenticated account may do on a repo (`robomp setup` gates on it)."""

    full_name: str
    default_branch: str
    private: bool
    can_push: bool
    can_admin: bool


@dataclass(slots=True, frozen=True)
class HookResponse:
    """The forge's record of a webhook's most recent delivery attempt."""

    code: int | None
    status: str
    message: str


@dataclass(slots=True, frozen=True)
class HookInfo:
    """A repository webhook as robomp sees it; the hook secret is never read back."""

    id: int
    url: str
    events: tuple[str, ...]
    active: bool
    last_response: HookResponse | None = None


@dataclass(slots=True, frozen=True)
class HookDelivery:
    """One attempt to deliver an event; a resend is another one with the same `guid`."""

    id: int
    guid: str
    delivered_at: str
    event: str
    ok: bool


@dataclass(slots=True, frozen=True)
class HookDeliveryPage:
    """Deliveries newest first; `next_cursor` is None on the last page."""

    items: tuple[HookDelivery, ...]
    next_cursor: str | None


@dataclass(slots=True, frozen=True)
class RepoInvitation:
    """A pending collaborator invitation addressed to the authenticated account."""

    id: int
    repo: str


@dataclass(slots=True, frozen=True)
class PullRequestInfo:
    repo: str
    number: int
    html_url: str
    head_ref: str
    base_ref: str
    state: str
    author: str = ""
    head_repo: str = ""
    title: str = ""
    body: str = ""
    head_sha: str = ""
    draft: bool = False


@dataclass(slots=True, frozen=True)
class PullRequestFileInfo:
    path: str
    status: str
    additions: int
    deletions: int
    patch: str = ""
    previous_path: str = ""


@dataclass(slots=True, frozen=True)
class WorkflowRunInfo:
    """GitHub Actions workflow run for release verdict aggregation."""

    id: int
    name: str
    event: str
    status: str
    conclusion: str | None
    head_branch: str | None
    head_sha: str
    html_url: str
    run_attempt: int


@dataclass(slots=True, frozen=True)
class WorkflowJobInfo:
    """GitHub Actions job with its failed step names."""

    id: int
    run_id: int
    name: str
    status: str
    conclusion: str | None
    html_url: str
    failed_steps: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class ReleaseInfo:
    """Published GitHub Release metadata for a tag."""

    tag: str
    name: str | None
    draft: bool
    prerelease: bool
    html_url: str
    asset_names: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class ReviewCommentInfo:
    """In-line PR review comment (attached to a file/line)."""

    id: int
    author: str
    body: str
    path: str
    line: int | None
    created_at: str


@dataclass(slots=True, frozen=True)
class PullRequestReviewInfo:
    """Top-level PR review (the summary block, not the inline comments)."""

    id: int
    author: str
    body: str
    state: str  # APPROVED / CHANGES_REQUESTED / COMMENTED
    submitted_at: str


@dataclass(slots=True, frozen=True)
class IssueSummary:
    """Lightweight projection of an issue for list views (no body)."""

    repo: str
    number: int
    title: str
    state: str
    author: str
    labels: tuple[str, ...]
    comments: int
    updated_at: str
    created_at: str
    html_url: str
    # `completed` / `not_planned` / `reopened` when closed; empty otherwise.
    state_reason: str = ""
    is_pull_request: bool = False


@dataclass(slots=True, frozen=True)
class IssueIndexEntry:
    """Full projection of an issue/PR for the local search index (includes body).

    Produced by `GitHubClient.list_issue_index_entries` / webhook payloads and
    stored verbatim in the orchestrator's `issue_index` table.
    """

    repo: str
    number: int
    is_pull_request: bool
    title: str
    body: str
    state: str  # open | closed
    state_reason: str  # completed | not_planned | reopened | ""
    merged_at: str  # ISO timestamp for merged PRs; "" otherwise
    author: str
    labels: tuple[str, ...]
    comments: int
    created_at: str
    updated_at: str
    html_url: str


@dataclass(slots=True, frozen=True)
class ReactionInfo:
    """A reaction on an issue/comment.

    `content` is GitHub's reaction string: `+1`, `-1`, `laugh`, `hooray`,
    `confused`, `heart`, `rocket`, `eyes`. The auto-close scheduler only
    looks at `-1` (👎) reactions from the issue's original author.
    """

    content: str
    user_login: str
    user_type: str


ReactionSubject = Literal["issue", "issue_comment", "review_comment"]
"""What a reaction lands on: an issue or PR, a conversation comment, or a PR review (diff) comment."""

REACTION_SUBJECTS: frozenset[str] = frozenset(get_args(ReactionSubject))
REACTION_CONTENTS: frozenset[str] = frozenset({"+1", "-1", "laugh", "confused", "heart", "hooray", "rocket", "eyes"})


def _label_info(data: Mapping[str, Any]) -> RepoLabelInfo:
    return RepoLabelInfo(
        name=str(data.get("name") or ""),
        color=str(data.get("color") or "").lstrip("#").lower(),
        description=str(data.get("description") or ""),
    )


def _parse_retry_after(resp: httpx.Response) -> float | None:
    ra = resp.headers.get("retry-after")
    if ra:
        try:
            return float(ra)
        except ValueError:
            pass
    reset = resp.headers.get("x-ratelimit-reset")
    if reset:
        try:
            return max(0.0, float(reset) - time.time())
        except ValueError:
            pass
    return None


class GitHubClient:
    """Async + sync facades over a small slice of the GitHub REST API."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = GITHUB_API,
        transport: httpx.BaseTransport | None = None,
        platform: str = "github",
        webhook_secret: str | None = None,
    ) -> None:
        """`webhook_secret` signs the webhooks `ensure_webhook` creates; without it that call fails."""
        self._token = token
        self._base_url = base_url.strip().rstrip("/") or GITHUB_API
        self._headers = {
            "Authorization": f"{'token' if platform == 'forgejo' else 'Bearer'} {token}",
            "Accept": "application/json" if platform == "forgejo" else ACCEPT,
            "User-Agent": "robomp/0.1",
        }
        if platform == "github":
            self._headers["X-GitHub-Api-Version"] = API_VERSION
        self._transport = transport
        self._platform = platform
        self._webhook_secret = webhook_secret

    @property
    def platform(self) -> str:
        return self._platform

    @property
    def max_page_size(self) -> int:
        return 50 if self._platform == "forgejo" else 100

    def _page_params(self, page: int = 1, per_page: int | None = None) -> dict[str, Any]:
        size = max(1, min(per_page or self.max_page_size, self.max_page_size))
        return {"limit" if self._platform == "forgejo" else "per_page": size, "page": page}

    async def _list_pages(
        self, path: str, *, max_pages: int = 20, may_ignore_paging: bool = False
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[int] | None = None
        for page in range(1, max_pages + 1):
            batch = await self.request("GET", path, params=self._page_params(page)) or []
            if seen is None:
                items.extend(batch)
            else:
                before = len(items)
                for item in batch:
                    item_id = item.get("id")
                    if isinstance(item_id, int):
                        if item_id in seen:
                            continue
                        seen.add(item_id)
                    items.append(item)
                if len(items) == before:
                    break
            if len(batch) < self.max_page_size:
                break
            if may_ignore_paging and seen is None:
                # Some Forgejo versions return the entire thread, even with
                # limit and page set. Keep it intact and avoid duplicate pages.
                if len(batch) > self.max_page_size:
                    break
                seen = {item_id for item in items if isinstance(item_id := item.get("id"), int)}
        return items

    @property
    def base_url(self) -> str:
        return self._base_url

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self._base_url,
            headers=self._headers,
            transport=self._transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )

    def _async_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            transport=self._transport,  # type: ignore[arg-type]
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )

    # ---- request helpers ----
    def _check(self, resp: httpx.Response) -> Any:
        if resp.status_code >= 400:
            retry_after = _parse_retry_after(resp)
            try:
                msg = resp.json().get("message", resp.text)
            except Exception:
                msg = resp.text
            raise GitHubError(resp.status_code, str(msg), retry_after=retry_after)
        if resp.status_code >= 300:
            # Redirect we couldn't (or weren't asked to) follow. GitHub uses 301
            # for transferred repos / issues. Surface as a normal error so host
            # tools map it to RpcCommandError instead of mis-parsing the body.
            location = resp.headers.get("location", "")
            raise GitHubError(
                resp.status_code,
                f"unexpected redirect to {location!r}; resource may have moved",
            )
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    _TRANSIENT_RETRY_DELAYS = (1.0, 3.0, 10.0)
    """Backoff schedule for transient connection/timeout/5xx errors."""

    _TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
    """Upstream statuses treated as transient — retried for idempotent methods only."""

    _IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
    """Methods safe to replay: a lost response cannot have caused a visible write."""

    def _transient_5xx(self, method: str, exc: GitHubError) -> bool:
        return method.upper() in self._IDEMPOTENT_METHODS and exc.status in self._TRANSIENT_STATUSES

    def request_sync(
        self, method: str, path: str, *, json: Mapping[str, Any] | None = None, params: Mapping[str, Any] | None = None
    ) -> Any:
        last_exc: Exception | None = None
        for attempt, delay in enumerate((*self._TRANSIENT_RETRY_DELAYS, None)):
            try:
                with self._client() as client:
                    resp = client.request(method, path, json=json, params=params)
                    return self._check(resp)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                last_exc = exc
                if delay is None:
                    break
                log.warning(
                    "transient error, retrying",
                    extra={"method": method, "path": path, "attempt": attempt + 1, "delay": delay, "error": str(exc)},
                )
                time.sleep(delay)
            except GitHubError as exc:
                if delay is None or not self._transient_5xx(method, exc):
                    raise
                last_exc = exc
                log.warning(
                    "transient github 5xx, retrying",
                    extra={
                        "method": method,
                        "path": path,
                        "attempt": attempt + 1,
                        "delay": delay,
                        "status": exc.status,
                    },
                )
                time.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Send one API request; `path` is relative to the API base unless it is an absolute URL."""
        last_exc: Exception | None = None
        for attempt, delay in enumerate((*self._TRANSIENT_RETRY_DELAYS, None)):
            try:
                async with self._async_client() as client:
                    resp = await client.request(
                        method, path, json=json, params=params, content=content, headers=headers
                    )
                    return self._check(resp)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                last_exc = exc
                if delay is None:
                    break
                log.warning(
                    "transient error, retrying",
                    extra={"method": method, "path": path, "attempt": attempt + 1, "delay": delay, "error": str(exc)},
                )
                await asyncio.sleep(delay)
            except GitHubError as exc:
                if delay is None or not self._transient_5xx(method, exc):
                    raise
                last_exc = exc
                log.warning(
                    "transient github 5xx, retrying",
                    extra={
                        "method": method,
                        "path": path,
                        "attempt": attempt + 1,
                        "delay": delay,
                        "status": exc.status,
                    },
                )
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def _request_text_tail(self, path: str, *, max_bytes: int) -> str:
        """Stream a text response while retaining at most its final bytes."""
        last_exc: Exception | None = None
        for attempt, delay in enumerate((*self._TRANSIENT_RETRY_DELAYS, None)):
            try:
                async with self._async_client() as client:
                    async with client.stream("GET", path) as resp:
                        if resp.status_code >= 300:
                            await resp.aread()
                            self._check(resp)
                        tail = bytearray()
                        async for chunk in resp.aiter_bytes():
                            tail.extend(chunk)
                            overflow = len(tail) - max_bytes
                            if overflow > 0:
                                del tail[:overflow]
                        return tail.decode("utf-8", errors="replace")
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                last_exc = exc
                if delay is None:
                    break
                log.warning(
                    "transient text fetch error, retrying",
                    extra={"path": path, "attempt": attempt + 1, "delay": delay, "error": str(exc)},
                )
                await asyncio.sleep(delay)
            except GitHubError as exc:
                if delay is None or not self._transient_5xx("GET", exc):
                    raise
                last_exc = exc
                log.warning(
                    "transient github text fetch 5xx, retrying",
                    extra={"path": path, "attempt": attempt + 1, "delay": delay, "status": exc.status},
                )
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    # ---- repos / issues / comments / PRs ----
    async def get_repo(self, repo: str) -> RepoInfo:
        data = await self.request("GET", f"/repos/{repo}")
        return _repo_from_payload(data)

    async def _repo_config_files(self, repo: str) -> dict[str, str]:
        try:
            # No ref: the forge selects its default branch, not the PR base or head.
            entries = await self.request("GET", f"/repos/{repo}/contents/{REPO_CONFIG_DIRECTORY}")
        except GitHubError as exc:
            if exc.status == 404:
                return {}
            raise
        if not isinstance(entries, list):
            return {}
        return {
            entry["name"]: entry["sha"]
            for entry in entries
            if entry["type"] == "file" and not entry.get("submodule_git_url")
        }

    async def _read_repo_config_blob(self, repo: str, name: str, sha: str) -> str:
        # Fetch the listed blob by ID: no ref drift or path/symlink resolution.
        blob = await self.request("GET", f"/repos/{repo}/git/blobs/{sha}")
        if blob.get("encoding") != "base64":
            raise GitHubError(502, f"repository config {name!r}: expected a base64 blob")
        try:
            return base64.b64decode(blob["content"]).decode("utf-8")
        except ValueError as exc:
            raise GitHubError(502, f"repository config {name!r}: expected UTF-8 text") from exc

    async def get_repo_prompt_fragments(self, repo: str) -> dict[str, str]:
        """Read direct Markdown children of `.omp/robo/` from the default branch."""

        async def read_fragment(name: str, sha: str) -> tuple[str, str]:
            return name[:-3], await self._read_repo_config_blob(repo, name, sha)

        files = await self._repo_config_files(repo)
        return dict(
            await asyncio.gather(*(read_fragment(name, sha) for name, sha in files.items() if name.endswith(".md")))
        )

    async def get_repo_build_config(self, repo: str) -> str | None:
        """Read the repository recipe file from the default branch, if present."""
        files = await self._repo_config_files(repo)
        sha = files.get(REPO_BUILD_FILENAME)
        return None if sha is None else await self._read_repo_config_blob(repo, REPO_BUILD_FILENAME, sha)

    async def list_workflow_runs(self, repo: str, *, head_sha: str) -> list[WorkflowRunInfo]:
        """List workflow runs attached to one commit."""
        if self._platform == "forgejo":
            path = f"/repos/{repo}/actions/runs"
            runs = []
            for page in range(1, 21):
                data = await self.request("GET", path, params={"head_sha": head_sha, **self._page_params(page)})
                batch = data.get("workflow_runs") or []
                runs.extend(
                    _workflow_run_from_payload({**item, **forgejo_workflow_fields(item)})
                    for item in batch
                    if (item.get("commit_sha") or item.get("head_sha")) == head_sha
                )
                if len(batch) < self.max_page_size:
                    break
            return runs
        data = await self.request(
            "GET",
            f"/repos/{repo}/actions/runs",
            params={"head_sha": head_sha, "per_page": 100},
        )
        return [_workflow_run_from_payload(item) for item in (data or {}).get("workflow_runs") or []]

    async def list_workflow_jobs(self, repo: str, run_id: int) -> list[WorkflowJobInfo]:
        """List the latest jobs for a workflow run."""
        if self._platform == "forgejo":
            data = await self.request("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs")
            jobs = data if isinstance(data, list) else (data or {}).get("jobs") or []
            return [_workflow_job_from_payload({**item, **_forgejo_workflow_status(item)}) for item in jobs]
        data = await self.request(
            "GET",
            f"/repos/{repo}/actions/runs/{run_id}/jobs",
            params={"filter": "latest", "per_page": 100},
        )
        return [_workflow_job_from_payload(item) for item in (data or {}).get("jobs") or []]

    async def get_job_log_tail(self, repo: str, job_id: int, *, tail_lines: int = 200) -> str:
        """Return the final lines of a GitHub Actions job log."""
        limit = max(0, int(tail_lines))
        if limit == 0:
            return ""
        text = await self._request_text_tail(
            f"/repos/{repo}/actions/jobs/{job_id}/logs",
            max_bytes=4 * 1024 * 1024,
        )
        return "\n".join(text.splitlines()[-limit:])

    async def get_tag_sha(self, repo: str, tag: str) -> str | None:
        """Resolve a lightweight or annotated tag to its commit SHA."""
        encoded_tag = quote(tag, safe="")
        ref_path = "refs" if self._platform == "forgejo" else "ref"
        try:
            data = await self.request("GET", f"/repos/{repo}/git/{ref_path}/tags/{encoded_tag}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if isinstance(data, list):
            data = next((item for item in data if item.get("ref") == f"refs/tags/{tag}"), None)
        obj = (data or {}).get("object") or {}
        sha = str(obj.get("sha") or "")
        if obj.get("type") == "tag" and sha:
            annotated = await self.request("GET", f"/repos/{repo}/git/tags/{sha}")
            obj = (annotated or {}).get("object") or {}
            sha = str(obj.get("sha") or "")
        return sha or None

    async def get_release_by_tag(self, repo: str, tag: str) -> ReleaseInfo | None:
        """Return the GitHub Release for a tag when one exists."""
        encoded_tag = quote(tag, safe="")
        try:
            data = await self.request("GET", f"/repos/{repo}/releases/tags/{encoded_tag}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        return _release_from_payload(data)

    async def get_issue(self, repo: str, number: int) -> IssueInfo:
        data = await self.request("GET", f"/repos/{repo}/issues/{number}")
        return _issue_from_payload(repo, data)

    async def list_closing_pull_requests(self, repo: str, number: int) -> tuple[int, ...]:
        """Return PR numbers currently linked to issue ``number`` via "Closes"/"Fixes"
        keywords or the Development panel.

        Walks ``GET /repos/{repo}/issues/{N}/timeline`` and computes net
        ``connected`` − ``disconnected`` events for sources that are pull
        requests. Only PRs whose timeline source carries ``state == "open"``
        are returned — a merged or closed PR no longer needs the bot's work.

        Pagination intentionally skipped: a just-opened issue has at most a
        handful of timeline entries, and the bot only consults this on
        ``issues.opened`` triage.
        """
        if self._platform == "forgejo":
            return await self._forgejo_closing_prs(repo, number)
        data = await self.request(
            "GET",
            f"/repos/{repo}/issues/{number}/timeline",
            params={"per_page": 100},
        )
        linked: set[int] = set()
        states: dict[int, str] = {}
        for event in data or []:
            if not isinstance(event, Mapping):
                continue
            ev = event.get("event")
            source = event.get("source") or {}
            src_issue = source.get("issue") if isinstance(source, Mapping) else None
            if not isinstance(src_issue, Mapping) or "pull_request" not in src_issue:
                continue
            pr_number = src_issue.get("number")
            if not isinstance(pr_number, int):
                continue
            states[pr_number] = str(src_issue.get("state") or "open")
            if ev == "connected":
                linked.add(pr_number)
            elif ev == "disconnected":
                linked.discard(pr_number)
        return tuple(sorted(n for n in linked if states.get(n, "open") == "open"))

    async def _forgejo_closing_prs(self, repo: str, number: int) -> tuple[int, ...]:
        # Forgejo records closing cross-references, including ones from comments
        # and obsolete PR bodies. Only a current closing clause in an open PR counts.
        local = rf"(?:{re.escape(repo)})?\#{number}\b"
        url = rf"https?://[^\s]+/{re.escape(repo)}/issues/{number}\b"
        closes = re.compile(rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(?:{local}|{url})", re.I)
        linked = set()
        for entry in await self._list_pages(f"/repos/{repo}/issues/{number}/timeline"):
            issue = entry.get("ref_issue") or {}
            pr_number = issue.get("number")
            if (
                entry.get("ref_action") == "closes"
                and isinstance(pr_number, int)
                and issue.get("pull_request") is not None
                and issue.get("state") == "open"
                and closes.search(str(issue.get("body") or ""))
            ):
                linked.add(pr_number)
        return tuple(sorted(linked))

    async def get_pull_request(self, repo: str, number: int) -> PullRequestInfo:
        data = await self.request("GET", f"/repos/{repo}/pulls/{number}")
        return _pr_from_payload(repo, data)

    async def list_open_pull_requests(self, repo: str) -> list[PullRequestInfo]:
        """Every open PR of `repo` (the backlog sweep needs draft/author/head for all of them)."""

        async def page(number: int) -> list[PullRequestInfo]:
            data = await self.request(
                "GET", f"/repos/{repo}/pulls", params={"state": "open", **self._page_params(number)}
            )
            return [_pr_from_payload(repo, item) for item in (data or [])]

        return await collect_pages(page, per_page=self.max_page_size)

    async def list_pr_files(self, repo: str, pr_number: int) -> list[PullRequestFileInfo]:
        files: list[PullRequestFileInfo] = []
        page = 1
        while True:
            data = await self.request(
                "GET",
                f"/repos/{repo}/pulls/{pr_number}/files",
                params=self._page_params(page),
            )
            batch = [_pr_file_from_payload(item) for item in (data or [])]
            files.extend(batch)
            if len(batch) < self.max_page_size:
                return files
            page += 1

    async def search_issues(self, repo: str, query: str, *, limit: int = 10) -> list[IssueSummary]:
        """Search issues AND pull requests in `repo` using GitHub issue-search syntax.

        `query` takes bare keywords plus qualifiers (`is:pr`, `is:closed`,
        `label:bug`, `in:title`, …); the `repo:` scope is applied here. Results
        come back in GitHub's best-match order. `limit` is capped at 30 — this
        serves triage lookups (duplicates, prior fixes), not pagination.
        """
        per_page = max(1, min(int(limit), 30))
        if self._platform == "forgejo":
            return await self._search_forgejo_issues(repo, query, limit=per_page)
        data = await self.request(
            "GET",
            "/search/issues",
            params={"q": f"repo:{repo} {query}".strip(), "per_page": per_page},
        )
        items = (data or {}).get("items") or []
        return [_summary_from_item(repo, item) for item in items]

    async def _search_forgejo_issues(self, repo: str, query: str, *, limit: int) -> list[IssueSummary]:
        parsed = parse_search_query(query)
        terms = tuple(term.lower() for term in parsed.keywords)
        params: dict[str, Any] = {"state": parsed.state or "all"}
        if parsed.keywords:
            # Forgejo's multi-term search can return rows matching only one term.
            params["q"] = parsed.keywords[0]
        if parsed.is_pr is not None:
            params["type"] = "pulls" if parsed.is_pr else "issues"
        if parsed.label:
            params["labels"] = parsed.label
        if parsed.author:
            params["created_by"] = parsed.author
        found: list[IssueSummary] = []
        seen: set[int] = set()
        for page in range(1, 11):
            batch = (
                await self.request("GET", f"/repos/{repo}/issues", params={**params, **self._page_params(page)}) or []
            )
            for item in batch:
                number = item.get("number")
                if not isinstance(number, int) or number in seen:
                    continue
                pr = item.get("pull_request")
                if parsed.merged and not (item.get("merged_at") or (pr or {}).get("merged_at")):
                    continue
                text = f"{item.get('title') or ''}\n{item.get('body') or ''}".lower()
                if not all(term in text for term in terms):
                    continue
                found.append(_summary_from_item(repo, item))
                seen.add(number)
                if len(found) >= limit:
                    return found
            if len(batch) < self.max_page_size:
                break
        return found

    async def list_issue_index_entries(
        self,
        repo: str,
        *,
        state: str = "all",
        since: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> list[IssueIndexEntry]:
        """One page of issues AND PRs (with bodies) for the local search index.

        `since` is GitHub's ISO `updated_at` lower bound; omit for a full
        backfill. Callers page from 1 until a short page comes back.
        """
        if state not in ("open", "closed", "all"):
            raise ValueError(f"invalid state: {state!r}")
        params = {"state": state, **self._page_params(max(1, page), per_page)}
        if self._platform == "github":
            params.update(sort="updated", direction="asc")
        if since:
            params["since"] = since
        data = await self.request("GET", f"/repos/{repo}/issues", params=params)
        return [index_entry_from_issue_object(repo, item) for item in (data or [])]

    async def list_comments(self, repo: str, number: int) -> list[CommentInfo]:
        path = f"/repos/{repo}/issues/{number}/comments"
        data = await self._list_pages(path, may_ignore_paging=self._platform == "forgejo")
        return [_comment_from_payload(item) for item in data]

    async def get_issue_comment(self, repo: str, comment_id: int) -> CommentInfo:
        data = await self.request("GET", f"/repos/{repo}/issues/comments/{comment_id}")
        return _comment_from_payload(data)

    async def list_review_comments(self, repo: str, pr_number: int) -> list[ReviewCommentInfo]:
        """List inline review comments on a PR."""
        path = f"/repos/{repo}/pulls/{pr_number}"
        if self._platform == "forgejo":
            # Forgejo exposes inline comments below each review, not on the PR.
            comments: list[ReviewCommentInfo] = []
            for review in await self._list_pages(f"{path}/reviews"):
                if isinstance(review.get("id"), int) and review.get("comments_count") != 0:
                    items = await self._list_pages(f"{path}/reviews/{review['id']}/comments", may_ignore_paging=True)
                    comments.extend(_review_comment_from_payload(item, forgejo=True) for item in items)
            return comments
        return [_review_comment_from_payload(item) for item in await self._list_pages(f"{path}/comments")]

    async def list_pr_reviews(self, repo: str, pr_number: int) -> list[PullRequestReviewInfo]:
        """List reviews with summary text; inline-only reviews are listed separately."""
        items = await self._list_pages(f"/repos/{repo}/pulls/{pr_number}/reviews")
        return [review for item in items if (review := _pr_review_from_payload(item)).body]

    async def get_review_feedback(
        self, repo: str, pr_number: int, *, review_id: int | None, author: str, body: str, comment_id: int | None = None
    ) -> ReviewCommentInfo | None:
        """Resolve a native Forgejo review delivery or a specific inline comment."""
        if self._platform != "forgejo":
            raise GitHubError(501, "native review feedback requires Forgejo")
        path = f"/repos/{repo}/pulls/{pr_number}/reviews"
        if comment_id is not None:
            if review_id is None:
                return None
            for item in await self._list_pages(f"{path}/{review_id}/comments", may_ignore_paging=True):
                if item.get("id") == comment_id:
                    feedback = _review_comment_from_payload(item, forgejo=True)
                    return feedback if not feedback.author or feedback.author.lower() == author.lower() else None
            return None
        if review_id is not None:
            try:
                raw = await self.request("GET", f"{path}/{review_id}")
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                raw = None  # Some Forgejo versions still serve the inline comments.
        else:
            # Some Gitea versions send only the author's login and the review text.
            text = body.strip()
            candidates = (
                item
                for item in await self._list_pages(path)
                if isinstance(item.get("id"), int)
                and str((item.get("user") or {}).get("login") or "").lower() == author.lower()
                and str(item.get("body") or item.get("content") or "").strip() == text
            )
            raw = max(candidates, key=lambda item: item["id"], default=None)
            if raw is None:
                return None
            review_id = raw["id"]
        review = _pr_review_from_payload(raw) if raw is not None else None
        if review is not None and review.author and review.author.lower() != author.lower():
            return None
        inline = None
        if raw is None or raw.get("comments_count") != 0:
            try:
                items = await self.request("GET", f"{path}/{review_id}/comments", params=self._page_params()) or []
                if items:
                    inline = _review_comment_from_payload(items[0], forgejo=True)
            except GitHubError as exc:
                if exc.status != 404 or review is None or not review.body:
                    raise
        if review is None:
            return inline if inline is not None and inline.author.lower() == author.lower() else None
        if inline is not None and not review.body:
            return inline
        return ReviewCommentInfo(
            id=review.id,
            author=review.author,
            body=review.body,
            path=inline.path if inline else "",
            line=inline.line if inline else None,
            created_at=review.submitted_at,
        )

    async def post_comment(self, repo: str, number: int, body: str) -> CommentInfo:
        data = await self.request(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            json={"body": body},
        )
        return _comment_from_payload(data)

    async def upload_image(self, repo: str, *, name: str, content: bytes) -> str:
        """Upload `content` as a GitHub user attachment scoped to `repo`; return its URL.

        Same storage as drag-and-drop in the web UI and `gh … --attach`: the asset is
        served from `github.com/user-attachments/assets/<id>` with the viewer's access
        to `repo`, so it renders in private repositories too. The endpoint is not in
        the REST reference; it takes user tokens (classic or fine-grained PAT, OAuth)
        with write access to `repo`.

        # Errors
        - 501: Forgejo, or GitHub Enterprise Server (no upload endpoint).
        - 400: `name` has no `IMAGE_EXTENSIONS` extension.
        - 404: the token cannot write `repo` or is a GitHub App token.
        - 502: the upload response carried no asset URL.
        """
        api = httpx.URL(self._base_url)
        if self._platform == "forgejo" or not api.host.startswith("api."):
            raise GitHubError(501, "image upload is only supported on github.com and ghe.com")
        content_type = IMAGE_EXTENSIONS.get(PurePosixPath(name).suffix.lower())
        if content_type is None:
            raise GitHubError(400, f"unsupported image extension in {name!r}")
        repo_id = int((await self.request("GET", f"/repos/{repo}"))["id"])
        upload_url = api.copy_with(host=f"uploads.{api.host.removeprefix('api.')}", path="/user-attachments/assets")
        try:
            data = await self.request(
                "POST",
                str(upload_url),
                params={"name": name, "content_type": content_type, "repository_id": repo_id},
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
        except GitHubError as exc:
            if exc.status != 404:
                raise
            # The endpoint answers 404 rather than 403 when the token may not upload.
            raise GitHubError(
                404, f"attachment upload refused: the token needs write access to {repo} and must not be an App token"
            ) from exc
        url = str((data or {}).get("url") or "")
        if not url:
            raise GitHubError(502, "attachment upload response carried no url")
        return url

    async def open_pull_request(
        self,
        *,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
        maintainer_can_modify: bool = True,
    ) -> PullRequestInfo:
        data = await self.request(
            "POST",
            f"/repos/{repo}/pulls",
            json={
                "title": title,
                "body": body,
                "head": head,
                "base": base,
                "draft": draft,
                "maintainer_can_modify": maintainer_can_modify,
            },
        )
        return _pr_from_payload(repo, data)

    async def request_reviewers(
        self,
        *,
        repo: str,
        pr_number: int,
        reviewers: list[str] | None = None,
        team_reviewers: list[str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {}
        if reviewers:
            payload["reviewers"] = reviewers
        if team_reviewers:
            payload["team_reviewers"] = team_reviewers
        if not payload:
            return
        await self.request(
            "POST",
            f"/repos/{repo}/pulls/{pr_number}/requested_reviewers",
            json=payload,
        )

    async def add_issue_labels(self, repo: str, number: int, labels: list[str]) -> tuple[str, ...]:
        """Append labels to an issue (or PR). Returns the full label set after the add.

        Uses `POST /repos/{owner}/{repo}/issues/{n}/labels` which is *additive* —
        we never remove or overwrite existing labels.
        """
        if not labels:
            return ()
        if self._platform == "forgejo":
            existing = {str(item["name"]).lower() for item in await self._list_repo_labels_raw(repo)}
            for label in dict.fromkeys(labels):
                if label.lower() not in existing:
                    try:
                        await self.request("POST", f"/repos/{repo}/labels", json={"name": label, "color": "ededed"})
                    except GitHubError as exc:
                        if exc.status != 409:  # another request created it
                            raise
                    existing.add(label.lower())
        data = await self.request(
            "POST",
            f"/repos/{repo}/issues/{number}/labels",
            json={"labels": labels},
        )
        return tuple(str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in (data or []))

    _LABEL_PAGE_CAP = 10

    async def _list_repo_labels_raw(self, repo: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(1, self._LABEL_PAGE_CAP + 1):
            data = await self.request("GET", f"/repos/{repo}/labels", params=self._page_params(page))
            if not isinstance(data, list) or not data:
                break
            out.extend(d for d in data if isinstance(d, dict))
            if len(data) < self.max_page_size:
                break
        return out

    async def list_repo_labels(self, repo: str) -> list[RepoLabelInfo]:
        """All labels defined on `repo` (color lowercase, no leading `#`)."""
        return [_label_info(d) for d in await self._list_repo_labels_raw(repo)]

    async def ensure_repo_label(
        self, repo: str, *, name: str, color: str, description: str = ""
    ) -> Literal["created", "updated", "unchanged"]:
        """Create `name` on `repo` or bring its color/description in line."""
        want_color = color.lstrip("#").lower()
        payload = {"color": want_color, "description": description}
        if self._platform == "forgejo":
            # Forgejo addresses labels by numeric id, not name.
            lowered = name.lower()
            existing = next(
                (d for d in await self._list_repo_labels_raw(repo) if str(d.get("name") or "").lower() == lowered),
                None,
            )
            if existing is None:
                await self.request("POST", f"/repos/{repo}/labels", json={"name": name, **payload})
                return "created"
            info = _label_info(existing)
            if info.color == want_color and info.description == description:
                return "unchanged"
            await self.request("PATCH", f"/repos/{repo}/labels/{existing['id']}", json=payload)
            return "updated"
        encoded = quote(name, safe="")
        try:
            data = await self.request("GET", f"/repos/{repo}/labels/{encoded}")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            await self.request("POST", f"/repos/{repo}/labels", json={"name": name, **payload})
            return "created"
        info = _label_info(data if isinstance(data, dict) else {})
        if info.color == want_color and info.description == description:
            return "unchanged"
        await self.request("PATCH", f"/repos/{repo}/labels/{encoded}", json=payload)
        return "updated"

    async def remove_issue_label(self, repo: str, number: int, label: str) -> None:
        """Remove one label from an issue (or PR)."""
        if not label:
            return
        path = f"/repos/{repo}/issues/{number}/labels"
        if self._platform == "forgejo":
            # Use the applied labels: Forgejo issues can carry organization labels, too.
            labels = await self.request("GET", path) or []
            existing = next((item for item in labels if str(item.get("name") or "").lower() == label.lower()), None)
            if existing is None:
                return
            encoded = str(existing["id"])
        else:
            encoded = quote(label, safe="")
        await self.request("DELETE", f"{path}/{encoded}")

    def _review_comments_payload(self, comments: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Adapt canonical host-tool comment shape to the wire schema for this platform.

        GitHub keeps line/side/start_line/start_side; Forgejo only reads
        path/body/new_position (+old_position), so github-only keys are dropped
        and `line` is mapped to `new_position` for RIGHT-side comments or
        `old_position` for LEFT-side (removed-line) comments.
        """
        if self._platform != "forgejo":
            return [dict(c) for c in comments]
        payload: list[dict[str, Any]] = []
        for c in comments:
            entry: dict[str, Any] = {"path": c["path"], "body": c["body"]}
            if str(c.get("side", "RIGHT")).upper() == "LEFT":
                entry["old_position"] = c["line"]
            else:
                entry["new_position"] = c["line"]
            payload.append(entry)
        return payload

    async def submit_pr_review(
        self,
        *,
        repo: str,
        pr_number: int,
        body: str,
        event: str,
        comments: list[Mapping[str, Any]],
        commit_id: str | None = None,
    ) -> PullRequestReviewInfo:
        payload: dict[str, Any] = {"body": body, "event": event, "comments": self._review_comments_payload(comments)}
        if commit_id:
            payload["commit_id"] = commit_id
        data = await self.request("POST", f"/repos/{repo}/pulls/{pr_number}/reviews", json=payload)
        return _pr_review_from_payload(data)

    async def add_assignees(self, repo: str, number: int, assignees: list[str]) -> None:
        if not assignees:
            return
        await self.request(
            "POST",
            f"/repos/{repo}/issues/{number}/assignees",
            json={"assignees": assignees},
        )

    async def list_comment_reactions(self, repo: str, comment_id: int) -> tuple[ReactionInfo, ...]:
        """Reactions on an issue comment, filtered server-side to 👎 (`content=-1`).

        The auto-close scheduler only consults 👎 reactions; filtering server-side
        keeps payloads small even on noisy threads. Returns reactions in the
        order GitHub provides (creation order).
        """
        data = await self.request(
            "GET",
            f"/repos/{repo}/issues/comments/{comment_id}/reactions",
            params={"content": "-1", "per_page": 100},
        )
        return tuple(_reaction_from_payload(item) for item in (data or []))

    async def add_reaction(self, repo: str, *, subject: ReactionSubject, subject_id: int, content: str) -> None:
        """React to an issue or PR, a conversation comment, or a PR review comment.

        Idempotent: GitHub answers an identical existing reaction with 200 instead of adding a second.

        Raises:
            ValueError: `content` is not one of `REACTION_CONTENTS`.
            GitHubError: the API call failed; on Forgejo a review comment has no reactions (501).
        """
        if content not in REACTION_CONTENTS:
            raise ValueError(f"unsupported reaction {content!r}")
        if subject == "issue":
            path = f"/repos/{repo}/issues/{subject_id}/reactions"
        elif subject == "issue_comment":
            path = f"/repos/{repo}/issues/comments/{subject_id}/reactions"
        elif self._platform == "forgejo":
            raise GitHubError(501, "review-comment reactions are only supported on GitHub")
        else:
            path = f"/repos/{repo}/pulls/comments/{subject_id}/reactions"
        await self.request("POST", path, json={"content": content})

    async def close_issue(self, repo: str, number: int, *, reason: str = "completed") -> None:
        """Close an issue with `state_reason` (`completed`/`not_planned`/`duplicate`)."""
        await self.request(
            "PATCH",
            f"/repos/{repo}/issues/{number}",
            json={"state": "closed", "state_reason": reason},
        )

    async def get_authenticated_login(self, repo: str | None = None) -> str:
        return (await self.get_authenticated_user()).login

    async def get_authenticated_user(self) -> UserInfo:
        data = await self.request("GET", "/user")
        return UserInfo(login=str(data["login"]), id=int(data.get("id") or 0), name=str(data.get("name") or ""))

    async def get_repo_access(self, repo: str) -> RepoAccess:
        """Repo metadata plus the token's `push` / `admin` permissions on it."""
        data = await self.request("GET", f"/repos/{repo}")
        permissions = data.get("permissions") or {}
        return RepoAccess(
            full_name=str(data["full_name"]),
            default_branch=str(data.get("default_branch") or ""),
            private=bool(data.get("private", False)),
            can_push=bool(permissions.get("push")),
            can_admin=bool(permissions.get("admin")),
        )

    async def list_root_files(self, repo: str) -> frozenset[str]:
        """Entry names (files and directories) at the default branch's root; empty for an empty repo."""
        try:
            data = await self.request("GET", f"/repos/{repo}/contents/")
        except GitHubError as exc:
            if exc.status == 404:
                return frozenset()
            raise
        return frozenset(str(item["name"]) for item in data or [] if isinstance(item, Mapping) and item.get("name"))

    async def list_repo_invitations(self) -> list[RepoInvitation]:
        if self._platform == "forgejo":
            return []
        data = await self.request("GET", "/user/repository_invitations", params=self._page_params())
        return [
            RepoInvitation(id=int(item["id"]), repo=str((item.get("repository") or {}).get("full_name") or ""))
            for item in data or []
        ]

    async def accept_repo_invitation(self, invitation_id: int) -> None:
        await self.request("PATCH", f"/user/repository_invitations/{invitation_id}")

    async def accept_invitation_for_repo(self, repo: str) -> bool:
        """Accept the pending collaborator invitation to `repo`; False when there is none."""
        wanted = repo.casefold()
        for invitation in await self.list_repo_invitations():
            if invitation.repo.casefold() == wanted:
                await self.accept_repo_invitation(invitation.id)
                return True
        return False

    async def ensure_webhook(self, repo: str, *, url: str) -> HookInfo:
        """Point one JSON webhook on `repo` at `url` with robomp's events; an existing hook there is repaired.

        Signs with the `webhook_secret` this client was built with; a 501
        `GitHubError` when it has none.
        """
        if not self._webhook_secret:
            raise GitHubError(501, "no webhook secret configured for this forge client")
        existing = next((hook for hook in await self.list_hooks(repo) if hook.url == url), None)
        return await self.upsert_hook(
            repo,
            url=url,
            secret=self._webhook_secret,
            events=webhook_events_for_platform(self._platform, for_request=True),
            hook_id=None if existing is None else existing.id,
        )

    async def list_hooks(self, repo: str) -> list[HookInfo]:
        """Repository webhooks (needs admin on the repo)."""
        data = await self.request("GET", f"/repos/{repo}/hooks", params=self._page_params())
        return [_hook_from_payload(item) for item in data or []]

    async def list_hook_deliveries(self, repo: str, *, url: str, cursor: str | None = None) -> HookDeliveryPage:
        """A page of what the webhook delivering to `url` sent lately (needs admin on the repo)."""
        path = f"/repos/{repo}/hooks/{await self._hook_id(repo, url)}/deliveries"
        params = {"per_page": "100", **({"cursor": cursor} if cursor is not None else {})}
        try:
            async with self._async_client() as client:
                resp = await client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise GitHubError(502, f"listing webhook deliveries failed: {exc}") from exc
        if resp.status_code >= 400:
            raise GitHubError(resp.status_code, resp.text[:300])
        following = resp.links.get("next", {}).get("url")
        return HookDeliveryPage(
            items=tuple(
                HookDelivery(
                    id=int(item["id"]),
                    guid=str(item["guid"]),
                    delivered_at=str(item["delivered_at"]),
                    event=str(item.get("event") or ""),
                    ok=200 <= int(item.get("status_code") or 0) < 400,
                )
                for item in resp.json()
            ),
            next_cursor=httpx.URL(following).params.get("cursor") if following else None,
        )

    async def redeliver_hook(self, repo: str, *, url: str, delivery_id: int) -> None:
        """Send one delivery of the webhook at `url` again, under its original guid."""
        hook_id = await self._hook_id(repo, url)
        await self.request("POST", f"/repos/{repo}/hooks/{hook_id}/deliveries/{delivery_id}/attempts")

    async def _hook_id(self, repo: str, url: str) -> int:
        hook = next((hook for hook in await self.list_hooks(repo) if hook.url == url), None)
        if hook is None:
            raise GitHubError(404, f"no webhook on {repo} delivers to {url}")
        return hook.id

    async def upsert_hook(
        self, repo: str, *, url: str, secret: str, events: tuple[str, ...], hook_id: int | None = None
    ) -> HookInfo:
        """Create a JSON webhook delivering `events` to `url`, or reconfigure `hook_id` to do so."""
        body = {
            "active": True,
            "events": list(events),
            "config": {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"},
        }
        if self._platform == "forgejo":
            body["config"].pop("insecure_ssl")
            body["branch_filter"] = ""
        if hook_id is None:
            kind = {"type": "gitea"} if self._platform == "forgejo" else {"name": "web"}
            data = await self.request("POST", f"/repos/{repo}/hooks", json={**kind, **body})
        else:
            data = await self.request("PATCH", f"/repos/{repo}/hooks/{hook_id}", json=body)
        return _hook_from_payload(data)


def _hook_from_payload(data: Mapping[str, Any]) -> HookInfo:
    config = data.get("config") or {}
    last = data.get("last_response")
    last_response = None
    if isinstance(last, Mapping) and (last.get("code") is not None or last.get("status")):
        code = last.get("code")
        last_response = HookResponse(
            code=int(code) if isinstance(code, int) else None,
            status=str(last.get("status") or ""),
            message=str(last.get("message") or ""),
        )
    return HookInfo(
        id=int(data.get("id") or 0),
        url=str(config.get("url") or ""),
        events=tuple(str(event) for event in data.get("events") or ()),
        active=bool(data.get("active", False)),
        last_response=last_response,
    )


def _forgejo_workflow_status(data: Mapping[str, Any]) -> dict[str, Any]:
    status = str(data.get("status") or "").lower()
    if status in {"success", "failure", "cancelled", "skipped", "blocked"}:
        return {"status": "completed", "conclusion": status}
    return {"status": "in_progress" if status == "running" else status, "conclusion": data.get("conclusion")}


def forgejo_workflow_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """Shared projection for Forgejo Actions payloads and API results."""
    return {
        **_forgejo_workflow_status(data),
        "head_sha": data.get("commit_sha") or data.get("head_sha"),
        "head_branch": str(data.get("prettyref") or data.get("head_branch") or "")
        .removeprefix("refs/heads/")
        .removeprefix("refs/tags/"),
        "name": data.get("workflow_id") or data.get("name"),
    }


def _workflow_run_from_payload(data: Mapping[str, Any]) -> WorkflowRunInfo:
    return WorkflowRunInfo(
        id=int(data.get("id") or 0),
        name=str(data.get("name") or ""),
        event=str(data.get("event") or ""),
        status=str(data.get("status") or ""),
        conclusion=str(data["conclusion"]) if data.get("conclusion") is not None else None,
        head_branch=str(data["head_branch"]) if data.get("head_branch") is not None else None,
        head_sha=str(data.get("head_sha") or ""),
        html_url=str(data.get("html_url") or ""),
        run_attempt=int(data.get("run_attempt") or 1),
    )


def _workflow_job_from_payload(data: Mapping[str, Any]) -> WorkflowJobInfo:
    failed_steps = tuple(
        str(step.get("name") or "")
        for step in data.get("steps") or []
        if isinstance(step, Mapping) and step.get("conclusion") not in {"success", "skipped"}
    )
    return WorkflowJobInfo(
        id=int(data.get("id") or 0),
        run_id=int(data.get("run_id") or 0),
        name=str(data.get("name") or ""),
        status=str(data.get("status") or ""),
        conclusion=str(data["conclusion"]) if data.get("conclusion") is not None else None,
        html_url=str(data.get("html_url") or ""),
        failed_steps=failed_steps,
    )


def _release_from_payload(data: Mapping[str, Any]) -> ReleaseInfo:
    name = data.get("name")
    return ReleaseInfo(
        tag=str(data.get("tag_name") or ""),
        name=str(name) if name is not None else None,
        draft=bool(data.get("draft")),
        prerelease=bool(data.get("prerelease")),
        html_url=str(data.get("html_url") or ""),
        asset_names=tuple(
            str(asset.get("name") or "") for asset in data.get("assets") or [] if isinstance(asset, Mapping)
        ),
    )


def _repo_from_payload(data: Mapping[str, Any]) -> RepoInfo:
    return RepoInfo(
        full_name=str(data["full_name"]),
        default_branch=str(data["default_branch"]),
        clone_url=str(data["clone_url"]),
        private=bool(data.get("private", False)),
    )


def _issue_from_payload(repo: str, data: Mapping[str, Any]) -> IssueInfo:
    labels_raw = data.get("labels") or []
    labels = tuple(str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in labels_raw)
    user = data.get("user") or {}
    return IssueInfo(
        repo=repo,
        number=int(data["number"]),
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        state=str(data.get("state") or "open"),
        author=str(user.get("login") or ""),
        labels=labels,
        is_pull_request=data.get("pull_request") is not None,
        state_reason=str(data.get("state_reason") or ""),
    )


def _review_comment_from_payload(data: Mapping[str, Any], *, forgejo: bool = False) -> ReviewCommentInfo:
    keys = ("line", "position", "original_line", "original_position") if forgejo else ("line", "original_line")
    line = next((value for key in keys if isinstance(value := data.get(key), int) and value > 0), None)
    return ReviewCommentInfo(
        id=int(data.get("id") or 0),
        author=str((data.get("user") or {}).get("login") or ""),
        body=str(data.get("body") or ""),
        path=str(data.get("path") or ""),
        line=line,
        created_at=str(data.get("created_at") or ""),
    )


def _pr_review_from_payload(data: Mapping[str, Any]) -> PullRequestReviewInfo:
    user = data.get("user") or {}
    body = str(data.get("body") or data.get("content") or "").strip()
    return PullRequestReviewInfo(
        id=int(data.get("id") or 0),
        author=str(user.get("login") or "") if isinstance(user, Mapping) else "",
        body=body,
        state=str(data.get("state") or ""),
        submitted_at=str(data.get("submitted_at") or data.get("created_at") or ""),
    )


def _summary_from_item(repo: str, item: Mapping[str, Any]) -> IssueSummary:
    """Build an `IssueSummary` from a REST issue object (list or search shape)."""
    user = item.get("user") or {}
    labels_raw = item.get("labels") or []
    return IssueSummary(
        repo=repo,
        number=int(item["number"]),
        title=str(item.get("title") or ""),
        state=str(item.get("state") or "open"),
        author=str(user.get("login") or ""),
        labels=tuple(str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in labels_raw),
        comments=int(item.get("comments") or 0),
        updated_at=str(item.get("updated_at") or ""),
        created_at=str(item.get("created_at") or ""),
        html_url=str(item.get("html_url") or ""),
        state_reason=str(item.get("state_reason") or ""),
        is_pull_request=item.get("pull_request") is not None,
    )


def index_entry_from_issue_object(repo: str, item: Mapping[str, Any]) -> IssueIndexEntry:
    """Build an `IssueIndexEntry` from a REST *issue-shaped* object.

    Accepts both plain issues and the issue representation of a PR (webhook
    `issues`/`issue_comment` payloads, `/repos/{repo}/issues` items): PRs carry
    a `pull_request` sub-object holding `merged_at`.
    """
    user = item.get("user") or {}
    labels_raw = item.get("labels") or []
    pr_obj = item.get("pull_request")
    is_pr = pr_obj is not None
    merged_at = str(pr_obj.get("merged_at") or "") if isinstance(pr_obj, Mapping) else ""
    return IssueIndexEntry(
        repo=repo,
        number=int(item["number"]),
        is_pull_request=is_pr,
        title=str(item.get("title") or ""),
        body=str(item.get("body") or ""),
        state=str(item.get("state") or "open"),
        state_reason=str(item.get("state_reason") or ""),
        merged_at=merged_at,
        author=str(user.get("login") or ""),
        labels=tuple(str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in labels_raw),
        comments=int(item.get("comments") or 0),
        created_at=str(item.get("created_at") or ""),
        updated_at=str(item.get("updated_at") or ""),
        html_url=str(item.get("html_url") or ""),
    )


def index_entry_from_pr_object(repo: str, item: Mapping[str, Any]) -> IssueIndexEntry:
    """Build an `IssueIndexEntry` from a REST *pull-request-shaped* object
    (webhook `pull_request*` payloads), where `merged_at` sits at the top level.
    """
    user = item.get("user") or {}
    labels_raw = item.get("labels") or []
    return IssueIndexEntry(
        repo=repo,
        number=int(item["number"]),
        is_pull_request=True,
        title=str(item.get("title") or ""),
        body=str(item.get("body") or ""),
        state=str(item.get("state") or "open"),
        state_reason="",
        merged_at=str(item.get("merged_at") or ""),
        author=str(user.get("login") or ""),
        labels=tuple(str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in labels_raw),
        comments=int(item.get("comments") or 0),
        created_at=str(item.get("created_at") or ""),
        updated_at=str(item.get("updated_at") or ""),
        html_url=str(item.get("html_url") or ""),
    )


def _pr_file_from_payload(data: Mapping[str, Any]) -> PullRequestFileInfo:
    return PullRequestFileInfo(
        path=str(data.get("filename") or data.get("path") or ""),
        status=str(data.get("status") or ""),
        additions=int(data.get("additions") or 0),
        deletions=int(data.get("deletions") or 0),
        patch=str(data.get("patch") or ""),
        previous_path=str(data.get("previous_filename") or ""),
    )


def _pr_from_payload(repo: str, data: Mapping[str, Any]) -> PullRequestInfo:
    head = data.get("head") or {}
    base = data.get("base") or {}
    user = data.get("user") or {}
    head_repo = head.get("repo") if isinstance(head, Mapping) else None
    return PullRequestInfo(
        repo=repo,
        number=int(data["number"]),
        html_url=str(data["html_url"]),
        head_ref=str(head.get("ref") or "") if isinstance(head, Mapping) else "",
        base_ref=str(base.get("ref") or "") if isinstance(base, Mapping) else "",
        state=str(data.get("state") or "open"),
        author=str(user.get("login") or "") if isinstance(user, Mapping) else "",
        head_repo=str(head_repo.get("full_name") or "") if isinstance(head_repo, Mapping) else "",
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        head_sha=str(head.get("sha") or "") if isinstance(head, Mapping) else "",
        draft=bool(data.get("draft")),
    )


def _comment_from_payload(data: Mapping[str, Any]) -> CommentInfo:
    user = data.get("user") or {}
    return CommentInfo(
        id=int(data["id"]),
        author=str(user.get("login") or ""),
        body=str(data.get("body") or ""),
        created_at=str(data.get("created_at") or ""),
    )


def _reaction_from_payload(data: Mapping[str, Any]) -> ReactionInfo:
    user = data.get("user") or {}
    return ReactionInfo(
        content=str(data.get("content") or ""),
        user_login=str(user.get("login") or "") if isinstance(user, Mapping) else "",
        user_type=str(user.get("type") or "") if isinstance(user, Mapping) else "",
    )


def parse_issue_payload(payload: Mapping[str, Any], *, repo: RepoInfo | None = None) -> tuple[RepoInfo, IssueInfo]:
    """Build typed records from a webhook payload, using fetched metadata when given."""
    if repo is None:
        repo = _repo_from_payload(payload["repository"])
    issue = _issue_from_payload(repo.full_name, payload["issue"])
    return repo, issue


__all__ = [
    "ACCEPT",
    "API_VERSION",
    "CommentInfo",
    "GitHubClient",
    "GitHubError",
    "HookInfo",
    "HookResponse",
    "IssueIndexEntry",
    "IssueInfo",
    "IssueSummary",
    "ReleaseInfo",
    "PullRequestFileInfo",
    "PullRequestInfo",
    "PullRequestReviewInfo",
    "ReactionInfo",
    "RepoAccess",
    "RepoInfo",
    "RepoInvitation",
    "ReviewCommentInfo",
    "UserInfo",
    "WEBHOOK_EVENTS",
    "WorkflowJobInfo",
    "WorkflowRunInfo",
    "index_entry_from_issue_object",
    "index_entry_from_pr_object",
    "parse_issue_payload",
]
