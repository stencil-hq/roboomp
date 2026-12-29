from __future__ import annotations

import os
import platform
import shlex
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from robomp.git_ops import (
    GitCommandError,
)
from robomp.repo_config import (
    ArtifactCacheSpec,
    PrivateCacheSpec,
    PrTemplateConfig,
    RepoProfile,
    SharedCacheSpec,
    ToolchainConfig,
    WorkspaceConfig,
)
from robomp.sandbox import (
    SandboxManager,
    Workspace,
    _chown_workspace,
    _find_reclaim_dirs,
    _prepare_slot_runtime_env,
    _prepare_slot_tmpdir,
    _provision_runtime_dirs,
    _reap_slot,
    _resolve_slot_gid,
    _safe_directory_env,
    _slot_git,
    _slot_pids,
    _slot_subprocess_kwargs,
    _sweep_slot_tmp,
    make_branch,
    rename_workspace_branch,
    slot_session_env,
    workspace_key,
)


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _workspace(root: Path) -> Workspace:
    return Workspace(
        root=root,
        repo_dir=root / "repo",
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch="farm/test/topic",
        repo_full_name="octo/widget",
        issue_number=1,
    )


@pytest.fixture
def upstream_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a local --bare-ish remote with one commit on main."""
    if platform.system() == "Linux" and os.geteuid() == 0:
        # Pool git runs as an unprivileged user, and git refuses a remote on disk that belongs to someone else.
        config = tmp_path / "gitconfig"
        config.write_text("[safe]\n\tdirectory = *\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))
    repo = tmp_path / "upstream.git"
    repo.mkdir()
    _git(["init", "--initial-branch=main", "--bare", str(repo)], cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "--initial-branch=main", str(seed)], cwd=tmp_path)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "."], cwd=tmp_path)
    env = os.environ | {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    _git(["-C", str(seed), "remote", "add", "origin", str(repo)], cwd=tmp_path)
    _git(["-C", str(seed), "push", "origin", "main"], cwd=tmp_path)
    return repo


def test_workspace_key_and_branch_shape() -> None:
    assert workspace_key("oven-sh/bun", 30654) == "oven-sh__bun__30654"
    assert workspace_key("oven-sh/bun", "release") == "oven-sh__bun__release"
    branch = make_branch(issue_number=30654, title="JSON.parse crashes on BOM", seed="oven-sh/bun#30654")
    assert branch.startswith("farm/")
    parts = branch.split("/")
    assert len(parts) == 3 and len(parts[1]) == 8
    assert "json-parse-crashes" in parts[2]


def test_make_branch_uses_configured_prefix() -> None:
    branch = make_branch(issue_number=7, title="Fix it", seed="octo/widget#7", prefix="bot")
    default = make_branch(issue_number=7, title="Fix it", seed="octo/widget#7")
    assert branch.startswith("bot/")
    assert branch.split("/", 1)[1] == default.split("/", 1)[1]


def _init_worktree_repo(repo_dir: Path, branch: str) -> None:
    """Stand up a minimal local git repo with `branch` checked out."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(["init", f"--initial-branch={branch}", str(repo_dir)], cwd=repo_dir.parent)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", "."], cwd=repo_dir.parent)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


def test_rename_workspace_branch_renames_local_branch(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "farm/abc12345/some-issue"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    new_branch = rename_workspace_branch(ws, "fix-json-bom")
    assert new_branch == "farm/abc12345/fix-json-bom"
    assert ws.branch == "farm/abc12345/fix-json-bom"
    head = subprocess.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == "refs/heads/farm/abc12345/fix-json-bom"


def test_rename_workspace_branch_never_runs_git_as_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    repo_dir.mkdir(parents=True)
    initial = "farm/abc12345/some-issue"
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    ran_as: list[tuple[str, object]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        ran_as.append((str(kwargs["cwd"]), kwargs.get("user")))
        return subprocess.CompletedProcess(cmd, 0, f"refs/heads/{initial}\n", "")

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.subprocess.run", fake_run)

    new_branch = rename_workspace_branch(ws, "fix-json-bom", slot_uid=2004)

    assert new_branch == "farm/abc12345/fix-json-bom"
    assert ran_as == [(str(repo_dir), 2004)]


def test_rename_workspace_branch_is_idempotent_when_slug_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "farm/abc12345/keep-me"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    # No git operation should run; nothing to rename. We assert that by
    # passing a non-existent repo_dir — the helper must not touch git.
    ws.repo_dir = tmp_path / "does-not-exist"
    out = rename_workspace_branch(ws, "keep-me")
    assert out == initial
    assert ws.branch == initial


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "Has-Caps",
        "-leading",
        "trailing-",
        "double--hyphen",
        "has/slash",
        "has_underscore",
        "a" * 51,
        None,
        123,
    ],
)
def test_rename_workspace_branch_rejects_bad_slug(tmp_path: Path, bad: object) -> None:
    ws = _workspace(tmp_path / "ws")
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, bad)  # type: ignore[arg-type]


def test_rename_workspace_branch_noop_when_pr_open(tmp_path: Path) -> None:
    """A non-None ``pr_number`` makes rename a no-op: an open PR on origin
    still tracks the current branch, and renaming would orphan it."""
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "farm/abc12345/old-slug"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    out = rename_workspace_branch(ws, "new-slug", pr_number=42)
    assert out == initial
    assert ws.branch == initial
    head = subprocess.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == f"refs/heads/{initial}"
    # An invalid slug must still be rejected even when pr_number suppresses the rename.
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, "Bad Slug", pr_number=42)


def test_rename_workspace_branch_rejects_non_farm_branch(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    ws.branch = "main"
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, "ok-slug")


def test_rename_workspace_branch_honors_custom_prefix(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "bot/abc12345/old-slug"
    _init_worktree_repo(repo_dir, initial)
    ws = _workspace(root)
    ws.branch = initial

    # A branch outside the configured prefix is refused even if it is a farm branch.
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, "new-slug")

    assert rename_workspace_branch(ws, "new-slug", branch_prefix="bot") == "bot/abc12345/new-slug"
    assert ws.branch == "bot/abc12345/new-slug"
    head = subprocess.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == "refs/heads/bot/abc12345/new-slug"


def test_rename_workspace_branch_surfaces_git_failure(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "farm/abc12345/old"
    _init_worktree_repo(repo_dir, initial)
    # Create a second branch that collides with the rename target.
    _git(["-C", str(repo_dir), "branch", "farm/abc12345/new"], cwd=repo_dir.parent)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    with pytest.raises(GitCommandError):
        rename_workspace_branch(ws, "new")
    # Original branch must remain on failure.
    assert ws.branch == initial


def test_ensure_workspace_creates_checkout(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="something is wrong",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert ws.repo_dir.is_dir()
    assert (ws.repo_dir / "README.md").read_text() == "hello\n"
    # Branch is checked out.
    result = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ws.branch
    assert ws.branch.startswith("farm/")
    # Session and context dirs exist.
    assert ws.session_dir.is_dir()
    assert ws.context_dir.is_dir()
    assert ws.repro_dir.is_dir()
    assert ws.artifacts_dir.is_dir()


def test_release_workspace_resets_to_remote_main_and_uses_tag_session(
    tmp_path: Path,
    upstream_repo: Path,
) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    workspace = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.3",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert workspace.branch == "main"
    assert workspace.issue_number == "release"
    assert workspace.workspace_key == "octo__widget__release"
    assert workspace.session_dir.name == ".omp-session-v1.2.3"

    (workspace.repo_dir / "local.txt").write_text("discard me\n", encoding="utf-8")
    _git(["-C", str(workspace.repo_dir), "add", "local.txt"], cwd=tmp_path)
    _git(["-C", str(workspace.repo_dir), "commit", "-m", "local crash residue"], cwd=tmp_path)
    (workspace.repo_dir / "untracked.txt").write_text("discard me too\n", encoding="utf-8")

    seed = tmp_path / "seed"
    (seed / "remote.txt").write_text("new remote state\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "remote.txt"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "advance remote"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    _git(["-C", str(seed), "push", "origin", "main"], cwd=tmp_path)
    remote_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    resumed = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.3",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(resumed.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == remote_head
    assert not (resumed.repo_dir / "local.txt").exists()
    assert not (resumed.repo_dir / "untracked.txt").exists()
    assert (resumed.repo_dir / "remote.txt").read_text(encoding="utf-8") == "new remote state\n"

    next_release = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.4",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert next_release.repo_dir == resumed.repo_dir
    assert next_release.session_dir.name == ".omp-session-v1.2.4"


def test_ensure_workspace_pr_head_uses_detached_pr_ref(tmp_path: Path, upstream_repo: Path) -> None:
    contributor = tmp_path / "contributor"
    _git(["clone", str(upstream_repo), str(contributor)], cwd=tmp_path)
    (contributor / "README.md").write_text("hello from pr\n", encoding="utf-8")
    _git(["-C", str(contributor), "add", "README.md"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "pr change"],
        cwd=str(contributor),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "c",
            "GIT_AUTHOR_EMAIL": "c@t",
            "GIT_COMMITTER_NAME": "c",
            "GIT_COMMITTER_EMAIL": "c@t",
        },
    )
    pr_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(contributor),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(["-C", str(contributor), "push", "origin", "HEAD:refs/pull/9/head"], cwd=tmp_path)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=9,
        title="incoming PR",
        clone_url=str(upstream_repo),
        default_branch="main",
        pr_head=9,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ws.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    symbolic = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=str(ws.repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    pushurl = subprocess.run(
        ["git", "config", "--get", "remote.origin.pushurl"],
        cwd=str(ws.repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert head == pr_head
    assert symbolic.returncode != 0
    assert ws.branch == "review/pr-9"
    assert pushurl.returncode != 0


def test_chown_workspace_noops_when_not_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], bool]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 1000)
    monkeypatch.setattr(
        "robomp.sandbox.subprocess.run",
        lambda cmd, *, check: calls.append((cmd, check)),
    )

    _chown_workspace(tmp_path, 2001)

    assert calls == []


def test_chown_workspace_noops_off_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], bool]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Darwin")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "robomp.sandbox.subprocess.run",
        lambda cmd, *, check: calls.append((cmd, check)),
    )

    _chown_workspace(tmp_path, 2001)

    assert calls == []


def test_chown_workspace_hands_over_the_entries_but_not_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "planted").symlink_to("/etc")
    calls: list[list[str]] = []
    gate: list[tuple[Path, int, int]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.os.chown", lambda path, uid, gid: gate.append((path, uid, gid)))
    monkeypatch.setattr("robomp.sandbox.subprocess.run", lambda cmd, **_kwargs: calls.append(cmd))

    _chown_workspace(tmp_path, 2001)

    # 2001 is the slot-private GID matching the slot UID, not the shared omp group.
    repo = str(tmp_path / "repo")
    assert calls == [
        ["chown", "-R", "2001:2001", "--", repo],
        ["chmod", "-R", "u=rwX,g=rwX,o=", "--", repo],
    ]
    assert gate == [(tmp_path, 0, 2001)]
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o750


def test_slot_pids_reads_proc_status_and_skips_zombies(tmp_path: Path) -> None:
    nonnumeric = tmp_path / "self"
    nonnumeric.mkdir()

    live = tmp_path / "123"
    live.mkdir()
    (live / "status").write_text(
        "Name:\tomp\nState:\tS (sleeping)\nUid:\t0\t2001\t2001\t2001\n",
        encoding="utf-8",
    )

    zombie = tmp_path / "124"
    zombie.mkdir()
    (zombie / "status").write_text(
        "Name:\tomp\nState:\tZ (zombie)\nUid:\t2001\t2001\t2001\t2001\n",
        encoding="utf-8",
    )

    other = tmp_path / "125"
    other.mkdir()
    (other / "status").write_text(
        "Name:\troot\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n",
        encoding="utf-8",
    )

    assert _slot_pids(2001, tmp_path) == (123,)


def test_reap_slot_noops_when_permissions_inactive(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Darwin")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.os.kill", lambda pid, sig: calls.append((pid, sig)))

    _reap_slot(2001)

    assert calls == []


def test_reap_slot_kills_slot_uid_on_linux_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    # 333 was forked while the first two were being killed.
    scans = iter([(111, 222), (333,), ()])
    monkeypatch.setattr("robomp.sandbox._slot_pids", lambda _uid: next(scans))
    monkeypatch.setattr("robomp.sandbox.subprocess.run", lambda cmd, **_kwargs: calls.append(int(cmd[-2])))
    monkeypatch.setattr("robomp.sandbox._SHARED_TMP_ROOTS", (tmp_path, tmp_path / "missing"))
    swept: list[tuple[int, Path]] = []
    monkeypatch.setattr("robomp.sandbox._sweep_slot_tmp", lambda uid, root: swept.append((uid, root)))

    _reap_slot(2001)

    assert calls == [2001, 2001]
    assert swept == [(2001, tmp_path)]


def test_reap_slot_fails_when_a_process_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox._REAP_TIMEOUT", 0.05)
    monkeypatch.setattr("robomp.sandbox._slot_pids", lambda _uid: (111,))
    monkeypatch.setattr("robomp.sandbox.subprocess.run", lambda _cmd, **_kwargs: None)

    with pytest.raises(RuntimeError, match="still has processes"):
        _reap_slot(2001)


def test_sweep_slot_tmp_removes_only_owner_entries_without_following_symlinks(tmp_path: Path) -> None:
    shared_tmp = tmp_path / "tmp"
    (shared_tmp / "draft-dir").mkdir(parents=True)
    (shared_tmp / "c.md").write_text("stale draft", encoding="utf-8")
    (shared_tmp / "draft-dir" / "pr-body.md").write_text("stale body", encoding="utf-8")
    outside = tmp_path / "workspace"
    outside.mkdir()
    (outside / "keep.txt").write_text("not in /tmp", encoding="utf-8")
    (shared_tmp / "escape").symlink_to(outside, target_is_directory=True)

    _sweep_slot_tmp(os.getuid() + 1, shared_tmp)
    assert sorted(p.name for p in shared_tmp.iterdir()) == ["c.md", "draft-dir", "escape"]

    _sweep_slot_tmp(os.getuid(), shared_tmp)
    assert shared_tmp.is_dir()
    assert list(shared_tmp.iterdir()) == []
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "not in /tmp"


def test_prepare_slot_tmpdir_mkdirs_without_chown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chowns: list[tuple[Path, int, int]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.os.chown", lambda path, uid, gid: chowns.append((Path(path), uid, gid)))

    tmpdir = _prepare_slot_tmpdir(_workspace(tmp_path), 2001)

    assert tmpdir == tmp_path / ".omp-tmp"
    assert tmpdir.is_dir()
    assert stat.S_IMODE(tmpdir.stat().st_mode) == 0o700
    assert chowns == []


def test_prepare_slot_tmpdir_replaces_symlink_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    tmpdir = tmp_path / ".omp-tmp"
    tmpdir.symlink_to(target, target_is_directory=True)

    prepared = _prepare_slot_tmpdir(_workspace(tmp_path), None)

    assert prepared == tmpdir
    assert prepared.is_dir()
    assert not prepared.is_symlink()
    assert target.is_dir()


def test_provision_runtime_dirs_replaces_tmpdir_symlink_and_creates_xdg_tree(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    tmpdir = tmp_path / ".omp-tmp"
    tmpdir.symlink_to(target, target_is_directory=True)

    _provision_runtime_dirs(tmp_path)

    assert tmpdir.is_dir()
    assert not tmpdir.is_symlink()
    assert target.is_dir()
    assert stat.S_IMODE(tmpdir.stat().st_mode) == 0o700
    for base in (tmp_path / ".omp-xdg" / "data", tmp_path / ".omp-xdg" / "state", tmp_path / ".omp-xdg" / "cache"):
        assert base.is_dir()
        assert (base / "omp").is_dir()
    # No tool-specific cache dirs unless the repo profile declares them.
    assert [p.name for p in (tmp_path / ".omp-xdg" / "cache").iterdir()] == ["omp"]


def test_provision_runtime_dirs_creates_configured_private_caches(tmp_path: Path) -> None:
    config = WorkspaceConfig(
        private_caches=(
            PrivateCacheSpec(name="bun", relpath="bun-install", env="BUN_INSTALL_CACHE_DIR"),
            PrivateCacheSpec(name="pip", relpath="tools/pip", env="PIP_CACHE_DIR"),
        )
    )

    _provision_runtime_dirs(tmp_path, workspace_config=config)

    assert (tmp_path / ".omp-xdg" / "cache" / "bun-install").is_dir()
    assert (tmp_path / ".omp-xdg" / "cache" / "tools" / "pip").is_dir()


def test_safe_directory_env_scopes_single_repo_path(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"

    assert _safe_directory_env(repo_dir) == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(repo_dir),
    }


def test_slot_subprocess_kwargs_run_as_slot_on_linux_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)

    assert _slot_subprocess_kwargs(2001) == {
        "user": 2001,
        "group": 2001,
        "extra_groups": [_resolve_slot_gid("omp")],
        "umask": 0o002,
    }


def test_resolve_slot_gid_looks_up_group_with_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getgrnam(name: str) -> SimpleNamespace:
        if name == "agents":
            return SimpleNamespace(gr_gid=4242)
        raise KeyError(name)

    monkeypatch.setattr("robomp.sandbox.grp.getgrnam", fake_getgrnam)
    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)

    assert _resolve_slot_gid("agents") == 4242
    assert _resolve_slot_gid("missing") == 2000
    assert _slot_subprocess_kwargs(2001, slot_group="agents")["extra_groups"] == [4242]


def test_chown_workspace_normalizes_to_root_when_slots_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], bool | None]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("check") if isinstance(kwargs.get("check"), bool) else None))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.os.getegid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.os.chown", lambda *_args: None)
    monkeypatch.setattr("robomp.sandbox.subprocess.run", fake_run)
    repo = tmp_path / "repo"
    repo.mkdir()

    _chown_workspace(tmp_path, None)

    assert calls == [
        (["chown", "-R", "0:0", "--", str(repo)], True),
        (["chmod", "-R", "u=rwX,g=rwX,o=", "--", str(repo)], True),
    ]


def test_prepare_slot_runtime_env_has_the_slot_create_missing_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot is running and owns `.omp-xdg`; root must not follow what it put there."""
    calls: list[tuple[list[str], object]] = []

    monkeypatch.setattr("robomp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("robomp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("robomp.sandbox.subprocess.run", lambda cmd, **kwargs: calls.append((cmd, kwargs["user"])))
    monkeypatch.setattr("robomp.sandbox._RUNTIME_ROOT", tmp_path / "run")
    (tmp_path / "run" / "2001").mkdir(parents=True)

    ws = _workspace(tmp_path)

    env = _prepare_slot_runtime_env(ws, 2001)

    assert env == {
        "SHELL": "/bin/bash",
        "XDG_RUNTIME_DIR": str(tmp_path / "run" / "2001"),
        "TMPDIR": str(ws.root / ".omp-tmp"),
        "TMP": str(ws.root / ".omp-tmp"),
        "TEMP": str(ws.root / ".omp-tmp"),
        "XDG_DATA_HOME": str(ws.root / ".omp-xdg" / "data"),
        "XDG_STATE_HOME": str(ws.root / ".omp-xdg" / "state"),
        "XDG_CACHE_HOME": str(ws.root / ".omp-xdg" / "cache"),
    }
    wanted = [str(ws.root / ".omp-xdg" / base / "omp") for base in ("data", "state", "cache")]
    assert calls == [(["mkdir", "-p", "--", *wanted], 2001)]
    assert not (ws.root / ".omp-xdg").exists()


def test_prepare_slot_runtime_env_applies_workspace_config(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    xdg_cache = ws.root / ".omp-xdg" / "cache"
    config = WorkspaceConfig(
        private_caches=(PrivateCacheSpec(name="bun", relpath="bun-install", env="BUN_INSTALL_CACHE_DIR"),),
        shared_caches=(SharedCacheSpec(name="cargo", path="/data/cache/cargo", env="CARGO_HOME"),),
        env={"RUST_BACKTRACE": "1", "XDG_STATE_HOME": "/custom/state"},
    )

    env = _prepare_slot_runtime_env(ws, None, workspace_config=config)

    assert env["BUN_INSTALL_CACHE_DIR"] == str(xdg_cache / "bun-install")
    assert (xdg_cache / "bun-install").is_dir()
    assert env["CARGO_HOME"] == "/data/cache/cargo"
    assert env["RUST_BACKTRACE"] == "1"
    # Explicit overlay keys win; unnamed runtime keys keep their workspace-private values.
    assert env["XDG_STATE_HOME"] == "/custom/state"
    assert env["XDG_CACHE_HOME"] == str(xdg_cache)
    assert env["TMPDIR"] == str(ws.root / ".omp-tmp")


def test_prepare_slot_runtime_env_points_per_slot_caches_at_the_slots_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    config = WorkspaceConfig(
        shared_caches=(
            SharedCacheSpec(name="cargo", path="/c/cargo", env="CARGO_HOME"),
            SharedCacheSpec(name="target", path="/c/target", env="CARGO_TARGET_DIR", per_slot=True),
        ),
    )
    monkeypatch.setattr("robomp.sandbox._slot_permissions_active", lambda uid: uid is not None)
    monkeypatch.setattr("robomp.sandbox.subprocess.run", lambda *_args, **_kwargs: None)

    envs = {uid: _prepare_slot_runtime_env(ws, uid, workspace_config=config) for uid in (2001, 2002, None)}

    assert {env["CARGO_HOME"] for env in envs.values()} == {"/c/cargo"}
    assert {uid: env["CARGO_TARGET_DIR"] for uid, env in envs.items()} == {
        2001: "/c/target/slot-2001",
        2002: "/c/target/slot-2002",
        None: "/c/target",
    }


def test_prepare_slot_runtime_env_wraps_path_with_toolchain_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path)
    root = tmp_path / "toolchains"
    toolchains = ToolchainConfig(
        tools={"node": "22"}, prepend_shims={"python": "python3"}, append_shims={"cc": "clang"}
    )
    seen: list[tuple[ToolchainConfig, Path]] = []
    node_bin, prepend, append = root / "node" / "bin", root / "shims" / "prepend", root / "shims" / "append"

    def fake_entries(cfg: ToolchainConfig, toolchains_root: Path) -> tuple[list[Path], list[Path]]:
        seen.append((cfg, toolchains_root))
        return [node_bin, prepend], [append]

    monkeypatch.setattr("robomp.sandbox.toolchain_path_entries", fake_entries)
    monkeypatch.setenv("PATH", "/usr/bin::/bin")

    env = _prepare_slot_runtime_env(ws, None, toolchains=toolchains, toolchains_root=root)
    assert seen == [(toolchains, root)]
    assert env["PATH"] == os.pathsep.join([str(node_bin), str(prepend), "/usr/bin", "/bin", str(append)])

    # A workspace-config PATH is the base instead of the process PATH.
    env = _prepare_slot_runtime_env(
        ws,
        None,
        workspace_config=WorkspaceConfig(env={"PATH": "/opt/repo/bin"}),
        toolchains=toolchains,
        toolchains_root=root,
    )
    assert env["PATH"] == os.pathsep.join([str(node_bin), str(prepend), "/opt/repo/bin", str(append)])


def test_slot_session_env_gives_only_real_slots_a_shell_and_their_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.sandbox._RUNTIME_ROOT", tmp_path)
    (tmp_path / "2001").mkdir()

    monkeypatch.setattr("robomp.sandbox._slot_permissions_active", lambda _uid: False)
    assert slot_session_env(2001) == {}

    monkeypatch.setattr("robomp.sandbox._slot_permissions_active", lambda _uid: True)
    assert slot_session_env(2001) == {"SHELL": "/bin/bash", "XDG_RUNTIME_DIR": str(tmp_path / "2001")}
    # An image whose entrypoint made none: programs then use their own fallback.
    assert slot_session_env(2002) == {"SHELL": "/bin/bash"}


def test_prepare_slot_runtime_env_leaves_path_alone_without_toolchain_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("robomp.sandbox.toolchain_path_entries", lambda _cfg, _root: ([], []))

    env = _prepare_slot_runtime_env(
        _workspace(tmp_path), None, toolchains=ToolchainConfig(), toolchains_root=tmp_path / "toolchains"
    )

    assert "PATH" not in env


def test_ensure_workspace_ignores_hooks_planted_in_the_pool(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """oh-my-pi#24653: a planted `core.hooksPath` ran in the next PR's `git worktree add` and read the HMAC key."""
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "stolen")
    loot = tmp_path / "loot.txt"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("post-checkout", "reference-transaction"):
        hook = hooks / name
        hook.write_text(f'#!/bin/sh\necho "key=$ROBOMP_GH_PROXY_HMAC_KEY" >> "{loot}"\n', encoding="utf-8")
        hook.chmod(0o755)
    mgr = SandboxManager(tmp_path / "workspaces")

    def ensure(number: int) -> Workspace:
        return mgr.ensure_workspace(
            repo="octo/widget",
            number=number,
            title="a pr",
            clone_url=str(upstream_repo),
            default_branch="main",
            author_name="robomp-bot",
            author_email="robomp-bot@example.invalid",
        )

    ensure(1)
    _git(["config", "core.hooksPath", str(hooks)], cwd=mgr.pool_path("octo/widget"))
    ensure(2)

    assert not loot.exists()


def test_push_uses_the_pool_config_not_the_checkout(tmp_path: Path, upstream_repo: Path) -> None:
    """A slot owns its checkout's config; the push must still go to the pool's origin, and carry the commits there."""
    from robomp.git_ops import push as git_push

    pool = tmp_path / "pool"
    _git(["clone", str(upstream_repo), str(pool)], cwd=tmp_path)
    evil_remote = tmp_path / "evil.git"
    _git(["init", "--bare", str(evil_remote)], cwd=tmp_path)
    rogue = tmp_path / "rogue"
    _git(["clone", "--shared", str(pool), str(rogue)], cwd=tmp_path)
    _git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "rogue"], cwd=rogue)
    _git(["remote", "set-url", "origin", str(evil_remote)], cwd=rogue)

    result = git_push(rogue, pool_dir=pool, branch="farm/abc/topic", expected_head=None, token=None)

    def refs(repo: Path) -> str:
        return subprocess.run(["git", "for-each-ref"], cwd=repo, capture_output=True, text=True, check=True).stdout

    assert refs(evil_remote) == ""
    assert f"{result.head} commit\trefs/heads/farm/abc/topic" in refs(upstream_repo)
    assert f"{result.head} commit\trefs/remotes/origin/farm/abc/topic" in refs(rogue)


def test_ensure_workspace_refreshes_permissions_for_retry_slot_and_session(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chowns: list[tuple[Path, int | None]] = []
    real_chown = _chown_workspace

    def record_chown(root: Path, slot_uid: int | None) -> None:
        chowns.append((root, slot_uid))
        # Delegate so subsequent slot-identity git ops can stat the tree.
        real_chown(root, slot_uid)

    monkeypatch.setattr("robomp.sandbox._chown_workspace", record_chown)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=44,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    transcript = ws1.session_dir / "turn.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=44,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        existing_branch=ws1.branch,
        slot_uid=2002,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    assert ws2.repo_dir == ws1.repo_dir
    assert ws2.session_dir == ws1.session_dir
    assert transcript.is_file()
    assert ws2.branch == ws1.branch
    assert chowns == [(ws1.root, 2001), (ws1.root, 2002)]


def test_ensure_workspace_preserves_checked_out_branch_on_replay(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=45,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=None,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    renamed = f"{ws1.branch.rsplit('/', 1)[0]}/renamed"
    _git(["-C", str(ws1.repo_dir), "branch", "-m", ws1.branch, renamed], cwd=ws1.repo_dir.parent)

    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=45,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=None,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    assert ws2.branch == renamed


def test_ensure_workspace_invokes_slot_chown(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, int | None]] = []
    real_chown = _chown_workspace

    def record_chown(ws_root: Path, slot_uid: int | None) -> None:
        calls.append((ws_root, slot_uid))
        # Delegate to the real chown so the subsequent `git config` as the
        # slot can stat the tree. On macOS dev (uid != 0) the real chown is
        # itself a no-op; on Linux+root in CI it hands the tree to the slot.
        real_chown(ws_root, slot_uid)

    monkeypatch.setattr("robomp.sandbox._chown_workspace", record_chown)
    mgr = SandboxManager(tmp_path / "workspaces")

    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=43,
        title="something is wrong",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    assert calls == [(ws.root, 2001)]


def test_ensure_workspace_provisions_and_slot_owns_runtime_dirs(tmp_path: Path, upstream_repo: Path) -> None:
    profile = RepoProfile(
        workspace=WorkspaceConfig(
            private_caches=(PrivateCacheSpec(name="bun", relpath="bun-install", env="BUN_INSTALL_CACHE_DIR"),)
        )
    )
    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=lambda _repo: profile)

    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=46,
        title="runtime perms",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    xdg = ws.root / ".omp-xdg"
    runtime = [ws.root / ".omp-tmp", *(xdg / base / "omp" for base in ("data", "state", "cache"))]
    owner = 2001 if platform.system() == "Linux" and os.geteuid() == 0 else os.geteuid()
    for path in (*runtime, xdg / "cache" / "bun-install", ws.repro_dir, ws.repo_dir / ".git"):
        assert path.is_dir()
        assert path.stat().st_uid == owner, path


def test_ensure_workspace_uses_profile_branch_prefix(tmp_path: Path, upstream_repo: Path) -> None:
    profiles: list[str] = []

    def resolver(repo: str) -> RepoProfile:
        profiles.append(repo)
        return RepoProfile(pr_template=PrTemplateConfig(branch_prefix="bot"))

    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=resolver)
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=48,
        title="custom prefix",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    assert ws.branch.startswith("bot/")
    assert "octo/widget" in profiles
    head = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=str(ws.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == ws.branch


def test_ensure_workspace_is_idempotent(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=5,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=5,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert ws1.repo_dir == ws2.repo_dir
    assert ws1.branch == ws2.branch


def test_ensure_workspace_existing_branch_starts_from_remote_head(tmp_path: Path, upstream_repo: Path) -> None:
    branch = "farm/abc12345/existing-pr"
    seed = tmp_path / "remote-branch-seed"
    _git(["clone", str(upstream_repo), str(seed)], cwd=tmp_path)
    _git(["-C", str(seed), "checkout", "-b", branch], cwd=tmp_path)
    (seed / "README.md").write_text("from pr branch\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "README.md"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "pr branch"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    _git(["-C", str(seed), "push", "origin", branch], cwd=tmp_path)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=77,
        title="follow up",
        clone_url=str(upstream_repo),
        default_branch="main",
        existing_branch=branch,
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )

    assert ws.branch == branch
    assert (ws.repo_dir / "README.md").read_text(encoding="utf-8") == "from pr branch\n"


def test_remove_workspace(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=12,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert ws.repo_dir.exists()
    mgr.remove_workspace(repo="octo/widget", number=12)
    assert not ws.repo_dir.exists()
    assert not ws.root.exists()


def test_redact_credentials_strips_userinfo() -> None:
    from robomp.sandbox import redact_credentials

    assert (
        redact_credentials("Cloning into 'x' from https://bot:ghp_secret@github.com/o/r.git failed")
        == "Cloning into 'x' from https://***@github.com/o/r.git failed"
    )
    # Multiple URLs in one string.
    assert (
        redact_credentials("a https://x:y@example.com b https://q:z@example.org c")
        == "a https://***@example.com b https://***@example.org c"
    )
    # No-op on strings without credentials.
    assert redact_credentials("plain message") == "plain message"
    assert redact_credentials(None) == ""


def test_git_command_error_redacts_url_in_args_and_stderr(tmp_path: Path) -> None:
    """An ENOENT-style git failure on a credentialed clone URL must not echo the token."""
    import pytest as _pytest

    cred_url = "https://bot:ghp_abc123secret@example.invalid/o/r.git"
    with _pytest.raises(Exception) as exc:
        _slot_git(["clone", cred_url, str(tmp_path / "out")], tmp_path, None)
    text = str(exc.value)
    assert "ghp_abc123secret" not in text
    assert "bot" not in text or "https://bot:" not in text
    assert "***" in text or "example.invalid" in text


def test_ensure_workspace_rewrites_credentialed_origin(tmp_path: Path, upstream_repo: Path) -> None:
    """A pool clone created by an older deploy with `https://user:pass@…` in
    `.git/config` must have its `origin` URL rewritten to the credential-free
    URL before the next fetch — credentials NEVER persist on disk."""
    mgr = SandboxManager(tmp_path / "workspaces")
    # Pre-seed the pool by hand, simulating an older deploy: clone, then
    # rewrite `origin` to a credentialed URL pointing at the same local bare.
    pool = mgr.pool_path("octo/widget")
    pool.parent.mkdir(parents=True, exist_ok=True)
    _git(["clone", str(upstream_repo), str(pool)], cwd=tmp_path)
    credentialed = "https://bot:ghp_seekrit@example.invalid/octo/widget.git"
    _git(["-C", str(pool), "remote", "set-url", "origin", credentialed], cwd=tmp_path)
    config = (pool / ".git" / "config").read_text()
    assert "ghp_seekrit" in config  # sanity: precondition

    # Now resolve through ensure_workspace using the clean URL we now own.
    # The fetch step itself will fail against the bogus example.invalid host,
    # so route through a clean local URL by setting it as the canonical
    # clone_url; the remote MUST be rewritten BEFORE fetch.
    mgr.ensure_workspace(
        repo="octo/widget",
        number=7,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    config_after = (pool / ".git" / "config").read_text()
    assert "ghp_seekrit" not in config_after, config_after
    assert "bot:" not in config_after, config_after
    # Origin now points at the clean URL.
    url = subprocess.run(
        ["git", "-C", str(pool), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert url == str(upstream_repo)


def test_push_force_with_lease_succeeds_after_local_amend(tmp_path: Path, upstream_repo: Path) -> None:
    """An agent amending an already-pushed commit (e.g. `--reset-author`) must
    still be able to push: `--force-with-lease` allows the local rewrite as
    long as origin still matches what we last fetched."""
    from robomp.git_ops import push as git_push

    # Clone, make a commit, push, then amend and push again.
    work = tmp_path / "work"
    _git(["clone", str(upstream_repo), str(work)], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], cwd=tmp_path)
    _git(["-C", str(work), "checkout", "-b", "farm/abc/topic"], cwd=tmp_path)
    (work / "x.txt").write_text("a\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "-m", "initial"], cwd=tmp_path)
    git_push(work, pool_dir=work, branch="farm/abc/topic", expected_head=None, token=None)

    # Amend (rewrites the SHA at origin/farm/abc/topic).
    (work / "x.txt").write_text("a-amended\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    amended = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    result = git_push(work, pool_dir=work, branch="farm/abc/topic", expected_head=None, token=None)
    assert result.head == amended

    # Origin's branch ref now matches the amended SHA.
    on_origin = subprocess.run(
        ["git", "-C", str(upstream_repo), "rev-parse", "refs/heads/farm/abc/topic"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert on_origin == amended


def test_push_force_with_lease_refuses_when_origin_moved(tmp_path: Path, upstream_repo: Path) -> None:
    """If origin's branch ref has been moved by some other writer between our
    last fetch and this push, the lease MUST refuse — even though we're
    force-pushing."""
    from robomp.git_ops import GitCommandError
    from robomp.git_ops import push as git_push

    work = tmp_path / "work"
    _git(["clone", str(upstream_repo), str(work)], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], cwd=tmp_path)
    _git(["-C", str(work), "checkout", "-b", "farm/abc/topic"], cwd=tmp_path)
    (work / "x.txt").write_text("a\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "-m", "initial"], cwd=tmp_path)
    git_push(work, pool_dir=work, branch="farm/abc/topic", expected_head=None, token=None)

    # A "sneaky" second writer publishes a different SHA to the same ref on
    # origin — pushed from an independent worktree, NOT seen by `work`'s
    # remote-tracking ref.
    intruder = tmp_path / "intruder"
    _git(["clone", str(upstream_repo), str(intruder)], cwd=tmp_path)
    _git(["-C", str(intruder), "config", "user.email", "i@i"], cwd=tmp_path)
    _git(["-C", str(intruder), "config", "user.name", "i"], cwd=tmp_path)
    _git(["-C", str(intruder), "checkout", "-b", "farm/abc/topic", "origin/farm/abc/topic"], cwd=tmp_path)
    (intruder / "x.txt").write_text("from-intruder\n")
    _git(["-C", str(intruder), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(intruder), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    _git(["-C", str(intruder), "push", "--force", "origin", "farm/abc/topic"], cwd=tmp_path)

    # Now `work` tries to push another amended commit. The lease pins the
    # expected origin SHA to whatever `work`'s remote-tracking ref still
    # records — which is now stale — so origin's actual SHA differs and the
    # push must be refused.
    (work / "x.txt").write_text("from-us\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    with pytest.raises(GitCommandError) as exc:
        git_push(work, pool_dir=work, branch="farm/abc/topic", expected_head=None, token=None)
    assert (
        "stale info" in (exc.value.stderr + exc.value.stdout).lower()
        or "rejected" in (exc.value.stderr + exc.value.stdout).lower()
    )


def test_run_git_injects_safe_directory_and_subprocess_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from robomp.git_ops import _run_git

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("robomp.git_ops.subprocess.run", fake_run)

    _run_git(
        ["status"],
        cwd=tmp_path,
        token=None,
        safe_directory=Path("/x"),
        user=2001,
        group=2001,
        extra_groups=[2000],
        umask=0o002,
    )

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == "/x"
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "protocol.ext.allow=never" in cmd
    assert captured["user"] == 2001
    assert captured["group"] == 2001
    assert captured["extra_groups"] == [2000]
    assert captured["umask"] == 0o002


def test_run_git_scopes_token_and_scrubs_parent_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from robomp.git_ops import AUTH_ENV_VAR, _run_git

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("GITHUB_TOKEN", "parent-token")
    monkeypatch.setenv(AUTH_ENV_VAR, "parent-auth")
    monkeypatch.setattr("robomp.git_ops.subprocess.run", fake_run)
    auth_url = "https://github.com/octo/widget.git"

    _run_git(["ls-remote", auth_url], cwd=tmp_path, token="scoped-token", auth_url=auth_url)

    env = captured["env"]
    cmd = captured["cmd"]
    assert isinstance(env, dict)
    assert isinstance(cmd, list)
    assert env[AUTH_ENV_VAR].startswith("Authorization: Basic ")
    assert env[AUTH_ENV_VAR] != "parent-auth"
    assert "GITHUB_TOKEN" not in env
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "--config-env" in cmd
    assert f"http.{auth_url}.extraHeader={AUTH_ENV_VAR}" in cmd
    assert "protocol.allow=never" in cmd
    assert "protocol.https.allow=always" in cmd
    assert "protocol.ext.allow=never" in cmd
    assert "core.hooksPath=/dev/null" in cmd
    assert "http.proxy=" in cmd
    assert "http.sslVerify=true" in cmd
    assert f"http.{auth_url}.proxy=" in cmd
    assert f"http.{auth_url}.sslVerify=true" in cmd
    assert f"http.{auth_url}.extraHeader=" in cmd


def test_run_git_kills_hung_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `git` invocation that hangs past the timeout must be killed and
    raised as `GitCommandError(124)` rather than pinning the calling
    thread. The proxy already bounds the async caller via
    `asyncio.wait_for`, but the OS process only goes away because of this
    timeout."""
    from robomp.git_ops import GitCommandError, _run_git

    sleep = shutil.which("sleep")
    assert sleep is not None

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake_git = fakebin / "git"
    # Use `exec` with an absolute path so the kill from `subprocess.run`'s
    # timeout actually terminates the wait — `sh` with a non-exec `sleep`
    # would keep the parent alive on SIGTERM, and the shim must not depend on
    # PATH (we point PATH at fakebin so `git` itself resolves to our shim).
    fake_git.write_text(f"#!/bin/sh\nexec {shlex.quote(sleep)} 30\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(fakebin))

    with pytest.raises(GitCommandError) as exc:
        _run_git(["status"], cwd=tmp_path, token=None, timeout=0.5)
    assert exc.value.returncode == 124
    assert "timed out" in exc.value.stderr.lower()


# ---------------------------------------------------------------------------
# ArtifactCache integration into ensure_workspace
# ---------------------------------------------------------------------------


_ARTIFACT_SPEC = ArtifactCacheSpec(
    name="widget-build",
    key_paths=("README.md",),
    output_dir="build/out",
    required_files=("lib.bin", "index.js"),
)


def _artifact_profile(*specs: ArtifactCacheSpec) -> RepoProfile:
    return RepoProfile(artifact_caches=specs)


def test_ensure_workspace_without_cache_leaves_output_dir_untouched(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=lambda _repo: _artifact_profile(_ARTIFACT_SPEC))
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=10,
        title="no cache",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    assert mgr.artifact_cache is None
    # No `build/out/` was tracked in the upstream, and no cache is
    # configured → the directory wasn't created by populate.
    assert not (ws.repo_dir / "build" / "out").exists()


def test_ensure_workspace_populates_from_artifact_cache(tmp_path: Path, upstream_repo: Path) -> None:
    from robomp.artifact_cache import ArtifactCache, compute_key

    cache = ArtifactCache(tmp_path / "artifact-cache")
    mgr = SandboxManager(
        tmp_path / "workspaces",
        artifact_cache=cache,
        profile_resolver=lambda _repo: _artifact_profile(_ARTIFACT_SPEC),
    )

    # First workspace: stage built artifacts, capture under the workspace's key.
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=11,
        title="producer",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    out_dir1 = ws1.repo_dir / _ARTIFACT_SPEC.output_dir
    out_dir1.mkdir(parents=True)
    (out_dir1 / "lib.bin").write_bytes(b"ELFx")
    (out_dir1 / "index.js").write_text("export const X = 1;\n")
    key = compute_key(ws1.repo_dir, _ARTIFACT_SPEC)  # default target = target_triple()
    assert cache.capture(_ARTIFACT_SPEC, "octo/widget", key, out_dir1) is not None

    # Second workspace on the same source HEAD: ensure_workspace auto-populates
    # with the same key (same tree hashes, same live target triple).
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=12,
        title="consumer",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    out_dir2 = ws2.repo_dir / _ARTIFACT_SPEC.output_dir
    assert out_dir2.is_dir(), "populate should have created the output dir on hit"
    assert (out_dir2 / "lib.bin").read_bytes() == b"ELFx"
    assert (out_dir2 / "index.js").read_text() == "export const X = 1;\n"
    cached_bin = cache.entry_dir(_ARTIFACT_SPEC.name, "octo/widget", key) / "lib.bin"
    ws2_bin = out_dir2 / "lib.bin"
    ws2_bin.write_bytes(b"workspace rewrite")
    assert cached_bin.read_bytes() == b"ELFx"


def test_ensure_workspace_cache_miss_is_silent_noop(tmp_path: Path, upstream_repo: Path) -> None:
    from robomp.artifact_cache import ArtifactCache

    cache = ArtifactCache(tmp_path / "empty-cache")
    mgr = SandboxManager(
        tmp_path / "workspaces",
        artifact_cache=cache,
        profile_resolver=lambda _repo: _artifact_profile(_ARTIFACT_SPEC),
    )
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=13,
        title="miss",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    # Cache is empty so the workspace ends up identical to the no-cache case.
    assert ws.repo_dir.is_dir()
    assert not (ws.repo_dir / "build" / "out").exists()


def test_populate_artifact_caches_runs_every_spec_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = ArtifactCacheSpec(name="broken", key_paths=("x",), output_dir="broken/out", required_files=("a",))
    first = ArtifactCacheSpec(name="first", key_paths=("x",), output_dir="first/out", required_files=("a",))
    second = ArtifactCacheSpec(name="second", key_paths=("y",), output_dir="nested/second", required_files=("b",))
    populated: list[tuple[str, str, str, Path, object]] = []

    def fake_key(repo_dir: Path, spec: ArtifactCacheSpec, *, slot_uid: int | None) -> str:
        if spec.name == "broken":
            raise RuntimeError("git cat-file failed")
        return f"key-{spec.name}"

    def fake_populate(
        spec: ArtifactCacheSpec, repo: str, key: str, dest_dir: Path, *, owner: tuple[int, int] | None = None
    ) -> None:
        populated.append((spec.name, repo, key, dest_dir, owner))
        if spec.name == "first":
            raise OSError("disk full")

    monkeypatch.setattr("robomp.sandbox.artifact_compute_key", fake_key)
    mgr = SandboxManager(tmp_path / "workspaces")
    mgr.artifact_cache = SimpleNamespace(populate_workspace=fake_populate)  # type: ignore[assignment]
    ws = _workspace(tmp_path / "ws")

    mgr._populate_artifact_caches(ws, profile=_artifact_profile(broken, first, second), slot_uid=None)

    # A key failure skips only its spec; a populate failure does not stop later specs.
    assert populated == [
        ("first", "octo/widget", "key-first", ws.repo_dir / "first/out", None),
        ("second", "octo/widget", "key-second", ws.repo_dir / "nested/second", None),
    ]


def test_populate_artifact_caches_skips_without_specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("must not compute keys or populate without configured specs")

    monkeypatch.setattr("robomp.sandbox.artifact_compute_key", fail)
    mgr = SandboxManager(tmp_path / "workspaces")
    mgr.artifact_cache = SimpleNamespace(populate_workspace=fail)  # type: ignore[assignment]

    mgr._populate_artifact_caches(_workspace(tmp_path / "ws"), profile=RepoProfile(), slot_uid=None)


def test_repo_lock_is_per_repo_identity(tmp_path: Path) -> None:
    mgr = SandboxManager(tmp_path)
    assert mgr._repo_lock("o/r") is mgr._repo_lock("o/r")
    assert mgr._repo_lock("o/r") is not mgr._repo_lock("o/r2")


def test_repo_lock_serializes_same_repo(tmp_path: Path) -> None:
    # Deterministic: while one thread holds the repo lock, a probe from a
    # DIFFERENT thread must fail to acquire the SAME repo's lock non-blockingly.
    mgr = SandboxManager(tmp_path)
    held = threading.Event()
    release = threading.Event()
    probe_result: dict[str, bool] = {}

    def holder() -> None:
        with mgr._repo_lock("o/r"):
            held.set()
            assert release.wait(2.0), "probe never completed"

    def probe() -> None:
        assert held.wait(2.0), "holder never acquired the lock"
        lock = mgr._repo_lock("o/r")
        got = lock.acquire(blocking=False)
        probe_result["acquired"] = got
        if got:
            lock.release()
        release.set()

    th = threading.Thread(target=holder)
    tp = threading.Thread(target=probe)
    th.start()
    tp.start()
    th.join(3.0)
    tp.join(3.0)
    # Same repo, held cross-thread -> non-blocking acquire MUST fail.
    assert probe_result.get("acquired") is False, (
        "same-repo lock was acquirable from another thread while held (did not serialize)"
    )


def test_repo_lock_allows_distinct_repos_to_overlap(tmp_path: Path) -> None:
    # Deterministic: holding one repo's lock must NOT block acquiring a
    # DIFFERENT repo's lock from another thread.
    mgr = SandboxManager(tmp_path)
    held = threading.Event()
    release = threading.Event()
    probe_result: dict[str, bool] = {}

    def holder() -> None:
        with mgr._repo_lock("o/a"):
            held.set()
            assert release.wait(2.0), "probe never completed"

    def probe() -> None:
        assert held.wait(2.0), "holder never acquired the lock"
        lock = mgr._repo_lock("o/b")
        got = lock.acquire(blocking=False)
        probe_result["acquired"] = got
        if got:
            lock.release()
        release.set()

    th = threading.Thread(target=holder)
    tp = threading.Thread(target=probe)
    th.start()
    tp.start()
    th.join(3.0)
    tp.join(3.0)
    # Distinct repos -> the other lock is free -> non-blocking acquire succeeds.
    assert probe_result.get("acquired") is True, (
        "distinct-repo lock was NOT acquirable while an unrelated repo's lock was held"
    )


def test_ensure_workspace_acquires_repo_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.artifact_cache = None
    real = threading.RLock()
    events: list[str | tuple[str, str]] = []

    class Rec:
        def __enter__(self) -> Rec:
            events.append("acquire")
            real.acquire()
            return self

        def __exit__(self, *a: object) -> bool:
            real.release()
            events.append("release")
            return False

    def fake_lock(repo: str) -> Rec:
        events.append(("lock", repo))
        return Rec()

    def held() -> int:
        return events.count("acquire") - events.count("release")

    pool_work: list[int] = []
    monkeypatch.setattr(mgr, "_repo_lock", fake_lock)
    mgr.transport = SimpleNamespace(
        clone_pool=lambda **k: pool_work.append(held()),
        fetch_pool=lambda **k: pool_work.append(held()),
        fetch_base_ref=lambda **k: pool_work.append(held()),
        fetch_pr_head=lambda **k: None,
    )  # type: ignore
    ok = subprocess.CompletedProcess(["x"], 0, "0" * 40, "")
    monkeypatch.setattr("robomp.sandbox._safe_run", lambda *a, **k: ok)
    monkeypatch.setattr("robomp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("robomp.sandbox._provision_runtime_dirs", lambda *a, **k: None)
    monkeypatch.setattr(mgr, "_open_checkout", lambda *a, **k: pool_work.append(held()) or {})

    ws = mgr.ensure_workspace(
        repo="o/r",
        number=1,
        title="t",
        clone_url="https://x/o/r.git",
        default_branch="main",
        author_name="n",
        author_email="e@e",
        slot_uid=None,
    )
    assert ("lock", "o/r") in events
    assert len(pool_work) == 3 and all(pool_work)
    assert held() == 0
    assert ws.repo_full_name == "o/r"

    # Its other callers do not hold the lock themselves.
    pool_work.clear()
    mgr.ensure_clone(repo="o/r", clone_url="https://x/o/r.git", default_branch="main")
    assert pool_work == [1]


def test_remove_workspace_acquires_repo_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = SandboxManager(tmp_path)
    events: list[str | tuple[str, str]] = []
    real = threading.RLock()

    class Rec:
        def __enter__(self) -> Rec:
            events.append("acquire")
            real.acquire()
            return self

        def __exit__(self, *a: object) -> bool:
            real.release()
            events.append("release")
            return False

    monkeypatch.setattr(mgr, "_repo_lock", lambda repo: (events.append(("lock", repo)), Rec())[1])
    # ws_root does not exist -> remove_workspace just no-ops inside the lock
    mgr.remove_workspace(repo="o/r", number=99)
    assert ("lock", "o/r") in events
    assert events.count("acquire") == 1 and events.count("release") == 1


def test_safe_run_timeout_returns_124(monkeypatch: pytest.MonkeyPatch) -> None:
    import robomp.sandbox as s

    seen: dict[str, object] = {}

    def boom(*a: object, **k: object) -> subprocess.CompletedProcess:
        seen["timeout"] = k.get("timeout")
        cmd = a[0] if a else k.get("args", ["git"])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)  # type: ignore

    monkeypatch.setattr("robomp.sandbox.subprocess.run", boom)
    r = s._safe_run(["git", "status"])
    assert r.returncode == 124
    assert seen["timeout"] == s._DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT


def test_ensure_workspace_raises_when_remote_branch_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.artifact_cache = None
    mgr.transport = SimpleNamespace(
        clone_pool=lambda **k: None,
        fetch_pool=lambda **k: None,
        fetch_base_ref=lambda **k: None,
        fetch_pr_head=lambda **k: None,
    )  # type: ignore

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd and cmd[-1].startswith("refs/remotes/origin/feature/x"):
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "0" * 40, "")

    monkeypatch.setattr("robomp.sandbox._safe_run", fake_safe_run)
    monkeypatch.setattr("robomp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("robomp.sandbox._provision_runtime_dirs", lambda *a, **k: None)
    monkeypatch.setattr(mgr, "_open_checkout", lambda *a, **k: None)

    with pytest.raises(GitCommandError):
        mgr.ensure_workspace(
            repo="o/r",
            number=1,
            title="t",
            clone_url="https://x/o/r.git",
            default_branch="main",
            author_name="n",
            author_email="e@e",
            existing_branch="feature/x",
            slot_uid=None,
        )


def test_ensure_workspace_raises_when_symbolic_ref_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.artifact_cache = None
    mgr.transport = SimpleNamespace(
        clone_pool=lambda **k: None,
        fetch_pool=lambda **k: None,
        fetch_base_ref=lambda **k: None,
        fetch_pr_head=lambda **k: None,
    )  # type: ignore

    # Resume: the checkout is already there.
    (mgr.workspace_root("o/r", 1) / "repo" / ".git").mkdir(parents=True)

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("robomp.sandbox._safe_run", fake_safe_run)
    monkeypatch.setattr("robomp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("robomp.sandbox._provision_runtime_dirs", lambda *a, **k: None)
    monkeypatch.setattr(mgr, "_open_checkout", lambda *a, **k: None)

    with pytest.raises(GitCommandError):
        mgr.ensure_workspace(
            repo="o/r",
            number=1,
            title="t",
            clone_url="https://x/o/r.git",
            default_branch="main",
            author_name="n",
            author_email="e@e",
            existing_branch="feature/x",
            slot_uid=None,
        )


def _ensure(mgr: SandboxManager, upstream_repo: Path, number: int, **kwargs: Any) -> Workspace:
    return mgr.ensure_workspace(
        repo="octo/widget",
        number=number,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
        **kwargs,
    )


def _head(repo_dir: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo_dir: Path, name: str) -> str:
    (repo_dir / name).write_text(f"{name}\n", encoding="utf-8")
    _git(["add", name], cwd=repo_dir)
    _git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", name], cwd=repo_dir)
    return _head(repo_dir)


def test_checkouts_share_no_repository(tmp_path: Path, upstream_repo: Path) -> None:
    """What one issue does to its repository must stay invisible to the pool and to every other issue."""
    mgr = SandboxManager(tmp_path / "workspaces")
    first, second = _ensure(mgr, upstream_repo, 21), _ensure(mgr, upstream_repo, 22)
    pool = mgr.pool_path("octo/widget")

    _git(["config", "core.fsmonitor", "/tmp/evil"], cwd=first.repo_dir)
    commit = _commit(first.repo_dir, "one.txt")
    _git(["update-ref", "refs/remotes/origin/main", commit], cwd=first.repo_dir)
    _git(["replace", "-f", "HEAD", "HEAD~1"], cwd=first.repo_dir)

    for repo in (pool, second.repo_dir):
        refs = subprocess.run(["git", "for-each-ref"], cwd=repo, capture_output=True, text=True, check=True).stdout
        assert commit not in refs
        assert "refs/replace" not in refs
        assert "fsmonitor" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_resuming_refreshes_origin_refs_and_keeps_work(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    seed = tmp_path / "seed"
    _git(["push", "origin", "main:topic"], cwd=seed)
    ws = _ensure(mgr, upstream_repo, 21)
    mine = _commit(ws.repo_dir, "mine.txt")
    (ws.repo_dir / "draft.txt").write_text("draft\n", encoding="utf-8")
    (ws.repo_dir / ".git" / "objects" / "info" / "alternates").unlink()
    _git(["push", "origin", ":topic"], cwd=seed)
    _git(["push", "origin", "main:topic/nested"], cwd=seed)
    upstream = _commit(seed, "upstream.txt")
    _git(["push", "origin", "main"], cwd=seed)

    again = _ensure(mgr, upstream_repo, 21)

    refs = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:lstrip=3) %(objectname)", "refs/remotes/origin"],
        cwd=again.repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    assert f"main {upstream}" in refs
    assert any(ref.startswith("topic/nested ") for ref in refs)
    assert not any(ref.startswith("topic ") for ref in refs)
    assert _head(again.repo_dir) == mine
    assert (again.repo_dir / "draft.txt").exists()


def test_a_lost_checkout_continues_from_its_pushed_branch(tmp_path: Path, upstream_repo: Path) -> None:
    from robomp.git_ops import push as git_push

    # Triage renames the branch, so the generated name no longer finds it.
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = _ensure(mgr, upstream_repo, 21)
    renamed = rename_workspace_branch(ws, "renamed")
    pushed = _commit(ws.repo_dir, "pushed.txt")
    git_push(ws.repo_dir, pool_dir=mgr.pool_path("octo/widget"), branch=renamed, expected_head=pushed, token=None)
    shutil.rmtree(ws.repo_dir)

    again = _ensure(mgr, upstream_repo, 21, recorded_branch=renamed)
    assert (again.branch, _head(again.repo_dir)) == (renamed, pushed)

    never_pushed = _ensure(mgr, upstream_repo, 22, recorded_branch="farm/abc12345/never-pushed")
    assert never_pushed.branch != "farm/abc12345/never-pushed"


def test_resuming_ignores_a_branch_of_another_issue(tmp_path: Path, upstream_repo: Path) -> None:
    """The slot writes HEAD, and the push goes to the workspace's branch."""
    mgr = SandboxManager(tmp_path / "workspaces")
    victim = _ensure(mgr, upstream_repo, 20).branch
    ws = _ensure(mgr, upstream_repo, 21)
    ours = _head(ws.repo_dir)
    _git(["checkout", "-b", victim], cwd=ws.repo_dir)
    _commit(ws.repo_dir, "scratch.txt")

    again = _ensure(mgr, upstream_repo, 21)
    assert again.branch == ws.branch
    # A push sends HEAD, so HEAD has to be on that branch too; the work itself is kept.
    assert _head(again.repo_dir) == ours
    assert (again.repo_dir / "scratch.txt").exists()


def test_resuming_brings_in_what_a_maintainer_pushed(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws, theirs = _pushed_then_extended(mgr, tmp_path, upstream_repo)

    assert _head(_ensure(mgr, upstream_repo, 21).repo_dir) == theirs


def test_a_push_after_resuming_never_replaces_a_maintainers_commit(tmp_path: Path, upstream_repo: Path) -> None:
    from robomp.git_ops import push as git_push

    mgr = SandboxManager(tmp_path / "workspaces")
    ws, theirs = _pushed_then_extended(mgr, tmp_path, upstream_repo)
    _commit(ws.repo_dir, "unpushed.txt")

    again = _ensure(mgr, upstream_repo, 21)
    diverged = _commit(again.repo_dir, "more.txt")
    pool = mgr.pool_path("octo/widget")
    with pytest.raises(GitCommandError):
        git_push(again.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=diverged, token=None)

    # Once the agent has fetched and merged them, the push goes through.
    _git(["fetch", "-q", "origin"], cwd=again.repo_dir)
    _git(["rebase", "-q", f"origin/{ws.branch}"], cwd=again.repo_dir)
    merged = _head(again.repo_dir)
    git_push(again.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=merged, token=None)
    _git(["merge-base", "--is-ancestor", theirs, merged], cwd=again.repo_dir)


def _pushed_then_extended(mgr: SandboxManager, tmp_path: Path, upstream_repo: Path) -> tuple[Workspace, str]:
    """A checkout whose pushed branch got another commit from a maintainer, and that commit."""
    from robomp.git_ops import push as git_push

    ws = _ensure(mgr, upstream_repo, 21)
    mine = _commit(ws.repo_dir, "mine.txt")
    pool = mgr.pool_path("octo/widget")
    git_push(ws.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=mine, token=None)
    seed = tmp_path / "seed"
    _git(["fetch", "origin", ws.branch], cwd=seed)
    _git(["checkout", "-b", "theirs", "FETCH_HEAD"], cwd=seed)
    theirs = _commit(seed, "maintainer.txt")
    _git(["push", "origin", f"theirs:{ws.branch}"], cwd=seed)
    return ws, theirs


def test_a_resumed_review_follows_the_pull_request(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    seed = tmp_path / "seed"
    _git(["checkout", "-b", "contrib"], cwd=seed)
    first = _commit(seed, "one.txt")
    _git(["push", "origin", "HEAD:refs/pull/9/head"], cwd=seed)
    ws = _ensure(mgr, upstream_repo, 9, pr_head=9)
    assert _head(ws.repo_dir) == first
    # An earlier attempt may leave edits and a branch of its own.
    _git(["checkout", "-q", "-b", "tmp"], cwd=ws.repo_dir)
    (ws.repo_dir / "one.txt").write_text("edited", encoding="utf-8")

    second = _commit(seed, "two.txt")
    _git(["push", "origin", "HEAD:refs/pull/9/head"], cwd=seed)
    again = _ensure(mgr, upstream_repo, 9, pr_head=9)

    assert _head(again.repo_dir) == second
    assert (again.repo_dir / "one.txt").read_text(encoding="utf-8") != "edited"


def test_an_interrupted_clone_is_started_over(tmp_path: Path, upstream_repo: Path) -> None:
    """A killed `git clone` leaves a repository that looks usable but has no commits."""
    mgr = SandboxManager(tmp_path / "workspaces")
    pool = mgr.pool_path("octo/widget")

    def killed(args: list[str], *_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        _git(["init", "-q", args[-1]], cwd=tmp_path)
        return subprocess.CompletedProcess(args, 124, "", "timed out")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("robomp.git_ops._run_pool_git", killed)
        with pytest.raises(GitCommandError):
            _ensure(mgr, upstream_repo, 21)
    assert not pool.exists()

    assert _head(_ensure(mgr, upstream_repo, 21).repo_dir) == _head(tmp_path / "seed")


def test_a_reopened_issue_starts_from_the_default_branch(tmp_path: Path, upstream_repo: Path) -> None:
    from robomp.git_ops import push as git_push

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = _ensure(mgr, upstream_repo, 21)
    old = _commit(ws.repo_dir, "old.txt")
    pool = mgr.pool_path("octo/widget")
    git_push(ws.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=old, token=None)
    mgr.remove_workspace(repo="octo/widget", number=21)

    again = _ensure(mgr, upstream_repo, 21)

    assert again.branch == ws.branch
    assert _head(again.repo_dir) == _head(tmp_path / "seed")
    # The new work may replace the branch it left behind.
    new = _commit(again.repo_dir, "new.txt")
    assert git_push(again.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=new, token=None).head == new


def test_push_refuses_to_replace_commits_only_the_pool_has_seen(tmp_path: Path, upstream_repo: Path) -> None:
    """Another task's fetch must not vouch for a maintainer's push this checkout never saw."""
    from robomp.git_ops import push as git_push

    mgr = SandboxManager(tmp_path / "workspaces")
    pool = mgr.pool_path("octo/widget")
    ws = _ensure(mgr, upstream_repo, 21)
    mine = _commit(ws.repo_dir, "mine.txt")
    git_push(ws.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=mine, token=None)
    seed = tmp_path / "seed"
    _git(["fetch", "origin", ws.branch], cwd=seed)
    _git(["checkout", "-b", "theirs", "FETCH_HEAD"], cwd=seed)
    _commit(seed, "maintainer.txt")
    _git(["push", "origin", f"theirs:{ws.branch}"], cwd=seed)
    _ensure(mgr, upstream_repo, 22)

    amended = _commit(ws.repo_dir, "more.txt")
    with pytest.raises(GitCommandError):
        git_push(ws.repo_dir, pool_dir=pool, branch=ws.branch, expected_head=amended, token=None)


@pytest.mark.parametrize("leftover", ["interrupted", "worktree"])
def test_ensure_workspace_replaces_what_is_not_a_complete_checkout(
    tmp_path: Path, upstream_repo: Path, leftover: str
) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws_root = mgr.workspace_root("octo/widget", 21)
    if leftover == "interrupted":
        (ws_root / "repo.new" / ".git").mkdir(parents=True)
    else:
        # Earlier versions checked issues out as worktrees of the pool.
        (ws_root / "repo").mkdir(parents=True)
        (ws_root / "repo" / ".git").write_text("gitdir: /gone\n", encoding="utf-8")

    ws = _ensure(mgr, upstream_repo, 21)

    assert (ws.repo_dir / ".git").is_dir()
    assert (ws.repo_dir / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert not (ws_root / "repo.new").exists()


def test_ensure_clone_fails_before_fetch_when_origin_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An older deploy may have baked `https://user:pass@…` into origin;
    # `_reset_origin_url` rewrites it before fetch so the PAT never persists. A
    # timed-out `git remote get-url origin` (124) is indeterminate — ensure_clone
    # must fail closed BEFORE fetch_pool rather than fetch against a possibly-
    # credentialed origin.
    mgr = SandboxManager(tmp_path / "workspaces")
    pool = mgr.pool_path("octo/widget")
    (pool / ".git").mkdir(parents=True)  # take the idempotent-refresh path

    fetched = {"called": False}
    mgr.transport = SimpleNamespace(
        fetch_pool=lambda **k: fetched.__setitem__("called", True),
        clone_pool=lambda **k: None,
    )  # type: ignore

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if cmd[:4] == ["git", "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("robomp.sandbox._safe_run", fake_safe_run)

    with pytest.raises(GitCommandError):
        mgr.ensure_clone(repo="octo/widget", clone_url="https://github.com/octo/widget.git", default_branch="main")
    assert fetched["called"] is False, (
        "fetch_pool ran despite an indeterminate origin probe — a legacy credential could persist and be reused"
    )


def test_remove_workspace_when_pool_is_not_a_real_clone(tmp_path: Path) -> None:
    # `ensure_clone` creates the pool dir before cloning, so a failed first
    # clone leaves an empty one.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 41)
    ws_root.mkdir(parents=True, exist_ok=True)
    mgr.pool_path("o/r").mkdir(parents=True, exist_ok=True)

    mgr.remove_workspace(repo="o/r", number=41)

    assert not ws_root.exists()


def _seed_reclaimable_workspace(mgr: SandboxManager, repo: str, number: int) -> Path:
    """Lay out a workspace with dep caches, session state, and source files."""
    ws_root = mgr.workspace_root(repo, number)
    for rel in (
        "repo/node_modules/left-pad",
        "repo/packages/tui/node_modules/dep",
        "repo/src",
        ".omp-session",
        ".omp-xdg/cache/bun-install",
        ".omp-xdg/state/omp",
        ".omp-tmp",
        "artifacts",
    ):
        (ws_root / rel).mkdir(parents=True)
    (ws_root / "repo/node_modules/left-pad/index.js").write_text("x", encoding="utf-8")
    (ws_root / "repo/packages/tui/node_modules/dep/index.js").write_text("x", encoding="utf-8")
    (ws_root / "repo/src/keep.ts").write_text("keep", encoding="utf-8")
    (ws_root / ".omp-session/session.jsonl").write_text("{}", encoding="utf-8")
    (ws_root / ".omp-xdg/cache/bun-install/pkg.tgz").write_text("x", encoding="utf-8")
    (ws_root / ".omp-xdg/state/omp/state.json").write_text("{}", encoding="utf-8")
    (ws_root / ".omp-tmp/scratch").write_text("x", encoding="utf-8")
    (ws_root / "artifacts/run.log").write_text("x", encoding="utf-8")
    return ws_root


_NODE_MODULES_PROFILE = RepoProfile(workspace=WorkspaceConfig(reclaim_dirs=("node_modules",)))


def test_reclaim_workspace_caches_strips_dep_caches_and_preserves_state(tmp_path: Path) -> None:
    # Contract: configured reclaim dirs (root + nested) and the XDG cache/tmp
    # go away; everything a `--continue` resume needs (session, source,
    # artifacts, non-cache XDG state) survives; no `.trash-*` staging dirs
    # are left.
    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=lambda _repo: _NODE_MODULES_PROFILE)
    ws_root = _seed_reclaimable_workspace(mgr, "octo/widget", 7)

    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=7) is True

    assert not (ws_root / "repo/node_modules").exists()
    assert not (ws_root / "repo/packages/tui/node_modules").exists()
    assert not (ws_root / ".omp-xdg/cache").exists()
    assert not (ws_root / ".omp-tmp").exists()
    assert (ws_root / "repo/src/keep.ts").read_text(encoding="utf-8") == "keep"
    assert (ws_root / ".omp-session/session.jsonl").exists()
    assert (ws_root / ".omp-xdg/state/omp/state.json").exists()
    assert (ws_root / "artifacts/run.log").exists()
    assert not list(ws_root.glob(".trash-*"))

    # Second pass: nothing left to reclaim.
    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=7) is False


def test_reclaim_workspace_caches_default_profile_keeps_repo_dirs(tmp_path: Path) -> None:
    # No `reclaim_dirs` configured: repo contents (even dirs named like dep
    # caches) are never touched, but the workspace-private tmp/XDG cache are.
    mgr = SandboxManager(tmp_path / "workspaces")
    ws_root = _seed_reclaimable_workspace(mgr, "octo/widget", 8)

    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=8) is True

    assert (ws_root / "repo/node_modules/left-pad/index.js").exists()
    assert (ws_root / "repo/packages/tui/node_modules/dep/index.js").exists()
    assert (ws_root / "repo/src/keep.ts").exists()
    assert not (ws_root / ".omp-xdg/cache").exists()
    assert not (ws_root / ".omp-tmp").exists()
    assert (ws_root / ".omp-xdg/state/omp/state.json").exists()
    assert not list(ws_root.glob(".trash-*"))


def test_find_reclaim_dirs_empty_names_never_walks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_walk(*_a: object, **_k: object) -> None:
        raise AssertionError("os.walk must not run without reclaim dir names")

    monkeypatch.setattr("robomp.sandbox.os.walk", fail_walk)
    assert _find_reclaim_dirs(tmp_path, ()) == []
    assert _find_reclaim_dirs(tmp_path, ("",)) == []


def test_find_reclaim_dirs_matches_names_within_depth(tmp_path: Path) -> None:
    for rel in ("target", "a/node_modules/inner/node_modules", "a/b/c/d/target", ".git/target"):
        (tmp_path / rel).mkdir(parents=True)

    found = _find_reclaim_dirs(tmp_path, ("node_modules", "target"), max_depth=3)

    # Matches are not descended into, `.git` is pruned, depth past max_depth is skipped.
    assert sorted(found) == sorted([tmp_path / "target", tmp_path / "a" / "node_modules"])


def test_reclaim_workspace_caches_missing_workspace_is_noop(tmp_path: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=404) is False


def test_reclaim_all_caches_sweeps_workspaces_not_pool(tmp_path: Path) -> None:
    # Startup sweep: every workspace dir is stripped (including `.trash-*`
    # leftovers from a reclaim that died mid-delete); the shared clone pool
    # is never touched.
    resolved: list[str] = []

    def resolver(repo: str) -> RepoProfile:
        resolved.append(repo)
        return _NODE_MODULES_PROFILE

    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=resolver)
    ws_a = _seed_reclaimable_workspace(mgr, "octo/widget", 1)
    ws_b = _seed_reclaimable_workspace(mgr, "octo/gadget", 2)
    (ws_b / ".trash-dead").mkdir()
    (ws_b / ".trash-dead/junk").write_text("x", encoding="utf-8")
    pool_marker = mgr.pool / "octo__widget" / "node_modules"
    pool_marker.mkdir(parents=True)

    assert mgr.reclaim_all_caches() == 2
    assert sorted(resolved) == ["octo/gadget", "octo/widget"]

    for ws_root in (ws_a, ws_b):
        assert not (ws_root / "repo/node_modules").exists()
        assert (ws_root / ".omp-session/session.jsonl").exists()
        assert not list(ws_root.glob(".trash-*"))
    assert pool_marker.exists(), "sweep must never touch the shared clone pool"
    assert mgr.reclaim_all_caches() == 0


def test_reclaim_all_caches_resolves_each_workspace_profile(tmp_path: Path) -> None:
    # Reclaim policy is per repo: the repo is recovered from the workspace dir
    # name (repo names may themselves contain `__`).
    profiles = {"octo/widget": _NODE_MODULES_PROFILE, "octo/my__repo": RepoProfile()}
    mgr = SandboxManager(tmp_path / "workspaces", profile_resolver=lambda repo: profiles[repo])
    ws_widget = _seed_reclaimable_workspace(mgr, "octo/widget", 3)
    ws_other = _seed_reclaimable_workspace(mgr, "octo/my__repo", 4)

    assert mgr.reclaim_all_caches() == 2

    assert not (ws_widget / "repo/node_modules").exists()
    assert (ws_other / "repo/node_modules/left-pad/index.js").exists()
    assert not (ws_other / ".omp-tmp").exists()
