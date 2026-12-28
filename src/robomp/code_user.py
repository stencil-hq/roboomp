"""Run a contributor's code as a user of its own, in a copy of the checkout it may ruin.

Every slot has a second user. The agent runs as the slot's user; whatever a
pull request can influence (dependency installs, builds, tests) runs as this
one. It is in no shared group, so the agent's checkout, session and processes,
the clone pools, other tasks and robomp's own state are all closed to it. Its
environment is built from scratch rather than inherited, and holds no secret.

What it may write lives below `<data>/code/<slot uid>/` and goes when the task
ends. All its processes are killed after every command.

A host tool's thread can outlive the task that called it. So each task holds a
`Lease` on its slot's code user, and nothing starts without a valid one.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from robomp.config import CODE_UID_OFFSET
from robomp.git_ops import GitCommandError, git_env
from robomp.sandbox import (
    Workspace,
    _chown_workspace,
    _reap_slot,
    _safe_directory_env,
    _slot_git,
    _slot_permissions_active,
    _slot_subprocess_kwargs,
)

log = logging.getLogger(__name__)

_INHERITED_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
_MAX_OUTPUT_BYTES = 256 * 1024
_GIT_TIMEOUT = 300.0
# Commits handed over beyond those that separate the pull request from its base.
_EXTRA_HISTORY = 50


def code_uid(slot_uid: int) -> int:
    """The user that runs contributors' code for the slot `slot_uid`."""
    return slot_uid + CODE_UID_OFFSET


class LeaseExpired(RuntimeError):
    """The task this command belongs to is over."""


@dataclass(slots=True)
class _Tenancy:
    """Whose turn it is on one slot's code user."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    turn: int = 0


_TENANCIES: dict[int, _Tenancy] = {}


@dataclass(slots=True, frozen=True)
class Lease:
    """One task's right to use its slot's code user, until `clear` or the next `lease`."""

    slot_uid: int
    turn: int

    @contextmanager
    def held(self) -> Iterator[None]:
        """Keep the lease from ending meanwhile; raises `LeaseExpired` if it has."""
        tenancy = _TENANCIES[self.slot_uid]
        with tenancy.lock:
            if tenancy.turn != self.turn:
                raise LeaseExpired("this task is over")
            yield


def lease(slot_uid: int) -> Lease:
    """Take over a slot's code user, ending every earlier lease on it."""
    tenancy = _TENANCIES.setdefault(slot_uid, _Tenancy())
    with tenancy.lock:
        tenancy.turn += 1
        return Lease(slot_uid, tenancy.turn)


def _code_root(workspace_root: Path, slot_uid: int) -> Path:
    return workspace_root.parent / "code" / str(slot_uid)


def _identity(uid: int) -> dict[str, object]:
    return {"user": uid, "group": uid, "extra_groups": [], "umask": 0o022}


def base_env(workspace: Workspace) -> dict[str, str]:
    """What a command in the copy gets before the repo's own settings: nothing of the orchestrator's but the basics."""
    env = {key: os.environ[key] for key in _INHERITED_ENV if key in os.environ}
    return env | {"HOME": str(workspace.root / "home"), "GIT_TERMINAL_PROMPT": "0"}


def run(
    tenant: Lease, cmd: Sequence[str], *, cwd: Path, env: Callable[[], Mapping[str, str]], timeout: float | None
) -> subprocess.CompletedProcess[str]:
    """Run `cmd` as the code user and kill everything it started once it exits or `timeout` passes.

    `env` is called with the lease held, as it may create directories.

    Returns the end of its combined output as `stdout`; raises
    `subprocess.TimeoutExpired`, carrying the same. `subprocess.run` would not
    do: a process left in the background keeps the pipe open, and it would
    wait for that one even after the timeout.
    """
    uid = code_uid(tenant.slot_uid)
    with tenant.held():
        proc = subprocess.Popen(
            ["setpriv", "--no-new-privs", "--", *cmd],
            cwd=cwd,
            env=dict(env()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            **_identity(uid),
        )
    stream = proc.stdout
    assert stream is not None
    tail = bytearray()

    def drain() -> None:
        while chunk := os.read(stream.fileno(), 65536):
            tail.extend(chunk)
            del tail[:-_MAX_OUTPUT_BYTES]

    reader = threading.Thread(target=drain, name=f"code-user-{uid}", daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        # Whoever ended the lease has killed this command, and the user may
        # already be running another task's.
        with suppress(LeaseExpired), tenant.held():
            _reap_slot(uid)
        returncode = proc.wait()
        reader.join()
        stream.close()
    output = tail.decode("utf-8", errors="replace")
    if timed_out:
        assert timeout is not None
        raise subprocess.TimeoutExpired(list(cmd), timeout, output=output)
    return subprocess.CompletedProcess(list(cmd), returncode, output, "")


def clear(workspace_root: Path, slot_uid: int) -> None:
    """End a slot's code user: its lease, its processes, its files in `/tmp` and the like, and its copy."""
    if not _slot_permissions_active(slot_uid):
        return
    with lease(slot_uid).held():
        _wipe(workspace_root, slot_uid)


def _wipe(workspace_root: Path, slot_uid: int) -> None:
    _reap_slot(code_uid(slot_uid))
    # `rm` neither follows symlinks nor gives up on absurdly deep trees.
    root = _code_root(workspace_root, slot_uid)
    subprocess.run(["rm", "-rf", "--", str(root)], check=True, capture_output=True, timeout=_GIT_TIMEOUT)


def _fetch(source: Path, target: Workspace, slot_uid: int, refs: Iterable[str]) -> None:
    """Copy HEAD and `refs` of the slot's checkout into the empty repository of its code user.

    The history is cut off below their merge base. Neither user can open the
    other's repository: the slot's git serves the objects through a pipe.
    """
    repo_dir = target.repo_dir
    env = base_env(target)

    def git(*args: str, pass_fds: tuple[int, ...] = ()) -> None:
        cmd = ["git", *args]
        proc = subprocess.run(
            cmd,
            cwd=repo_dir,
            env=env,
            pass_fds=pass_fds,
            check=False,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            **_identity(code_uid(slot_uid)),
        )
        if proc.returncode != 0:
            raise GitCommandError(cmd, proc.returncode, proc.stdout, proc.stderr)

    listing = _slot_git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin"], source, slot_uid)
    known = set(listing.split())
    wanted = [ref for ref in dict.fromkeys(refs) if ref in known]
    apart = [int(_slot_git(["rev-list", "--count", f"HEAD...{ref}"], source, slot_uid)) for ref in wanted]
    depth = max(apart, default=0) + _EXTRA_HISTORY

    git("init", "-q")
    from_server, server_out = os.pipe()
    server_in, to_server = os.pipe()
    try:
        server = subprocess.Popen(
            ["git", "upload-pack", str(source / ".git")],
            cwd=source,
            env=git_env(source),
            stdin=server_in,
            stdout=server_out,
            stderr=subprocess.DEVNULL,
            **_slot_subprocess_kwargs(slot_uid),
        )
    except BaseException:
        os.close(from_server)
        os.close(to_server)
        raise
    finally:
        os.close(server_in)
        os.close(server_out)
    try:
        git(
            "fetch",
            "-q",
            "--no-tags",
            f"--depth={depth}",
            f"fd::{from_server},{to_server}",
            f"+HEAD:refs/heads/{target.branch}",
            *(f"+{ref}:{ref}" for ref in wanted),
            pass_fds=(from_server, to_server),
        )
    finally:
        os.close(from_server)
        os.close(to_server)
        server.kill()
        server.wait()
    git("checkout", "-q", target.branch)


def open_copy(workspace: Workspace, *, workspace_root: Path, slot_uid: int, refs: Iterable[str]) -> Workspace:
    """A fresh copy of the committed state of `workspace`, owned by the slot's code user.

    Call it with the slot's lease held.
    """
    _wipe(workspace_root, slot_uid)
    root = _code_root(workspace_root, slot_uid)
    root.parent.mkdir(mode=0o711, exist_ok=True)
    root.mkdir(mode=0o700)
    for name in ("repo", "home", ".omp-tmp", ".omp-xdg"):
        (root / name).mkdir()
    # Like a workspace, `root` stays root's, so its entries cannot be swapped.
    _chown_workspace(root, code_uid(slot_uid))
    copy = Workspace(
        root=root,
        repo_dir=root / "repo",
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=workspace.branch,
        repo_full_name=workspace.repo_full_name,
        issue_number=workspace.issue_number,
        profile=workspace.profile,
    )
    _fetch(workspace.repo_dir, copy, slot_uid, refs)
    return copy


def command_env(copy: Workspace, runtime_env: Mapping[str, str]) -> dict[str, str]:
    """`base_env` plus the repo's runtime overlay."""
    return base_env(copy) | runtime_env | _safe_directory_env(copy.repo_dir)


__all__ = ["Lease", "LeaseExpired", "clear", "code_uid", "command_env", "lease", "open_copy", "run"]
