"""Low-level git primitives with ephemeral PAT injection.

The PAT is supplied through `git --config-env=http.<url>.extraHeader=ENVVAR`
when a verified HTTPS remote is known, or the legacy global `http.extraHeader`
path for older direct callers. Git expands the env var inside the spawned
process; the secret never appears in argv visible to other UIDs via
`/proc/<pid>/cmdline`.

Used by:
- `robomp.sandbox.LocalGitTransport` for in-process git operations when no
  proxy is configured.
- `robomp.proxy.server` for proxied operations on the gh-proxy side.
"""

from __future__ import annotations

import base64
import grp
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger(__name__)

# Per-call env var name. `git --config-env` reads the header value from this
# env entry inside the spawned process — never persisted into `.git/config`.
AUTH_ENV_VAR = "ROBOMP_GIT_HTTP_AUTH"
_TOKEN_ALLOWED_PROTOCOLS = "https"
_TOKEN_SAFE_CONFIG = [
    "protocol.allow=never",
    "protocol.https.allow=always",
    "protocol.http.allow=never",
    "protocol.git.allow=never",
    "protocol.ssh.allow=never",
    "protocol.file.allow=never",
    "protocol.ext.allow=never",
    "credential.helper=",
    "core.askPass=",
    "http.proxy=",
    "http.sslVerify=true",
    "http.extraHeader=",
    "http.followRedirects=false",
    "submodule.recurse=false",
    "fetch.recurseSubmodules=false",
]
SECRET_ENV_KEYS: tuple[str, ...] = (
    AUTH_ENV_VAR,
    "GITHUB_TOKEN",
    "FORGEJO_TOKEN",
    "GH_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "ROBOMP_WEBHOOK_TOKEN",
    "ROBOMP_REPLAY_TOKEN",
    "ROBOMP_GH_PROXY_HMAC_KEY",
)
"""Secrets that no child process may inherit: agents, repo commands and git all run code a PR can influence."""

# Repo config that makes git run a program during ordinary commands.
_INERT_GIT_CONFIG = (("core.hooksPath", os.devnull), ("core.fsmonitor", "false"))


def drop_secret_env() -> None:
    """Remove secrets from this process's environment once settings hold them, so no child can inherit them."""
    for key in SECRET_ENV_KEYS:
        os.environ.pop(key, None)


def _scrubbed_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in SECRET_ENV_KEYS:
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    return env


def git_env(safe_directory: Path | None = None) -> dict[str, str]:
    """Environment for git run by the orchestrator itself: no secrets, no hooks, no fsmonitor.

    `safe_directory` whitelists a repo owned by another uid. Root never runs
    git inside a repo: pools have their own user (`pool_run_kwargs`), and git
    in a checkout runs as its slot.
    """
    env = _scrubbed_git_env()
    for key, value in _INERT_GIT_CONFIG:
        _append_git_config(env, key, value)
    if safe_directory is not None:
        _append_safe_directory(env, safe_directory)
    return env


# git matches `http.<url>.*` / `credential.<url>.*` against the FULL request
# URL, and the longest path-prefix wins — so a base-only override loses to an
# agent-planted repo-local key like `http.<url>/info/refs.proxy=http://evil`,
# which would route the token-bearing fetch through an attacker proxy and read
# the injected Authorization header. Override every git smart-HTTP request path
# the fetch/push can actually hit. The set is exhaustive: a repo-local key
# longer than the real request path can't match it, and `GIT_CONFIG_SYSTEM`/
# `GLOBAL` are already nulled, so repo-local `.git/config` is the only competing
# source. We blank `proxy` and force `sslVerify=true` — no proxy plus verified
# TLS leaves no interception point, so the PAT can't be captured — and blank
# `credential.helper` (a forced 401 would otherwise run a repo-configured
# `!cmd` helper with the PAT still in the environment). We deliberately do NOT
# touch `sslCAInfo`/`sslCAPath`: blanking them makes libcurl fail with "error
# setting certificate verify locations" before any TLS, breaking every real
# github fetch; and with the proxy neutralized an attacker-set CA only yields a
# self-inflicted fetch failure, never interception. `extraHeader` is blanked
# only at the base — the real header is injected right after via `--config-env`,
# and a path-scoped blank would strip it (auth failure).
_GIT_SMART_HTTP_PATHS = ("", "/info", "/info/refs", "/git-upload-pack", "/git-receive-pack")


def _token_url_safe_config(auth_url: str | None) -> list[str]:
    if auth_url is None:
        return []
    items: list[str] = []
    for suffix in _GIT_SMART_HTTP_PATHS:
        scoped = f"{auth_url}{suffix}"
        items += [
            f"http.{scoped}.proxy=",
            f"http.{scoped}.sslVerify=true",
            f"credential.{scoped}.helper=",
        ]
    items.append(f"http.{auth_url}.extraHeader=")
    return items


def _http_extra_header_key(auth_url: str | None) -> str:
    if auth_url is None:
        return "http.extraHeader"
    return f"http.{auth_url}.extraHeader"


_CRED_URL = re.compile(r"(https?://)([^:/@\s]+):([^@/\s]+)@")

_SHARED_OMP_GID = 2000
_AGENT_HOME = Path("/srv/agent-home")


def _slot_permissions_active(slot_uid: int | None) -> bool:
    return slot_uid is not None and platform.system() == "Linux" and os.geteuid() == 0


def _slot_subprocess_kwargs(slot_uid: int | None) -> dict[str, Any]:
    if not _slot_permissions_active(slot_uid):
        return {}
    assert slot_uid is not None
    try:
        gid = grp.getgrnam(os.environ.get("ROBOMP_SLOT_GROUP", "omp")).gr_gid
    except KeyError:
        gid = _SHARED_OMP_GID
    return {"user": slot_uid, "group": slot_uid, "extra_groups": [gid], "umask": 0o002}


# Nothing in the pool user's environment may come from the agents' shared HOME.
_POOL_USER_ENV = {"HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": os.devnull}


def pool_identity(pool_dir: Path) -> dict[str, Any]:
    """`subprocess` kwargs that drop to the clone pool's own unprivileged user.

    Only that user writes in a pool; slots read it through the group. Its id
    is the slot group's id, which the pool directory carries: never a slot's
    uid, so slots can neither signal nor trace it. Empty when this process
    cannot switch users or the pool has no slot group, i.e. when slots are off.
    """
    if platform.system() != "Linux" or os.geteuid() != 0 or not pool_dir.is_dir():
        return {}
    gid = pool_dir.stat().st_gid
    return {"user": gid, "group": gid, "extra_groups": [], "umask": 0o027} if gid else {}


def pool_run_kwargs(pool_dir: Path) -> dict[str, Any]:
    """`subprocess` kwargs for a git command in the clone pool: its user and a clean environment."""
    identity = pool_identity(pool_dir)
    return {"env": git_env(pool_dir) | (_POOL_USER_ENV if identity else {}), **identity}


def _append_git_config(env: dict[str, str], key: str, value: str) -> None:
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{count}"] = key
    env[f"GIT_CONFIG_VALUE_{count}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + 1)


def _append_safe_directory(env: dict[str, str], repo_dir: Path) -> None:
    _append_git_config(env, "safe.directory", str(repo_dir))


def _local_remote_safe_directory(remote_url: str, *, cwd: Path) -> Path | None:
    """Return a local filesystem remote path that git may need whitelisted."""
    raw = remote_url.strip()
    if not raw:
        return None
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        if parsed.netloc not in ("", "localhost"):
            return None
        return Path(parsed.path)
    if "://" in raw or re.match(r"^[^/\\s]+:", raw):
        return None
    path = Path(raw)
    return path if path.is_absolute() else (cwd / path).resolve()


def redact_credentials(text: str | None) -> str:
    """Strip `user:password@` from any embedded URL in `text`."""
    if not text:
        return text or ""
    return _CRED_URL.sub(r"\1***@", text)


def _redacted_cmd(cmd: list[str]) -> list[str]:
    return [redact_credentials(part) for part in cmd]


class GitCommandError(RuntimeError):
    """Wraps a failed git subprocess with credentials redacted from argv and stderr."""

    def __init__(self, cmd: list[str], returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = redact_credentials(stdout)
        self.stderr = redact_credentials(stderr)
        self.cmd = _redacted_cmd(cmd)
        msg = self.stderr.strip() or self.stdout.strip() or f"exit {returncode}"
        super().__init__(f"git {' '.join(self.cmd[1:])} failed: {msg}")


def _basic_auth_header(token: str, username: str = "x-access-token") -> str:
    """Build the `Authorization: Basic …` header value for a PAT.

    GitHub accepts `x-access-token:<PAT>` over HTTPS Basic auth; that form
    works for fine-grained tokens, classic PATs, and GitHub App installation
    tokens alike.
    """
    raw = f"{username}:{token}".encode()
    return f"Authorization: Basic {base64.b64encode(raw).decode('ascii')}"


CLONE_TIMEOUT_SECONDS = 900.0
"""Cap on cloning a pool: one full download of a repository, much longer than any later fetch."""

_DEFAULT_GIT_TIMEOUT_SECONDS = 120.0
"""Hard wall-clock cap on any one `git` invocation. Overridable per-call.

A hung child (auth prompt, network stall, server-side packfile generation
that never finishes) MUST NOT pin the calling thread forever — especially
when the gh-proxy invokes `_run_git` from an executor and bounds its OWN
wait via `asyncio.wait_for`. The asyncio bound returns control to the
event loop, but only this `timeout=` + kill below frees the OS process.
"""


def _run_git(
    args: list[str],
    *,
    cwd: Path | None,
    token: str | None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    safe_directory: Path | None = None,
    user: int | None = None,
    group: int | None = None,
    extra_groups: list[int] | tuple[int, ...] | None = None,
    umask: int | None = None,
    timeout: float | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `git <args>` with optional PAT injection via `--config-env`.

    When `auth_url` is supplied, the PAT header is scoped to that exact
    HTTPS URL (`http.<url>.extraHeader`) and git is restricted to the HTTPS
    transport. That keeps a token-bearing invocation from handing the header
    to another host, following `url.*.insteadOf` to `ext::`/ssh/file helpers,
    or running workspace hooks with the token in the environment.

    A returncode of 0 returns the populated `CompletedProcess`. Non-zero exit
    returns the same shape; callers either `_check` it or inspect manually
    (e.g. when probing for ref existence). Stdout/stderr are always
    credential-redacted before being returned.
    """
    env = _scrubbed_git_env()
    if user is not None and _AGENT_HOME.is_dir():
        env["HOME"] = str(_AGENT_HOME)
    if extra_env:
        env.update(extra_env)
    if safe_directory is not None:
        _append_safe_directory(env, safe_directory)

    cmd: list[str] = ["git", "-c", "protocol.ext.allow=never"]
    for key, value in _INERT_GIT_CONFIG:
        cmd.extend(["-c", f"{key}={value}"])
    if token:
        env[AUTH_ENV_VAR] = _basic_auth_header(token, git_auth_username or "x-access-token")
        if auth_url is not None:
            env["GIT_ALLOW_PROTOCOL"] = _TOKEN_ALLOWED_PROTOCOLS
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            env["GIT_CONFIG_SYSTEM"] = os.devnull
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            for item in [*_TOKEN_SAFE_CONFIG, *_token_url_safe_config(auth_url)]:
                cmd.extend(["-c", item])
        cmd.extend(["--config-env", f"{_http_extra_header_key(auth_url)}={AUTH_ENV_VAR}"])
    cmd.extend(args)
    log.debug("git", extra={"cmd": _redacted_cmd(cmd), "cwd": str(cwd) if cwd else None})
    effective_timeout = _DEFAULT_GIT_TIMEOUT_SECONDS if timeout is None else timeout
    subprocess_kwargs: dict[str, Any] = {}
    if user is not None:
        subprocess_kwargs["user"] = user
    if group is not None:
        subprocess_kwargs["group"] = group
    if extra_groups is not None:
        subprocess_kwargs["extra_groups"] = extra_groups
    if umask is not None:
        subprocess_kwargs["umask"] = umask
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
            input=input,
            **subprocess_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        # `subprocess.run` already kills the direct child when the timeout
        # fires, but we explicitly re-raise as `GitCommandError` so callers
        # don't have to special-case `TimeoutExpired` alongside the regular
        # non-zero-exit error path. 124 mirrors GNU `timeout`.
        stdout = redact_credentials(exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr_msg = f"git timed out after {effective_timeout:.0f}s: {' '.join(_redacted_cmd(cmd))}"
        raise GitCommandError(cmd, 124, stdout, stderr_msg) from exc
    if proc.stdout:
        proc.stdout = redact_credentials(proc.stdout)
    if proc.stderr:
        proc.stderr = redact_credentials(proc.stderr)
    return proc


def _check(proc: subprocess.CompletedProcess[str], cmd: list[str]) -> subprocess.CompletedProcess[str]:
    if proc.returncode != 0:
        raise GitCommandError(cmd, proc.returncode, proc.stdout, proc.stderr)
    return proc


def _run_pool_git(
    args: list[str],
    pool_dir: Path,
    *,
    token: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """`_run_git` in a clone pool, as the pool's own user (see `pool_identity`)."""
    identity = pool_identity(pool_dir)
    return _run_git(
        args,
        cwd=cwd or pool_dir,
        token=token,
        auth_url=auth_url,
        git_auth_username=git_auth_username,
        extra_env={**(extra_env or {}), **(_POOL_USER_ENV if identity else {})},
        safe_directory=pool_dir,
        timeout=timeout,
        **identity,
    )


def _explicit_remote_env(remote_url: str | None, *, cwd: Path) -> dict[str, str] | None:
    if remote_url is None:
        return None
    local_remote = _local_remote_safe_directory(remote_url, cwd=cwd)
    if local_remote is None:
        return None
    env: dict[str, str] = {}
    _append_safe_directory(env, local_remote)
    return env


def _branch_refspec(ref: str) -> str:
    if ":" in ref or ref.startswith("refs/") and not ref.startswith("refs/heads/"):
        return ref
    branch = ref.removeprefix("refs/heads/")
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}"


# ---------- Public primitives ----------


def clone(
    target: Path,
    *,
    clone_url: str,
    default_branch: str,
    token: str | None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
) -> None:
    """Fresh full `git clone` into `target`, as the pool's user.

    Full, so that every checkout reads history from here: a partial clone makes
    each of them download old file versions one by one, without credentials.

    Checkouts borrow the pool's objects, also ones no pool ref reaches any
    more, so its garbage collection never deletes any; it packs those apart.

    `target` only appears once the clone is complete. What an interrupted one
    leaves behind is thrown away by the next.
    """
    target = target.absolute()
    staging = target.with_name(f".{target.name}.new")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700, parents=True)
    if identity := pool_identity(staging):
        os.chown(staging, identity["user"], identity["group"])
        staging.chmod(0o2750)
    args = [
        "clone",
        "-c",
        "gc.pruneExpire=never",
        "-c",
        "gc.cruftPacks=true",
        "--no-tags",
        "--branch",
        default_branch,
        clone_url,
        str(staging),
    ]
    _check(
        _run_pool_git(
            args,
            staging,
            cwd=target.parent,
            token=token,
            auth_url=auth_url,
            git_auth_username=git_auth_username,
            timeout=CLONE_TIMEOUT_SECONDS,
        ),
        ["git", *args],
    )
    staging.rename(target)


def fetch_prune(
    repo_dir: Path,
    *,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
) -> None:
    """Refresh `refs/remotes/origin/*` on the shared pool clone.

    When `remote_url` is supplied the fetch bypasses on-disk `origin` and uses
    an explicit branch refspec so checkout and push-lease logic still see
    fresh `refs/remotes/origin/*`.
    """
    extra_env = _explicit_remote_env(remote_url, cwd=repo_dir)
    args = (
        ["fetch", "--prune", "origin"]
        if remote_url is None
        else [
            "fetch",
            "--prune",
            "--no-tags",
            remote_url,
            "+refs/heads/*:refs/remotes/origin/*",
        ]
    )
    _check(
        _run_pool_git(
            args, repo_dir, token=token, auth_url=auth_url, git_auth_username=git_auth_username, extra_env=extra_env
        ),
        ["git", *args],
    )


def fetch_ref(
    repo_dir: Path,
    ref: str,
    *,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
) -> None:
    """Fetch ``<ref>`` from origin.

    Best-effort: a failure is logged and swallowed because the caller still
    attempts the checkout, whose error about a stale ref is more actionable
    than this fetch's ever could be.
    """
    remote = remote_url or "origin"
    extra_env = _explicit_remote_env(remote_url, cwd=repo_dir)
    args = ["fetch", "--no-tags", remote, _branch_refspec(ref) if remote_url else ref]
    proc = _run_pool_git(
        args, repo_dir, token=token, auth_url=auth_url, git_auth_username=git_auth_username, extra_env=extra_env
    )
    if proc.returncode != 0:
        log.debug("fetch_ref non-fatal failure", extra={"ref": ref, "stderr": proc.stderr})


_UNSAFE_REF_BODY_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def validate_fetch_ref(ref: str) -> str:
    """Accept Git-valid branch names minus refspec/option-injectable characters."""
    body = ref.removeprefix("refs/heads/")
    if (
        not body
        or body.startswith(("-", "/"))
        or body.endswith(("/", ".", ".lock"))
        or "//" in body
        or ".." in body
        or "@{" in body
        or body == "@"
        or any(part.startswith(".") or part.endswith(".lock") for part in body.split("/"))
        or _UNSAFE_REF_BODY_RE.search(body)
    ):
        raise ValueError("invalid ref")
    return ref


def fetch_pr_head(
    repo_dir: Path,
    pr_number: int,
    *,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
    head_ref: str | None = None,
    head_sha: str | None = None,
    same_repo: bool = False,
) -> None:
    """Fetch the PR head into ``FETCH_HEAD``, falling back to a verified same-repo branch.

    Raises ``GitCommandError`` when fetching or SHA verification fails.
    """
    if pr_number <= 0:
        raise ValueError(f"invalid pr_number={pr_number!r}")
    remote = remote_url or "origin"
    extra_env = _explicit_remote_env(remote_url, cwd=repo_dir)
    ref = f"refs/pull/{pr_number}/head" if remote_url else f"pull/{pr_number}/head"
    args = ["fetch", "--no-tags", remote, ref]
    try:
        _check(
            _run_pool_git(
                args, repo_dir, token=token, auth_url=auth_url, git_auth_username=git_auth_username, extra_env=extra_env
            ),
            ["git", *args],
        )
    except GitCommandError as exc:
        # The fallback fetches a branch named by the (webhook-supplied) PR
        # payload, so it is only eligible when we can verify the result:
        # same-repo PR, present head ref, present head SHA. Anything else
        # keeps the original failure.
        if "couldn't find remote ref" not in exc.stderr or not same_repo or not head_ref or not head_sha:
            raise
        validate_fetch_ref(head_ref)
        log.warning("PR head ref unavailable; fetching same-repo branch", extra={"pr": pr_number, "head_ref": head_ref})
        args = ["fetch", "--no-tags", remote, "--", f"refs/heads/{head_ref}"]
        try:
            _check(
                _run_pool_git(
                    args,
                    repo_dir,
                    token=token,
                    auth_url=auth_url,
                    git_auth_username=git_auth_username,
                    extra_env=extra_env,
                ),
                ["git", *args],
            )
        except GitCommandError as fallback_exc:
            raise GitCommandError(
                fallback_exc.cmd,
                fallback_exc.returncode,
                fallback_exc.stdout,
                f"{exc.stderr}\nBranch fallback failed: {fallback_exc.stderr}",
            ) from fallback_exc
        probe_args = ["rev-parse", "FETCH_HEAD"]
        probe = _run_pool_git(probe_args, repo_dir)
        _check(probe, ["git", *probe_args])
        if probe.stdout.strip() != head_sha:
            raise GitCommandError(
                ["git", *probe_args],
                1,
                probe.stdout,
                f"PR head SHA mismatch: expected {head_sha}, fetched {probe.stdout.strip()}",
            ) from None


@dataclass(slots=True, frozen=True)
class PushResult:
    head: str
    branch: str


@dataclass(slots=True, frozen=True)
class DirtyState:
    """Summary of the workspace's uncommitted + unpushed state.

    `uncommitted` counts entries from `git status --porcelain`. `unpushed`
    counts commits in `HEAD` not reachable from any `origin/*` ref — i.e.
    commits that would be lost if the workspace were thrown away. `summary`
    is a human-friendly multi-line description for embedding in a reminder
    prompt; empty when both counts are zero.
    """

    uncommitted: int
    unpushed: int
    summary: str

    @property
    def is_dirty(self) -> bool:
        return self.uncommitted > 0 or self.unpushed > 0


class HeadDriftError(GitCommandError):
    """Raised when `expected_head` no longer matches the current HEAD.

    Defends against an attacker landing a commit between the orchestrator's
    preflight gates and the actual push.
    """


def rev_parse_head(
    repo_dir: Path,
    *,
    safe_directory: Path | None = None,
    user: int | None = None,
    group: int | None = None,
    extra_groups: list[int] | tuple[int, ...] | None = None,
    umask: int | None = None,
) -> str:
    """Return the SHA of HEAD or raise GitCommandError."""
    args = ["rev-parse", "HEAD"]
    proc = _run_git(
        args,
        cwd=repo_dir,
        token=None,
        safe_directory=safe_directory,
        user=user,
        group=group,
        extra_groups=extra_groups,
        umask=umask,
    )
    if proc.returncode != 0:
        raise GitCommandError(["git", *args], proc.returncode, proc.stdout, proc.stderr)
    return proc.stdout.strip()


def inspect_dirty_state(
    repo_dir: Path,
    *,
    slot_uid: int | None = None,
    safe_directory: Path | None = None,
) -> DirtyState:
    """Probe the worktree at `repo_dir` for uncommitted/unpushed work.

    Returns a {@link DirtyState}. Errors from the underlying git invocations
    are swallowed — the caller treats "we couldn't tell" as clean so a broken
    git binary can't pin the agent in a reminder loop forever.
    """
    slot_kwargs = _slot_subprocess_kwargs(slot_uid)
    uncommitted = 0
    uncommitted_sample: list[str] = []
    status = _run_git(
        ["status", "--porcelain=v1", "--untracked-files=normal"],
        cwd=repo_dir,
        token=None,
        safe_directory=safe_directory,
        **slot_kwargs,
    )
    if status.returncode == 0 and status.stdout.strip():
        lines = status.stdout.splitlines()
        uncommitted = len(lines)
        uncommitted_sample = lines[:10]

    unpushed = 0
    unpushed_sample: list[str] = []
    count = _run_git(
        ["rev-list", "--count", "HEAD", "--not", "--remotes=origin"],
        cwd=repo_dir,
        token=None,
        safe_directory=safe_directory,
        **slot_kwargs,
    )
    if count.returncode == 0:
        try:
            unpushed = int(count.stdout.strip() or "0")
        except ValueError:
            unpushed = 0
    if unpushed > 0:
        log_proc = _run_git(
            ["log", f"--max-count={min(unpushed, 5)}", "--oneline", "HEAD", "--not", "--remotes=origin"],
            cwd=repo_dir,
            token=None,
            safe_directory=safe_directory,
            **slot_kwargs,
        )
        if log_proc.returncode == 0:
            unpushed_sample = [line for line in log_proc.stdout.splitlines() if line.strip()]

    if uncommitted == 0 and unpushed == 0:
        return DirtyState(uncommitted=0, unpushed=0, summary="")

    parts: list[str] = []
    if uncommitted:
        more = f"\n… and {uncommitted - len(uncommitted_sample)} more" if uncommitted > len(uncommitted_sample) else ""
        parts.append(f"Uncommitted changes ({uncommitted}):\n" + "\n".join(uncommitted_sample) + more)
    if unpushed:
        log_text = "\n".join(unpushed_sample) if unpushed_sample else "(no log available)"
        parts.append(f"Unpushed commits ({unpushed}):\n{log_text}")
    return DirtyState(uncommitted=uncommitted, unpushed=unpushed, summary="\n\n".join(parts))


def _verified_head(repo_dir: Path, expected_head: str | None, slot_uid: int | None) -> str:
    """The checkout's HEAD, read as its slot; raises `HeadDriftError` unless it is `expected_head`."""
    slot_kwargs = _slot_subprocess_kwargs(slot_uid)
    head = rev_parse_head(repo_dir, safe_directory=repo_dir if slot_kwargs else None, **slot_kwargs)
    if expected_head and head != expected_head:
        raise HeadDriftError(
            ["git", "push"],
            128,
            "",
            f"HEAD changed since preflight ({expected_head[:12]} → {head[:12]}); aborting push.",
        )
    return head


def _import_commits(repo_dir: Path, pool_dir: Path, head: str, slot_uid: int | None) -> None:
    """Copy `head` and whatever the pool lacks of its history from a checkout into the pool.

    Nothing but a pack crosses over: the slot's git writes it, the pool's user
    indexes it. A checkout's config and refs belong to its slot, so nobody
    else opens that repository.
    """
    if repo_dir == pool_dir:
        return
    known = ["for-each-ref", "--format=^%(objectname)", "refs/remotes/origin"]
    exclude = _check(_run_pool_git(known, pool_dir), ["git", *known]).stdout
    pack = ["git", "pack-objects", "--revs", "--stdout", "-q"]
    index = ["git", "index-pack", "--stdin"]
    with tempfile.TemporaryFile() as file:
        for cmd, options in (
            (
                pack,
                {
                    "cwd": repo_dir,
                    "input": f"{head}\n{exclude}",
                    "stdout": file,
                    "env": git_env(repo_dir),
                    **_slot_subprocess_kwargs(slot_uid),
                },
            ),
            (
                index,
                {"cwd": pool_dir, "stdin": file, "stdout": subprocess.DEVNULL, **pool_run_kwargs(pool_dir)},
            ),
        ):
            file.seek(0)
            try:
                proc = subprocess.run(
                    cmd,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                    timeout=_DEFAULT_GIT_TIMEOUT_SECONDS,
                    **options,
                )
            except subprocess.TimeoutExpired as exc:
                raise GitCommandError(cmd, 124, "", f"timed out after {_DEFAULT_GIT_TIMEOUT_SECONDS:.0f}s") from exc
            if proc.returncode != 0:
                raise GitCommandError(cmd, proc.returncode, "", redact_credentials(proc.stderr))


def _track_push(git: Callable[[list[str]], subprocess.CompletedProcess[str]], branch: str, head: str) -> None:
    """Point `origin/<branch>` at the pushed commit. The push itself stands, so a failure is only logged."""
    proc = git(["update-ref", f"refs/remotes/origin/{branch}", head])
    if proc.returncode != 0:
        log.warning(
            "failed to refresh remote-tracking ref after push", extra={"branch": branch, "stderr": proc.stderr[:500]}
        )


def _push_from_pool(
    pool_dir: Path,
    options: list[str],
    refspecs: list[str],
    *,
    token: str | None,
    remote_url: str | None,
    auth_url: str | None,
    git_auth_username: str | None,
) -> None:
    """Run `git push` in the clone pool, never in a checkout.

    A slot owns its checkout's config, which is enough to send the PAT to
    another host (`curloptResolve` plus `sslCAInfo`).
    """
    if remote_url is None:
        extra_env: dict[str, str] | None = None
        origin = _run_pool_git(["remote", "get-url", "origin"], pool_dir)
        if origin.returncode == 0:
            local_remote = _local_remote_safe_directory(origin.stdout, cwd=pool_dir)
            if local_remote is not None:
                extra_env = {}
                _append_safe_directory(extra_env, local_remote)
    else:
        extra_env = _explicit_remote_env(remote_url, cwd=pool_dir)
    args = ["push", *options, remote_url or "origin", *refspecs]
    _check(
        _run_pool_git(
            args, pool_dir, token=token, auth_url=auth_url, git_auth_username=git_auth_username, extra_env=extra_env
        ),
        ["git", *args],
    )


@dataclass(slots=True, frozen=True)
class StagedPush:
    """A checkout's `HEAD` once the clone pool holds it: all a push needs, without the checkout."""

    head: str
    lease: str
    """The tip of origin's branch as the checkout last saw it; empty if there was none."""


def stage_push(
    repo_dir: Path,
    *,
    pool_dir: Path,
    branch: str,
    expected_head: str | None,
    slot_uid: int | None = None,
) -> StagedPush:
    """Copy the `HEAD` of checkout `repo_dir` into its clone pool, ready to be pushed from there.

    This runs git in the checkout, and a repository's own config can make git
    execute commands. It belongs where that slot's processes run anyway, never
    beside the forge token.

    Raises `HeadDriftError` when `expected_head` is given and `HEAD` is
    another commit: one raced in after the orchestrator's preflight.
    """
    head = _verified_head(repo_dir, expected_head, slot_uid)
    _import_commits(repo_dir, pool_dir, head, slot_uid)
    # The checkout's ref, not the pool's: other tasks refresh that one, which
    # would vouch for commits this checkout never saw.
    slot_kwargs = _slot_subprocess_kwargs(slot_uid)
    seen = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
        cwd=repo_dir,
        token=None,
        safe_directory=repo_dir if slot_kwargs else None,
        **slot_kwargs,
    )
    return StagedPush(head=head, lease=seen.stdout.strip() if seen.returncode == 0 else "")


def push_staged(
    pool_dir: Path,
    branch: str,
    staged: StagedPush,
    *,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
) -> None:
    """Push a staged commit from the pool to `branch`, optionally to an explicit URL.

    It only succeeds while origin's branch is still `staged.lease` (empty: does
    not exist). The bot may rewrite its own history, for example to fix a
    commit's author, but never replaces commits its checkout did not see.
    """
    _push_from_pool(
        pool_dir,
        [f"--force-with-lease=refs/heads/{branch}:{staged.lease}"],
        [f"{staged.head}:refs/heads/{branch}"],
        token=token,
        remote_url=remote_url,
        auth_url=auth_url,
        git_auth_username=git_auth_username,
    )
    _track_push(lambda args: _run_pool_git(args, pool_dir), branch, staged.head)


def push_release_staged(
    pool_dir: Path,
    branch: str,
    tag: str,
    staged: StagedPush,
    *,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
) -> None:
    """Atomically fast-forward a release branch to a staged commit and force its tag there."""
    _push_from_pool(
        pool_dir,
        ["--atomic"],
        [f"{staged.head}:refs/heads/{branch}", f"+{staged.head}:refs/tags/{tag}"],
        token=token,
        remote_url=remote_url,
        auth_url=auth_url,
        git_auth_username=git_auth_username,
    )
    _track_push(lambda args: _run_pool_git(args, pool_dir), branch, staged.head)


def record_push(repo_dir: Path, branch: str, head: str, slot_uid: int | None = None) -> PushResult:
    """Tell the checkout that origin's `branch` is at `head` now, which is the lease of its next push."""
    slot_kwargs = _slot_subprocess_kwargs(slot_uid)
    safe_directory = repo_dir if slot_kwargs else None
    _track_push(
        lambda args: _run_git(args, cwd=repo_dir, token=None, safe_directory=safe_directory, **slot_kwargs),
        branch,
        head,
    )
    return PushResult(head=head, branch=branch)


def push(
    repo_dir: Path,
    *,
    pool_dir: Path,
    branch: str,
    expected_head: str | None,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
    slot_uid: int | None = None,
) -> PushResult:
    """Stage, push and record the `HEAD` of a checkout, for deploys without a separate proxy."""
    staged = stage_push(repo_dir, pool_dir=pool_dir, branch=branch, expected_head=expected_head, slot_uid=slot_uid)
    push_staged(
        pool_dir,
        branch,
        staged,
        token=token,
        remote_url=remote_url,
        auth_url=auth_url,
        git_auth_username=git_auth_username,
    )
    return record_push(repo_dir, branch, staged.head, slot_uid)


def push_release(
    repo_dir: Path,
    *,
    pool_dir: Path,
    branch: str,
    tag: str,
    expected_head: str,
    token: str | None,
    remote_url: str | None = None,
    auth_url: str | None = None,
    git_auth_username: str | None = None,
    slot_uid: int | None = None,
) -> PushResult:
    """Stage, push and record a release: its branch and its tag move to the same commit."""
    staged = stage_push(repo_dir, pool_dir=pool_dir, branch=branch, expected_head=expected_head, slot_uid=slot_uid)
    push_release_staged(
        pool_dir,
        branch,
        tag,
        staged,
        token=token,
        remote_url=remote_url,
        auth_url=auth_url,
        git_auth_username=git_auth_username,
    )
    return record_push(repo_dir, branch, staged.head, slot_uid)


__all__ = [
    "AUTH_ENV_VAR",
    "SECRET_ENV_KEYS",
    "DirtyState",
    "GitCommandError",
    "HeadDriftError",
    "PushResult",
    "clone",
    "drop_secret_env",
    "fetch_pr_head",
    "fetch_prune",
    "fetch_ref",
    "git_env",
    "inspect_dirty_state",
    "pool_identity",
    "pool_run_kwargs",
    "push",
    "push_release",
    "redact_credentials",
    "rev_parse_head",
]
