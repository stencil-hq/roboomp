"""Per-issue workspace lifecycle: clone pool + one repository per checkout.

The remote-facing git operations (clone, fetch, push) go through a pluggable
`GitTransport` so a deploy can keep the PAT entirely in a separate `gh-proxy`
container. The default `LocalGitTransport` runs git in-process with ephemeral
PAT injection via `--config-env` (see `robomp.git_ops`); the `ProxyGitTransport`
in `robomp.proxy_client` forwards the same set of operations over HMAC RPC.

A checkout is a repository of its own that borrows the pool's objects
(`objects/info/alternates`) and copies its `origin/*` refs. Creating and
refreshing one stays local; no remote authentication required.

Permission model
----------------
There are four ownership zones on disk; do not let them blur:

1. **Workspace tree** (`/data/workspaces/<key>/`, holding `repo/`,
   `.omp-session/`, `context/`, `artifacts/`, `.omp-tmp/`, `.omp-xdg`):
   single-owner. The entries belong to the active slot UID/GID (`omp-N`) when
   slot isolation is enabled, otherwise to the orchestrator. Modes stay
   `u=rwX,g=rwX,o=` (effectively `0770` dirs / `0660` files).
   `<key>/` itself is root's and works as a gate: `_close_workspace` shuts
   every slot out while root prepares or deletes the tree and once a task is
   over, `_chown_workspace` hands the entries to a slot and lets it in. While
   it is open the slot can swap any path below the gate for a symlink, so root
   writes there only as that slot (`write_as_slot`, `_slot_subprocess_kwargs`).
2. **Clone pool** (`/data/workspaces/_pool/<owner>__<repo>/`): written only by
   its own unprivileged user, whose uid is the slot group's gid (default
   `omp`, 2000); slots read it through that group. A push copies commits in as
   a pack (`git_ops._import_commits`); nothing else flows back.
3. **Shared tool caches** (`[[workspace.shared_caches]]` in `robomp.toml`):
   multi-slot. Owned by `root:<slot_group>-cache` with setgid `02770` (`02775`
   with a `pr_check`); provisioned by the deploy (e.g. `entrypoint.sh`). With
   `per_slot = true` each slot UID gets a private `slot-<uid>` subdirectory
   instead.
4. **Agent HOME template** (`/srv/agent-home`): read-only, `root:root`
   `0755/0644`.

Tool caches that chmod/utime their own root cannot be shared across slots;
declare those as `[[workspace.private_caches]]` so they live under the
workspace-private XDG cache (zone 1), or as `per_slot` shared caches when they
are too expensive to rebuild for every issue (Cargo's target directory).
"""

from __future__ import annotations

import errno
import grp
import hashlib
import logging
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from robomp.artifact_cache import ArtifactCache
from robomp.artifact_cache import compute_key as artifact_compute_key
from robomp.git_ops import (
    GitCommandError,
    PushResult,
    git_env,
    pool_identity,
    pool_run_kwargs,
    redact_credentials,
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
from robomp.git_ops import (
    push as git_push,
)
from robomp.git_ops import (
    push_release as git_push_release,
)
from robomp.provision import toolchain_path_entries
from robomp.repo_config import RepoProfile, ToolchainConfig, WorkspaceConfig

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Workspace:
    """Resolved per-issue scratch space."""

    root: Path
    repo_dir: Path
    session_dir: Path
    context_dir: Path
    artifacts_dir: Path
    branch: str
    repo_full_name: str
    issue_number: int | str
    profile: RepoProfile | None = None
    # Shared caches a run on a contributor's PR reads in place; see `SharedCacheSpec.pr_check`.
    readable_caches: frozenset[str] = frozenset()

    @property
    def repro_dir(self) -> Path:
        return self.context_dir / "repro"

    @property
    def workspace_key(self) -> str:
        return workspace_key(self.repo_full_name, self.issue_number)


def _slug(text: str, *, length: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        cleaned = "issue"
    return cleaned[:length]


def _short_hex(seed: str | None = None) -> str:
    if seed:
        return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return secrets.token_hex(4)


def workspace_key(repo: str, number: int | str) -> str:
    return f"{repo.replace('/', '__')}__{number}"


def pool_path(workspace_root: Path, repo: str) -> Path:
    """Where `repo`'s shared clone lives."""
    return workspace_root / "_pool" / repo.replace("/", "__")


def _safe_directory_env(repo_dir: Path) -> dict[str, str]:
    """Return a Git config env overlay whitelisting ``repo_dir`` as safe."""
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(repo_dir),
    }


def make_branch(*, issue_number: int | str, title: str, seed: str | None = None, prefix: str = "farm") -> str:
    return f"{prefix}/{_short_hex(seed or f'{issue_number}-{title}')}/{_slug(title or f'issue-{issue_number}')}"


_BRANCH_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def validate_branch_slug(slug: object) -> str:
    """Return ``slug`` if it is a valid kebab-case branch slug, else raise.

    Rules: 1-50 chars, only ``[a-z0-9-]``, no leading/trailing hyphen, no
    double hyphen. Raises ``ValueError`` otherwise.
    """
    if not isinstance(slug, str) or not _BRANCH_SLUG_RE.fullmatch(slug) or len(slug) > 50:
        raise ValueError(
            f"invalid branch slug {slug!r}: expected kebab-case [a-z0-9-], 1-50 chars, no leading/trailing/double hyphen"
        )
    return slug


def rename_workspace_branch(
    workspace: Workspace,
    new_slug: str,
    *,
    pr_number: int | None = None,
    slot_uid: int | None = None,
    branch_prefix: str = "farm",
) -> str:
    """Rename the workspace's local branch to ``<branch_prefix>/<hex>/<new_slug>``.

    The 8-hex disambiguator stays untouched; only the trailing slug after
    the second `/` changes. Runs ``git branch -m`` in the checkout and
    mutates ``workspace.branch`` in place.

    Idempotent when the computed branch already matches ``workspace.branch``.
    Raises ``ValueError`` for syntactically invalid slugs or for a
    workspace whose branch isn't on the ``<branch_prefix>/<hex>/<slug>`` shape.
    Raises ``GitCommandError`` if the underlying ``git`` invocation fails
    (e.g. the target branch name is already taken).

    When ``pr_number`` is provided (non-None), the rename is a no-op: an
    open PR on origin still tracks ``workspace.branch``, and renaming it
    locally would orphan the PR by leaving its head on a branch that no
    longer receives pushes. The slug is still validated so callers see
    the same input errors as the rename path.
    """
    validate_branch_slug(new_slug)
    parts = workspace.branch.split("/", 2)
    if len(parts) != 3 or parts[0] != branch_prefix or not parts[1]:
        raise ValueError(f"refusing to rename non-{branch_prefix} branch {workspace.branch!r}")
    new_branch = f"{branch_prefix}/{parts[1]}/{new_slug}"
    if new_branch == workspace.branch:
        return new_branch
    if pr_number is not None:
        log.warning(
            "rename_workspace_branch skipped: PR #%d already tracks %r; refusing to rename to %r",
            pr_number,
            workspace.branch,
            new_branch,
        )
        return workspace.branch
    _slot_git(["branch", "-m", workspace.branch, new_branch], workspace.repo_dir, slot_uid)
    workspace.branch = new_branch
    return new_branch


# ---------- GitTransport (transport abstraction over clone/fetch/push) ----------


class GitTransport(Protocol):
    """Pluggable remote-facing git operations.

    Two implementations ship in-tree:
    - `LocalGitTransport`: in-process git with PAT injected per invocation.
    - `robomp.proxy_client.ProxyGitTransport`: forwards over HMAC RPC.
    """

    def clone_pool(self, *, repo: str, clone_url: str, default_branch: str, target: Path) -> None:
        """Fresh clone into `target`. `target` must not exist (or be empty)."""
        ...

    def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
        """`git fetch --prune origin` against the shared pool clone."""
        ...

    def fetch_base_ref(self, *, repo: str, pool_dir: Path, ref: str) -> None:
        """Best-effort `git fetch origin <ref>` to ensure the base branch is local."""
        ...

    def fetch_pr_head(
        self,
        *,
        repo: str,
        pool_dir: Path,
        pr_number: int,
        head_ref: str | None = None,
        head_sha: str | None = None,
        same_repo: bool = False,
    ) -> None:
        """Fetch `refs/pull/<n>/head` into FETCH_HEAD for detached PR review checkouts."""
        ...

    def push_branch(
        self,
        *,
        repo: str,
        repo_dir: Path,
        branch: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        """Push `branch` to origin. MUST refuse if HEAD has drifted from `expected_head`."""
        ...

    def push_release(
        self,
        *,
        repo: str,
        repo_dir: Path,
        branch: str,
        tag: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        """Atomically push a release branch and move its tag."""
        ...


class LocalGitTransport:
    """Default GitTransport: run git in-process with ephemeral PAT injection.

    `token` MAY be `None` for tests against a local bare repo (no auth) or in
    deploys where the orchestrator does not hold a PAT (but then the proxy
    transport should be used instead).
    """

    __slots__ = ("_token",)

    def __init__(self, token: str | None) -> None:
        self._token = token

    def clone_pool(self, *, repo: str, clone_url: str, default_branch: str, target: Path) -> None:
        del repo  # unused; URL identifies the remote
        git_clone(target, clone_url=clone_url, default_branch=default_branch, token=self._token)

    def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
        del repo
        git_fetch_prune(pool_dir, token=self._token)

    def fetch_base_ref(self, *, repo: str, pool_dir: Path, ref: str) -> None:
        del repo
        git_fetch_ref(pool_dir, ref, token=self._token)

    def fetch_pr_head(
        self,
        *,
        repo: str,
        pool_dir: Path,
        pr_number: int,
        head_ref: str | None = None,
        head_sha: str | None = None,
        same_repo: bool = False,
    ) -> None:
        del repo
        git_fetch_pr_head(
            pool_dir, pr_number, token=self._token, head_ref=head_ref, head_sha=head_sha, same_repo=same_repo
        )

    def push_branch(
        self,
        *,
        repo: str,
        repo_dir: Path,
        branch: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        return git_push(
            repo_dir,
            pool_dir=pool_path(repo_dir.parent.parent, repo),
            branch=branch,
            expected_head=expected_head,
            token=self._token,
            slot_uid=slot_uid,
        )

    def push_release(
        self,
        *,
        repo: str,
        repo_dir: Path,
        branch: str,
        tag: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        return git_push_release(
            repo_dir,
            pool_dir=pool_path(repo_dir.parent.parent, repo),
            branch=branch,
            tag=tag,
            expected_head=expected_head,
            token=self._token,
            slot_uid=slot_uid,
        )


# ---------- low-level helpers retained for callers expecting old shape ----------


_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT = 120.0


def _safe_run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run git without raising; caller decides on returncode. Credentials are redacted from any captured output.

    Without `env`, `cwd` is a clone pool and git runs as that pool's user.
    """
    if env is not None:
        kwargs["env"] = env
    elif cwd is not None:
        kwargs = pool_run_kwargs(cwd) | kwargs
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        out = redact_credentials(exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = redact_credentials(exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(cmd, 124, out, f"{err}\ntimed out after {timeout:.0f}s")
    if proc.stdout:
        proc.stdout = redact_credentials(proc.stdout)
    if proc.stderr:
        proc.stderr = redact_credentials(proc.stderr)
    return proc


def _slot_git(
    args: list[str], repo_dir: Path, slot_uid: int | None, *, slot_group: str = "omp", input: str | None = None
) -> str:
    """Run git in a checkout as the slot that owns it and return its stdout; raises `GitCommandError`."""
    proc = _safe_run(
        ["git", *args],
        cwd=repo_dir,
        env=git_env(repo_dir),
        input=input,
        **_slot_subprocess_kwargs(slot_uid, slot_group=slot_group),
    )
    if proc.returncode != 0:
        raise GitCommandError(["git", *args], proc.returncode, proc.stdout, proc.stderr)
    return proc.stdout


def is_pr_head_branch(branch: str) -> bool:
    """Whether `branch` is the name `ensure_workspace` gives a contributor's PR head, whose code is untrusted."""
    return branch.startswith("review/pr-")


_FALLBACK_SLOT_GID = 2000


def _resolve_slot_gid(slot_group: str = "omp") -> int:
    """GID of the shared slot group; falls back to 2000 when the group is absent."""
    try:
        return grp.getgrnam(slot_group).gr_gid
    except KeyError:
        return _FALLBACK_SLOT_GID


def _resolve_cache_gid(slot_group: str = "omp") -> int:
    """GID of `<slot_group>-cache`, or the one next below the slot group's when absent.

    It opens the shared tool caches. Trusted runs execute what is in there, so
    a process working on a contributor's PR never gets it.
    """
    try:
        return grp.getgrnam(f"{slot_group}-cache").gr_gid
    except KeyError:
        return _resolve_slot_gid(slot_group) - 1


def _slot_permissions_active(slot_uid: int | None) -> bool:
    return slot_uid is not None and platform.system() == "Linux" and os.geteuid() == 0


def _slot_pids(slot_uid: int, proc_root: Path = Path("/proc")) -> tuple[int, ...]:
    """Return non-zombie process ids owned by the slot UID.

    Debian's slim image does not include procps/pkill. Reading `/proc` keeps
    slot cleanup self-contained and avoids adding a runtime package only for
    this one operation.
    """
    pids: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8")
        except OSError:
            # The process may have exited between `iterdir` and `read_text`.
            continue

        state = ""
        uids: tuple[int, ...] = ()
        for line in status.splitlines():
            if line.startswith("State:"):
                parts = line.split(maxsplit=1)
                state = parts[1] if len(parts) == 2 else ""
            elif line.startswith("Uid:"):
                try:
                    uids = tuple(int(part) for part in line.split()[1:5])
                except ValueError:
                    uids = ()

        if state.startswith("Z"):
            continue
        if slot_uid in uids:
            pids.append(int(entry.name))
    return tuple(pids)


_REAP_TIMEOUT = 10.0
# Only the effective UID is the target's. The real and saved ones belong to no
# process, so those about to die can neither signal, trace nor read the reaper.
_REAPER_UID_OFFSET = 10_000
_REAPER = """
import os, sys
target, own = map(int, sys.argv[1:])
os.setgroups([])
os.setresgid(own, own, own)
os.setresuid(own, target, own)
os.kill(-1, 9)
"""
# Directories any slot can leave files in: world-writable, shared by the container.
_SHARED_TMP_ROOTS = tuple(map(Path, ("/tmp", "/var/tmp", "/dev/shm", "/run/lock", "/dev/mqueue")))

# Each slot's private runtime directory, made by entrypoint.sh as a login would.
# It is not in the workspace because programs put Unix sockets there, whose
# paths hold at most 108 bytes.
_RUNTIME_ROOT = Path("/run/user")


def slot_session_env(uid: int | None) -> dict[str, str]:
    """What a login gives a user's programs and slot users never get: a shell and a runtime directory.

    Slot accounts are `nologin`, so a program that starts "the user's shell"
    without `SHELL` would start `/usr/sbin/nologin`.
    """
    if not _slot_permissions_active(uid):
        return {}
    env = {"SHELL": "/bin/bash"}
    runtime_dir = _RUNTIME_ROOT / str(uid)
    if runtime_dir.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    return env


def _reap_slot(slot_uid: int | None) -> None:
    """Kill a slot UID's leftover processes, then delete its files in `/tmp` and the like.

    Slot UIDs are reused. A previous task's straggler process must not survive
    long enough to observe or interfere with the next task assigned to that UID,
    and its `/tmp` files must not outlive the task (see `_sweep_slot_tmp`).
    Processes die first so none can recreate files behind the sweep.

    Raises if one is still there after `_REAP_TIMEOUT`; the UID must not be reused then.
    """
    if not _slot_permissions_active(slot_uid):
        return
    assert slot_uid is not None
    deadline = time.monotonic() + _REAP_TIMEOUT
    while pids := _slot_pids(slot_uid):
        if time.monotonic() > deadline:
            raise RuntimeError(f"slot user {slot_uid} still has processes: {pids[:10]}")
        # One `kill(-1)` with that user's rights reaches all of its processes at
        # once. Killing them one by one loses against one that keeps forking.
        subprocess.run(
            [sys.executable, "-I", "-S", "-c", _REAPER, str(slot_uid), str(slot_uid + _REAPER_UID_OFFSET)],
            cwd="/",
            env={},
            check=False,
            capture_output=True,
            timeout=_REAP_TIMEOUT,
        )
        time.sleep(0.02)
    for tmp_root in (*_SHARED_TMP_ROOTS, _RUNTIME_ROOT / str(slot_uid)):
        if tmp_root.is_dir():
            _sweep_slot_tmp(slot_uid, tmp_root)


def _sweep_slot_tmp(slot_uid: int, tmp_root: Path) -> None:
    """Delete every entry `slot_uid` owns under a container-wide directory like `/tmp`.

    `TMPDIR` points slots at their workspace's `.omp-tmp`, but agents still
    write literal `/tmp/<name>` paths. Left behind, such a file is readable by
    every slot (umask 002) yet not overwritable (sticky `/tmp`), so a later
    slot reusing the name silently reads the old content: a stale comment
    draft was posted to the wrong issue exactly that way.

    Walks with directory fds and never follows symlinks, so a running slot
    cannot redirect this root-run sweep. Slot-owned directories are removed
    only once empty, leaving other slots' files inside them untouched.
    """
    for _, dirnames, filenames, dirfd in os.fwalk(tmp_root, topdown=False, follow_symlinks=False):
        for name in (*filenames, *dirnames):
            try:
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                if st.st_uid != slot_uid:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    os.rmdir(name, dir_fd=dirfd)
                else:
                    os.unlink(name, dir_fd=dirfd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    log.warning("failed to sweep slot user %s tmp entry %s: %s", slot_uid, name, exc)


def _prepare_slot_tmpdir(workspace: Workspace, slot_uid: int | None) -> Path:
    """Return the per-workspace tmpdir path, idempotently provisioning it.

    Ownership/mode is set by ``_chown_workspace`` as part of the workspace's
    single-ownership invariant; this helper only:

    - replaces any non-directory at ``.omp-tmp`` (symlink-protection: a user
      who plants a symlink there could redirect later writes outside the
      workspace regardless of who owns the destination), and
    - ``mkdir(mode=0o700, exist_ok=True)`` as a safety net for callers that
      run before ``ensure_workspace`` (e.g. unit tests with ``slot_uid=None``).
    """
    del slot_uid  # ownership is _chown_workspace's job; kept for call-site parity
    tmpdir = workspace.root / ".omp-tmp"
    try:
        st = tmpdir.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(st.st_mode):
            tmpdir.unlink()
    tmpdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tmpdir


_BUILD_GUARD = """\
#!/bin/sh
echo "native builds are blocked in this slot: call the request_build_slot tool, and this session continues in one that can build" >&2
exit 1
"""


def build_guard_env(toolchains_root: Path) -> dict[str, str]:
    """Env that makes every Cargo compile fail with a pointer to `request_build_slot`.

    Cargo runs each rustc through `RUSTC_WRAPPER`, so this also catches builds
    started by scripts, while `cargo fmt` and `cargo metadata` keep working. The
    script lives with the toolchains: the orchestrator may run as root and must
    not write into a workspace, where PR code could plant a symlink.
    """
    guard = toolchains_root / "native-build-guard"
    if not guard.is_file() or guard.read_text(encoding="utf-8") != _BUILD_GUARD:
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text(_BUILD_GUARD, encoding="utf-8")
        guard.chmod(0o755)
    return {"RUSTC_WRAPPER": str(guard)}


def _slot_subprocess_kwargs(
    slot_uid: int | None, *, slot_group: str = "omp", caches: bool = False, shared: bool = True
) -> dict[str, Any]:
    """Return subprocess identity kwargs for commands that should run as a slot.

    `caches` opens the shared tool caches, see `_resolve_cache_gid`. Without
    `shared` the process is in no group but the user's own, so it cannot read
    the clone pools either.

    `preexec_fn` is intentionally avoided: the worker runs tasks in threads,
    and `subprocess` warns that `preexec_fn` is unsafe in multithreaded
    parents. Python's native `user` / `group` / `extra_groups` parameters do
    the setuid/setgid work in the child safely.
    """
    if not _slot_permissions_active(slot_uid):
        return {}
    assert slot_uid is not None
    return {
        "user": slot_uid,
        "group": slot_uid,
        "extra_groups": [
            *((_resolve_slot_gid(slot_group),) if shared else ()),
            *((_resolve_cache_gid(slot_group),) if caches else ()),
        ],
        "umask": 0o002,
    }


def _prepare_slot_runtime_env(
    workspace: Workspace,
    slot_uid: int | None,
    *,
    workspace_config: WorkspaceConfig | None = None,
    toolchains: ToolchainConfig | None = None,
    toolchains_root: Path | None = None,
) -> dict[str, str]:
    """Compute the env overlay (TMPDIR + XDG_* + configured caches) for slot-side subprocesses.

    Pure env helper: ownership of the workspace tree (including these XDG
    paths and the private caches) is the single responsibility of
    ``ensure_workspace``/``_chown_workspace``. The mkdir calls here exist
    only as a safety net for callers that bypass ``ensure_workspace`` (unit
    tests) or for the case where a runtime dir was deleted mid-process.

    ``workspace_config`` layers the repo's declared caches on top: each
    private cache lives under the workspace-private XDG cache, each shared
    cache points at its host path (the slot's own subdirectory for a
    ``per_slot`` one) or, for a contributor's PR, at an empty directory in the
    workspace unless ``workspace.readable_caches`` names it, and
    ``workspace_config.env`` is applied last (it only overrides TMPDIR/XDG_*
    when it names them explicitly).

    ``toolchains`` + ``toolchains_root`` put the repo's provisioned tool
    bins and prepend shims ahead of the base ``PATH`` (the overlay's own
    ``PATH`` if ``workspace_config.env`` set one, else the process PATH) and
    the append shims after it.
    """
    tmpdir = _prepare_slot_tmpdir(workspace, slot_uid)
    xdg_root = workspace.root / ".omp-xdg"
    xdg_data = xdg_root / "data"
    xdg_state = xdg_root / "state"
    xdg_cache = xdg_root / "cache"

    needed = [base / "omp" for base in (xdg_data, xdg_state, xdg_cache)]

    env = {
        "TMPDIR": str(tmpdir),
        "TMP": str(tmpdir),
        "TEMP": str(tmpdir),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
        **slot_session_env(slot_uid),
    }
    if workspace_config is not None:
        for pc in workspace_config.private_caches:
            target = xdg_cache / pc.relpath
            needed.append(target)
            env[pc.env] = str(target)
        active_uid = slot_uid if _slot_permissions_active(slot_uid) else None
        for sc in workspace_config.shared_caches:
            if is_pr_head_branch(workspace.branch) and sc.name not in workspace.readable_caches:
                target = xdg_cache / "shared" / sc.name
                needed.append(target)
                env[sc.env] = str(target)
            else:
                env[sc.env] = sc.slot_path(active_uid) if sc.per_slot and active_uid is not None else sc.path
        env.update(workspace_config.env)
    if toolchains is not None and toolchains_root is not None:
        prepend_dirs, append_dirs = toolchain_path_entries(toolchains, toolchains_root)
        if prepend_dirs or append_dirs:
            base_path = env.get("PATH") or os.environ.get("PATH", "")
            segments = [str(p) for p in prepend_dirs]
            segments.extend(part for part in base_path.split(os.pathsep) if part)
            segments.extend(str(p) for p in append_dirs)
            env["PATH"] = os.pathsep.join(segments)
    _mkdirs_as_slot(needed, slot_uid)
    return env


def _mkdirs_as_slot(paths: Iterable[Path], slot_uid: int | None, *, slot_group: str = "omp") -> None:
    """Create directories below a workspace's entries, which their slot owns and may have replaced by symlinks."""
    missing = [path for path in paths if not path.is_dir()]
    if not _slot_permissions_active(slot_uid):
        for path in missing:
            path.mkdir(parents=True, exist_ok=True)
    elif missing:
        subprocess.run(
            ["mkdir", "-p", "--", *map(str, missing)],
            env={"PATH": os.environ.get("PATH", os.defpath)},
            check=True,
            timeout=_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
            **_slot_subprocess_kwargs(slot_uid, slot_group=slot_group, shared=False),
        )


def write_as_slot(path: Path, text: str, slot_uid: int | None, *, slot_group: str = "omp") -> None:
    """Write a file for the agent to find, creating its directory.

    The slot owns the directory and may have planted a symlink there, so the
    write happens with the slot's rights, not root's.
    """
    if not _slot_permissions_active(slot_uid):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    subprocess.run(
        ["sh", "-c", 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"', "sh", str(path)],
        input=text.encode("utf-8"),
        check=True,
        timeout=_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
        **_slot_subprocess_kwargs(slot_uid, slot_group=slot_group),
    )


def _provision_runtime_dirs(
    ws_root: Path,
    *,
    workspace_config: WorkspaceConfig | None = None,
    slot_uid: int | None = None,
    slot_group: str = "omp",
) -> None:
    """Create the per-workspace XDG tree and every configured private cache, owned by the slot.

    Runs once ``_chown_workspace`` has opened the workspace, with ``.omp-tmp``
    and ``.omp-xdg`` themselves already handed over.

    Symlink-safe on ``.omp-tmp`` (replaces a planted non-directory in place).
    """
    tmpdir = ws_root / ".omp-tmp"
    try:
        st = tmpdir.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(st.st_mode):
            tmpdir.unlink()
    tmpdir.mkdir(mode=0o700, parents=True, exist_ok=True)

    xdg_root = ws_root / ".omp-xdg"
    needed = [xdg_root / sub / "omp" for sub in ("data", "state", "cache")]
    if workspace_config is not None:
        needed += [xdg_root / "cache" / pc.relpath for pc in workspace_config.private_caches]
    _mkdirs_as_slot(needed, slot_uid, slot_group=slot_group)


def _close_workspace(ws_root: Path) -> None:
    """Shut every slot out of a workspace, so root can work in it without racing one."""
    if platform.system() != "Linux" or os.geteuid() != 0:
        return
    os.chown(ws_root, 0, 0)
    ws_root.chmod(0o700)


def _chown_workspace(ws_root: Path, slot_uid: int | None) -> None:
    """Hand a closed workspace to the identity that will run repo-local git, and open it.

    With slot isolation enabled, that identity is ``slot_uid:slot_uid``.
    Without slots, the agent and host-side repo commands run as the
    orchestrator user itself. Existing workspaces may still be owned by an
    old slot UID from a prior deploy; normalizing them back to the current
    euid/egid keeps Git's ownership check satisfied without persistent
    ``safe.directory`` config.

    Single-ownership invariant: every file under ``ws_root`` ends up owned by
    the active runner with mode ``u=rwX,g=rwX,o=`` (``0770`` dirs / ``0660``
    files). ``ws_root`` itself stays root's and only lets the slot through, so
    the slot cannot swap its entries.

    From here on root only reads in the tree; anything that writes there MUST
    run as the slot.
    """
    if platform.system() != "Linux":
        return
    if os.geteuid() != 0:
        return
    uid = slot_uid if slot_uid is not None else os.geteuid()
    gid = slot_uid if slot_uid is not None else os.getegid()
    entries = [str(entry) for entry in ws_root.iterdir() if not entry.is_symlink()]
    if entries:
        for command in (["chown", "-R", f"{uid}:{gid}"], ["chmod", "-R", "u=rwX,g=rwX,o="]):
            subprocess.run([*command, "--", *entries], check=True, timeout=_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT)
    os.chown(ws_root, 0, gid)
    ws_root.chmod(0o750)


# ---------- workspace cache reclamation ----------


_TRASH_PREFIX = ".trash-"


def _find_reclaim_dirs(repo_dir: Path, dir_names: Iterable[str], *, max_depth: int = 4) -> list[Path]:
    """Locate directories named in ``dir_names`` in a checkout without descending into them.

    Depth-limited and prunes `.git` plus the matches themselves, so the walk
    stays cheap on a large tree. An empty name set never walks the tree.
    """
    names = frozenset(d for d in dir_names if d)
    if not names:
        return []
    found: list[Path] = []
    if not repo_dir.is_dir():
        return found
    base_depth = len(repo_dir.parts)
    for current, dirnames, _files in os.walk(repo_dir):
        current_path = Path(current)
        found.extend(current_path / d for d in dirnames if d in names)
        if len(current_path.parts) - base_depth + 1 >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d != ".git" and d not in names]
    return found


def _stage_workspace_trash(
    ws_root: Path,
    *,
    reclaim_dirs: Iterable[str] = (),
    max_depth: int = 4,
) -> tuple[Path, ...]:
    """Rename reclaimable cache dirs into `.trash-*` staging dirs.

    Rename is atomic and near-free on the same filesystem, so a caller can
    hold a lock across this and defer the slow ``rmtree`` to after the lock
    is dropped. Targets: every ``reclaim_dirs`` match in the checkout (up to
    ``max_depth``), the workspace-private XDG cache (private caches live
    there) and the tmpdir — all re-created by ``ensure_workspace`` +
    ``bootstrap_workspace`` on the next run. Session transcripts, context,
    artifacts and the git worktree are never touched.

    Returns every staged trash dir, including leftovers from a previous
    interrupted reclaim.
    """
    if not ws_root.is_dir():
        return ()
    staged = [p for p in ws_root.iterdir() if p.name.startswith(_TRASH_PREFIX)]
    candidates = [
        ws_root / ".omp-xdg" / "cache",
        ws_root / ".omp-tmp",
        *_find_reclaim_dirs(ws_root / "repo", reclaim_dirs, max_depth=max_depth),
    ]
    trash_root: Path | None = None
    for index, victim in enumerate(candidates):
        try:
            st = victim.lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            continue
        if trash_root is None:
            trash_root = ws_root / f"{_TRASH_PREFIX}{secrets.token_hex(4)}"
            trash_root.mkdir(mode=0o700)
            staged.append(trash_root)
        try:
            victim.rename(trash_root / f"{index}-{victim.name}")
        except OSError as exc:
            log.warning("cache reclaim rename failed", extra={"path": str(victim), "err": str(exc)})
    return tuple(staged)


def _purge_trash(staged: Iterable[Path]) -> None:
    for path in staged:
        shutil.rmtree(path, ignore_errors=True)


# ---------- SandboxManager ----------


# The pool's settings a checkout needs to reach the same remote.
_CHECKOUT_CONFIG = r"^remote\.origin\."


def _has_checkout(repo_dir: Path) -> bool:
    """Whether `repo_dir` is a complete repository of its own; a worktree's `.git` is a file."""
    git_dir = repo_dir / ".git"
    return not repo_dir.is_symlink() and not git_dir.is_symlink() and git_dir.is_dir()


def populate_artifact_caches(
    cache: ArtifactCache | None,
    workspace: Workspace,
    *,
    profile: RepoProfile,
    slot_uid: int | None,
    keyed_by: tuple[Path, int] | None = None,
) -> None:
    """Copy cached build artifacts into the worktree for every configured spec that hits.

    Best-effort per spec: a key or populate failure is logged and the
    remaining specs still run. The output dir is NOT required to exist —
    a miss creates nothing, a hit implies this source state produces the
    artifacts, so creating the dir is correct.

    `keyed_by` names another checkout of the same commit, and its slot, to
    compute the keys in: that runs git with access to the clone pools.
    """
    if cache is None or not profile.artifact_caches:
        return
    key_dir, key_uid = keyed_by or (workspace.repo_dir, slot_uid)
    owner = (slot_uid, slot_uid) if _slot_permissions_active(slot_uid) and slot_uid is not None else None
    for spec in profile.artifact_caches:
        try:
            key = artifact_compute_key(key_dir, spec, slot_uid=key_uid)
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            log.debug(
                "artifact_cache key compute failed",
                extra={
                    "workspace": workspace.workspace_key,
                    "spec": spec.name,
                    "err": redact_credentials(str(exc)),
                },
            )
            continue
        try:
            hit = cache.populate_workspace(
                spec,
                workspace.repo_full_name,
                key,
                workspace.repo_dir / spec.output_dir,
                owner=owner,
            )
        except OSError as exc:
            log.warning(
                "artifact_cache populate failed",
                extra={"workspace": workspace.workspace_key, "spec": spec.name, "key": key, "err": str(exc)},
            )
            continue
        log.info(
            "artifact_cache",
            extra={
                "action": "hit" if hit is not None else "miss",
                "workspace": workspace.workspace_key,
                "repo": workspace.repo_full_name,
                "spec": spec.name,
                "key": key,
                "files": [p.name for p in hit.files] if hit is not None else [],
            },
        )


class SandboxManager:
    """Manages a shared clone pool and per-issue checkouts.

    Remote-facing git operations are delegated to a `GitTransport`; the rest
    (checkouts, identity config, directory layout) is purely local.
    """

    def __init__(
        self,
        root: Path,
        *,
        transport: GitTransport | None = None,
        artifact_cache: ArtifactCache | None = None,
        profile_resolver: Callable[[str], RepoProfile] | None = None,
        slot_group: str = "omp",
    ) -> None:
        self.root = root
        self.pool = root / "_pool"
        self.transport: GitTransport = transport or LocalGitTransport(token=None)
        self.artifact_cache = artifact_cache
        self._profile_resolver = profile_resolver
        self._slot_group = slot_group
        self._default_profile = RepoProfile()
        root.mkdir(parents=True, exist_ok=True)
        self.pool.mkdir(parents=True, exist_ok=True)
        self._repo_locks: dict[str, threading.RLock] = {}
        self._repo_locks_guard = threading.Lock()

    def _profile(self, repo: str) -> RepoProfile:
        if self._profile_resolver is None:
            return self._default_profile
        return self._profile_resolver(repo)

    def _repo_lock(self, repo: str) -> threading.RLock:
        with self._repo_locks_guard:
            lock = self._repo_locks.get(repo)
            if lock is None:
                lock = threading.RLock()
                self._repo_locks[repo] = lock
            return lock

    # ---- pool ----
    def pool_path(self, repo: str) -> Path:
        return pool_path(self.root, repo)

    def _require_pool_user(self, repo: str, slot_uid: int | None) -> None:
        """Make sure slots can read `repo`'s pool and its git does not run as root.

        Raises `PermissionError` for a pool that lacks the slot group; the
        entrypoint gives it to every pool at startup.
        """
        if not _slot_permissions_active(slot_uid):
            return
        gid = _resolve_slot_gid(self._slot_group)
        if self.pool.stat().st_gid != gid:
            os.chown(self.pool, 0, gid)
            self.pool.chmod(0o2750)
        pool = self.pool_path(repo)
        if pool.exists() and pool.stat().st_gid != gid:
            raise PermissionError(errno.EPERM, "clone pool does not belong to the slot group", str(pool))

    def ensure_clone(
        self,
        *,
        repo: str,
        clone_url: str,
        default_branch: str,
        refresh: bool = True,
    ) -> Path:
        """Create or refresh the shared clone for `repo`.

        `clone_url` MUST be a plain `https://github.com/<owner>/<repo>.git`
        (no embedded credentials). Auth is supplied per-call by the transport.
        """
        target = self.pool_path(repo)
        # Also locked for callers of their own: a fetch overwrites the pool's
        # FETCH_HEAD, which `ensure_workspace` reads a pull request's head from.
        with self._repo_lock(repo):
            if (target / ".git").exists() or (target / "HEAD").exists():
                self._reset_origin_url(target, clone_url)
                if refresh:
                    self.transport.fetch_pool(repo=repo, pool_dir=target)
                return target
            self.transport.clone_pool(
                repo=repo,
                clone_url=clone_url,
                default_branch=default_branch,
                target=target,
            )
            return target

    @staticmethod
    def _reset_origin_url(repo_dir: Path, clone_url: str) -> None:
        """`git remote set-url origin <clone_url>` if origin exists and differs.

        Best-effort: silent no-op on a "no origin" failure (probe `get-url`
        first so we don't spam logs on first-time clones). A timed-out probe
        (124) is indeterminate and raises instead — see below.
        """
        probe = _safe_run(["git", "remote", "get-url", "origin"], cwd=repo_dir)
        if probe.returncode == 124:
            # A timed-out probe is indeterminate: we cannot tell whether origin
            # embeds a legacy credential that must be rewritten before fetch.
            # Fail closed so the event retries rather than fetching against a
            # possibly-credentialed origin.
            raise GitCommandError(["git", "remote", "get-url", "origin"], probe.returncode, probe.stdout, probe.stderr)
        if probe.returncode != 0:
            return
        if probe.stdout.strip() == clone_url:
            return
        _safe_run(["git", "remote", "set-url", "origin", clone_url], cwd=repo_dir)

    # ---- checkouts ----
    @staticmethod
    def _pool_commit(pool: Path, rev: str) -> str | None:
        """The commit `rev` names in the pool, or None when there is none.

        Raises `GitCommandError` when the probe times out: that is
        indeterminate, and guessing "absent" would start a checkout from the
        wrong commit. The event retries instead.
        """
        probe = ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"]
        proc = _safe_run(probe, cwd=pool)
        if proc.returncode == 124:
            raise GitCommandError(probe, proc.returncode, proc.stdout, proc.stderr)
        return proc.stdout.strip() if proc.returncode == 0 else None

    def _open_checkout(
        self,
        repo_dir: Path,
        pool: Path,
        *,
        start: str | None,
        branch: str | None,
        default_branch: str,
        author_name: str,
        author_email: str,
        slot_uid: int | None,
    ) -> dict[str, str]:
        """Create the checkout at `repo_dir` from commit `start`, or refresh it when `start` is None.

        Everything runs as the slot: the repository is its own, config and
        hooks included. `branch` None leaves HEAD detached. Returns the
        `origin/*` refs the checkout had before.
        """

        def git(*args: str, input: str | None = None) -> str:
            return _slot_git(list(args), repo_dir, slot_uid, slot_group=self._slot_group, input=input)

        def pool_git(*args: str) -> str:
            proc = _safe_run(["git", *args], cwd=pool)
            if proc.returncode != 0:
                raise GitCommandError(["git", *args], proc.returncode, proc.stdout, proc.stderr)
            return proc.stdout

        if start is not None:
            git("init", "-q")
            settings = pool_git("config", "--null", "--get-regexp", _CHECKOUT_CONFIG)
            pairs = [entry.split("\n", 1) for entry in settings.split("\0") if entry]
            for key, value in (*pairs, ("user.name", author_name), ("user.email", author_email)):
                git("config", key, value)
        # The agent may have damaged this file; without it most objects are missing.
        write_as_slot(
            repo_dir / ".git" / "objects" / "info" / "alternates",
            f"{pool / '.git' / 'objects'}\n",
            slot_uid,
            slot_group=self._slot_group,
        )

        listing = ("for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/remotes/origin")

        def origin_refs(output: str) -> dict[str, str]:
            rows = (line.split(" ") for line in output.splitlines())
            return {name: sha for name, sha, symref in rows if not symref}

        wanted, present = origin_refs(pool_git(*listing)), origin_refs(git(*listing))
        # Deletions go first and alone: `farm/a` and `farm/a/b` cannot coexist in one transaction.
        for edits in (
            [f"delete {ref}\n" for ref in present if ref not in wanted],
            [f"update {ref} {sha}\n" for ref, sha in wanted.items() if present.get(ref) != sha],
        ):
            if edits:
                git("update-ref", "--stdin", input="".join(edits))
        if start is not None:
            git("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default_branch}")
            git("checkout", "-q", *(("-b", branch) if branch else ("--detach",)), start)
        return present

    def _enter_workspace(
        self,
        ws_root: Path,
        session_dir: Path,
        *,
        profile: RepoProfile,
        slot_uid: int | None,
        new_checkout: bool,
    ) -> Path:
        """Prepare a workspace's directories behind the closed gate, then open it for the slot.

        Returns the directory to run git in: `repo`, or a fresh `repo.new`
        that becomes `repo` once the checkout is complete.
        """
        for path in (session_dir, *(ws_root / name for name in ("context", "artifacts", ".omp-tmp", ".omp-xdg"))):
            if path.is_symlink():
                path.unlink()
            path.mkdir(exist_ok=True)
        fresh = ws_root / "repo.new"
        for stale in (fresh, ws_root / "repo") if new_checkout else (fresh,):
            if stale.is_symlink() or stale.is_file():
                stale.unlink()
            else:
                shutil.rmtree(stale, ignore_errors=True)
        if new_checkout:
            fresh.mkdir()
        _chown_workspace(ws_root, slot_uid)
        _provision_runtime_dirs(
            ws_root, workspace_config=profile.workspace, slot_uid=slot_uid, slot_group=self._slot_group
        )
        _mkdirs_as_slot([ws_root / "context" / "repro"], slot_uid, slot_group=self._slot_group)
        return fresh if new_checkout else ws_root / "repo"

    def close_workspaces(self, slot_uid: int | None = None) -> None:
        """Shut `slot_uid`, or every slot, out of the workspaces it could still enter.

        Slot UIDs are reused: without this the next task on a slot could
        change the checkouts of earlier ones.
        """
        if not pool_identity(self.pool):
            return
        for entry in self.root.iterdir():
            if entry == self.pool or not entry.is_dir():
                continue
            # A closed issue's workspace can be deleted meanwhile.
            with suppress(FileNotFoundError):
                gid = entry.stat().st_gid
                if gid == slot_uid or (slot_uid is None and gid != 0):
                    _close_workspace(entry)

    # ---- per-issue workspace ----
    def workspace_root(self, repo: str, number: int | str) -> Path:
        return self.root / workspace_key(repo, number)

    def ensure_workspace(
        self,
        *,
        repo: str,
        number: int | str,
        title: str,
        clone_url: str,
        default_branch: str,
        existing_branch: str | None = None,
        pr_head: int | None = None,
        pr_head_ref: str | None = None,
        pr_head_sha: str | None = None,
        pr_head_same_repo: bool = False,
        recorded_branch: str | None = None,
        author_name: str,
        author_email: str,
        slot_uid: int | None = None,
        profile: RepoProfile | None = None,
    ) -> Workspace:
        """Create or resume a per-issue checkout.

        `recorded_branch` is the branch an earlier run left this issue on. A
        checkout that has to be recreated returns to it if it was pushed.
        """
        with self._repo_lock(repo):
            if pr_head is not None and existing_branch is not None:
                raise ValueError("ensure_workspace accepts either pr_head or existing_branch, not both")
            self._require_pool_user(repo, slot_uid)
            pool = self.ensure_clone(repo=repo, clone_url=clone_url, default_branch=default_branch)
            ws_root = self.workspace_root(repo, number)
            repo_dir = ws_root / "repo"
            session_dir = ws_root / ".omp-session"
            context_dir = ws_root / "context"
            artifacts_dir = ws_root / "artifacts"
            ws_root.mkdir(parents=True, exist_ok=True)
            _close_workspace(ws_root)
            profile = profile if profile is not None else self._profile(repo)

            resumed = _has_checkout(repo_dir)
            origin = "refs/remotes/origin"
            if (
                recorded_branch is not None
                and not resumed
                and not self._pool_commit(pool, f"{origin}/{recorded_branch}")
            ):
                recorded_branch = None
            branch = (
                f"review/pr-{pr_head}"
                if pr_head is not None
                else existing_branch
                or recorded_branch
                or make_branch(
                    issue_number=number,
                    title=title,
                    seed=f"{repo}#{number}",
                    prefix=profile.pr_template.branch_prefix,
                )
            )

            start: str | None = None
            # A review always looks at the pull request as it is now.
            if pr_head is not None or not resumed:
                if pr_head is not None:
                    self.transport.fetch_pr_head(
                        repo=repo,
                        pool_dir=pool,
                        pr_number=pr_head,
                        head_ref=pr_head_ref,
                        head_sha=pr_head_sha,
                        same_repo=pr_head_same_repo,
                    )
                    candidates = ["FETCH_HEAD"]
                else:
                    # A branch the caller names holds commits to continue from;
                    # starting from the default branch would lose them. Without
                    # one this is fresh work, even if a finished run of the same
                    # issue left a branch of the generated name on origin.
                    continued = existing_branch is not None or recorded_branch is not None
                    self.transport.fetch_base_ref(repo=repo, pool_dir=pool, ref=branch if continued else default_branch)
                    candidates = [f"{origin}/{branch}"] if continued else []
                    candidates.append(f"{origin}/{default_branch}")
                start = next((sha for rev in candidates if (sha := self._pool_commit(pool, rev))), None)
                if start is None:
                    raise GitCommandError(["git", "rev-parse", candidates[-1]], 128, "", "no commit to start from")
            work_dir = self._enter_workspace(
                ws_root,
                session_dir,
                profile=profile,
                slot_uid=slot_uid,
                new_checkout=not resumed,
            )
            seen = self._open_checkout(
                work_dir,
                pool,
                start=None if resumed else start,
                branch=None if pr_head is not None else branch,
                default_branch=default_branch,
                author_name=author_name,
                author_email=author_email,
                slot_uid=slot_uid,
            )
            if work_dir != repo_dir:
                work_dir.rename(repo_dir)
            elif start is not None:
                self._move_review(repo_dir, start, slot_uid)
            else:
                branch = self._resumed_branch(repo_dir, branch, slot_uid)
                self._catch_up(repo_dir, branch, seen.get(f"{origin}/{branch}"), slot_uid)
            workspace = Workspace(
                root=ws_root,
                repo_dir=repo_dir,
                session_dir=session_dir,
                context_dir=context_dir,
                artifacts_dir=artifacts_dir,
                branch=branch,
                repo_full_name=repo,
                issue_number=number,
                profile=profile,
            )
            # Populate independent artifact copies after workspace ownership is set.
            self._populate_artifact_caches(workspace, profile=profile, slot_uid=slot_uid)
            return workspace

    def _resumed_branch(self, repo_dir: Path, expected: str, slot_uid: int | None) -> str:
        """The branch a resumed checkout is on, if it can be this issue's; else `expected`.

        A rename may not have reached the caller. The slot writes HEAD though,
        and the push goes to this branch, so only the issue's own
        `<prefix>/<hex>/` names are taken from it. From any other branch HEAD
        goes back to `expected`, because a push sends HEAD; the files stay as
        they are, so nothing the agent did there is lost.
        """
        symref = ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]
        current = _safe_run(
            symref,
            cwd=repo_dir,
            env=git_env(repo_dir),
            **_slot_subprocess_kwargs(slot_uid, slot_group=self._slot_group),
        )
        if current.returncode == 124:
            # Indeterminate, not "detached HEAD": fail so the event retries.
            raise GitCommandError(symref, current.returncode, current.stdout, current.stderr)
        found = current.stdout.strip() if current.returncode == 0 else ""
        if not found or found == expected:
            return expected
        same_issue = found.split("/")[:2] == expected.split("/")[:2]
        log.warning(
            "workspace branch mapping %r differs from checked-out branch %r; using %s",
            expected,
            found,
            "checkout" if same_issue else "mapping",
        )
        if same_issue:
            return found

        def git(*args: str) -> str:
            return _slot_git(list(args), repo_dir, slot_uid, slot_group=self._slot_group)

        if git("for-each-ref", f"refs/heads/{expected}"):
            git("symbolic-ref", "HEAD", f"refs/heads/{expected}")
        else:
            git("checkout", "-q", "-b", expected)
        return expected

    def _catch_up(self, repo_dir: Path, branch: str, seen: str | None, slot_uid: int | None) -> None:
        """Bring in what others pushed to `branch` since the checkout saw it at `seen`.

        Where that is no fast-forward, `origin/<branch>` goes back to `seen`.
        It is the lease of the next push, which has to fail until the agent has
        fetched and merged those commits, or it would replace them.
        """

        def git(*args: str) -> str:
            return _slot_git(list(args), repo_dir, slot_uid, slot_group=self._slot_group)

        ref = f"refs/remotes/origin/{branch}"
        tip = git("for-each-ref", "--format=%(objectname)", ref).strip()
        if not tip or tip == seen:
            return
        try:
            git("merge", "-q", "--ff-only", ref)
        except GitCommandError as exc:
            log.warning("origin moved %s in a way the checkout cannot follow: %s", branch, exc.stderr[:300])
            git("update-ref", *((ref, seen) if seen else ("-d", ref)))

    def _move_review(self, repo_dir: Path, head: str, slot_uid: int | None) -> None:
        """Put a resumed review checkout on `head`, dropping whatever an earlier attempt left there."""

        def git(*args: str) -> str:
            return _slot_git(list(args), repo_dir, slot_uid, slot_group=self._slot_group)

        if git("rev-parse", "HEAD").strip() != head:
            git("checkout", "-q", "--force", "--detach", head)

    def ensure_release_workspace(
        self,
        *,
        repo: str,
        clone_url: str,
        default_branch: str,
        tag: str,
        author_name: str,
        author_email: str,
        slot_uid: int | None = None,
        profile: RepoProfile | None = None,
    ) -> Workspace:
        """Create or reset the repository's reusable main-branch release checkout."""
        with self._repo_lock(repo):
            self._require_pool_user(repo, slot_uid)
            pool = self.ensure_clone(
                repo=repo,
                clone_url=clone_url,
                default_branch=default_branch,
                refresh=False,
            )
            self.transport.fetch_pool(repo=repo, pool_dir=pool)
            ws_root = self.workspace_root(repo, "release")
            repo_dir = ws_root / "repo"
            session_dir = ws_root / f".omp-session-{tag}"
            context_dir = ws_root / "context"
            artifacts_dir = ws_root / "artifacts"
            ws_root.mkdir(parents=True, exist_ok=True)
            _close_workspace(ws_root)
            profile = profile if profile is not None else self._profile(repo)

            resumed = _has_checkout(repo_dir)
            start = None if resumed else self._pool_commit(pool, f"refs/remotes/origin/{default_branch}")
            if start is None and not resumed:
                raise GitCommandError(
                    ["git", "rev-parse", f"origin/{default_branch}"], 128, "", "no commit to start from"
                )
            work_dir = self._enter_workspace(
                ws_root,
                session_dir,
                profile=profile,
                slot_uid=slot_uid,
                new_checkout=not resumed,
            )
            self._open_checkout(
                work_dir,
                pool,
                start=start,
                branch=default_branch,
                default_branch=default_branch,
                author_name=author_name,
                author_email=author_email,
                slot_uid=slot_uid,
            )
            if work_dir != repo_dir:
                work_dir.rename(repo_dir)
            for command in (
                ["checkout", "--force", "-B", default_branch, f"origin/{default_branch}"],
                ["reset", "--hard", f"origin/{default_branch}"],
                ["clean", "-fd"],
            ):
                _slot_git(command, repo_dir, slot_uid, slot_group=self._slot_group)
            workspace = Workspace(
                root=ws_root,
                repo_dir=repo_dir,
                session_dir=session_dir,
                context_dir=context_dir,
                artifacts_dir=artifacts_dir,
                branch=default_branch,
                repo_full_name=repo,
                issue_number="release",
                profile=profile,
            )
            self._populate_artifact_caches(workspace, profile=profile, slot_uid=slot_uid)
            return workspace

    def _populate_artifact_caches(
        self,
        workspace: Workspace,
        *,
        profile: RepoProfile,
        slot_uid: int | None = None,
    ) -> None:
        populate_artifact_caches(self.artifact_cache, workspace, profile=profile, slot_uid=slot_uid)

    def remove_workspace(self, *, repo: str, number: int | str) -> None:
        with self._repo_lock(repo):
            ws_root = self.workspace_root(repo, number)
            if ws_root.exists():
                _close_workspace(ws_root)
                shutil.rmtree(ws_root, ignore_errors=True)

    def promote_workspace(self, *, repo: str, from_id: str, to_number: int) -> Path | None:
        """Rename a diagnostic workspace to the opened PR's workspace so follow-ups resume its session."""
        with self._repo_lock(repo):
            src = self.workspace_root(repo, from_id)
            dst = self.workspace_root(repo, to_number)
            if not src.exists():
                return dst if dst.exists() else None
            if dst.exists():
                _close_workspace(dst)
                shutil.rmtree(dst, ignore_errors=True)
            src.rename(dst)
            return dst

    def reclaim_workspace_caches(self, *, repo: str, number: int | str) -> bool:
        """Strip re-creatable dependency caches from an idle workspace.

        Every task run re-bootstraps the workspace (see
        ``host_tools.bootstrap_workspace``), so between runs the repo's
        configured ``workspace.reclaim_dirs`` and the workspace-private XDG
        cache are dead weight — potentially GBs per issue that would
        otherwise persist until the issue closes, which is exactly how the
        host runs out of disk. ``--continue`` resumes are unaffected: session
        transcripts, context, artifacts and the worktree survive.

        The rename pass runs under the per-repo lock (serialized against
        ``ensure_workspace``); the slow deletes happen after the lock is
        dropped. Returns True when anything was reclaimed.
        """
        ws_config = self._profile(repo).workspace
        with self._repo_lock(repo):
            staged = _stage_workspace_trash(
                self.workspace_root(repo, number),
                reclaim_dirs=ws_config.reclaim_dirs,
                max_depth=ws_config.reclaim_max_depth,
            )
        _purge_trash(staged)
        return bool(staged)

    def reclaim_all_caches(self) -> int:
        """Sweep dependency caches from every workspace under ``root``.

        Crash-leftover recovery: called from ``WorkerPool.start()`` before
        the dispatch loop comes online, so no task can be touching a
        workspace and the per-repo locks are deliberately skipped. Returns
        the number of workspaces that had something to reclaim. Each
        workspace's repo (and so its reclaim policy) is recovered from the
        ``<owner>__<repo>__<number>`` directory name.
        """
        if not self.root.is_dir():
            return 0
        count = 0
        for entry in sorted(self.root.iterdir()):
            if entry.name in ("_pool", "_intake") or entry.name.startswith(".") or not entry.is_dir():
                continue
            ws_config = self._profile_for_workspace_dir(entry.name).workspace
            staged = _stage_workspace_trash(
                entry,
                reclaim_dirs=ws_config.reclaim_dirs,
                max_depth=ws_config.reclaim_max_depth,
            )
            if staged:
                _purge_trash(staged)
                count += 1
        return count

    def _profile_for_workspace_dir(self, name: str) -> RepoProfile:
        """Resolve the profile for a ``workspace_key`` dir name; default profile if unparseable."""
        # GitHub owners cannot contain `_`, so the first `__` ends the owner;
        # the last `__` starts the issue number (repo names may contain `__`).
        prefix, _sep, _number = name.rpartition("__")
        owner, sep, repo_name = prefix.partition("__")
        if not sep or not owner or not repo_name:
            return self._default_profile
        return self._profile(f"{owner}/{repo_name}")


__all__ = [
    "GitCommandError",
    "GitTransport",
    "LocalGitTransport",
    "SandboxManager",
    "Workspace",
    "make_branch",
    "rename_workspace_branch",
    "redact_credentials",
    "validate_branch_slug",
    "workspace_key",
]
