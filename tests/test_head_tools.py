"""`read_file`, `search_files` and `list_files` on a real git repository of a hostile pull request."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from omp_rpc import HostToolContext, RpcCommandError

from robomp import host_tools
from robomp.db import Database
from robomp.host_tools import ToolBindings
from robomp.sandbox import Workspace

_OUTSIDE = "TOP-SECRET-OUTSIDE"
_OLD = "only-in-the-previous-commit"
_UNCOMMITTED = "only-in-the-working-tree"
_LEAKS = (_OUTSIDE, _OLD, _UNCOMMITTED)

Call = Callable[..., str]


def _git(repo: Path, *args: str) -> str:
    env = os.environ | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    identity = ["-c", "user.name=c", "-c", "user.email=c@example.invalid", "-c", "protocol.file.allow=always"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def bindings(db: Database, tmp_path: Path) -> ToolBindings:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(f"{_OUTSIDE}\n")
    root = tmp_path / "ws"
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "old.txt").write_text(f"{_OLD}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "old.txt").unlink()
    files: dict[str, str | bytes] = {
        "src/app.py": "import os\n\ndef Main():\n    return 42\n",
        "src/deep/util.py": "def helper():\n    return 'needle'\n",
        "app/[id]/page.ts": "export const page = 'needle'\n",
        "a:b.txt": "colon file\n",
        ":!x": "bang file\n",
        "-e": "dash file\n",
        "two\nlines.txt": "newline file\n",
        "long.txt": "".join(f"row {n}\n" for n in range(1, 20_001)),
        "wide.txt": "w" * 1_000_000 + "\nafter\n",
        "blob.bin": b"\x89BIN\0needle\n",
        "empty.txt": "",
        "hidden.py": "hidden_backdoor()\n",
        ".gitattributes": "hidden.py binary\n",
        "lib/hidden.js": "nested_backdoor()\n",
        "lib/.gitattributes": "* -diff\n",
    }
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    (repo / "environ").symlink_to("/proc/self/environ")
    (repo / "escape").symlink_to(outside)
    _git(repo, "add", "-A")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},vendor/lib")
    _git(repo, "commit", "-qm", "pull request")
    (repo / "src" / "app.py").write_text(f"{_UNCOMMITTED}\n")
    (repo / "untracked.txt").write_text(f"{_UNCOMMITTED}\n")

    return ToolBindings(
        db=db,
        github=cast(Any, None),
        git_transport=cast(Any, None),
        repo=cast(Any, SimpleNamespace(full_name="octo/widget", default_branch="main")),
        issue=cast(Any, SimpleNamespace(repo="octo/widget", number=7)),
        workspace=Workspace(
            root=root,
            repo_dir=repo,
            session_dir=root / ".omp-session",
            context_dir=root / "context",
            artifacts_dir=root / "artifacts",
            branch="review/pr-7",
            repo_full_name="octo/widget",
            issue_number=7,
        ),
        loop=cast(Any, None),
        author_name="robomp-bot",
        author_email="robomp-bot@example.invalid",
        review_mode=True,
    )


@pytest.fixture
def call(bindings: ToolBindings) -> Call:
    tools = {tool.name: tool for tool in host_tools.build(bindings)}

    def run(name: str, **args: Any) -> str:
        ctx = HostToolContext(tool_call_id="tc-1", _cancel_event=threading.Event(), _send_update=lambda _payload: None)
        return cast(str, tools[name].execute(args, ctx))

    return run


def _audit_rows(bindings: ToolBindings) -> list[tuple[str, str | None, str | None]]:
    rows = bindings.db._conn.execute("SELECT tool, result_json, error FROM tool_calls ORDER BY id").fetchall()
    return [tuple(row) for row in rows]


def test_file_tools_exist_only_in_review_mode(bindings: ToolBindings) -> None:
    names = {"read_file", "search_files", "list_files"}
    assert names <= {tool.name for tool in host_tools.build(bindings)}
    assert names.isdisjoint(tool.name for tool in host_tools.build(replace(bindings, review_mode=False)))


_HOSTILE_PATHS = [
    "/proc/self/environ",
    "/etc/passwd",
    "../../outside/secret.txt",
    "src/../../../outside/secret.txt",
    "escape/secret.txt",
    "environ/x",
    "HEAD~1:old.txt",
    "HEAD:src/app.py",
    ":old.txt",
    "--help",
    "--no-index",
    "--output=pwned",
    "-O/bin/sh",
    ":(top)",
    ":(top)src",
    ":(exclude)src",
    ":(attr:binary)",
    ":!nothing",
    ":/",
    ".git/config",
    "old.txt",
    "untracked.txt",
    "https://example.invalid/",
    "src\0/app.py",
    "\ud800",
]


@pytest.mark.parametrize("path", _HOSTILE_PATHS)
def test_paths_reach_nothing_but_the_head_commit(call: Call, bindings: ToolBindings, path: str) -> None:
    with pytest.raises(RpcCommandError):
        call("read_file", path=path)
    assert _audit_rows(bindings)[-1][2]
    for name, args, nothing in (
        ("search_files", {"pattern": ".", "path": path}, "No matches"),
        ("list_files", {"glob": path}, "No files match"),
    ):
        try:
            answer = call(name, **args)
        except RpcCommandError as exc:
            assert not any(leak in str(exc) for leak in _LEAKS)
        else:
            assert answer.startswith(nothing)
    assert not (bindings.workspace.repo_dir / "pwned").exists()


def test_absolute_path_into_the_checkout_is_refused(call: Call, bindings: ToolBindings) -> None:
    with pytest.raises(RpcCommandError, match="relative to the repository root"):
        call("read_file", path=str(bindings.workspace.repo_dir / "src" / "app.py"))


@pytest.mark.parametrize(
    "pattern", ["--no-index", "--open-files-in-pager=touch pwned", "-f/etc/passwd", "HEAD~1", "--"]
)
def test_search_pattern_is_never_an_option_or_revision(call: Call, bindings: ToolBindings, pattern: str) -> None:
    assert call("search_files", pattern=pattern).startswith("No matches")
    assert not (bindings.workspace.repo_dir / "pwned").exists()


def test_search_and_list_see_only_the_head_commit(call: Call) -> None:
    for leak in _LEAKS:
        assert call("search_files", pattern=leak).startswith("No matches")
    listed = call("list_files").splitlines()
    assert "environ (symlink)" in listed and "escape (symlink)" in listed and "vendor/lib (submodule)" in listed
    assert not {"old.txt", "untracked.txt"} & set(listed)
    assert not any("secret.txt" in name for name in listed)


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("a:b.txt", "colon file"),
        (":!x", "bang file"),
        ("-e", "dash file"),
        ("two\nlines.txt", "newline file"),
        ("app/[id]/page.ts", "export const page = 'needle'"),
    ],
)
def test_odd_file_names_mean_themselves(call: Call, path: str, content: str) -> None:
    assert call("read_file", path=path).splitlines()[1:] == [f"1:{content}"]
    assert call("search_files", pattern=".", path=path).splitlines()[1:] == [f"1:{content}"]
    assert len(call("list_files", glob=path).splitlines()) == 1


def test_file_name_with_a_newline_stays_on_one_line(call: Call) -> None:
    assert '"two\\nlines.txt"' in call("list_files").splitlines()
    assert '"two\\nlines.txt"' in call("search_files", pattern="newline file").splitlines()


def test_symlinks_are_described_not_followed(call: Call, tmp_path: Path) -> None:
    assert call("read_file", path="environ") == "environ is a symlink to /proc/self/environ (not followed)."
    assert call("read_file", path="escape") == f"escape is a symlink to {tmp_path / 'outside'} (not followed)."


def test_read_file_ranges(call: Call) -> None:
    whole = call("read_file", path="./src//app.py").splitlines()
    assert whole[1:] == ["1:import os", "2:", "3:def Main():", "4:    return 42"]
    assert call("read_file", path="src/app.py", start_line=2, end_line=3).splitlines()[1:] == ["2:", "3:def Main():"]
    assert call("read_file", path="long.txt", start_line=19_999).splitlines()[1:] == [
        "19999:row 19999",
        "20000:row 20000",
    ]


@pytest.mark.parametrize(
    "span",
    [{"start_line": 0}, {"start_line": True}, {"end_line": "3"}, {"start_line": 3, "end_line": 2}, {"start_line": 5}],
)
def test_read_file_refuses_bad_ranges(call: Call, span: dict[str, Any]) -> None:
    with pytest.raises(RpcCommandError):
        call("read_file", path="src/app.py", **span)


def test_long_file_can_be_read_in_parts(call: Call) -> None:
    rows: list[str] = []
    start = 1
    while True:
        answer = call("read_file", path="long.txt", start_line=start)
        assert len(answer) < 40_000
        body = answer.splitlines()[1:]
        if not body[-1].startswith("[output limit reached"):
            rows += body
            break
        rows += body[:-1]
        start = int(body[-1].rstrip("]").rpartition("=")[2])
    assert rows == [f"{n}:row {n}" for n in range(1, 20_001)]


def test_endless_line_is_cut(call: Call) -> None:
    answer = call("read_file", path="wide.txt")
    assert len(answer) < 5_000
    assert "[line cut]" in answer and answer.endswith("\n2:after")
    assert len(call("search_files", pattern="^w+$")) < 2_000


def test_read_file_answers_for_what_is_not_text(call: Call) -> None:
    assert "binary file of 12 bytes" in call("read_file", path="blob.bin")
    assert call("read_file", path="empty.txt") == "empty.txt is empty."
    assert "submodule" in call("read_file", path="vendor/lib")
    assert call("read_file", path="src/").splitlines() == ["src is a directory with 2 entries:", "app.py", "deep/"]
    assert "src/" in call("read_file", path=".").splitlines()


def test_search_files_groups_matches_by_file(call: Call) -> None:
    assert call("search_files", pattern=r"\bneedle\b").splitlines() == [
        "app/[id]/page.ts",
        "1:export const page = 'needle'",
        "src/deep/util.py",
        "2:    return 'needle'",
    ]
    assert call("search_files", pattern="needle", path="src/**/*.py").splitlines()[0] == "src/deep/util.py"
    assert call("search_files", pattern="def main").startswith("No matches")
    assert call("search_files", pattern="def main", ignore_case=True).splitlines() == ["src/app.py", "3:def Main():"]


def test_pull_request_cannot_hide_a_file_from_search(call: Call) -> None:
    assert call("search_files", pattern="hidden_backdoor").splitlines()[0] == "hidden.py"
    assert call("search_files", pattern="nested_backdoor").splitlines()[0] == "lib/hidden.js"


def test_search_files_is_capped(call: Call) -> None:
    lines = call("search_files", pattern="row", path="long.txt").splitlines()
    assert lines[-1].startswith("[stopped after 200 matches")
    assert len(lines) == 202


@pytest.mark.parametrize("pattern", ["", "(", "a\nb", "a\0b", "\ud800", None])
def test_search_files_refuses_bad_patterns(call: Call, bindings: ToolBindings, pattern: Any) -> None:
    with pytest.raises(RpcCommandError):
        call("search_files", pattern=pattern)
    assert _audit_rows(bindings)[-1][2]


def test_list_files_globs_and_cap(call: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    assert call("list_files", glob="**/*.py").splitlines() == ["hidden.py", "src/app.py", "src/deep/util.py"]
    assert call("list_files", glob="src/*.py") == "src/app.py"
    assert call("list_files", glob="src") == "src/app.py\nsrc/deep/util.py"
    assert call("list_files", glob="*.rs").startswith("No files match")
    monkeypatch.setattr(host_tools, "_LIST_MAX_NAMES", 1)
    assert call("list_files", glob="src") == "src/app.py\n[1 more; narrow 'glob' to see them]"


def test_slow_git_is_killed(
    call: Call, bindings: ToolBindings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text("#!/bin/sh\nexec sleep 30\n")
    (fake / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(host_tools, "_HEAD_GIT_TIMEOUT", 0.2)
    started = time.monotonic()
    with pytest.raises(RpcCommandError, match="stopped after"):
        call("search_files", pattern="x")
    assert time.monotonic() - started < 10
    assert "stopped after" in (_audit_rows(bindings)[-1][2] or "")


def test_audit_holds_no_file_contents(call: Call, bindings: ToolBindings) -> None:
    call("read_file", path="src/deep/util.py")
    call("search_files", pattern="helper")
    call("list_files")
    rows = _audit_rows(bindings)
    assert [row[0] for row in rows] == ["read_file", "search_files", "list_files"]
    assert all(
        error is None and result and "needle" not in result and "def " not in result for _, result, error in rows
    )
