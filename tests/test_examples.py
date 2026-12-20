"""The shipped `examples/*/robomp.toml` profiles load, validate, and render."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from robomp import persona
from robomp.provision import render_models_yml
from robomp.repo_config import RepoProfile, load_file_config
from robomp.worker import ReleaseTaskContext

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
EXAMPLE_CONFIGS = sorted(EXAMPLES_DIR.glob("*/robomp.toml"))
OMP_DIR = EXAMPLES_DIR / "oh-my-pi"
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
    return load_file_config(OMP_DIR / "robomp.toml").resolve_repo(OMP_REPO)


def test_reference_examples_are_shipped() -> None:
    assert {path.parent.name for path in EXAMPLE_CONFIGS} >= {"oh-my-pi", "python-uv", "rust-cargo", "tern"}


@pytest.mark.parametrize("path", EXAMPLE_CONFIGS, ids=lambda path: path.parent.name)
def test_example_profiles_validate(path: Path) -> None:
    cfg = load_file_config(path)
    repos = sorted(cfg.configured_repos())
    assert repos, f"{path} configures no repos"
    for repo in repos:
        profile = cfg.resolve_repo(repo)
        assert profile.gates, f"{repo}: example profile defines no gates"
        assert not profile.toolchains.is_empty, f"{repo}: example profile installs no toolchain"
        assert persona.validate_prompts(profile, default_branch="main") == []


@pytest.mark.parametrize("path", EXAMPLE_CONFIGS, ids=lambda path: path.parent.name)
def test_example_gateways_render_models_yml(path: Path) -> None:
    cfg = load_file_config(path)
    assert cfg.gateway is not None, f"{path} declares no [gateway]"

    rendered = render_models_yml(cfg.gateway, configured_models=cfg.all_configured_models())

    assert rendered is not None
    providers = yaml.safe_load(rendered)["providers"]
    assert providers
    for entry in providers.values():
        assert entry["baseUrl"] == cfg.gateway.url
        assert entry["apiKey"] == "ROBOMP_GATEWAY_TOKEN"


def test_oh_my_pi_gateway_renders_pi_native_models_yml() -> None:
    cfg = load_file_config(OMP_DIR / "robomp.toml")
    assert cfg.gateway is not None

    rendered = render_models_yml(cfg.gateway, configured_models=cfg.all_configured_models())

    assert rendered is not None
    providers = yaml.safe_load(rendered)["providers"]
    assert providers
    assert {entry["transport"] for entry in providers.values()} == {"pi-native"}
    assert {entry["baseUrl"] for entry in providers.values()} == {"http://host.docker.internal:4000"}


def test_oh_my_pi_profile_resolves_gates_caches_and_release() -> None:
    cfg = load_file_config(OMP_DIR / "robomp.toml")
    profile = cfg.resolve_repo(OMP_REPO)

    assert [gate.name for gate in profile.gates_for_stage("push")] == ["fix", "check"]
    assert [gate.name for gate in profile.gates_for_stage("open_pr")] == ["fix", "check", "test"]
    assert [gate.name for gate in profile.gates_for_stage("retag")] == ["fix", "check"]
    assert [path.resolve() for path in profile.prompts_dirs] == [(OMP_DIR / "prompts").resolve()]
    assert profile.release.enabled
    assert not cfg.resolve_repo("someone/else").release.enabled


def test_oh_my_pi_layers_rust_extras_on_node_bun_preset() -> None:
    profile = _omp_profile()

    # Inherited from builtin:node-bun.
    assert "bun" in profile.toolchains.tools
    assert profile.toolchains.append_shims == {"node": "bun"}
    assert [step.command for step in profile.workspace.bootstrap] == [
        ("bun", "install", "--frozen-lockfile", "--ignore-scripts")
    ]
    assert "node_modules" in profile.workspace.reclaim_dirs
    assert [cache.env for cache in profile.workspace.private_caches] == ["BUN_INSTALL_CACHE_DIR"]
    assert 'backend = "copyfile"' in profile.workspace.home_files[".bunfig.toml"]
    # Layered by the oh-my-pi profile.
    assert profile.toolchains.rustup
    assert {cache.env: cache.path for cache in profile.workspace.shared_caches} == {
        "CARGO_HOME": "/data/cache/cargo",
        "CARGO_TARGET_DIR": "/data/cache/cargo-target",
        "RUSTUP_HOME": "/data/cache/rustup",
    }
    assert profile.workspace.env["CARGO_TERM_COLOR"] == "never"
    assert profile.workspace.env["OMP_NATIVE_CARGO_PROFILE"] == "ci"


def test_oh_my_pi_natives_cache_builds_on_miss() -> None:
    (natives,) = _omp_profile().artifact_caches

    assert natives.name == "omp-natives"
    assert natives.build_on_miss
    assert natives.build_command == ("bun", "--cwd=packages/natives", "run", "build")
    assert natives.build_timeout == 1800
    assert natives.output_dir == "packages/natives/native"
    assert natives.required_globs == ("pi_natives.*.node",)
    assert set(natives.key_paths) >= {"crates", "Cargo.lock", "rust-toolchain.toml", "packages/natives"}


def test_oh_my_pi_philosophy_reaches_triage_and_pr_review() -> None:
    profile = _omp_profile()
    triage = persona.system_append(
        repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="omp-bot", profile=profile
    )
    review = persona.system_append_pr_review(
        repo=_Repo(), issue=_Issue(is_pull_request=True), workspace=_Workspace(), bot_login="omp-bot", profile=profile
    )

    for out in (triage, review):
        for expected in (
            "Repository philosophy & things to avoid",
            "prompts/**/*.md",
            "packages/catalog/src/compat/rules/*.kdl",
            "bun run gen:compat",
            "crates/builtins/src/<cmd>.rs",
            "alternate screen",
            "Correctness over compatibility",
            "`Parameters<>`",
            "source-grep tests",
            "own words",
        ):
            assert expected in out, expected

    neutral = persona.system_append_pr_review(
        repo=_Repo(), issue=_Issue(is_pull_request=True), workspace=_Workspace(), bot_login="omp-bot"
    )
    assert "Repository philosophy & things to avoid" not in neutral


def test_oh_my_pi_ships_no_dockerfile_and_compose_pulls_prebuilt_images() -> None:
    assert not (OMP_DIR / "Dockerfile").exists()
    compose = yaml.safe_load((OMP_DIR / "compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    robomp, proxy = services["robomp"], services["gh-proxy"]

    for service in (robomp, proxy):
        assert "build" not in service
        assert "healthcheck" in service
        assert "robomp_internal" in service["networks"]
        assert "./robomp.toml:/config/robomp.toml:ro" in service["volumes"]
        # Config files only: the directory (with .env) is never mounted.
        for volume in service["volumes"]:
            source = volume.split(":", 1)[0]
            assert source not in {".", "./"}, volume
            if source.startswith("./"):
                assert (OMP_DIR / source).exists(), volume
    assert robomp["image"] == "ghcr.io/stencil-hq/roboomp:dev"
    assert proxy["image"] == "ghcr.io/stencil-hq/roboomp:latest"
    assert "host.docker.internal:host-gateway" in robomp["extra_hosts"]
    assert "GITHUB_TOKEN" not in robomp["environment"]
    assert "GITHUB_TOKEN" in proxy["environment"]
    assert "ROBOMP_GATEWAY_TOKEN" in robomp["environment"]
    assert compose["networks"]["robomp_internal"]["internal"] is True


def test_oh_my_pi_system_append_carries_omp_triage_policy() -> None:
    profile = _omp_profile()
    out = persona.system_append(
        repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="omp-bot", profile=profile
    )

    for expected in (
        "`bun run fix`",
        "`bun run check`",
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
    assert "bun run check" in description
    assert "bun run test" in description


TERN_DIR = EXAMPLES_DIR / "tern"
TERN_REPO = "stencil-hq/tern"


def _tern_profile() -> RepoProfile:
    return load_file_config(TERN_DIR / "robomp.toml").resolve_repo(TERN_REPO)


def test_tern_example_is_discovered_by_generic_validation() -> None:
    assert TERN_DIR / "robomp.toml" in EXAMPLE_CONFIGS


def test_tern_profile_inherits_rust_cargo_and_layers_workspace_gates() -> None:
    profile = _tern_profile()

    assert profile.toolchains.rustup
    assert set(profile.toolchains.tools) >= {"just", "bun", "uv", "go", "cargo-nextest", "jq"}
    assert profile.toolchains.append_shims == {"node": "bun"}
    assert 'backend = "copyfile"' in profile.workspace.home_files[".bunfig.toml"]
    assert {cache.env for cache in profile.workspace.shared_caches} >= {
        "CARGO_HOME",
        "CARGO_TARGET_DIR",
        "RUSTUP_HOME",
        "UV_CACHE_DIR",
        "GOMODCACHE",
        "GOCACHE",
    }
    assert "BUN_INSTALL_CACHE_DIR" in {cache.env for cache in profile.workspace.private_caches}

    bootstrap = {step.name: step for step in profile.workspace.bootstrap}
    assert bootstrap["bun-install"].command == ("bun", "install", "--frozen-lockfile", "--ignore-scripts")
    assert bootstrap["fetch-assets"].command == ("just", "assets", "lib", "app", "tools/oracle/native")

    gates = {gate.name: gate for gate in profile.gates}
    assert gates["fmt"].command == ("just", "fmt") and gates["fmt"].mutates
    assert gates["fmt-check"].command == ("just", "fmt-check") and not gates["fmt-check"].mutates
    assert gates["boundary"].command == ("just", "boundary")
    assert gates["css-ts-lint"].command == ("bun", "run", "lint")
    assert gates["css-ts-lint"].when_package_json_script == "lint"
    assert gates["clippy"].command == ("just", "clippy")
    assert gates["test"].command == ("just", "test")
    assert gates["test"].on == ("open_pr",)
    every_stage = ["fmt", "fmt-check", "boundary", "css-ts-lint", "clippy"]
    for stage in ("push", "retag"):
        assert [gate.name for gate in profile.gates_for_stage(stage)] == every_stage
    assert [gate.name for gate in profile.gates_for_stage("open_pr")] == [*every_stage, "test"]

    assert profile.triage.area_labels
    assert profile.triage.platform_labels
    assert {"agent", "gpu"} <= set(profile.triage.custom_dimensions)

    assert profile.pr_template.required_sections == (
        "## What changed",
        "## Repro",
        "## Cause",
        "## Fix",
        "## Verification",
    )

    assert not profile.release.enabled
    assert profile.release.commit_prefix == "docs(tern): cut the "
    assert profile.release.tag_prefix == "v"


def test_tern_prompts_render_philosophy_triage_review_and_release() -> None:
    profile = _tern_profile()
    repo = _Repo(full_name=TERN_REPO)
    issue = _Issue(repo=TERN_REPO)
    triage = persona.system_append(
        repo=repo, issue=issue, workspace=_Workspace(), bot_login="tern-bot", profile=profile
    )
    review_system = persona.system_append_pr_review(
        repo=repo,
        issue=_Issue(repo=TERN_REPO, is_pull_request=True),
        workspace=_Workspace(),
        bot_login="tern-bot",
        profile=profile,
    )
    kickoff = persona.kickoff_pr_review(
        repo=repo,
        pr=_Pr(head_repo="alice/tern", html_url="https://github.com/stencil-hq/tern/pull/99"),
        workspace=_Workspace(),
        profile=profile,
    )
    release = ReleaseTaskContext(
        tag="v1.0.0",
        version="1.0.0",
        round=1,
        max_rounds=profile.release.max_rounds,
        head_sha="a" * 40,
        default_branch="main",
        failures_text="## CI / macos-test (failure)",
        run_urls=(),
    )
    release_out = persona.system_append_release(
        repo=repo,
        release=release,
        workspace=_Workspace(branch="main"),
        release_commit_prefix=profile.release.commit_prefix,
        profile=profile,
    )

    assert "# Repository philosophy & things to avoid" in triage
    assert "# Repository philosophy & things to avoid" in review_system
    assert "app/tern/CHANGELOG.md" in triage
    assert "## What changed" in triage
    review = review_system + kickoff
    assert "parking_lot" in review
    assert "stencil_thread" in review
    for prompt in (triage, review):
        assert "Visual comparison" in prompt
        assert "just tern-shots" in prompt
        assert "TERN_SHOT_OUT" in prompt
    assert "macos-test" in release_out
    assert "just clippy" in release_out


def test_tern_compose_and_dockerfile() -> None:
    dockerfile = TERN_DIR / "Dockerfile"
    assert dockerfile.is_file()
    assert "FROM ghcr.io/stencil-hq/roboomp:dev" in dockerfile.read_text(encoding="utf-8")

    compose = yaml.safe_load((TERN_DIR / "compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    robomp, proxy = services["robomp"], services["gh-proxy"]

    assert proxy["image"] == "ghcr.io/stencil-hq/roboomp:latest"
    assert robomp["depends_on"]["gh-proxy"]["condition"] == "service_healthy"
    for service in (robomp, proxy):
        assert "healthcheck" in service
        for volume in service.get("volumes", []):
            source, _, rest = volume.partition(":")
            target = rest.split(":", 1)[0]
            assert not (source in {".", "./"} and target == "/config"), volume
            assert source not in {".", "./"}, volume
            if source.startswith("./"):
                assert (TERN_DIR / source).exists(), volume
    for name, service in services.items():
        env = service.get("environment") or {}
        has_token = "GITHUB_TOKEN" in (env if isinstance(env, dict) else [e.split("=", 1)[0] for e in env])
        assert has_token == (name == "gh-proxy"), name
