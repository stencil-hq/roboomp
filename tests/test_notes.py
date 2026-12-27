"""Tests for repo_notes storage, FTS5/path retrieval, caps, staleness, search_notes, and pre-push advisory."""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from omp_rpc import HostToolContext, RpcCommandError

from robomp.db import Database
from robomp.github_client import GitHubClient, IssueInfo, RepoInfo
from robomp.host_tools import ToolBindings, build
from robomp.notes import (
    extract_paths_from_text,
    prune_stale_notes,
    relevant_notes_for_issue,
    relevant_notes_for_paths,
)
from robomp.repo_config import NotesConfig, RepoProfile
from robomp.sandbox import LocalGitTransport, SandboxManager, Workspace


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "robomp-bot",
            "GIT_AUTHOR_EMAIL": "robomp-bot@example.invalid",
            "GIT_COMMITTER_NAME": "robomp-bot",
            "GIT_COMMITTER_EMAIL": "robomp-bot@example.invalid",
        }
    )
    return subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_notes_path_matching_ranks_exact_over_dir_and_reinforcements(db: Database) -> None:
    dir_note = db.create_repo_note(
        repo="octo/widget",
        kind="invariant",
        title="LSP directory rule",
        body="Rule: journal all lsp edits.",
        paths=("packages/agent/src/lsp/",),
    )
    exact_note = db.create_repo_note(
        repo="octo/widget",
        kind="sibling_checklist",
        title="LSP edits exact rule",
        body="Rule: check both client.ts and edits.ts.",
        paths=("packages/agent/src/lsp/edits.ts",),
    )
    unrelated = db.create_repo_note(
        repo="octo/widget",
        kind="pitfall",
        title="Browser profile leak",
        body="Rule: register postmortem hook.",
        paths=("packages/agent/src/browser/launch.ts",),
    )

    matches = relevant_notes_for_paths(db, "octo/widget", ["packages/agent/src/lsp/edits.ts"], limit=5)
    assert [m.id for m in matches] == [exact_note.id, dir_note.id]
    assert unrelated.id not in [m.id for m in matches]


def test_relevant_notes_for_issue_uses_cited_paths_and_filters_noise(db: Database) -> None:
    shim_note = db.create_repo_note(
        repo="octo/widget",
        kind="pitfall",
        title="Copied mise shims defeat symlink check",
        body="Rule: verify sys.executable inside boot.py instead of resolving symlinks.",
        paths=("crates/shell/src/warm.rs",),
        symbols=("interpreter", "sys.executable"),
    )
    db.create_repo_note(
        repo="octo/widget",
        kind="invariant",
        title="Browser profile cleanup on exit",
        body="Rule: register postmortem cleanup whenever --user-data-dir is owned.",
        paths=("packages/agent/src/browser/launch.ts",),
    )

    # Path citation in body hits exact note immediately.
    cited_issue = IssueInfo(
        repo="octo/widget",
        number=10,
        title="Python wrong version",
        body="Looks like `crates/shell/src/warm.rs:42` picks global python.",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=False,
    )
    assert extract_paths_from_text(cited_issue.body) == ("crates/shell/src/warm.rs",)
    hits = relevant_notes_for_issue(db, cited_issue, limit=5)
    assert [n.id for n in hits] == [shim_note.id]

    # Completely unrelated issue gets zero notes (no noise injection).
    unrelated_issue = IssueInfo(
        repo="octo/widget",
        number=11,
        title="Color theme looks dim on solarized",
        body="Background contrast is slightly low in dark mode.",
        state="open",
        author="bob",
        labels=(),
        is_pull_request=False,
    )
    assert relevant_notes_for_issue(db, unrelated_issue, limit=5) == []


def test_enforce_note_caps_supersedes_lowest_value_notes(db: Database) -> None:
    n1 = db.create_repo_note(repo="octo/widget", kind="invariant", title="N1", body="B1", paths=("src/hot.py",))
    n2 = db.create_repo_note(repo="octo/widget", kind="invariant", title="N2", body="B2", paths=("src/hot.py",))
    n3 = db.create_repo_note(repo="octo/widget", kind="invariant", title="N3", body="B3", paths=("src/hot.py",))
    # Reinforce n1 so n1 and n3 outrank n2 (oldest unreinforced).
    db.update_repo_note(n1.id, increment_reinforcements=True)

    archived = db.enforce_note_caps("octo/widget", max_per_file=2, max_per_dir=10)
    assert archived == [n2.id]
    active_ids = {n.id for n in db.list_repo_notes("octo/widget", status="active")}
    assert active_ids == {n1.id, n3.id}
    assert db.get_repo_note(n2.id).status == "superseded"  # type: ignore[union-attr]


def test_prune_stale_notes_marks_deleted_paths_stale(tmp_path: Path, db: Database) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src/keep.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "src/gone.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: init")
    (repo / "src/gone.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: delete gone.py")

    stale_note = db.create_repo_note(
        repo="octo/widget", kind="pitfall", title="Old", body="Gone file", paths=("src/gone.py",)
    )
    mixed_note = db.create_repo_note(
        repo="octo/widget",
        kind="invariant",
        title="Mixed",
        body="One path remains",
        paths=("src/gone.py", "src/keep.py"),
    )

    # Invalid ref must NOT mark everything stale.
    assert prune_stale_notes(repo, db, "octo/widget", ref="origin/nonexistent") == []
    assert db.get_repo_note(stale_note.id).status == "active"  # type: ignore[union-attr]

    pruned = prune_stale_notes(repo, db, "octo/widget", ref="HEAD")
    assert pruned == [stale_note.id]
    assert db.get_repo_note(stale_note.id).status == "stale"  # type: ignore[union-attr]
    assert db.get_repo_note(mixed_note.id).status == "active"  # type: ignore[union-attr]


def _make_worktree_with_origin(tmp_path: Path) -> tuple[Workspace, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    (seed / "src").mkdir()
    (seed / "src/nested.py").write_text("def lookup():\n    return None\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: initial")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-u", "origin", "main")

    sandbox = SandboxManager(tmp_path / "workspaces", transport=LocalGitTransport(token=None))
    ws = sandbox.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="fix nested",
        clone_url=str(bare),
        default_branch="main",
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
    )
    (ws.repo_dir / "src/nested.py").write_text("def lookup():\n    return 'path'\n", encoding="utf-8")
    _git(ws.repo_dir, "add", "src/nested.py")
    _git(ws.repo_dir, "commit", "-m", "fix(shell): search PATH in nested shell")
    return ws, bare


def test_search_notes_and_pre_push_advisory_fires_once(tmp_path: Path, db: Database) -> None:
    ws, _bare = _make_worktree_with_origin(tmp_path)
    db.upsert_issue(
        key="octo/widget#42",
        repo="octo/widget",
        number=42,
        state="reproducing",
        branch=ws.branch,
    )
    db.set_issue_classification("octo/widget#42", "bug")
    note = db.create_repo_note(
        repo="octo/widget",
        kind="sibling_checklist",
        title="Check both process/mod.rs and nested.py",
        body="Rule: PATH lookup is implemented in both top-level and nested shells.",
        paths=("src/nested.py", "src/process.py"),
    )

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        client = GitHubClient(token="test", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
        bindings = ToolBindings(
            db=db,
            github=client,
            git_transport=LocalGitTransport(token=None),
            repo=RepoInfo(full_name="octo/widget", default_branch="main", clone_url="https://x/y.git", private=False),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="nested shell PATH",
                body="fails",
                state="open",
                author="alice",
                labels=("bug",),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="robomp-bot",
            author_email="robomp-bot@example.invalid",
            repo_profile=RepoProfile(notes=NotesConfig(enabled=True, pre_push_advisory=True)),
        )
        tools = {t.name: t for t in build(bindings)}

        def _ctx(call_id: str) -> HostToolContext[Any]:
            return HostToolContext(tool_call_id=call_id, _cancel_event=threading.Event(), _send_update=lambda _p: None)

        ctx = _ctx("tc-1")

        # Validation error on empty search_notes args.
        with pytest.raises(RpcCommandError, match="requires at least one"):
            tools["search_notes"].execute({}, ctx)

        # Query-only search_notes works when `paths` is omitted.
        out = tools["search_notes"].execute({"query": "top-level nested"}, ctx)
        assert f"Note #{note.id}" in out
        assert note.id in bindings.consulted_note_ids

        # Because the note was already consulted via search_notes, gh_push_branch does NOT block!
        push_out = tools["gh_push_branch"].execute({}, _ctx("tc-2"))
        assert f"pushed {ws.branch}" in push_out

        # Now add a SECOND unconsulted note on src/nested.py and push -> blocks ONCE, then passes.
        note2 = db.create_repo_note(
            repo="octo/widget",
            kind="invariant",
            title="Preserve Windows semicolon PATH separator",
            body="Rule: split PATH by ';' on Windows and ':' on Unix.",
            paths=("src/nested.py",),
        )
        with pytest.raises(RpcCommandError, match="pre-publish repository notes advisory") as exc_info:
            tools["gh_push_branch"].execute({}, _ctx("tc-3"))
        assert f"Note #{note2.id}" in str(exc_info.value)
        assert note2.id in bindings.consulted_note_ids
        assert note2.id in db.consulted_note_ids_for_issue("octo/widget#42")

        # Immediate retry passes without repeating the advisory.
        push_out_2 = tools["gh_push_branch"].execute({}, _ctx("tc-4"))
        assert f"pushed {ws.branch}" in push_out_2
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_worker_kickoff_injects_notes_for_pr_review_and_triage(tmp_path: Path, db: Database) -> None:
    from robomp import worker
    from robomp.config import Settings
    from robomp.github_client import PullRequestInfo

    ws, _bare = _make_worktree_with_origin(tmp_path)
    note = db.create_repo_note(
        repo="octo/widget",
        kind="sibling_checklist",
        title="Check nested shell PATH sibling",
        body="Rule: mirror PATH changes between process/mod.rs and src/nested.py.",
        paths=("src/nested.py",),
    )

    loop = asyncio.new_event_loop()
    try:
        client = GitHubClient(token="test", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
        repo = RepoInfo(full_name="octo/widget", default_branch="main", clone_url="https://x/y.git", private=False)
        issue = IssueInfo(
            repo="octo/widget",
            number=77,
            title="Nested shell PATH lookup fails",
            body="See `src/nested.py` line 1.",
            state="open",
            author="alice",
            labels=(),
            is_pull_request=False,
        )
        pr = PullRequestInfo(
            repo="octo/widget",
            number=78,
            html_url="https://github.com/octo/widget/pull/78",
            head_ref="farm/abc12345/fix-nested",
            base_ref="main",
            state="open",
            author="alice",
            head_repo="octo/widget",
            title="fix(shell): search PATH",
            body="",
            head_sha="0" * 40,
        )
        cfg = Settings(
            ROBOMP_GH_PROXY_URL="http://gh-proxy.invalid:8081",
            ROBOMP_GH_PROXY_HMAC_KEY="test-hmac-key-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            GITHUB_WEBHOOK_SECRET="s",
            ROBOMP_BOT_LOGIN="robomp-bot",
            ROBOMP_GIT_AUTHOR_NAME="robomp-bot",
            ROBOMP_GIT_AUTHOR_EMAIL="robomp-bot@example.invalid",
            ROBOMP_REPO_ALLOWLIST="octo/widget",
            ROBOMP_WORKSPACE_ROOT=str(tmp_path / "workspaces"),
            ROBOMP_SQLITE_PATH=str(db.path),
            ROBOMP_LOG_DIR=str(tmp_path / "logs"),
            GITHUB_TOKEN="",
            FORGEJO_TOKEN="",
        )
        inputs = worker.TaskInputs(
            settings=cfg,
            db=db,
            github=client,
            git_transport=LocalGitTransport(token=None),
            repo=repo,
            issue=issue,
            workspace=ws,
            delivery_id="d-kickoff",
        )
        bindings = ToolBindings(
            db=db,
            github=client,
            git_transport=LocalGitTransport(token=None),
            repo=repo,
            issue=issue,
            workspace=ws,
            loop=loop,
            author_name="robomp-bot",
            author_email="robomp-bot@example.invalid",
            repo_profile=RepoProfile(notes=NotesConfig(enabled=True, max_injected_notes=5)),
        )

        review_md = worker._select_kickoff_notes(
            task_kind="review_pr", inputs=inputs, bindings=bindings, pr=pr, resuming=False
        )
        assert f"Note #{note.id}" in review_md
        assert note.id in bindings.consulted_note_ids

        triage_md = worker._select_kickoff_notes(
            task_kind="triage_issue", inputs=inputs, bindings=bindings, pr=None, resuming=False
        )
        assert f"Note #{note.id}" in triage_md
        assert db.get_repo_note(note.id).hits == 2  # type: ignore[union-attr]

        # Resuming runs never re-inject Turn-0 notes.
        assert (
            worker._select_kickoff_notes(
                task_kind="triage_issue", inputs=inputs, bindings=bindings, pr=None, resuming=True
            )
            == ""
        )
    finally:
        loop.close()
