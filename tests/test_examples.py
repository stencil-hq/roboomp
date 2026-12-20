"""The shipped `examples/*/robomp.toml` profiles load, validate, and render."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from robomp import persona
from robomp.repo_config import RepoProfile, load_file_config
from robomp.worker import ReleaseTaskContext

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
EXAMPLE_CONFIGS = sorted(EXAMPLES_DIR.glob("*/robomp.toml"))
OMP_REPO = "can1357/oh-my-pi"


@dataclass(slots=True, frozen=True)
class _Repo:
    full_name: str = OMP_REPO
    default_branch: str = "main"
    clone_url: str = ""
    private: bool = False


@dataclass(slots=True, frozen=True)
class _Issue:
    repo: str = OMP_REPO
    number: int = 1080
    title: str = "broken thing"
    body: str = "the body text"
    state: str = "open"
    author: str = "alice"
    labels: tuple[str, ...] = ()
    is_pull_request: bool = False


@dataclass(slots=True, frozen=True)
class _Workspace:
    branch: str = "farm/abc/test"
    session_dir: str = "/tmp/session"
    context_dir: str = "/tmp/ctx"
    repo_dir: str = "/tmp/repo"


@dataclass(slots=True, frozen=True)
class _Pr:
    number: int = 99
    author: str = "alice"
    head_ref: str = "fix-crash"
    base_ref: str = "main"
    head_repo: str = "alice/oh-my-pi"
    html_url: str = "https://github.com/can1357/oh-my-pi/pull/99"


def _omp_profile() -> RepoProfile:
    return load_file_config(EXAMPLES_DIR / "oh-my-pi" / "robomp.toml").resolve_repo(OMP_REPO)


def test_reference_examples_are_shipped() -> None:
    assert {path.parent.name for path in EXAMPLE_CONFIGS} >= {"oh-my-pi", "python-uv", "rust-cargo"}


@pytest.mark.parametrize("path", EXAMPLE_CONFIGS, ids=lambda path: path.parent.name)
def test_example_profiles_validate(path: Path) -> None:
    cfg = load_file_config(path)
    repos = sorted(cfg.configured_repos())
    assert repos, f"{path} configures no repos"
    for repo in repos:
        profile = cfg.resolve_repo(repo)
        assert profile.gates, f"{repo}: example profile defines no gates"
        assert persona.validate_prompts(profile, default_branch="main") == []


def test_oh_my_pi_profile_resolves_gates_caches_and_release() -> None:
    cfg = load_file_config(EXAMPLES_DIR / "oh-my-pi" / "robomp.toml")
    profile = cfg.resolve_repo(OMP_REPO)

    assert [gate.name for gate in profile.gates_for_stage("push")] == ["fix", "check"]
    assert [gate.name for gate in profile.gates_for_stage("open_pr")] == ["fix", "check", "test"]
    assert [gate.name for gate in profile.gates_for_stage("retag")] == ["fix", "check"]
    assert [cache.name for cache in profile.artifact_caches] == ["omp-natives"]
    assert [path.resolve() for path in profile.prompts_dirs] == [(EXAMPLES_DIR / "oh-my-pi" / "prompts").resolve()]
    assert profile.release.enabled
    assert not cfg.resolve_repo("someone/else").release.enabled


def test_oh_my_pi_system_append_carries_omp_triage_policy() -> None:
    profile = _omp_profile()
    out = persona.system_append(
        repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="omp-bot", profile=profile
    )

    for expected in (
        "`bun run fix`",
        "`bun check`",
        "`bun run test`",
        "prompts/**/*.md",
        "packages/*/CHANGELOG.md",
        "omp used as shipped",
        "vendor RLHF",
        "alternate screen",
        "provider:",
        "platform:wsl",
        "## Repro",
        "Fixes #1080",
    ):
        assert expected in out, expected

    neutral = persona.system_append(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="omp-bot")
    assert "prompts/**/*.md" not in neutral
    assert "bun run fix" not in neutral


def test_oh_my_pi_pr_review_carries_agents_md_conventions() -> None:
    out = persona.kickoff_pr_review(repo=_Repo(), pr=_Pr(), workspace=_Workspace(), profile=_omp_profile())

    for expected in (
        "mock.module()",
        "## [Unreleased]",
        "Handlebars",
        "`node:*`",
        "ReturnType<>",
        "cap P2",
        "review:p0",
        "provider:",
    ):
        assert expected in out, expected


def test_oh_my_pi_release_carries_omp_local_checks() -> None:
    profile = _omp_profile()
    release = ReleaseTaskContext(
        tag="v17.2.8",
        version="17.2.8",
        round=1,
        max_rounds=profile.release.max_rounds,
        head_sha="a" * 40,
        default_branch="main",
        failures_text="## CI / check (failure)",
        run_urls=(),
    )
    out = persona.system_append_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
        release_commit_prefix=profile.release.commit_prefix,
        profile=profile,
    )

    assert "`chore: bump version to 17.2.8`" in out
    assert "Bazel/vmon" in out
    assert "cargo check -p <crate>" in out
    assert "`bun check`" in out


def test_oh_my_pi_open_pr_tool_description_names_full_gate_chain() -> None:
    description = persona.host_tool_description("gh_open_pr", profile=_omp_profile(), default_branch="main")

    assert "bun run fix" in description
    assert "bun check" in description
    assert "bun run test" in description
