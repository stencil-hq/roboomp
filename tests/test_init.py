"""`robomp init` scaffolds configs that load, validate and render for every stack."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from robomp import persona
from robomp.cli import main
from robomp.init_cmd import STACK_PRESETS, scaffold_project
from robomp.repo_config import load_file_config

REPO = "acme/widget"


@dataclass(slots=True, frozen=True)
class _Repo:
    full_name: str = REPO
    default_branch: str = "main"
    clone_url: str = ""
    private: bool = False


@dataclass(slots=True, frozen=True)
class _Issue:
    repo: str = REPO
    number: int = 7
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


def _scaffold(target: Path, **kwargs: object) -> list[Path]:
    return scaffold_project(
        target_dir=target,
        repo=REPO,
        bot_login="acme-bot",
        author_email="bot@acme.dev",
        **kwargs,  # type: ignore[arg-type]
    )


def _init_args(target: Path, *extra: str) -> list[str]:
    return ["init", "--dir", str(target), "--repo", REPO, "--bot-login", "acme-bot", "--email", "bot@acme.dev", *extra]


@pytest.mark.parametrize("stack", STACK_PRESETS)
def test_scaffold_config_validates_for_every_stack(tmp_path: Path, stack: str) -> None:
    written = _scaffold(tmp_path, stack=stack)

    assert sorted(path.name for path in written) == [".env.example", "robomp.toml"]
    cfg = load_file_config(tmp_path / "robomp.toml")
    assert cfg.configured_repos() == {REPO}
    assert cfg.repos[REPO].profile == stack
    defaults = cfg.flat_env_defaults()
    assert defaults["bot_login"] == "acme-bot"
    assert defaults["git_author_email"] == "bot@acme.dev"
    assert defaults["github_mode"] == "direct"
    assert defaults["repo_allowlist_raw"] == REPO

    assert cfg.gateway is None

    profile = cfg.resolve_repo(REPO)
    if stack != "generic":
        assert cfg.profiles[stack].extends == f"builtin:{stack}"
        assert not profile.toolchains.is_empty
        assert profile.gates_for_stage("push")
        assert profile.gates_for_stage("open_pr")
        assert profile.workspace.reclaim_dirs or profile.workspace.shared_caches or profile.workspace.private_caches
    assert profile.prompts_dirs == ()
    assert persona.validate_prompts(profile) == []


def test_scaffold_gateway_template_enables_cleanly(tmp_path: Path) -> None:
    _scaffold(tmp_path, stack="rust-cargo")
    config = tmp_path / "robomp.toml"
    text = config.read_text(encoding="utf-8")
    assert "# [gateway]\n" in text

    enabled = re.sub(r"^# (\[gateway\]|type = |url = |token_env = )", r"\1", text, flags=re.MULTILINE)
    config.write_text(enabled, encoding="utf-8")

    gateway = load_file_config(config).gateway
    assert gateway is not None
    assert gateway.type == "omp-gateway"
    assert gateway.token_env == "ROBOMP_GATEWAY_TOKEN"


@pytest.mark.parametrize("stack", STACK_PRESETS)
def test_cli_init_scaffolds_checkable_config(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stack: str
) -> None:
    target = tmp_path / "deploy"
    runner = CliRunner()

    result = runner.invoke(main, _init_args(target, "--stack", stack, "--with-prompts"))

    assert result.exit_code == 0, result.output
    assert "robomp config check" in result.output
    assert "cp .env.example .env" in result.output
    cfg = load_file_config(target / "robomp.toml")
    profile = cfg.resolve_repo(REPO)
    assert profile.prompts_dirs == (target / "prompts",)
    assert persona.validate_prompts(profile) == []

    # The generated file passes `robomp config check` with direct-mode secrets.
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")
    monkeypatch.setenv("ROBOMP_GH_PROXY_URL", "")
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "")
    check = runner.invoke(main, ["--config", str(target / "robomp.toml"), "config", "check", "--json"])
    assert check.exit_code == 0, check.output


def test_with_prompts_fragments_reach_rendered_prompts(tmp_path: Path) -> None:
    written = _scaffold(tmp_path, with_prompts=True)

    fragments = tmp_path / "prompts" / "fragments"
    assert {
        fragments / "philosophy.md",
        fragments / "triage_rules.md",
        fragments / "pr_review_rubric.md",
    } <= set(written)
    profile = load_file_config(tmp_path / "robomp.toml").resolve_repo(REPO)
    assert persona.validate_prompts(profile) == []
    out = persona.system_append(
        repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="acme-bot", profile=profile
    )
    assert "Read `CONTRIBUTING.md`" in out
    review = persona.system_append_pr_review(
        repo=_Repo(), issue=_Issue(is_pull_request=True), workspace=_Workspace(), bot_login="acme-bot", profile=profile
    )
    for rendered in (out, review):
        assert "Repository philosophy & things to avoid" in rendered
        assert "Clean cutovers" in rendered


@pytest.mark.parametrize("stack", STACK_PRESETS)
@pytest.mark.parametrize("mode", ["direct", "proxy"])
def test_with_docker_pulls_prebuilt_image_without_dockerfile(tmp_path: Path, stack: str, mode: str) -> None:
    written = _scaffold(tmp_path, stack=stack, mode=mode, with_docker=True, with_prompts=True)

    assert tmp_path / "docker-compose.yml" in written
    assert not (tmp_path / "Dockerfile").exists()
    compose = yaml.safe_load((tmp_path / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    robomp = services["robomp"]
    assert robomp["image"] == f"ghcr.io/stencil-hq/roboomp:{'dev' if stack == 'rust-cargo' else 'latest'}"
    assert "build" not in robomp
    assert "healthcheck" in robomp
    assert {"./robomp.toml:/config/robomp.toml:ro", "./prompts:/config/prompts:ro"} <= set(robomp["volumes"])
    for service in services.values():
        # Only config files are mounted, never the directory holding .env.
        assert not any(volume.split(":", 1)[0] in {".", "./"} for volume in service["volumes"])
    if mode == "proxy":
        proxy = services["gh-proxy"]
        assert proxy["image"] == "ghcr.io/stencil-hq/roboomp:latest"
        assert "healthcheck" in proxy
        assert "./robomp.toml:/config/robomp.toml:ro" in proxy["volumes"]
        assert robomp["depends_on"]["gh-proxy"]["condition"] == "service_healthy"


def test_mode_proxy_isolates_token_in_gh_proxy(tmp_path: Path) -> None:
    _scaffold(tmp_path, mode="proxy", with_docker=True)

    assert not (tmp_path / "Dockerfile").exists()
    github = tomllib.loads((tmp_path / "robomp.toml").read_text(encoding="utf-8"))["github"]
    assert github["mode"] == "proxy"
    assert github["proxy_url"] == "http://gh-proxy:8081"
    env_lines = (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "ROBOMP_GH_PROXY_HMAC_KEY=" in env_lines
    assert "GITHUB_WEBHOOK_SECRET=" in env_lines
    compose = (tmp_path / "docker-compose.yml").read_text(encoding="utf-8")
    robomp_service, proxy_service = compose.split("\n  gh-proxy:\n", 1)
    assert "GITHUB_TOKEN:" not in robomp_service
    assert "GITHUB_TOKEN:" in proxy_service
    assert 'command: ["python", "-m", "robomp.proxy", "serve"]' in proxy_service


def test_mode_proxy_without_docker_keeps_token_out_of_env_file(tmp_path: Path) -> None:
    _scaffold(tmp_path, mode="proxy")

    github = tomllib.loads((tmp_path / "robomp.toml").read_text(encoding="utf-8"))["github"]
    assert github["proxy_url"] == "http://127.0.0.1:8081"
    env_lines = (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "ROBOMP_GH_PROXY_HMAC_KEY=" in env_lines
    assert not any(line.startswith("GITHUB_TOKEN=") for line in env_lines)


def test_mode_direct_uses_token_without_proxy(tmp_path: Path) -> None:
    _scaffold(tmp_path, with_docker=True)

    github = tomllib.loads((tmp_path / "robomp.toml").read_text(encoding="utf-8"))["github"]
    assert github["mode"] == "direct"
    assert "proxy_url" not in github
    env_lines = (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "GITHUB_TOKEN=" in env_lines
    assert not any(line.startswith("ROBOMP_GH_PROXY_HMAC_KEY") for line in env_lines)
    compose = (tmp_path / "docker-compose.yml").read_text(encoding="utf-8")
    assert "gh-proxy:" not in compose
    assert "GITHUB_TOKEN:" in compose


def test_refuses_to_clobber_without_force(tmp_path: Path) -> None:
    env_example = tmp_path / ".env.example"
    env_example.write_text("KEEP=1\n", encoding="utf-8")

    with pytest.raises(FileExistsError, match=r"\.env\.example"):
        _scaffold(tmp_path)
    assert not (tmp_path / "robomp.toml").exists()
    assert env_example.read_text(encoding="utf-8") == "KEEP=1\n"

    _scaffold(tmp_path, force=True)
    assert env_example.read_text(encoding="utf-8") != "KEEP=1\n"
    load_file_config(tmp_path / "robomp.toml")


def test_cli_refuses_to_clobber_without_force(tmp_path: Path) -> None:
    config = tmp_path / "robomp.toml"
    config.write_text("# mine\n", encoding="utf-8")
    runner = CliRunner()

    refused = runner.invoke(main, _init_args(tmp_path, "--with-docker"))

    assert refused.exit_code != 0
    assert "already exists" in refused.output
    assert config.read_text(encoding="utf-8") == "# mine\n"
    assert not (tmp_path / "docker-compose.yml").exists()

    forced = runner.invoke(main, _init_args(tmp_path, "--with-docker", "--force"))
    assert forced.exit_code == 0, forced.output
    assert load_file_config(config).repos[REPO].profile == "generic"


@pytest.mark.parametrize(
    ("field", "value"),
    [("repo", "not-a-repo"), ("bot_login", "bad login"), ("author_email", "nope"), ("stack", "cobol")],
)
def test_rejects_invalid_inputs_before_writing(tmp_path: Path, field: str, value: str) -> None:
    kwargs: dict[str, object] = {"repo": REPO, "bot_login": "acme-bot", "author_email": "bot@acme.dev", field: value}

    with pytest.raises(ValueError):
        scaffold_project(target_dir=tmp_path, **kwargs)  # type: ignore[arg-type]
    assert list(tmp_path.iterdir()) == []
